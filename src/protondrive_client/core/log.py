"""Logging setup. Under systemd, stderr goes to the journal.

Never log raw CLI output: it contains account email addresses.
"""

from __future__ import annotations

import logging
import os
import re
import sys

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


class _RedactEmails(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "@" in msg:
            record.msg = _EMAIL_RE.sub("<email>", msg)
            record.args = None
        return True


def setup_logging(name: str) -> None:
    level = os.environ.get("PDC_LOG_LEVEL", "INFO").upper()
    under_journal = bool(os.environ.get("JOURNAL_STREAM"))
    fmt = (
        "%(levelname)s %(name)s: %(message)s"
        if under_journal
        else f"%(asctime)s {name} %(levelname)s %(name)s: %(message)s"
    )
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(fmt))
    handler.addFilter(_RedactEmails())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
