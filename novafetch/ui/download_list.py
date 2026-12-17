"""Download list: table model, filter proxy, progress delegate, view.

The model holds plain :class:`RowData` snapshots rebuilt from the
DownloadManager; live progress arrives as ``ProgressSnapshot`` objects
marshalled to the GUI thread by the main window's signal bridge and is
applied with :meth:`DownloadListModel.apply_snapshot`. Filtering
(sidebar state/category) and sorting live in a proxy model so the
source model always stays in queue order.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QRectF,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtGui import QAction, QColor, QPainter
from PySide6.QtWidgets import (
    QMenu,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
)

from ..engine.models import DownloadState, Priority, ProgressSnapshot
from ..services.categories import category_glyph, detect_category

# Column indices.
COL_NAME = 0
COL_SIZE = 1
COL_PROGRESS = 2
COL_SPEED = 3
COL_ETA = 4
COL_STATUS = 5
COL_ADDED = 6

HEADERS = ("Name", "Size", "Progress", "Speed", "ETA", "Status", "Added")

#: Custom roles.
ROLE_DOWNLOAD_ID = Qt.ItemDataRole.UserRole + 1
ROLE_PERCENT = Qt.ItemDataRole.UserRole + 2
ROLE_SORT = Qt.ItemDataRole.UserRole + 3


# -- formatting ------------------------------------------------------------


def human_bytes(count: float | None) -> str:
    if count is None:
        return "—"
    value = float(count)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"  # pragma: no cover


def human_speed(bps: float | None) -> str:
    if not bps:
        return "—"
    return f"{human_bytes(bps)}/s"


def human_eta(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def status_label(state: DownloadState) -> str:
    return {
        DownloadState.QUEUED: "Queued",
        DownloadState.DOWNLOADING: "Downloading",
        DownloadState.PAUSED: "Paused",
        DownloadState.INTERRUPTED: "Interrupted",
        DownloadState.COMPLETED: "Completed",
        DownloadState.FAILED: "Failed",
        DownloadState.CANCELLED: "Cancelled",
    }[state]


# -- row data ----------------------------------------------------------------


@dataclass
class RowData:
    """One download as the table shows it (GUI-thread snapshot)."""

    id: int
    filename: str
    url: str
    dest_dir: Path
    state: DownloadState
    total_bytes: int | None = None
    downloaded_bytes: int = 0
    speed_bps: float = 0.0
    eta_seconds: float | None = None
    added_at: str = ""  # ISO timestamp from the DB record
    error: str | None = None
    category: str = ""
    priority: Priority = Priority.NORMAL
    scheduled_at: datetime | None = None

    def __post_init__(self) -> None:
        if not self.category:
            self.category = detect_category(self.filename)

    @property
    def percent(self) -> float | None:
        if self.state is DownloadState.COMPLETED:
            return 100.0
        if not self.total_bytes:
            return None
        return min(100.0, self.downloaded_bytes * 100.0 / self.total_bytes)

    @property
    def status_text(self) -> str:
        """Status column text, incl. one-time scheduled starts."""
        if (
            self.state is DownloadState.QUEUED
            and self.scheduled_at is not None
            and self.scheduled_at > datetime.now()
        ):
            when = self.scheduled_at
            if when.date() == datetime.now().date():
                return f"Scheduled {when:%H:%M}"
            return f"Scheduled {when:%d %b %H:%M}"
        return status_label(self.state)

    @property
    def added_label(self) -> str:
        try:
            moment = datetime.fromisoformat(self.added_at)
        except ValueError:
            return self.added_at[:10]
        return moment.strftime("%Y-%m-%d %H:%M")


# -- model -------------------------------------------------------------------


class DownloadListModel(QAbstractTableModel):
    """Table model over RowData, kept in queue order."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._rows: list[RowData] = []

    # Qt model interface -------------------------------------------------

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802 (Qt name)
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return len(HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if (
            orientation == Qt.Orientation.Horizontal
            and role == Qt.ItemDataRole.DisplayRole
        ):
            return HEADERS[section]
        return None

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or index.row() >= len(self._rows):
            return None
        row = self._rows[index.row()]
        column = index.column()
        if role == ROLE_DOWNLOAD_ID:
            return row.id
        if role == ROLE_PERCENT:
            return row.percent
        if role == ROLE_SORT:
            return self._sort_value(row, column)
        if role == Qt.ItemDataRole.ToolTipRole:
            if column == COL_STATUS and row.error:
                return row.error
            if column == COL_NAME and row.priority is not Priority.NORMAL:
                return f"{row.filename}\nPriority: {row.priority.label}\n{row.url}"
            return row.url
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if column in (COL_SIZE, COL_SPEED, COL_ETA):
                return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            if column == COL_PROGRESS:
                return Qt.AlignmentFlag.AlignCenter
            return Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if column == COL_NAME:
            badge = {Priority.HIGH: "▲ ", Priority.LOW: "▽ "}.get(
                row.priority, ""
            )
            return f"{badge}{category_glyph(row.category)}  {row.filename}"
        if column == COL_SIZE:
            return human_bytes(row.total_bytes)
        if column == COL_PROGRESS:
            percent = row.percent
            return "—" if percent is None else f"{percent:.0f}%"
        if column == COL_SPEED:
            if row.state is not DownloadState.DOWNLOADING:
                return "—"
            return human_speed(row.speed_bps)
        if column == COL_ETA:
            if row.state is not DownloadState.DOWNLOADING:
                return "—"
            return human_eta(row.eta_seconds)
        if column == COL_STATUS:
            return row.status_text
        if column == COL_ADDED:
            return row.added_label
        return None

    @staticmethod
    def _sort_value(row: RowData, column: int):
        if column == COL_NAME:
            return row.filename.lower()
        if column == COL_SIZE:
            return row.total_bytes or -1
        if column == COL_PROGRESS:
            return row.percent if row.percent is not None else -1.0
        if column == COL_SPEED:
            return row.speed_bps
        if column == COL_ETA:
            return row.eta_seconds if row.eta_seconds is not None else float("inf")
        if column == COL_STATUS:
            return status_label(row.state)
        return row.added_at

    # Mutation (GUI thread only) ------------------------------------------

    def set_rows(self, rows: list[RowData]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def rows(self) -> list[RowData]:
        return list(self._rows)

    def row_by_id(self, download_id: int) -> RowData | None:
        for row in self._rows:
            if row.id == download_id:
                return row
        return None

    def _index_of(self, download_id: int) -> int | None:
        for i, row in enumerate(self._rows):
            if row.id == download_id:
                return i
        return None

    def upsert_row(self, new_row: RowData) -> None:
        """Insert or replace a row (state changes, renames, adds)."""
        index = self._index_of(new_row.id)
        if index is None:
            self.beginInsertRows(QModelIndex(), len(self._rows), len(self._rows))
            self._rows.append(new_row)
            self.endInsertRows()
        else:
            # Preserve live speed/ETA if the replacement has none.
            old = self._rows[index]
            if new_row.state is DownloadState.DOWNLOADING and not new_row.speed_bps:
                new_row.speed_bps = old.speed_bps
                new_row.eta_seconds = old.eta_seconds
            self._rows[index] = new_row
            self._emit_row_changed(index)

    def remove_row(self, download_id: int) -> None:
        index = self._index_of(download_id)
        if index is None:
            return
        self.beginRemoveRows(QModelIndex(), index, index)
        del self._rows[index]
        self.endRemoveRows()

    def apply_snapshot(self, download_id: int, snapshot: ProgressSnapshot) -> None:
        """Fold a live progress snapshot into its row."""
        index = self._index_of(download_id)
        if index is None:
            return
        row = self._rows[index]
        row.downloaded_bytes = snapshot.downloaded_bytes
        row.total_bytes = snapshot.total_bytes
        row.speed_bps = snapshot.speed_bps
        row.eta_seconds = snapshot.eta_seconds
        row.state = snapshot.state
        self._emit_row_changed(index)

    def _emit_row_changed(self, index: int) -> None:
        top_left = self.index(index, 0)
        bottom_right = self.index(index, len(HEADERS) - 1)
        self.dataChanged.emit(top_left, bottom_right)


# -- filtering ---------------------------------------------------------------

#: Sidebar state filters → states they include. Interrupted downloads
#: group with Paused (both wait for the user to resume them).
STATE_FILTERS: dict[str, frozenset[DownloadState]] = {
    "downloading": frozenset({DownloadState.DOWNLOADING}),
    "completed": frozenset({DownloadState.COMPLETED}),
    "queued": frozenset({DownloadState.QUEUED}),
    "paused": frozenset({DownloadState.PAUSED, DownloadState.INTERRUPTED}),
    "failed": frozenset({DownloadState.FAILED}),
}


class DownloadFilterProxy(QSortFilterProxyModel):
    """Sidebar filter (all / state / category) + column sorting."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._mode = "all"
        self._value: str | None = None
        self.setSortRole(ROLE_SORT)
        self.setDynamicSortFilter(True)

    def set_filter(self, mode: str, value: str | None = None) -> None:
        """mode: 'all', 'state' (value=STATE_FILTERS key), 'category'."""
        if hasattr(self, "beginFilterChange"):  # Qt >= 6.10
            self.beginFilterChange()
            self._mode = mode
            self._value = value
            self.endFilterChange()
        else:  # pragma: no cover - older Qt
            self._mode = mode
            self._value = value
            self.invalidateFilter()

    @property
    def filter_mode(self) -> tuple[str, str | None]:
        return self._mode, self._value

    def filterAcceptsRow(self, source_row: int, source_parent) -> bool:  # noqa: N802
        if self._mode == "all":
            return True
        model = self.sourceModel()
        assert isinstance(model, DownloadListModel)
        row = model.rows()[source_row]
        if self._mode == "state":
            return row.state in STATE_FILTERS.get(self._value or "", frozenset())
        if self._mode == "category":
            return row.category == self._value
        return True


# -- progress delegate ---------------------------------------------------------


class ProgressDelegate(QStyledItemDelegate):
    """Rounded progress bar with centred percentage text.

    Colours come from the view palette (set per theme by the app), so
    the bar follows dark/light without the delegate knowing themes.
    """

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        percent = index.data(ROLE_PERCENT)
        painter.save()
        # Selection / alternating-row background first.
        self.initStyleOption(option, index)
        style = option.widget.style() if option.widget else None
        if style is not None:
            style.drawPrimitive(
                style.PrimitiveElement.PE_PanelItemViewItem, option, painter,
                option.widget,
            )
        rect = option.rect.adjusted(8, 9, -8, -9)
        if rect.height() < 6:
            rect = option.rect.adjusted(8, 4, -8, -4)
        palette = option.palette
        # Stylesheet polish desaturates the palette Highlight, so use
        # the theme accent explicitly (set by ui.theme.apply_theme).
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        theme = app.property("novafetch_theme") if app else None
        if theme == "light":
            fill = QColor("#0067c0")
            track = QColor(0, 0, 0, 28)
        elif theme == "dark":
            fill = QColor("#4cc2ff")
            track = QColor(255, 255, 255, 36)
        else:
            fill = palette.color(palette.ColorRole.Highlight)
            track = palette.color(palette.ColorRole.Mid)
            track.setAlpha(90)
        radius = rect.height() / 2
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track)
        painter.drawRoundedRect(QRectF(rect), radius, radius)
        if percent:
            width = max(rect.height(), rect.width() * min(percent, 100.0) / 100.0)
            fill_rect = QRectF(rect.x(), rect.y(), width, rect.height())
            painter.setBrush(fill)
            painter.drawRoundedRect(fill_rect, radius, radius)
        text = index.data(Qt.ItemDataRole.DisplayRole) or ""
        painter.setPen(palette.color(palette.ColorRole.Text))
        painter.setFont(option.font)
        painter.drawText(option.rect, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()


# -- context menu --------------------------------------------------------------

#: Context-menu / toolbar actions, in menu order. ``priority_menu``
#: is a submenu (High/Normal/Low) built by build_context_menu.
ACTIONS = (
    "pause", "resume", "cancel", "retry", None,
    "priority_menu", "move_up", "move_down", None,
    "open_file", "open_folder", "copy_url", None,
    "verify_sha256", "view_log", "properties", None,
    "remove", "remove_delete",
)

ACTION_LABELS = {
    "pause": "Pause",
    "resume": "Resume",
    "cancel": "Cancel",
    "retry": "Retry",
    "priority_menu": "Set Priority",
    "priority_high": "▲ High",
    "priority_normal": "Normal",
    "priority_low": "▽ Low",
    "move_up": "Move Up in Queue",
    "move_down": "Move Down in Queue",
    "open_file": "Open File",
    "open_folder": "Open Containing Folder",
    "copy_url": "Copy Download URL",
    "verify_sha256": "Verify SHA-256…",
    "view_log": "View Log…",
    "properties": "Properties…",
    "remove": "Remove from List",
    "remove_delete": "Remove and Delete Files",
}

#: Priority menu action name → Priority value.
PRIORITY_ACTIONS = {
    "priority_high": Priority.HIGH,
    "priority_normal": Priority.NORMAL,
    "priority_low": Priority.LOW,
}


def action_enablement(state: DownloadState) -> dict[str, bool]:
    """Which actions make sense for a download in ``state``."""
    return {
        "pause": state in (DownloadState.DOWNLOADING, DownloadState.QUEUED),
        "resume": state in (
            DownloadState.PAUSED,
            DownloadState.INTERRUPTED,
            DownloadState.QUEUED,
        ),
        "cancel": state in (
            DownloadState.DOWNLOADING,
            DownloadState.QUEUED,
            DownloadState.PAUSED,
            DownloadState.INTERRUPTED,
        ),
        "retry": state in (DownloadState.FAILED, DownloadState.CANCELLED),
        # Priority/order only matter before completion; moving a
        # running download is meaningless (non-preemptive queue).
        "priority_menu": state is not DownloadState.COMPLETED,
        "priority_high": state is not DownloadState.COMPLETED,
        "priority_normal": state is not DownloadState.COMPLETED,
        "priority_low": state is not DownloadState.COMPLETED,
        "move_up": state in (
            DownloadState.QUEUED,
            DownloadState.PAUSED,
            DownloadState.INTERRUPTED,
        ),
        "move_down": state in (
            DownloadState.QUEUED,
            DownloadState.PAUSED,
            DownloadState.INTERRUPTED,
        ),
        "open_file": state is DownloadState.COMPLETED,
        "open_folder": True,
        "copy_url": True,
        "verify_sha256": state is DownloadState.COMPLETED,
        "view_log": True,
        "properties": True,
        "remove": True,
        "remove_delete": True,
    }


def build_context_menu(row: RowData, parent=None) -> QMenu:
    """Context menu for one download; actions carry (name, id) data."""
    menu = QMenu(parent)
    enablement = action_enablement(row.state)
    for name in ACTIONS:
        if name is None:
            menu.addSeparator()
            continue
        if name == "priority_menu":
            submenu = menu.addMenu(ACTION_LABELS[name])
            submenu.setEnabled(enablement[name])
            for action_name, priority in PRIORITY_ACTIONS.items():
                action = QAction(ACTION_LABELS[action_name], submenu)
                action.setData((action_name, row.id))
                action.setCheckable(True)
                action.setChecked(row.priority is priority)
                action.setEnabled(enablement[action_name])
                submenu.addAction(action)
            continue
        action = QAction(ACTION_LABELS[name], menu)
        action.setData((name, row.id))
        action.setEnabled(enablement[name])
        menu.addAction(action)
    return menu


# -- view ----------------------------------------------------------------------


class DownloadListView(QTableView):
    """Table view emitting high-level action requests for the window."""

    #: (action_name, download_id)
    action_requested = Signal(str, int)
    #: download_id (double-click)
    activated_download = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("downloadTable")
        self.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QTableView.SelectionMode.ExtendedSelection)
        self.setAlternatingRowColors(True)
        self.setSortingEnabled(True)
        self.setShowGrid(False)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(38)
        self.horizontalHeader().setStretchLastSection(False)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)
        self.doubleClicked.connect(self._on_double_clicked)

    def setup_columns(self) -> None:
        header = self.horizontalHeader()
        widths = {COL_NAME: 340, COL_SIZE: 90, COL_PROGRESS: 170,
                  COL_SPEED: 100, COL_ETA: 80, COL_STATUS: 110,
                  COL_ADDED: 148}
        for column, width in widths.items():
            self.setColumnWidth(column, width)
        header.setSectionResizeMode(
            COL_NAME, header.ResizeMode.Stretch
        )

    def selected_ids(self) -> list[int]:
        ids = []
        for index in self.selectionModel().selectedRows():
            download_id = index.data(ROLE_DOWNLOAD_ID)
            if download_id is not None:
                ids.append(int(download_id))
        return ids

    def _row_at(self, pos) -> RowData | None:
        index = self.indexAt(pos)
        if not index.isValid():
            return None
        proxy = self.model()
        source_index = proxy.mapToSource(index)
        model = proxy.sourceModel()
        rows = model.rows()
        if 0 <= source_index.row() < len(rows):
            return rows[source_index.row()]
        return None

    def _show_context_menu(self, pos) -> None:
        row = self._row_at(pos)
        if row is None:
            return
        # Right-click selects the row first (Explorer behaviour).
        index = self.indexAt(pos)
        if index.row() not in {i.row() for i in self.selectionModel().selectedRows()}:
            self.selectRow(index.row())
        menu = build_context_menu(row, self)
        chosen = menu.exec(self.viewport().mapToGlobal(pos))
        if chosen is not None:
            name, download_id = chosen.data()
            self.action_requested.emit(name, int(download_id))

    def _on_double_clicked(self, index: QModelIndex) -> None:
        download_id = index.data(ROLE_DOWNLOAD_ID)
        if download_id is not None:
            self.activated_download.emit(int(download_id))
