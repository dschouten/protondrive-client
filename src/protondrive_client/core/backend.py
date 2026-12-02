"""The DriveBackend interface. Nothing above this layer knows a CLI exists."""

from __future__ import annotations

import abc
from collections.abc import Callable, Sequence

from .models import Node, SizeInfo, TransferResult
from .progress import ProgressState

ProgressCallback = Callable[[ProgressState], None]

#: Conflict strategies (CLI values).
UPLOAD_FILE_STRATEGIES = ("create-new-revision", "rename", "replace", "skip")
UPLOAD_FOLDER_STRATEGIES = ("merge", "rename", "replace", "skip")
DOWNLOAD_FILE_STRATEGIES = ("rename", "remove", "skip")
DOWNLOAD_FOLDER_STRATEGIES = ("merge", "rename", "remove", "skip")


class DriveBackend(abc.ABC):
    """Asynchronous access to a Proton Drive account.

    Paths are CLI-style remote paths (see ``core.paths``). Listing results have
    ``Node.location`` filled in so callers can address each child directly.
    """

    async def start(self) -> None:  # noqa: B027 - optional hook
        """Prepare long-lived resources (optional)."""

    async def close(self) -> None:  # noqa: B027 - optional hook
        """Release long-lived resources (optional)."""

    @abc.abstractmethod
    async def version(self) -> str: ...

    @abc.abstractmethod
    async def list(self, path: str) -> list[Node]: ...

    @abc.abstractmethod
    async def info(self, path: str) -> Node: ...

    @abc.abstractmethod
    async def size(self, path: str) -> SizeInfo: ...

    @abc.abstractmethod
    async def mkdir(self, parent: str, name: str) -> Node: ...

    @abc.abstractmethod
    async def rename(self, path: str, new_name: str) -> Node: ...

    @abc.abstractmethod
    async def move(self, paths: Sequence[str], target_parent: str) -> None: ...

    @abc.abstractmethod
    async def trash(self, paths: Sequence[str]) -> None: ...

    @abc.abstractmethod
    async def restore(self, paths: Sequence[str]) -> None: ...

    @abc.abstractmethod
    async def delete(self, paths: Sequence[str]) -> None: ...

    @abc.abstractmethod
    async def empty_trash(self) -> None: ...

    @abc.abstractmethod
    async def upload(
        self,
        local_paths: Sequence[str],
        parent: str,
        *,
        file_strategy: str = "rename",
        folder_strategy: str = "merge",
        on_progress: ProgressCallback | None = None,
        total_bytes: int | None = None,
    ) -> TransferResult: ...

    @abc.abstractmethod
    async def download(
        self,
        paths: Sequence[str],
        local_folder: str,
        *,
        file_strategy: str = "rename",
        folder_strategy: str = "merge",
        on_progress: ProgressCallback | None = None,
        total_bytes: int | None = None,
    ) -> TransferResult: ...

    @abc.abstractmethod
    async def login(self, on_url: Callable[[str], None]) -> None:
        """Run the browser sign-in; ``on_url`` receives the sign-in URL."""

    @abc.abstractmethod
    async def check_session(self) -> None:
        """Raise AuthRequired / NetworkError if the account can't be reached."""
