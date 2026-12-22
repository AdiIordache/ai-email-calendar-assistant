#!/usr/bin/env bash
# Deploys the committed HEAD to one VM on Google Cloud, or rolls it out to the VM that is there.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

usage="Usage: deploy.sh [--check] [--allow-dev-bridge] [--allow-replace]
  --check             only test the configuration and the cloud project; change nothing
  --allow-dev-bridge  accept LLM_PROVIDER=bridge, where a person types the model's answers
  --allow-replace     accept a change that replaces the VM, which DELETES THE DATABASE"

check_only=no allow_bridge=no allow_replace=no
for argument in "$@"; do
  case "$argument" in
    --check) check_only=yes ;;
    --allow-dev-bridge) allow_bridge=yes ;;
    --allow-replace) allow_replace=yes ;;
    -h | --help) say "$usage" && exit 0 ;;
    *) die "Unknown option $argument
$usage" ;;
  esac
done

problems=0
problem() {
  printf 'FAILED   %s\n' "$*" >&2
  problems=$((problems + 1))
}
stop_on_problems() {
  [ "$problems" -eq 0 ] || die "$problems problem(s) found. Nothing was changed."
}

require_value() {
  [ -n "$(env_value "$1" "$ENV_FILE")" ] || problem "$1 is empty in .env"
}

# The database keeps the password it was created with, so a weak one cannot be repaired later.
check_password() {
  local value
  value="$(env_value "$1" "$ENV_FILE")"
  case "$value" in
    temporal | assistant) ;;
    *[!A-Za-z0-9]* | "") ;;
    *) return 0 ;;
  esac
  problem "$1 is empty, the published development password, or has more than letters and digits. Make one with: openssl rand -hex 24"
}

check_configuration() {
  local name provider
  for name in GCP_PROJECT_ID GMAIL_ADDRESS GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET \
    GOOGLE_REFRESH_TOKEN LLM_PROVIDER; do
    require_value "$name"
  done
  check_password POSTGRES_PASSWORD
  check_password APP_DB_PASSWORD
  case "$ZONE" in
    "$REGION"-*) ;;
    *) problem "GCP_ZONE ($ZONE) is not in GCP_REGION ($REGION)" ;;
  esac

  provider="$(env_value LLM_PROVIDER "$ENV_FILE")"
  if [ "$provider" != bridge ]; then require_value LLM_MODEL; fi
  case "$provider" in
    "") ;;
    anthropic) require_value ANTHROPIC_API_KEY ;;
    openai) require_value OPENAI_API_KEY ;;
    azure_openai)
      require_value AZURE_OPENAI_API_KEY
      require_value AZURE_OPENAI_ENDPOINT
      ;;
    bridge)
      if [ "$allow_bridge" = no ]; then
        problem "LLM_PROVIDER=bridge is for development: a person types every answer. For a test deployment, add --allow-dev-bridge"
      elif [ "$(env_value LLM_ALLOW_DEV_BRIDGE "$ENV_FILE")" != true ]; then
        problem "LLM_PROVIDER=bridge also needs LLM_ALLOW_DEV_BRIDGE=true in .env, or the worker refuses it"
      else
        warn "LLM_PROVIDER=bridge: no email is handled until a person types the model's answer."
      fi
      ;;
    *) problem "LLM_PROVIDER must be anthropic, openai or azure_openai" ;;
  esac
}

check_cloud() {
  local account billing
  account="$(gcloud auth list --filter=status:ACTIVE --format='value(account)')" || account=""
  if [ -z "$account" ]; then
    problem "No Google account is signed in. Run: gcloud auth login"
    return
  fi
  if ! gcloud projects describe "$PROJECT" --format='value(projectId)' >/dev/null; then
    problem "The project $PROJECT does not exist, or $account may not see it"
    return
  fi
  billing="$(gcloud billing projects describe "$PROJECT" --format='value(billingEnabled)')" || billing=unknown
  case "$billing" in
    True | true) ;;
    unknown) problem "Cannot read whether billing is enabled on $PROJECT (the error is above). If it says that the Cloud Billing API is not enabled: gcloud services enable cloudbilling.googleapis.com --project=$PROJECT" ;;
    *) problem "Billing is not enabled on $PROJECT: https://console.cloud.google.com/billing/linkedaccount?project=$PROJECT" ;;
  esac
  say "Account:  $account"
}

# Applies the Terraform code. A plan first, because replacing the VM would delete the database.
apply_infrastructure() {
  local plan="$work/plan" log="$work/apply.log" left=10 changes
  tf init -input=false
  while true; do
    tf plan -input=false -out="$plan" "${TF_VARS[@]}"
    changes="$(tf show -no-color "$plan")"
    if [ "$allow_replace" = no ] &&
      grep -Eq 'google_compute_instance\.vm .*(replaced|destroyed)' <<<"$changes"; then
      die "This change would replace the VM and delete its database. Undo the change (project, region or zone in .env?), or accept the loss with --allow-replace. Nothing was changed."
    fi
    # tee -i: after Ctrl-C Terraform still waits for what it is creating and saves its state. If tee
    # stopped first, the closed pipe would kill Terraform, and a VM could stay that nobody knows.
    if tf apply -input=false "$plan" 2>&1 | tee -i "$log"; then return; fi
    if grep -Eqi 'already ?exists|already own it' "$log"; then
      die "Something with this name is in $PROJECT, but not in the Terraform state of this folder. Was it deployed from another folder, or was deploy/gcp/terraform.tfstate deleted? Deploy or destroy from that folder, or remove the resources by hand (deploy/gcp/README.md, \"When something is wrong\")."
    fi
    # In a new project an API, and the metric that the alert uses, take some minutes to be known.
    left=$((left - 1))
    if [ "$left" -eq 0 ] ||
      ! grep -Eq 'Cannot find metric that matches|SERVICE_DISABLED|has not been used in project' "$log"; then
      die "Terraform failed; the error is above. After repairing it, run make deploy again: it continues."
    fi
    say "Google Cloud does not know a new resource yet; trying again in a minute."
    sleep 60
  done
}

upload_configuration() {
  local secret new versions version
  secret="$(tf_output secret_name)"
  new="$(gcloud secrets versions add "$secret" --project="$PROJECT" --data-file="$ENV_FILE" --format='value(name)')"
  [ -n "$new" ] || die "Secret Manager did not say which version it made."
  # The VM only reads the newest. The old ones hold keys that may still be valid, so they are
  # destroyed; one that stays is no reason to stop the deployment.
  if ! versions="$(gcloud secrets versions list "$secret" --project="$PROJECT" \
    --filter='state!=DESTROYED' --format='value(name)')"; then
    warn "Cannot list the old versions of the secret $secret, so they were not destroyed."
    return
  fi
  while IFS= read -r version; do
    version="${version##*/}"
    if [ -z "$version" ] || [ "$version" = "${new##*/}" ]; then continue; fi
    gcloud secrets versions destroy "$version" --secret="$secret" --project="$PROJECT" </dev/null ||
      warn "Version $version of the secret $secret, an old .env, was not destroyed. The next deployment tries again."
  done <<<"$versions"
}

upload_release() {
  if [ -n "$(git -C "$ROOT" status --porcelain)" ]; then
    warn "There are uncommitted changes. Only the last commit is deployed."
  fi
  make_release "$ROOT" "$work/release.tar.gz" || die "Cannot pack the last commit (is this a git clone?)"
  gcloud storage cp "$work/release.tar.gz" "gs://$(tf_output bucket_name)/release.tar.gz" --project="$PROJECT"
}

# The VM's first boot runs the startup script, which waits for the uploads.
wait_for_first_start() {
  local marker deadline=$((SECONDS + ${ROLLOUT_TIMEOUT:-1500}))
  say "The new VM installs Docker, builds the image and starts the stack. This takes several minutes."
  while true; do
    marker="$(startup_marker)"
    case "$marker" in
      *" ok "*) say "$marker" && return ;;
      *" failed: "*) die "$marker
Its output: gcloud compute instances get-serial-port-output $INSTANCE --project=$PROJECT --zone=$ZONE
After repairing the cause, run make deploy again. See deploy/gcp/README.md, \"When something is wrong\"." ;;
    esac
    [ "$SECONDS" -lt "$deadline" ] || die "The VM did not finish in time. Look at it with make cloud-status, or run make deploy again."
    sleep 10
  done
}

# Runs the startup script again. Not a reset of the VM: this stops PostgreSQL properly, shows the
# output here and gives a real exit code.
roll_out() {
  local tries=20 remote
  until vm_ssh --command=true >/dev/null 2>&1; do
    tries=$((tries - 1))
    if [ "$tries" -eq 0 ]; then
      vm_ssh --command=true || die "No SSH connection to the VM; the error is above."
    fi
    sleep 10
  done
  # shellcheck disable=SC2016 # expanded on the VM
  remote='script="$(mktemp)" && curl -fsS -H "Metadata-Flavor: Google" -o "$script" http://metadata.google.internal/computeMetadata/v1/instance/attributes/startup-script && timeout 2400 bash "$script" </dev/null; code=$?; rm -f "$script"; exit "$code"'
  vm_ssh --command="sudo bash -c '$remote'" ||
    die "The rollout failed; the output is above. Look at the stack with make cloud-status."
}

require_tools gcloud terraform git
load_deployment
check_configuration
stop_on_problems
check_cloud
stop_on_problems
say "Project:  $PROJECT ($ZONE)"
say "The configuration is complete."
say "Only one copy of the assistant may run on an inbox: stop a local one first (make down)."
if [ "$check_only" = yes ]; then exit 0; fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
vm_before="$(tf_output instance_id)"
apply_infrastructure
load_instance
upload_configuration
upload_release
if [ -z "$vm_before" ]; then wait_for_first_start; else roll_out; fi

say ""
say "Deployed $(git -C "$ROOT" log -1 --format='%h %s')"
say "  make tunnel        open the dashboard and the Temporal UI on localhost"
say "  make cloud-status  the state of the VM and its containers"
say "  make cloud-logs    the worker's latest log lines"
say "  make destroy       remove everything"
