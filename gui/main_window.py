"""Main window for the Proton Drive GUI."""

from __future__ import annotations

from datetime import datetime
import html
import json
import os
import re
import shutil
import tempfile
from functools import partial
import time
from pathlib import Path, PurePosixPath

from PySide6.QtCore import QEvent, QItemSelectionModel, QModelIndex, QPoint, QSettings, QSize, Qt, QThreadPool, QTimer
from PySide6.QtGui import QAction, QActionGroup, QColor, QCursor, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QProxyStyle,
    QStyle,
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressDialog,
    QSizePolicy,
    QTreeWidget,
    QTreeWidgetItem,
    QStackedWidget,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .cli import DriveItem, ProtonDriveCLI, ProtonDriveNotFoundError
from . import theme, updates
from .folder_colors import FOLDER_COLORS, FolderColorStore
from .listing_cache import ListingCache
from .share_dialog import ShareDialog
from .conflicts import ask_strategies, find_conflicts
from .folder_picker import FolderPickerDialog
from .icons import DRAWERS, make_icon, make_stateful_icon
from .workers import Worker


def format_timestamp(iso: str) -> str:
    """The CLI reports timestamps as ISO 8601 UTC, e.g.
    "2026-07-02T19:26:54.000Z" — 'T' separates date/time, 'Z' means UTC.
    Shown converted to local time in a plainer format instead."""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return iso


def human_size(n) -> str:
    if n is None:
        return ""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return str(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


SORT_KEYS = ("name", "modified")


def natural_key(text: str) -> list:
    """Case-insensitive, number-aware key: "file2" sorts before "file10", the
    way file managers order names. The split always alternates text and digits,
    so two keys are compared piece by piece with matching types."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


def sort_items(items: list, key: str, descending: bool, folders_first: bool = True) -> list:
    """Orders a listing by name or modified date. Folders stay in front, as in
    a file manager."""
    def value(item):
        if key == "modified":
            return item.modified or ""
        return natural_key(item.name)

    if not folders_first:
        return sorted(items, key=value, reverse=descending)
    folders = [i for i in items if i.is_folder]
    files = [i for i in items if not i.is_folder]
    return sorted(folders, key=value, reverse=descending) + sorted(files, key=value, reverse=descending)


def elide_filename(name: str, max_len: int = 15) -> str:
    """Qt's default grid-item eliding just hard-truncates ("photo_2026-0…"),
    which loses the one detail (the extension) that actually helps tell
    files apart at a glance in a grid. Keeps the start and the extension,
    eliding only the middle instead."""
    if len(name) <= max_len:
        return name
    dot = name.rfind(".")
    if 0 < dot and len(name) - dot <= 6:
        ext = name[dot:]
        head = max(1, max_len - len(ext) - 1)
        return f"{name[:head]}\u2026{ext}"
    return f"{name[: max_len - 1]}\u2026"


# Extension -> icon-set key, for file types the CLI's mediaType field
# doesn't classify (it only reliably marks image/* and video/*, per
# everything seen from the real API so far). Purely a client-side guess
# based on the filename, same as any desktop file manager or web app —
# no CLI call involved.
_EXTENSION_CATEGORIES = {
    "spreadsheet": {".xls", ".xlsx", ".xlsm", ".csv", ".ods", ".numbers", ".tsv"},
    "archive": {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz"},
    "audio": {".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".wma", ".opus"},
}

# Documents/sheets created natively inside Proton Drive (its own in-app
# editors, like Google Docs/Sheets) have no filename extension at all to
# guess from — but do carry a distinctive mediaType. Only the sheet one is
# confirmed against a real API response so far; the doc one is a guess by
# naming convention and may need correcting.
_PROTON_NATIVE_MEDIA_TYPES = {
    "application/vnd.proton.sheet": "spreadsheet",
    "application/vnd.proton.doc": "file",
}


def guess_file_category(name: str) -> str | None:
    """Returns an icon-set key ("spreadsheet"/"archive"/"audio") or None
    for anything else (falls back to the generic file icon)."""
    dot = name.rfind(".")
    if dot < 0:
        return None
    ext = name[dot:].lower()
    for category, exts in _EXTENSION_CATEGORIES.items():
        if ext in exts:
            return category
    return None


# The CLI's root listing ("/") only shows Proton's virtual top-level
# sections (my-files, devices, photos, shared-by-me, shared-with-me,
# trash, albums, ...) rather than actual files. For a "what's actually
# on my disk" experience we skip that raw listing and instead offer
# named roots as buttons in the sidebar. "devices" and "albums" are
# still reachable by typing a raw "/section/..." path, just not exposed
# as dedicated buttons (yet).
MY_FILES_ROOT = "/my-files"
PHOTOS_ROOT = "/photos"
TRASH_ROOT = "/trash"
SHARED_BY_ME_ROOT = "/shared-by-me"
SHARED_WITH_ME_ROOT = "/shared-with-me"

ROOT_LABELS = {
    MY_FILES_ROOT: "My files",
    PHOTOS_ROOT: "Photos",
    TRASH_ROOT: "Trash",
    SHARED_BY_ME_ROOT: "Shared by me",
    SHARED_WITH_ME_ROOT: "Shared with me",
}
ROOT_ICONS = {
    MY_FILES_ROOT: "folder",
    PHOTOS_ROOT: "photos",
    TRASH_ROOT: "delete",
    SHARED_BY_ME_ROOT: "shared",
    SHARED_WITH_ME_ROOT: "shared",
}
# Roots where rename/delete semantics haven't been confirmed against the
# real CLI (Photos definitely doesn't support them via `filesystem`;
# Shared roots are guesses by analogy — content you don't own, or share
# settings, may need entirely different verbs like "leave"/"unshare"
# rather than a plain delete). Context menu is skipped there rather than
# risk a wrong guess.
CONTEXT_MENU_UNSUPPORTED_ROOTS = {PHOTOS_ROOT, SHARED_BY_ME_ROOT, SHARED_WITH_ME_ROOT}

_SIDEBAR_STYLESHEET = """
    QToolButton { text-align: left; padding: 6px 8px; border: none; border-radius: 5px; }
    QToolButton:hover { background: palette(alternate-base); }
    QToolButton:checked { background: palette(highlight); color: palette(highlighted-text); }
    QToolButton#newButton {
        background: #1f9d55; color: #ffffff;
        font-weight: bold; padding: 8px;
    }
    QToolButton#newButton:hover { background: #24b563; }
    QToolButton#newButton:disabled { background: palette(mid); color: palette(dark); }
    QTreeWidget { background: transparent; border: none; outline: none; }
    QTreeWidget QScrollBar:vertical { background: transparent; border: none; width: 8px; margin: 2px 0; }
    QTreeWidget QScrollBar::handle:vertical { background: transparent; border: none; min-height: 24px; border-radius: 4px; }
    QTreeWidget QScrollBar[hovered="true"]::handle:vertical { background: palette(mid); }
    QFrame#rootRow { background: transparent; border-radius: 6px; }
    QFrame#rootRow[selected="true"] { background: palette(highlight); }
    QToolButton#rootMain, QToolButton#rootMain:checked, QToolButton#rootMain:hover { background: transparent; }
    QToolButton#rootMain[selected="true"] { color: palette(highlighted-text); }
    QTreeWidget QScrollBar::add-line:vertical, QTreeWidget QScrollBar::sub-line:vertical { height: 0; border: none; background: transparent; }
    QTreeWidget QScrollBar::add-page:vertical, QTreeWidget QScrollBar::sub-page:vertical { background: transparent; }
    QToolButton#treeToggle, QToolButton#treeToggle:checked { background: transparent; padding: 6px 4px; }
    QToolButton#treeToggle:hover { background: transparent; }
    QLabel#accountLabel {
        color: palette(text);
        font-size: 11px;
        padding: 0 16px 0 4px;
    }
"""

_GRID_BASE_STYLE = """
    QListWidget { border: none; background: transparent; }
    QListWidget::item {
        border-radius: 10px;
        padding: 8px 6px;
        background: palette(alternate-base);
        text-align: center;
    }
    QListWidget::item:hover { background: palette(midlight); }
    QListWidget::item:focus { outline: none; border: none; }
    QListWidget::item:selected {
        background: palette(highlight);
        color: palette(highlighted-text);
    }
"""
_GRID_DRAG_OVER_STYLE = _GRID_BASE_STYLE + (
    "QListWidget { border: 2px dashed palette(highlight); }"
)
_TABLE_BASE_STYLE = """
    QTableWidget { border: none; gridline-color: transparent; }
    QHeaderView::section {
        background: palette(window);
        border: none;
        border-bottom: 1px solid palette(mid);
        padding: 6px 10px;
        font-weight: 600;
    }
    QTableWidget::item { padding: 2px 8px; }
    QTableWidget::item:focus { outline: none; border: none; }
    QTableWidget::item:selected {
        background: palette(highlight);
        color: palette(highlighted-text);
    }
"""
_TABLE_DRAG_OVER_STYLE = _TABLE_BASE_STYLE + (
    "QTableWidget { border: 2px dashed palette(highlight); }"
)

# Applied at the QApplication level (see app.py) so every popup menu and
# dialog matches the rest of the app instead of looking like bare default
# Qt widgets dropped in from nowhere.
APP_STYLESHEET = """
    QMenu {
        background: palette(base);
        border: 1px solid palette(mid);
        border-radius: 8px;
        padding: 4px;
    }
    QMenu::item {
        padding: 6px 24px 6px 10px;
        border-radius: 5px;
        margin: 1px;
    }
    QMenu::icon { padding-left: 6px; }
    QMenu::item:selected {
        background: palette(highlight);
        color: palette(highlighted-text);
    }
    QMenu::separator {
        height: 1px;
        background: palette(mid);
        margin: 4px 8px;
    }

    QMessageBox, QInputDialog, QProgressDialog {
        background: palette(window);
    }
    QMessageBox QPushButton, QInputDialog QPushButton, QProgressDialog QPushButton {
        padding: 6px 18px;
        border-radius: 6px;
        background: palette(button);
        min-width: 60px;
    }
    QMessageBox QPushButton:hover, QInputDialog QPushButton:hover,
    QProgressDialog QPushButton:hover {
        background: palette(midlight);
    }
    QMessageBox QPushButton:default {
        background: palette(highlight);
        color: palette(highlighted-text);
    }
    QInputDialog QLineEdit {
        border: 1px solid palette(mid);
        border-radius: 5px;
        padding: 4px 6px;
    }
    QProgressDialog QProgressBar {
        border: 1px solid palette(mid);
        border-radius: 5px;
        text-align: center;
    }
    QProgressDialog QProgressBar::chunk {
        background: palette(highlight);
        border-radius: 4px;
    }
"""


REPO_URL = "https://github.com/al3xg0r/protondrive-gui"
ABOUT_LINKS = [
    ("Project on GitHub", REPO_URL),
    ("Report a bug", f"{REPO_URL}/issues/new"),
    ("Support the project", "https://nowpayments.io/donation/al3xg0r"),
]


class NoFocusRectStyle(QProxyStyle):
    """Fusion draws a dotted focus rectangle around the current item, which
    looks out of place here. This style simply never draws it."""

    def drawPrimitive(self, element, option, painter, widget=None):
        if element == QStyle.PE_FrameFocusRect:
            return
        super().drawPrimitive(element, option, painter, widget)


class FolderTree(QTreeWidget):
    """Sidebar folder tree. Its preferred height follows the number of visible
    folders (capped), and it may shrink to nothing, so the sidebar layout never
    has to overlap it with the items below. Reporting the size directly avoids
    layouts keeping a stale maximum height."""

    MAX_HEIGHT = 260

    def __init__(self):
        super().__init__()
        self.preferred_height = 0

    def sizeHint(self):
        size = super().sizeHint()
        return QSize(size.width(), min(self.MAX_HEIGHT, self.preferred_height))

    def minimumSizeHint(self):
        return QSize(0, 0)


class AboutDialog(QDialog):
    """The About window. It is a plain dialog rather than a QMessageBox because
    QMessageBox turns word wrap off whenever the text fits its own limit, which
    depends on the screen size, so the list of changes was cut off on large
    screens. Here the text always wraps at a fixed width."""

    TEXT_WIDTH = 460

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("About Proton Drive GUI")
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SetFixedSize)
        layout.setContentsMargins(20, 16, 20, 14)
        self._label = QLabel()
        self._label.setTextFormat(Qt.RichText)
        self._label.setWordWrap(True)
        self._label.setFixedWidth(self.TEXT_WIDTH)
        self._label.setTextInteractionFlags(Qt.TextBrowserInteraction)
        self._label.setOpenExternalLinks(True)
        layout.addWidget(self._label)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)

    def setText(self, html_text: str):
        self._label.setText(html_text)
        self.adjustSize()

    def text(self) -> str:
        return self._label.text()


class _ColourSubmenu:
    """Marks a context-menu entry that opens a list of colour choices."""

    def __init__(self, choices):
        self.choices = choices


class TreeRowStyle(NoFocusRectStyle):
    """For the sidebar tree only. Paints one rounded band across the full width
    of the selected row, like the web app, with the same inset on both sides.
    Hover is not highlighted, so a selected row never gets a second band."""

    INSET_LEFT = 0  # the expand arrow lives in the first few pixels
    INSET_RIGHT = 4
    INSET_Y = 2

    def drawPrimitive(self, element, option, painter, widget=None):
        if element == QStyle.PE_PanelItemViewRow:
            if option.state & QStyle.State_Selected:
                from PySide6.QtCore import QRectF
                from PySide6.QtGui import QPen
                width = widget.viewport().width() if widget is not None else option.rect.right()
                rect = QRectF(
                    self.INSET_LEFT,
                    option.rect.top() + self.INSET_Y,
                    width - self.INSET_LEFT - self.INSET_RIGHT,
                    option.rect.height() - 2 * self.INSET_Y,
                )
                painter.save()
                painter.setRenderHint(QPainter.Antialiasing)
                painter.setPen(QPen(Qt.NoPen))
                painter.setBrush(option.palette.highlight())
                painter.drawRoundedRect(rect, 6, 6)
                painter.restore()
            return
        if element == QStyle.PE_PanelItemViewItem:
            return
        super().drawPrimitive(element, option, painter, widget)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        from . import __version__

        self.setWindowTitle("Proton Drive GUI")
        self.setAcceptDrops(True)
        # A floor narrow enough to still be usable, but wide enough that
        # even icon-only mode (see resizeEvent) never has to hide a
        # button — verified empirically: below a workable width, Qt's
        # toolbar just makes overflowing buttons invisible with no "»"
        # overflow indicator at all, which is worse than a fixed limit.
        self.setMinimumWidth(480)
        self.setMinimumHeight(360)

        self.thread_pool = QThreadPool()
        # PySide6 gotcha: a QRunnable handed to QThreadPool.start() can be
        # garbage-collected by Python before the pool is done with it if
        # nothing else holds a reference (the local `worker` variable in
        # the calling method goes out of scope immediately). When the pool
        # thread then tries to call back into a half-collected Python
        # object, it segfaults rather than raising a catchable exception —
        # this was very likely the cause of a crash/hang seen after login.
        # Every in-flight worker is kept here until it reports
        # finished/error, guaranteeing it stays alive for the whole call.
        self._active_workers: list[Worker] = []
        self._sidebar_buttons: list[QToolButton] = []

        self.cli: ProtonDriveCLI | None = None
        self.items: list[DriveItem] = []
        self.is_logged_in = False
        self.account_email: str | None = None

        self._settings = QSettings(
            QSettings.IniFormat, QSettings.UserScope, "protondrive-gui", "ProtonDriveGUI"
        )
        cache_root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        cache_dir = cache_root / "protondrive-gui"
        self.listing_cache = ListingCache(cache_dir / "listings.json")
        config_root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        self.folder_colors = FolderColorStore(config_root / "protondrive-gui" / "folder_colors.json")
        self._path_uid: dict[str, str] = {}
        self._clipboard = None
        self._color_icons: dict = {}
        self._sort_state = {
            "files": self._load_sort("sort_files", ("name", False)),
            "photos": self._load_sort("sort_photos", ("modified", True)),
        }
        self._folder_sizes: dict[str, list] = self._load_folder_sizes()
        self._size_queue: list[str] = []
        self._size_busy = False
        self._size_gen = 0
        # Sidebar tree as the person left it: shown or hidden, and which folders
        # were expanded.
        self._tree_open = str(self._settings.value("tree_open", "false")).lower() == "true"
        self._tree_expanded = self._load_tree_expanded()
        self._tree_children: dict[str, list[str]] = {}
        self._probe_queue: list[str] = []
        self._probe_busy = False
        self._probe_gen = 0
        saved_theme = self._settings.value("theme", theme.LIGHT)
        self.current_theme = saved_theme if saved_theme in (theme.LIGHT, theme.DARK) else theme.LIGHT
        self._apply_theme(self.current_theme, persist=False)

        # Remember where the user last was, so relaunching doesn't always
        # dump them back at My files root.
        saved_root = self._settings.value("last_root", MY_FILES_ROOT)
        self.current_root = saved_root if saved_root in ROOT_LABELS else MY_FILES_ROOT
        saved_path = self._settings.value("last_path", self.current_root)
        if isinstance(saved_path, str) and saved_path.startswith(self.current_root):
            self.current_path = saved_path
        else:
            self.current_path = self.current_root

        self._build_ui()
        self._apply_root_ui_state(self.current_root)
        self.back_action.setEnabled(self.current_path != self.current_root)
        self._update_breadcrumbs()
        mode = "grid" if self._settings.value("view_mode", "list") == "grid" else "list"
        self._set_view_mode(mode)
        self.list_view_action.setChecked(mode == "list")
        self.grid_view_action.setChecked(mode == "grid")

        saved_geometry = self._settings.value("window/geometry")
        if saved_geometry is not None:
            self.restoreGeometry(saved_geometry)
        else:
            self.resize(1080, 640)

        self._init_cli()

    def closeEvent(self, event):
        self._settings.setValue("window/geometry", self.saveGeometry())
        super().closeEvent(event)

    # -- worker helper -------------------------------------------------------

    def _start_worker(self, fn, *args, on_finished=None, on_error=None, **kwargs):
        """Run fn(*args, **kwargs) on a background thread and keep a
        reference to the worker alive until it's done (see note in
        __init__ about why that's required)."""
        worker = Worker(fn, *args, **kwargs)
        self._active_workers.append(worker)

        def _cleanup():
            try:
                self._active_workers.remove(worker)
            except ValueError:
                pass

        def _handle_finished(result):
            _cleanup()
            if on_finished:
                on_finished(result)

        def _handle_error(message):
            _cleanup()
            (on_error or self._on_error)(message)

        worker.signals.finished.connect(_handle_finished)
        worker.signals.error.connect(_handle_error)
        self.thread_pool.start(worker)
        return worker

    def _start_streaming_worker(self, fn, *args, on_progress, on_finished=None, on_error=None):
        """Like _start_worker, but for the *_with_progress() CLI calls:
        wires the worker's thread-safe `progress` signal through as the
        function's `on_progress` callback, so progress updates emitted
        from the background thread land safely back on the GUI thread."""
        worker = Worker(fn, *args)
        self._active_workers.append(worker)

        def _cleanup():
            try:
                self._active_workers.remove(worker)
            except ValueError:
                pass

        def _handle_finished(result):
            _cleanup()
            if on_finished:
                on_finished(result)

        def _handle_error(message):
            _cleanup()
            (on_error or self._on_error)(message)

        worker.signals.finished.connect(_handle_finished)
        worker.signals.error.connect(_handle_error)
        worker.signals.progress.connect(on_progress)
        # Injected now (not at Worker(...) construction) so the callback
        # can safely close over worker.signals, which only exists once
        # the Worker object itself has been created.
        worker.kwargs["on_progress"] = worker.signals.progress.emit
        self.thread_pool.start(worker)
        return worker

    # -- icons ------------------------------------------------------------

    def _applied_palette(self) -> QPalette:
        """The palette that is actually in effect. self.palette() can still hold
        the desktop's palette while the window is being built at startup (it only
        catches up once the window is shown), and icons bake their colour in when
        they are drawn — so a light theme on a dark desktop got pale icons."""
        return QApplication.palette()

    def _folder_icon(self, uid: str | None, size: int) -> QIcon:
        """Folder icon in the folder's chosen colour, or the default amber one."""
        name = self.folder_colors.get(uid)
        if name is None:
            return self._row_icons["folder"] if size == 20 else self._grid_icons["folder"]
        key = (name, size)
        if key not in self._color_icons:
            self._color_icons[key] = self._icon("folder", size=size, color=QColor(FOLDER_COLORS[name]))
        return self._color_icons[key]

    def _tree_folder_icon(self, uid: str | None) -> QIcon:
        base = self._folder_icon(uid, 20)
        icon = QIcon(base)
        pixmap = base.pixmap(20, 20)
        icon.addPixmap(pixmap, QIcon.Selected)
        icon.addPixmap(pixmap, QIcon.Active)
        return icon

    def _swatch(self, hex_colour: str | None) -> QIcon:
        pixmap = QPixmap(14, 14)
        pixmap.fill(QColor(hex_colour) if hex_colour else Qt.transparent)
        return QIcon(pixmap)

    def _record_uids(self, parent_path: str, items):
        for item in items:
            uid = item.raw.get("uid") if item.raw else None
            if item.is_folder and uid:
                self._path_uid[f"{parent_path}/{item.name}"] = uid

    def _icon(self, name: str, size: int = 20, color: QColor | None = None) -> QIcon:
        color = color or self._applied_palette().color(QPalette.WindowText)
        return make_icon(DRAWERS[name], color, size)

    def _stateful_icon(
        self,
        name: str,
        size: int = 20,
        normal_color: QColor | None = None,
        checked_color: QColor | None = None,
        disabled_color: QColor | None = None,
    ) -> QIcon:
        normal_color = normal_color or self._applied_palette().color(QPalette.WindowText)
        return make_stateful_icon(DRAWERS[name], size, normal_color, checked_color, disabled_color)

    # -- theme ------------------------------------------------------------

    def _apply_theme(self, mode: str, persist: bool):
        app = QApplication.instance()
        app.setStyle("Fusion")
        app.setPalette(theme.palette_for(mode))
        app.setStyleSheet(APP_STYLESHEET)
        if persist:
            self._settings.setValue("theme", mode)

    def toggle_theme(self):
        self.current_theme = theme.DARK if self.current_theme == theme.LIGHT else theme.LIGHT
        self._apply_theme(self.current_theme, persist=True)
        self._rebuild_ui_preserving_state()

    def _rebuild_ui_preserving_state(self):
        # Icons bake in a color at creation time rather than recomputing
        # it live, so a theme switch needs everything that reads
        # self.palette() rebuilt — simplest correct way to do that is to
        # just rebuild the whole UI and restore where we were, rather than
        # hunting down and refreshing every palette-derived icon by hand.
        saved_root = self.current_root
        saved_path = self.current_path
        saved_grid = self.view_stack.currentWidget() is self.grid_panel
        self.removeToolBar(self._toolbar)
        self._sidebar_buttons = []
        self._build_ui()
        self._apply_responsive_layout()
        self._apply_root_ui_state(saved_root)
        self._set_auth_ui(self.is_logged_in)
        # Keep the list/grid choice across a theme switch — the rebuild
        # otherwise drops back to list view.
        self._set_view_mode("grid" if saved_grid else "list")
        self.list_view_action.setChecked(not saved_grid)
        self.grid_view_action.setChecked(saved_grid)
        self.back_action.setEnabled(saved_path != saved_root)
        self._update_breadcrumbs()
        self.refresh()

    # -- setup ---------------------------------------------------------------

    def _sidebar_button(self, action: QAction, object_name: str | None = None) -> QToolButton:
        btn = QToolButton()
        btn.setDefaultAction(action)
        btn.setAutoRaise(True)
        btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        btn.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        btn.setCursor(Qt.PointingHandCursor)
        if object_name:
            btn.setObjectName(object_name)
        self._sidebar_buttons.append(btn)
        return btn

    def _build_ui(self):
        # -- top toolbar: the few actions that act on the current selection --
        toolbar = QToolBar("Main")
        toolbar.setMovable(False)
        toolbar.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.addToolBar(toolbar)
        self._toolbar = toolbar

        self.back_action = QAction(self._icon("back"), "Back", self)
        self.back_action.triggered.connect(self.go_up)
        self.back_action.setEnabled(False)  # we start at the root
        toolbar.addAction(self.back_action)

        toolbar.addSeparator()

        self.upload_action = QAction(self._icon("upload"), "Upload", self)
        self.upload_action.triggered.connect(self.upload_files)
        toolbar.addAction(self.upload_action)

        self.download_action = QAction(self._icon("download"), "Download", self)
        self.download_action.triggered.connect(self.download_selected)
        toolbar.addAction(self.download_action)

        toolbar.addSeparator()

        self.empty_trash_action = QAction(self._icon("delete"), "Empty Trash", self)
        self.empty_trash_action.triggered.connect(self.empty_trash)
        self.empty_trash_action.setVisible(False)  # only shown while browsing Trash
        toolbar.addAction(self.empty_trash_action)

        # Spacer comes last among the left-side actions, so only the
        # account label gets pushed to the far right edge.
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        toolbar.addWidget(spacer)

        self.account_label = QLabel(self._format_account_label())
        self.account_label.setObjectName("accountLabel")
        self.account_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        # Set directly on the label: the sidebar stylesheet doesn't reach
        # widgets in the top toolbar.
        self.account_label.setContentsMargins(0, 0, 16, 0)
        toolbar.addWidget(self.account_label)

        # -- left sidebar: create, navigate, account --
        sidebar = QWidget()
        sidebar.setStyleSheet(_SIDEBAR_STYLESHEET)
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(8, 10, 8, 10)
        sidebar_layout.setSpacing(3)
        self._sidebar = sidebar
        sidebar.installEventFilter(self)

        self.new_action = QAction(
            self._stateful_icon(
                "plus",
                normal_color=QColor("#ffffff"),
                disabled_color=self._applied_palette().color(QPalette.Disabled, QPalette.WindowText),
            ),
            "New",
            self,
        )
        self.new_action.triggered.connect(self._show_new_menu)
        self._new_button = self._sidebar_button(self.new_action, "newButton")
        sidebar_layout.addWidget(self._new_button)
        sidebar_layout.addSpacing(10)

        highlighted_text = self._applied_palette().color(QPalette.HighlightedText)
        self.root_actions: dict[str, QAction] = {}
        for root in (MY_FILES_ROOT, PHOTOS_ROOT, TRASH_ROOT):
            action = QAction(
                self._stateful_icon(ROOT_ICONS[root], checked_color=highlighted_text),
                ROOT_LABELS[root],
                self,
            )
            action.setCheckable(True)
            action.triggered.connect(lambda _checked=False, r=root: self.switch_root(r))
            button = self._sidebar_button(action)
            if root == MY_FILES_ROOT:
                self._my_files_row = QFrame()
                self._my_files_row.setObjectName("rootRow")
                row = QHBoxLayout(self._my_files_row)
                row.setContentsMargins(0, 0, 0, 0)
                row.setSpacing(0)
                button.setObjectName("rootMain")
                self._my_files_button = button
                row.addWidget(button, 1)
                self._tree_toggle = QToolButton()
                self._tree_toggle.setObjectName("treeToggle")
                self._tree_toggle.setFixedWidth(26)
                self._tree_toggle.setAutoRaise(True)
                self._tree_toggle.setCheckable(True)
                self._tree_toggle.setCursor(Qt.PointingHandCursor)
                self._tree_toggle.setChecked(getattr(self, "_tree_open", False))
                self._tree_toggle.toggled.connect(self._toggle_folder_tree)
                row.addWidget(self._tree_toggle)
                sidebar_layout.addWidget(self._my_files_row)
                self.folder_tree = self._build_folder_tree()
                sidebar_layout.addWidget(self.folder_tree)
                self._toggle_folder_tree_arrow(getattr(self, "_tree_open", False))
                action.toggled.connect(lambda _=False: self._sync_my_files_row())
                if self._tree_open:
                    self.folder_tree.setVisible(True)
                    if self.cli:  # at startup the login check loads it instead
                        self._load_tree_roots()
            else:
                sidebar_layout.addWidget(button)
            self.root_actions[root] = action

        divider = QFrame()
        divider.setFrameShape(QFrame.HLine)
        divider.setFrameShadow(QFrame.Sunken)
        sidebar_layout.addWidget(divider)

        for root in (SHARED_BY_ME_ROOT, SHARED_WITH_ME_ROOT):
            action = QAction(
                self._stateful_icon(ROOT_ICONS[root], checked_color=highlighted_text),
                ROOT_LABELS[root],
                self,
            )
            action.setCheckable(True)
            action.triggered.connect(lambda _checked=False, r=root: self.switch_root(r))
            sidebar_layout.addWidget(self._sidebar_button(action))
            self.root_actions[root] = action

        sidebar_layout.addStretch(1)

        theme_label = "Light theme" if self.current_theme == theme.DARK else "Dark theme"
        self.theme_action = QAction(self._icon("theme"), theme_label, self)
        self.theme_action.triggered.connect(self.toggle_theme)
        sidebar_layout.addWidget(self._sidebar_button(self.theme_action))

        self._login_icon = self._icon("login")
        self._logout_icon = self._icon("logout")
        self.login_action = QAction(self._login_icon, "Log in", self)
        self.login_action.triggered.connect(self.toggle_auth)
        sidebar_layout.addWidget(self._sidebar_button(self.login_action))

        self.about_action = QAction(self._icon("about"), "About", self)
        self.about_action.triggered.connect(self.show_about)
        sidebar_layout.addWidget(self._sidebar_button(self.about_action))

        self.root_actions[self.current_root].setChecked(True)

        # Same color coding used everywhere an item shows up — list rows
        # and grid tiles alike — so a photo looks like a photo whether
        # you're browsing My files or Photos. Row icons are drawn at
        # their real display size rather than a small size later stretched
        # by Qt, which looked blurry/pixelated in testing.
        folder_color = QColor("#e8a838")
        file_color = QColor("#8a8f98")
        photo_color = QColor("#4f9ce8")
        video_color = QColor("#e0654f")
        spreadsheet_color = QColor("#3fa86e")
        archive_color = QColor("#b08650")
        audio_color = QColor("#9b6fe0")

        self._row_icons = {
            "folder": self._icon("folder", size=20, color=folder_color),
            "file": self._icon("file", size=20, color=file_color),
            "photo": self._icon("photos", size=20, color=photo_color),
            "video": self._icon("video", size=20, color=video_color),
            "spreadsheet": self._icon("spreadsheet", size=20, color=spreadsheet_color),
            "archive": self._icon("archive", size=20, color=archive_color),
            "audio": self._icon("audio", size=20, color=audio_color),
        }
        self._grid_icons = {
            "folder": self._icon("folder", size=48, color=folder_color),
            "file": self._icon("file", size=48, color=file_color),
            "photo": self._icon("photos", size=48, color=photo_color),
            "video": self._icon("video", size=48, color=video_color),
            "spreadsheet": self._icon("spreadsheet", size=48, color=spreadsheet_color),
            "archive": self._icon("archive", size=48, color=archive_color),
            "audio": self._icon("audio", size=48, color=audio_color),
        }

        # -- content area: breadcrumb/path row + the file list itself --
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(6, 6, 6, 6)

        crumb_row = QHBoxLayout()

        self.refresh_action = QAction(self._icon("refresh"), "Refresh", self)
        self.refresh_action.triggered.connect(self.refresh)
        refresh_btn = QToolButton()
        refresh_btn.setDefaultAction(self.refresh_action)
        refresh_btn.setToolButtonStyle(Qt.ToolButtonIconOnly)
        refresh_btn.setAutoRaise(True)
        crumb_row.addWidget(refresh_btn)

        self.goto_path_button = QToolButton()
        self.goto_path_button.setText("\u2026")
        self.goto_path_button.setToolTip("Go to path\u2026")
        self.goto_path_button.setAutoRaise(True)
        self.goto_path_button.clicked.connect(self._prompt_goto_path)
        crumb_row.addWidget(self.goto_path_button)

        self.breadcrumb_bar = QHBoxLayout()
        crumb_row.addLayout(self.breadcrumb_bar)
        crumb_row.addStretch(1)

        self.sort_button = QToolButton()
        self.sort_button.setIcon(self._icon("sort"))
        self.sort_button.setToolTip("Sort by\u2026")
        self.sort_button.setAutoRaise(True)
        self.sort_button.setPopupMode(QToolButton.InstantPopup)
        self.sort_button.setCursor(Qt.PointingHandCursor)
        self._sort_menu = QMenu(self)
        self._sort_key_actions = {}
        key_group = QActionGroup(self)
        for key, label in (("name", "Name"), ("modified", "Date modified")):
            act = self._sort_menu.addAction(label)
            act.setCheckable(True)
            key_group.addAction(act)
            act.triggered.connect(lambda _=False, k=key: self._choose_sort(k))
            self._sort_key_actions[key] = act
        self._sort_menu.addSeparator()
        self._sort_dir_actions = {}
        dir_group = QActionGroup(self)
        for descending, label in ((False, "Ascending"), (True, "Descending")):
            act = self._sort_menu.addAction(label)
            act.setCheckable(True)
            dir_group.addAction(act)
            act.triggered.connect(lambda _=False, d=descending: self._set_sort_direction(d))
            self._sort_dir_actions[descending] = act
        self._sort_menu.aboutToShow.connect(self._sync_sort_menu)
        self.sort_button.setMenu(self._sort_menu)
        crumb_row.addWidget(self.sort_button)

        view_mode_group = QActionGroup(self)
        view_mode_group.setExclusive(True)
        self.list_view_action = QAction(self._icon("list_view"), "List view", self)
        self.list_view_action.setCheckable(True)
        self.list_view_action.setChecked(True)
        self.list_view_action.triggered.connect(lambda: self._set_view_mode("list"))
        view_mode_group.addAction(self.list_view_action)
        list_btn = QToolButton()
        list_btn.setDefaultAction(self.list_view_action)
        list_btn.setToolButtonStyle(Qt.ToolButtonIconOnly)
        list_btn.setAutoRaise(True)
        crumb_row.addWidget(list_btn)

        self.grid_view_action = QAction(self._icon("grid_view"), "Grid view", self)
        self.grid_view_action.setCheckable(True)
        self.grid_view_action.triggered.connect(lambda: self._set_view_mode("grid"))
        view_mode_group.addAction(self.grid_view_action)
        grid_btn = QToolButton()
        grid_btn.setDefaultAction(self.grid_view_action)
        grid_btn.setToolButtonStyle(Qt.ToolButtonIconOnly)
        grid_btn.setAutoRaise(True)
        crumb_row.addWidget(grid_btn)

        content_layout.addLayout(crumb_row)

        self.view_stack = QStackedWidget()

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Name", "Size", "Modified"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setHighlightSections(False)
        self.table.horizontalHeader().setSectionsClickable(True)
        self.table.horizontalHeader().sectionClicked.connect(self._on_header_clicked)
        # A classic spreadsheet look (row numbers, hard grid lines) is
        # what made this feel dated / "like an old PC folder" in testing —
        # dropped in favor of the row-list look real file managers use.
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setIconSize(QSize(20, 20))
        self.table.setStyleSheet(_TABLE_BASE_STYLE)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.cellDoubleClicked.connect(self._row_double_clicked)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu_table)
        self._table_style = NoFocusRectStyle("Fusion")  # own Fusion copy: no dangling base style
        self._table_style.setParent(self)
        self.table.setStyle(self._table_style)
        self.table.installEventFilter(self)
        self.table.viewport().installEventFilter(self)
        self.view_stack.addWidget(self.table)

        self.grid = QListWidget()
        self.grid.setViewMode(QListWidget.IconMode)
        self.grid.setIconSize(QSize(56, 56))
        self.grid.setResizeMode(QListWidget.Adjust)
        self.grid.setMovement(QListWidget.Static)
        # A fixed grid cell size is what actually makes this a *grid* —
        # without it, Qt lays items out by natural per-item size (varies
        # with filename length), producing the ragged/uneven flow seen
        # in testing rather than clean aligned rows and columns.
        self.grid.setGridSize(QSize(132, 120))
        self.grid.setUniformItemSizes(True)
        self.grid.setWordWrap(True)
        self.grid.setSpacing(4)
        self.grid.setStyleSheet(_GRID_BASE_STYLE)
        self.grid.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.grid.itemDoubleClicked.connect(
            lambda item: self._row_double_clicked(self.grid.row(item), 0)
        )
        self.grid.setContextMenuPolicy(Qt.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._show_context_menu_grid)
        self._grid_style = NoFocusRectStyle("Fusion")  # own Fusion copy: no dangling base style
        self._grid_style.setParent(self)
        self.grid.setStyle(self._grid_style)
        self.grid.installEventFilter(self)
        self.grid.viewport().installEventFilter(self)
        self.grid.viewport().setAutoFillBackground(False)
        self.grid_panel = QFrame()
        self.grid_panel.setObjectName("gridPanel")
        self.grid_panel.setStyleSheet("QFrame#gridPanel { background: palette(base); }")
        grid_panel_layout = QVBoxLayout(self.grid_panel)
        grid_panel_layout.setContentsMargins(12, 18, 12, 0)
        grid_panel_layout.setSpacing(0)
        grid_panel_layout.addWidget(self.grid)
        self.view_stack.addWidget(self.grid_panel)

        content_layout.addWidget(self.view_stack)

        # -- assemble: sidebar (left) + content, as the central widget --
        outer = QWidget()
        outer_layout = QHBoxLayout(outer)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(0)
        outer_layout.addWidget(sidebar)
        outer_layout.addWidget(content, 1)

        self.setCentralWidget(outer)
        self.setStatusBar(QStatusBar())
        self._update_breadcrumbs()

    def _init_cli(self):
        try:
            self.cli = ProtonDriveCLI()
        except ProtonDriveNotFoundError as e:
            QMessageBox.critical(self, "proton-drive not found", str(e))
            self.statusBar().showMessage("proton-drive CLI not found", 5000)
            return
        self._refresh_auth_state(then_refresh=True)

    # -- view mode (list / grid) --------------------------------------------------

    # -- sidebar folder tree ----------------------------------------------------

    def _build_folder_tree(self) -> QTreeWidget:
        tree = FolderTree()
        tree.setObjectName("folderTree")
        tree.setHeaderHidden(True)
        tree.setFrameShape(QFrame.NoFrame)
        tree.setIndentation(14)
        tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        tree.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        tree.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        tree.setSelectionMode(QAbstractItemView.SingleSelection)
        tree.setFocusPolicy(Qt.NoFocus)
        self._tree_style = TreeRowStyle("Fusion")
        self._tree_style.setParent(self)
        tree.setStyle(self._tree_style)
        tree.setMouseTracking(True)
        tree.viewport().setMouseTracking(True)
        tree.verticalScrollBar().setProperty("hovered", False)
        for watched in (tree, tree.viewport(), tree.verticalScrollBar()):
            watched.installEventFilter(self)
        if not hasattr(self, "_tree_hover_timer"):
            self._tree_hover_timer = QTimer(self)
            self._tree_hover_timer.setSingleShot(True)
            self._tree_hover_timer.timeout.connect(self._tree_hover_check)
        tree.itemExpanded.connect(self._on_tree_expanded)
        tree.itemCollapsed.connect(self._on_tree_collapsed)
        tree.itemClicked.connect(self._on_tree_clicked)
        tree.setVisible(False)
        return tree

    def _set_tree_hovered(self, flag: bool):
        bar = self.folder_tree.verticalScrollBar()
        if bool(bar.property("hovered")) == flag:
            return
        bar.setProperty("hovered", flag)
        bar.style().unpolish(bar)
        bar.style().polish(bar)
        bar.update()

    def _tree_hover_show(self):
        self._set_tree_hovered(True)
        self._tree_hover_timer.start(300)

    def _tree_hover_check(self):
        tree = self.folder_tree
        inside = tree.rect().contains(tree.mapFromGlobal(QCursor.pos()))
        if inside:
            self._tree_hover_timer.start(300)
        else:
            self._set_tree_hovered(False)

    def _toggle_folder_tree_arrow(self, open_: bool):
        self._sync_my_files_row()

    def _sync_my_files_row(self):
        """The row is highlighted when My files is the current section, and the
        arrow sits inside that highlight, drawn in the matching text colour."""
        if not hasattr(self, "_tree_toggle") or not hasattr(self, "_my_files_row"):
            return
        my_action = self.root_actions.get(MY_FILES_ROOT)
        selected = bool(my_action and my_action.isChecked())
        # The property goes on the button itself as well as the row: Qt does not
        # re-evaluate a child's style when only an ancestor's property changes,
        # which left the label white after the highlight had gone.
        for widget in (self._my_files_row, self._my_files_button):
            widget.setProperty("selected", selected)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
        role = QPalette.HighlightedText if selected else QPalette.WindowText
        colour = self._applied_palette().color(role)
        name = "chevron_down" if self._tree_open_flag() else "chevron_right"
        self._tree_toggle.setIcon(self._icon(name, size=14, color=colour))
        self._tree_toggle.setToolTip("Hide folders" if self._tree_open_flag() else "Show folders")

    def _load_tree_expanded(self) -> set:
        try:
            paths = json.loads(str(self._settings.value("tree_expanded", "[]")))
        except ValueError:
            return set()
        return {p for p in paths if isinstance(p, str)} if isinstance(paths, list) else set()

    def _save_tree_expanded(self):
        self._settings.setValue("tree_expanded", json.dumps(sorted(self._tree_expanded)))

    def _on_tree_collapsed(self, node):
        self._tree_expanded.discard(node.data(0, Qt.UserRole))
        self._save_tree_expanded()

    def _toggle_folder_tree(self, open_: bool):
        self._tree_open = open_
        self._settings.setValue("tree_open", "true" if open_ else "false")
        self._toggle_folder_tree_arrow(open_)
        self.folder_tree.setVisible(open_)
        if open_ and self.cli:
            self._load_tree_roots()
        self._fit_tree_height()

    def _load_tree_roots(self):
        self._start_worker(
            self.cli.list_dir,
            MY_FILES_ROOT,
            on_finished=self._fill_tree_roots,
            on_error=lambda _msg: None,
        )

    def _fill_tree_roots(self, items):
        self._record_uids(MY_FILES_ROOT, items)
        names = sorted((i.name for i in items if i.is_folder), key=str.lower)
        self._tree_children[MY_FILES_ROOT] = names
        self.folder_tree.clear()
        for name in names:
            self._add_tree_node(self.folder_tree, f"{MY_FILES_ROOT}/{name}", name)
        self._fit_tree_height()
        self._sync_tree_selection()

    TREE_ROW_HEIGHT = 28

    def _add_tree_node(self, parent, path: str, name: str):
        node = QTreeWidgetItem([name])
        node.setIcon(0, self._tree_folder_icon(self._path_uid.get(path)))
        node.setSizeHint(0, QSize(0, self.TREE_ROW_HEIGHT))
        node.setData(0, Qt.UserRole, path)
        if isinstance(parent, QTreeWidget):
            parent.addTopLevelItem(node)
        else:
            parent.addChild(node)
        self._apply_subfolder_state(node, path)
        self._queue_subfolder_probe(path)

    def _apply_subfolder_state(self, node, path: str):
        """Shows an expand arrow only when the folder is known to contain
        subfolders. A placeholder child is what makes Qt draw the arrow; it is
        removed when the real children are added."""
        if node.data(0, Qt.UserRole + 1):
            return  # already expanded and filled
        node.takeChildren()
        names = self._tree_children.get(path)
        if names:
            node.addChild(QTreeWidgetItem([""]))
            if path in self._tree_expanded:
                node.setExpanded(True)  # loads its children, and so on down

    def _queue_subfolder_probe(self, path: str):
        if path in self._tree_children or path in self._probe_queue:
            return
        if path == getattr(self, "_priority_probe", None):
            self._priority_probe = None
            self._probe_queue.insert(0, path)
        else:
            self._probe_queue.append(path)
        self._pump_subfolder_probe()

    def _pump_subfolder_probe(self):
        if self._probe_busy or not self._probe_queue or not self.cli:
            return
        path = self._probe_queue.pop(0)
        self._probe_busy = True
        gen = self._probe_gen
        self._start_worker(
            self.cli.list_dir,
            path,
            on_finished=lambda items, p=path, g=gen: self._on_subfolder_probe(p, g, items),
            on_error=lambda _msg, p=path, g=gen: self._on_subfolder_probe(p, g, None),
        )

    def _on_subfolder_probe(self, path: str, gen: int, items):
        self._probe_busy = False
        if gen == self._probe_gen and items is not None:
            self._record_uids(path, items)
            self._tree_children[path] = sorted((i.name for i in items if i.is_folder), key=str.lower)
            node = self._find_tree_item(path)
            if node is not None:
                self._apply_subfolder_state(node, path)
            self._fit_tree_height()
        self._pump_subfolder_probe()

    def _on_tree_expanded(self, node):
        self._tree_expanded.add(node.data(0, Qt.UserRole))
        self._save_tree_expanded()
        if node.data(0, Qt.UserRole + 1):
            return
        node.setData(0, Qt.UserRole + 1, True)
        path = node.data(0, Qt.UserRole)
        names = self._tree_children.get(path)
        if names is not None:
            self._fill_tree_children(path, names)
        else:
            self._start_worker(
                self.cli.list_dir,
                path,
                on_finished=lambda items, p=path: (
                    self._record_uids(p, items),
                    self._fill_tree_children(p, sorted((i.name for i in items if i.is_folder), key=str.lower)),
                ),
                on_error=lambda _msg, p=path: self._fill_tree_children(p, []),
            )

    def _fill_tree_children(self, path: str, names):
        # Look the node up by path at callback time: the tree may have been
        # rebuilt while the listing was running, and the old node may be gone.
        node = self._find_tree_item(path)
        if node is None:
            return
        self._tree_children[path] = list(names)
        node.takeChildren()
        for name in names:
            self._add_tree_node(node, f"{path}/{name}", name)
        self._fit_tree_height()
        self._sync_tree_selection()

    def _fit_tree_height(self):
        tree = self.folder_tree
        count = 0
        stack = [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]
        while stack:
            node = stack.pop()
            if node.data(0, Qt.UserRole):
                count += 1
                stack.extend(node.child(i) for i in range(node.childCount()))
        row = tree.sizeHintForRow(0) if tree.topLevelItemCount() else 22
        tree.preferred_height = min(FolderTree.MAX_HEIGHT, count * max(row, 20) + 4) if count else 0
        self._size_folder_tree()

    def _size_folder_tree(self):
        """Gives the tree the height it wants, but never more than the sidebar
        has left after everything else. Fixed sizes keep Qt's layout from
        caching a stale height, and nothing can overlap the items below."""
        tree = getattr(self, "folder_tree", None)
        if tree is None or not tree.isVisible():
            return
        layout = self._sidebar.layout()
        others = 0
        for i in range(layout.count()):
            item = layout.itemAt(i)
            if item.widget() is tree or item.isEmpty():
                continue
            others += item.sizeHint().height()
        margins = layout.contentsMargins().top() + layout.contentsMargins().bottom()
        # Qt puts spacing between every item, including the ones that are empty.
        spacing = layout.spacing() * max(0, layout.count() - 1)
        room = self._sidebar.height() - margins - spacing - others
        wanted = getattr(tree, "preferred_height", 0)
        tree.setFixedHeight(max(0, min(wanted, room)))

    def _find_tree_item(self, path: str):
        stack = [self.folder_tree.topLevelItem(i) for i in range(self.folder_tree.topLevelItemCount())]
        while stack:
            node = stack.pop()
            if node.data(0, Qt.UserRole) == path:
                return node
            stack.extend(node.child(i) for i in range(node.childCount()))
        return None

    def _on_tree_clicked(self, node, _column):
        path = node.data(0, Qt.UserRole)
        if not path:
            return
        self.current_root = MY_FILES_ROOT
        self._apply_root_ui_state(MY_FILES_ROOT)
        self.navigate_to(path)

    def _sync_tree_selection(self):
        tree = getattr(self, "folder_tree", None)
        if tree is None:
            return
        node = self._find_tree_item(self.current_path) if self.current_root == MY_FILES_ROOT else None
        if node is not None:
            tree.setCurrentItem(node)
            if self.current_path != MY_FILES_ROOT:
                self.root_actions[MY_FILES_ROOT].setChecked(False)
        else:
            tree.clearSelection()

    def _reload_folder_tree(self):
        tree = getattr(self, "folder_tree", None)
        if tree is not None and tree.isVisible() and self.cli:
            self._load_tree_roots()

    # -- sorting ----------------------------------------------------------------

    def _sort_context(self) -> str:
        return "photos" if self.current_root == PHOTOS_ROOT else "files"

    def _load_sort(self, setting: str, default: tuple) -> tuple:
        try:
            key, direction = str(self._settings.value(setting, "")).split(":")
        except ValueError:
            return default
        if key in SORT_KEYS and direction in ("asc", "desc"):
            return key, direction == "desc"
        return default

    def _save_sort(self):
        for context, setting in (("files", "sort_files"), ("photos", "sort_photos")):
            key, descending = self._sort_state[context]
            self._settings.setValue(setting, f"{key}:{'desc' if descending else 'asc'}")

    def _update_header_labels(self):
        key, descending = self._sort_state[self._sort_context()]
        arrow = " \u25bc" if descending else " \u25b2"
        names = (("name", "Name"), ("size", "Size"), ("modified", "Modified"))  # Size is shown, not sortable
        self.table.setHorizontalHeaderLabels([n + (arrow if k == key else "") for k, n in names])

    def _sync_sort_menu(self):
        key, descending = self._sort_state[self._sort_context()]
        self._sort_key_actions[key].setChecked(True)
        self._sort_dir_actions[descending].setChecked(True)

    def _on_header_clicked(self, column: int):
        # Column 0 is Name, column 2 is Modified; Size is not a sort key.
        key = {0: "name", 2: "modified"}.get(column)
        if key is not None:
            self._choose_sort(key)

    def _choose_sort(self, key: str):
        context = self._sort_context()
        current_key, descending = self._sort_state[context]
        if key == current_key:
            descending = not descending
        else:
            # Biggest and newest first is what is usually wanted; names go A to Z.
            descending = key == "modified"
        self._sort_state[context] = (key, descending)
        self._resort()

    def _set_sort_direction(self, descending: bool):
        context = self._sort_context()
        self._sort_state[context] = (self._sort_state[context][0], descending)
        self._resort()

    def _resort(self):
        """Re-order what is on screen and keep the selection on the same items."""
        self._save_sort()
        selected = {self.items[r].name for r in self._selected_rows() if r < len(self.items)}
        # Qt remembers a selection by row number, so rows that were selected would
        # now point at different files. Clear it, then select the same files again.
        self.table.clearSelection()
        self.grid.clearSelection()
        self._on_list_loaded(self.items)
        if not selected:
            return
        on_grid = self.view_stack.currentWidget() is self.grid_panel
        for row, item in enumerate(self.items):
            if item.name not in selected:
                continue
            if on_grid:
                self.grid.item(row).setSelected(True)
            else:
                self.table.selectionModel().select(
                    self.table.model().index(row, 0),
                    QItemSelectionModel.Select | QItemSelectionModel.Rows,
                )

    def _tree_open_flag(self) -> bool:
        return bool(getattr(self, "_tree_open", False))

    def _set_view_mode(self, mode: str):
        self.view_stack.setCurrentWidget(self.grid_panel if mode == "grid" else self.table)
        if hasattr(self, "_settings"):
            self._settings.setValue("view_mode", "grid" if mode == "grid" else "list")

    def _selected_rows(self) -> list[int]:
        if self.view_stack.currentWidget() is self.grid_panel:
            return sorted({self.grid.row(it) for it in self.grid.selectedItems()})
        return sorted({idx.row() for idx in self.table.selectedIndexes()})

    # -- responsive layout -------------------------------------------------------

    _SIDEBAR_TEXT_THRESHOLD = 760
    _TOOLBAR_TEXT_THRESHOLD = 620
    _SIDEBAR_WIDE = 180
    _SIDEBAR_NARROW = 52

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def _apply_responsive_layout(self):
        """Sidebar width, button styles and toolbar mode follow the window
        width. Kept separate from resizeEvent because the UI is also rebuilt
        without any resize (theme switch), and the new widgets need these
        applied straight away or the sidebar grows to fit its widest item."""
        sidebar_wide = self.width() >= self._SIDEBAR_TEXT_THRESHOLD
        sidebar_style = Qt.ToolButtonTextBesideIcon if sidebar_wide else Qt.ToolButtonIconOnly
        for btn in self._sidebar_buttons:
            if btn.toolButtonStyle() != sidebar_style:
                btn.setToolButtonStyle(sidebar_style)
        new_width = self._SIDEBAR_WIDE if sidebar_wide else self._SIDEBAR_NARROW
        if self._sidebar.minimumWidth() != new_width:
            self._sidebar.setFixedWidth(new_width)
        if hasattr(self, "_tree_toggle"):
            self._tree_toggle.setVisible(sidebar_wide)
            self.folder_tree.setVisible(sidebar_wide and self._tree_open_flag())

        top_style = (
            Qt.ToolButtonIconOnly
            if self.width() < self._TOOLBAR_TEXT_THRESHOLD
            else Qt.ToolButtonTextBesideIcon
        )
        if self._toolbar.toolButtonStyle() != top_style:
            self._toolbar.setToolButtonStyle(top_style)

    # -- keyboard shortcuts -------------------------------------------------------

    def eventFilter(self, obj, event):
        if obj is getattr(self, "_sidebar", None) and event.type() == QEvent.Resize:
            # The sidebar has its new height now: fit the tree to what is left.
            self._size_folder_tree()
        tree = getattr(self, "folder_tree", None)
        if tree is not None and obj in (tree, tree.viewport(), tree.verticalScrollBar()) and event.type() in (
            QEvent.Enter, QEvent.HoverEnter, QEvent.HoverMove, QEvent.MouseMove, QEvent.Wheel,
        ):
            self._tree_hover_show()
        if event.type() == QEvent.MouseButtonPress and obj in (
            self.table.viewport(),
            self.grid.viewport(),
        ):
            # Clicking empty space clears the selection, but Qt keeps the
            # current item, which keeps drawing a focus rectangle around it.
            view = self.table if obj is self.table.viewport() else self.grid
            if not view.indexAt(event.position().toPoint()).isValid():
                view.clearSelection()
                view.setCurrentIndex(QModelIndex())
            return False
        if (
            event.type() == QEvent.KeyPress
            and obj in (self.table, self.grid)
            and self.current_root == MY_FILES_ROOT
            and event.modifiers() & Qt.ControlModifier
            and event.key() in (Qt.Key_C, Qt.Key_X, Qt.Key_V)
        ):
            if event.key() == Qt.Key_V:
                self._paste()
            elif self._selected_rows():
                self._copy_or_cut_selected(event.key() == Qt.Key_X)
            return True
        if (
            event.type() == QEvent.KeyPress
            and event.key() == Qt.Key_Delete
            and obj in (self.table, self.grid)
            and self.current_root == MY_FILES_ROOT
            and self._selected_rows()
        ):
            self._delete_selected()
            return True
        return super().eventFilter(obj, event)

    # -- navigation ------------------------------------------------------------

    def _display_path(self, actual_path: str) -> str:
        """Show paths rooted at "/" in the UI even though the CLI's real
        root is e.g. "/my-files" or "/photos" — users shouldn't have to
        know or type that prefix."""
        root = self.current_root
        if actual_path == root:
            return "/"
        if actual_path.startswith(root + "/"):
            return actual_path[len(root):]
        return actual_path

    def _actual_path(self, display_path: str) -> str:
        display_path = display_path.strip() or "/"
        if not display_path.startswith("/"):
            display_path = f"/{display_path}"
        if display_path == "/":
            return self.current_root
        return self.current_root + display_path

    def _apply_root_ui_state(self, root: str):
        self.goto_path_button.setEnabled(root != PHOTOS_ROOT)
        self.new_action.setEnabled(root == MY_FILES_ROOT)
        self.upload_action.setEnabled(root not in (TRASH_ROOT, SHARED_WITH_ME_ROOT))
        self.empty_trash_action.setVisible(root == TRASH_ROOT)
        for r, action in self.root_actions.items():
            action.setChecked(r == root)

    def switch_root(self, root: str):
        self.current_root = root
        self._apply_root_ui_state(root)
        self.navigate_to(root)

    def _prompt_goto_path(self):
        text, ok = QInputDialog.getText(
            self, "Go to path", "Path:", text=self._display_path(self.current_path)
        )
        if not ok or not text.strip():
            return
        self.navigate_to(self._actual_path(text))

    def navigate_to(self, path: str):
        self.current_path = path if path.startswith("/") else f"/{path}"
        self.back_action.setEnabled(self.current_path != self.current_root)
        self._update_breadcrumbs()
        self._settings.setValue("last_root", self.current_root)
        self._settings.setValue("last_path", self.current_path)
        self._sync_tree_selection()
        self.refresh()

    def _update_breadcrumbs(self):
        while self.breadcrumb_bar.count():
            item = self.breadcrumb_bar.takeAt(0)
            widget = item.widget()
            if widget:
                # Removing from the layout doesn't hide it immediately —
                # deleteLater()'s actual cleanup waits for the event loop,
                # which briefly left the old crumb rendered on top of the
                # new one (visible in testing). Hide synchronously first.
                widget.hide()
                widget.deleteLater()

        def add_crumb(text: str, target: str, current: bool):
            btn = QToolButton()
            btn.setText(text)
            btn.setAutoRaise(True)
            font = btn.font()
            font.setBold(current)
            btn.setFont(font)
            btn.setEnabled(not current)
            btn.clicked.connect(lambda: self.navigate_to(target))
            self.breadcrumb_bar.addWidget(btn)

        segments = [s for s in self._display_path(self.current_path).split("/") if s]
        add_crumb(ROOT_LABELS.get(self.current_root, "/"), self.current_root, not segments)

        accumulated = ""
        for i, seg in enumerate(segments):
            self.breadcrumb_bar.addWidget(QLabel("\u203a"))
            accumulated += f"/{seg}"
            add_crumb(seg, self.current_root + accumulated, i == len(segments) - 1)

    def go_up(self):
        if self.current_path in ("/", "", self.current_root):
            return
        parent = str(PurePosixPath(self.current_path).parent)
        # Never let "Back" escape above the current root into the raw
        # virtual-section root ("/devices", ...).
        if not (parent + "/").startswith(self.current_root + "/") and parent != self.current_root:
            parent = self.current_root
        self.navigate_to(parent)

    def _row_double_clicked(self, row: int, _col: int):
        item = self.items[row]
        if item.is_folder:
            new_path = f"{self.current_path.rstrip('/')}/{item.name}"
            self.navigate_to(new_path)

    def _show_context_menu_table(self, pos):
        index = self.table.indexAt(pos)
        if not index.isValid():
            self._open_background_menu(self.table.viewport().mapToGlobal(pos))
            return
        row = index.row()
        if row not in self._selected_rows():
            self.table.selectRow(row)
        self._open_context_menu(row, self.table.viewport().mapToGlobal(pos))

    def _show_context_menu_grid(self, pos):
        item = self.grid.itemAt(pos)
        if item is None:
            self._open_background_menu(self.grid.viewport().mapToGlobal(pos))
            return
        row = self.grid.row(item)
        if row not in self._selected_rows():
            self.grid.clearSelection()
            item.setSelected(True)
        self._open_context_menu(row, self.grid.viewport().mapToGlobal(pos))

    def _context_menu_entries(self, row: int) -> list:
        """Menu contents for one row, as ordered entries of
        (label, icon key, handler, enabled); None is a separator."""
        information = ("Information\u2026", "about", lambda: self._show_properties(row), True)
        if self.current_root == TRASH_ROOT:
            return [
                ("Restore", "refresh", lambda: self._restore_selected(), True),
                ("Delete Permanently\u2026", "delete", lambda: self._permanently_delete_selected(), True),
                None,
                information,
            ]
        if self.current_root == PHOTOS_ROOT:
            return [
                ("Download", "download", lambda: self.download_selected(), True),
                None,
                information,
            ]
        if self.current_root == MY_FILES_ROOT:
            return [
                ("Download", "download", lambda: self.download_selected(), True),
                ("Share\u2026", "shared", lambda: self._share_item(row), True),
                None,
                ("Move to folder\u2026", "folder", lambda: self._move_selected(), True),
                ("Make a copy", "file", lambda: self._copy_selected(), True),
                *([("Folder colour", "folder", _ColourSubmenu(self._colour_choices()), True)]
                  if self.items and self.items[row].is_folder else []),
                ("Copy", "file", lambda: self._copy_or_cut_selected(False), True),
                ("Cut", "file", lambda: self._copy_or_cut_selected(True), True),
                ("Rename\u2026", "rename", lambda: self._rename_item(row), True),
                information,
                None,
                ("Move to Trash\u2026", "delete", lambda: self._delete_selected(), True),
            ]
        # Shared roots: Information only, until their verbs are confirmed.
        return [information]

    def _open_context_menu(self, row: int, global_pos):
        menu = QMenu(self)
        bound = []
        for entry in self._context_menu_entries(row):
            if entry is None:
                menu.addSeparator()
                continue
            label, icon_key, handler, enabled = entry
            if isinstance(handler, _ColourSubmenu):
                sub = menu.addMenu(self._icon(icon_key, size=16), label)
                for choice_label, colour_name in handler.choices:
                    hex_colour = FOLDER_COLORS.get(colour_name) if colour_name else None
                    act = sub.addAction(self._swatch(hex_colour), choice_label)
                    bound.append((act, lambda n=colour_name: self._set_folder_colour(row, n)))
                continue
            action = menu.addAction(self._icon(icon_key, size=16), label)
            action.setEnabled(enabled)
            bound.append((action, handler))
        chosen = menu.exec(global_pos)
        for action, handler in bound:
            if chosen is action and handler is not None:
                handler()
                return

    def _show_new_menu(self):
        """The "+ New" menu, laid out like the web app's: uploads first, then
        creating things. The web app also offers New document and New
        spreadsheet; the CLI has no command to create those, so they're left out."""
        if not self.cli or self.current_root != MY_FILES_ROOT:
            return
        menu = QMenu(self)
        menu.setMinimumWidth(self._new_button.width())
        upload_file = menu.addAction(self._icon("upload", size=16), "Upload file\u2026")
        upload_folder = menu.addAction(self._icon("folder", size=16), "Upload folder\u2026")
        menu.addSeparator()
        new_folder = menu.addAction(self._icon("new_folder", size=16), "New folder\u2026")
        new_file = menu.addAction(self._icon("file", size=16), "New file\u2026")
        chosen = menu.exec(self._new_button.mapToGlobal(QPoint(0, self._new_button.height() + 2)))
        if chosen is upload_file:
            self.upload_files()
        elif chosen is upload_folder:
            self._upload_folder()
        elif chosen is new_folder:
            self.create_folder()
        elif chosen is new_file:
            self._new_file()

    def _upload_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose a folder to upload")
        if folder:
            self._upload_paths([folder])

    def _open_background_menu(self, global_pos):
        if self.current_root != MY_FILES_ROOT or not self.cli:
            return
        menu = QMenu(self)
        new_folder = menu.addAction(self._icon("new_folder", size=16), "New folder\u2026")
        new_file = menu.addAction(self._icon("file", size=16), "New file\u2026")
        menu.addSeparator()
        paste = menu.addAction(self._icon("file", size=16), "Paste")
        paste.setEnabled(self._clipboard is not None)
        chosen = menu.exec(global_pos)
        if chosen is new_folder:
            self.create_folder()
        elif chosen is new_file:
            self._new_file()
        elif chosen is paste:
            self._paste()

    def _copy_or_cut_selected(self, cut: bool):
        rows = self._selected_rows()
        if not rows:
            return
        base = self.current_path.rstrip("/")
        paths = [f"{base}/{self.items[r].name}" for r in rows]
        self._clipboard = ("cut" if cut else "copy", paths)
        verb = "Cut" if cut else "Copied"
        self.statusBar().showMessage(f"{verb} {len(paths)} item(s)", 3000)

    @staticmethod
    def _unique_name(name: str, taken: set) -> str:
        if name not in taken:
            return name
        p = PurePosixPath(name)
        k = 1
        while True:
            candidate = f"{p.stem} (copy){p.suffix}" if k == 1 else f"{p.stem} (copy {k}){p.suffix}"
            if candidate not in taken:
                return candidate
            k += 1

    def _paste(self):
        if self._clipboard is None or not self.cli or self.current_root != MY_FILES_ROOT:
            return
        mode, paths = self._clipboard
        target = self.current_path.rstrip("/")
        for src in paths:
            if target == src or target.startswith(src + "/"):
                QMessageBox.warning(self, "Paste", "A folder can't be pasted into itself.")
                return
        names = [PurePosixPath(p).name for p in paths]
        existing = {i.name for i in self.items}
        if mode == "cut":
            if any(PurePosixPath(p).parent.as_posix() == target for p in paths):
                return  # already in this folder
            clashes = [n for n in names if n in existing]
            if clashes:
                QMessageBox.warning(self, "Paste", "Already in this folder: " + ", ".join(clashes))
                return

            def moved(_):
                self._clipboard = None
                self._refresh_after_change()

            self.statusBar().showMessage(f"Moving {len(paths)} item(s) \u2026")
            self._start_batch(self.cli.move, paths, target, on_finished=moved)
        else:
            taken = set(existing)
            pairs = []
            for src, name in zip(paths, names):
                new_name = self._unique_name(name, taken)
                taken.add(new_name)
                pairs.append((src, new_name))
            self.statusBar().showMessage(f"Copying {len(pairs)} item(s) \u2026")
            self._start_batch(self.cli.copy_each, pairs, target,
                               on_finished=lambda _: self._refresh_after_change())

    def _new_file(self):
        name, ok = QInputDialog.getText(self, "New file", "File name:", text="New file.txt")
        name = name.strip()
        if not ok or not name or "/" in name or not self.cli:
            return
        if any(item.name == name for item in self.items):
            QMessageBox.warning(self, "New file", f"\u201c{name}\u201d already exists here.")
            return
        # The CLI has no "create empty file" command, so an empty local file is
        # uploaded under the chosen name, then the temporary copy is removed.
        tmpdir = Path(tempfile.mkdtemp(prefix="protondrive-new-"))
        tmp = tmpdir / name
        tmp.write_bytes(b"")
        folder = self.current_path.rstrip("/") or MY_FILES_ROOT

        def cleanup():
            shutil.rmtree(tmpdir, ignore_errors=True)

        self.statusBar().showMessage(f"Creating {name} \u2026")
        self._start_worker(
            self.cli.upload, [str(tmp)], folder,
            on_finished=lambda _: (cleanup(), self._refresh_after_change()),
            on_error=lambda msg: (cleanup(), self._on_error(msg)),
        )

    def _colour_choices(self):
        return [("Default", None)] + [(name.capitalize(), name) for name in FOLDER_COLORS]

    def _set_folder_colour(self, row: int, colour_name: str | None):
        item = self.items[row]
        uid = item.raw.get("uid") if item.raw else None
        if not uid:
            self.statusBar().showMessage("This folder has no id to attach a colour to", 4000)
            return
        self.folder_colors.set(uid, colour_name)
        self._on_list_loaded(self.items)
        node = self._find_tree_item(f"{self.current_path.rstrip('/')}/{item.name}")
        if node is not None:
            node.setIcon(0, self._tree_folder_icon(uid))
        label = colour_name.capitalize() if colour_name else "default"
        self.statusBar().showMessage(f"Folder colour set to {label}", 3000)

    def _run_for_dialog(self, fn, *args, on_finished=None, on_error=None):
        return self._start_worker(fn, *args, on_finished=on_finished, on_error=on_error)

    def _move_selected(self):
        rows = self._selected_rows()
        if not rows or not self.cli:
            return
        base = self.current_path.rstrip("/")
        sources = [f"{base}/{self.items[r].name}" for r in rows]

        def on_pick(target: str) -> bool:
            for src_path in sources:
                if target == src_path or target.startswith(src_path + "/"):
                    QMessageBox.warning(self, "Move to folder", "A folder can't be moved into itself.")
                    return False
            self.statusBar().showMessage(f"Moving {len(sources)} item(s) \u2026")
            self._start_batch(self.cli.move, sources, target, on_finished=lambda _: self._refresh_after_change())
            return True

        dialog = FolderPickerDialog(
            self,
            "Move to folder",
            start_path=base,
            root=MY_FILES_ROOT,
            root_label=ROOT_LABELS[MY_FILES_ROOT],
            list_dir=self.cli.list_dir,
            run_async=self._run_for_dialog,
            on_pick=on_pick,
        )
        dialog.exec()

    def _copy_selected(self):
        rows = self._selected_rows()
        if not rows or not self.cli:
            return
        parent = self.current_path.rstrip("/")
        pairs = []
        for r in rows:
            item = self.items[r]
            if item.is_folder:
                new_name = f"{item.name} (copy)"
            else:
                p = PurePosixPath(item.name)
                new_name = f"{p.stem} (copy){p.suffix}"
            pairs.append((f"{parent}/{item.name}", new_name))
        self.statusBar().showMessage(f"Copying {len(pairs)} item(s) \u2026")
        self._start_batch(self.cli.copy_each, pairs, parent, on_finished=lambda _: self._refresh_after_change())

    def _share_item(self, row: int):
        if not self.cli:
            return
        item = self.items[row]
        path = f"{self.current_path.rstrip('/')}/{item.name}"
        dialog = ShareDialog(self, self.cli, self._start_worker, path, item.name)
        dialog.load()
        dialog.exec()
        if dialog.changed:
            self.refresh()  # the listing's "shared" flag may have changed

    def _show_properties(self, row: int):
        item = self.items[row]
        full_path = f"{self.current_path.rstrip('/')}/{item.name}"
        if item.is_folder and self.cli:
            self.statusBar().showMessage("Calculating folder size \u2026")
            self._start_worker(
                self.cli.folder_size,
                full_path,
                on_finished=lambda stats: self._info_with_stats(item, full_path, stats),
                on_error=lambda _msg: self._open_information(item, full_path, None),
            )
            return
        self._open_information(item, full_path, None)

    def _info_with_stats(self, item: DriveItem, full_path: str, stats):
        self._store_size(full_path, stats)
        self._open_information(item, full_path, stats)

    def _open_information(self, item: DriveItem, full_path: str, stats):
        media_type = item.raw.get("mediaType")
        shared_text = "Yes" if item.raw.get("isShared") else "No"
        modified_text = format_timestamp(item.modified) or "Unknown"
        if item.is_folder:
            kind = "Folder"
            if stats is not None:
                size_text = human_size(stats[0]) or "0 B"
                contents = f"<b>Contents:</b> {stats[1]} item(s)<br>"
            else:
                size_text = "Unknown"
                contents = ""
        else:
            kind = media_type or "File"
            size_text = human_size(item.size) or "Unknown"
            contents = ""
        box = QMessageBox(self)
        box.setWindowTitle("Information")
        box.setTextFormat(Qt.RichText)
        box.setText(
            f"<b>{item.name}</b><br><br>"
            f"<b>Type:</b> {kind}<br>"
            f"<b>Size:</b> {size_text}<br>"
            f"{contents}"
            f"<b>Modified:</b> {modified_text}<br>"
            f"<b>Shared:</b> {shared_text}<br>"
            f"<b>Path:</b> {full_path}"
        )
        box.exec()

    def _rename_item(self, row: int):
        item = self.items[row]
        new_name, ok = QInputDialog.getText(self, "Rename", "New name:", text=item.name)
        new_name = new_name.strip()
        if not ok or not new_name or new_name == item.name:
            return
        full_path = f"{self.current_path.rstrip('/')}/{item.name}"
        self.statusBar().showMessage(f"Renaming to {new_name} \u2026")
        self._start_worker(
            self.cli.rename, full_path, new_name, on_finished=lambda _: self._refresh_after_change()
        )

    def _delete_selected(self):
        rows = self._selected_rows()
        if not rows:
            return
        names = [self.items[r].name for r in rows]
        listing = "\n".join(f"\u2022 {n}" for n in names)
        confirm = QMessageBox.question(
            self,
            "Move to Trash",
            f"Move to Trash:\n{listing}\n\nThis can be undone from Proton Drive's Trash.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        paths = [f"{self.current_path.rstrip('/')}/{self.items[r].name}" for r in rows]
        self.statusBar().showMessage(f"Moving {len(paths)} item(s) to Trash \u2026")
        self._start_batch(self.cli.trash, paths, on_finished=lambda _: self._refresh_after_change())

    def _restore_selected(self):
        rows = self._selected_rows()
        if not rows:
            return
        paths = [f"{self.current_path.rstrip('/')}/{self.items[r].name}" for r in rows]
        self.statusBar().showMessage(f"Restoring {len(paths)} item(s) \u2026")
        self._start_batch(self.cli.restore, paths, on_finished=lambda _: self._refresh_after_change())

    def _permanently_delete_selected(self):
        rows = self._selected_rows()
        if not rows:
            return
        names = [self.items[r].name for r in rows]
        listing = "\n".join(f"\u2022 {n}" for n in names)
        confirm = QMessageBox.question(
            self,
            "Delete Permanently",
            f"Permanently delete:\n{listing}\n\nThis cannot be undone.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        paths = [f"{self.current_path.rstrip('/')}/{self.items[r].name}" for r in rows]
        self.statusBar().showMessage(f"Deleting {len(paths)} item(s) permanently \u2026")
        self._start_batch(self.cli.delete, paths, on_finished=lambda _: self._refresh_after_change())

    def empty_trash(self):
        if not self.cli:
            return
        confirm = QMessageBox.question(
            self,
            "Empty Trash",
            "Permanently delete everything in Trash?\n\nThis cannot be undone.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        self.statusBar().showMessage("Emptying Trash \u2026")
        self._start_worker(self.cli.empty_trash, on_finished=lambda _: self._refresh_after_change())

    def create_folder(self):
        if not self.cli:
            return
        if self.current_root != MY_FILES_ROOT:
            QMessageBox.information(
                self, "Not available", "Creating folders is only supported in My files."
            )
            return
        name, ok = QInputDialog.getText(self, "New folder", "Folder name:")
        name = name.strip()
        if not ok or not name:
            return
        self.statusBar().showMessage(f"Creating folder \u201c{name}\u201d \u2026")
        self._start_worker(
            self.cli.create_folder, self.current_path, name,
            on_finished=lambda _: self._after_folder_created(self.current_path),
        )

    # -- data loading --------------------------------------------------------

    def _listing_key(self) -> str:
        return f"{self.current_root}|{self.current_path}"

    def refresh(self):
        if not self.cli:
            return
        key = self._listing_key()
        cached = self.listing_cache.get(key)
        if cached is not None:
            # Show the last known listing straight away; the live one follows.
            self._on_list_loaded(cached[0])
            self.statusBar().showMessage(f"Updating {self.current_path} \u2026")
        else:
            self.statusBar().showMessage(f"Loading {self.current_path} \u2026")
        on_live = lambda items, k=key: self._on_live_listing(k, items)
        if self.current_root == PHOTOS_ROOT:
            self._start_worker(self.cli.list_photos, on_finished=on_live)
        else:
            self._start_worker(self.cli.list_dir, self.current_path, on_finished=on_live)

    def _on_live_listing(self, key: str, items: list[DriveItem]):
        self.listing_cache.put(key, items)
        # Ignore a slow answer for a folder the user has already left.
        if key == self._listing_key():
            self._on_list_loaded(items)

    def _on_list_loaded(self, items: list[DriveItem]):
        if self.account_email is None:
            self._maybe_capture_account_email(items)
        self._queue_folder_sizes(items)
        if self.current_root != PHOTOS_ROOT:
            self._record_uids(self.current_path.rstrip('/'), items)

        key, descending = self._sort_state[self._sort_context()]
        # Photos is flat (no folders); everywhere else folders stay in front.
        self.items = sort_items(items, key, descending, folders_first=self.current_root != PHOTOS_ROOT)
        self._update_header_labels()

        self.table.setRowCount(len(self.items))
        self.grid.clear()
        for row, item in enumerate(self.items):
            # Media type is present on regular filesystem entries too (not
            # just Photos) — apply the same folder/photo/video/file color
            # coding everywhere instead of only inside the Photos section,
            # so a .jpg in My files looks the same as one in Photos. Docs
            # created natively in Proton Drive (no filename extension at
            # all) are caught via their distinctive mediaType instead;
            # everything else falls back to guessing from the extension.
            media_type = item.raw.get("mediaType", "")
            if item.is_folder:
                icon_key = "folder"
            elif media_type.startswith("video/"):
                icon_key = "video"
            elif media_type.startswith("image/"):
                icon_key = "photo"
            elif media_type in _PROTON_NATIVE_MEDIA_TYPES:
                icon_key = _PROTON_NATIVE_MEDIA_TYPES[media_type]
            else:
                icon_key = guess_file_category(item.name) or "file"

            table_icon = self._row_icons[icon_key]
            grid_icon = self._grid_icons[icon_key]
            if item.is_folder:
                uid = item.raw.get("uid") if item.raw else None
                table_icon = self._folder_icon(uid, 20)
                grid_icon = self._folder_icon(uid, 48)

            name_item = QTableWidgetItem(item.name)
            name_item.setIcon(table_icon)
            self.table.setItem(row, 0, name_item)
            size_text = self._folder_size_text(item) if item.is_folder else human_size(item.size)
            size_item = QTableWidgetItem(size_text)
            if item.is_folder:
                size_item.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(row, 1, size_item)
            self.table.setItem(row, 2, QTableWidgetItem(format_timestamp(item.modified)))

            size_label = "" if item.is_folder else human_size(item.size)
            display_name = elide_filename(item.name)
            grid_text = f"{display_name}\n{size_label}" if size_label else display_name
            grid_item = QListWidgetItem(grid_icon, grid_text)
            grid_item.setTextAlignment(Qt.AlignHCenter)
            grid_item.setToolTip(f"{item.name}\n{size_label}" if size_label else item.name)
            self.grid.addItem(grid_item)

        self.statusBar().showMessage(f"{len(self.items)} file(s)", 3000)

    def _maybe_capture_account_email(self, items: list[DriveItem]):
        for item in items:
            email = (item.raw.get("ownedBy") or {}).get("email")
            if email:
                self.account_email = email
                self.account_label.setText(self._format_account_label())
                break

    def _format_account_label(self) -> str:
        return self.account_email or ""

    # -- folder size cache -----------------------------------------------------

    _SIZE_TTL_SECONDS = 60 * 60  # re-count after an hour, or sooner after a change here

    def _load_folder_sizes(self) -> dict:
        try:
            data = json.loads(self._settings.value("folder_sizes", "{}") or "{}")
            return data if isinstance(data, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _persist_folder_sizes(self):
        self._settings.setValue("folder_sizes", json.dumps(self._folder_sizes))

    def _fresh_size(self, path: str):
        entry = self._folder_sizes.get(path)
        if entry and time.time() - entry[2] < self._SIZE_TTL_SECONDS:
            return entry
        return None

    def _folder_size_text(self, item: DriveItem) -> str:
        if self.current_root != MY_FILES_ROOT:
            return "\u2014"
        path = f"{self.current_path.rstrip('/')}/{item.name}"
        entry = self._fresh_size(path)
        return (human_size(entry[0]) or "0 B") if entry else "\u2026"

    def _queue_folder_sizes(self, items: list[DriveItem]):
        if self.current_root != MY_FILES_ROOT:
            return
        for item in items:
            if not item.is_folder:
                continue
            path = f"{self.current_path.rstrip('/')}/{item.name}"
            if self._fresh_size(path) or path in self._size_queue:
                continue
            self._size_queue.append(path)
        self._pump_size_queue()

    def _pump_size_queue(self):
        if self._size_busy or not self._size_queue or not self.cli:
            return
        path = self._size_queue.pop(0)
        self._size_busy = True
        gen = self._size_gen
        self._start_worker(
            self.cli.folder_size,
            path,
            on_finished=lambda stats, p=path, g=gen: self._on_size_ready(p, g, stats),
            on_error=lambda _msg, p=path, g=gen: self._on_size_ready(p, g, None),
        )

    def _on_size_ready(self, path: str, gen: int, stats):
        self._size_busy = False
        if gen == self._size_gen:
            if stats is not None:
                self._store_size(path, stats)
            else:
                self._apply_size_to_row(path, None)
        self._pump_size_queue()

    def _store_size(self, path: str, stats):
        self._folder_sizes[path] = [stats[0], stats[1], time.time()]
        self._persist_folder_sizes()
        self._apply_size_to_row(path, stats[0])

    def _apply_size_to_row(self, path: str, size):
        if self.current_root != MY_FILES_ROOT:
            return
        for row, item in enumerate(self.items):
            if item.is_folder and f"{self.current_path.rstrip('/')}/{item.name}" == path:
                cell = self.table.item(row, 1)
                if cell is not None:
                    cell.setText((human_size(size) or "0 B") if size is not None else "\u2014")

    def _after_folder_created(self, parent: str):
        """The new folder can take a moment to show up in listings, so the
        parent's subfolder check is repeated a little later, first in line."""
        self._refresh_after_change()
        self._priority_probe = parent
        QTimer.singleShot(1500, lambda: self._reprobe_folder(parent))

    def _reprobe_folder(self, path: str):
        self._tree_children.pop(path, None)
        if self._find_tree_item(path) is None:
            return
        if path in self._probe_queue:
            self._probe_queue.remove(path)
        self._probe_queue.insert(0, path)
        self._pump_subfolder_probe()

    def _start_batch(self, fn, *args, on_finished):
        """For commands on several items: names are passed along so a partial
        failure can say which items it was."""
        labels = {i.raw["uid"]: i.name for i in self.items if i.raw and i.raw.get("uid")}
        self._start_worker(fn, *args, labels=labels, on_finished=on_finished, on_error=self._on_batch_error)

    def _on_batch_error(self, message: str):
        self._on_error(message.split("\n\nTraceback")[0])
        self._refresh_after_change()  # some items may have gone through

    def _refresh_after_change(self):
        """Any change inside My files makes cached folder sizes unreliable:
        drop them, invalidate queued/running counts, then reload the listing."""
        self._size_gen += 1
        self._size_queue.clear()
        self._folder_sizes = {}
        self._persist_folder_sizes()
        self._tree_children = {}
        self._probe_queue.clear()
        self._probe_gen += 1
        self.listing_cache.drop_prefix(f"{MY_FILES_ROOT}|")
        self._reload_folder_tree()
        self.refresh()

    def _on_error(self, message: str):
        self.statusBar().showMessage("Error", 3000)
        QMessageBox.warning(self, "Proton Drive error", message)

    # -- auth ------------------------------------------------------------------

    def _refresh_auth_state(self, then_refresh: bool = False):
        """Proton Drive CLI has no `auth status`/`whoami` command, so this
        just probes with a cheap list call and reflects yes/no logged-in —
        there's currently no way to show an account name or storage quota
        through this CLI."""
        if not self.cli:
            return
        self._start_worker(
            self.cli.is_authenticated,
            on_finished=lambda ok: self._on_auth_checked(ok, then_refresh),
            on_error=lambda _: self._on_auth_checked(False, then_refresh),
        )

    def _on_auth_checked(self, logged_in: bool, then_refresh: bool):
        self._set_auth_ui(logged_in)
        if logged_in:
            if then_refresh:
                self.refresh()
            if self._tree_open:
                self._load_tree_roots()
        else:
            self.folder_tree.clear()
            self._tree_children = {}
            self._fit_tree_height()
            self.table.setRowCount(0)
            self.grid.clear()
            self.account_email = None
            self.account_label.setText(self._format_account_label())
            self.statusBar().showMessage('Not logged in — click "Log in…" to continue.', 6000)

    def _set_auth_ui(self, logged_in: bool):
        self.is_logged_in = logged_in
        self.login_action.setText("Log out" if logged_in else "Log in")
        self.login_action.setIcon(self._logout_icon if logged_in else self._login_icon)

    def toggle_auth(self):
        self.login_action.setEnabled(False)
        self.logout() if self.is_logged_in else self.login()

    def login(self):
        if not self.cli:
            return
        self.statusBar().showMessage("Opening browser for login \u2026")

        def _done(_):
            self.login_action.setEnabled(True)
            self._refresh_auth_state(then_refresh=True)

        def _err(message):
            self.login_action.setEnabled(True)
            self._on_error(message)

        self._start_worker(self.cli.auth_login, on_finished=_done, on_error=_err)

    def logout(self):
        self.listing_cache.clear()
        self._tree_expanded = set()  # folder names shouldn't outlive the session
        self._save_tree_expanded()
        if not self.cli:
            return
        self.statusBar().showMessage("Logging out \u2026")

        def _done(_):
            self.login_action.setEnabled(True)
            self._on_auth_checked(False, False)

        def _err(message):
            self.login_action.setEnabled(True)
            self._on_error(message)

        self._start_worker(self.cli.auth_logout, on_finished=_done, on_error=_err)

    # -- about ------------------------------------------------------------------

    def _about_text(self, update_line: str = "") -> str:
        from . import __version__

        cli_ver, cli_newer = self.cli.cli_version() if self.cli else (None, None)
        if cli_ver and cli_newer:
            cli_line = (
                f"Proton Drive CLI: v{cli_ver} &nbsp;\u2014&nbsp; "
                f'<a href="{updates.CLI_DOWNLOAD_PAGE}">New version available: v{cli_newer}</a>'
            )
        elif cli_ver:
            cli_line = f"Proton Drive CLI: v{cli_ver} &nbsp;\u2014&nbsp; You have the latest version."
        else:
            cli_line = "Proton Drive CLI: not found"
        gui_line = f"Proton Drive GUI: v{__version__}"
        if update_line:
            gui_line += f" &nbsp;\u2014&nbsp; {update_line}"
        whats_new = ""
        entry = updates.latest_changelog_entry(__version__)
        if entry and entry[1]:
            version, bullets = entry
            # The changelog is Markdown: show `code` as monospace and drop the **bold**
            # markers, so neither leaves stray punctuation in the text.
            items = "".join(
                "<li>" + re.sub(r"`([^`]+)`", r"<code>\1</code>", html.escape(text.replace("**", ""))) + "</li>"
                for text in bullets[:6]
            )
            whats_new = (
                f"<p style='margin:0 0 4px 0'>What's new in v{html.escape(version)}</p>"
                f"<ul style='margin-top:0px; margin-bottom:12px; margin-left:0px; -qt-list-indent:1;'>{items}</ul>"
            )
        return (
            f"<p style='margin:0 0 12px 0'>{gui_line}</p>"
            f"<p style='margin:0 0 12px 0'>{cli_line}</p>"
            f"{whats_new}"
            "An unofficial desktop client for the official Proton Drive CLI, for noncommercial use. "
            "It is not made by Proton and is not affiliated with Proton AG.<br><br>"
            + " &nbsp;\u00b7&nbsp; ".join(
                f'<a href="{url}">{label}</a>' for label, url in ABOUT_LINKS
            )
        )

    def show_about(self):
        box = AboutDialog(self)
        box.setText(self._about_text(update_line="Checking for updates\u2026"))
        self._start_worker(
            updates.fetch_latest,
            on_finished=lambda result: self._about_update_result(box, result),
            on_error=lambda _msg: self._about_update_result(box, None),
        )
        box.exec()

    def _about_update_result(self, box: AboutDialog, result):
        if not box.isVisible():
            return
        if result is None:
            line = "Could not check for updates."
        else:
            latest, url = result
            state = updates.compare(__import__("gui").__version__, latest)
            if state == "newer":
                line = f'<a href="{url}">New version available: v{latest}</a>'
            elif state == "unknown":
                line = "Could not check for updates."
            else:
                line = "You have the latest version."
        box.setText(self._about_text(update_line=line))

    # -- upload / download -------------------------------------------------------

    def _make_progress_dialog(self, title: str) -> QProgressDialog:
        dialog = QProgressDialog(title, None, 0, 100, self)  # no Cancel button (not wired up yet)
        dialog.setWindowModality(Qt.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setValue(0)
        return dialog

    def _on_transfer_progress(self, dialog: QProgressDialog, percent: float, name: str, size: str):
        dialog.setLabelText(f"{name} ({size})")
        dialog.setValue(int(percent))

    def upload_files(self):
        if not self.cli:
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "Select files to upload")
        if not paths:
            return
        self._upload_paths(paths)

    def _upload_paths(self, paths: list[str]):
        if not self.cli:
            return
        if self.current_root == PHOTOS_ROOT:
            self._transfer_upload(paths, self.cli.photo_upload_with_progress)
            return
        target = self.current_path

        def checked(existing):
            entries = [(os.path.basename(p.rstrip("/")), os.path.isdir(p)) for p in paths]
            files, folders = find_conflicts(entries, {item.name for item in existing})
            upload = self.cli.upload_with_progress
            if files or folders:
                chosen = ask_strategies(self, files, folders)
                if chosen is None:
                    self.statusBar().showMessage("Upload cancelled", 3000)
                    return
                upload = partial(upload, file_strategy=chosen[0], folder_strategy=chosen[1])
            self._transfer_upload(paths, upload, target)

        # A live listing, not the cached one: a missed name would fail the upload.
        self.statusBar().showMessage("Checking for existing names\u2026")
        self._start_worker(
            self.cli.list_dir, target, on_finished=checked,
            on_error=lambda message: self._on_error(message.split("\n\nTraceback")[0]),
        )

    def _transfer_upload(self, paths: list[str], upload, *target):
        dialog = self._make_progress_dialog(f"Uploading {len(paths)} file(s)\u2026")

        def _done(_):
            dialog.close()
            self._refresh_after_change()

        def _err(message):
            dialog.close()
            self._on_error(message.split("\n\nTraceback")[0])
            self._refresh_after_change()  # some files may have been uploaded

        self._start_streaming_worker(
            upload,
            paths,
            *target,
            on_progress=lambda p, n, s: self._on_transfer_progress(dialog, p, n, s),
            on_finished=_done,
            on_error=_err,
        )

    def download_selected(self):
        if not self.cli:
            return
        rows = self._selected_rows()
        if not rows:
            QMessageBox.information(self, "Nothing selected", "Select one or more items first.")
            return

        target_dir = QFileDialog.getExistingDirectory(self, "Download to\u2026")
        if not target_dir:
            return

        download = self.cli.download_with_progress
        chosen = None
        if self.current_root != PHOTOS_ROOT:
            entries = [(self.items[r].name, self.items[r].is_folder) for r in rows]
            on_disk = {n for n, _ in entries if os.path.lexists(os.path.join(target_dir, n))}
            files, folders = find_conflicts(entries, on_disk)
            if files or folders:
                chosen = ask_strategies(self, files, folders, download=True)
                if chosen is None:
                    return
                download = partial(download, file_strategy=chosen[0], folder_strategy=chosen[1])

        dialog = self._make_progress_dialog(f"Downloading {len(rows)} file(s)\u2026")

        def _done(skipped):
            dialog.close()
            skipped = skipped or []
            if skipped and chosen and "skip" in chosen:
                self.statusBar().showMessage(f"Download complete, {len(skipped)} item(s) skipped", 6000)
            elif skipped:
                listing = "\n".join(f"\u2022 {name}" for name in skipped)
                QMessageBox.warning(
                    self,
                    "Some items were not downloaded",
                    "Proton Drive's CLI can't download these items, so they were skipped:\n\n"
                    f"{listing}\n\nProton's own documents and sheets (created inside "
                    "Proton Drive) are not downloadable through the CLI.",
                )
                self.statusBar().showMessage(f"Skipped {len(skipped)} item(s)", 5000)
            else:
                self.statusBar().showMessage("Download complete", 3000)

        def _err(message):
            dialog.close()
            self._on_error(message)

        if self.current_root == PHOTOS_ROOT:
            node_uids = [
                self.items[row].raw.get("uid") or self.items[row].raw.get("nodeUid")
                for row in rows
                if self.items[row].raw.get("uid") or self.items[row].raw.get("nodeUid")
            ]
            if not node_uids:
                return
            self._start_streaming_worker(
                self.cli.photo_download_with_progress,
                node_uids,
                target_dir,
                on_progress=lambda p, n, s: self._on_transfer_progress(dialog, p, n, s),
                on_finished=_done,
                on_error=_err,
            )
            return

        remote_paths = [
            f"{self.current_path.rstrip('/')}/{self.items[row].name}" for row in rows
        ]
        self._start_streaming_worker(
            download,
            remote_paths,
            target_dir,
            on_progress=lambda p, n, s: self._on_transfer_progress(dialog, p, n, s),
            on_finished=_done,
            on_error=_err,
        )

    # -- drag & drop upload -------------------------------------------------------

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.table.setStyleSheet(_TABLE_DRAG_OVER_STYLE)
            self.grid.setStyleSheet(_GRID_DRAG_OVER_STYLE)

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self.table.setStyleSheet(_TABLE_BASE_STYLE)
        self.grid.setStyleSheet(_GRID_BASE_STYLE)

    def dropEvent(self, event):
        self.table.setStyleSheet(_TABLE_BASE_STYLE)
        self.grid.setStyleSheet(_GRID_BASE_STYLE)
        if not self.cli:
            event.ignore()
            return

        local_paths = [
            url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()
        ]
        existing = [p for p in local_paths if Path(p).exists()]
        event.acceptProposedAction()
        if not existing:
            return

        if self.current_root == PHOTOS_ROOT:
            # `photo upload`'s docs only show individual files, unlike
            # `filesystem upload` below — not confirmed for folders.
            files = [p for p in existing if Path(p).is_file()]
            dirs = [p for p in existing if Path(p).is_dir()]
            if not files:
                if dirs:
                    QMessageBox.information(
                        self,
                        "Folders not supported here",
                        "Photos upload doesn't accept whole folders — drop individual "
                        "photo/video files, or use the Upload button.",
                    )
                return
            self._upload_paths(files)
            return

        # The official CLI docs show `filesystem upload ./local-folder
        # /my-files/parent` as a normal example, so folders are passed
        # straight through here too, not just files.
        self._upload_paths(existing)
