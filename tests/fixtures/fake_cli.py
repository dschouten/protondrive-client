#!/usr/bin/env python3
"""A stand-in for the proton-drive CLI, for testing the runner and CLI backend.

Behaviour is controlled by environment variables:
- FAKE_CLI_LOCK_FAILS=<n> with FAKE_CLI_STATE=<file>: crash with the SQLite lock error on
  the first n starts.
- FAKE_CLI_SIGNED_OUT=1: every command fails with "You need to login first".
"""

import json
import os
import shlex
import sys
import time

PROMPT = "proton-drive> "
NODE = {
    "uid": "A" * 22 + "~" + "B" * 22,
    "parentUid": "R" * 22 + "~" + "R" * 22,
    "name": {"ok": True, "value": "Notes.txt"},
    "type": "file",
    "mediaType": "text/plain",
    "creationTime": "2024-11-11T06:16:38.000Z",
    "modificationTime": "2024-11-11T06:16:54.000Z",
    "totalStorageSize": 100,
    "activeRevision": {
        "uid": "rev1",
        "claimedSize": 5,
        "claimedModificationTime": "2024-11-11T06:14:03.295Z",
    },
}
FOLDER = {
    "uid": "F" * 22 + "~" + "F" * 22,
    "parentUid": "R" * 22 + "~" + "R" * 22,
    "name": {"ok": True, "value": "Docs"},
    "type": "folder",
    "creationTime": "2024-11-11T06:16:38.000Z",
    "modificationTime": "2024-11-11T06:16:38.000Z",
}

LOCK_TRACE = """ 7 | export class SQLiteCache implements ProtonDriveCache<string> {
12 |         this.db.run(`PRAGMA journal_mode = WAL`);
SQLiteError: database is locked
      errno: 261,
       code: "SQLITE_BUSY_RECOVERY"

      at run (bun:sqlite:318:21)
      at new nS (src/cache/sqliteCache.ts:12:17)
"""


def maybe_lock_crash():
    fails = int(os.environ.get("FAKE_CLI_LOCK_FAILS", "0"))
    state = os.environ.get("FAKE_CLI_STATE")
    if not fails or not state:
        return
    from pathlib import Path

    sf = Path(state)
    n = int(sf.read_text()) if sf.exists() else 0
    sf.write_text(str(n + 1))
    if n < fails:
        print("=" * 47, file=sys.stderr)
        print(LOCK_TRACE)
        sys.exit(1)


def command(argv):
    """Returns (stdout_text, stderr_text)."""
    if os.environ.get("FAKE_CLI_SIGNED_OUT"):
        return "", "You need to login first"
    if "--" in argv:  # options before "--", positionals after (like the real CLI)
        i = argv.index("--")
        args = [a for a in argv[:i] if a not in ("-j", "--json")] + argv[i + 1 :]
    else:
        args = [a for a in argv if a not in ("-j", "--json")]
    if args[:2] == ["filesystem", "list"]:
        path = args[2]
        if path.endswith("weird"):
            return json.dumps({"unexpected": "shape"}), ""
        if path.endswith("diskfull"):
            return "", "Error: ENOSPC: No space left on device, write"
        if path.endswith("missing"):
            return "", "Node not found: missing"
        if path == "/":
            return json.dumps([{"path": "/my-files"}, {"path": "/trash"}]), ""
        return "[\n" + ",\n".join(json.dumps(n) for n in (FOLDER, NODE)) + "\n]", ""
    if args[:2] == ["filesystem", "info"]:
        return json.dumps(NODE), ""
    if args[:2] == ["filesystem", "size"]:
        return json.dumps({"size": 5, "numberOfDescendants": 2}), ""
    if args[:2] == ["filesystem", "rename"]:
        n = dict(NODE, name={"ok": True, "value": args[3]})
        return json.dumps(n), ""
    if args[:2] == ["filesystem", "trash"]:
        return json.dumps([{"uid": NODE["uid"], "ok": True}]), ""
    if args[:2] == ["filesystem", "delete"]:
        return json.dumps([{"uid": NODE["uid"], "ok": False, "error": "Node not found"}]), ""
    if args[:2] == ["filesystem", "crash"]:
        print("=" * 47, file=sys.stderr)
        print(
            "TypeError: Unable to connect. Is the computer able to access the url?\n"
            '  code: "ConnectionRefused"\n\n      at rot (src/cli/run.ts:93:13)'
        )
        sys.stdout.flush()
        sys.exit(1)
    if args[:2] in (["filesystem", "upload"], ["filesystem", "download"]):
        if sys.stdout.isatty():
            for pct in ("10.00", "55.50", "99.00"):
                sys.stdout.write(
                    "\x1b[?25l\x1b[1A\x1b[2K\r\x1b[1A\x1b[2K\r"
                    f"ℹ Uploaded 0 | Queued 1\n⠙ {pct}% big.bin (1.00 MiB)\n\x1b[?25h"
                )
                sys.stdout.flush()
                time.sleep(0.05)
            sys.stdout.write("\x1b[?25l\x1b[1A\x1b[2K\r\x1b[1A\x1b[2K\r\x1b[?25h")
        if "-j" not in argv and "--json" not in argv:
            verb = "Uploaded" if args[1] == "upload" else "Downloaded"
            if any(a.endswith("fail-me") for a in args):
                return (
                    f"Transfer summary:\n  {verb}: 0 items (0 B)\n  Failed: 1 items\n"
                    "  - fail-me: Error: Not enough storage quota"
                ), ""
            return (
                f"Transfer summary:\n  {verb}: 1 items (1.00 MiB)\n  Skipped: 1 items\n"
                "  - other.txt"
            ), ""
        if any(a.endswith("fail-me") for a in args):
            return json.dumps(
                {
                    "transferredItems": 0,
                    "transferredBytes": 0,
                    "skippedItems": 0,
                    "failedItems": 1,
                    "failures": [{"error": "Not enough storage quota"}],
                }
            ), ""
        return json.dumps(
            {
                "transferredItems": 1,
                "transferredBytes": 1048576,
                "skippedItems": 0,
                "failedItems": 0,
                "failures": [],
            }
        ), ""
    if args[:1] == ["version"]:
        return "Proton Drive CLI cli-drive@0.0-fake\n", ""
    if args[:2] == ["auth", "login"]:
        return json.dumps({"signInUrl": "https://example.invalid/login"}), ""
    if args[:1] == ["slow"]:
        time.sleep(float(args[1]))
        return "[]", ""
    return "", f"Unknown command {args}"


def main():
    maybe_lock_crash()
    if len(sys.argv) > 1:
        out, err = command(sys.argv[1:])
        if out:
            print(out)
        if err:
            print(err, file=sys.stderr)
            sys.exit(1)
        return
    # REPL mode
    while True:
        sys.stdout.write(PROMPT)
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            sys.exit(2)
        line = line.strip()
        if line in ("exit", "quit"):
            sys.exit(2)
        if not line:
            continue
        out, err = command(shlex.split(line))
        if out:
            sys.stdout.write(out + "\n")
        if err:
            sys.stderr.write(err + "\n")
            sys.stderr.flush()


if __name__ == "__main__":
    main()
