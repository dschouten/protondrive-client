# protondrive-client

An **unofficial** GNOME client for [Proton Drive](https://proton.me/drive) on Ubuntu.
It is not made or endorsed by Proton AG. Built on Proton's official `proton-drive`
command-line tool, which is bundled with the package.

I wanted this because no official GUI client exists for Proton Drive, and when I needed to access a file locally, the "open browser or web app, navigate to the correct folder, right click "Save as ...", complete download, navigate to local download folder" was getting super annoying, and meant I was slowly building up an unstructured local mirror of my Proton Drive contents inside my `Downloads` directory. 

The CLI from Proton is fairly limited, so this client does not provide all the functionality you would see in Google Drive or OneDrive clients, for example. 

### What it offers:

- **Browse** your Drive in a simple window in the style of GNOME Files: My files, Shared
  with me and Trash; grid and list views; search as you type.
- **Manage files:** new folder, upload (button or drag and drop), download, rename, move,
  move to Trash (with Undo), restore, delete permanently, empty Trash.
- **Open and edit** any Drive file in its usual app; saved changes upload back as a new
  revision. If the file changed on Drive meanwhile, or another device saves moments after
  you, your version is kept as a "conflicted copy" and you're told, so nothing is silently
  overwritten.
- **Mirror** chosen folders as read-only copies in `~/ProtonDrive`, so they're available in
  Files and in other apps' Open dialogs, and can be dragged out of the window.

## Install

```sh
sudo apt install ./protondrive-client_0.1.0_amd64.deb
```

Requires Ubuntu 24.04 or later (GTK 4 and libadwaita 1.6+) on x86-64. Start **Proton Drive
Client** from the app grid. The first run asks you to sign in with your Proton account in
your web browser and offers to set up the mirror.

Each user on the computer signs in with their own Proton account. Everything runs as that
user; nothing runs as root.

## Using it

| Action | How |
|---|---|
| Open a folder or file | Double-click, or Enter |
| Back / forward / up | `Alt+←` / `Alt+→` / `Alt+↑` |
| Type a location | `Ctrl+L` (e.g. `Documents/Taxes`) |
| Search the current folder | Start typing, or `Ctrl+F` |
| List / grid view | `Ctrl+1` / `Ctrl+2` |
| New folder | `Ctrl+Shift+N` |
| Rename | `F2` |
| Move to Trash / delete permanently | `Delete` / `Shift+Delete` |
| Properties | `Alt+Enter` |
| Preferences | `Ctrl+,` |
| Upload | Drop files onto the window or onto a folder, or use the menu |
| Move | Drag items onto a folder, or right-click → Move To… |

A small progress ring next to the search button appears while transfers run; click it to
see details, cancel or retry.

### The mirror

Choose folders under **Preferences → Mirror**. They are copied to `~/ProtonDrive` (you can
change the location), which is added to the Files sidebar.

- Mirror files are **read-only**. To change a file, open it from Proton Drive Client. If
  a mirror file is changed locally anyway, the next check restores it.
- Changes you make in the app reach the mirror within seconds.
- Changes made elsewhere (web, phone, other computers) are picked up by a quick check every
  5 minutes (new, deleted and resized files; each quick check also rechecks the next 10
  folders in turn, which catches same-size edits), and a full check every 2 hours (also
  renames and moves), or immediately with **Sync Now**. The intervals and the number of
  folders rechecked per quick check are adjustable under **Preferences → Mirror**, which
  also shows how often each folder ends up being rechecked.
- A full check takes about a second per mirrored folder; Preferences shows the estimate for
  your selection. Mirroring very large trees makes checks slower.
- Stopping mirroring a folder removes its local copy only; nothing on Drive changes.
- Dragging items out of the window to Files or other apps works for mirrored items; for
  others, use **Download To…**.

## Privacy

- The app never sees your password: sign-in happens in your browser, and the session is
  kept in your keyring by Proton's CLI.
- The mirror and the copies of files you open are **decrypted** files on your disk. Use
  full-disk or home-folder encryption if that matters to you.
- Logs (`journalctl --user -u protondrive-syncd`) contain no file contents, tokens or email
  addresses.

## Troubleshooting

| Problem | What to do |
|---|---|
| "Sign In to Proton Drive" keeps appearing | Menu → **Sign In Again…**, finish in the browser. |
| "You're offline" | The app retries every 30 seconds; folders you've visited stay browsable. |
| Something looks stuck or out of date | Press `F5`, or restart the background service: `systemctl --user restart protondrive-syncd` |
| Need details | `journalctl --user -u protondrive-syncd -f`; set `PDC_LOG_LEVEL=DEBUG` for more. |
| Start completely fresh | Quit the app, `systemctl --user stop protondrive-syncd`, then delete `~/.cache/protondrive-client`. Settings (`~/.config/protondrive-client`), mirror state (`~/.local/share/protondrive-client`) and the mirror folder are kept unless you delete them too. |

The background service keeps running after the window closes so transfers, saves and the
mirror continue. Uninstalling the package leaves your settings and mirror in place.

## Development

Requirements: Python 3.12+, `python3-gi gir1.2-gtk-4.0 gir1.2-adw-1`, and for packaging
`debhelper dh-python lintian desktop-file-utils appstream`.

```sh
make venv          # .venv using the system PyGObject
# place the pinned CLI binary at vendor/proton-drive (see vendor/README.md)
make vendor-check
make test          # unit tests (isolated from your real settings)
make lint
make run-ui        # run from the checkout; starts the service itself if needed
make run-demo      # UI + service against an in-memory demo drive (no account)
make screenshots   # render UI screenshots headlessly into build/screenshots
make deb           # build build/deb/*.deb and run lintian
```

`make dev-install` lets D-Bus/systemd start the service from the checkout; remove it with
`make dev-uninstall` before installing the .deb (files in your home take precedence over
the package's). After pulling new code, restart the service:
`systemctl --user restart protondrive-syncd`.

Integration tests use a real Proton Drive account and work in temporary folders that are
deleted afterwards:

```sh
vendor/proton-drive auth login   # once
make test-integration
```

## License

MIT, see [LICENSE](LICENSE). The bundled `proton-drive` CLI is © Proton AG, MIT License.
