# proton-drive CLI behaviour

Observed with `cli-drive@0.9.0+75612299` (Drive SDK `js@0.22.2`). The CLI's JSON shape,
error text and progress text are **not** a documented stable interface; re-check these notes
whenever the pinned version in `vendor/` changes.

## Invocation

- Paths are POSIX-style. `/` lists top-level sections (`/my-files`, `/shared-with-me`,
  `/trash`, `/devices`, `/shared-by-me`, `/albums`, `/photos`, …); the root folder is
  `/my-files`.
- A `/` inside a name is escaped as `\/`. Where a name can't be decrypted or collides, the
  node UID can be used as a path segment.
- `-j/--json` gives JSON on stdout. Short command names work (`fs ls`).
- `fs list` accepts exactly **one** path. There is no recursive listing.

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
  (e.g. `Node not found: <name>`). No machine-readable error codes.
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
- `claimedModificationTime` preserves the uploader's local file mtime.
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
- Progress is printed only when stdout is a terminal, as redrawn lines like
  `Uploaded 0 | Queued 1` and `30.10% big.bin (28.61 MiB)`. With `--json` or a pipe, only the
  final summary appears.

## Sign-in and state

- `auth login` opens a browser (sign-in can complete on another device); the session is
  stored in the OS secret store.
- State: `~/.cache/proton-drive-cli/` (encrypted SQLite caches),
  `~/.local/share/proton-drive-cli/` (client ID, event cursors).
- `version` also reports whether a newer release exists.
