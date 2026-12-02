# Bundled proton-drive CLI

protondrive-client ships Proton's official `proton-drive` CLI inside its .deb,
installed at `/usr/lib/protondrive-client/proton-drive`.

The binary is about 97 MB, so it is **not committed**. These files are:

| File | Purpose |
|---|---|
| `proton-drive.version` | The pinned CLI version (output of `proton-drive version`). |
| `proton-drive.sha256` | Checksum of the pinned binary. Tests and the package build refuse a mismatch. |
| `PROTON-DRIVE-CLI-LICENSE.md` | Proton's MIT license for the SDK repository the CLI is built from; shipped in the .deb. |

## Getting the binary

Download the Linux build of the pinned version from Proton, place it here as
`vendor/proton-drive`, make it executable, and run `make vendor-check`.

## Upgrading the CLI

1. Replace `vendor/proton-drive` with the new release.
2. Update `proton-drive.version` and regenerate `proton-drive.sha256`
   (`cd vendor && sha256sum proton-drive > proton-drive.sha256`).
3. Run `make test` and `make test-integration`. The CLI's JSON output, error
   text and progress text are not a stable interface; see `docs/CLI-NOTES.md`
   for what the wrapper depends on.

Source: <https://github.com/ProtonDriveApps/sdk> (`cli/`).
