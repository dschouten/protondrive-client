#!/usr/bin/env bash
# Run a command (normally the UI) against the in-memory demo drive on a private bus.
#
# Usage: tools/demo-session.sh [FAKE_STATE] -- COMMAND...
#
# Safety: the private D-Bus daemon and the demo service run with temporary XDG
# directories, so the bus can't activate a real (installed or dev-installed) service and
# nothing can write the user's real config, cache, mirror state or Files bookmarks. The
# command itself (the UI) keeps the real data/config dirs read-only-in-practice so it uses
# the user's GTK theme and icons; only its state dir is temporary.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -z "${PDC_DEMO_INNER:-}" ]; then
  TMP="$(mktemp -d -t pdc-demo-session-XXXXXX)"
  mkdir -p "$TMP/bus"
  export PDC_REAL_DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
  export PDC_REAL_DATA_DIRS="${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
  export PDC_REAL_CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
  trap 'rm -rf "$TMP"' EXIT
  PDC_DEMO_INNER=1 PDC_DEMO_TMP="$TMP" XDG_DATA_HOME="$TMP/bus" XDG_DATA_DIRS="$TMP/bus" \
    dbus-run-session -- "$0" "$@"
  exit $?
fi

FAKE_STATE="${1:-}"; shift || true
[ "${1:-}" = "--" ] && shift
TMP="$PDC_DEMO_TMP"
for v in XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME XDG_STATE_HOME; do mkdir -p "$TMP/$v"; done
export PYTHONPATH=src
NAME=io.github.protondriveclient.ProtonDriveClient.Daemon
env XDG_CONFIG_HOME="$TMP/XDG_CONFIG_HOME" XDG_CACHE_HOME="$TMP/XDG_CACHE_HOME" \
    XDG_DATA_HOME="$TMP/XDG_DATA_HOME" XDG_STATE_HOME="$TMP/XDG_STATE_HOME" \
    PDC_FAKE_STATE="$FAKE_STATE" PDC_FAKE_BACKEND=1 \
    .venv/bin/python -m protondrive_client.service.main 2>"$TMP/service.log" &
SVC=$!
trap 'kill $SVC 2>/dev/null || true' EXIT
for _ in $(seq 1 100); do
  if gdbus call -e -d org.freedesktop.DBus -o /org/freedesktop/DBus \
       -m org.freedesktop.DBus.NameHasOwner "$NAME" 2>/dev/null | grep -q true; then
    break
  fi
  sleep 0.1
done
env XDG_DATA_HOME="$PDC_REAL_DATA_HOME" XDG_DATA_DIRS="$PDC_REAL_DATA_DIRS" \
    XDG_CONFIG_HOME="$PDC_REAL_CONFIG_HOME" XDG_STATE_HOME="$TMP/XDG_STATE_HOME" "$@"
