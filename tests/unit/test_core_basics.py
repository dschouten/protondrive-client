import pytest

from protondrive_client.core import errors as E
from protondrive_client.core import paths as P
from protondrive_client.core.models import Node, parse_time
from protondrive_client.core.progress import (
    ProgressParser,
    parse_size,
    parse_transfer_summary,
)

UID = "A" * 22 + "~" + "B" * 22
LONG_UID = "w" * 88 + "==" + "~" + "x" * 88 + "=="


# ------------------------------------------------------------------ paths


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/my-files/a/b", ["", "my-files", "a", "b"]),
        ("/my-files/foo\\/bar", ["", "my-files", "foo/bar"]),
        ("/", ["", ""]),
        ("/my-files/a\\b", ["", "my-files", "a\\b"]),
    ],
)
def test_split_segments(path, expected):
    assert P.split_segments(path) == expected


def test_join_round_trip():
    segs = ["my-files", "a/b", "c"]
    assert P.join_segments(segs) == "/my-files/a\\/b/c"
    assert [s for s in P.split_segments(P.join_segments(segs)) if s] == segs


def test_uid_detection():
    assert P.is_node_uid(UID)
    assert P.is_node_uid(LONG_UID)
    assert not P.is_node_uid("Documents")
    assert not P.is_node_uid("A" * 22)


def test_node_location_uses_uid_except_in_trash():
    assert P.node_location(P.MY_FILES, UID, "x") == f"/my-files/{UID}"
    assert P.node_location(P.TRASH, UID, "a/b") == "/trash/a\\/b"
    assert P.section_of("/trash/x") == "trash"
    assert P.section_of("/") == ""


def test_parent_and_child_path():
    assert P.parent_path("/my-files/a/b") == "/my-files/a"
    assert P.parent_path("/my-files") == "/"
    assert P.child_path("/my-files", "a/b") == "/my-files/a\\/b"


# ------------------------------------------------------------------ models


def test_node_from_cli_file():
    n = Node.from_cli(
        {
            "uid": UID,
            "parentUid": "p",
            "type": "file",
            "name": {"ok": True, "value": "x.txt"},
            "mediaType": "text/plain",
            "creationTime": "2024-11-11T06:16:38.000Z",
            "modificationTime": "2024-11-11T06:16:54.000Z",
            "totalStorageSize": 87,
            "activeRevision": {
                "uid": "r1",
                "claimedSize": 9,
                "claimedModificationTime": "2024-11-11T06:14:03.295Z",
            },
        }
    )
    assert n.name == "x.txt" and n.size == 9 and n.revision_uid == "r1"
    assert n.mtime == parse_time("2024-11-11T06:14:03.295Z")  # original mtime preferred
    assert not n.is_folder


def test_node_from_cli_undecryptable_folder():
    n = Node.from_cli({"uid": UID, "type": "folder", "name": {"ok": False, "error": "x"}})
    assert n.name is None and n.is_folder and "undecryptable" in n.display_name


def test_node_dict_round_trip():
    n = Node(uid=UID, type="file", name="a", size=3, location="/my-files/x")
    assert Node.from_dict(n.to_dict()) == n


# ------------------------------------------------------------------ errors


@pytest.mark.parametrize(
    "rc,out,err,kind",
    [
        (1, "", "You need to login first", "auth-required"),
        (1, "", "Node not found: does-not-exist", "not-found"),
        (
            1,
            "TypeError: Unable to connect. Is the computer able to access the url?\n"
            '  code: "ConnectionRefused"\n      at rot (src/cli/run.ts:93:13)',
            "",
            "network",
        ),
        (1, 'SQLiteError: database is locked\n code: "SQLITE_BUSY_RECOVERY"', "", "lock-busy"),
        (1, "Weird: thing\n      at x (y.ts:1:1)", "", "cli-crash"),
        (1, "", "Something unexpected", "error"),
    ],
)
def test_classify(rc, out, err, kind):
    e = E.classify(rc, out, err)
    assert e.kind == kind


def test_classify_keeps_useful_detail():
    e = E.classify(1, "", "Node not found: foo")
    assert e.detail == "Node not found: foo"
    assert E.NetworkError().retryable and not E.NotFound().retryable


# ------------------------------------------------------------------ progress


def _block(pct, name="big.bin", size="28.61 MiB", summary="Uploaded 0 | Queued 1"):
    return (
        f"\x1b[?25l\x1b[1A\x1b[2K\r\x1b[1A\x1b[2K\rℹ {summary}\n⠙ {pct}% {name} ({size})\n\x1b[?25h"
    )


def test_parse_size():
    assert parse_size("28.61 MiB") == int(28.61 * 1024**2)
    assert parse_size("512 B") == 512
    assert parse_size("??") is None


def test_progress_single_file():
    p = ProgressParser()
    p.feed(_block("30.10"))
    s = p.feed(_block("72.04"))
    assert s is not None and abs(s.fraction - 0.7204) < 1e-3
    assert s.summary == "Uploaded 0 | Queued 1"


def test_progress_multiple_files_and_completion():
    total = 2 * 1024**2
    p = ProgressParser(total_bytes=total)
    p.feed("ℹ Uploaded 0 | Queued 2\n⠙ 50.00% a.bin (1.00 MiB)\n⠙ 0.00% b.bin (1.00 MiB)\n")
    # a.bin finished: the next block only shows b.bin
    p.feed("ℹ Uploaded 1 | Queued 1\n⠙ 50.00% b.bin (1.00 MiB)\n")
    s = p.feed("ℹ Uploaded 1 | Queued 1\n⠙ 60.00% b.bin (1.00 MiB)\n")
    assert abs(s.fraction - 0.8) < 1e-3
    assert list(s.active) == ["b.bin"]


def test_progress_collects_summary_text():
    p = ProgressParser()
    p.feed(_block("99.00"))
    p.feed(
        "\x1b[?25l\x1b[1A\x1b[2K\r\x1b[?25hTransfer summary:\r\n  Uploaded: 1 items (1.00 MiB)\r\n"
    )
    p.finish()
    assert p.other_text() == "Transfer summary:\nUploaded: 1 items (1.00 MiB)"


def test_parse_transfer_summary():
    text = (
        "Transfer summary:\n  Uploaded: 2 items (5.72 MiB)\n  Skipped: 1 items\n  - a.txt (uid)\n"
        "  Failed: 1 items\n  - b: c.txt (uid): Error: Not enough storage quota\n"
    )
    d = parse_transfer_summary(text)
    assert d["transferredItems"] == 2 and d["transferredBytes"] == int(5.72 * 1024**2)
    assert d["skippedItems"] == 1 and d["failedItems"] == 1
    assert d["failures"] == [{"error": "b: c.txt (uid): Error: Not enough storage quota"}]
    assert parse_transfer_summary("garbage") is None


def test_progress_unknown_sizes_are_indeterminate():
    p = ProgressParser()
    s = p.feed("ℹ Downloaded 0 | Queued 1\n⠙  thing (unknown)\n")
    assert s is not None and s.fraction is None
