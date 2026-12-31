"""
定时任务页面：任务管理、引导说明与 GUI 运行期间的到期检查。
"""
from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QSize, Qt, QThread, QTime, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from tiebashelf.logger import logger
from tiebashelf.spider.index_manage import IndexManager
from tiebashelf.task_manager import (
    ACTION_LABELS,
    HOURLY_INTERVAL_CHOICES,
    WEEKDAY_NAMES,
    TaskManager,
    describe_schedule,
    next_run_time,
    normalize_schedule,
)
from tiebashelf.ui.pages.widgets.task_worker import TaskWorker
from tiebashelf.ui.pages.widgets.toggle_switch import ToggleSwitch

LAST_RUN_STATUS_LABELS = {
    "success": "成功",
    "no_update": "无更新",
    "partial": "部分失败",
    "failed": "失败",
}


def describe_action(action: str) -> str:
    return ACTION_LABELS.get(action, "增量更新")


def format_display_time(value: datetime | None) -> str:
    if value is None:
        return "—"
    return value.strftime("%Y-%m-%d %H:%M")


class PostCheckRow(QWidget):
    """帖子多选列表中的一行：点击整行或复选框即可切换，选中后整行高亮。"""

    toggled = Signal(bool)

    def __init__(
        self,
        post_key: str,
        display_name: str,
        detail_text: str = "",
        checked: bool = False,
        missing: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.post_key = post_key
        self.missing = missing
        self._checked = bool(checked)
        self.setObjectName("postCheckRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(34)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 5, 10, 5)
        layout.setSpacing(8)

        self.checkbox = QCheckBox(display_name)
        self.checkbox.setChecked(self._checked)
        self.checkbox.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self.checkbox.toggled.connect(self._on_toggled)
        layout.addWidget(self.checkbox, 1)

        self.detail_label = QLabel(detail_text)
        self.detail_label.setStyleSheet("font-size: 11px; color: #6b7280;")
        self.detail_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        layout.addWidget(self.detail_label)

        self._apply_style()

    def is_checked(self) -> bool:
        return self.checkbox.isChecked()

    def set_checked(self, checked: bool) -> None:
        checked = bool(checked)
        if self.checkbox.isChecked() != checked:
            self.checkbox.blockSignals(True)
            self.checkbox.setChecked(checked)
            self.checkbox.blockSignals(False)
        self._checked = checked
        self._apply_style()

    def _on_toggled(self, checked: bool) -> None:
        self._checked = bool(checked)
        self._apply_style()
        self.toggled.emit(self._checked)

    def _apply_style(self) -> None:
        if self._checked:
            bg, border = "#d6e8fb", "#4897e7"
        else:
            bg, border = "transparent", "transparent"
        if self.missing:
            color = "#c0392b"
        elif self._checked:
            color = "#12395f"
        else:
            color = "#343a40"
        weight = "bold" if self._checked else "normal"
        self.setStyleSheet(
            "QWidget#postCheckRow {"
            f" background-color: {bg}; border: 1px solid {border}; border-radius: 6px;"
            " }"
            "QCheckBox {"
            f" color: {color}; font-weight: {weight}; spacing: 8px;"
            " }"
            "QCheckBox::indicator { width: 17px; height: 17px; }"
        )

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.set_checked(not self.is_checked())
            event.accept()
            return
        super().mousePressEvent(event)


class TaskItemWidget(QWidget):
    """任务列表中的单张任务卡片。"""
    run_requested = Signal(int)
    edit_requested = Signal(int)
    delete_requested = Signal(int)
    enabled_toggled = Signal(int, bool)

    def __init__(
        self,
        task: dict,
        next_run: datetime | None,
        running: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.task = task
        self.task_id = int(task["id"])
        self.next_run = next_run
        self.running = running
        self.setObjectName("taskCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        # 第一行：启用开关 + 任务名 + 状态 + 操作按钮
        row1 = QHBoxLayout()
        row1.setSpacing(8)

        self.enabled_switch = ToggleSwitch()
        self.enabled_switch.setToolTip("启用或暂停该定时任务")
        # 初始化时直接同步位置，避免列表刷新时出现从关到开的滑动动画
        self.enabled_switch.set_checked_silently(bool(self.task.get("enabled", True)))
        self.enabled_switch.toggled.connect(
            lambda checked: self.enabled_toggled.emit(self.task_id, checked)
        )
        row1.addWidget(self.enabled_switch)

        self.name_label = QLabel(self.task.get("name", f"任务 {self.task_id}"))
        self.name_label.setStyleSheet("font-size: 14px; font-weight: bold; color: #2f3542;")
        row1.addWidget(self.name_label)

        self.badge_label = QLabel()
        row1.addWidget(self.badge_label)
        row1.addStretch()

        self.run_btn = QPushButton("立即执行")
        self.edit_btn = QPushButton("编辑")
        self.delete_btn = QPushButton("删除")
        for btn in (self.run_btn, self.edit_btn, self.delete_btn):
            btn.setFixedHeight(28)
            btn.setMinimumWidth(68)
            row1.addWidget(btn)

        self.run_btn.clicked.connect(lambda: self.run_requested.emit(self.task_id))
        self.edit_btn.clicked.connect(lambda: self.edit_requested.emit(self.task_id))
        self.delete_btn.clicked.connect(lambda: self.delete_requested.emit(self.task_id))
        layout.addLayout(row1)

        # 第二行：周期 / 操作 / 目标数量
        self.detail_label = QLabel()
        self.detail_label.setStyleSheet("font-size: 12px; color: #555f6d;")
        layout.addWidget(self.detail_label)

        # 第三行：下次执行
        self.next_label = QLabel()
        self.next_label.setStyleSheet("font-size: 12px; color: #1a4a7a;")
        layout.addWidget(self.next_label)

        # 第四行：上次执行结果
        self.last_run_label = QLabel()
        self.last_run_label.setStyleSheet("font-size: 12px; color: #6b7280;")
        self.last_run_label.setWordWrap(True)
        layout.addWidget(self.last_run_label)

        self._refresh_texts()

    def _refresh_badge(self) -> None:
        if self.running:
            badge_text, badge_bg, badge_fg = "运行中", "#d6f5e3", "#1b7a43"
        elif self.task.get("enabled", True):
            badge_text, badge_bg, badge_fg = "已启用", "#e3f0ff", "#1a5fb4"
        else:
            badge_text, badge_bg, badge_fg = "已暂停", "#eceff3", "#6c757d"
        self.badge_label.setText(badge_text)
        self.badge_label.setStyleSheet(
            f"background-color: {badge_bg}; color: {badge_fg}; border-radius: 9px; "
            "padding: 2px 9px; font-size: 11px; font-weight: bold;"
        )

    def _refresh_texts(self) -> None:
        self._refresh_badge()

        schedule = self.task.get("schedule") or {}
        post_keys = self.task.get("post_keys") or []
        self.detail_label.setText(
            f"{describe_schedule(schedule)} · {describe_action(self.task.get('action', 'update'))} "
            f"· {len(post_keys)} 个帖子"
        )
        self.detail_label.setToolTip("包含的帖子：\n" + "\n".join(post_keys))

        if self.running:
            next_text = "正在执行当前任务..."
        elif not self.task.get("enabled", True):
            next_text = "已暂停，不会自动执行；仍可手动立即执行"
        else:
            next_text = f"下次执行：{format_display_time(self.next_run)}"
        self.next_label.setText(next_text)

        last_run = self.task.get("last_run")
        if last_run:
            started = str(last_run.get("started_at", ""))[:16] or "未知时间"
            status = LAST_RUN_STATUS_LABELS.get(last_run.get("status", ""), "未知")
            last_text = (
                f"上次执行：{started} · {status} · 成功 {last_run.get('success', 0)}"
                f" / 无更新 {last_run.get('no_update', 0)}"
                f" / 失败 {last_run.get('failed', 0)}"
            )
            errors = [
                f"{item.get('post_key', '')}: {item.get('error', '')}"
                for item in last_run.get("items", [])
                if item.get("status") == "error"
            ]
        else:
            last_text = "尚未执行过"
            errors = []
        self.last_run_label.setText(last_text)
        self.last_run_label.setToolTip(
            "失败详情：\n" + "\n".join(errors[:10]) if errors else ""
        )

    def update_task(self, task: dict, next_run: datetime | None, running: bool = False) -> None:
        """原地更新卡片内容，不重建控件，避免打断开关动画。"""
        self.task = task
        self.task_id = int(task["id"])
        self.next_run = next_run
        self.running = running
        enabled = bool(task.get("enabled", True))
        if self.enabled_switch.isChecked() != enabled:
            self.enabled_switch.set_checked_silently(enabled)
        self._refresh_texts()

    def set_controls_enabled(self, enabled: bool) -> None:
        self.enabled_switch.setEnabled(enabled)
        self.run_btn.setEnabled(enabled)
        self.edit_btn.setEnabled(enabled)
        self.delete_btn.setEnabled(enabled)


class TaskEditDialog(QDialog):
    """新建 / 编辑定时任务对话框。"""

    def __init__(
        self,
        task_manager: TaskManager,
        posts_index: dict,
        task: dict | None = None,
        preselected_keys: list[str] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.task_manager = task_manager
        self.posts_index = posts_index
        self.task = task
        self.result_data: dict | None = None

        self.setWindowTitle("编辑定时任务" if task else "新建定时任务")
        self.setMinimumSize(640, 640)
        self.resize(700, 680)
        self._build_ui()
        self._load_initial_values(preselected_keys or [])
        self._update_selected_count()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        # 名称
        name_row = QHBoxLayout()
        name_label = QLabel("任务名称")
        name_label.setFixedWidth(72)
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("例如：每日追更")
        self.name_edit.setMaxLength(60)
        name_row.addWidget(name_label)
        name_row.addWidget(self.name_edit)
        layout.addLayout(name_row)

        # 操作（仅保留增量更新）
        action_row = QHBoxLayout()
        action_label = QLabel("执行操作")
        action_label.setFixedWidth(72)
        action_value_label = QLabel("增量更新（只抓取新增楼层）")
        action_value_label.setStyleSheet("color: #343a40;")
        action_row.addWidget(action_label)
        action_row.addWidget(action_value_label)
        action_row.addStretch()
        layout.addLayout(action_row)

        # 周期：按小时 / 按天 / 按周
        schedule_row = QHBoxLayout()
        schedule_label = QLabel("执行周期")
        schedule_label.setFixedWidth(72)
        self.period_combo = QComboBox()
        self.period_combo.addItem("按小时", "hourly")
        self.period_combo.addItem("按天", "daily")
        self.period_combo.addItem("按周", "weekly")
        self.period_combo.currentIndexChanged.connect(self._on_period_changed)

        self.interval_label = QLabel("间隔")
        self.interval_combo = QComboBox()
        for minutes, label in HOURLY_INTERVAL_CHOICES:
            self.interval_combo.addItem(f"每 {label}", minutes)
        default_interval_index = self.interval_combo.findData(60)
        if default_interval_index >= 0:
            self.interval_combo.setCurrentIndex(default_interval_index)

        self.weekday_combo = QComboBox()
        self.weekday_combo.addItems(list(WEEKDAY_NAMES))
        self.weekday_label = QLabel("星期")
        self.time_label = QLabel("时间")
        self.time_edit = QTimeEdit()
        self.time_edit.setDisplayFormat("HH:mm")
        self.time_edit.setTime(QTime(8, 0))
        schedule_row.addWidget(schedule_label)
        schedule_row.addWidget(self.period_combo)
        schedule_row.addWidget(self.interval_label)
        schedule_row.addWidget(self.interval_combo)
        schedule_row.addWidget(self.weekday_label)
        schedule_row.addWidget(self.weekday_combo)
        schedule_row.addWidget(self.time_label)
        schedule_row.addWidget(self.time_edit)
        schedule_row.addStretch()
        layout.addLayout(schedule_row)
        self._on_period_changed()

        # 目标帖子标题与计数
        target_row = QHBoxLayout()
        target_label = QLabel("选择需要定时更新的帖子（可多选）")
        target_label.setStyleSheet("font-size: 13px; font-weight: bold; color: #2f3542;")
        self.selected_count_label = QLabel("已选择 0 个帖子")
        self.selected_count_label.setStyleSheet("font-size: 12px; color: #1a4a7a;")
        target_row.addWidget(target_label)
        target_row.addStretch()
        target_row.addWidget(self.selected_count_label)
        layout.addLayout(target_row)

        # 搜索与批量选择
        search_row = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("搜索帖子标题或 post_key...")
        self.search_input.textChanged.connect(self._filter_posts)
        self.select_visible_btn = QPushButton("全选可见")
        self.select_visible_btn.setFixedHeight(28)
        self.select_visible_btn.clicked.connect(self._select_visible)
        self.clear_selected_btn = QPushButton("清空选择")
        self.clear_selected_btn.setFixedHeight(28)
        self.clear_selected_btn.clicked.connect(self._clear_selected)
        search_row.addWidget(self.search_input)
        search_row.addWidget(self.select_visible_btn)
        search_row.addWidget(self.clear_selected_btn)
        layout.addLayout(search_row)

        # 帖子列表
        self.post_list = QListWidget()
        self.post_list.setObjectName("taskPostList")
        self.post_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.post_list.setSpacing(3)
        self.post_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.post_list.setStyleSheet(
            "QListWidget#taskPostList { background-color: #f5f7fa; border: 1px solid #d0d7e2; "
            "border-radius: 6px; padding: 4px; color: #343a40; }"
            "QListWidget#taskPostList::item { background: transparent; border: none; }"
        )
        self._post_rows: list[tuple[QListWidgetItem, PostCheckRow]] = []
        layout.addWidget(self.post_list, 1)

        hint = QLabel(
            "提示：每个任务可以选择多个帖子；单个帖子处理失败不会中断其余帖子。"
            "完整版与只看楼主会被视为两个不同的本地帖子。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("font-size: 12px; color: #6b7280;")
        layout.addWidget(hint)

        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btn_box.button(QDialogButtonBox.StandardButton.Ok).setText("保存任务")
        btn_box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btn_box.accepted.connect(self.accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

    def _load_initial_values(self, preselected_keys: list[str]) -> None:
        checked_keys: set[str] = set(preselected_keys)
        if self.task:
            self.name_edit.setText(self.task.get("name", ""))
            schedule = self.task.get("schedule") or {}
            period = schedule.get("type", "daily")
            period_index = self.period_combo.findData(period)
            if period_index >= 0:
                self.period_combo.setCurrentIndex(period_index)
            if period == "hourly":
                try:
                    interval_minutes = int(schedule.get("interval_minutes", 60))
                except (TypeError, ValueError):
                    interval_minutes = 60
                interval_index = self.interval_combo.findData(interval_minutes)
                if interval_index >= 0:
                    self.interval_combo.setCurrentIndex(interval_index)
            if period == "weekly":
                weekday = int(schedule.get("weekday", 0))
                if 0 <= weekday <= 6:
                    self.weekday_combo.setCurrentIndex(weekday)
            if period != "hourly":
                try:
                    hour, minute = [int(x) for x in str(schedule.get("time", "08:00")).split(":", 1)]
                    self.time_edit.setTime(QTime(hour, minute))
                except (ValueError, TypeError):
                    self.time_edit.setTime(QTime(8, 0))
            checked_keys.update(self.task.get("post_keys") or [])
        else:
            self.weekday_combo.setCurrentIndex(datetime.now().weekday())
            self.time_edit.setTime(QTime(8, 0))

        self._populate_posts(checked_keys)
        self._on_period_changed()

    def _populate_posts(self, checked_keys: set[str]) -> None:
        self.post_list.clear()
        self._post_rows.clear()

        def add_row(item_key: str, title: str, detail_text: str, checked: bool, missing: bool = False, tooltip: str = "") -> None:
            row = PostCheckRow(
                item_key,
                title,
                detail_text,
                checked=checked,
                missing=missing,
            )
            if tooltip:
                row.setToolTip(tooltip)
            row.toggled.connect(self._on_row_toggled)
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, item_key)
            hint = row.sizeHint()
            item.setSizeHint(QSize(0, max(34, hint.height())))
            self.post_list.addItem(item)
            self.post_list.setItemWidget(item, row)
            self._post_rows.append((item, row))

        for post_key, info in self.posts_index.items():
            display_name = info.get("display_name") or info.get("title") or post_key
            tooltip = (
                f"post_key：{post_key}\n最近更新：{info.get('last_crawled', '未知')}\n"
                f"楼层数：{info.get('total_floors', '未知')}"
            )
            add_row(
                post_key,
                display_name,
                f"[{post_key}]",
                checked=post_key in checked_keys,
                tooltip=tooltip,
            )

        # 已选中但本地已不存在的帖子也列出来，让用户能看见并取消勾选
        existing_keys = set(self.posts_index.keys())
        for key in sorted(checked_keys - existing_keys):
            add_row(
                key,
                "本地存档中未找到，执行时会失败",
                f"[{key}]",
                checked=True,
                missing=True,
            )

        self._update_selected_count()

    def _on_period_changed(self, *_args) -> None:
        schedule_type = self.period_combo.currentData()
        is_hourly = schedule_type == "hourly"
        is_weekly = schedule_type == "weekly"
        self.interval_label.setVisible(is_hourly)
        self.interval_combo.setVisible(is_hourly)
        self.weekday_label.setVisible(is_weekly)
        self.weekday_combo.setVisible(is_weekly)
        self.time_label.setVisible(not is_hourly)
        self.time_edit.setVisible(not is_hourly)

    def _filter_posts(self, text: str) -> None:
        keyword = text.strip().lower()
        for item, row in self._post_rows:
            haystack = f"{row.checkbox.text()} {row.post_key}".lower()
            item.setHidden(bool(keyword) and keyword not in haystack)

    def _select_visible(self) -> None:
        for item, row in self._post_rows:
            if not item.isHidden():
                row.set_checked(True)
        self._update_selected_count()

    def _clear_selected(self) -> None:
        for _item, row in self._post_rows:
            row.set_checked(False)
        self._update_selected_count()

    def _on_row_toggled(self, _checked: bool) -> None:
        self._update_selected_count()

    def _update_selected_count(self) -> None:
        count = len(self._selected_keys())
        self.selected_count_label.setText(f"已选择 {count} 个帖子")
        if count == 0:
            self.selected_count_label.setStyleSheet("font-size: 12px; color: #c0392b;")
        else:
            self.selected_count_label.setStyleSheet("font-size: 12px; color: #1a4a7a;")

    def _selected_keys(self) -> list[str]:
        return [row.post_key for _item, row in self._post_rows if row.is_checked()]

    def accept(self) -> None:
        name = self.name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "提示", "请填写任务名称。")
            self.name_edit.setFocus()
            return
        current_id = self.task.get("id") if self.task else None
        folded_name = name.casefold()
        if any(
            t.get("id") != current_id
            and str(t.get("name", "")).strip().casefold() == folded_name
            for t in self.task_manager.list_tasks()
        ):
            QMessageBox.warning(self, "提示", "已存在同名任务，请换一个名称。")
            self.name_edit.setFocus()
            self.name_edit.selectAll()
            return

        selected_keys = self._selected_keys()
        if not selected_keys:
            QMessageBox.warning(self, "提示", "请至少勾选一个需要定时更新的帖子。")
            return

        schedule_type = self.period_combo.currentData()
        if schedule_type == "hourly":
            schedule = {
                "type": "hourly",
                "interval_minutes": int(self.interval_combo.currentData() or 60),
            }
        else:
            qtime = self.time_edit.time()
            schedule = {
                "type": schedule_type,
                "time": f"{qtime.hour():02d}:{qtime.minute():02d}",
            }
            if schedule_type == "weekly":
                schedule["weekday"] = self.weekday_combo.currentIndex()
        try:
            schedule = normalize_schedule(schedule)
        except ValueError as e:
            QMessageBox.warning(self, "时间设置错误", str(e))
            return

        self.result_data = {
            "name": name,
            "action": "update",
            "post_keys": selected_keys,
            "schedule": schedule,
        }
        super().accept()


class PageTask(QWidget):
    tasks_changed = Signal()

    def __init__(self, main_window=None):
        super().__init__()
        self.main_window = main_window
        self.manager = TaskManager()
        self.index_manager = IndexManager()
        self.widgets: dict[int, TaskItemWidget] = {}
        self.is_task_running = False
        self.current_task_id: int | None = None
        self.current_task_name = ""
        self._current_trigger = "manual"
        self.worker_thread: QThread | None = None
        self.worker: TaskWorker | None = None

        self.init_ui()
        self.refresh_tasks()

        # GUI 运行期间的过渡性到期检查（程序退出或完全关闭后不工作）
        self.check_timer = QTimer(self)
        self.check_timer.setInterval(30_000)
        self.check_timer.timeout.connect(self.check_due_tasks)
        self.check_timer.start()
        QTimer.singleShot(2500, self._startup_due_check)

    # === UI ===
    def init_ui(self) -> None:
        self.setObjectName("pageTask")
        self.setStyleSheet(
            """
            QWidget#taskCard {
                background-color: #f5f7fa;
                border-radius: 8px;
            }
            QListWidget#taskList {
                background-color: #cfd8e6;
                border: none;
                outline: none;
                border-radius: 8px;
                padding: 6px;
            }
            QListWidget#taskList::item {
                background: transparent;
                border: none;
                margin-bottom: 6px;
            }
            """
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        # 标题栏
        title_row = QHBoxLayout()
        title = QLabel("【定时任务】")
        title.setStyleSheet("font-weight: bold; font-size: 14px; color: #333333;")
        title_row.addWidget(title)
        title_row.addStretch()
        self.help_btn = QPushButton("使用说明")
        self.help_btn.setFixedSize(82, 28)
        self.help_btn.clicked.connect(self.show_guide)
        title_row.addWidget(self.help_btn)
        layout.addLayout(title_row)

        # 引导说明条
        banner = QLabel(
            "定时任务会按设定的按小时（支持半小时）/ 按天 / 按周周期，自动对选中的帖子执行「增量更新」。\n"
            "当前版本仅在 TiebaShelf 运行时检查并执行到期任务（最小化到托盘后仍会继续）；"
            "关闭程序后的定时执行将在后续接入系统计划任务。"
        )
        banner.setWordWrap(True)
        banner.setStyleSheet(
            "background-color: #e8f1fb; color: #1a4a7a; border-radius: 6px; "
            "padding: 8px 10px; font-size: 12px;"
        )
        layout.addWidget(banner)

        # 工具栏
        toolbar = QHBoxLayout()
        self.new_btn = QPushButton("新建任务")
        self.new_btn.setFixedHeight(30)
        self.new_btn.clicked.connect(self.create_task)
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.setFixedHeight(30)
        self.refresh_btn.clicked.connect(self.refresh_tasks)
        self.check_btn = QPushButton("检查到期任务")
        self.check_btn.setFixedHeight(30)
        self.check_btn.clicked.connect(lambda: self.check_due_tasks(manual=True))
        self.summary_label = QLabel("")
        self.summary_label.setStyleSheet("color: #6b7280; font-size: 12px;")
        toolbar.addWidget(self.new_btn)
        toolbar.addWidget(self.refresh_btn)
        toolbar.addWidget(self.check_btn)
        toolbar.addStretch()
        toolbar.addWidget(self.summary_label)
        layout.addLayout(toolbar)

        # 空状态 / 任务列表
        self.stack = QStackedWidget()
        self.empty_widget = self._build_empty_state()
        self.list_widget = QListWidget()
        self.list_widget.setObjectName("taskList")
        self.list_widget.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.list_widget.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.stack.addWidget(self.empty_widget)
        self.stack.addWidget(self.list_widget)
        layout.addWidget(self.stack, 1)

        # 底部状态面板（仅展示状态与进度文字，不显示进度条）
        self.progress_frame = QFrame()
        self.progress_frame.setObjectName("taskProgressFrame")
        self.progress_frame.setStyleSheet(
            "QFrame#taskProgressFrame { background-color: #f5f7fa; border-radius: 8px; }"
        )
        progress_layout = QVBoxLayout(self.progress_frame)
        progress_layout.setContentsMargins(10, 8, 10, 8)
        progress_layout.setSpacing(4)

        self.status_label = QLabel("空闲")
        self.status_label.setStyleSheet("color: #2f3542; font-weight: bold; font-size: 12px;")
        self.status_label.setWordWrap(True)
        progress_layout.addWidget(self.status_label)

        self.detail_label = QLabel("")
        self.detail_label.setStyleSheet("color: #6b7280; font-size: 12px;")
        self.detail_label.setWordWrap(True)
        progress_layout.addWidget(self.detail_label)
        self.progress_frame.hide()
        layout.addWidget(self.progress_frame)

    def _build_empty_state(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(10)

        title = QLabel("还没有定时任务")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size: 18px; font-weight: bold; color: #2f3542;")
        layout.addWidget(title)

        desc = QLabel(
            "设置一次，TiebaShelf 会按计划自动检查帖子更新。\n"
            "也可以先点「立即执行」试跑一次。"
        )
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc.setWordWrap(True)
        desc.setStyleSheet("font-size: 13px; color: #555f6d;")
        layout.addWidget(desc)

        steps = QLabel(
            "1. 点击「新建任务」，填写任务名称\n"
            "2. 选择按小时（支持半小时）/ 按天 / 按周，并设置间隔或时间\n"
            "3. 勾选需要定时更新的帖子（可搜索、批量勾选）\n"
            "4. 保存任务后，可在卡片上启用 / 暂停、编辑或立即执行"
        )
        steps.setAlignment(Qt.AlignmentFlag.AlignLeft)
        steps.setStyleSheet(
            "background-color: #f5f7fa; color: #343a40; border-radius: 8px; "
            "padding: 14px 22px; font-size: 13px;"
        )
        layout.addWidget(steps, alignment=Qt.AlignmentFlag.AlignHCenter)

        create_btn = QPushButton("新建第一个任务")
        create_btn.setFixedSize(160, 34)
        create_btn.clicked.connect(self.create_task)
        layout.addWidget(create_btn, alignment=Qt.AlignmentFlag.AlignHCenter)
        return widget

    def _startup_due_check(self) -> None:
        self.check_due_tasks(manual=False)

    # === 任务列表 ===
    @Slot()
    def refresh_tasks(self) -> None:
        self.manager.reload()
        tasks = self.manager.list_tasks()
        self.list_widget.clear()
        self.widgets.clear()

        for task in tasks:
            task_id = int(task["id"])
            next_run = next_run_time(task) if task.get("enabled", True) else None
            widget = TaskItemWidget(
                task,
                next_run=next_run,
                running=self.is_task_running and self.current_task_id == task_id,
            )
            widget.run_requested.connect(self.run_task_now)
            widget.edit_requested.connect(self.edit_task)
            widget.delete_requested.connect(self.delete_task)
            widget.enabled_toggled.connect(self.set_task_enabled)
            widget.set_controls_enabled(not self.is_task_running)

            item = QListWidgetItem()
            item.setSizeHint(widget.sizeHint())
            self.list_widget.addItem(item)
            self.list_widget.setItemWidget(item, widget)
            self.widgets[task_id] = widget

        if tasks:
            self.stack.setCurrentWidget(self.list_widget)
        else:
            self.stack.setCurrentWidget(self.empty_widget)

        self._update_summary(tasks)
        self._set_controls_enabled(not self.is_task_running)

    def _update_summary(self, tasks: list[dict] | None = None) -> None:
        if tasks is None:
            tasks = self.manager.list_tasks()
        enabled_count = sum(1 for task in tasks if task.get("enabled", True))
        self.summary_label.setText(f"共 {len(tasks)} 个任务，启用 {enabled_count} 个")

    def _set_controls_enabled(self, enabled: bool) -> None:
        self.new_btn.setEnabled(enabled)
        self.refresh_btn.setEnabled(enabled)
        self.check_btn.setEnabled(enabled)
        self.help_btn.setEnabled(enabled)
        for widget in self.widgets.values():
            widget.set_controls_enabled(enabled)

    # === 任务 CRUD ===
    def create_task(self) -> None:
        self._open_create_dialog([])

    def create_task_with_posts(self, post_keys: list[str]) -> None:
        """从管理页带入选中的帖子，打开新建任务对话框。"""
        if self.main_window and self.main_window.nav_list.currentRow() != self.main_window.PAGE_TASKS:
            self.main_window.nav_list.setCurrentRow(self.main_window.PAGE_TASKS)
        self._open_create_dialog(post_keys)

    def _open_create_dialog(self, preselected_keys: list[str]) -> None:
        if self._ensure_idle_for_action():
            return
        index, _ = self.index_manager.load_index()
        dialog = TaskEditDialog(
            self.manager,
            index,
            preselected_keys=preselected_keys,
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.result_data:
            return
        try:
            self.manager.add_task(**dialog.result_data)
        except ValueError as e:
            QMessageBox.warning(self, "保存失败", str(e))
            return
        self.tasks_changed.emit()
        self.refresh_tasks()

    def edit_task(self, task_id: int) -> None:
        if self._ensure_idle_for_action():
            return
        task = self.manager.find_task(task_id)
        if task is None:
            QMessageBox.warning(self, "提示", "任务不存在，可能已被删除。")
            self.refresh_tasks()
            return
        index, _ = self.index_manager.load_index()
        dialog = TaskEditDialog(self.manager, index, task=task, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.result_data:
            return
        try:
            self.manager.update_task(task_id, **dialog.result_data)
        except ValueError as e:
            QMessageBox.warning(self, "保存失败", str(e))
            return
        self.tasks_changed.emit()
        self.refresh_tasks()

    def delete_task(self, task_id: int) -> None:
        if self._ensure_idle_for_action():
            return
        task = self.manager.find_task(task_id)
        if task is None:
            self.refresh_tasks()
            return
        reply = QMessageBox.question(
            self,
            "确认删除",
            f"确定要删除定时任务「{task.get('name', task_id)}」吗？\n"
            "这只会删除定时任务，不会删除已归档的帖子。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.manager.delete_task(task_id)
        self.tasks_changed.emit()
        self.refresh_tasks()

    def set_task_enabled(self, task_id: int, enabled: bool) -> None:
        if self._ensure_idle_for_action():
            self.refresh_tasks()
            return
        try:
            task = self.manager.set_enabled(task_id, enabled)
        except ValueError as e:
            QMessageBox.warning(self, "操作失败", str(e))
            self.refresh_tasks()
            return
        widget = self.widgets.get(task_id)
        if widget is not None:
            next_run = next_run_time(task) if task.get("enabled", True) else None
            widget.update_task(task, next_run=next_run, running=self.is_task_running and self.current_task_id == task_id)
        self._update_summary()

    def _ensure_idle_for_action(self) -> bool:
        """有任务正在执行时给出提示并返回 True。"""
        if self.is_task_running:
            QMessageBox.information(self, "任务执行中", "当前有定时任务正在执行，请等待完成后再操作。")
            return True
        if self.main_window and self.main_window.any_task_running(exclude=self):
            QMessageBox.information(
                self, "其他任务执行中", "当前有其他任务正在执行，请等待完成后再操作。"
            )
            return True
        return False

    # === 立即执行与到期检查 ===
    def run_task_now(self, task_id: int) -> None:
        if self._ensure_idle_for_action():
            return
        task = self.manager.find_task(task_id)
        if task is None:
            QMessageBox.warning(self, "提示", "任务不存在，可能已被删除。")
            self.refresh_tasks()
            return
        self._start_task(task, trigger="manual")

    @Slot()
    def check_due_tasks(self, manual: bool = False) -> None:
        if self.is_task_running:
            return
        if self.main_window and self.main_window.any_task_running(exclude=self):
            if manual:
                QMessageBox.information(
                    self, "其他任务执行中", "当前有其他任务正在执行，请等待完成后再检查到期任务。"
                )
            return
        due = self.manager.due_tasks()
        if not due:
            if manual:
                QMessageBox.information(self, "检查到期任务", "当前没有到期的定时任务。")
            return
        self._start_task(due[0], trigger="scheduled")

    def _start_task(self, task: dict, trigger: str) -> None:
        task_id = int(task["id"])
        task_name = str(task.get("name", ""))
        total = len(task.get("post_keys") or [])
        if total == 0:
            QMessageBox.warning(self, "提示", "该任务没有选择任何帖子。")
            return

        self.is_task_running = True
        self.current_task_id = task_id
        self.current_task_name = task_name
        self._current_trigger = trigger

        self.progress_frame.show()
        self.status_label.setText(f"开始执行「{task_name}」...")
        self.detail_label.setText("正在准备任务...")

        if trigger == "scheduled":
            logger.info(f"定时任务「{task_name}」到期，开始执行")
        else:
            logger.info(f"手动立即执行定时任务「{task_name}」")
        self.refresh_tasks()

        self.worker_thread = QThread(self)
        self.worker = TaskWorker(task)
        self.worker.moveToThread(self.worker_thread)
        self.worker_thread.started.connect(self.worker.run)
        self.worker.event_received.connect(self._on_worker_event)
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.error.connect(self._on_worker_error)
        self.worker.finished.connect(self.worker_thread.quit)
        self.worker.error.connect(self.worker_thread.quit)
        self.worker_thread.start()

    @Slot(dict)
    def _on_worker_event(self, event: dict) -> None:
        event_type = event.get("type")
        if event_type == "task_start":
            total = int(event.get("total", 0))
            self.status_label.setText(f"正在执行「{event.get('task_name', '')}」...")
            self.detail_label.setText(f"共 {total} 个帖子，已开始处理")
        elif event_type == "post_done":
            done = int(event.get("done", 0))
            total = int(event.get("total", 0))
            post_key = event.get("post_key", "")
            status = event.get("status", "")
            if status == "success":
                status_text = "成功"
            elif status == "no_update":
                status_text = "无更新"
            elif status == "error":
                status_text = f"失败：{event.get('error', '未知错误')}"
            else:
                status_text = str(status)
            self.status_label.setText(f"正在执行「{self.current_task_name}」...")
            self.detail_label.setText(f"[{done}/{total}] {post_key} · {status_text}")
            if status == "error":
                logger.warning(f"定时任务「{self.current_task_name}」处理 {post_key} 失败：{event.get('error', '')}")
            else:
                logger.info(f"定时任务「{self.current_task_name}」进度 {done}/{total}：{post_key} {status_text}")

    def _notify_task_result_enabled(self) -> bool:
        if not self.main_window:
            return False
        settings = getattr(self.main_window, "settings", None)
        if settings is None:
            return True
        if not bool(settings.get("notifications_enabled", True)):
            return False
        return bool(settings.get("notify_task_finished", True))

    def _cleanup_worker(self) -> None:
        if self.worker_thread is not None:
            if self.worker_thread.isRunning():
                self.worker_thread.quit()
                self.worker_thread.wait(3000)
            self.worker_thread.deleteLater()
            self.worker_thread = None
        if self.worker is not None:
            self.worker.deleteLater()
            self.worker = None

    @Slot(dict)
    def _on_worker_finished(self, result: dict) -> None:
        self._cleanup_worker()
        self.is_task_running = False
        self.current_task_id = None
        task_name = result.get("task_name") or self.current_task_name

        summary = (
            f"任务「{task_name}」执行完成：成功 {result.get('success', 0)}"
            f" · 无更新 {result.get('no_update', 0)}"
            f" · 失败 {result.get('failed', 0)}"
        )
        self.status_label.setText(summary)
        failed_items = [
            f"{item.get('post_key', '')}：{item.get('error', '')}"
            for item in result.get("items", [])
            if item.get("status") == "error"
        ]
        if failed_items:
            self.detail_label.setText("问题项：" + "；".join(failed_items[:3]))
        else:
            self.detail_label.setText("全部处理完成。")

        if result.get("success", 0) > 0 and self.main_window:
            self.main_window._refresh_manage_page()
        if (
            self._current_trigger == "scheduled"
            and self._notify_task_result_enabled()
        ):
            self.main_window.notify_tray(
                "定时任务执行完成",
                f"「{task_name}」：成功 {result.get('success', 0)}，"
                f"无更新 {result.get('no_update', 0)}，失败 {result.get('failed', 0)}",
            )

        self.current_task_name = ""
        self.refresh_tasks()
        QTimer.singleShot(800, self.check_due_tasks)

    @Slot(str)
    def _on_worker_error(self, error_msg: str) -> None:
        self._cleanup_worker()
        self.is_task_running = False
        self.current_task_id = None
        task_name = self.current_task_name
        self.status_label.setText(f"任务「{task_name}」执行失败")
        self.detail_label.setText(error_msg)
        logger.error(f"定时任务「{task_name}」执行失败：{error_msg}")
        if self._current_trigger == "manual":
            QMessageBox.critical(self, "执行失败", f"任务「{task_name}」执行失败：\n{error_msg}")
        elif self._notify_task_result_enabled():
            self.main_window.notify_tray("定时任务执行失败", f"「{task_name}」：{error_msg}")
        self.current_task_name = ""
        self.refresh_tasks()
        QTimer.singleShot(800, self.check_due_tasks)

    # === 说明与清理 ===
    def show_guide(self) -> None:
        QMessageBox.information(
            self,
            "定时任务使用说明",
            "<h3>如何设置定时任务</h3>"
            "<ol>"
            "<li>点击「新建任务」，填写容易辨认的任务名称。</li>"
            "<li>执行操作固定为 <b>增量更新</b>，只抓取新增楼层，不改动已有本地数据。</li>"
            "<li>设置执行周期：<b>按整时和半小时</b>、"
            "<b>按天</b>或<b>按周</b>的固定时间（24 小时制 HH:MM）。</li>"
            "<li>在帖子列表中勾选需要定时更新的帖子，可搜索或使用「全选可见」；选中行会高亮显示。</li>"
            "<li>保存后可在任务卡片上启用 / 暂停、编辑、删除或「立即执行」。</li>"
            "</ol>"
            "<p><b>运行说明：</b>当前版本在 TiebaShelf 运行时每 30 秒检查一次到期任务，"
            "最小化到系统托盘后仍会继续检查；按天/按周任务如果启动时发现已过计划时间，会补跑一次。"
            "程序完全退出后的定时执行将在后续接入系统计划任务后支持。</p>"
            "<p><b>结果查看：</b>任务卡片会显示上次执行时间与成功 / 无更新 / 失败数量；"
            "把鼠标停在上次执行结果上可以查看失败项详情。执行日志也会出现在右侧操作日志中。</p>",
        )

    def shutdown(self) -> None:
        if hasattr(self, "check_timer"):
            self.check_timer.stop()
        self._cleanup_worker()
