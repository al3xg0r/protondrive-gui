"""
Thin wrapper around the official Proton Drive CLI (``proton-drive``).

This module shells out to the ``proton-drive`` binary and parses its
JSON output (the CLI supports a global ``--json`` flag). Proton hasn't
published one single documented JSON schema, so :func:`ProtonDriveCLI._normalize_item`
below tries a handful of common field-name variants defensively.

If your installed CLI version uses different field names than what's
listed here, run:

    proton-drive filesystem list / --json

...and compare the raw output to the ``pick(...)`` calls below — this
is the only place you should need to edit.
"""

from __future__ import annotations

import json
import os
import pty
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Optional


class ProtonDriveError(RuntimeError):
    """Raised when the proton-drive CLI returns a non-zero exit code
    or its output can't be parsed."""

    def __init__(self, message: str, stdout: str = "", stderr: str = ""):
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


class PartialFailureError(ProtonDriveError):
    """Some items of a command on several items failed; the rest went through."""


class ProtonDriveNotFoundError(RuntimeError):
    """Raised when the proton-drive binary can't be located."""


@dataclass
class DriveItem:
    name: str
    is_folder: bool
    size: Optional[int] = None
    modified: Optional[str] = None
    raw: dict = field(default_factory=dict)


def find_binary(custom_path: Optional[str] = None) -> str:
    """Locate the proton-drive executable, or raise ProtonDriveNotFoundError."""
    if custom_path:
        p = Path(custom_path).expanduser()
        if p.is_file():
            return str(p)
        raise ProtonDriveNotFoundError(f"proton-drive not found at: {custom_path}")

    for name in ("proton-drive", "proton-drive.exe"):
        found = shutil.which(name)
        if found:
            return found

    raise ProtonDriveNotFoundError(
        "Couldn't find the 'proton-drive' executable on your PATH.\n\n"
        "Download it from https://proton.me/drive/download, make sure it's "
        "executable and reachable on PATH (or set a custom path in Settings)."
    )


class ProtonDriveCLI:
    """Synchronous wrapper around the proton-drive binary.

    Every method here blocks on a subprocess call — always invoke these
    from a background thread (see gui/workers.py), never from the Qt
    main/GUI thread, or the UI will freeze.
    """

    def __init__(self, binary_path: Optional[str] = None):
        self.binary_path = find_binary(binary_path)

    # -- low level ---------------------------------------------------------

    def _run(
        self,
        args: list[str],
        json_output: bool = True,
        timeout: Optional[int] = None,
    ) -> Any:
        cmd = [self.binary_path, *args]
        if json_output:
            cmd.append("--json")

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                # Explicitly close stdin: if the CLI ever prompts for
                # interactive confirmation (observed: `auth logout` can
                # hang waiting on input that a GUI can never provide),
                # this makes it hit EOF immediately instead of blocking
                # forever. The timeout above is a second safety net.
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError as e:
            raise ProtonDriveNotFoundError(str(e)) from e
        except subprocess.TimeoutExpired as e:
            raise ProtonDriveError(f"Command timed out: {' '.join(cmd)}") from e

        if result.returncode != 0:
            raise ProtonDriveError(
                f"'{' '.join(cmd)}' failed (exit {result.returncode}):\n{result.stderr.strip()}",
                stdout=result.stdout,
                stderr=result.stderr,
            )

        if not json_output:
            return result.stdout

        stdout = result.stdout.strip()
        if not stdout:
            return None
        try:
            return json.loads(stdout)
        except json.JSONDecodeError as e:
            raise ProtonDriveError(
                f"Couldn't parse JSON output from: {' '.join(cmd)}\n{e}",
                stdout=result.stdout,
                stderr=result.stderr,
            ) from e

    # -- sharing -----------------------------------------------------------
    # Documented at https://developer.proton.me/drive-cli/reference/sharing-status

    def _run_sharing(self, args: list[str]) -> Optional[dict]:
        """Runs a sharing command and returns the item's sharing settings, or
        None when it isn't shared (the CLI prints "N/A" for that, not JSON)."""
        out = self._run([*args, "--json"], json_output=False, timeout=120).strip()
        if not out or out in ("N/A", '"N/A"', "null"):
            return None
        try:
            data = json.loads(out)
        except json.JSONDecodeError as e:
            raise ProtonDriveError(f"Couldn't read the sharing settings:\n{out[:300]}") from e
        return data if isinstance(data, dict) else None

    def sharing_status(self, path: str) -> Optional[dict]:
        return self._run_sharing(["sharing", "status", path])

    def sharing_invite(
        self,
        path: str,
        emails: list[str],
        role: str = "viewer",
        message: str = "",
        include_name: bool = False,
    ) -> Optional[dict]:
        args = ["sharing", "invite"]
        for email in emails:
            args += ["--user", email]
        args += ["--role", role]
        if message:
            args += ["--message", message]
        if include_name:
            args.append("--include-node-name")
        return self._run_sharing([*args, path])

    def sharing_remove(
        self, path: str, emails: Optional[list[str]] = None, everyone: bool = False
    ) -> Optional[dict]:
        args = ["sharing", "remove"]
        for email in emails or []:
            args += ["--email", email]
        if everyone:
            args.append("--everyone")
        return self._run_sharing([*args, path])

    # -- auth ---------------------------------------------------------------

    def auth_login(self) -> None:
        """Runs `auth login`, which opens a browser for the user to
        authenticate. stdin is closed (like every other call) so a launch
        via a .desktop icon — which may hand the process a broken/closed
        stdin rather than a real terminal — can't cause a silent hang; a
        generous timeout is a second safety net for a stuck flow."""
        try:
            subprocess.run(
                [self.binary_path, "auth", "login"],
                check=False,
                stdin=subprocess.DEVNULL,
                timeout=300,
            )
        except subprocess.TimeoutExpired as e:
            raise ProtonDriveError(
                "Login timed out after 5 minutes. Try running "
                "'proton-drive auth login' directly from a terminal instead."
            ) from e

    def auth_logout(self) -> None:
        """Runs `auth logout`. Confirmed via `proton-drive --help` — this
        one isn't a browser flow, so it's safe to capture normally."""
        self._run(["auth", "logout"], json_output=False)

    def is_authenticated(self) -> bool:
        """`proton-drive --help` lists no `auth status`/`whoami` command at
        all, so we probe with a cheap list call instead. This also means
        there's currently no way to fetch the account name or storage
        quota through this CLI — only a yes/no logged-in signal."""
        try:
            self.list_dir("/")
            return True
        except ProtonDriveError:
            return False

    def cli_version(self) -> tuple[str | None, str | None]:
        """Returns (installed CLI version, newer version if one is out).

        The binary prints e.g. "Proton Drive CLI cli-drive@0.8.0+06e8c605" and,
        when behind, "A newer version is available: 0.9.0 (you have 0.8.0)."
        Both are read from output rather than assumed, so this stays correct
        across CLI updates. Returns (None, None) if the binary can't be run.
        """
        try:
            result = subprocess.run(
                [self.binary_path, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None, None
        out = (result.stdout or "") + (result.stderr or "")
        current = re.search(r"cli-drive@([0-9][\w.]*)", out)
        newer = re.search(r"newer version is available:\s*([0-9][\w.]*)", out)
        version = current.group(1).split("+")[0] if current else None
        return version, (newer.group(1) if newer else None)

    # -- filesystem ----------------------------------------------------------

    def list_dir(self, path: str) -> list[DriveItem]:
        """Works for "/my-files/...", "/trash/...", and — unconfirmed but
        assumed by analogy, since they're real filesystem nodes just
        filtered by share status rather than a separate content type like
        Photos — "/shared-by-me" and "/shared-with-me" too."""
        data = self._run(["filesystem", "list", path])
        return [self._normalize_item(raw) for raw in self._extract_items(data)]

    def upload(self, local_paths: list[str], remote_dir: str) -> None:
        self._run(["filesystem", "upload", *local_paths, remote_dir], json_output=False)

    def download(self, remote_path: str, local_dir: str) -> None:
        self._run(["filesystem", "download", remote_path, local_dir], json_output=False)

    def create_folder(self, parent_path: str, name: str) -> None:
        self._run(["filesystem", "create-folder", parent_path, name], json_output=False)

    def rename(self, path: str, new_name: str) -> None:
        self._run(["filesystem", "rename", path, new_name], json_output=False)

    def folder_size(self, path: str) -> tuple[int, int]:
        """`filesystem size path` -> (total bytes, number of items inside).
        Output: {"size": 15215222, "numberOfDescendants": 10}."""
        data = self._run(["filesystem", "size", path]) or {}
        return int(data.get("size") or 0), int(data.get("numberOfDescendants") or 0)

    # -- commands on several items ----------------------------------------
    #
    # They report each item separately and exit with 0 even if some fail, so
    # the results have to be read:
    # https://developer.proton.me/drive-cli/guides/scripting#results-of-batch-commands
    # `labels` maps a node uid to the name to show for it.

    def _batch_failures(self, args: list[str], labels: Optional[dict] = None) -> list[str]:
        results = self._run(args)
        failures = []
        for result in results if isinstance(results, list) else []:
            if not isinstance(result, dict) or result.get("ok") is not False:
                continue
            error = result.get("error")
            if isinstance(error, dict):
                error = error.get("message") or json.dumps(error)
            name = (labels or {}).get(result.get("uid")) or "An item"
            failures.append(f"{name}: {error or 'failed'}")
        return failures

    @staticmethod
    def _raise_failures(failures: list[str], total: int, verb: str) -> None:
        if not failures:
            return
        shown = "\n".join(failures[:10])
        if len(failures) > 10:
            shown += f"\n\u2026 and {len(failures) - 10} more"
        raise PartialFailureError(f"Couldn't {verb} {len(failures)} of {total} item(s):\n\n{shown}")

    def move(self, paths: list[str], target_parent: str, labels: Optional[dict] = None) -> None:
        """`filesystem move sourcePath... targetParentPath`."""
        failures = self._batch_failures(["filesystem", "move", *paths, target_parent], labels)
        self._raise_failures(failures, len(paths), "move")

    def copy_each(
        self, pairs: list[tuple[str, str]], target_parent: str, labels: Optional[dict] = None
    ) -> None:
        """Copies each (source, new_name) into target_parent. `filesystem copy`
        takes -n NAME for the copy's name, so each item gets its own call."""
        failures: list[str] = []
        for source, new_name in pairs:
            failures += self._batch_failures(
                ["filesystem", "copy", "-n", new_name, source, target_parent], labels
            )
        self._raise_failures(failures, len(pairs), "copy")

    def trash(self, paths: list[str], labels: Optional[dict] = None) -> None:
        """Moves items to Trash (reversible from within Proton Drive) —
        deliberately not wired to the CLI's separate, permanent
        `filesystem delete` command."""
        self._raise_failures(
            self._batch_failures(["filesystem", "trash", *paths], labels), len(paths), "trash"
        )

    def restore(self, paths: list[str], labels: Optional[dict] = None) -> None:
        self._raise_failures(
            self._batch_failures(["filesystem", "restore", *paths], labels), len(paths), "restore"
        )

    def delete(self, paths: list[str], labels: Optional[dict] = None) -> None:
        """Permanent, per-item delete — `filesystem delete`. Unlike trash(),
        not reversible."""
        self._raise_failures(
            self._batch_failures(["filesystem", "delete", *paths], labels), len(paths), "delete"
        )

    def empty_trash(self) -> None:
        """Permanent — confirmed via `--help` as `filesystem empty-trash`,
        no path argument."""
        self._run(["filesystem", "empty-trash"], json_output=False)

    # -- progress-reporting variants ------------------------------------------
    #
    # The CLI has no --json equivalent for progress (confirmed against the
    # official README) — during upload/download it prints a live,
    # human-facing spinner line to the terminal instead, e.g.:
    #   ⠋ 0.00% chistyiy-i-sovremennyiy-odnostranichnyiy-maket.zip (86.92 MiB)
    # This is undocumented UI text, not a stable machine format, and can
    # change on any CLI update. _run_streaming() scrapes it best-effort;
    # anything that doesn't match the pattern (log lines, "Uploaded N |
    # Queued M" lines, etc.) is silently ignored rather than failing the
    # whole transfer.

    _PROGRESS_RE = re.compile(r"(\d+(?:\.\d+)?)%\s+(.+?)\s+\(([\d.]+\s*[KMGT]?i?B)\)")
    _ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")

    def _run_streaming(self, args: list[str], on_progress) -> str:
        cmd = [self.binary_path, *args]
        # A plain pipe isn't a real terminal, and progress-bar/spinner
        # libraries commonly check isatty() before drawing live updates —
        # over a plain PIPE, this CLI stayed completely silent until exit
        # (observed: progress dialog stuck at 0% the whole transfer).
        # Attaching a pseudo-terminal makes the CLI believe it's talking
        # to a real console, so it keeps redrawing the line as it did when
        # run directly in a terminal.
        master_fd, slave_fd = pty.openpty()
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
            )
            os.close(slave_fd)
            slave_fd = -1  # already closed; don't close again in finally

            buffer = ""
            captured: list[str] = []
            while True:
                try:
                    chunk = os.read(master_fd, 1024)
                except OSError:
                    # EIO is the normal way a Linux pty reports "the
                    # other end closed" — i.e. the process has exited.
                    break
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                captured.append(text)
                buffer += text
                # The CLI redraws its progress line with \r; treat both \r
                # and \n as frame boundaries so we catch every update.
                while True:
                    candidates = [i for i in (buffer.find("\r"), buffer.find("\n")) if i != -1]
                    if not candidates:
                        break
                    idx = min(candidates)
                    frame, buffer = buffer[:idx], buffer[idx + 1 :]
                    frame = self._ANSI_RE.sub("", frame)
                    match = self._PROGRESS_RE.search(frame)
                    if match:
                        on_progress(
                            float(match.group(1)), match.group(2).strip(), match.group(3).strip()
                        )
        finally:
            if slave_fd != -1:
                os.close(slave_fd)
            os.close(master_fd)
            proc.wait()
        if proc.returncode != 0:
            tail = self._tail_of_output(captured)
            detail = f"\n\n{tail}" if tail else ""
            raise ProtonDriveError(
                f"'{' '.join(cmd)}' failed (exit {proc.returncode}){detail}",
                stdout="".join(captured),
            )
        return "".join(captured)

    @classmethod
    def _tail_of_output(cls, parts: list[str], max_lines: int = 12) -> str:
        text = cls._ANSI_RE.sub("", "".join(parts)).replace("\r", "\n")
        lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
        return "\n".join(lines[-max_lines:])

    @staticmethod
    def _conflict_flags(file_strategy: Optional[str], folder_strategy: Optional[str]) -> list[str]:
        flags = []
        if file_strategy:
            flags += ["--file-conflict-strategy", file_strategy]
        if folder_strategy:
            flags += ["--folder-conflict-strategy", folder_strategy]
        return flags

    def upload_with_progress(
        self,
        local_paths: list[str],
        remote_dir: str,
        on_progress,
        file_strategy: Optional[str] = None,
        folder_strategy: Optional[str] = None,
    ) -> None:
        flags = self._conflict_flags(file_strategy, folder_strategy)
        self._run_streaming(["filesystem", "upload", *flags, *local_paths, remote_dir], on_progress)

    def download_with_progress(
        self,
        remote_paths: list[str],
        local_dir: str,
        on_progress,
        file_strategy: Optional[str] = None,
        folder_strategy: Optional[str] = None,
    ) -> list[str]:
        """Returns the names of items the CLI skipped. It exits 0 for these,
        so the only sign is the "Skipped:" section of its transfer summary —
        e.g. Proton's own native sheets/docs, which it can't download."""
        flags = self._conflict_flags(file_strategy, folder_strategy)
        output = self._run_streaming(
            ["filesystem", "download", *flags, *remote_paths, local_dir], on_progress
        )
        return self._parse_skipped(output)

    @staticmethod
    def _parse_skipped(text: str) -> list[str]:
        names: list[str] = []
        in_skipped = False
        for raw in ProtonDriveCLI._ANSI_RE.sub("", text).splitlines():
            line = raw.strip()
            if line.startswith("Skipped:"):
                in_skipped = True
                continue
            if in_skipped:
                if line.startswith("- "):
                    body = line[2:]
                    names.append(body.rsplit(" (", 1)[0] if " (" in body else body)
                elif line:
                    in_skipped = False
        return names

    # -- photos ---------------------------------------------------------------
    #
    # Confirmed: "filesystem list /photos" fails outright ("Path type
    # photos is not supported") — Photos isn't part of the regular
    # filesystem tree at all, it's a separate flat command namespace
    # (`photo timeline` / `photo upload` / `photo download`).
    #
    # `photo timeline --json` (no flag) is nearly useless: just
    #   {"nodeUid": "...", "captureTime": "...", "tags": []}
    # — no filename, no size. `photo timeline -d --json` (load details)
    # is much richer and mirrors the regular filesystem entry shape:
    #   "name": {"ok": true, "value": "IMG_....jpg"} (same wrapped/
    #     decrypted-client-side format as filesystem entries)
    #   "mediaType": "image/jpeg" | "video/mp4" | ...
    #   "activeRevision": {"claimedSize": <real original file size>, ...}
    #   "photo": {"captureTime": "...", ...}
    # The id field is called "uid" here, NOT "nodeUid" as in the
    # undetailed listing — download_selected() checks both defensively.
    # Still no actual thumbnail/preview image data of any kind, though —
    # getting real pixels requires a full `photo download` per item.
    #
    # `photo download` accepts a node UID standing in for a name inside a
    # normal path, confirmed working as "/photos/<NODE-UID>".

    def list_photos(self) -> list[DriveItem]:
        data = self._run(["photo", "timeline", "-d"])
        items = data if isinstance(data, list) else []
        result = []
        for raw in items:
            name = raw.get("name")
            if isinstance(name, dict):
                name = name.get("value") if name.get("ok", True) else "<undecryptable name>"
            capture = (raw.get("photo") or {}).get("captureTime") or raw.get("captureTime")
            if not name:
                name = (
                    capture.replace("T", " ").replace(".000Z", "")
                    if capture
                    else raw.get("uid", raw.get("nodeUid", "?"))
                )

            active_revision = raw.get("activeRevision")
            if not isinstance(active_revision, dict):
                active_revision = {}
            size = active_revision.get("claimedSize") or raw.get("totalStorageSize")

            result.append(
                DriveItem(name=name, is_folder=False, size=size, modified=capture, raw=raw)
            )
        return result

    def photo_upload(self, local_paths: list[str]) -> None:
        self._run(["photo", "upload", *local_paths], json_output=False)

    def photo_download(self, node_uids: list[str], local_dir: str) -> None:
        # Node UIDs stand in for a name inside a normal path — confirmed
        # working as "/photos/<NODE-UID>".
        paths = [f"/photos/{uid}" for uid in node_uids]
        self._run(["photo", "download", *paths, local_dir], json_output=False)

    def photo_upload_with_progress(self, local_paths: list[str], on_progress) -> None:
        self._run_streaming(["photo", "upload", *local_paths], on_progress)

    def photo_download_with_progress(self, node_uids: list[str], local_dir: str, on_progress) -> None:
        paths = [f"/photos/{uid}" for uid in node_uids]
        self._run_streaming(["photo", "download", *paths, local_dir], on_progress)

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _extract_items(data: Any) -> list[dict]:
        """The list command may return a bare JSON array or a dict wrapping one."""
        if data is None:
            return []
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("items", "entries", "files", "data", "results"):
                value = data.get(key)
                if isinstance(value, list):
                    return value
        return []

    @staticmethod
    def _normalize_item(raw: dict) -> DriveItem:
        def pick(*keys, default=None):
            for k in keys:
                if k in raw:
                    return raw[k]
            return default

        # Confirmed schema (CLI 0.x):
        #
        # Root listing "/": entries only carry a "path" field, e.g.
        # {"path": "/my-files"} — these are the virtual top-level sections
        # (my-files, devices, photos, shared-*, trash, albums), not real
        # files. The GUI skips this level entirely (see HOME_PATH in
        # main_window.py) so this branch mainly matters if someone calls
        # list_dir("/") directly.
        #
        # Listing inside e.g. "/my-files": real files/folders, where:
        #   - "name" is an object {"ok": true, "value": "..."} — wrapped
        #     because names are end-to-end encrypted and decrypted
        #     client-side; "ok" reflects whether decryption succeeded.
        #   - "type" is "folder" or "file".
        #   - folders carry no size field at all.
        #   - files carry "totalStorageSize" (encrypted size on Proton's
        #     servers, inflated by encryption overhead) and, nested under
        #     "activeRevision", "claimedSize" (the real original file size)
        #     and "storageSize". We prefer claimedSize since that's what a
        #     user actually expects to see.
        name = pick("name", "Name", "filename", "fileName")
        if isinstance(name, dict):
            name = name.get("value") if name.get("ok", True) else "<undecryptable name>"
        if name is None:
            path_value = pick("path", "Path", default="")
            name = PurePosixPath(str(path_value)).name or str(path_value) or "?"

        item_type = pick("type", "Type", default="")
        if item_type:
            is_folder = str(item_type).lower() == "folder"
        else:
            # No "type" at all -> a root-level virtual section.
            is_folder = "path" in raw or "Path" in raw

        active_revision = raw.get("activeRevision")
        if not isinstance(active_revision, dict):
            active_revision = {}

        size = pick("size", "Size", "fileSize")
        if size is None:
            size = active_revision.get("claimedSize")
        if size is None:
            size = pick("totalStorageSize")
        if size is None:
            size = active_revision.get("storageSize")

        modified = pick(
            "modificationTime", "modified", "modifiedTime", "updatedAt", "mtime", "modifiedAt"
        )

        return DriveItem(
            name=name,
            is_folder=bool(is_folder),
            size=size,
            modified=modified,
            raw=raw,
        )
