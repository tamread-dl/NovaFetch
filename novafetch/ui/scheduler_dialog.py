"""Scheduler dialog: list + add/edit/delete download windows.

Talks to the :class:`~novafetch.services.scheduler.Scheduler` service
(CRUD is thread-safe and takes effect on the next tick, requested
immediately), so edits apply live without restarting anything.
"""

from __future__ import annotations

from datetime import time

from PySide6.QtCore import QTime, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from ..services.scheduler import (
    DAY_NAMES,
    Schedule,
    Scheduler,
    WindowEndPolicy,
)


class ScheduleEditDialog(QDialog):
    """Add/edit one schedule; ``build_schedule`` returns the result."""

    def __init__(
        self,
        schedule: Schedule | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(
            "Edit Schedule" if schedule else "Add Schedule"
        )
        self.setMinimumWidth(480)
        self._schedule_id = schedule.id if schedule else None

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel(self.windowTitle())
        title.setObjectName("appTitle")
        layout.addWidget(title)

        form = QFormLayout()
        form.setSpacing(10)

        self.name_edit = QLineEdit(schedule.name if schedule else "")
        self.name_edit.setPlaceholderText("e.g. Night downloads")
        form.addRow("Name", self.name_edit)

        self.enabled_check = QCheckBox("Enabled")
        self.enabled_check.setChecked(
            schedule.enabled if schedule else True
        )
        form.addRow("", self.enabled_check)

        days_row = QHBoxLayout()
        self.day_checks: list[QCheckBox] = []
        selected = schedule.days if schedule else frozenset(range(5))
        for day, name in enumerate(DAY_NAMES):
            check = QCheckBox(name)
            check.setChecked(day in selected)
            self.day_checks.append(check)
            days_row.addWidget(check)
        form.addRow("Days", days_row)

        self.start_edit = QTimeEdit()
        self.start_edit.setDisplayFormat("HH:mm")
        self.start_edit.setTime(
            QTime(
                schedule.start.hour if schedule else 23,
                schedule.start.minute if schedule else 0,
            )
        )
        form.addRow("Start", self.start_edit)

        self.stop_edit = QTimeEdit()
        self.stop_edit.setDisplayFormat("HH:mm")
        self.stop_edit.setTime(
            QTime(
                schedule.stop.hour if schedule else 7,
                schedule.stop.minute if schedule else 0,
            )
        )
        form.addRow("Stop", self.stop_edit)

        self.policy_combo = QComboBox()
        self._policies = [
            WindowEndPolicy.PAUSE_ACTIVE,
            WindowEndPolicy.LET_FINISH,
        ]
        self.policy_combo.addItems([p.label for p in self._policies])
        if schedule:
            self.policy_combo.setCurrentIndex(
                self._policies.index(schedule.on_window_end)
            )
        form.addRow("When window ends", self.policy_combo)

        parallel_row = QHBoxLayout()
        self.parallel_check = QCheckBox("Max simultaneous")
        self.parallel_spin = QSpinBox()
        self.parallel_spin.setRange(1, 32)
        self.parallel_spin.setValue(
            schedule.max_parallel_override
            if schedule and schedule.max_parallel_override
            else 5
        )
        self.parallel_check.setChecked(
            bool(schedule and schedule.max_parallel_override is not None)
        )
        self.parallel_spin.setEnabled(self.parallel_check.isChecked())
        self.parallel_check.toggled.connect(self.parallel_spin.setEnabled)
        parallel_row.addWidget(self.parallel_check)
        parallel_row.addWidget(self.parallel_spin, 1)
        form.addRow("Override", parallel_row)

        rate_row = QHBoxLayout()
        self.rate_combo = QComboBox()
        self.rate_combo.addItems(
            ["Leave speed limit unchanged", "Unlimited", "Limit to"]
        )
        self.rate_spin = QSpinBox()
        self.rate_spin.setRange(1, 10_000_000)
        self.rate_spin.setSuffix(" KiB/s")
        override = schedule.rate_limit_override_bps if schedule else None
        if override is None:
            self.rate_combo.setCurrentIndex(0)
            self.rate_spin.setValue(1024)
        elif override == 0:
            self.rate_combo.setCurrentIndex(1)
            self.rate_spin.setValue(1024)
        else:
            self.rate_combo.setCurrentIndex(2)
            self.rate_spin.setValue(max(1, override // 1024))
        self.rate_spin.setEnabled(self.rate_combo.currentIndex() == 2)
        self.rate_combo.currentIndexChanged.connect(
            lambda index: self.rate_spin.setEnabled(index == 2)
        )
        rate_row.addWidget(self.rate_combo)
        rate_row.addWidget(self.rate_spin, 1)
        form.addRow("Speed", rate_row)

        layout.addLayout(form)

        hint = QLabel(
            "A stop time earlier than the start crosses midnight "
            "(23:00–07:00 runs into the next morning). Days name the "
            "day the window starts."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.error_label = QLabel("")
        self.error_label.setObjectName("errorLabel")
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        save = QPushButton("Save")
        save.setObjectName("primaryButton")
        save.setDefault(True)
        save.clicked.connect(self._accept)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        layout.addLayout(buttons)

    # -- values ---------------------------------------------------------------

    @property
    def selected_days(self) -> frozenset[int]:
        return frozenset(
            day for day, check in enumerate(self.day_checks)
            if check.isChecked()
        )

    def build_schedule(self) -> Schedule:
        """Construct (and validate) the schedule from widget values."""
        rate_index = self.rate_combo.currentIndex()
        rate_override = (
            None if rate_index == 0
            else 0 if rate_index == 1
            else self.rate_spin.value() * 1024
        )
        return Schedule(
            id=self._schedule_id,
            name=self.name_edit.text(),
            enabled=self.enabled_check.isChecked(),
            days=self.selected_days,
            start=time(
                self.start_edit.time().hour(),
                self.start_edit.time().minute(),
            ),
            stop=time(
                self.stop_edit.time().hour(),
                self.stop_edit.time().minute(),
            ),
            on_window_end=self._policies[self.policy_combo.currentIndex()],
            max_parallel_override=(
                self.parallel_spin.value()
                if self.parallel_check.isChecked()
                else None
            ),
            rate_limit_override_bps=rate_override,
        )

    def _accept(self) -> None:
        try:
            self.build_schedule()
        except ValueError as exc:
            self.error_label.setText(str(exc))
            return
        self.accept()


class SchedulerDialog(QDialog):
    """Manage all schedules; changes apply immediately via the service."""

    def __init__(
        self, scheduler: Scheduler, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Scheduler")
        self.setMinimumSize(560, 420)
        self._scheduler = scheduler

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel("Scheduler")
        title.setObjectName("appTitle")
        layout.addWidget(title)

        hint = QLabel(
            "Queued downloads run automatically inside enabled "
            "windows. Downloads you pause yourself are never "
            "restarted by the scheduler."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.list_widget = QListWidget()
        self.list_widget.setObjectName("scheduleList")
        self.list_widget.itemDoubleClicked.connect(
            lambda _item: self.edit_selected()
        )
        self.list_widget.currentItemChanged.connect(
            lambda *_: self._update_buttons()
        )
        layout.addWidget(self.list_widget, 1)

        buttons = QHBoxLayout()
        self.add_button = QPushButton("Add…")
        self.add_button.setObjectName("primaryButton")
        self.add_button.clicked.connect(self.add_schedule)
        self.edit_button = QPushButton("Edit…")
        self.edit_button.clicked.connect(self.edit_selected)
        self.delete_button = QPushButton("Delete")
        self.delete_button.clicked.connect(self.delete_selected)
        buttons.addWidget(self.add_button)
        buttons.addWidget(self.edit_button)
        buttons.addWidget(self.delete_button)
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)

        self.refresh()
        self.list_widget.itemChanged.connect(self.toggle_enabled)

    # -- list handling -----------------------------------------------------------

    def refresh(self) -> None:
        """Reload the list from the scheduler service."""
        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        for schedule in self._scheduler.list_schedules():
            item = QListWidgetItem(self._label(schedule))
            item.setData(Qt.ItemDataRole.UserRole, schedule.id)
            item.setFlags(
                item.flags() | Qt.ItemFlag.ItemIsUserCheckable
            )
            item.setCheckState(
                Qt.CheckState.Checked
                if schedule.enabled
                else Qt.CheckState.Unchecked
            )
            self.list_widget.addItem(item)
        if self.list_widget.count():
            self.list_widget.setCurrentRow(0)
        self.list_widget.blockSignals(False)
        self._update_buttons()

    @staticmethod
    def _label(schedule: Schedule) -> str:
        extras = []
        if schedule.max_parallel_override is not None:
            extras.append(f"max {schedule.max_parallel_override} at once")
        if schedule.rate_limit_override_bps == 0:
            extras.append("unlimited speed")
        elif schedule.rate_limit_override_bps:
            extras.append(
                f"≤ {schedule.rate_limit_override_bps // 1024} KiB/s"
            )
        suffix = f"  ·  {', '.join(extras)}" if extras else ""
        return (
            f"{schedule.name}\n"
            f"{schedule.days_label}  ·  {schedule.window_label}  ·  "
            f"{schedule.on_window_end.label}{suffix}"
        )

    def _selected_schedule(self) -> Schedule | None:
        item = self.list_widget.currentItem()
        if item is None:
            return None
        schedule_id = item.data(Qt.ItemDataRole.UserRole)
        for schedule in self._scheduler.list_schedules():
            if schedule.id == schedule_id:
                return schedule
        return None

    def _update_buttons(self) -> None:
        has_selection = self.list_widget.currentItem() is not None
        self.edit_button.setEnabled(has_selection)
        self.delete_button.setEnabled(has_selection)

    # -- actions -------------------------------------------------------------------

    def add_schedule(self) -> None:
        dialog = ScheduleEditDialog(parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._scheduler.add_schedule(dialog.build_schedule())
            self.refresh()

    def edit_selected(self) -> None:
        schedule = self._selected_schedule()
        if schedule is None:
            return
        dialog = ScheduleEditDialog(schedule, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._scheduler.update_schedule(dialog.build_schedule())
            self.refresh()

    def delete_selected(self) -> None:
        schedule = self._selected_schedule()
        if schedule is None or schedule.id is None:
            return
        answer = QMessageBox.question(
            self,
            "Delete Schedule",
            f"Delete schedule “{schedule.name}”?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer is QMessageBox.StandardButton.Yes:
            self._scheduler.delete_schedule(schedule.id)
            self.refresh()

    def toggle_enabled(self, item: QListWidgetItem) -> None:
        """Persist an enabled-checkbox toggle from the list."""
        schedule_id = item.data(Qt.ItemDataRole.UserRole)
        for schedule in self._scheduler.list_schedules():
            if schedule.id == schedule_id:
                schedule.enabled = (
                    item.checkState() is Qt.CheckState.Checked
                )
                self._scheduler.update_schedule(schedule)
                break
