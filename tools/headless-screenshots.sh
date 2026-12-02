# Render UI screenshots in a headless GNOME Shell with the in-memory demo drive.
# Usage: dbus-run-session -- tools/headless-screenshots.sh STEPS [FAKE_STATE] [OUT_DIR]
#   STEPS: comma-separated, see src/protondrive_client/ui/screenshot.py (e.g. home,list,dark)
#   FAKE_STATE: "", offline or signed-out
# Must run on a private session bus (dbus-run-session), never the desktop's own.
set -u
cd "$(dirname "$0")/.."
OUT="${3:-$PWD/build/screenshots}"
mkdir -p "$OUT"
S="$OUT"
export XDG_SESSION_TYPE=wayland
unset DISPLAY
gnome-shell --headless --wayland --no-x11 --virtual-monitor 1280x800 --wayland-display pdc-headless >$S/shell.log 2>&1 &
SHELL_PID=$!
for i in $(seq 1 100); do [ -S "$XDG_RUNTIME_DIR/pdc-headless" ] && break; sleep 0.2; done
[ -S "$XDG_RUNTIME_DIR/pdc-headless" ] || { echo "shell did not start"; tail -20 $S/shell.log; kill $SHELL_PID; exit 1; }
PDC_FAKE_STATE="${2:-}" PDC_FAKE_BACKEND=1 PYTHONPATH=src .venv/bin/python -m protondrive_client.service.main 2>$S/fsvc.log &
SVC=$!
sleep 1
WAYLAND_DISPLAY=pdc-headless GDK_BACKEND=wayland PYTHONPATH=src \
  PDC_SCREENSHOT=$OUT/shot PDC_SCREENSHOT_STEPS="$1" PDC_SCREENSHOT_DELAY_MS=1800 \
  XDG_STATE_HOME=$S/state timeout 90 .venv/bin/python -m protondrive_client.ui.main 2>$S/ui.log
echo "ui exit: $?"
kill $SVC $SHELL_PID 2>/dev/null; wait 2>/dev/null
