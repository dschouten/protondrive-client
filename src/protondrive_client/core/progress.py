"""Parse the CLI's terminal progress display into overall progress.

On a TTY the CLI redraws a block every 80 ms (see docs/CLI-NOTES.md)::

    ℹ Uploaded 0 | Queued 1
    ⠙ 72.04% big.bin (28.61 MiB)

It moves the cursor up with ESC[1A and erases lines with ESC[2K. We strip control
sequences, split into lines, and track the active items of the latest block. Items
that disappear from the block are treated as finished.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_ITEM_RE = re.compile(r"^\S\s+(\d+(?:\.\d+)?)%\s+(.+?)\s+\(([^()]*)\)\s*$")
_SUMMARY_RE = re.compile(r"^ℹ\s+(.*)$")
_SIZE_RE = re.compile(r"^\s*([\d.]+)\s*([KMGTP]?i?B|B|bytes?)\s*$", re.I)
_UNITS = {
    "b": 1,
    "byte": 1,
    "bytes": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
    "pib": 1024**5,
}


def parse_size(text: str) -> int | None:
    m = _SIZE_RE.match(text)
    if not m:
        return None
    factor = _UNITS.get(m.group(2).lower())
    return int(float(m.group(1)) * factor) if factor else None


@dataclass
class ProgressState:
    fraction: float | None  # None = unknown (show indeterminate)
    summary: str
    active: dict[str, float] = field(default_factory=dict)  # name -> percent


class ProgressParser:
    """Feed raw terminal bytes; read ``state`` for the latest overall progress.

    ``total_bytes`` (if known up front) gives an accurate overall fraction; otherwise
    sizes shown by the CLI are used.
    """

    def __init__(self, total_bytes: int | None = None):
        self.total_bytes = total_bytes or None
        self._buf = ""
        self._active: dict[str, tuple[float, int | None]] = {}
        self._done_bytes = 0
        self._summary = ""
        self._block: set[str] | None = None
        self.other_lines: list[str] = []

    def feed(self, data: bytes | str) -> ProgressState | None:
        """Process a chunk; returns the new state if a progress line was seen."""
        if isinstance(data, bytes):
            data = data.decode("utf-8", "replace")
        self._buf += data
        changed = False
        while True:
            idx = min(
                (i for i in (self._buf.find("\n"), self._buf.find("\r")) if i >= 0), default=-1
            )
            if idx < 0:
                break
            line, self._buf = self._buf[:idx], self._buf[idx + 1 :]
            changed |= self._line(line)
        return self.state if changed else None

    def finish(self) -> None:
        if self._buf:
            self._line(self._buf)
            self._buf = ""

    def _line(self, raw: str) -> bool:
        line = _ANSI_RE.sub("", raw).strip()
        if not line:
            return False
        m = _SUMMARY_RE.match(line)
        if m:
            # A new block starts: the previous block is complete, so any active item
            # that was not redrawn in it has finished.
            if self._block is not None:
                self._commit(self._block)
            self._block = set()
            self._summary = m.group(1)
            return True
        m = _ITEM_RE.match(line)
        if m:
            pct, name, size_text = float(m.group(1)), m.group(2), m.group(3)
            if self._block is not None:
                self._block.add(name)
            self._active[name] = (pct, parse_size(size_text))
            return True
        self.other_lines.append(line)
        return False

    def _commit(self, block: set[str]) -> None:
        for name in list(self._active):
            if name not in block:
                _, size = self._active.pop(name)
                self._done_bytes += size or 0

    @property
    def state(self) -> ProgressState:
        active_bytes = sum((pct / 100.0) * (size or 0) for pct, size in self._active.values())
        total = self.total_bytes
        if total is None:
            known = self._done_bytes + sum(size or 0 for _, size in self._active.values())
            total = known or None
        fraction = None
        if total:
            fraction = max(0.0, min(1.0, (self._done_bytes + active_bytes) / total))
        return ProgressState(
            fraction=fraction,
            summary=self._summary,
            active={n: p for n, (p, _) in self._active.items()},
        )

    def other_text(self) -> str:
        """Everything that wasn't part of the progress display (e.g. the final summary)."""
        return "\n".join(self.other_lines)


_COUNT_RE = re.compile(r"^(Uploaded|Downloaded|Skipped|Failed):\s+(\d+) items?(?:\s+\((.*)\))?$")


def parse_transfer_summary(text: str) -> dict | None:
    """Parse the CLI's plain-text transfer summary into the same shape as its JSON::

    Transfer summary:
      Uploaded: 2 items (5.72 MiB)
      Skipped: 1 items
      - name (uid)
      Failed: 1 items
      - name (uid): Error: message
    """
    lines = text.splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == "Transfer summary:")
    except StopIteration:
        return None
    out = {
        "transferredItems": 0,
        "transferredBytes": 0,
        "skippedItems": 0,
        "failedItems": 0,
        "failures": [],
    }
    section = None
    for raw in lines[start + 1 :]:
        line = raw.strip()
        m = _COUNT_RE.match(line)
        if m:
            label, count = m.group(1), int(m.group(2))
            if label in ("Uploaded", "Downloaded"):
                out["transferredItems"] = count
                out["transferredBytes"] = parse_size(m.group(3) or "") or 0
                section = None
            elif label == "Skipped":
                out["skippedItems"] = count
                section = "skipped"
            else:
                out["failedItems"] = count
                section = "failed"
            continue
        if line.startswith("- ") and section == "failed":
            out["failures"].append({"error": line[2:]})
    return out
