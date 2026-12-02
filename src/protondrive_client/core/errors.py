"""Typed errors and classification of proton-drive CLI failures.

The CLI has no machine-readable error codes (see docs/CLI-NOTES.md):
- ordinary errors: a plain message on stderr, exit code 1;
- crashes: a stack trace on stdout (sometimes stderr), exit code 1.
Classification therefore matches known message fragments.
"""

from __future__ import annotations

import re


class DriveError(Exception):
    """Base class. ``kind`` is a stable identifier sent over D-Bus."""

    kind = "error"
    retryable = False

    def __init__(self, message: str = "", detail: str = ""):
        super().__init__(message or self.__class__.__doc__ or self.kind)
        self.message = message or (self.__class__.__doc__ or self.kind).strip()
        self.detail = detail


class NotFound(DriveError):
    """The file or folder no longer exists."""

    kind = "not-found"


class AuthRequired(DriveError):
    """You need to sign in to Proton Drive."""

    kind = "auth-required"


class NetworkError(DriveError):
    """Can't reach Proton Drive. Check your internet connection."""

    kind = "network"
    retryable = True


class LockBusy(DriveError):
    """The CLI's cache was busy (simultaneous start)."""

    kind = "lock-busy"
    retryable = True


class AlreadyExists(DriveError):
    """An item with that name already exists."""

    kind = "already-exists"


class QuotaExceeded(DriveError):
    """Not enough Proton Drive storage."""

    kind = "quota"


class InvalidName(DriveError):
    """That name can't be used."""

    kind = "invalid-name"


class DiskFull(DriveError):
    """Not enough free space on this computer."""

    kind = "disk-full"


class UnexpectedOutput(DriveError):
    """The proton-drive CLI returned something this app doesn't understand."""

    kind = "unexpected-output"


class TransferFailed(DriveError):
    """Some items could not be transferred."""

    kind = "transfer-failed"


class CliCrash(DriveError):
    """The proton-drive CLI stopped unexpectedly."""

    kind = "cli-crash"


class CliNotFound(DriveError):
    """The proton-drive CLI could not be found."""

    kind = "cli-missing"


class CliTimeout(DriveError):
    """The proton-drive CLI did not respond in time."""

    kind = "timeout"
    retryable = True


_PATTERNS: list[tuple[re.Pattern[str], type[DriveError]]] = [
    (
        re.compile(r"You need to login first|401 Unauthorized|session (?:has )?expired", re.I),
        AuthRequired,
    ),
    (re.compile(r"database is locked|SQLITE_BUSY", re.I), LockBusy),
    (
        re.compile(
            r"Unable to connect|ConnectionRefused|ConnectionReset|FailedToOpenSocket|"
            r"ENOTFOUND|ETIMEDOUT|ECONNRESET|EAI_AGAIN|fetch failed|network ?error|"
            r"socket connection was closed",
            re.I,
        ),
        NetworkError,
    ),
    (re.compile(r"ENOSPC|No space left on device", re.I), DiskFull),
    (re.compile(r"not found", re.I), NotFound),
    (re.compile(r"already exists|name is already taken|conflict", re.I), AlreadyExists),
    (re.compile(r"quota|not enough (?:storage|space)|storage (?:is )?full", re.I), QuotaExceeded),
    (re.compile(r"invalid name|name (?:is )?(?:too long|invalid)", re.I), InvalidName),
]

_STACK_RE = re.compile(r"^\s+at |={20,}", re.M)


def first_message_line(text: str) -> str:
    """The most useful single line of CLI error output (skips banners and source excerpts)."""
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("=") or re.match(r"^\d+ \| ", s) or s == "^":
            continue
        if s.startswith("at "):
            break
        return s[:300]
    return ""


def classify(returncode: int | None, stdout: str, stderr: str) -> DriveError:
    """Map a failed CLI invocation to a typed error."""
    combined = f"{stderr}\n{stdout}"
    for pattern, cls in _PATTERNS:
        if pattern.search(combined):
            msg = first_message_line(stderr) or first_message_line(stdout)
            return cls(detail=msg)
    crashed = bool(_STACK_RE.search(combined))
    msg = first_message_line(stderr) or first_message_line(stdout) or f"exit code {returncode}"
    if crashed:
        return CliCrash(detail=msg)
    return DriveError(message=msg, detail=msg)
