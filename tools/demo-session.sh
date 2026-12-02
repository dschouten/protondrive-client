#!/usr/bin/env bash
# Run a command against the in-memory demo drive on a private session bus.
#
# Usage: dbus-run-session -- tools/demo-session.sh [FAKE_STATE] -- COMMAND...
#
# Safety: everything runs with temporary XDG directories, so the private bus can't
# D-Bus-activate a real (installed or dev-installed) service, and nothing can touch the
# user's real config, cache, mirror state or Files bookmarks. The demo service is
# started explicitly and we wait for it to own its name *without* activating anything.
set -euo pipefail
cd "$(dirname "$0")/.."
FAKE_STATE="${1:-}"; shift || true
[ "${1:-}" = "--" ] && shift
TMP="$(mktemp -d -t pdc-demo-session-XXXXXX)"
trap 'kill ${SVC:-} 2>/dev/null || true; rm -rf "$TMP"' EXIT
for v in XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME XDG_STATE_HOME; do
  mkdir -p "$TMP/$v"; export "$v=$TMP/$v"
done
export PYTHONPATH=src
NAME=io.github.protondriveclient.ProtonDriveClient.Daemon
PDC_FAKE_STATE="$FAKE_STATE" PDC_FAKE_BACKEND=1 .venv/bin/python -m protondrive_client.service.main \
  2>"$TMP/service.log" &
SVC=$!
for _ in $(seq 1 100); do
  if gdbus call -e -d org.freedesktop.DBus -o /org/freedesktop/DBus \
       -m org.freedesktop.DBus.NameHasOwner "$NAME" 2>/dev/null | grep -q true; then
    break
  fi
  sleep 0.1
done
"$@"
