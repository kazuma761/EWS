#!/usr/bin/env bash
# Installs the keeper as a systemd user service. It starts with the machine (when lingering is on for this user) and
# systemd starts it again if it ever ends. The keeper then keeps the invoice API running. No admin rights needed.
#   deploy/install-keeper.sh            install and start it
#   deploy/install-keeper.sh --own      the same, with the API's own model server (./start.sh --own)
#   deploy/install-keeper.sh --remove   stop and remove it; the API is stopped with it
set -euo pipefail
cd "$(dirname "$0")/.."
UNIT="$HOME/.config/systemd/user/invoice-keeper.service"
case "${1:-}" in
  --remove)
    systemctl --user disable --now invoice-keeper.service 2>/dev/null || true
    rm -f "$UNIT"; systemctl --user daemon-reload; echo "Removed: the keeper and the API it ran are stopped."; exit 0 ;;
  ""|--own) ;;
  *) echo "Usage: deploy/install-keeper.sh [--own | --remove]" >&2; exit 1 ;;
esac
[ -x .venv/bin/python ] || { echo "Run ./start.sh once first: it puts the packages in .venv." >&2; exit 1; }
.venv/bin/python -c 'import sys; from app.settings import load; sys.exit(0 if load().api_key else 1)' \
  || { echo "The keeper needs a key: put INVOICE_API_KEY=<a long random text> in .env first." >&2; exit 1; }
PORT="$(.venv/bin/python -c 'import os; from app.settings import load; print(os.environ.get("KEEPER_PORT") or load().port + 1)')"
mkdir -p "$(dirname "$UNIT")"
cat > "$UNIT" <<EOF
[Unit]
Description=Invoice API keeper: restarts the invoice API when it ends or hangs
After=network-online.target

[Service]
WorkingDirectory=$PWD
ExecStart=$PWD/.venv/bin/python -m app.keeper ${1:-}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now invoice-keeper.service
loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q yes \
  || echo "Note: lingering is off for $USER, so it starts only when $USER logs in. An admin can run: loginctl enable-linger $USER"
echo "Installed. Status: curl http://127.0.0.1:$PORT/status    Log: journalctl --user -u invoice-keeper -f  (or keeper.log)"
