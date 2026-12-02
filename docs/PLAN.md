# Implementation plan

Each phase ends with something working and tested, followed by a check-in before the next.

| Phase | Status |
|---|---|
| 0. Project setup | ✅ done |
| 1. CLI wrapper and job queue | ✅ done |
| 2. Metadata cache and config | ✅ done |
| 3. Background service and D-Bus API | ✅ done |
| 4. UI browsing (read-only) | ✅ done |
| 5. File operations and transfers | ✅ done |
| 6. Mirror engine | ✅ done |
| 7. Open/edit round-trip | ✅ done |
| 8. First-run setup and preferences | ✅ done |
| 9. .deb packaging | ✅ built; install test pending |
| 10. Hardening and docs | ✅ done |

## 0. Project setup
Repo layout, `pyproject.toml`, pytest, ruff, `Makefile`, vendored CLI pinned by version and
checksum, `docs/ARCHITECTURE.md`, `docs/CLI-NOTES.md`.
**Done when:** tests and lint run; docs committed.

## 1. CLI wrapper and job queue (no UI)
- `DriveBackend` interface; `ProtonCliBackend` (path escaping, typed JSON parsing, error
  classification, crash detection, mandatory conflict strategies, closed stdin, re-list after
  upload); `FakeBackend`.
- Progress parsing from a pseudo-terminal.
- Job queue: pool of 3, starts ≥ 1 s apart, retry on lock crash, four priorities, cancel.
- CLI version check.
- Tests: unit tests with saved samples; opt-in integration test of create → upload → revise →
  download → rename → trash → delete.
**Done when:** the integration test passes against a real account; 10 queued calls finish with
no lock crashes.

## 2. Metadata cache and config
SQLite node store with ID and path lookup; stale-while-revalidate with change notices; TOML
config; journal logging without personal data.
**Done when:** cached listings are instant, background refresh corrects them, and renames,
moves and deletes are applied correctly.

## 3. Background service and D-Bus API
`protondrive-syncd` owning queue and cache; the agreed methods and signals; online / offline /
needs-sign-in status; sign-in via `auth login`; notifications; development systemd unit and
D-Bus service file.
**Done when:** every method works from `busctl`/`gdbus` and progress signals arrive during a
transfer.

## 4. UI browsing (read-only)
Files-style window (sidebar, header bar, path bar, grid/list, filter), cache-first loading
with background subfolder fetch, status pages, sign-in bar, purple theme in light and dark.
**Check-in:** screenshots of the look before operations are added.

## 5. File operations and transfers
New folder, rename, move, trash, restore, delete, empty trash, download to…, Properties;
upload by button and drag-in; drag-out (mirror copy or temp download, *Download to…*
fallback); header-bar transfer ring with compact popover; completion messages.
**Done when:** every operation works end-to-end, including conflicts, going offline
mid-transfer and cancelling.

## 6. Mirror engine
Folder selection with estimated check time; first fill via recursive download into staging;
staged atomic updates with mtimes from metadata; read-only permissions; tiered checks;
restoring locally modified files; free-space check; Files bookmark; mirror state table.
**Done when:** after a scripted series of changes made in the web app, the mirror matches
Drive within the expected delays.

## 7. Open/edit round-trip
Edit cache, default-app launch, save watching, revision-checked upload, conflicted copies,
cleanup.
**Done when:** editing and saving in the default app produces a new revision; a simulated
conflict produces a conflicted copy.

## 8. First-run setup and preferences
Sign-in, mirror folder choice; preferences (mirror location and folders, check intervals,
parallel calls, header tint); About dialog with the unofficial-client note.

## 9. .deb packaging
debhelper + dh-python; system dependencies; bundled CLI with checksum check at build time and
Proton's license notice; desktop file, icon, metainfo, systemd user unit, D-Bus service file.
**Done when:** lintian passes cleanly; install, run, upgrade and remove all work, and removal
leaves user data and the mirror in place. Needs `debhelper`, `dh-python` and `lintian`
installed on the build machine.

## 10. Hardening and docs
Done: names starting with `-` (sent after `--`), long names in the mirror, local disk full,
unexpected CLI output, untested CLI version warning, sign-out and network loss during
transfers and mirror walks, a 3,000-file synthetic tree, full README.

Sign-out mid-transfer, network loss, CLI output changes, full disk, unusual names;
performance on a large synthetic tree; README (install, mirror behaviour, privacy note,
troubleshooting).

## Contingency: SDK-based engine
Only if the CLI proves too slow or unstable: a long-running helper using Proton's Drive SDK as
a second `DriveBackend` (browser-callback sign-in, session refresh, key unlocking, tree
events).
