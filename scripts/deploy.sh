#!/usr/bin/env bash
# Deploy the SoulSync Bridge plugin to the server and reload it inside Nicotine+.
#
#     scripts/deploy.sh [--no-reload]
#
# Server address and account come from SoulSync's settings (~/.config/soulsync/config.json).
# Uses ~/.ssh/soulsync_deploy, which the server restricts (rrsync -munge) to the single folder
# ~/.local/share/nicotine/plugins/soulsync_bridge of the Nicotine+ account. Nothing else is touched.
# The reload goes through the SoulSync API using the tunnel key's relay; on the very first install
# enable "SoulSync Bridge" yourself in Nicotine+ → Preferences → Plugins instead.
set -euo pipefail

CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/soulsync/config.json"
cfg() { [ -f "$CONFIG" ] && python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))' "$CONFIG" "$1" || true; }
HOST="${SOULSYNC_HOST:-$(cfg host)}"
USER_NAME="${SOULSYNC_USER:-$(cfg ssh_user)}"
PORT="${SOULSYNC_SSH_PORT:-$(cfg ssh_port)}"
PORT="${PORT:-22}"
DEPLOY_KEY="${SOULSYNC_DEPLOY_KEY:-$HOME/.ssh/soulsync_deploy}"
TUNNEL_KEY="${SOULSYNC_TUNNEL_KEY:-$HOME/.ssh/soulsync_tunnel}"
if [ -z "$HOST" ] || [ -z "$USER_NAME" ]; then
    echo "Server not configured: set it in SoulSync → Settings → Connection (or SOULSYNC_HOST / SOULSYNC_USER)." >&2
    exit 1
fi
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SSH_OPTS=(-p "$PORT" -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10)

echo "Syncing plugin to $USER_NAME@$HOST ..."
rsync -rlt --delete --exclude '__pycache__' --exclude '*.pyc' \
    -e "ssh -i $DEPLOY_KEY ${SSH_OPTS[*]}" \
    "$ROOT/server/soulsync_bridge/" "$USER_NAME@$HOST:./"
echo "Plugin files updated."

[ "${1:-}" = "--no-reload" ] && exit 0

token="$(ssh -i "$TUNNEL_KEY" "${SSH_OPTS[@]}" "$USER_NAME@$HOST" token </dev/null 2>/dev/null || true)"
if [ -z "$token" ]; then
    echo "Bridge token not available yet (plugin never started)."
    echo "Enable 'SoulSync Bridge' in Nicotine+ → Preferences → Plugins."
    exit 0
fi

# One HTTP request through the tunnel key's relay (the key has no port forwarding).
reply="$(printf 'POST /api/admin/reload HTTP/1.0\r\nHost: 127.0.0.1\r\nAuthorization: Bearer %s\r\nContent-Length: 0\r\n\r\n' "$token" \
    | ssh -i "$TUNNEL_KEY" "${SSH_OPTS[@]}" "$USER_NAME@$HOST" connect 2>/dev/null | head -1 || true)"
case "$reply" in
    *" 200 "*) echo "Reload requested; the bridge restarts inside Nicotine+ in a moment." ;;
    *) echo "Could not reach the bridge (${reply:-no reply}). Is Nicotine+ running with the plugin enabled?" ;;
esac
