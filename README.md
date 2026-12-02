# protondrive-client

An **unofficial** GNOME client for [Proton Drive](https://proton.me/drive) on Ubuntu.
It is not made or endorsed by Proton AG.

- A simple file browser in the style of GNOME Files for browsing, uploading, downloading,
  and organising your Drive, with drag and drop.
- Open a Drive file in any app; saved changes upload back automatically.
- A read-only local mirror of chosen folders, so Drive files appear in the Files app and in
  other applications' Open dialogs.

It is built on Proton's official `proton-drive` CLI, which is bundled with the package.

> **Status:** early development; see [docs/PLAN.md](docs/PLAN.md).

## Development

Requirements: Ubuntu 24.04 or later, Python 3.12+, and the system GTK packages
`python3-gi gir1.2-gtk-4.0 gir1.2-adw-1`.

```sh
make venv          # .venv using the system PyGObject
# place the pinned CLI binary at vendor/proton-drive (see vendor/README.md)
make vendor-check
make test
make lint
```

Run it from the checkout:

```sh
make run-ui        # UI; starts the background service itself if needed
make dev-install   # optional: let D-Bus/systemd start the service on demand
make run-demo      # UI + service against an in-memory demo drive (no account)
make screenshots   # render UI screenshots headlessly into build/screenshots
```

The background service keeps running after the window closes (so transfers and the mirror
continue). After pulling new code, restart it: `systemctl --user restart protondrive-syncd`
(or kill the `protondrive_client.service.main` process if you didn't run `make dev-install`).

Integration tests use a real Proton Drive account and work in a temporary test folder:

```sh
vendor/proton-drive auth login   # once
make test-integration
```

## Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [Implementation plan](docs/PLAN.md)
- [Observed CLI behaviour](docs/CLI-NOTES.md)

## Privacy

The local mirror stores decrypted copies of your files on disk. Full-disk or home-directory
encryption is recommended.
