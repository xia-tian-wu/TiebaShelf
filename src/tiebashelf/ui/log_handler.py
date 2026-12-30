# ui/log_handler.py
"""GUI 专用的日志显示处理器。

核心业务模块只从 tiebashelf.logger 导入普通 logger，不反向依赖这里的 Qt 代码。
"""
import html
import logging
import re

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QTextEdit

TIMESTAMP_COLOR = "#d2f0ff"
_TIMESTAMP_RE = re.compile(r"^(\d{2}:\d{2}:\d{2})(?=\s|$)")


def format_log_html(msg: str) -> str:
    """转义日志文本，并把行首时间染成淡蓝色。"""
    escaped = html.escape(msg)
    match = _TIMESTAMP_RE.match(escaped)
    if match:
        escaped = (
            f'<span style="color: {TIMESTAMP_COLOR};">{match.group(1)}</span>'
            + escaped[match.end():]
        )
    return escaped.replace("\n", "<br>")


# 自定义UI日志处理器（线程安全）
class QTextEditLogHandler(logging.Handler, QObject):
    # 定义信号：用于跨线程传递日志文本（PySide6 UI操作必须在主线程）
    log_signal = Signal(str)

    def __init__(self, text_edit: QTextEdit):
        logging.Handler.__init__(self)
        QObject.__init__(self)
        self.text_edit = text_edit
        # 绑定信号到UI更新函数
        self.log_signal.connect(self._update_log_ui)

    def emit(self, record):
        """重写emit方法：将日志转为字符串，通过信号发送到主线程"""
        try:
            # 用当前handler的格式器格式化日志
            msg = self.format(record)
            # 发送信号（即使在异步线程，signal会自动切换到主线程）
            self.log_signal.emit(msg)
        except Exception:
            self.handleError(record)

    def _update_log_ui(self, msg: str):
        """主线程执行：更新QTextEdit日志区域"""
        self.text_edit.append(format_log_html(msg))
        # 自动滚动到最新日志行
        cursor = self.text_edit.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self.text_edit.setTextCursor(cursor)


def add_ui_handler(text_edit: QTextEdit, level=logging.INFO) -> QTextEditLogHandler:
    """给全局 logger("tieba_spider") 绑定 UI 日志输出"""
    logger = logging.getLogger("tieba_spider")
    ui_handler = QTextEditLogHandler(text_edit)
    ui_handler.setLevel(level)

    # 自定义UI日志格式（简化，避免UI显示过于拥挤）
    ui_formatter = logging.Formatter(
        fmt='%(asctime)s | %(levelname)-8s | %(message)s',
        datefmt='%H:%M:%S'
    )
    ui_handler.setFormatter(ui_formatter)

    logger.addHandler(ui_handler)
    return ui_handler


def remove_ui_handler(ui_handler: QTextEditLogHandler) -> None:
    """移除 UI 日志处理器（避免内存泄漏）"""
    logger = logging.getLogger("tieba_spider")
    if ui_handler in logger.handlers:
        logger.removeHandler(ui_handler)
