"""protondrive-client: unofficial GNOME client for Proton Drive."""

#: GApplication ID of the UI (also the desktop file and icon name).
APP_ID = "io.github.protondriveclient.ProtonDriveClient"

#: The background service's bus name, object path and interface. It can't share the
#: UI's name: GTK claims APP_ID on the session bus for the window process.
DBUS_NAME = APP_ID + ".Daemon"
DBUS_PATH = "/" + DBUS_NAME.replace(".", "/")
DBUS_IFACE = DBUS_NAME

__version__ = "0.1.0.dev0"
