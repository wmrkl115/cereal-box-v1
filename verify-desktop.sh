#!/usr/bin/env bash
# Verify the installed entries without starting a run.
set -euo pipefail
HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
APPS="$HOME/.local/share/applications/deepseek-cereal-box.desktop"
DESKTOP="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")/deepseek-cereal-box.desktop"
test -f "$APPS"
test -f "$DESKTOP"
test -x "$DESKTOP"
grep -q "^Exec=$HERE/cereal-box$" "$APPS"
grep -q "^Path=$HERE$" "$APPS"
grep -q "^Icon=manager-ai$" "$APPS"
command -v desktop-file-validate >/dev/null 2>&1 && desktop-file-validate "$APPS"
python3 - <<'PY'
from gi.repository import Gio
apps = [a for a in Gio.AppInfo.get_all() if a.get_id() == 'deepseek-cereal-box.desktop']
assert apps, 'deepseek-cereal-box.desktop not listed in application database'
app = apps[0]
print('menu entry:', app.get_id(), '|', app.get_name(), '|', app.get_executable())
PY
echo "PASS: DeepSeek Cereal Box desktop/menu entry points to $HERE"
