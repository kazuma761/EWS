#!/usr/bin/env bash
# Turns the invoice API on.
#   ./start.sh            uses the web app's running llama-server (port 8101)
#   ./start.sh --own      starts a separate model server (port 8110, about 10.5 GB of the GPU)
#   ./stop.sh             turns it off
set -euo pipefail
cd "$(dirname "$0")"

PY=.venv/bin/python
if [ ! -x "$PY" ]; then
  FOUND=""
  for p in python3.13 python3.12 python3.11 python3 python; do
    if command -v "$p" >/dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then FOUND="$p"; break; fi
  done
  [ -n "$FOUND" ] || { echo "Python 3.11 or newer is needed. With conda: conda activate internal, then ./start.sh" >&2; exit 1; }
  echo "First start: installing the packages into .venv"
  "$FOUND" -m venv .venv
fi
if ! cmp -s requirements.txt .venv/installed.txt; then
  "$PY" -m pip install -q -r requirements.txt
  cp requirements.txt .venv/installed.txt
fi

if [ -z "${INVOICE_API_KEY:-}" ] && ! grep -qs '^INVOICE_API_KEY=.' .env; then  # every caller needs it, also here
  [ -s .env ] && [ -n "$(tail -c1 .env)" ] && echo >> .env
  (umask 077 && echo "INVOICE_API_KEY=$("$PY" -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env)
  echo "Made a key for the API: INVOICE_API_KEY in .env. Callers send it as the X-API-Key header; the page asks for it once."
fi
[ -f .env ] && chmod 600 .env
if [ "${1:-}" = "--own" ]; then
  export LLAMACPP_URL="${LLAMACPP_URL:-http://127.0.0.1:8110}" INVOICE_CONTEXT=40960 INVOICE_IMAGE_SIDE="${INVOICE_IMAGE_SIDE:-1880}"
elif [ -z "${LLAMACPP_API_KEY:-}" ] && ! grep -qs '^LLAMACPP_API_KEY=.' .env && [ -r ../backend/.env ]; then
  # the same key, from the same place, as the web app's llamacpp/server/start.sh
  LLAMACPP_API_KEY="$(sed -n 's/^LLAMACPP_API_KEY=//p' ../backend/.env | tail -1)"; export LLAMACPP_API_KEY
fi
eval "$("$PY" - <<'PYTHON'
import shlex
from urllib.parse import urlsplit
from app.settings import load
s = load()
at = urlsplit(s.model_url)
print(f"PORT={s.port} HOST={shlex.quote(s.host)} MODEL_URL={shlex.quote(s.model_url)} MODEL_HOST={at.hostname} MODEL_PORT={at.port or 80} PARALLEL={s.parallel} KEY={shlex.quote(s.model_key)}")
PYTHON
)"

answers() { curl -s -o /dev/null --noproxy '*' --max-time 3 "$MODEL_URL/health"; }
if answers; then
  echo "Using the model server at $MODEL_URL"
elif [ "${1:-}" != "--own" ]; then
  echo "Nothing answers at $MODEL_URL. Start the web app's llama-server first (its llamacpp/server/start.sh)." >&2; exit 1
elif [ "$MODEL_HOST" = "127.0.0.1" ] || [ "$MODEL_HOST" = "localhost" ]; then
  model/start-model.sh "$MODEL_PORT" "$PARALLEL"
  printf "Loading the model"
  for _ in $(seq 180); do
    if curl -sf -o /dev/null --noproxy '*' --max-time 3 "$MODEL_URL/health"; then break; fi
    if [ "$(docker inspect -f '{{.State.Restarting}}{{.RestartCount}}' invoice-model 2>/dev/null)" != "false0" ]; then
      echo; docker logs --tail 15 invoice-model >&2; docker stop invoice-model >/dev/null
      echo "The model did not start; the reason is above." >&2; exit 1
    fi
    printf .; sleep 1
  done
  echo
else
  echo "Nothing answers at $MODEL_URL" >&2; exit 1
fi

if [ -f .pid ] && kill -0 "$(cat .pid)" 2>/dev/null && grep -qa "app" "/proc/$(cat .pid)/cmdline" 2>/dev/null; then
  kill "$(cat .pid)"; sleep 1
fi
rm -f .keeper-stopped  # asked to run: the keeper keeps it running again
nohup "$PY" -m app > invoice-api.log 2>&1 &
echo $! > .pid
for _ in $(seq 30); do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' --noproxy '*' "http://127.0.0.1:$PORT/health")" != 000 ]; then  # 503: up, model not
    echo "Ready: http://127.0.0.1:$PORT   (routes: /docs, log: invoice-api.log, stop: ./stop.sh)"
    curl -s --noproxy '*' "http://127.0.0.1:$PORT/health" | grep -q '"ok":true' || {
      echo "But the model does not answer it: $(curl -s --noproxy '*' "http://127.0.0.1:$PORT/health")"
      echo "If it is about a key: put the web app's LLAMACPP_API_KEY in .env (cp env.example .env) and start again."; }
    exit 0
  fi
  kill -0 "$(cat .pid)" 2>/dev/null || break
  sleep 0.5
done
tail -15 invoice-api.log >&2; echo "The service did not start; the reason is above." >&2; exit 1
