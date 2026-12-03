# proton-drive CLI behaviour

Observed with `cli-drive@0.9.0+75612299` (Drive SDK `js@0.22.2`). The CLI's JSON shape,
error text and progress text are **not** a documented stable interface; re-check these notes
whenever the pinned version in `vendor/` changes.

## REPL mode (used for all metadata commands)

Running `proton-drive` with **no arguments** starts a REPL that keeps one session open:

- It prints the prompt `proton-drive> ` on stdout, reads one command per line, writes the
  command's output, then prints the prompt again. The prompt marks the end of each output.
- Lines are split like a POSIX shell: single quotes are literal, double quotes allow `\"`.
  Arguments are sent single-quoted (`'` becomes `'"'"'`), so `\/` escapes survive.
  Arguments containing newlines can't be sent.
- Ordinary errors go to stderr and the REPL continues. Fatal errors (e.g. network
  `TypeError: Unable to connect`) print a stack trace and **end the process**; it must be
  restarted.
- `exit`/`quit` or EOF ends it (exit code 2).
- Each command takes **~0.2–0.4 s** instead of 2–5 s for a fresh process. Startup to the
  first prompt is only ~0.1 s, but **each session's first request to the server costs
  ~1.5–2 s** (session and key setup), so the service warms idle sessions up with one cheap
  `fs info /my-files` before the user needs them. A full walk of ~50 folders took 53 s instead of 188 s.
- Results reflect remote changes immediately (listings query the server); changes made by
  other processes or devices show up on the next command.
- Only transfer commands can prompt (conflict resolution), which would read the *next*
  command as the answer. Transfers therefore never run in the REPL.

## Invocation

- Paths are POSIX-style. `/` lists top-level sections (`/my-files`, `/shared-with-me`,
  `/trash`, `/devices`, `/shared-by-me`, `/albums`, `/photos`, …); the root folder is
  `/my-files`.
- A `/` inside a name is escaped as `\/`.
- **Any segment that looks like a node UID is looked up directly** by UID, regardless of
  its position (`/my-files/<uid>` works for a node at any depth). The client addresses
  nodes this way everywhere except Trash.
- Trash only resolves **names**: `/trash/<uid>` fails with `Trashed node not found`.
- `-j/--json` gives JSON on stdout. Short command names work (`fs ls`).
- `fs list` accepts exactly **one** path. There is no recursive listing.
- Positional arguments that start with `-` (a folder named `--help` or `-x`) are parsed as
  options unless preceded by `--`. The client always sends
  `group command [options] --json -- positionals…`.

## Output

- `fs list -j`: a JSON array of nodes. Useful fields:
  - `uid`, `parentUid`, `type` (`file` / `folder` / …), `name: {ok, value}`;
  - `creationTime`, `modificationTime`, `mediaType`, `totalStorageSize`;
  - files: `activeRevision.{uid, claimedSize, claimedModificationTime, storageSize}`;
  - trash entries add `trashTime`.
  - Nodes also carry author/owner email addresses; never log raw output.
- `fs info -j path`: one node with the same fields.
- `fs size -j path`: `{"size": <bytes>, "numberOfDescendants": <n>}`, computed in a single
  call regardless of tree size.
- `fs upload/download -j`: a summary only:
  `{"transferredItems", "transferredBytes", "skippedItems", "failedItems", "failures"}`.
  Folders count as items. **No node UID is returned.**
- `fs create-folder` and `fs rename` return the resulting node.
- `fs trash` / `fs delete` return `[{"uid", "ok"}]`.

## Errors

- Ordinary errors: a plain-text message on **stderr**, exit code 1
  (e.g. `Node not found: <name>`). No machine-readable error codes. Known messages:
  - not signed in: `You need to login first`
  - missing node: `Node not found: <name>`, `Trashed node not found`
  - network (a crash, on stdout): `TypeError: Unable to connect. Is the computer able to
    access the url?` with `code: "ConnectionRefused"` and similar
- Crashes (e.g. the lock error below): a stack trace on **stdout**, exit code 1, even with
  `--json`. Treat any non-JSON stdout as a crash.
- Usage errors print the usage text and exit 1.

## Timing and concurrency

- Each call costs roughly **2–5 s**, nearly all of it fixed per-process cost (session and
  network setup), not per item. Listing the static `/` section list takes < 0.1 s.
- Walking a tree of ~50 folders one call at a time took about 3 minutes.
- **Simultaneous process starts crash** with `SQLiteError: database is locked`
  (`SQLITE_BUSY_RECOVERY`) on the CLI's cache in `~/.cache/proton-drive-cli/`. Starts spaced
  ~0.7 s apart overlap fine, including a listing during a large upload. → Space starts ≥ 1 s
  and retry on this error.

## Change detection

- File revisions: uploading changed content creates a new `activeRevision.uid`; uploading
  identical content is skipped automatically (`skippedItems: 1`).
- Folder `modificationTime` does **not** change when children are added, changed or renamed,
  so it can't be used to skip unchanged subtrees.
- `claimedModificationTime` preserves the uploader's local file mtime to the millisecond,
  and `claimedSize` the exact size; the client uses both to confirm a revision is its own,
  because uploads return no revision ID.
- There is **no conditional upload** (only-if-revision-is-X) and **no command to list a
  file's past revisions**; `fs info` shows only the active revision.
- The CLI tracks event IDs internally (`~/.local/share/proton-drive-cli/events.json`) but
  exposes no change feed.

## Transfers

- Without a conflict strategy the CLI may prompt. Always pass `-f`/`-d` and close stdin.
  - upload files: `create-new-revision | rename | replace | skip`; folders: `merge | rename | replace | skip`
  - download files: `rename | remove | skip`; folders: `merge | rename | remove | skip`
- `fs download` takes a destination **folder** and keeps the remote name. Downloading a folder
  is recursive in one call; re-running with `-d merge -f skip` skips existing names (by name,
  not content).
- Downloads do **not** preserve modification time (local mtime = download time).
- `fs download` accepts many paths at once (UID paths from different folders) into one
  destination folder; each file keeps its Drive name, so names must be unique per call.
- Progress is printed only when stdout is a terminal **and `--json` is not given**, as
  redrawn blocks (every 80 ms) of a summary line and one line per active item:
  `ℹ Uploaded 0 | Queued 1` / `⠙ 30.10% big.bin (28.61 MiB)`. Items disappear from the block
  when finished.
- Transfers therefore run in a pseudo-terminal without `--json`, and the plain-text summary
  is parsed:

  ```
  Transfer summary:
    Uploaded: 2 items (5.72 MiB)
    Skipped: 1 items
    - name (uid)
    Failed: 1 items
    - name (uid): Error: message
  ```

## Sign-in and state

- `auth login` opens a browser (sign-in can complete on another device); with `--json` it
  prints `{"signInUrl": "..."}` so a GUI can offer the link. The session is stored in the OS
  secret store, independent of `XDG_*` directories.
- Crash reports and metrics follow the Proton account's telemetry setting.
- State: `~/.cache/proton-drive-cli/` (encrypted SQLite caches),
  `~/.local/share/proton-drive-cli/` (client ID, event cursors).
- `version` also reports whether a newer release exists.
