# CLI notes

The app is a window on top of Proton's official `proton-drive` command-line
client. This page lists what the CLI can and can't do, and what that means for
the app. The CLI changes between releases, so re-check these notes after you
update it.

Sources, checked in December 2026 (CLI 0.9.0):
the [Drive CLI reference](https://developer.proton.me/drive-cli/reference),
the guide [Script the CLI with JSON output](https://developer.proton.me/drive-cli/guides/scripting),
and the [CLI's README](https://github.com/ProtonDriveApps/sdk/blob/main/cli/README.md).

## JSON output and the parser

With `--json`, the CLI prints documented JSON: item fields, a transfer summary
for uploads and downloads, and per-item results for commands that act on several
items. Errors are plain text on stderr. See the
[scripting guide](https://developer.proton.me/drive-cli/guides/scripting).

Parsing is done in `ProtonDriveCLI._normalize_item()` in `gui/cli.py`, which is
the one place that should need changing if the output shape changes. Fields the
app reads are matched loosely, so small changes don't break it.

```bash
proton-drive filesystem list /my-files --json
```

## Behaviour worth knowing

- **Exit codes**: `0` success, `1` failure (including failed items in
  transfers), `2` after leaving the interactive shell.
- **Commands on several items** (such as `trash` and `move`) report each item
  separately and exit with `0` even if some items fail.
- **Name conflicts on upload**: unless a strategy is set
  (`--file-conflict-strategy`, `--folder-conflict-strategy`), the CLI asks what
  to do. Files with the same name and content are skipped.
- **In `--json` mode** progress lines are not printed.
- **Interactive shell**: running `proton-drive` with no arguments keeps one
  session for all commands, so they start faster.

The app reads the per-item results of `move`, `copy`, `trash`, `restore` and
`delete`, and passes a conflict strategy to `upload` and `download` when a name
already exists.

## Used by the app

- `filesystem list`, `info`, `size`, `create-folder`, `upload`, `download`,
  `rename`, `copy`, `move`, `trash`, `restore`, `delete`, `empty-trash`
- `sharing status`, `invite`, `remove`
- `photo timeline -d`, `photo download`
- `auth login`, `auth logout`, `--version`

## Available but not used by the app

- **Sharing**: `sharing leave`, `set-url`, `remove-url`, and
  `invitation list / accept / reject`. Public links are not created by the app:
  a link password is passed as a command-line argument, which other processes on
  the computer can read.
- **Devices** (the web app's "Computers"): `filesystem list /devices`.
- **Photos in Trash and Shared**: separate paths, `/photos-trash`,
  `/photos-shared-by-me`, `/photos-shared-with-me`.
- **`filesystem list --type file|folder`**: lists only one kind of item.
- **Albums**: `album list / create / update / delete / photos / add-photo /
  remove-photo`.
- **Takeout**: `takeout run` exports content to a local folder.

## Not possible through this CLI

- **Account storage quota.** No account, quota or usage command is listed in the
  reference. The account email is read from the owner field of file listings.
- **Folder sizes for every folder at once.** `filesystem size` works one folder
  at a time, so the app counts them in the background and caches the results.
- **Image thumbnails.** The CLI generates them on upload, but has no command to
  fetch them back.
- **Creating an empty file, or Proton documents and spreadsheets.** No command.
  For an empty file the app uploads one; documents and spreadsheets aren't
  offered.
- **Setting a folder colour.** Not a command. Colours are kept locally (see
  [features](features.md#privacy-and-local-data)).

## Proton's SDK and rules for third-party apps

The CLI is built on Proton's Drive SDK, which is published for
[JavaScript and C#](https://developer.proton.me/drive-sdk/guides/get-started).
There is no Python version, so this app stays on the CLI. Proton says the SDK is
not yet ready for commercial or production third-party apps and that it will
change (including a cryptographic migration). For apps built on the SDK it asks
to identify the app honestly, prefer events over polling, not use Proton
branding, and say the app isn't official when asking for credentials. This app
doesn't use the SDK and never asks for your credentials; it isn't affiliated
with Proton AG.

## The CLI's own data

Credentials are kept in the system secret store (libsecret on Linux) under the
service name `ch.proton.drive/drive-sdk-cli`. The CLI keeps its cache and logs
under `~/.cache/proton-drive-cli`, `~/.local/share/proton-drive-cli` and
`~/.local/state/proton-drive-cli`, or under `$PROTON_DRIVE_CACHE_DIR` if set.
