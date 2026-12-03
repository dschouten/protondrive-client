"""User configuration: ``~/.config/protondrive-client/config.toml``.

Missing keys fall back to defaults; unknown keys are ignored (with a warning), so old
and new versions can share a file.
"""

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

log = logging.getLogger(__name__)


def default_config_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "protondrive-client" / "config.toml"


@dataclass
class Config:
    # Browsing
    listing_max_age_seconds: int = 30
    prefetch_subfolders: bool = True
    prefetch_limit: int = 20
    # CLI and queue
    repl_workers: int = 2
    max_transfers: int = 2
    spawn_interval_seconds: float = 1.0
    # Mirror (Phase 6)
    mirror_dir: str = "~/ProtonDrive"
    mirror_folders: list[str] = field(default_factory=list)
    quick_check_minutes: int = 5
    full_check_hours: int = 2
    #: Folders re-listed per quick check (rolling), to catch same-size edits sooner.
    sweep_folders: int = 10
    # UI
    header_tint: bool = True
    setup_done: bool = False
    # Privacy
    log_file_names: bool = True

    @property
    def mirror_path(self) -> Path:
        return Path(self.mirror_dir).expanduser()


def load_config(path: Path | None = None) -> Config:
    path = path or default_config_path()
    if not path.exists():
        return Config()
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        log.warning("ignoring unreadable config %s: %s", path, e)
        return Config()
    known = {f.name: f for f in fields(Config)}
    kwargs = {}
    for k, v in data.items():
        if k not in known:
            log.warning("unknown config key %r ignored", k)
            continue
        kwargs[k] = v
    try:
        return Config(**kwargs)
    except TypeError as e:
        log.warning("invalid config (%s); using defaults", e)
        return Config()


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float):
        return repr(v)
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    raise TypeError(f"unsupported config value {v!r}")


def save_config(cfg: Config, path: Path | None = None) -> None:
    path = path or default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(f"{k} = {_toml_value(v)}\n" for k, v in asdict(cfg).items())
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(path)
