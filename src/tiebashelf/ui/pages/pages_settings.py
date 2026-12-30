"""
设置页面：窗口与托盘、软件更新与数据目录设置。
"""
from __future__ import annotations

import threading
from datetime import datetime

from PySide6.QtCore import QObject, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from tiebashelf.config import APP_VERSION, DATA_DIR
from tiebashelf.logger import logger
from tiebashelf.settings import SettingsManager
from tiebashelf.ui.pages.widgets.toggle_switch import ToggleSwitch
from tiebashelf.update_checker import (
    UpdateCheckError,
    fetch_latest_release,
    is_newer_version,
)

MAX_RELEASE_NOTES_LENGTH = 1500


class UpdateCheckBridge(QObject):
    """在后台线程请求更新信息，通过 Qt 信号回到主线程。"""

    succeeded = Signal(dict)
    failed = Signal(str)

    def check_async(self) -> None:
        thread = threading.Thread(
            target=self._run,
            name="TiebaShelfUpdateCheck",
            daemon=True,
        )
        thread.start()

    def _run(self) -> None:
        try:
            release = fetch_latest_release()
        except UpdateCheckError as e:
            self._emit_failed(str(e))
        except Exception as e:
            self._emit_failed(f"检查更新失败：{e}")
        else:
            self._emit_succeeded(release)

    def _emit_succeeded(self, release: dict) -> None:
        try:
            self.succeeded.emit(release)
        except RuntimeError:
            pass

    def _emit_failed(self, message: str) -> None:
        try:
            self.failed.emit(message)
        except RuntimeError:
            pass


class PageSettings(QWidget):
    """应用设置页，修改后立即保存并生效。"""

    def __init__(self, main_window=None, settings: SettingsManager | None = None):
        super().__init__()
        self.main_window = main_window
        self.settings = settings or getattr(main_window, "settings", None) or SettingsManager()
        self._update_checking = False
        self._manual_check = False
        self._closing = False
        self._latest_release: dict[str, str] | None = None

        self.update_bridge = UpdateCheckBridge(self)
        self.update_bridge.succeeded.connect(self._on_update_succeeded)
        self.update_bridge.failed.connect(self._on_update_failed)

        self.init_ui()
        self.refresh()

    # === UI ===
    def init_ui(self) -> None:
        self.setObjectName("pageSettings")
        self.setStyleSheet(
            """
            QWidget#pageSettings QScrollArea {
                background: transparent;
                border: none;
            }
            QWidget#settingsContent {
                background: transparent;
            }
            QFrame#settingsCard {
                background-color: #f5f7fa;
                border-radius: 8px;
            }
            QLabel#settingsSectionTitle {
                font-size: 13px;
                font-weight: bold;
                color: #2f3542;
            }
            QLabel#settingsItemTitle {
                font-size: 12px;
                font-weight: bold;
                color: #343a40;
            }
            QLabel#settingsItemDesc {
                font-size: 11px;
                color: #6b7280;
            }
            QLabel#settingsWarnLabel {
                font-size: 11px;
                color: #b35c00;
                background-color: #fff4e5;
                border-radius: 4px;
                padding: 6px 8px;
            }
            QLabel#settingsStatusLabel {
                font-size: 12px;
                color: #6b7280;
            }
            QLabel#settingsDataPath {
                font-size: 12px;
                color: #343a40;
                background-color: #e9ecef;
                border-radius: 4px;
                padding: 6px 8px;
            }
            QFrame#updateResultFrame {
                background-color: #e8f1fb;
                border-radius: 6px;
            }
            QLabel#updateResultLabel {
                font-size: 12px;
                color: #1a4a7a;
            }
            """
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        title_row = QHBoxLayout()
        title = QLabel("【设置】")
        title.setStyleSheet("font-weight: bold; font-size: 14px; color: #333333;")
        title_row.addWidget(title)
        title_row.addStretch()
        layout.addLayout(title_row)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        content.setObjectName("settingsContent")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 6, 0)
        content_layout.setSpacing(10)

        content_layout.addWidget(self._build_window_group())
        content_layout.addWidget(self._build_update_group())
        content_layout.addWidget(self._build_data_group())
        content_layout.addStretch()

        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

    def _create_card(self) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("settingsCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(10)
        return card, card_layout

    def _create_card_title(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("settingsSectionTitle")
        return label

    def _create_left_labels(self, title_text: str, desc_text: str = "") -> QVBoxLayout:
        box = QVBoxLayout()
        box.setSpacing(2)
        title = QLabel(title_text)
        title.setObjectName("settingsItemTitle")
        title.setWordWrap(True)
        box.addWidget(title)
        if desc_text:
            desc = QLabel(desc_text)
            desc.setObjectName("settingsItemDesc")
            desc.setWordWrap(True)
            box.addWidget(desc)
        return box

    def _build_window_group(self) -> QFrame:
        card, layout = self._create_card()
        layout.addWidget(self._create_card_title("窗口与托盘"))

        close_row = QHBoxLayout()
        close_row.setSpacing(12)
        close_row.addLayout(
            self._create_left_labels(
                "关闭窗口时",
                "点击主窗口关闭按钮时的处理方式；选择“每次询问”会弹出确认框。",
            ),
            1,
        )
        self.close_action_combo = QComboBox()
        self.close_action_combo.addItem("每次询问", "ask")
        self.close_action_combo.addItem("最小化到托盘", "minimize_to_tray")
        self.close_action_combo.addItem("直接退出", "quit")
        self.close_action_combo.setMinimumWidth(150)
        self.close_action_combo.currentIndexChanged.connect(self._on_close_action_changed)
        close_row.addWidget(self.close_action_combo, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(close_row)

        self.tray_note = QLabel(
            "当前系统托盘不可用，关闭窗口时会直接退出，此设置暂不生效。"
        )
        self.tray_note.setObjectName("settingsWarnLabel")
        self.tray_note.setWordWrap(True)
        layout.addWidget(self.tray_note)

        notify_row = QHBoxLayout()
        notify_row.setSpacing(12)
        notify_row.addLayout(
            self._create_left_labels(
                "定时任务完成或失败时显示系统通知",
                "仅针对到期自动执行的任务；手动执行结果仍按现有方式提示。",
            ),
            1,
        )
        self.notify_switch = ToggleSwitch()
        self.notify_switch.setToolTip("开关到期自动执行任务的系统通知")
        self.notify_switch.toggled.connect(self._on_notify_toggled)
        notify_row.addWidget(self.notify_switch, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(notify_row)
        return card

    def _build_update_group(self) -> QFrame:
        card, layout = self._create_card()
        layout.addWidget(self._create_card_title("软件更新"))

        version_row = QHBoxLayout()
        version_row.setSpacing(12)
        version_row.addLayout(
            self._create_left_labels(
                "当前版本",
                "更新检查只会提醒新版本并打开下载页面，不会自动下载或安装。",
            ),
            1,
        )
        self.current_version_label = QLabel(f"v{APP_VERSION}")
        self.current_version_label.setStyleSheet(
            "font-size: 13px; font-weight: bold; color: #1a4a7a;"
        )
        version_row.addWidget(self.current_version_label, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(version_row)

        auto_row = QHBoxLayout()
        auto_row.setSpacing(12)
        auto_row.addLayout(
            self._create_left_labels(
                "启动时自动检查更新",
                "每天最多检查一次；检查失败时不会打扰正常使用。",
            ),
            1,
        )
        self.check_update_switch = ToggleSwitch()
        self.check_update_switch.setToolTip("开关启动时自动检查更新")
        self.check_update_switch.toggled.connect(self._on_check_update_switch_toggled)
        auto_row.addWidget(self.check_update_switch, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(auto_row)

        manual_row = QHBoxLayout()
        manual_row.setSpacing(12)
        self.update_status_label = QLabel("尚未检查")
        self.update_status_label.setObjectName("settingsStatusLabel")
        self.update_status_label.setWordWrap(True)
        manual_row.addWidget(self.update_status_label, 1)
        self.check_update_btn = QPushButton("检查更新")
        self.check_update_btn.setFixedHeight(30)
        self.check_update_btn.setMinimumWidth(92)
        self.check_update_btn.clicked.connect(lambda: self.check_for_updates(manual=True))
        manual_row.addWidget(self.check_update_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(manual_row)

        self.update_result_frame = QFrame()
        self.update_result_frame.setObjectName("updateResultFrame")
        result_layout = QVBoxLayout(self.update_result_frame)
        result_layout.setContentsMargins(10, 8, 10, 8)
        result_layout.setSpacing(8)

        self.update_result_label = QLabel()
        self.update_result_label.setObjectName("updateResultLabel")
        self.update_result_label.setWordWrap(True)
        self.update_result_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.update_result_label.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )
        result_layout.addWidget(self.update_result_label)

        button_row = QHBoxLayout()
        button_row.addStretch()
        self.open_release_btn = QPushButton("打开下载页面")
        self.open_release_btn.setFixedHeight(30)
        self.open_release_btn.clicked.connect(self._open_release_page)
        button_row.addWidget(self.open_release_btn)
        result_layout.addLayout(button_row)

        self.update_result_frame.hide()
        layout.addWidget(self.update_result_frame)
        return card

    def _build_data_group(self) -> QFrame:
        card, layout = self._create_card()
        layout.addWidget(self._create_card_title("数据"))

        layout.addLayout(
            self._create_left_labels(
                "数据目录",
                "便携模式下的数据保存在程序所在目录（开发模式为项目根目录）的 data 文件夹。",
            )
        )
        self.data_path_label = QLabel(str(DATA_DIR))
        self.data_path_label.setObjectName("settingsDataPath")
        self.data_path_label.setWordWrap(True)
        self.data_path_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self.data_path_label)

        button_row = QHBoxLayout()
        button_row.addStretch()
        self.open_data_btn = QPushButton("打开数据目录")
        self.open_data_btn.setFixedHeight(30)
        self.open_data_btn.clicked.connect(self._open_data_dir)
        button_row.addWidget(self.open_data_btn)
        layout.addLayout(button_row)
        return card

    # === 设置同步 ===
    def refresh(self) -> None:
        """从 SettingsManager 重新读取并刷新控件显示。"""
        close_action = self.settings.get("close_action", "ask")
        index = self.close_action_combo.findData(close_action)
        if index < 0:
            index = self.close_action_combo.findData("ask")
        self.close_action_combo.blockSignals(True)
        self.close_action_combo.setCurrentIndex(index)
        self.close_action_combo.blockSignals(False)

        self.notify_switch.set_checked_silently(
            bool(self.settings.get("notify_task_finished", True))
        )
        self.check_update_switch.set_checked_silently(
            bool(self.settings.get("check_update_on_startup", True))
        )
        self.tray_note.setVisible(not QSystemTrayIcon.isSystemTrayAvailable())

    def _on_close_action_changed(self, index: int) -> None:
        if index < 0:
            return
        value = self.close_action_combo.itemData(index)
        if not value:
            return
        self._save_setting("close_action", value)

    def _on_notify_toggled(self, checked: bool) -> None:
        self._save_setting("notify_task_finished", bool(checked))

    def _on_check_update_switch_toggled(self, checked: bool) -> None:
        self._save_setting("check_update_on_startup", bool(checked))

    def _save_setting(self, key: str, value) -> None:
        try:
            self.settings.set(key, value)
        except Exception as e:
            logger.error(f"保存设置失败（{key}）: {e}")
            QMessageBox.warning(self, "保存设置失败", f"无法保存设置：\n{e}")
            self.refresh()

    # === 更新检查 ===
    def auto_check_update(self) -> None:
        """启动后的自动检查：受设置控制，且每天最多请求一次。"""
        if self._closing or not self.settings.get("check_update_on_startup", True):
            return
        if self._checked_today():
            return

        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            self.settings.set("last_update_check", stamp)
        except Exception as e:
            logger.warning(f"保存自动检查更新时间失败: {e}")
        self.check_for_updates(manual=False)

    def _checked_today(self) -> bool:
        raw = str(self.settings.get("last_update_check", "") or "")
        if not raw:
            return False
        try:
            last_dt = datetime.fromisoformat(raw)
        except ValueError:
            return False
        return last_dt.date() == datetime.now().date()

    def check_for_updates(self, manual: bool = True) -> None:
        if self._update_checking:
            if manual:
                QMessageBox.information(self, "检查更新", "正在检查更新，请稍候。")
            return
        self._update_checking = True
        self._manual_check = bool(manual)
        self.check_update_btn.setEnabled(False)
        self.check_update_btn.setText("检查中...")
        self.update_status_label.setText("正在检查更新...")
        if manual:
            logger.info("开始手动检查更新")
        else:
            logger.info("开始自动检查更新")
        self.update_bridge.check_async()

    def _finish_update_check(self) -> None:
        self._update_checking = False
        self._manual_check = False
        self.check_update_btn.setEnabled(True)
        self.check_update_btn.setText("检查更新")

    @Slot(dict)
    def _on_update_succeeded(self, release: dict) -> None:
        manual = self._manual_check
        self._finish_update_check()
        if self._closing:
            return

        version = str(release.get("version", "")).strip()
        if is_newer_version(version, APP_VERSION):
            self._latest_release = release
            self.update_status_label.setText(f"发现新版本 v{version}（当前 v{APP_VERSION}）")
            notes = str(release.get("notes", "") or "").strip() or "该版本没有提供更新说明。"
            if len(notes) > MAX_RELEASE_NOTES_LENGTH:
                notes = notes[:MAX_RELEASE_NOTES_LENGTH].rstrip() + "\n..."
            self.update_result_label.setText(f"新版本 v{version}\n\n{notes}")
            self.update_result_frame.show()
            logger.info(f"发现新版本 v{version}（当前 v{APP_VERSION}）")
        else:
            self._latest_release = None
            self.update_result_frame.hide()
            self.update_status_label.setText(f"当前已是最新版本（v{APP_VERSION}）")
            logger.info(f"检查更新完成：当前已是最新版本 v{APP_VERSION}")
            if manual:
                QMessageBox.information(
                    self,
                    "检查更新",
                    f"当前已是最新版本（v{APP_VERSION}）。",
                )

    @Slot(str)
    def _on_update_failed(self, message: str) -> None:
        manual = self._manual_check
        self._finish_update_check()
        if self._closing:
            return

        self._latest_release = None
        self.update_result_frame.hide()
        error_text = message or "未知错误"
        if manual:
            self.update_status_label.setText(f"检查更新失败：{error_text}")
            logger.warning(f"手动检查更新失败：{error_text}")
            QMessageBox.warning(self, "检查更新失败", f"无法获取更新信息：\n{error_text}")
        else:
            self.update_status_label.setText("自动检查更新失败，可稍后手动重试")
            logger.warning(f"自动检查更新失败：{error_text}")

    def _open_release_page(self) -> None:
        if not self._latest_release:
            return
        url = str(self._latest_release.get("url", "") or "")
        if not url:
            return
        QDesktopServices.openUrl(QUrl(url))

    def _open_data_dir(self) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning(f"创建数据目录失败: {e}")
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(DATA_DIR))):
            logger.warning(f"无法打开数据目录：{DATA_DIR}")
            QMessageBox.warning(self, "打开失败", f"无法打开数据目录：\n{DATA_DIR}")

    def shutdown(self) -> None:
        self._closing = True
