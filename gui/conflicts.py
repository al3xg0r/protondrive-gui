"""Name conflicts on upload and download.

The CLI asks what to do when a name already exists, and the app can't answer a
terminal prompt, so the choice is made here and passed as a strategy:
https://developer.proton.me/drive-cli/reference/filesystem-upload#conflict-strategies
https://developer.proton.me/drive-cli/reference/filesystem-download#conflict-strategies
"""

from __future__ import annotations

from PySide6.QtWidgets import QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QVBoxLayout

UPLOAD_FILE = [
    ("Keep both (add a suffix)", "rename"),
    ("Upload as a new version", "create-new-revision"),
    ("Replace (the old file goes to Trash)", "replace"),
    ("Skip", "skip"),
]
UPLOAD_FOLDER = [
    ("Merge into the existing folder", "merge"),
    ("Keep both (add a suffix)", "rename"),
    ("Replace (the old folder goes to Trash)", "replace"),
    ("Skip", "skip"),
]
DOWNLOAD_FILE = [
    ("Keep both (add a suffix)", "rename"),
    ("Skip", "skip"),
    ("Replace (deletes the file on this computer)", "remove"),
]
# The CLI can also delete a whole local folder before downloading. That is left
# out on purpose: one wrong click would remove files that are only on this computer.
DOWNLOAD_FOLDER = [
    ("Merge into the existing folder", "merge"),
    ("Keep both (add a suffix)", "rename"),
    ("Skip", "skip"),
]


def find_conflicts(entries: list[tuple[str, bool]], existing: set[str]) -> tuple[list[str], list[str]]:
    """Splits the (name, is_folder) entries whose name already exists into
    (file names, folder names)."""
    files = [name for name, is_folder in entries if name in existing and not is_folder]
    folders = [name for name, is_folder in entries if name in existing and is_folder]
    return files, folders


class ConflictDialog(QDialog):
    def __init__(self, parent, files: list[str], folders: list[str], download: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Some names already exist")
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)

        names = folders + files
        shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
        where = "in the folder on this computer" if download else "in this Proton Drive folder"
        message = QLabel(f"Already {where}: {shown}")
        message.setWordWrap(True)
        layout.addWidget(message)

        form = QFormLayout()
        self.folder_box = None
        if folders:
            self.folder_box = self._box(DOWNLOAD_FOLDER if download else UPLOAD_FOLDER)
            form.addRow("Folders", self.folder_box)
        # Needed for folders too: merging can run into files with the same name.
        self.file_box = self._box(DOWNLOAD_FILE if download else UPLOAD_FILE)
        form.addRow("Files", self.file_box)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        buttons.addButton("Download" if download else "Upload", QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @staticmethod
    def _box(choices) -> QComboBox:
        box = QComboBox()
        for label, value in choices:
            box.addItem(label, value)
        return box

    def strategies(self) -> tuple[str, str | None]:
        return self.file_box.currentData(), self.folder_box.currentData() if self.folder_box else None


def ask_strategies(parent, files: list[str], folders: list[str], download: bool = False):
    """(file strategy, folder strategy or None), or None if the person cancels."""
    dialog = ConflictDialog(parent, files, folders, download)
    return dialog.strategies() if dialog.exec() == QDialog.Accepted else None
