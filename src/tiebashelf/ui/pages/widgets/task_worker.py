"""
GUI 定时任务工作线程适配器：把普通 Python 回调转换成 Qt 信号。
"""
from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from tiebashelf.logger import logger
from tiebashelf.task_manager import TaskManager
from tiebashelf.task_runner import run_task_and_record


class TaskWorker(QObject):
    # 避免命名为 event，否则会遮蔽 QObject.event 方法并让类型检查器误判
    event_received = Signal(dict)
    finished = Signal(dict)
    error = Signal(str)

    def __init__(self, task: dict):
        super().__init__()
        self.task = task

    def run(self) -> None:
        try:
            result = run_task_and_record(
                TaskManager(),
                int(self.task["id"]),
                on_event=self.event_received.emit,
            )
            self.finished.emit(result)
        except Exception as e:
            logger.error(f"定时任务执行异常: {e}")
            self.error.emit(str(e))
