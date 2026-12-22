#!/usr/bin/env bash
# Brings the VM to the uploaded release. Runs as root at every boot (metadata key startup-script)
# and once more for each `make deploy`, over SSH. Safe to repeat.
#
# Plain curl against the metadata server and two REST calls, not the gcloud CLI: that would be
# a second package source and several hundred megabytes for two downloads.
#
# The last line is "assistant-startup: ok ..." or "assistant-startup: failed: <step> ...", also
# on the serial console and in /opt/assistant/last-startup.
# shellcheck disable=SC2317,SC2329 # functions run through "retry" and "trap"
set -euo pipefail

APP_HOME="${ASSISTANT_HOME:-/opt/assistant}"
METADATA=http://metadata.google.internal/computeMetadata/v1
export HOME="${HOME:-/root}" DEBIAN_FRONTEND=noninteractive
export COMPOSE_PROJECT_NAME=email-assistant
export COMPOSE_FILE=docker-compose.yml:deploy/gcp/docker-compose.gcp.yml

step=start
commit=none

report() {
  local code=$? line
  if [ "$code" -eq 0 ]; then
    line="assistant-startup: ok release=$commit"
  else
    line="assistant-startup: failed: $step release=$commit"
  fi
  mkdir -p "$APP_HOME"
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$line" >"$APP_HOME/last-startup" || true
  # Started over SSH, the output is not on the serial console by itself.
  if [ -c /dev/ttyS0 ]; then printf '\r\n%s\r\n' "$line" >/dev/ttyS0 || true; fi
  printf '%s\n' "$line"
}

begin() {
  step="$1"
  echo "assistant-startup: step $step"
}

# retry TIMES COMMAND...: at the first boot the network, the VM's new permissions and the upload
# of the release may all come a little later than the VM.
retry() {
  local left="$1"
  shift
  until "$@"; do
    left=$((left - 1))
    if [ "$left" -le 0 ]; then return 1; fi
    sleep 10
  done
}

metadata() { curl -fsS -H 'Metadata-Flavor: Google' "$METADATA/$1"; }

# google_api URL...: the token goes through a file descriptor, so it is in no process list.
google_api() {
  local token
  token="$(metadata instance/service-accounts/default/token | jq -er .access_token)" || return 1
  curl -fsS -H @<(printf 'Authorization: Bearer %s' "$token") "$@"
}

install_packages() {
  if command -v make >/dev/null && command -v jq >/dev/null && command -v iptables >/dev/null &&
    docker compose version >/dev/null 2>&1; then return 0; fi
  local release
  # shellcheck source=/dev/null
  release="$(. /etc/os-release && echo "$VERSION_CODENAME")" || return 1
  apt-get update -q &&
    apt-get install -yq -o DPkg::Lock::Timeout=300 ca-certificates curl iptables jq make &&
    install -m 0755 -d /etc/apt/keyrings &&
    curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc &&
    chmod a+r /etc/apt/keyrings/docker.asc &&
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $release stable" \
      >/etc/apt/sources.list.d/docker.list &&
    apt-get update -q &&
    apt-get install -yq -o DPkg::Lock::Timeout=300 \
      docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
}

# The VM's own identity may read the whole .env. No container needs it, least of all the
# dashboard, so none may ask the metadata server for it. Port 53 is the VM's name server.
# PREROUTING sees what comes from containers, not what the VM itself sends; the raw table exists
# without Docker. After a reboot Docker starts the containers before this script runs, so a unit
# sets the rule first, and Docker does not start without it. Never stop or restart that unit:
# Docker would stop with it.
shield_metadata() {
  local unit=assistant-shield-metadata.service
  local match='PREROUTING -d 169.254.169.254/32 -p tcp ! --dport 53 -j DROP'
  local rule="iptables -w -t raw -C $match 2>/dev/null || iptables -w -t raw -I $match"
  cat >"${SYSTEMD_UNITS:-/etc/systemd/system}/$unit" <<UNIT &&
[Unit]
Description=Keep containers from the metadata server and the identity of the VM
Before=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c '$rule'

[Install]
RequiredBy=docker.service
UNIT
    systemctl daemon-reload &&
    systemctl enable --now "$unit" &&
    sh -c "$rule" # the unit does nothing when it ran already
}

fetch_env() {
  local new="$APP_HOME/.env.new"
  (umask 077 && google_api \
    "https://secretmanager.googleapis.com/v1/projects/$project/secrets/$secret/versions/latest:access" |
    jq -er .payload.data | base64 -d >"$new") || return 1
  [ -s "$new" ] || return 1
  chmod 0600 "$new" && mv -f "$new" "$APP_HOME/.env"
}

fetch_release() {
  local incoming="$APP_HOME/releases/.incoming"
  rm -rf "$incoming" && mkdir -p "$incoming" || return 1
  google_api "https://storage.googleapis.com/storage/v1/b/$bucket/o/release.tar.gz?alt=media" \
    -o "$incoming.tar.gz" &&
    tar -xzf "$incoming.tar.gz" -C "$incoming" --no-same-owner || return 1
  rm -f "$incoming.tar.gz"
  # The archive has one top folder, named after the commit.
  commit="$(ls -A "$incoming")"
  [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || return 1
  # A folder that is there is complete, and running containers may have mounted its files.
  if [ ! -d "$APP_HOME/releases/$commit" ]; then
    mv "$incoming/$commit" "$APP_HOME/releases/$commit" || return 1
  fi
  rm -rf "$incoming"
  ln -sfn "$APP_HOME/.env" "$APP_HOME/releases/$commit/.env" &&
    ln -sfn "$APP_HOME/releases/$commit" "$APP_HOME/current"
}

# The disk is small. The containers no longer use older releases once `make up` succeeded.
clean_up() {
  find "$APP_HOME/releases" -mindepth 1 -maxdepth 1 ! -name "$commit" -exec rm -rf {} + &&
    docker image prune -f >/dev/null &&
    docker builder prune -f --filter until=168h >/dev/null ||
    echo "Cleaning up old releases failed; the stack is not affected."
}

main() {
  trap report EXIT
  trap 'exit 143' HUP INT TERM
  mkdir -p "$APP_HOME/releases"

  begin wait-for-other-run
  exec 9>"$APP_HOME/.lock"
  flock -w 1200 9

  begin install-packages
  retry 6 install_packages
  begin shield-metadata
  retry 6 shield_metadata

  begin fetch-configuration
  local project bucket secret
  project="$(retry 6 metadata project/project-id)"
  bucket="$(retry 6 metadata instance/attributes/assistant-bucket)"
  secret="$(retry 6 metadata instance/attributes/assistant-secret)"
  retry 60 fetch_env
  begin fetch-release
  retry 60 fetch_release

  # The real folder, not the "current" link: its name changes with every release, so compose
  # also recreates the containers that mount a file from it.
  cd "$APP_HOME/releases/$commit"
  begin make-up
  make up
  clean_up
  begin stack-check
  make stack-check
}

# Read completely before anything runs.
main "$@"
exit
