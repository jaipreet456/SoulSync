#!/usr/bin/env bash
# Install (or update) the SoulSync desktop app for the current user. No root needed.
#     packaging/install.sh            install
#     packaging/install.sh --uninstall
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/soulsync/app"
BIN="$HOME/.local/bin/soulsync"
DESKTOP="${XDG_DATA_HOME:-$HOME/.local/share}/applications/io.github.soulsync.SoulSync.desktop"
ICON="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/scalable/apps/io.github.soulsync.SoulSync.svg"

if [ "${1:-}" = "--uninstall" ]; then
    rm -rf "$APP_DIR" "$BIN" "$DESKTOP" "$ICON"
    echo "SoulSync removed. Settings in ~/.config/soulsync and the keyring entries were kept."
    exit 0
fi

python3 - <<'PY'
import gi
gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: F401
PY

mkdir -p "$APP_DIR" "$(dirname "$BIN")" "$(dirname "$DESKTOP")" "$(dirname "$ICON")"
rm -rf "$APP_DIR/soulsync"
cp -r "$ROOT/client/soulsync" "$APP_DIR/"
find "$APP_DIR" -name '__pycache__' -prune -exec rm -rf {} +
cat > "$BIN" <<SH
#!/bin/sh
PYTHONPATH="$APP_DIR\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m soulsync "\$@"
SH
chmod +x "$BIN"
# Absolute Exec path: graphical sessions often do not have ~/.local/bin on PATH, so a bare
# "soulsync" makes launchers fail with 'Failed to execute child process "soulsync"'.
case "$BIN" in *[[:space:]\"\'\\\`\$]*)
    echo "Refusing to write a desktop entry for an unusual path: $BIN" >&2; exit 1 ;;
esac
sed -e "s|^Exec=soulsync|Exec=$BIN|" -e "/^Exec=/i TryExec=$BIN" \
    "$ROOT/packaging/io.github.soulsync.SoulSync.desktop" > "$DESKTOP.tmp"
chmod 644 "$DESKTOP.tmp" && mv -f "$DESKTOP.tmp" "$DESKTOP"
install -m 644 "$ROOT/packaging/io.github.soulsync.SoulSync.svg" "$ICON"
command -v update-desktop-database >/dev/null && update-desktop-database -q "$(dirname "$DESKTOP")" || true
gtk-update-icon-cache -q -t "$(dirname "$(dirname "$(dirname "$ICON")")")" 2>/dev/null || true
echo "Installed. Launch 'SoulSync' from your app launcher or run: soulsync"
