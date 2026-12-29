#!/usr/bin/env bash
# Makes a key for one person or program, so that the log says who called.
#   ./add-caller.sh accounts
# To take it away again, delete its INVOICE_KEY_ line in .env. Both count from the next ./start.sh.
set -euo pipefail
cd "$(dirname "$0")"
NAME="${1:-}"
[[ "$NAME" =~ ^[A-Za-z0-9_]{1,40}$ ]] || { echo "Usage: ./add-caller.sh NAME   (letters, digits and _ only)" >&2; exit 1; }
if grep -qs "^INVOICE_KEY_$NAME=" .env; then echo "$NAME has a key already: INVOICE_KEY_$NAME in .env" >&2; exit 1; fi
KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
[ -s .env ] && [ -n "$(tail -c1 .env)" ] && echo >> .env
(umask 077 && echo "INVOICE_KEY_$NAME=$KEY" >> .env)
chmod 600 .env
echo "The key of $NAME (give it to them privately):"
echo "$KEY"
echo "It works after the next ./start.sh, which stops bills being read at that moment."
