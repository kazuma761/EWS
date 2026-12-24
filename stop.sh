#!/usr/bin/env bash
# Turns off the service and its own model server. The web app's llama-server is never touched.
cd "$(dirname "$0")"
touch .keeper-stopped  # the keeper, if it runs, leaves it stopped until ./start.sh or POST /start
if [ -f .pid ]; then kill "$(cat .pid)" 2>/dev/null; rm -f .pid; fi
docker stop invoice-model >/dev/null 2>&1 && docker rm invoice-model >/dev/null 2>&1
echo "Stopped."
