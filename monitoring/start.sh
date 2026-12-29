#!/usr/bin/env bash
# Starts the monitoring, and says which data arrives. Run it again after changing a file in this folder.
#   docker compose down      (in this folder) turns it off; the data stays
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f .env ]; then
  DATA="${MONITORING_DATA:-$HOME/invoice-monitoring}"
  (umask 077 && cat > .env <<ENV
# Made by the first ./start.sh. Change a line, then run ./start.sh again.
# GRAFANA_BIND: 127.0.0.1 is this machine only, 0.0.0.0 opens the page to the network.
GRAFANA_BIND=127.0.0.1
GRAFANA_PORT=3030
# Used once, when Grafana first starts. Later, change the password on Grafana's own profile page.
GRAFANA_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
DATA=$DATA
INVOICE_URL=http://127.0.0.1:8200
MODEL_URL=http://127.0.0.1:8101
INVOICE_DIR=$(cd .. && pwd)
RUN_AS=$(id -u):$(id -g)
DOCKER_GID=$(stat -c %g /var/run/docker.sock)
JOURNAL_GID=$(stat -c %g /run/log/journal)
ENV
  )
  echo "Made monitoring/.env, with a password for Grafana (user admin)."
fi
get() { sed -n "s/^$1=//p" .env | tail -1; }
mkdir -p "$(get DATA)"/{grafana,prometheus,loki,alloy}
chmod 700 "$(get DATA)"
docker compose up -d --remove-orphans --force-recreate

ask() { curl -s --noproxy '*' --max-time 5 -G "$1" --data-urlencode "query=$2" 2>/dev/null; }
number() { ask http://127.0.0.1:9091/api/v1/query "$1" | grep -q '"value"'; }
log() { ask "http://127.0.0.1:3110/loki/api/v1/query_range?since=168h" "{service=\"$1\"}" | grep -q '"values"'; }
check() {  # name, command...: waits up to 90 seconds in all
  until "${@:2}"; do
    [ "$SECONDS" -lt 90 ] || { echo "  missing  $1"; MISSING=1; return; }
    sleep 2
  done
  echo "  ok       $1"
}
MISSING=""; SECONDS=0
echo "Waiting for the first data:"
check "Grafana"               curl -sf -o /dev/null --noproxy '*' "http://127.0.0.1:$(get GRAFANA_PORT)/api/health"
check "this machine"          number node_load1
check "graphics card"         number nvidia_smi_memory_used_bytes
check "invoice API answers"   number 'probe_success{service="invoice-api"} == 1'
check "model server answers"  number 'probe_success{service="model-server"} == 1'
check "model server's log"    log model-server
check "invoice API's log"     log invoice-api
echo "Open http://127.0.0.1:$(get GRAFANA_PORT), user admin; the password is GRAFANA_PASSWORD in monitoring/.env"
[ -z "$MISSING" ] || { echo "Something is missing: docker compose logs --tail 20 alloy gpu loki prometheus grafana" >&2; exit 1; }
