# Architecture

protondrive-client is an unofficial GNOME client for Proton Drive. It has two parts:

- an **explorer UI** that looks and behaves like a stripped-down GNOME Files, through
  which all changes to Drive are made;
- a **read-only local mirror** of selected Drive folders, so the Files app and other
  applications' Open dialogs can reach Drive files as ordinary local files.

Both are built on Proton's official `proton-drive` CLI, which is bundled with the app.

```
 ┌──────────────────────────┐      D-Bus (session bus)      ┌─────────────────────────────────────┐
 │  protondrive-client (UI) │ ◄───────────────────────────► │  protondrive-syncd (user service)   │
 │  GTK4 / libadwaita       │   method calls + signals      │                                     │
 │  • browser, DnD, ops     │                               │  ┌───────────┐  ┌────────────────┐  │
 │  • transfer indicator    │                               │  │ Job queue │  │ Mirror engine  │  │
 │  • open/edit round-trip  │                               │  └─────┬─────┘  └───────┬────────┘  │
 └────────────┬─────────────┘                               │        ▼                ▼           │
              │ read-only file URIs                         │  ┌──────────────────────────────┐   │
              ▼                                             │  │ Metadata cache (SQLite)      │   │
     ~/ProtonDrive  (read-only mirror) ◄── writes ──────────│  └──────────────────────────────┘   │
       ▲         ▲                                          │  ┌──────────────────────────────┐   │
   Files app   other apps' Open dialogs                     │  │ DriveBackend interface       │   │
                                                            │  │  └ ProtonCliBackend ─────────┼───┼──► proton-drive CLI ──► Proton
                                                            │  └──────────────────────────────┘   │   (bundled; session kept
                                                            └─────────────────────────────────────┘    in the GNOME Keyring)
```

Rejected alternatives: a FUSE/virtual-filesystem mount (CLI latency of seconds per call
makes `stat`/`readdir` unusable and risks freezing other apps) and two-way folder sync
(conflict handling and local change detection are the hardest parts of a sync engine;
writes go through the UI instead, where errors and conflicts can be shown).

Identifiers: app ID `io.github.protondriveclient.ProtonDriveClient` (window, desktop file,
icon). The service can't share it (GTK claims the app ID on the bus for the window), so it
uses bus name and interface `io.github.protondriveclient.ProtonDriveClient.Daemon`, object
path `/io/github/protondriveclient/ProtonDriveClient/Daemon`.

## Package layout

| Package | Contents |
|---|---|
| `protondrive_client.core` | Backend interface, CLI wrapper, job queue, metadata cache, config. |
| `protondrive_client.service` | `protondrive-syncd`: D-Bus API, status, notifications. |
| `protondrive_client.mirror` | Read-only mirror engine. |
| `protondrive_client.ui` | `protondrive-client`: the GTK4/libadwaita window. |

## 1. Core library

### Backend interface

`DriveBackend` is an abstract interface: list, info, size, download, upload, mkdir, rename,
move, trash, restore, delete, empty trash, sign-in status. Nothing outside this layer knows a
CLI exists, so a different engine can replace it (see *Contingency* below).

- `ProtonCliBackend` drives the CLI in two ways:
  - **metadata and quick changes** (list, info, size, mkdir, rename, move, trash, restore,
    delete) go to a small pool of persistent **REPL workers** (`proton-drive` with no
    arguments): one session, ~0.2–0.4 s per command instead of 2–5 s per process;
  - **transfers, empty-trash and sign-in** run as one-shot processes, transfers inside a
    pseudo-terminal so the CLI prints progress.

  It must handle these CLI behaviours (details in [CLI-NOTES.md](CLI-NOTES.md)):
  - items are addressed by **path**; the client uses UID paths (`/my-files/<uid>`, valid at
    any depth) everywhere except Trash, which only resolves names (`/` escaped as `\/`);
  - errors are plain text on stderr with exit code 1; crashes print stack traces to stdout,
    so any non-JSON stdout counts as a crash; errors are classified by matching known messages;
  - a conflict strategy is **always** passed and stdin is closed, so the CLI never waits on
    a prompt;
  - uploads report only counts, so the destination folder is re-listed to learn the new ID;
  - progress is only printed to a terminal and never with `--json`, so transfers run in a
    pseudo-terminal without `--json`; the progress lines and the plain-text summary are
    parsed; all other calls use `--json`;
  - a REPL worker dies on fatal errors (e.g. network loss) and is restarted on next use;
  - the CLI version is checked at startup, with a warning if its JSON looks unfamiliar.
- `FakeBackend` is an in-memory drive for tests.

CLI location, in order: `PDC_CLI` environment variable (development), then the bundled
`/usr/lib/protondrive-client/proton-drive`.

### Job queue

- Two resources: **REPL workers** (default 2) and **one-shot processes** (default 2
  transfers, plus one slot reserved for sign-in). Process starts are spaced at least **1 s**
  apart, because simultaneous starts crash on the CLI's internal database lock; a lock
  crash is retried automatically.
- Four priorities: **browsing > file operations > transfers > background sync**. Per-priority
  limits keep background sync from ever occupying every REPL worker, and transfers never use
  REPL workers, so browsing stays responsive.
- Pending duplicate requests (e.g. two refreshes of the same folder) are merged.
- Cancelling terminates the CLI process. Retries use backoff.

### Metadata cache

SQLite in `~/.cache/protondrive-client/` (directory mode 0700): files and folders with ID,
parent, name, type, size, times, revision ID, last seen, and when each folder was last
listed. Lookups by ID or path. The UI draws from the cache immediately and refreshes in the
background ("stale while revalidate").

### Config and logging

`~/.config/protondrive-client/config.toml`. Logs go to the systemd journal and never contain
file contents, tokens or account email addresses; file names in logs can be turned off.

## 2. Background service: `protondrive-syncd`

**Per user, never root.** The Proton session belongs to a user, so the service is a systemd
*user* service: one instance per logged-in user, running as that user, using that user's
CLI session from their own keyring. All state lives under the user's home: config in
`~/.config/protondrive-client`, cache and edit copies in `~/.cache/protondrive-client`,
mirror state in `~/.local/share/protondrive-client`, the mirror in `~/ProtonDrive`. The
package installs no system services and runs no maintainer scripts.

A systemd user service, also started on demand through D-Bus activation. It is the **only**
process that runs the CLI and writes the cache. Transfers continue after the window is
closed, and notifications come from one place.

**D-Bus API**

- Methods: `List`, `Refresh`, `Upload`, `Download`, `Mkdir`, `Rename`, `Move`, `Trash`,
  `Restore`, `Delete`, `EmptyTrash`, `OpenForEdit`, `CancelJob`, `SyncNow`, `GetStatus`.
- Methods: `GetStatus`, `List`, `Refresh`, `Size`, `Mkdir`, `Rename`, `Move`, `Trash`,
  `Restore`, `Delete`, `EmptyTrash`, `Upload`, `Download`, `OpenForEdit`, `SignIn`,
  `CancelJob`, `GetJobs`, `GetConfig`, `SetConfig`, `GetMirrorStatus`, `MirrorPath`,
  `MirrorPaths`, `SyncNow`. The service is the only writer of the config file.
- Signals: `StatusChanged` (starting / online / offline / signed-out / signing-in / error),
  `NodesChanged(location)` (`*` = everything), `ListFailed(location, kind, message)`,
  `JobAdded`, `JobProgress`, `JobFinished` (with `result`, e.g. the local path for
  `OpenForEdit`), `Notice(title, body)`, `MirrorChanged`, `ConfigChanged`.
- After every change the service refreshes the affected listings (found through the cache:
  which listings contain the node, and its parent folder), so the UI updates by itself.
- Offline: the service probes every 30 s and announces `NodesChanged("*")` when back.
- Desktop notifications are sent only when the window isn't running (transfer finished
  after the window was closed; sign-in needed).

**Sign-in** runs the CLI's browser-based `auth login`. The app never sees credentials;
the CLI keeps its session in the GNOME Keyring.

### Mirror engine (read-only, Drive → local)

The CLI has no recursive listing and no change feed, folder modification times do not change
when their contents change, and each call costs a few seconds. A full walk therefore costs
roughly 4 s per folder, so checks are tiered:

| Kind of change | Detection | Delay |
|---|---|---|
| Made through protondrive-client | Known directly | Immediate |
| Files added, deleted or resized elsewhere | `fs size` per mirrored folder every 5 min; a change in total size or item count triggers a full check of that folder | ≤ 5 min |
| Same-size edits elsewhere | Rolling sweep: each quick check whose totals are unchanged also re-lists the next 10 folders (shallow; configurable in Preferences), so every folder is rechecked every ⌈folders ÷ 10⌉ quick checks | ≈ 5 min × ⌈folders ÷ 10⌉ |
| Renames, moves elsewhere (and anything missed) | Full walk on startup, on *Sync now* and every 2 h | ≤ 2 h |

- **Scope:** user-selected Drive folders mirrored into `~/ProtonDrive` (configurable). The
  settings page shows an estimated check time for the selection.
- **Downloads:** files are fetched in batches of up to 40 per CLI call (names unique within
  a batch) into a staging area inside the mirror folder, then renamed into place. The first
  fill is just a walk where every file is new.
- **Partial walks:** changes made through the app refresh just the affected folder's subtree
  (debounced a few seconds), so uploads appear in the mirror almost immediately.
- **Local names:** `/` in Drive names becomes `∕`; duplicate names in one folder get a short
  UID suffix; undecryptable names are skipped.
- **Updates:** changes are matched by ID and revision, so a remote rename becomes a local
  rename. Files download into a staging area on the same filesystem and are renamed into
  place (never half-written). Modification times are set from Drive metadata, because the
  CLI does not preserve them.
- **Read-only:** files 0444, folders 0555. A locally modified file is restored on the next
  check, with a notification pointing to *Edit in protondrive-client*. Nothing is ever
  uploaded from the mirror.
- Free-space check before large downloads; a Files sidebar bookmark on first run.

### Open/edit round-trip

`OpenForEdit` downloads the file to `~/.cache/protondrive-client/edit/<id>/<name>`, records
its revision, and the UI opens it in the default app. The copy is polled; a few seconds
after the last save it is uploaded.

**Overlapping writes.** Drive (through the CLI) has no conditional upload ("only if the
revision is still X") and no way to list a file's past revisions, so the client uses an
optimistic check plus verification:

1. Everything local is prepared first; then the current revision is compared with the one
   the copy started from, as the last step before the upload starts (on a warm session).
2. If it changed, the save is uploaded as `name (conflicted copy <date>).ext` instead.
3. Otherwise the save is uploaded as a new revision, and the file is read again: the current
   revision must be ours (matching claimed size and original modification time, which the
   CLI keeps to the millisecond; an identical-content save is skipped by the CLI and counts
   as ours). If another device's save replaced it in that moment, ours is also saved as a
   conflicted copy ("superseded").
4. In both cases the user is notified, and later saves follow the conflicted copy.

What remains: a save from another device landing in the seconds between step 1 and our
upload committing (mostly the upload process's own start-up) becomes an older revision under
ours. Nothing is lost (Drive keeps version history) but it isn't flagged. Closing this would
need conditional uploads in Proton's CLI/SDK.

Saves of the same file on one machine are serialised (one upload at a time, after the file
has stopped changing for 3 s). Idle edit copies are cleaned up after a week.

## 3. UI: `protondrive-client`

Goal: look and behave like a stripped-down GNOME Files; the purple accent tells them apart.

- **Sidebar:** My files, Shared with me, Trash.
- **Header bar:** back/forward, path bar (`Ctrl+L` to type a path), search, list/grid toggle,
  main menu.
- **Content:** grid by default, list as alternative, filter by typing; Files' keyboard
  shortcuts (`F2`, `Delete`, `Ctrl+Shift+N`, `Alt+←/→`) and context-menu wording.
- **States:** GNOME status pages for empty folder, offline, signed out, first run; a slim
  "sign in again" bar so the cache can still be browsed.
- **Speed:** cached folders open instantly with a spinner in the path bar while refreshing;
  subfolders of the open folder are fetched in the background at low priority.
- **Operations:** New Folder, Upload Files/Folder, Download To…, Rename (F2), Move To…
  (Drive folder picker), Move to Trash (Delete, with Undo), Restore, Delete Permanently
  (Shift+Delete, confirmed), Empty Trash (confirmed), Properties (Alt+Return). Right-click
  and long-press menus follow Files' wording and order.
- **Drag in** uploads, including onto a folder; dragging items onto a folder inside the app
  moves them. **Drag out** to Files or other apps offers the mirror copy, so it works for
  mirrored items; for others, use *Download To…* (GTK needs the file to exist when the drag
  starts, and delayed downloads during a drag aren't reliable on Wayland).
- **Opening files:** double-click opens a private edit copy in the default app; saves go back
  to Drive as new revisions (see *Open/edit round-trip*).
- **First run:** a welcome dialog to sign in and optionally choose folders to mirror.
- **Preferences:** mirror location and folders (with estimated check time), check intervals,
  Sync Now, parallel transfers, header tint, account status.
- **Transfers:** one small progress ring in the header bar, present only while something is
  running. It opens a compact popover with one line per transfer (name, thin progress bar,
  cancel). Errors turn the ring into a warning icon with Retry in the popover. Completion
  shows a short message at the bottom of the window. Zero space when idle.
- **Colour:** Proton purple #6D4AFF (the widely cited brand value; Proton publishes no
  official hex) as the accent: selection, sidebar, suggested buttons, progress, focus rings.
  Purple folder icons; optional subtle header tint; #A996FF for accent text in dark mode
  (contrast 6.7:1). The stylesheet is loaded one level above USER priority, because a theme
  installed in `~/.config/gtk-4.0/gtk.css` would otherwise replace the accent; it only sets
  accent-related rules, so the rest of the user's theme applies.
- **Branding:** an original purple icon, not Proton's logo. The About dialog states that this
  is an unofficial client.

## 4. Packaging

A `.deb` built with debhelper and dh-python.

- Depends: `python3-gi`, `gir1.2-gtk-4.0`, `gir1.2-adw-1`, `python3 (>= 3.12)`.
- Ships: `/usr/bin/protondrive-client`, `/usr/bin/protondrive-syncd`, desktop file, icons,
  AppStream metainfo, systemd user unit, D-Bus service file, and the **bundled CLI** at
  `/usr/lib/protondrive-client/proton-drive` with Proton's MIT license notice.
- The CLI binary is pinned by version and SHA-256 in `vendor/`; the build refuses a mismatch.
- No maintainer scripts touch user sessions; the service starts on demand.

## 5. Security and privacy

- No credentials are handled by the app.
- Cache and edit directories are 0700.
- The mirror holds **decrypted** copies of files on local disk; full-disk or home-directory
  encryption is recommended.
- Logs never contain file contents, tokens or account email addresses.

## 6. Testing

- Unit tests of core and mirror logic against `FakeBackend`, with saved CLI output samples
  (personal data removed) in `tests/fixtures/`.
- Opt-in integration tests (`make test-integration`, `PDC_INTEGRATION=1`) against a real
  account, confined to a dedicated test folder that is deleted afterwards.
- D-Bus smoke tests; manual UI checklist.

## Contingency: SDK-based engine

If the CLI proves too slow in practice, breaks repeatedly across updates, or real-time mirror
updates become a requirement, a long-running helper using Proton's Drive SDK directly would be
added as a second `DriveBackend`. Sign-in uses Proton's browser callback; the helper keeps the
session alive, unlocks keys from the callback payload, and subscribes to tree events. Nothing
above the backend interface changes.
