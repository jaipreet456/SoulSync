#!/usr/bin/env bash
# SoulSync: authorise (or revoke) the two dedicated SoulSync SSH keys for THIS user.
#
# TEMPLATE: do not run this file directly. Generate the real script on the laptop with
#     scripts/make-server-script.sh
# which fills in your laptop's addresses, the server account and your public keys and writes
# local/server-authorize-keys.sh (git-ignored).
#
# Run the generated script on the server AS the account that runs Nicotine+:
#     bash server-authorize-keys.sh              # install tunnel + deploy keys
#     bash server-authorize-keys.sh --tunnel-only # install only the tunnel key
#     bash server-authorize-keys.sh --deploy-only # (re-)add only the deploy key; tunnel key untouched
#     bash server-authorize-keys.sh --remove-deploy
#     bash server-authorize-keys.sh --revoke      # remove every SoulSync key
#
# What it changes, and nothing else:
#   * ~/.ssh/authorized_keys of the current user: adds/removes lines tagged "soulsync-"
#     (a timestamped backup is written next to it first);
#   * creates ~/.local/share/nicotine/plugins/soulsync_bridge (empty) for deploys.
# No sudo, no sshd_config changes, no Nicotine+ config changes.
set -euo pipefail

LAPTOP_FROM="@LAPTOP_FROM@"
PLUGIN_DIR="$HOME/.local/share/nicotine/plugins/soulsync_bridge"
TOKEN_FILE="$HOME/.local/share/soulsync/token"
TUNNEL_KEY="@TUNNEL_KEY@"
DEPLOY_KEY="@DEPLOY_KEY@"

TUNNEL_LINE="restrict,from=\"$LAPTOP_FROM\",command=\"if [ \\\"\$SSH_ORIGINAL_COMMAND\\\" = token ]; then exec /bin/cat $TOKEN_FILE; else exec /usr/bin/nc -N -w 120 127.0.0.1 47800; fi\" $TUNNEL_KEY"
DEPLOY_LINE="restrict,from=\"$LAPTOP_FROM\",command=\"/usr/bin/rrsync -munge $PLUGIN_DIR\" $DEPLOY_KEY"

SERVER_USER="@SERVER_USER@"

mode="${1:-install}"
for value in "$LAPTOP_FROM" "$SERVER_USER" "$TUNNEL_KEY" "$DEPLOY_KEY"; do
    case "$value" in
        @*@) echo "This is the template. Generate the real script with scripts/make-server-script.sh." >&2
             exit 1 ;;
    esac
done
if [ "$(id -un)" != "$SERVER_USER" ]; then
    echo "Refusing: run this as $SERVER_USER (currently $(id -un))." >&2
    exit 1
fi

# Check prerequisites before changing anything
case "$mode" in
    install|--tunnel-only)
        [ -x /usr/bin/nc ] || { echo "Missing /usr/bin/nc (package netcat-openbsd). Nothing changed." >&2; exit 1; }
        ;;
esac
if { [ "$mode" = "install" ] || [ "$mode" = "--deploy-only" ]; } && [ ! -x /usr/bin/rrsync ]; then
    echo "Missing /usr/bin/rrsync (package rsync). Nothing changed." >&2
    exit 1
fi

AK="$HOME/.ssh/authorized_keys"
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
touch "$AK"
chmod 600 "$AK"
backup="$AK.bak-soulsync-$(date +%Y%m%d-%H%M%S)"
cp -p "$AK" "$backup"
echo "Backup: $backup"

remove_tag() {  # remove lines whose key comment contains the tag
    local tmp
    tmp="$(mktemp "$HOME/.ssh/.ak.XXXXXX")"
    grep -v -- "$1" "$AK" > "$tmp" || true
    chmod 600 "$tmp"
    mv "$tmp" "$AK"
}

case "$mode" in
    install|--tunnel-only)
        remove_tag "soulsync-tunnel@"
        echo "$TUNNEL_LINE" >> "$AK"
        echo "Added tunnel key (no forwarding; prints the bridge token or relays to 127.0.0.1:47800)."
        if [ "$mode" = "install" ]; then
            mkdir -p "$PLUGIN_DIR"
            remove_tag "soulsync-deploy@"
            echo "$DEPLOY_LINE" >> "$AK"
            echo "Added deploy key (rsync into $PLUGIN_DIR only; symlinks neutralised)."
        fi
        ;;
    --deploy-only)
        mkdir -p "$PLUGIN_DIR"
        remove_tag "soulsync-deploy@"
        echo "$DEPLOY_LINE" >> "$AK"
        echo "Added deploy key (rsync into $PLUGIN_DIR only; symlinks neutralised). The tunnel key is unchanged."
        ;;
    --remove-deploy)
        remove_tag "soulsync-deploy@"
        echo "Removed the deploy key. The tunnel key is unchanged."
        ;;
    --revoke)
        remove_tag "soulsync-tunnel@"
        remove_tag "soulsync-deploy@"
        echo "Removed all SoulSync keys. (Plugin files and ~/.local/share/soulsync are left untouched.)"
        ;;
    *)
        echo "Unknown option: $mode" >&2
        exit 2
        ;;
esac

echo
echo "SoulSync lines now in $AK:"
grep -c -- "soulsync-" "$AK" || true
