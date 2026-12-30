"""GUI 定时任务工作线程适配器：把普通 Python 回调转换成 Qt 信号。"""
from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QObject, Signal

from tiebashelf.logger import logger
from tiebashelf.task_manager import DATETIME_FMT, TaskManager
from tiebashelf.task_runner import TaskRunner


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
            result = TaskRunner().run(self.task, on_event=self.event_received.emit)
            try:
                TaskManager().record_run(self.task["id"], result)
            except Exception as e:
                logger.error(f"保存定时任务运行结果失败: {e}")
            self.finished.emit(result)
        except Exception as e:
            logger.error(f"定时任务执行异常: {e}")
            # 记录一次失败运行，避免到期检查反复触发同一个异常任务
            try:
                stamp = datetime.now().strftime(DATETIME_FMT)
                total = len(self.task.get("post_keys") or [])
                TaskManager().record_run(
                    self.task["id"],
                    {
                        "task_id": self.task.get("id"),
                        "task_name": self.task.get("name", ""),
                        "action": self.task.get("action", "update"),
                        "started_at": stamp,
                        "finished_at": stamp,
                        "status": "failed",
                        "total": total,
                        "success": 0,
                        "no_update": 0,
                        "failed": total,
                        "skipped": 0,
                        "items": [],
                        "error": str(e),
                    },
                )
            except Exception as record_error:
                logger.error(f"记录定时任务失败状态时出错: {record_error}")
            self.error.emit(str(e))
