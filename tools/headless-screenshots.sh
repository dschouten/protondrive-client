#!/usr/bin/env bash
# Render UI screenshots in a headless GNOME Shell with the in-memory demo drive.
# Usage: dbus-run-session -- tools/headless-screenshots.sh  (the shell gets its own bus)
#        STEPS [FAKE_STATE] [OUT_DIR]
#   STEPS: comma-separated, see src/protondrive_client/ui/screenshot.py (e.g. home,list,dark)
#   FAKE_STATE: "", offline or signed-out
set -euo pipefail
cd "$(dirname "$0")/.."
STEPS="$1"; FAKE_STATE="${2:-}"; OUT="${3:-$PWD/build/screenshots}"
mkdir -p "$OUT"
export XDG_SESSION_TYPE=wayland
unset DISPLAY
gnome-shell --headless --wayland --no-x11 --virtual-monitor 1280x800 \
  --wayland-display pdc-headless >"$OUT/shell.log" 2>&1 &
SHELL_PID=$!
trap 'kill $SHELL_PID 2>/dev/null || true' EXIT
for _ in $(seq 1 100); do [ -S "$XDG_RUNTIME_DIR/pdc-headless" ] && break; sleep 0.2; done
[ -S "$XDG_RUNTIME_DIR/pdc-headless" ] || { echo "gnome-shell did not start"; exit 1; }
tools/demo-session.sh "$FAKE_STATE" -- env WAYLAND_DISPLAY=pdc-headless GDK_BACKEND=wayland \
  PDC_SCREENSHOT="$OUT/shot" PDC_SCREENSHOT_STEPS="$STEPS" \
  PDC_SCREENSHOT_DELAY_MS="${PDC_SCREENSHOT_DELAY_MS:-1800}" \
  timeout 120 .venv/bin/python -m protondrive_client.ui.main 2>"$OUT/ui.log"
