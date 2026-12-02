import hashlib
from pathlib import Path

import protondrive_client

ROOT = Path(__file__).resolve().parents[2]


def test_app_id_has_no_placeholder():
    assert "<" not in protondrive_client.APP_ID
    assert protondrive_client.DBUS_NAME.startswith(protondrive_client.APP_ID + ".")


def test_dbus_path_matches_app_id():
    expected = "/" + protondrive_client.DBUS_NAME.replace(".", "/")
    assert expected == protondrive_client.DBUS_PATH


def test_vendored_cli_matches_pinned_checksum():
    """The bundled CLI must be exactly the binary whose checksum is committed."""
    binary = ROOT / "vendor" / "proton-drive"
    pinned = (ROOT / "vendor" / "proton-drive.sha256").read_text().split()[0]
    assert binary.exists(), "missing vendor/proton-drive; see vendor/README.md"
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == pinned


def test_gtk_and_adwaita_available():
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gtk  # noqa: F401
