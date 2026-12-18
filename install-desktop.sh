#!/usr/bin/env bash
# Install (or repoint) the "DeepSeek Cereal Box" desktop icon and menu entry
# for this Cereal Box folder. Idempotent.
set -euo pipefail
HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
APP_DIR="${CEREAL_BOX_APP_DIR:-$HERE}"
APP_DIR="$(cd "$APP_DIR" && pwd)"
if [[ ! -f "$APP_DIR/cereal_box_gui.py" || ! -f "$APP_DIR/init.py" ]]; then
  echo "Cereal Box components not found in $APP_DIR" >&2
  exit 1
fi
chmod +x "$APP_DIR/cereal-box" "$APP_DIR/cereal_box_gui.py" 2>/dev/null || true

ICON_ROOT="$HOME/.local/share/icons/hicolor"
install -Dm644 "$HERE/assets/manager-ai.svg" "$ICON_ROOT/scalable/apps/manager-ai.svg"
for size in 16 24 32 48 64 128 256; do
  install -Dm644 "$HERE/assets/manager-ai-${size}.png" "$ICON_ROOT/${size}x${size}/apps/manager-ai.png"
done

DESKTOP_FILE="$(mktemp --suffix=.desktop)"
trap 'rm -f "$DESKTOP_FILE"' EXIT
cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=DeepSeek Cereal Box
GenericName=Cereal Box
Comment=Open the newest Cereal Box station (cereal-box-upgrade)
Exec=$APP_DIR/cereal-box
Path=$APP_DIR
Icon=manager-ai
Terminal=false
Categories=Office;
Keywords=DeepSeek;Cereal Box;CerealBox;Manager AI;DSH;AI;workers;upgrade;
StartupNotify=true
StartupWMClass=Tk
EOF
if command -v desktop-file-validate >/dev/null 2>&1; then
  desktop-file-validate "$DESKTOP_FILE"
fi

APPS_DIR="$HOME/.local/share/applications"
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
mkdir -p "$APPS_DIR" "$DESKTOP_DIR"
install -m 644 "$DESKTOP_FILE" "$APPS_DIR/deepseek-cereal-box.desktop"
install -m 755 "$DESKTOP_FILE" "$DESKTOP_DIR/deepseek-cereal-box.desktop"
# Remove the old Manager AI entry so a launcher search cannot open the old copy.
rm -f "$APPS_DIR/manager-ai.desktop" "$DESKTOP_DIR/manager-ai.desktop"
if command -v gio >/dev/null 2>&1; then
  gio set -t string "$DESKTOP_DIR/deepseek-cereal-box.desktop" metadata::trusted true >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
fi
echo "Installed DeepSeek Cereal Box launcher: $APPS_DIR/deepseek-cereal-box.desktop"
echo "Desktop icon:                           $DESKTOP_DIR/deepseek-cereal-box.desktop"
echo "Exec:                           $APP_DIR/cereal-box"
