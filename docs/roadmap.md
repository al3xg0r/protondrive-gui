# Roadmap

## Planned

- **Fix: partial failures.** Move, trash, restore and delete only check the exit
  code, but the CLI exits with `0` when some items fail. Read the per-item
  results and report them.
- **Fix: upload name conflicts.** When a name already exists, the CLI asks what
  to do and the app can't answer. Offer replace, keep both, new version or skip.
- **Sharing, the rest**: manage shares from Shared by me, leave a share, accept
  or reject invitations, and public links.
- **Computers**: a section for your devices (`/devices`).
- **Faster commands** with the CLI's interactive shell, which keeps one session.
  Needs measuring first.
- **Search**. Possible by building a local index of names. The index would need
  refreshing, and changes made elsewhere would only show up after that.
- **Shared sections**: rename, delete and restore there are deliberately not
  enabled yet. They need confirming against real shared content first. Report
  anything odd you see when browsing them.
- **Albums** in the Photos section, using the CLI's album commands.
- **Local folder sync**. The CLI has no watch or sync mode, so any sync would be
  built on top of it. Two-way sync is deliberately postponed, because conflicts
  and deletions can lose data if rushed.
- **Follow the system theme** automatically, as an alternative to the manual
  switch.

## Not planned, or blocked by the CLI

- **Account storage quota**: no CLI command for it (see [CLI notes](cli.md)).
- **New document and New spreadsheet** in the New menu: the CLI can't create
  Proton's own documents (see [CLI notes](cli.md)).
- **Image thumbnails in Photos**: the CLI can't return them. Fetching full files
  just to draw a grid would be slow and use a lot of data, so the app doesn't
  do it silently.
- **Flatpak and Snap**: not offered. The app ships as an AppImage, a `.deb` and
  through an apt repository.

## Done

- Browsing, uploading, downloading, moving, copying, renaming and trashing in
  My files, with a progress bar for transfers.
- Photos with real names and sizes.
- A **+ New** menu like the web app's, with file and folder upload.
- Trash: restore, permanent delete, empty trash, each with confirmation.
- Sharing from My files: invite by email with a role, see who has access, remove
  access.
- Expandable folder tree under My files.
- Folder sizes, folder colours, copy/cut/paste, a right-click menu for empty
  space, and new file.
- Local caches for listings and folder sizes, cleared as described in
  [features](features.md#privacy-and-local-data).
- Light and dark themes, remembered view and window settings.
- Account email in the toolbar.
- Sorting by name or date, with saved choices.
- About with version checks for the app and the CLI.
- Packaging: AppImage, `.deb`, an apt repository and an install script.
