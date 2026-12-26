"""Sharing window: invite people by email, see who has access, remove access.

Uses `proton-drive sharing status / invite / remove`, documented at
https://developer.proton.me/drive-cli/reference/sharing-status (and the invite
and remove pages next to it). Public links are only shown, never created: the
CLI takes a link password as a command-line argument, where other processes on
the computer can read it.
"""

from __future__ import annotations

import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

ROLES = ("viewer", "editor", "admin")
# A leading "-" is rejected so an address can never be read as a CLI option.
_EMAIL = re.compile(r"^[^@\s,;-][^@\s,;]*@[^@\s,;]+\.[^@\s,;]+$")


def split_emails(text: str) -> tuple[list[str], list[str]]:
    """Splits on commas, semicolons and spaces into (valid, invalid) addresses."""
    valid, invalid = [], []
    for part in re.split(r"[\s,;]+", text.strip()):
        if not part:
            continue
        if _EMAIL.match(part):
            if part not in valid:
                valid.append(part)
        else:
            invalid.append(part)
    return valid, invalid


def people_from_status(status: dict | None) -> list[tuple[str, str, str]]:
    """(email, role, state) rows from the JSON of `sharing status`."""
    if not status:
        return []
    rows = []
    for field, state in (
        ("members", "Has access"),
        ("protonInvitations", "Invited"),
        ("nonProtonInvitations", "Invited (no Proton account)"),
    ):
        for entry in status.get(field) or []:
            email = entry.get("inviteeEmail")
            if email:
                rows.append((email, str(entry.get("role", "")), state))
    return rows


class ShareDialog(QDialog):
    """`run` is the window's background-worker helper:
    run(fn, *args, on_finished=..., on_error=...)."""

    def __init__(self, parent, cli, run, path: str, name: str):
        super().__init__(parent)
        self.cli = cli
        self._run = run
        self.path = path
        self.changed = False
        self._busy = False
        self.setWindowTitle(f"Share \u201c{name}\u201d")
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(8)

        layout.addWidget(QLabel("Invite people"))
        invite_row = QHBoxLayout()
        self.email_edit = QLineEdit()
        self.email_edit.setPlaceholderText("name@proton.me, another@example.com")
        self.email_edit.returnPressed.connect(self.invite)
        invite_row.addWidget(self.email_edit, 1)
        self.role_box = QComboBox()
        for role in ROLES:
            self.role_box.addItem(role.capitalize(), role)
        invite_row.addWidget(self.role_box)
        self.invite_button = QPushButton("Invite")
        self.invite_button.setAutoDefault(False)
        self.invite_button.clicked.connect(self.invite)
        invite_row.addWidget(self.invite_button)
        layout.addLayout(invite_row)

        self.message_edit = QLineEdit()
        self.message_edit.setPlaceholderText("Message (optional)")
        layout.addWidget(self.message_edit)
        self.include_name = QCheckBox("Include the item\u2019s name in the email")
        layout.addWidget(self.include_name)
        note = QLabel("The message and the name are sent by email as plain text, not end-to-end encrypted.")
        note.setWordWrap(True)
        note.setEnabled(False)
        layout.addWidget(note)

        layout.addSpacing(6)
        layout.addWidget(QLabel("People with access"))
        self.people = QTreeWidget()
        self.people.setHeaderLabels(["Email", "Role", "Status"])
        self.people.setRootIsDecorated(False)
        self.people.header().setStretchLastSection(False)
        self.people.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.people.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.people.header().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.people.itemSelectionChanged.connect(self._update_buttons)
        layout.addWidget(self.people, 1)

        remove_row = QHBoxLayout()
        self.remove_button = QPushButton("Remove access")
        self.remove_button.setAutoDefault(False)
        self.remove_button.clicked.connect(self.remove_selected)
        self.remove_all_button = QPushButton("Remove everyone")
        self.remove_all_button.setAutoDefault(False)
        self.remove_all_button.clicked.connect(self.remove_everyone)
        remove_row.addWidget(self.remove_button)
        remove_row.addWidget(self.remove_all_button)
        remove_row.addStretch(1)
        layout.addLayout(remove_row)

        self.link_label = QLabel()
        self.link_label.setWordWrap(True)
        self.link_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.link_label.hide()
        layout.addWidget(self.link_label)

        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        for button in buttons.buttons():
            button.setAutoDefault(False)
        layout.addWidget(buttons)

        self.resize(560, 440)
        self._update_buttons()

    # -- running commands ---------------------------------------------------

    def load(self):
        self._start("Loading\u2026", self.cli.sharing_status, self.path, done="")

    def _start(self, busy_text: str, fn, *args, done: str, changes: bool = False, **kwargs):
        self._busy = True
        self.status_label.setText(busy_text)
        self._update_buttons()

        def finished(status):
            self._busy = False
            if changes:
                self.changed = True
            self.show_status(status)
            self.status_label.setText(done)
            self._update_buttons()

        def failed(error):
            self._busy = False
            self.status_label.setText(f"That didn\u2019t work: {error.split(chr(10) + chr(10) + 'Traceback')[0]}")
            self._update_buttons()

        self._run(fn, *args, on_finished=finished, on_error=failed, **kwargs)

    def show_status(self, status: dict | None):
        self.people.clear()
        for email, role, state in people_from_status(status):
            QTreeWidgetItem(self.people, [email, role.capitalize(), state])
        if not self.people.topLevelItemCount():
            empty = QTreeWidgetItem(self.people, ["Nobody else has access yet", "", ""])
            empty.setFlags(Qt.NoItemFlags)
        link = (status or {}).get("urlAccess")
        if link and link.get("url"):
            self.link_label.setText(
                f"Public link ({link.get('role', 'viewer')}): {link['url']}\n"
                "Change or remove public links in the web app."
            )
            self.link_label.show()
        else:
            self.link_label.hide()

    def _emails_in_list(self) -> list[str]:
        root = self.people.invisibleRootItem()
        return [
            root.child(i).text(0)
            for i in range(root.childCount())
            if root.child(i).flags() != Qt.NoItemFlags
        ]

    def _update_buttons(self):
        idle = not self._busy
        self.invite_button.setEnabled(idle)
        self.remove_button.setEnabled(idle and bool(self.people.selectedItems()))
        self.remove_all_button.setEnabled(idle and bool(self._emails_in_list()))

    # -- actions --------------------------------------------------------------

    def invite(self):
        if self._busy:
            return
        emails, invalid = split_emails(self.email_edit.text())
        if invalid:
            self.status_label.setText("Not an email address: " + ", ".join(invalid))
            return
        if not emails:
            self.status_label.setText("Enter at least one email address.")
            return
        role = self.role_box.currentData()
        message = self.message_edit.text().strip()
        include = self.include_name.isChecked()
        self._start(
            "Inviting\u2026", self.cli.sharing_invite, self.path, emails, role,
            done="Invitation sent.", changes=True, message=message, include_name=include,
        )
        self.email_edit.clear()

    def remove_selected(self):
        emails = [item.text(0) for item in self.people.selectedItems()]
        if not emails or self._busy:
            return
        if QMessageBox.question(
            self, "Remove access", "Remove access for " + ", ".join(emails) + "?"
        ) != QMessageBox.Yes:
            return
        self._start(
            "Removing access\u2026", self.cli.sharing_remove, self.path,
            done="Access removed.", changes=True, emails=emails,
        )

    def remove_everyone(self):
        if self._busy:
            return
        if QMessageBox.question(
            self, "Remove everyone",
            "Remove all people and cancel all pending invitations?\nA public link, if there is one, stays.",
        ) != QMessageBox.Yes:
            return
        self._start(
            "Removing everyone\u2026", self.cli.sharing_remove, self.path,
            done="Everyone was removed.", changes=True, everyone=True,
        )
