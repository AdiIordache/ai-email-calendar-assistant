#!/usr/bin/env bash
# Shared by the deployment scripts; sourced, never run. Works with the bash 3.2 of macOS.

GCP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$GCP_DIR/../.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT/.env}"
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

say() { printf '%s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

# env_value NAME FILE: prints the value of one variable, empty when it is not there. The file is
# read as text and never sourced, because a value may hold shell code. Quotes, comments and
# repeated names mean what they mean to docker compose; "$" stays as it is.
env_value() {
  local name="$1" file="$2" line raw value=""
  local assignment="^[[:space:]]*(export[[:space:]]+)?${name}[[:space:]]*=(.*)$"
  local double='^"(([^"\\]|\\.)*)"'
  local trimmed='^[[:space:]]*(.*[^[:space:]])?[[:space:]]*$'
  while IFS= read -r line || [ -n "$line" ]; do
    [[ "${line%$'\r'}" =~ $assignment ]] || continue
    raw="${BASH_REMATCH[2]}"
    value="${raw#"${raw%%[![:space:]]*}"}"
    if [[ "$value" =~ $double ]]; then
      value="${BASH_REMATCH[1]//\\\"/\"}"
      value="${value//\\\\/\\}"
    elif [[ "$value" == \'*\'* ]]; then
      value="${value#\'}"
      value="${value%%\'*}"
    else
      value="${raw%%[[:space:]]#*}"
      [[ "$value" =~ $trimmed ]] && value="${BASH_REMATCH[1]}"
    fi
  done <"$file"
  printf '%s' "$value"
}

# port_value NAME FILE: a host port as compose sees it: from .env, else the default written in
# docker-compose.yml. So the tunnel always asks for the port that is published on the VM.
port_value() {
  local port
  port="$(env_value "$1" "$2")"
  if [ -z "$port" ]; then
    port="$(sed -n "s/.*\${$1:-\([0-9][0-9]*\)}.*/\1/p" "$ROOT/docker-compose.yml" | sort -u)"
  fi
  [[ "$port" =~ ^[0-9]+$ ]] || die "$1 is not a port number."
  printf '%s' "$port"
}

# make_release REPOSITORY ARCHIVE: packs the committed HEAD, so .env and other untracked files
# cannot be in it. The top folder is named after the commit; the VM takes the version from there.
make_release() {
  local commit
  commit="$(git -C "$1" rev-parse --verify --quiet 'HEAD^{commit}')" || return 1
  git -C "$1" archive --format=tar.gz --prefix="$commit/" --output="$2" "$commit"
}

# --- the deployment that .env describes

load_deployment() {
  [ -f "$ENV_FILE" ] || die "There is no .env file. Run: cp .env.example .env, then fill it in (docs/running.md)."
  PROJECT="$(env_value GCP_PROJECT_ID "$ENV_FILE")"
  export CLOUDSDK_CORE_PROJECT="$PROJECT" # never the default project of this machine's gcloud
  REGION="$(env_value GCP_REGION "$ENV_FILE")"
  REGION="${REGION:-europe-west3}"
  ZONE="$(env_value GCP_ZONE "$ENV_FILE")"
  ZONE="${ZONE:-$REGION-a}"
  MACHINE_TYPE="$(env_value GCP_MACHINE_TYPE "$ENV_FILE")"
  ALERT_EMAIL="$(env_value ALERT_EMAIL "$ENV_FILE")"
  DASHBOARD_PORT="$(port_value DASHBOARD_PORT "$ENV_FILE")"
  TEMPORAL_UI_PORT="$(port_value TEMPORAL_UI_PORT "$ENV_FILE")"
  # On the command line, where they win over a terraform.tfvars that somebody left here.
  TF_VARS=(
    "-var=project_id=$PROJECT" "-var=region=$REGION" "-var=zone=$ZONE"
    "-var=alert_email=$ALERT_EMAIL"
    "-var=dashboard_port=$DASHBOARD_PORT" "-var=temporal_ui_port=$TEMPORAL_UI_PORT"
  )
  if [ -n "$MACHINE_TYPE" ]; then TF_VARS+=("-var=machine_type=$MACHINE_TYPE"); fi
}

require_tools() {
  local tool
  for tool in "$@"; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool is not installed (deploy/gcp/README.md, \"Before you start\")."
  done
}

# Terraform as the account of `gcloud auth login`, so no second sign-in is needed.
tf() {
  local token
  token="$(gcloud auth print-access-token)" || die "gcloud gives no access token. Run: gcloud auth login"
  GOOGLE_OAUTH_ACCESS_TOKEN="$token" terraform -chdir="$GCP_DIR" "$@"
}

# tf_output NAME: from the local state; needs no sign-in. Empty when nothing is deployed: Terraform
# then prints a warning on stdout with exit code 0, which is no value.
tf_output() {
  local value
  value="$(terraform -chdir="$GCP_DIR" output -raw "$1" 2>/dev/null)" || return 0
  if [[ "$value" =~ ^[A-Za-z0-9._:-]+$ ]]; then printf '%s' "$value"; fi
}

# Which VM: from the Terraform state, so a changed .env cannot point somewhere else.
load_instance() {
  INSTANCE="$(tf_output instance_name)"
  [ -n "$INSTANCE" ] || die "Nothing is deployed from this folder (no Terraform state). Run: make deploy"
  PROJECT="$(tf_output project_id)"
  export CLOUDSDK_CORE_PROJECT="$PROJECT"
  ZONE="$(tf_output zone)"
}

vm_ssh() {
  gcloud compute ssh "$INSTANCE" --project="$PROJECT" --zone="$ZONE" --tunnel-through-iap \
    --ssh-flag=-oServerAliveInterval=30 "$@"
}

# The latest result line of the startup script on the serial console, empty when there is none.
# grep -a: the firmware writes binary data there too.
startup_marker() {
  gcloud compute instances get-serial-port-output "$INSTANCE" --project="$PROJECT" --zone="$ZONE" \
    2>/dev/null | grep -aEo 'assistant-startup: (ok|failed)[^[:cntrl:]]*' | tail -n 1 || true
}
