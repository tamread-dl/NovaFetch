"""Custom-painted speed graph widget (Stage 7, no QtCharts).

Paints the :class:`~novafetch.services.speed_history.SpeedHistory`
ring buffer as a smooth filled line with current/peak labels.
Colours follow the app theme (``novafetch_theme`` property set by
:mod:`novafetch.ui.theme`), falling back to the widget palette.
Reused for the main-window overall panel and the per-download
mini-graph in Properties.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication, QWidget

from ..services.speed_history import SpeedHistory
from .download_list import human_speed


class SpeedGraphWidget(QWidget):
    """Overall (or per-download) speed history graph."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        history: SpeedHistory | None = None,
        title: str = "Speed",
    ) -> None:
        super().__init__(parent)
        self.history = history if history is not None else SpeedHistory()
        self._title = title
        self.setMinimumHeight(96)
        self.setObjectName("speedGraph")

    def push(self, speed_bps: float) -> None:
        self.history.push(speed_bps)
        self.update()

    def set_history(self, history: SpeedHistory) -> None:
        self.history = history
        self.update()

    # -- painting ------------------------------------------------------------

    def _colours(self) -> tuple[QColor, QColor, QColor, QColor]:
        app = QApplication.instance()
        theme = app.property("novafetch_theme") if app else None
        if theme == "light":
            return (
                QColor("#0067c0"), QColor(0, 103, 192, 48),
                QColor(0, 0, 0, 36), QColor("#616161"),
            )
        if theme == "dark":
            return (
                QColor("#4cc2ff"), QColor(76, 194, 255, 52),
                QColor(255, 255, 255, 36), QColor("#a6a6a6"),
            )
        palette = self.palette()
        line = palette.color(palette.ColorRole.Highlight)
        fill = QColor(line)
        fill.setAlpha(52)
        grid = palette.color(palette.ColorRole.Mid)
        grid.setAlpha(90)
        return line, fill, grid, palette.color(
            palette.ColorRole.PlaceholderText
        )

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt name)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        line_colour, fill_colour, grid_colour, muted = self._colours()
        rect = self.rect().adjusted(10, 22, -10, -8)
        if rect.width() < 20 or rect.height() < 20:
            painter.end()
            return

        # Header labels: title left, current/peak right.
        painter.setPen(muted)
        font = painter.font()
        font.setPointSize(9)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(10, 15, self._title.upper())
        font.setBold(False)
        painter.setFont(font)
        label = (
            f"Now {human_speed(self.history.current)}"
            f"   Peak {human_speed(self.history.peak)}"
        )
        painter.drawText(
            self.rect().adjusted(0, 0, -10, 0),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop,
            label,
        )

        # Grid lines at 25/50/75/100% of peak scale.
        painter.setPen(QPen(grid_colour, 1))
        for fraction in (0.25, 0.5, 0.75, 1.0):
            y = rect.bottom() - rect.height() * fraction
            painter.drawLine(rect.left(), int(y), rect.right(), int(y))

        samples = self.history.samples()
        peak = self.history.peak
        if len(samples) < 2 or peak <= 0:
            painter.setPen(muted)
            painter.drawText(
                rect, Qt.AlignmentFlag.AlignCenter,
                "No download activity yet" if peak <= 0 else "",
            )
            painter.end()
            return

        window = self.history.window_seconds
        latest = samples[-1][0]
        points = [
            QPointF(
                rect.right()
                - (latest - moment) / window * rect.width(),
                rect.bottom() - (speed / peak) * (rect.height() - 4),
            )
            for moment, speed in samples
        ]
        # Smooth path through points (quadratic midpoints).
        path = QPainterPath(points[0])
        for index in range(1, len(points) - 1):
            midpoint = (points[index] + points[index + 1]) / 2
            path.quadTo(points[index], midpoint)
        path.lineTo(points[-1])

        fill_path = QPainterPath(path)
        fill_path.lineTo(points[-1].x(), rect.bottom())
        fill_path.lineTo(points[0].x(), rect.bottom())
        fill_path.closeSubpath()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill_colour)
        painter.drawPath(fill_path)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(line_colour, 2))
        painter.drawPath(path)

        # Current-value dot.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(line_colour)
        painter.drawEllipse(points[-1], 3.5, 3.5)
        painter.end()
