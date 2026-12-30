#!/usr/bin/with-contenv bash
set -euo pipefail

# Extra safety if s6-overlay stores the token as a file
if [[ -z "${SUPERVISOR_TOKEN:-}" && -f /run/s6/container_environment/SUPERVISOR_TOKEN ]]; then
  export SUPERVISOR_TOKEN="$(cat /run/s6/container_environment/SUPERVISOR_TOKEN)"
fi

exec python3 -m app.main
