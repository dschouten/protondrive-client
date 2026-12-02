"""Entry point of protondrive-syncd, the background service.

Environment (development):
- PDC_CLI: path to the proton-drive binary (default: bundled / vendor copy)
- PDC_FAKE_BACKEND=1: use an in-memory demo drive instead of a real account
- PDC_LOG_LEVEL: DEBUG, INFO (default), WARNING
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.events import GLibEventLoopPolicy  # noqa: E402
from gi.repository import Gio  # noqa: E402

from .. import DBUS_NAME  # noqa: E402
from ..core.cache import MetadataCache  # noqa: E402
from ..core.config import load_config  # noqa: E402
from ..core.errors import CliNotFound  # noqa: E402
from ..core.log import setup_logging  # noqa: E402
from .daemon import DriveService  # noqa: E402
from .dbus_api import DBusApi  # noqa: E402
from .notify import Notifier  # noqa: E402

log = logging.getLogger("protondrive_client.service")


def _make_service():
    if os.environ.get("PDC_FAKE_BACKEND") == "1":
        # Demo drive: everything (config, mirror, edit copies) lives in a temporary folder,
        # so fake data never reaches the user's real mirror or settings.
        import tempfile
        from pathlib import Path

        from ..core.config import Config
        from ..core.fake_backend import demo_backend
        from ..mirror.state import MirrorState

        log.warning("using the in-memory demo drive (PDC_FAKE_BACKEND=1)")
        tmp = Path(tempfile.mkdtemp(prefix="pdc-demo-"))
        fb = demo_backend()
        # PDC_FAKE_STATE=offline|signed-out simulates those states for UI work.
        state = os.environ.get("PDC_FAKE_STATE", "")
        fb.online = state != "offline"
        fb.signed_in = state != "signed-out"
        config = Config(
            mirror_dir=str(tmp / "ProtonDrive"),
            setup_done=os.environ.get("PDC_FAKE_SETUP_DONE", "1") == "1",
        )
        return DriveService(
            fb,
            MetadataCache(":memory:"),
            config,
            mirror_state=MirrorState(":memory:"),
            edit_dir=tmp / "edit",
            config_path=tmp / "config.toml",
        )
    from ..core.cli_backend import ProtonCliBackend

    config = load_config()
    backend = ProtonCliBackend(
        repl_workers=config.repl_workers, spawn_interval=config.spawn_interval_seconds
    )
    return DriveService(backend, MetadataCache(), config)


async def _run() -> int:
    try:
        service = _make_service()
    except CliNotFound as e:
        log.error("%s (%s)", e.message, e.detail)
        return 1
    conn = await Gio.bus_get(Gio.BusType.SESSION)
    api = DBusApi(service, conn)
    notifier = Notifier(conn)
    service.queue.on_finished.append(notifier.job_finished)
    service.on_status.append(notifier.status_changed)
    service.on_notice.append(notifier.notice)

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    lost = asyncio.Event()

    def on_lost(*_):
        log.error("could not own bus name %s (already running?)", DBUS_NAME)
        lost.set()
        stop.set()

    owner_id = Gio.bus_own_name_on_connection(
        conn,
        DBUS_NAME,
        Gio.BusNameOwnerFlags.DO_NOT_QUEUE,
        lambda *_: log.info("owning %s", DBUS_NAME),
        on_lost,
    )
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    start_task = asyncio.create_task(service.start())
    await stop.wait()
    log.info("shutting down")
    start_task.cancel()
    Gio.bus_unown_name(owner_id)
    api.close()
    await service.stop()
    return 2 if lost.is_set() else 0


def main() -> None:
    setup_logging("protondrive-syncd")
    loop = GLibEventLoopPolicy().new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        code = loop.run_until_complete(_run())
    finally:
        loop.close()
    sys.exit(code)


if __name__ == "__main__":
    main()
