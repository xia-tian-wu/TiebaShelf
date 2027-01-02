import sys

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QColor, QIcon, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStatusBar,
    QSystemTrayIcon,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from tiebashelf.config import APP_VERSION, PACKAGE_DIR
from tiebashelf.instance_guard import acquire_instance_lock
from tiebashelf.logger import logger as global_logger
from tiebashelf.notification_identity import (
    APP_DISPLAY_NAME,
    register_windows_notification_identity,
)
from tiebashelf.settings import SettingsManager
from tiebashelf.ui.log_handler import add_ui_handler, remove_ui_handler
from tiebashelf.ui.pages.introduction_page import PageFuture
from tiebashelf.ui.pages.pages_crawl import PageCrawl
from tiebashelf.ui.pages.pages_import import PageImport
from tiebashelf.ui.pages.pages_manage import PageManage
from tiebashelf.ui.pages.pages_settings import PageSettings
from tiebashelf.ui.pages.pages_task import PageTask
from tiebashelf.ui.pages.widgets.markdown_viewer import cleanup_stale_temp_files
from tiebashelf.ui.pages.widgets.progress_manager import TaskProgressManager


class MainWindow(QMainWindow):
    PAGE_CRAWL = 0
    PAGE_MANAGE = 1
    PAGE_TASKS = 2
    PAGE_IMPORT = 3
    PAGE_SETTINGS = 4
    PAGE_ABOUT = 5

    def __init__(self, app_instance: QApplication, settings_manager: SettingsManager | None = None):
        super().__init__()
        cleanup_stale_temp_files()
        self.settings = settings_manager or SettingsManager()
        self._cleaned_up = False
        self.setWindowTitle(f"TiebaShelf v{APP_VERSION}")

        self.setMinimumSize(1000, 600)
        icon_path = PACKAGE_DIR / 'ui' / 'momo.ico'
        if icon_path.exists():
            self._app_icon = QIcon(str(icon_path))
            self.setWindowIcon(self._app_icon)
        else:
            self._app_icon = QIcon()
            global_logger.warning(f"图标文件不存在：{icon_path}，使用默认图标")

        palette = QPalette()
        palette.setColor(QPalette.ColorRole.Window, QColor("#E9ECEF"))
        palette.setColor(QPalette.ColorRole.WindowText, QColor("#343A40"))
        app_instance.setPalette(palette)

        # === 左侧：书签式导航 ===
        self.nav_list = QListWidget()
        self.nav_list.setObjectName("navigationList")
        self.nav_list.addItems(["爬取", "管理", "定时任务", "导入", "设置", "项目介绍"])
        self.nav_list.setFixedWidth(100)
        self.nav_list.currentRowChanged.connect(self.switch_page)

        # === 中间：功能页面堆栈 ===
        self.stacked_widget = QStackedWidget()
        self.global_status_label = QLabel("就绪")
        self.global_status_label.setStyleSheet("color: gray; font-size: 12px;")
        self.global_status_label.hide()

        self.global_progress_bar = QProgressBar()
        self.global_progress_bar.setRange(0, 100)
        self.global_progress_bar.setTextVisible(True)
        self.global_progress_bar.hide()
        self.global_progress_bar.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed
        )

        self.global_progress_mgr = TaskProgressManager(
            status_label=self.global_status_label,
            progress_bar=self.global_progress_bar
        )

        self.middle_container = QWidget()
        self.middle_layout = QVBoxLayout(self.middle_container)

        self.crawl_page = PageCrawl(main_window=self)
        self.manage_page = PageManage(main_window=self)
        self.task_page = PageTask(main_window=self)
        self.task_page.tasks_changed.connect(self.manage_page.refresh_schedule_marks)
        self.import_page = PageImport(main_window=self)
        self.settings_page = PageSettings(main_window=self, settings=self.settings)
        self.about_page = PageFuture()
        self.stacked_widget.addWidget(self.crawl_page)
        self.stacked_widget.addWidget(self.manage_page)
        self.stacked_widget.addWidget(self.task_page)
        self.stacked_widget.addWidget(self.import_page)
        self.stacked_widget.addWidget(self.settings_page)
        self.stacked_widget.addWidget(self.about_page)
        self.middle_layout.addWidget(self.stacked_widget)

        self.middle_layout.addWidget(self.global_status_label)
        self.middle_layout.addWidget(self.global_progress_bar)

        # === 右侧：日志区域 ===
        self.log_area = QTextEdit()
        self.log_area.setReadOnly(True)
        self.log_area.setFixedWidth(160)
        self.log_area.append("UI 加载完成，等待任务执行...")
        self.ui_log_handler = add_ui_handler(self.log_area)

        log_container = QWidget()
        log_container.setFixedWidth(160)
        log_layout = QVBoxLayout(log_container)
        log_layout.setSpacing(0)
        log_layout.setContentsMargins(0, 0, 0, 0)

        log_title = QLabel("操作日志")
        log_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        log_title.setFixedHeight(28)
        log_title.setStyleSheet("""
            background: #cce0ff;
            color: #1a4a7a;
            font-size: 13px;
            font-weight: bold;
            border-top-left-radius: 6px;
            border-top-right-radius: 6px;
            border-bottom: 1px solid #B2BBCC;
            padding: 0;
        """)
        log_layout.addWidget(log_title)

        log_layout.addWidget(self.log_area)

        clear_log_btn = QPushButton("清空日志")
        clear_log_btn.setObjectName("clearLogButton")
        clear_log_btn.setFixedHeight(30)
        clear_log_btn.setFixedWidth(155)
        clear_log_btn.setStyleSheet("margin-top: 4px;")
        clear_log_btn.clicked.connect(self.clear_log)
        log_layout.addWidget(clear_log_btn, alignment=Qt.AlignmentFlag.AlignRight)

        # === 整体水平布局 ===
        main_layout = QHBoxLayout()
        main_layout.addWidget(self.nav_list)
        main_layout.addWidget(self.middle_container)
        main_layout.addWidget(log_container)

        container = QWidget()
        container.setLayout(main_layout)
        self.setCentralWidget(container)

        self.setStatusBar(QStatusBar())

        # === 系统托盘 ===
        self.tray_icon: QSystemTrayIcon | None = None
        self.tray_menu: QMenu | None = None
        self._tray_hint_shown = False
        self._really_quit = False
        self._init_tray()

        self.nav_list.setCurrentRow(self.PAGE_CRAWL)
        global_logger.info("主窗口初始化完成")
        QTimer.singleShot(1500, self.settings_page.auto_check_update)

    def _init_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            global_logger.info("系统托盘不可用，关闭窗口将直接退出程序")
            return

        tray = QSystemTrayIcon(self._app_icon, self)
        tray.setToolTip("TiebaShelf")

        menu = QMenu(self)
        show_action = QAction("显示主窗口", self)
        show_action.triggered.connect(self.show_normal)
        menu.addAction(show_action)

        tasks_action = QAction("打开定时任务", self)
        tasks_action.triggered.connect(self.open_task_page)
        menu.addAction(tasks_action)

        check_action = QAction("检查到期任务", self)
        check_action.triggered.connect(self._tray_check_due)
        menu.addAction(check_action)

        settings_action = QAction("设置...", self)
        settings_action.triggered.connect(self.open_settings_page)
        menu.addAction(settings_action)

        menu.addSeparator()
        quit_action = QAction("退出", self)
        quit_action.triggered.connect(self.request_quit)
        menu.addAction(quit_action)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self.tray_icon = tray
        self.tray_menu = menu

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_normal()

    def _tray_check_due(self) -> None:
        self.task_page.check_due_tasks(manual=False)

    def show_normal(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def open_task_page(self) -> None:
        self.show_normal()
        self.nav_list.setCurrentRow(self.PAGE_TASKS)

    def open_settings_page(self) -> None:
        self.show_normal()
        self.nav_list.setCurrentRow(self.PAGE_SETTINGS)
        self.settings_page.refresh()

    def notify_tray(self, title: str, message: str) -> None:
        if not bool(self.settings.get("notifications_enabled", True)):
            return
        if self.tray_icon is not None:
            self.tray_icon.showMessage(
                title,
                message,
                QSystemTrayIcon.MessageIcon.Information,
                4000,
            )

    def any_task_running(self, exclude=None) -> bool:
        for page in (self.crawl_page, self.manage_page, self.task_page):
            if page is None or page is exclude:
                continue
            if getattr(page, "is_task_running", False):
                return True
        return False

    def _show_task_running_message(self) -> None:
        QMessageBox.information(
            self,
            "任务执行中",
            "当前有任务正在执行，请等待完成后再退出程序。",
        )

    def _minimize_to_tray(self) -> None:
        self.hide()
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            self.notify_tray(
                "TiebaShelf 已最小化到托盘",
                "定时任务在程序运行期间会继续检查。右键托盘图标可退出程序。",
            )

    def _ask_close_action(self, task_running: bool) -> str | None:
        box = QMessageBox(self)
        box.setWindowTitle("关闭 TiebaShelf")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText("关闭窗口时要如何处理？")
        if task_running:
            box.setInformativeText(
                "当前有任务正在执行，暂时不能退出；可以先最小化到托盘，任务会在后台继续运行。"
            )
        else:
            box.setInformativeText(
                "选择“最小化到托盘”后程序会继续在后台运行，定时任务仍会按计划检查。"
            )

        minimize_btn = box.addButton("最小化到托盘", QMessageBox.ButtonRole.AcceptRole)
        quit_btn = box.addButton("直接退出", QMessageBox.ButtonRole.DestructiveRole)
        cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        if task_running:
            quit_btn.setEnabled(False)
        box.setDefaultButton(cancel_btn)
        box.setEscapeButton(cancel_btn)

        remember = QCheckBox("记住我的选择（可在「设置」中修改）")
        remember.setStyleSheet(
            "QCheckBox { color: #343a40; spacing: 8px; }"
            "QCheckBox::indicator { width: 17px; height: 17px; }"
        )
        box.setCheckBox(remember)

        box.exec()
        clicked = box.clickedButton()
        if clicked is minimize_btn:
            selected = "minimize_to_tray"
        elif clicked is quit_btn and quit_btn.isEnabled():
            selected = "quit"
        else:
            return None

        if remember.isChecked():
            try:
                self.settings.set("close_action", selected)
            except Exception as e:
                global_logger.warning(f"保存关闭行为设置失败: {e}")
        return selected

    def _cleanup_before_exit(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True

        remove_ui_handler(self.ui_log_handler)

        if hasattr(self, "settings_page"):
            self.settings_page.shutdown()

        if hasattr(self, "task_page"):
            self.task_page.shutdown()

        # 关闭Markdown阅读器窗口
        manage_page = self.manage_page
        if hasattr(manage_page, 'viewer_window') and manage_page.viewer_window:
            manage_page.viewer_window.close()

        # 关闭所有打开的JSON编辑器
        if hasattr(manage_page, 'items'):
            for item in manage_page.items.values():
                editor = getattr(item, '_json_editor', None)
                if editor is not None:
                    editor.close()

        if self.tray_icon is not None:
            self.tray_icon.hide()

        cleanup_stale_temp_files()

    def request_quit(self) -> None:
        if self.any_task_running():
            self.show_normal()
            self._show_task_running_message()
            return
        self._really_quit = True
        self.close()
        self._cleanup_before_exit()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def switch_page(self, index):
        self.stacked_widget.setCurrentIndex(index)
        if index == self.PAGE_SETTINGS and hasattr(self, "settings_page"):
            self.settings_page.refresh()

    def _refresh_manage_page(self):
        manage_page = self.manage_page
        if manage_page:
            manage_page.load_posts()

    def closeEvent(self, event):
        if self._really_quit:
            self._cleanup_before_exit()
            super().closeEvent(event)
            return

        if self.tray_icon is None:
            if self.any_task_running():
                event.ignore()
                self.show_normal()
                self._show_task_running_message()
                return
            self._really_quit = True
            self._cleanup_before_exit()
            super().closeEvent(event)
            return

        action = self.settings.get("close_action", "ask")
        if action not in ("ask", "minimize_to_tray", "quit"):
            action = "ask"

        if action == "ask":
            action = self._ask_close_action(task_running=self.any_task_running())

        if action == "minimize_to_tray":
            event.ignore()
            self._minimize_to_tray()
            return

        if action == "quit":
            if self.any_task_running():
                event.ignore()
                self.show_normal()
                self._show_task_running_message()
                return
            self._really_quit = True
            self._cleanup_before_exit()
            super().closeEvent(event)
            app = QApplication.instance()
            if app is not None:
                app.quit()
            return

        event.ignore()

    def clear_log(self):
        self.log_area.clear()
        self.log_area.append("日志已清空，等待新任务执行...")
        global_logger.info("日志面板已清空")


# === 启动应用 ===

def main():
    register_windows_notification_identity()
    instance_lock = acquire_instance_lock()
    if instance_lock is None:
        QMessageBox.critical(
            None,
            "程序已在运行",
            "“贴吧书库”已有实例正在运行，或命令行任务正在执行。\n\n"
            "请切换到已打开的窗口，或等待命令行任务结束后再启动。"
        )
        sys.exit(1)

    try:
        app = QApplication(sys.argv)
        app.setApplicationName(APP_DISPLAY_NAME)
        app.setApplicationDisplayName(APP_DISPLAY_NAME)
        app.setOrganizationName("XiaTianWu")
        if QSystemTrayIcon.isSystemTrayAvailable():
            app.setQuitOnLastWindowClosed(False)
        window = MainWindow(app)
        window.resize(1000, 600)
        window.show()
        style_path = PACKAGE_DIR / "ui" / "style.css"
        try:
            with open(style_path, "r", encoding="utf-8") as f:
                app.setStyleSheet(f.read())
        except FileNotFoundError:
            global_logger.warning(f"样式文件不存在：{style_path}，使用默认样式")
        exit_code = app.exec()
    finally:
        instance_lock.release()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
