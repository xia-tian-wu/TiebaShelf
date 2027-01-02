import os
import webbrowser
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtGui import QAction, QGuiApplication, QMouseEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from tiebashelf.config import MARKDOWN_DIR
from tiebashelf.exporter import export_posts
from tiebashelf.logger import logger
from tiebashelf.spider.index_manage import IndexManager
from tiebashelf.spider.utils import json_to_md_path
from tiebashelf.task_manager import TaskManager
from tiebashelf.ui.pages.markdown_viewer_page import MarkdownViewerWindow
from tiebashelf.ui.pages.widgets.async_worker import AsyncWorker
from tiebashelf.ui.pages.widgets.tag_chip_button import TagChipButton
from tiebashelf.ui.pages.widgets.toggle_switch import ToggleSwitch


class ManageItemWidget(QWidget):
    """单个帖子的管理项（含按钮、标签、置顶）"""
    update_requested = Signal(str)      # post_key
    recrawl_requested = Signal(str)
    delete_requested = Signal(str)
    selection_changed = Signal(str, bool)  # 用于批量模式
    open_in_viewer_requested = Signal(str, str)  # file_path, display_name
    manage_tags_requested = Signal(str)
    toggle_pin_requested = Signal(str)
    add_to_schedule_requested = Signal(str)
    pdf_export_requested = Signal(str)

    def __init__(self, post_key: str, display_name: str, url: str, file_path: str,
                 tags: list[str] | None = None, pinned: bool = False, parent=None):
        super().__init__(parent)
        self.post_key = post_key
        self.display_name = display_name
        self.url = url
        self.file_path = file_path
        self.tags = tags or []
        self.pinned = pinned
        self.is_batch_mode = False
        self.is_scheduled = False
        self.checkbox = None
        self.update_btn = None
        self.recrawl_btn = None
        self.delete_btn = None
        self.tag_chips = []
        self.init_ui()
        self.set_batch_mode(False)
        self.refresh_pin_icon()
        self.refresh_tags_row()

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(0)

        # 展示名
        self.row1_layout = QHBoxLayout()
        self.row1_layout.setSpacing(4)

        self.name_label = QLabel(self.display_name)
        self.name_label.setStyleSheet("font-size: 13px;")
        self.name_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.row1_layout.addWidget(self.name_label)

        # 已加入定时任务的标记
        self.schedule_badge = QLabel("定时")
        self.schedule_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.schedule_badge.setStyleSheet(
            "background: #cce0ff; color: #1a4a7a; font-size: 11px; font-weight: bold; "
            "border-radius: 8px; padding: 1px 6px;"
        )
        self.schedule_badge.setToolTip("该帖子已包含在定时任务中")
        self.schedule_badge.hide()
        self.row1_layout.addWidget(self.schedule_badge)

        # 宽度占位，避免批量模式下刷新坍缩
        self._h_keeper = QWidget()
        self._h_keeper.setFixedSize(0, 28)
        self.row1_layout.addWidget(self._h_keeper)

        # 标签容器
        self.tag_container = QWidget()
        self.tag_container.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        tag_layout = QHBoxLayout(self.tag_container)
        tag_layout.setContentsMargins(0, 0, 0, 0)
        tag_layout.setSpacing(3)
        self.tag_layout = tag_layout
        self.row1_layout.addWidget(self.tag_container)

        self.row1_layout.addStretch()

        self.button_container = QWidget()
        button_layout = QHBoxLayout(self.button_container)
        button_layout.setSpacing(4)
        button_layout.setContentsMargins(0, 0, 0, 0)

        self.update_btn = QPushButton("增量")
        self.recrawl_btn = QPushButton("重爬")
        self.delete_btn = QPushButton("删除")

        for btn in [self.update_btn, self.recrawl_btn, self.delete_btn]:
            btn.setFixedSize(50, 28)

        # 按钮点击事件
        self.update_btn.clicked.connect(lambda: self.update_requested.emit(self.post_key))
        self.recrawl_btn.clicked.connect(lambda: self.recrawl_requested.emit(self.post_key))
        self.delete_btn.clicked.connect(lambda: self.delete_requested.emit(self.post_key))

        button_layout.addWidget(self.update_btn)
        button_layout.addWidget(self.recrawl_btn)
        button_layout.addWidget(self.delete_btn)

        self.row1_layout.addWidget(self.button_container)
        layout.addLayout(self.row1_layout)

    def refresh_pin_icon(self):
        """更新置顶图标（用 emoji 前缀替代独立控件，避免布局偏移）"""
        self.name_label.setText(
            f"📌 {self.display_name}" if self.pinned else self.display_name
        )

    def set_scheduled(self, scheduled: bool):
        """显示/隐藏“已加入定时任务”标记"""
        self.is_scheduled = bool(scheduled)
        self.schedule_badge.setVisible(self.is_scheduled)

    def refresh_tags_row(self):
        """根据 self.tags 重建 tag chips（50×28 薄荷绿胶囊）"""
        for chip in self.tag_chips:
            self.tag_layout.removeWidget(chip)
            chip.deleteLater()
        self.tag_chips.clear()

        if not self.tags:
            return

        for tag in self.tags:
            chip = QLabel(tag[:4])
            chip.setFixedSize(50, 28)
            chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
            chip.setStyleSheet(
                "background: #73d9d7; color: #fff; font-size: 11px; font-weight: bold; "
                "border: 1px solid white; border-radius: 14px;"
            )
            self.tag_layout.addWidget(chip)
            self.tag_chips.append(chip)

    def mousePressEvent(self, event: QMouseEvent):
        """处理鼠标点击事件"""
        if event.button() == Qt.MouseButton.LeftButton:
            # 批量模式下禁用左键打开浏览
            if not self.is_batch_mode:
                self.open_in_viewer_requested.emit(self.file_path, self.display_name)
        super().mousePressEvent(event)

    def contextMenuEvent(self, event):
        # 创建菜单
        menu = QMenu(self)
        menu.setObjectName('postMenu')
        
        # 置顶/取消置顶
        if self.pinned:
            pin_action = QAction("取消置顶", self)
        else:
            pin_action = QAction("置顶帖子", self)
        pin_action.triggered.connect(lambda: self.toggle_pin_requested.emit(self.post_key))
        menu.addAction(pin_action)
        
        # 管理标签
        tag_action = QAction("管理标签", self)
        tag_action.triggered.connect(self.open_tag_editor)
        menu.addAction(tag_action)

        # 加入定时任务
        schedule_action = QAction("加入定时任务", self)
        schedule_action.triggered.connect(
            lambda: self.add_to_schedule_requested.emit(self.post_key)
        )
        menu.addAction(schedule_action)

        menu.addSeparator()

        # “打开本地文件”
        open_file_action = QAction("在默认阅读器中打开Markdown", self)
        open_file_action.triggered.connect(self.open_markdown)
        menu.addAction(open_file_action)

        # 编辑帖子内容
        edit_action = QAction("编辑帖子内容", self)
        edit_action.triggered.connect(self.open_json_editor)
        menu.addAction(edit_action)

        # 打开所在文件夹
        open_folder_action = QAction("浏览本地MD资源文件夹", self)
        open_folder_action.triggered.connect(self.open_md_folder)
        menu.addAction(open_folder_action)

        # 导出帖子
        export_action = QAction("导出帖子", self)
        export_action.triggered.connect(self.export_post)
        menu.addAction(export_action)

        # 转换为 PDF
        pdf_action = QAction("转换为 PDF", self)
        pdf_action.triggered.connect(
            lambda: self.pdf_export_requested.emit(self.post_key)
        )
        menu.addAction(pdf_action)

        menu.addSeparator()
        
        # 复制链接
        copy_action = QAction("复制帖子链接", self)
        copy_action.triggered.connect(self.copy_url)
        menu.addAction(copy_action)

        # 使用浏览器打开
        open_browser_action = QAction("使用浏览器打开原始链接", self)
        open_browser_action.triggered.connect(self.open_url_in_browser)
        menu.addAction(open_browser_action)

        # 使用浏览器打开本地帖子内容
        open_html_action = QAction("使用浏览器阅读本地帖子", self)
        open_html_action.triggered.connect(self.open_html_in_browser)
        menu.addAction(open_html_action)
        
        # 在鼠标点击位置显示菜单
        menu.exec(event.globalPos())
    
    def copy_url(self):
        """将链接复制到剪贴板"""
        clipboard = QGuiApplication.clipboard()
        clipboard.setText(self.url)
        logger.info(f"已复制链接: {self.url}")
    
    def open_url_in_browser(self):
        """使用默认浏览器打开链接"""
        try:
            if not self.url:
                QMessageBox.warning(self, "警告", "URL为空，无法打开")
                return
            
            # 检查URL格式，如果不是以http或https开头，则添加https://
            url = self.url.strip()
            if not url.startswith(('http://', 'https://')):
                url = 'https://' + url
            
            # 使用webbrowser打开URL
            webbrowser.open(url)
            logger.info(f"正在使用浏览器打开链接: {url}")
            
        except Exception as e:
            logger.error(f"打开链接失败: {str(e)}")
            QMessageBox.critical(self, "错误", f"无法打开链接:\n{str(e)}")

    def open_html_in_browser(self):
        """在默认浏览器中打开渲染后的 HTML 页面"""
        md_file, _ = self.get_md_path()
        if not md_file.exists():
            QMessageBox.warning(self, "提示", f"找不到 Markdown 文件：\n{md_file}")
            return

        from tiebashelf.ui.pages.widgets.markdown_viewer import render_markdown_to_temp_html
        temp_path = render_markdown_to_temp_html(md_file)
        os.startfile(temp_path)

    def get_md_path(self) -> tuple[Path, Path]:
        md_file = json_to_md_path(self.file_path)
        folder_path = md_file.parent
        return md_file, folder_path
    
    def open_markdown(self):
        """使用系统默认程序打开 MD 文件"""
        md_file, _ = self.get_md_path()
        if md_file.exists():
            os.startfile(md_file)  # Windows 专用，会调用默认程序（如 VSCode）
        else:
            QMessageBox.warning(self, "提示", f"找不到本地文件：\n{md_file}")
    
    def open_md_folder(self):
        """打开MD文件所在的文件夹"""
        _, folder_path = self.get_md_path()
        if folder_path.exists():
            os.startfile(folder_path)
        else:
            QMessageBox.warning(self, "提示", "Markdown 目录不存在，已尝试重新打开")
            os.startfile(MARKDOWN_DIR)  # 打开默认 Markdown 目录

    def export_post(self):
        """导出当前帖子"""
        folder = QFileDialog.getExistingDirectory(self, "选择导出保存位置")
        if not folder:
            return
        result = export_posts([self.post_key], folder, IndexManager())
        if result:
            QMessageBox.information(self, "导出成功", f"帖子已导出到：\n{result}")
        else:
            QMessageBox.warning(self, "导出失败", "导出过程中出现错误，请查看日志")

    def open_json_editor(self):
        """打开JSON编辑器"""
        from tiebashelf.config import POSTS_DIR
        from tiebashelf.ui.pages.widgets.json_editor import JsonEditorWindow
        json_path = Path(self.file_path) if Path(self.file_path).is_absolute() else POSTS_DIR / Path(self.file_path).name
        if not json_path.exists():
            QMessageBox.warning(self, "提示", f"找不到帖子JSON文件:\n{json_path}")
            return

        # 如果编辑器已打开，激活它
        editor_ref = getattr(self, '_json_editor', None)
        if editor_ref is not None:
            if editor_ref.isVisible():
                editor_ref.activateWindow()
                editor_ref.raise_()
                return
            self._json_editor = None

        editor = JsonEditorWindow(str(json_path), self.display_name)
        editor.destroyed.connect(lambda: self._clear_json_editor(editor))
        self._json_editor = editor
        editor.show()

    def _clear_json_editor(self, editor):
        if getattr(self, '_json_editor', None) is editor:
            self._json_editor = None

    def set_batch_mode(self, enabled: bool):
        """操作按钮组（button_container：增量/重爬/删除），普通模式时显示在右侧，批量模式时隐藏，显示复选框"""
        self.is_batch_mode = enabled
        if enabled:
            if not self.checkbox:
                self.checkbox = QCheckBox()
                self.checkbox.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
                self.checkbox.toggled.connect(
                    lambda checked: self.selection_changed.emit(self.post_key, checked)
                )
                self.row1_layout.insertWidget(0, self.checkbox)
                self.row1_layout.insertSpacing(1, 8)
            self.checkbox.show()
            self.button_container.hide()
        else:
            if self.checkbox:
                self.checkbox.hide()
            self.button_container.show()

    def set_buttons_enabled(self, enabled: bool):
        """禁用/启用单个帖子的按钮"""
        if self.update_btn:
            self.update_btn.setEnabled(enabled)
        if self.recrawl_btn:
            self.recrawl_btn.setEnabled(enabled)
        if self.delete_btn:
            self.delete_btn.setEnabled(enabled)

    def set_tags_data(self, tags: list[str]):
        self.tags = tags
        self.refresh_tags_row()

    def handle_pin(self, pinned: bool):
        self.pinned = pinned
        self.refresh_pin_icon()

    def open_tag_editor(self):
        self.manage_tags_requested.emit(self.post_key)

class TagEditDialog(QDialog):
    """标签编辑弹窗"""
    def __init__(self, post_key: str, display_name: str, current_tags: list[str],
                 prefer_labels: list[str] | None = None, parent=None):
        super().__init__(parent)
        self.post_key = post_key
        self.display_name = display_name
        self.current_tags = list(current_tags)
        self.prefer_labels = list(prefer_labels) if prefer_labels else []
        self.tag_chips = []

        self.setWindowTitle(f"管理标签 ➤ {display_name}")
        self.setMinimumWidth(500)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setSpacing(6)

        # === 帖子标签 ===
        layout.addWidget(QLabel("帖子标签（最多4个字符，上限3个）："))
        self.tag_container = QWidget()
        self.tag_layout = QHBoxLayout(self.tag_container)
        self.tag_layout.setContentsMargins(0, 0, 0, 0)
        self.tag_layout.setSpacing(4)
        self._rebuild_tag_chips()
        layout.addWidget(self.tag_container)

        # 添加帖子标签
        add_row = QHBoxLayout()
        self.tag_input = QLineEdit()
        self.tag_input.setPlaceholderText("输入新标签...")
        self.tag_input.returnPressed.connect(self._add_tag)
        self.add_btn = QPushButton("添加")
        self.add_btn.setFixedWidth(50)
        self.add_btn.clicked.connect(self._add_tag)
        add_row.addWidget(self.tag_input)
        add_row.addWidget(self.add_btn)
        layout.addLayout(add_row)

        # === 偏好标签（独立于帖子标签）===
        layout.addSpacing(10)
        layout.addWidget(QLabel("偏好标签（点击左侧复制到帖子标签，上限6个）："))
        self.prefer_container = QWidget()
        self.prefer_layout = QHBoxLayout(self.prefer_container)
        self.prefer_layout.setContentsMargins(0, 0, 0, 0)
        self.prefer_layout.setSpacing(4)
        self._rebuild_prefer_chips()
        layout.addWidget(self.prefer_container)

        # 添加偏好标签
        prefer_add_row = QHBoxLayout()
        self.prefer_input = QLineEdit()
        self.prefer_input.setPlaceholderText("输入偏好标签...")
        self.prefer_input.returnPressed.connect(self._add_prefer)
        self.prefer_add_btn = QPushButton("添加")
        self.prefer_add_btn.setFixedWidth(50)
        self.prefer_add_btn.clicked.connect(self._add_prefer)
        prefer_add_row.addWidget(self.prefer_input)
        prefer_add_row.addWidget(self.prefer_add_btn)
        layout.addLayout(prefer_add_row)

        # === 按钮 ===
        layout.addSpacing(12)
        btn_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btn_box.accepted.connect(self.accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

    # === 帖子标签 chips ===

    def _rebuild_tag_chips(self):
        while self.tag_layout.count():
            item = self.tag_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
            del item
        self.tag_chips.clear()
        self._update_input_placeholder()

        if not self.current_tags:
            self.tag_layout.addWidget(QLabel("（无标签）"))
            return

        for tag in self.current_tags:
            chip = TagChipButton(tag)
            chip.clicked.connect(lambda t=tag: self._copy_tag(t))
            chip.delete_clicked.connect(lambda t=tag: self._remove_tag(t))
            self.tag_layout.addWidget(chip)
            self.tag_chips.append(chip)

        self.tag_layout.addStretch()

    def _copy_tag(self, tag: str):
        if tag not in self.current_tags:
            if len(self.current_tags) >= 3:
                QMessageBox.warning(self, "提示", "帖子标签最多 3 个")
                return
            self.current_tags.append(tag)
            self._rebuild_tag_chips()

    def _add_tag(self):
        new_tag = self.tag_input.text().strip()
        if not new_tag:
            return
        if len(new_tag) > 4:
            QMessageBox.warning(self, "提示", "标签最多 4 个字符")
            self.tag_input.clear()
            return
        if len(self.current_tags) >= 3:
            QMessageBox.warning(self, "提示", "帖子标签最多 3 个")
            self.tag_input.clear()
            return
        if new_tag not in self.current_tags:
            self.current_tags.append(new_tag)
            self._rebuild_tag_chips()
        self.tag_input.clear()

    def _remove_tag(self, tag: str):
        if tag in self.current_tags:
            self.current_tags.remove(tag)
            self._rebuild_tag_chips()

    # === 偏好标签 chips ===

    def _rebuild_prefer_chips(self):
        while self.prefer_layout.count():
            item = self.prefer_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
            del item
        self._update_input_placeholder()

        if not self.prefer_labels:
            self.prefer_layout.addWidget(QLabel("（无）"))
            return

        for tag in self.prefer_labels:
            chip = TagChipButton(tag)
            chip.clicked.connect(lambda t=tag: self._copy_prefer_to_post(t))
            chip.delete_clicked.connect(lambda t=tag: self._remove_prefer(t))
            self.prefer_layout.addWidget(chip)

        self.prefer_layout.addStretch()

    def _copy_prefer_to_post(self, tag: str):
        """偏好标签 → 复制到帖子标签（去重，最多3个，≤4字符）"""
        if len(self.current_tags) >= 3:
            QMessageBox.warning(self, "提示", "帖子标签最多 3 个")
            return
        if tag not in self.current_tags:
            self.current_tags.append(tag)
            self._rebuild_tag_chips()

    def _add_prefer(self):
        new_tag = self.prefer_input.text().strip()
        if not new_tag:
            return
        if len(new_tag) > 4:
            QMessageBox.warning(self, "提示", "标签最多 4 个字符")
            self.prefer_input.clear()
            return
        if len(self.prefer_labels) >= 6:
            QMessageBox.warning(self, "提示", "偏好标签最多 6 个")
            self.prefer_input.clear()
            return
        if new_tag not in self.prefer_labels:
            self.prefer_labels.append(new_tag)
            self._rebuild_prefer_chips()
        self.prefer_input.clear()

    def _remove_prefer(self, tag: str):
        if tag in self.prefer_labels:
            self.prefer_labels.remove(tag)
            self._rebuild_prefer_chips()

    def _update_input_placeholder(self):
        """满上限时输入框变提示语（init 中输入框可能尚未创建）"""
        if not hasattr(self, 'tag_input') or not hasattr(self, 'prefer_input'):
            return
        if len(self.current_tags) >= 3:
            self.tag_input.setPlaceholderText("帖子标签已达上限（3个）")
            self.add_btn.setEnabled(False)
        else:
            self.tag_input.setPlaceholderText("输入新标签...")
            self.add_btn.setEnabled(True)

        if len(self.prefer_labels) >= 6:
            self.prefer_input.setPlaceholderText("偏好标签已达上限（6个）")
            self.prefer_add_btn.setEnabled(False)
        else:
            self.prefer_input.setPlaceholderText("输入偏好标签...")
            self.prefer_add_btn.setEnabled(True)

    def get_results(self) -> tuple[list[str], list[str]]:
        return list(self.current_tags), list(self.prefer_labels)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            focus = QApplication.focusWidget()
            if focus is self.tag_input:
                self._add_tag()
                return
            if focus is self.prefer_input:
                self._add_prefer()
                return
        super().keyPressEvent(event)


class PageManage(QWidget):
    def __init__(self, main_window=None):
        super().__init__()
        self.main_window = main_window
        self.worker_thread = None      # 统一管理工作线程，避免多线程混乱
        self.worker = None             # 统一管理工作实例
        self.items = {}  # post_key -> ManageItemWidget
        self.selected_keys = set()  # 初始化为set
        self.batch_mode = False
        self.index_manager = IndexManager()
        self.progress_mgr = main_window.global_progress_mgr if main_window else None
        self.is_task_running = False  # 全局任务锁
        self.viewer_window = None  # Markdown 阅读器窗口实例
        self._pdf_job = None

        self.init_ui()
        # 初始化时加载帖子列表
        self.load_posts()

    def init_ui(self):
        layout = QVBoxLayout()

        # 顶部：标题
        top_layout = QHBoxLayout()
        title = QLabel("【管理功能区】")
        title.setStyleSheet("font-weight: bold; font-size: 14px;color: #333333;")
        top_layout.addWidget(title)
        layout.addLayout(top_layout)

        # 功能行：刷新按钮，输入选择框，批量模式开关
        function_layout = QHBoxLayout()

        # 刷新按钮
        self.refresh_btn = QPushButton("刷新列表")
        self.refresh_btn.setFixedSize(80, 30)
        self.refresh_btn.clicked.connect(self.load_posts)
        
        # === 一体化搜索框：下拉框 + 输入框 ===
        self.search_widget = QWidget()
        self.search_widget.setMaximumWidth(2000)  # 最大宽度确保填充
        self.search_widget.setObjectName("searchWidget")
        
        search_layout = QHBoxLayout(self.search_widget)
        search_layout.setContentsMargins(0, 0, 0, 0)
        search_layout.setSpacing(0)  # 设置间距为0，让下拉框和输入框连在一起

        # 下拉框
        self.type_filter_combo = QComboBox()
        self.type_filter_combo.setToolTip("点击选择帖子类型过滤")
        self.type_filter_combo.addItems(["  全部", "  完整版", "  只看楼主", "  标签搜索"])
        self.type_filter_combo.setFixedWidth(80)
        self.type_filter_combo.setFixedHeight(29)
        self.type_filter_combo.setObjectName("typeFilterCombo")
        self.type_filter_combo.currentTextChanged.connect(self.apply_filters)

        # 搜索输入框
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("搜索帖子...")
        self.search_input.setObjectName("searchInput")
        self.search_input.textChanged.connect(self.apply_filters)

        search_layout.addWidget(self.type_filter_combo)
        search_layout.addWidget(self.search_input)

        # 批量模式标签和开关
        self.mode_label = QLabel('批量模式')
        self.mode_label.setStyleSheet("""
            QLabel {
                font-size: 13px;
                color: #333333;
            }
        """)

        # 批量模式开关
        self.batch_toggle_switch = ToggleSwitch()
        self.batch_toggle_switch.toggled.connect(lambda state: self.toggle_batch_mode(state))

        # 创建一个容器来包装标签和开关，减少间距
        mode_container = QWidget()
        mode_container.setFixedSize(100, 30)
        mode_layout = QHBoxLayout(mode_container)
        mode_layout.setContentsMargins(0, 0, 0, 0)  # 清除边距
        mode_layout.addWidget(self.mode_label)
        mode_layout.addWidget(self.batch_toggle_switch)

        function_layout.addWidget(self.refresh_btn)     # 刷新按钮左对齐                
        function_layout.addWidget(self.search_widget)
        function_layout.addWidget(mode_container)       # 批量模式容器右对齐

        layout.addLayout(function_layout)

        # 中部：帖子列表
        self.list_widget = QListWidget()
        self.list_widget.setObjectName('postsList')
        self.list_widget.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        layout.addWidget(self.list_widget)

        # 底部：批量操作按钮（初始隐藏）
        self.batch_button_bar = QWidget()
        batch_btn_layout = QHBoxLayout(self.batch_button_bar)
        
        self.batch_update_btn = QPushButton("批量增量更新")
        self.batch_pdf_btn = QPushButton("批量转换为 PDF")
        self.batch_delete_btn = QPushButton("批量删除")
        self.batch_export_btn = QPushButton("批量导出")
        self.batch_schedule_btn = QPushButton("批量加入定时")

        # 批量操作按钮事件
        self.batch_update_btn.clicked.connect(self.batch_update)
        self.batch_pdf_btn.clicked.connect(self.batch_pdf)
        self.batch_delete_btn.clicked.connect(self.batch_delete)
        self.batch_export_btn.clicked.connect(self.batch_export)
        self.batch_schedule_btn.clicked.connect(self.batch_add_schedule)

        for btn in [
            self.batch_update_btn,
            self.batch_pdf_btn,
            self.batch_export_btn,
            self.batch_schedule_btn,
            self.batch_delete_btn,
        ]:
            batch_btn_layout.addWidget(btn)

        self.batch_button_bar.hide()
        layout.addWidget(self.batch_button_bar)

        # 状态标签
        self.status_label = QLabel("就绪")
        self.status_label.setStyleSheet("color: gray; font-size: 12px;")
        layout.addWidget(self.status_label)

        self.setLayout(layout)

    def load_posts(self):
        """加载/刷新所有索引中的帖子"""
        try:
            # 清除现有项
            self.list_widget.clear()
            self.items.clear()
            
            # 记录当前批量模式状态，刷新后复用
            current_batch_mode = self.batch_mode
            self.selected_keys.clear()

            scheduled_keys = self._get_scheduled_keys()
            index_data, _ = self.index_manager.load_index()
            if not index_data:
                self.status_label.setText("暂无帖子数据")
            else:
                # 分离置顶与非置顶，置顶排前面
                pinned_list, normal_list = [], []
                for post_key, post_info in index_data.items():
                    if post_info.get('pinned', False):
                        pinned_list.append((post_key, post_info))
                    else:
                        normal_list.append((post_key, post_info))
                sorted_posts = pinned_list + normal_list

                for post_key, post_info in sorted_posts:
                    display_name = post_info.get('display_name', post_info.get('title', '未知帖子'))
                    url = post_info.get('url', '')
                    file_path = post_info.get('file_path', '')
                    tags = post_info.get('tags', [])
                    pinned = post_info.get('pinned', False)

                    item_widget = ManageItemWidget(post_key, display_name, url, file_path, tags, pinned)

                    item_widget.update_requested.connect(self.handle_update)
                    item_widget.recrawl_requested.connect(self.handle_recrawl)
                    item_widget.delete_requested.connect(self.handle_delete)
                    item_widget.selection_changed.connect(self.on_item_selected)
                    item_widget.open_in_viewer_requested.connect(self.open_markdown_in_viewer)
                    item_widget.manage_tags_requested.connect(self.open_tag_editor)
                    item_widget.toggle_pin_requested.connect(self.handle_toggle_pin)
                    item_widget.add_to_schedule_requested.connect(self.add_post_to_schedule)
                    item_widget.pdf_export_requested.connect(self.export_post_pdf)
                    item_widget.set_batch_mode(current_batch_mode)
                    item_widget.set_scheduled(post_key in scheduled_keys)

                    item = QListWidgetItem()
                    item.setSizeHint(item_widget.sizeHint())

                    self.list_widget.addItem(item)
                    self.list_widget.setItemWidget(item, item_widget)
                    self.items[post_key] = item_widget

                self.status_label.setText(f"共加载 {len(self.items)} 个帖子")
                self.apply_filters()

            self.batch_button_bar.setVisible(current_batch_mode)
            self.batch_toggle_switch.setChecked(current_batch_mode)

        except Exception as e:
            import traceback
            logger.error(f"加载帖子列表失败: {e}\n{traceback.format_exc()}")
            self.status_label.setText(f"加载失败: {str(e)}")
    
    @staticmethod
    def _get_scheduled_keys() -> set[str]:
        """读取所有定时任务包含的 post_key 集合（失败时返回空集合）"""
        try:
            from tiebashelf.task_manager import TaskManager

            keys: set[str] = set()
            for task in TaskManager().list_tasks():
                keys.update(task.get("post_keys") or [])
            return keys
        except Exception as e:
            logger.warning(f"读取定时任务帖子标记失败: {e}")
            return set()

    def refresh_schedule_marks(self):
        """定时任务增删改后刷新帖子上的定时标记"""
        scheduled_keys = self._get_scheduled_keys()
        for post_key, widget in self.items.items():
            widget.set_scheduled(post_key in scheduled_keys)

    def apply_filters(self):
        """应用搜索和类型过滤"""
        search_text = self.search_input.text().lower()
        filter_mode = self.type_filter_combo.currentText().strip()

        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            widget: ManageItemWidget = self.list_widget.itemWidget(item) # type: ignore

            # 类型过滤
            type_match = True
            if filter_mode == "只看楼主":
                type_match = "(只看楼主)" in widget.display_name
            elif filter_mode == "完整版":
                type_match = "(完整版)" in widget.display_name

            # 搜索匹配
            text_match = True
            if search_text:
                if filter_mode == "标签搜索":
                    text_match = any(search_text in t.lower() for t in widget.tags)
                else:
                    text_match = (
                        search_text in widget.display_name.lower()
                        or any(search_text in t.lower() for t in widget.tags)
                    )

            item.setHidden(not (type_match and text_match))

    def clear_search(self):
        """清空搜索框"""
        self.search_input.clear()

    def open_markdown_in_viewer(self, file_path: str, display_name: str):
        """在独立窗口中打开 Markdown 阅读器"""
        
        md_path = json_to_md_path(file_path)
        if not md_path.exists():
            # 尝试从 data/posts 路径转换
            md_path = Path(file_path.replace(".json", ".md").replace("posts", "markdowns"))
        
        if not md_path.exists():
            QMessageBox.warning(
                self, 
                "文件不存在", 
                f"找不到 Markdown 文件：\n{md_path}\n\n请确保帖子已正确爬取并保存。"
            )
            return
        
        # 检查窗口是否关闭
        if self.viewer_window is not None:
            # 如果窗口已关闭（isVisible() 为False），则清空引用
            if not self.viewer_window.isVisible():
                self.viewer_window = None
        
        # 创建或获取阅读器窗口
        if self.viewer_window is None:
            self.viewer_window = MarkdownViewerWindow()
        
        # 打开文件
        self.viewer_window.open_markdown(md_path, display_name)
            
        # 显示并激活窗口
        self.viewer_window.show()
        self.viewer_window.activateWindow()
        self.viewer_window.raise_()

    @Slot(bool)
    def toggle_batch_mode(self, enabled: bool):
        """切换批量模式"""
        self.batch_mode = enabled
        self.batch_button_bar.setVisible(enabled)
        # 根据批量模式状态显示/隐藏刷新按钮
        self.refresh_btn.setVisible(not enabled)
        self.batch_toggle_switch.setChecked(enabled)

        # 更新所有widget的批量模式状态
        for widget in self.items.values():
            widget.set_batch_mode(enabled)

        # 如果退出批量模式，清空选中状态
        if not enabled:
            self.clear_selection()  # 只在退出批量模式时清空选择
        else:
            # 进入批量模式时不要清空选择
            self.update_batch_button_state()

    def on_item_selected(self, post_key: str, checked: bool):
        """处理单个项目的选中状态变化"""
        if checked:
            self.selected_keys.add(post_key)
        else:
            self.selected_keys.discard(post_key)

        # 更新批量按钮状态
        self.update_batch_button_state()

    def update_batch_button_state(self):
        """更新批量按钮的启用状态"""
        has_selection = len(self.selected_keys) > 0
        self.batch_update_btn.setEnabled(has_selection)
        self.batch_pdf_btn.setEnabled(has_selection)
        self.batch_delete_btn.setEnabled(has_selection)
        self.batch_export_btn.setEnabled(has_selection)
        self.batch_schedule_btn.setEnabled(has_selection)

    def handle_toggle_pin(self, post_key: str):
        """切换帖子置顶状态"""
        widget = self.items.get(post_key)
        if not widget:
            return
        new_pinned = not widget.pinned
        self.index_manager.set_pinned(post_key, new_pinned)
        widget.handle_pin(new_pinned)
        # 重新排序
        self.load_posts()

    def open_tag_editor(self, post_key: str):
        """打开标签编辑弹窗"""
        widget = self.items.get(post_key)
        if not widget:
            return
        prefer_labels = self.index_manager.get_prefer_label()

        dialog = TagEditDialog(
            post_key, widget.display_name,
            widget.tags, prefer_labels, self
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        new_tags, new_prefer = dialog.get_results()
        self.index_manager.set_tags(post_key, new_tags)
        if new_prefer:
            self.index_manager.set_prefer_label(new_prefer)
        widget.set_tags_data(new_tags)
        self.apply_filters()

    def clear_selection(self):
        """清空选择，同时更新UI"""
        self.selected_keys.clear()
        
        # 更新所有checkbox的UI状态
        for widget in self.items.values():
            if widget.checkbox and widget.checkbox.isChecked():
                widget.checkbox.setChecked(False)
        
        # 更新批量按钮状态
        self.update_batch_button_state()

    def set_all_item_buttons_enabled(self, enabled: bool):
        """启用或禁用所有帖子的按钮"""
        for widget in self.items.values():
            widget.set_buttons_enabled(enabled)

    def disable_all_controls(self):
        """禁用所有控件（包括按钮、刷新、批量模式切换）"""
        # 禁用所有帖子的按钮
        self.set_all_item_buttons_enabled(False)
        
        # 禁用所有帖子的勾选框
        for widget in self.items.values():
            if widget.checkbox:
                widget.checkbox.setEnabled(False)
            
        # 禁用批量操作按钮
        self.batch_update_btn.setEnabled(False)
        self.batch_pdf_btn.setEnabled(False)
        self.batch_delete_btn.setEnabled(False)
        self.batch_export_btn.setEnabled(False)
        self.batch_schedule_btn.setEnabled(False)
        
        # 禁用刷新按钮
        self.refresh_btn.setEnabled(False)
        
        # 禁用批量模式切换
        self.batch_toggle_switch.setEnabled(False)

    def enable_all_controls(self):
        """启用所有控件"""
        # 启用所有帖子的按钮
        self.set_all_item_buttons_enabled(True)
        for widget in self.items.values():
            if widget.checkbox:
                widget.checkbox.setEnabled(True)
        
        # 启用批量操作按钮
        self.update_batch_button_state()
        
        # 启用刷新按钮
        self.refresh_btn.setEnabled(True)
        
        # 启用批量模式切换
        self.batch_toggle_switch.setEnabled(True)

    def cleanup_worker(self):
        """清理旧的工作线程和任务实例"""
        if self.worker_thread and self.worker_thread.isRunning():
            self.worker_thread.quit()
            self.worker_thread.wait(5000)
        if self.worker:
            self.worker.deleteLater()  # 使用Qt的延迟删除
        self.worker_thread = None
        self.worker = None  
        self.is_task_running = False


    # === 单个操作 ===
    def handle_single_post(self, post_key: str, task_type: str):
        """处理单个帖子的增量更新或重新爬取"""
        if self.is_task_running or (
            self.main_window and self.main_window.any_task_running(exclude=self)
        ):
            QMessageBox.warning(self, "操作受限", "当前有任务正在执行，请等待完成后再操作。")
            return
            
        # 获取帖子信息
        try:
            index_data, _ = self.index_manager.load_index()
            if post_key not in index_data:
                QMessageBox.warning(self, "错误", f"帖子 {post_key} 在索引中不存在。")
                return
                
            post_info = index_data[post_key]
            url = post_info['url']
            
            # 启动异步任务
            if task_type == "update":
                self.start_async_task(update_urls=[url], task_type=task_type)
            elif task_type == "recrawl":
                self.start_async_task(recrawl_urls=[url], task_type=task_type)
        except Exception as e:
            logger.error(f"获取帖子信息失败: {e}")
            QMessageBox.critical(self, "错误", f"获取帖子信息失败: {str(e)}")
 
    def handle_update(self, post_key: str):
        """处理单个帖子的增量更新"""
        self.handle_single_post(post_key, task_type="update")

    def handle_recrawl(self, post_key: str):
        """处理单个帖子的重新爬取"""
        self.handle_single_post(post_key, task_type="recrawl")
       
    @staticmethod
    def _build_schedule_delete_notice(post_keys: list[str]) -> str:
        """检测将删除的帖子是否被定时任务引用，返回确认提示补充文本。"""
        try:
            tasks = TaskManager().find_tasks_with_posts(post_keys)
        except Exception as e:
            logger.warning(f"检查定时任务引用失败: {e}")
            return ""
        if not tasks:
            return ""
        names = "、".join(f"「{t.get('name', t.get('id', ''))}」" for t in tasks)
        return (
            f"\n\n以下定时任务引用了这些帖子：{names}\n"
            "删除后会同步从这些任务中移除对应帖子；若任务不再包含有效的本地帖子，将自动删除该定时任务。"
        )

    @staticmethod
    def _describe_task_sync_result(result: dict) -> str:
        parts = []
        updated = result.get("updated") or []
        deleted = result.get("deleted") or []
        if updated:
            names = "、".join(f"「{item.get('name', item.get('id', ''))}」" for item in updated)
            parts.append(f"已更新定时任务 {names}")
        if deleted:
            names = "、".join(f"「{item.get('name', item.get('id', ''))}」" for item in deleted)
            parts.append(f"已删除无剩余帖子的定时任务 {names}")
        return "；".join(parts)

    def _sync_scheduled_tasks_after_delete(self, deleted_keys: list[str]) -> dict:
        """帖子删除成功后，把它们从定时任务中移除，并删除没有剩余帖子的任务。"""
        if not deleted_keys:
            return {"updated": [], "deleted": []}
        try:
            index_data, _ = self.index_manager.load_index()
            result = TaskManager().remove_posts_from_tasks(
                deleted_keys,
                valid_post_keys=set(index_data.keys()),
            )
        except Exception as e:
            logger.warning(f"同步更新定时任务失败: {e}")
            return {"updated": [], "deleted": []}
        if result.get("updated") or result.get("deleted"):
            self.refresh_schedule_marks()
            task_page = getattr(self.main_window, "task_page", None) if self.main_window else None
            if task_page is not None:
                task_page.refresh_tasks()
        return result

    def handle_delete(self, post_key: str):
        """处理单个帖子的删除"""
        if self.is_task_running or (
            self.main_window and self.main_window.any_task_running(exclude=self)
        ):
            QMessageBox.warning(self, "操作受限", "当前有任务正在执行，请等待完成后再操作。")
            return
            
        # 获取帖子信息
        try:
            index_data, _ = self.index_manager.load_index()
            if post_key not in index_data:
                QMessageBox.warning(self, "错误", f"帖子 {post_key} 在索引中不存在。")
                return
                
            post_info = index_data[post_key]
            post_id = post_info['post_id']
            see_lz = post_info['see_lz']
            schedule_notice = self._build_schedule_delete_notice([post_key])
            
            # 确认删除
            reply = QMessageBox.question(
                self, 
                "确认删除", 
                f"确定要删除帖子「'{post_info['display_name']}'」吗？\n此操作将删除所有相关数据。"
                f"{schedule_notice}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            
            if reply == QMessageBox.StandardButton.Yes:
                # 禁用相关控件
                self.disable_all_controls()
                self.is_task_running = True
                
                # 执行删除
                success = self.index_manager.delete_post(post_id, see_lz)
                
                if success:
                    # 删除成功，重新加载列表
                    self.load_posts()
                    sync_result = self._sync_scheduled_tasks_after_delete([post_key])
                    sync_text = self._describe_task_sync_result(sync_result)
                    status = f"删除帖子「{post_info['display_name']}」成功"
                    if sync_text:
                        status += f"（{sync_text}）"
                    self.status_label.setText(status)
                else:
                    self.status_label.setText(f"删除帖子「{post_info['display_name']}」失败")
                    
                # 恢复控件状态
                self.enable_all_controls()
                self.is_task_running = False
        except Exception as e:
            logger.error(f"删除帖子失败: {e}")
            self.status_label.setText(f"删除失败: {str(e)}")
            self.enable_all_controls()
            self.is_task_running = False

    # === 批量操作 ===
    def handle_batch(self):
        """批量增量更新"""
        if self.is_task_running or (
            self.main_window and self.main_window.any_task_running(exclude=self)
        ):
            QMessageBox.warning(self, "操作受限", "当前有任务正在执行，请等待完成后再操作。")
            return
            
        if not self.selected_keys:
            QMessageBox.information(self, "提示", "请先选择要操作的帖子。")
            return
        
        try:
            # 获取选中帖子的URL列表
            index_data, _ = self.index_manager.load_index()
            update_urls = []
            
            for post_key in self.selected_keys:
                if post_key in index_data:
                    update_urls.append(index_data[post_key]['url'])
            
            if not update_urls:
                QMessageBox.information(self, "提示", "没有有效的帖子需要更新。")
                return
                
            # 启动异步任务
            self.toggle_batch_mode(False)
            self.start_async_task(update_urls=update_urls, task_type="update")
        except Exception as e:
            logger.error(f"批量操作准备失败: {e}")
            QMessageBox.critical(self, "错误", f"批量操作准备失败: {str(e)}")
            
    def batch_update(self):
        """批量增量更新"""
        self.handle_batch()

    def batch_pdf(self):
        """批量将选中帖子转换为 PDF"""
        if not self.selected_keys:
            QMessageBox.information(self, "提示", "请先选择要转换为 PDF 的帖子。")
            return
        self.export_posts_to_pdf(list(self.selected_keys))

    def export_post_pdf(self, post_key: str):
        """单个帖子转换为 PDF"""
        self.export_posts_to_pdf([post_key])

    def export_posts_to_pdf(self, post_keys: list[str]):
        """解析帖子并启动 PDF 导出任务"""
        if self.is_task_running or (
            self.main_window and self.main_window.any_task_running(exclude=self)
        ):
            QMessageBox.warning(self, "操作受限", "当前有任务正在执行，请等待完成后再操作。")
            return

        if not post_keys:
            QMessageBox.information(self, "提示", "请先选择要转换为 PDF 的帖子。")
            return

        from tiebashelf.ui.pdf_export import (
            MAX_PDF_EXPORT_ITEMS,
            PdfExportJob,
            build_pdf_export_plan,
        )

        unique_count = len(dict.fromkeys(post_keys))
        if unique_count > MAX_PDF_EXPORT_ITEMS:
            QMessageBox.warning(
                self,
                "提示",
                f"单次最多导出 {MAX_PDF_EXPORT_ITEMS} 个帖子，当前选择了 {unique_count} 个。",
            )
            return

        folder = QFileDialog.getExistingDirectory(self, "选择 PDF 导出保存位置")
        if not folder:
            return

        try:
            plan = build_pdf_export_plan(post_keys, self.index_manager, folder)
        except Exception as e:
            logger.error(f"准备 PDF 导出失败: {e}")
            QMessageBox.critical(self, "错误", f"准备 PDF 导出失败：{str(e)}")
            return

        if not plan.get("export_dir"):
            message = plan.get("error") or "没有可导出的帖子"
            details = []
            for item in plan.get("items") or []:
                if item.get("error"):
                    label = item.get("title") or item.get("post_key") or "未知帖子"
                    details.append(f"- {label}: {item['error']}")
            if details:
                message += "\n\n" + "\n".join(details[:8])
                if len(details) > 8:
                    message += f"\n... 另有 {len(details) - 8} 项"
            QMessageBox.warning(self, "导出失败", message)
            return

        self.is_task_running = True
        self.toggle_batch_mode(False)
        self.disable_all_controls()
        self.status_label.setText("准备导出 PDF...")

        job = PdfExportJob(plan["export_dir"], plan["items"], self)
        job.progress.connect(self._on_pdf_progress)
        job.finished.connect(self._on_pdf_finished)
        self._pdf_job = job
        job.start()

    def _on_pdf_progress(self, current: int, total: int, display_name: str):
        self.status_label.setText(f"正在导出 PDF [{current}/{total}]：{display_name}")

    def _on_pdf_finished(self, report: dict):
        job = self._pdf_job
        self._pdf_job = None
        if job is not None:
            job.deleteLater()

        self.is_task_running = False
        self.enable_all_controls()

        items = report.get("items") or []
        success = sum(1 for item in items if item.get("status") == "success")
        failed = sum(1 for item in items if item.get("status") == "error")
        skipped = sum(1 for item in items if item.get("status") == "skipped")
        self.status_label.setText(
            f"PDF 导出完成：成功 {success}，失败 {failed}，跳过 {skipped}"
        )

        lines = [
            f"导出目录：\n{report.get('export_dir')}",
            "",
            f"成功：{success}  失败：{failed}  跳过：{skipped}",
        ]
        not_exported = [item for item in items if item.get("status") != "success"]
        if not_exported:
            lines.append("")
            lines.append("未导出：")
            for item in not_exported[:5]:
                label = item.get("title") or item.get("post_key") or "未知帖子"
                lines.append(f"- {label}: {item.get('error', '未知错误')}")
            if len(not_exported) > 5:
                lines.append(f"... 另有 {len(not_exported) - 5} 项")

        message = "\n".join(lines)
        if failed == 0 and skipped == 0:
            QMessageBox.information(self, "导出成功", message)
        else:
            QMessageBox.warning(self, "导出完成", message)

        if success > 0:
            self.clear_selection()

    def batch_delete(self):
        """批量删除"""
        if self.is_task_running or (
            self.main_window and self.main_window.any_task_running(exclude=self)
        ):
            QMessageBox.warning(self, "操作受限", "当前有任务正在执行，请等待完成后再操作。")
            return
            
        if not self.selected_keys:
            QMessageBox.information(self, "提示", "请先选择要操作的帖子。")
            return
        
        schedule_notice = self._build_schedule_delete_notice(list(self.selected_keys))
        # 确认删除
        reply = QMessageBox.question(
            self, 
            "确认批量删除", 
            f"确定要删除选中的 {len(self.selected_keys)} 个帖子吗？\n此操作将删除所有相关数据。"
            f"{schedule_notice}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        
        if reply == QMessageBox.StandardButton.Yes:
            try:
                # 禁用相关控件
                self.disable_all_controls()
                self.is_task_running = True
                
                # 执行删除
                index_data, _ = self.index_manager.load_index()
                success_count = 0
                failed_count = 0
                deleted_keys: list[str] = []
                
                for post_key in self.selected_keys:
                    if post_key in index_data:
                        post_info = index_data[post_key]
                        post_id = post_info['post_id']
                        see_lz = post_info['see_lz']
                        
                        success = self.index_manager.delete_post(post_id, see_lz)
                        if success:
                            success_count += 1
                            deleted_keys.append(post_key)
                        else:
                            failed_count += 1
                
                # 删除完成后重新加载列表
                self.load_posts()
                sync_result = self._sync_scheduled_tasks_after_delete(deleted_keys)
                sync_text = self._describe_task_sync_result(sync_result)
                status = f"批量删除完成：成功 {success_count} 个，失败 {failed_count} 个"
                if sync_text:
                    status += f"（{sync_text}）"
                self.status_label.setText(status)
                
                # 清空选中状态
                self.clear_selection()
                
                # 恢复控件状态
                self.enable_all_controls()
                self.is_task_running = False
            except Exception as e:
                logger.error(f"批量删除失败: {e}")
                self.status_label.setText(f"批量删除失败: {str(e)}")
                self.enable_all_controls()
                self.is_task_running = False

    def add_post_to_schedule(self, post_key: str):
        """将单个帖子带入新建定时任务对话框"""
        self._open_schedule_dialog([post_key])

    def batch_add_schedule(self):
        """将批量选中的帖子带入新建定时任务对话框"""
        if not self.selected_keys:
            QMessageBox.information(self, "提示", "请先选择要加入定时任务的帖子。")
            return
        self._open_schedule_dialog(list(self.selected_keys))

    def _open_schedule_dialog(self, post_keys: list[str]):
        if not self.main_window:
            return
        task_page = getattr(self.main_window, "task_page", None)
        if task_page is None:
            return
        task_page.create_task_with_posts(post_keys)

    def batch_export(self):
        """批量导出"""
        if not self.selected_keys:
            QMessageBox.information(self, "提示", "请先选择要导出的帖子。")
            return

        if len(self.selected_keys) > 12:
            QMessageBox.warning(self, "超出限制", f"批量导出最多支持 12 个帖子，当前选择了 {len(self.selected_keys)} 个。")
            return

        folder = QFileDialog.getExistingDirectory(self, "选择导出保存位置")
        if not folder:
            return

        result = export_posts(list(self.selected_keys), folder, self.index_manager)
        if result:
            QMessageBox.information(self, "导出成功", f"已导出 {len(self.selected_keys)} 个帖子到：\n{result}")
            self.clear_selection()
        else:
            QMessageBox.warning(self, "导出失败", "导出过程中出现错误，请查看日志")

    def start_async_task(self, update_urls=None, recrawl_urls=None, task_type="update"):
        """启动异步任务"""

        self.cleanup_worker()

        update_urls = update_urls or []
        recrawl_urls = recrawl_urls or []
        total = len(update_urls) + len(recrawl_urls)

        if total == 0:
            return

        # === 启动进度管理 ===
        self.is_task_running = True
        self.progress_mgr.start_task(total_items=total, current_page=self)  # 只需总数！

        # === 创建线程 ===
        self.worker_thread = QThread()
        self.worker = AsyncWorker([], update_urls, recrawl_urls)
        self.worker.moveToThread(self.worker_thread)

        # === 连接信号 ===
        self.worker_thread.started.connect(self.worker.run_async_task)
        self.worker.finished.connect(self.on_task_finished)
        self.worker.error.connect(self.on_task_error)
        
        # 关键：连接新信号！
        self.worker.task_completed.connect(self._on_task_completed)
        
        # 启动任务并更新状态
        self.worker_thread.start()

        # 字典映射：task_type → (任务名, 对应数值)
        task_map = {
            "update": ("增量更新", len(update_urls)),
            "recrawl": ("重新爬取", len(recrawl_urls)),
        }
        # 取对应值（默认值防止未知task_type报错）
        task_name, show_count = task_map.get(task_type, ("未知任务", 0))
        self.status_label.setText(f"处理中（总{total}个）：{task_name}{show_count}个")
            

    def on_task_finished(self, results):
        """单一异步任务完成回调"""
        self.cleanup_worker()
        self.enable_all_controls()

        # 统计结果
        success_count = sum(1 for r in results if r['status'] == 'success')
        error_count = sum(1 for r in results if r['status'] == 'error')
        skipped_count = sum(1 for r in results if r['status'] == 'no_update') 
        # 更新UI+提示
        self.status_label.setText(f"完成！成功: {success_count}, 失败: {error_count}, 跳过: {skipped_count}")

        QMessageBox.information(
            self, "完成",
            f"处理完成！\n成功: {success_count}\n失败: {error_count}\n跳过: {skipped_count}"
        )
        self.cleanup_after_task()

    def on_task_error(self, error_msg):
        """异步任务错误回调"""
        self.cleanup_worker()
        self.enable_all_controls()
        
        self.status_label.setText("发生错误")
        QMessageBox.critical(self, "错误", f"任务过程中发生错误：\n{error_msg}")
        self.cleanup_after_task()

    def _on_task_completed(self, url: str, task_type: str):
        """每个URL任务完成时调用"""
        # 让 ProgressManager 累计计数，并记住最近的任务类型
        self.progress_mgr.update_item(task_type)

    def on_task_finish(self, original_states):
        """任务结束时：根据原始状态恢复控件"""
        self.enable_all_controls()

    def cleanup_after_task(self):
        """任务完成后的清理工作"""
        self.is_task_running = False
        if self.progress_mgr:
            self.progress_mgr.finish_all() 
        self.cleanup_worker()
        
        if self.batch_mode:  # 只在当前是批量模式时才退出
            self.toggle_batch_mode(False)

    def on_task_start(self):
        """任务开始时：记录控件原始状态，并禁用关键按钮"""
        # 1. 记录当前控件状态（如按钮是否可用）
        original_states = {
            "start_button": self.enable_all_controls,
            "test_button": self.enable_all_controls,
            "see_lz_checkbox": self.enable_all_controls,
            "url_input": self.enable_all_controls  # 这里是为了兼容性
        }
        # 2. 禁用任务期间不允许操作的控件
        self.disable_all_controls()

        # 3. 返回原始状态，让进度管理器保存
        return original_states
