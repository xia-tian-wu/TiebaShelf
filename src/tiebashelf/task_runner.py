"""
定时任务执行器（纯 Python，不依赖 Qt）。

GUI、CLI 与未来的系统计划任务都调用这里，通过普通回调报告进度。
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Callable

from tiebashelf.logger import logger
from tiebashelf.spider.index_manage import IndexManager
from tiebashelf.spider.re_spider import TiebaShelf
from tiebashelf.task_manager import DATETIME_FMT, TaskManager

ProgressCallback = Callable[[dict[str, Any]], None]


def _now_str() -> str:
    return datetime.now().strftime(DATETIME_FMT)


def build_failed_result(task: dict[str, Any], error: str) -> dict[str, Any]:
    """构造任务整体异常时的失败结果，供运行记录统一保存。"""
    stamp = _now_str()
    total = len(task.get("post_keys") or [])
    return {
        "task_id": task.get("id"),
        "task_name": task.get("name", ""),
        "action": task.get("action", "update"),
        "started_at": stamp,
        "finished_at": stamp,
        "status": "failed",
        "total": total,
        "success": 0,
        "no_update": 0,
        "failed": total,
        "items": [],
        "error": error,
    }


class TaskRunner:
    """执行单条任务定义：调用现有 TiebaShelf 抓取能力并汇总结果。"""

    def __init__(self, spider_factory: Callable[[], TiebaShelf] | None = None):
        self._spider_factory = spider_factory

    def run(self, task: dict[str, Any], on_event: ProgressCallback | None = None) -> dict[str, Any]:
        return asyncio.run(self._run_async(task, on_event))

    async def _run_async(
        self,
        task: dict[str, Any],
        on_event: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        task_id = task.get("id")
        task_name = task.get("name", "")
        # 仅保留增量更新；旧任务中的 action 字段兼容为 update
        action = "update"
        post_keys = [str(k) for k in (task.get("post_keys") or [])]
        started_at = _now_str()

        def emit(event: dict[str, Any]) -> None:
            if on_event is None:
                return
            try:
                on_event(event)
            except Exception as e:
                logger.warning(f"任务进度回调失败: {e}")

        # 初始化任务元信息并通知开始
        total = len(post_keys)
        emit({
            "type": "task_start",
            "task_id": task_id,
            "task_name": task_name,
            "action": action,
            "total": total,
            "started_at": started_at,
        })

        items_by_key: dict[str, dict[str, Any]] = {}
        targets: list[tuple[str, str]] = []
        done_count = 0

        # 读取本地索引，用于区分可更新帖子和缺失帖子
        try:
            index, _ = IndexManager().load_index()
        except Exception as e:
            logger.error(f"读取索引失败: {e}")
            index = {}

        # 本地不存在的帖子直接记为失败，并立即上报进度
        for key in post_keys:
            post_info = index.get(key)
            if not post_info or not post_info.get("url"):
                item = {
                    "post_key": key,
                    "status": "error",
                    "error": "帖子不在本地存档中",
                }
                items_by_key[key] = item
                done_count += 1
                emit({
                    "type": "post_done",
                    "task_id": task_id,
                    "task_name": task_name,
                    "post_key": key,
                    "done": done_count,
                    "total": total,
                    "status": item["status"],
                    "error": item["error"],
                })
            else:
                targets.append((key, post_info["url"]))

        # 调用现有爬虫批量更新已存在于本地索引的帖子
        if targets:
            url_to_keys: dict[str, list[str]] = {}
            for key, url in targets:
                url_to_keys.setdefault(url, []).append(key)

            def on_post_done(result: dict[str, Any]) -> None:
                nonlocal done_count
                url = result.get("url", "")
                keys = url_to_keys.get(url, [])
                key = keys.pop(0) if keys else url
                status = result.get("status", "error")
                item: dict[str, Any] = {"post_key": key, "status": status}
                if status == "error":
                    item["error"] = result.get("error", "未知错误")
                else:
                    data = result.get("data")
                    if isinstance(data, dict):
                        item["title"] = data.get("title")
                items_by_key[key] = item
                done_count += 1
                emit({
                    "type": "post_done",
                    "task_id": task_id,
                    "task_name": task_name,
                    "post_key": key,
                    "done": done_count,
                    "total": total,
                    "status": status,
                    "error": item.get("error"),
                    "title": item.get("title"),
                })

            try:
                spider = self._spider_factory() if self._spider_factory is not None else TiebaShelf()
                urls = [url for _, url in targets]
                await spider.crawl_multi_posts(
                    urls=urls,
                    on_post_done=on_post_done,
                )
            except Exception as e:
                logger.error(f"执行定时任务「{task_name}」失败: {e}")
                for key, _url in targets:
                    if key in items_by_key:
                        continue
                    item = {"post_key": key, "status": "error", "error": str(e)}
                    items_by_key[key] = item
                    done_count += 1
                    emit({
                        "type": "post_done",
                        "task_id": task_id,
                        "task_name": task_name,
                        "post_key": key,
                        "done": done_count,
                        "total": total,
                        "status": "error",
                        "error": str(e),
                    })

        # 防御性补齐：保证结果与任务中的 post_keys 一一对应
        for key in post_keys:
            if key not in items_by_key:
                items_by_key[key] = {
                    "post_key": key,
                    "status": "error",
                    "error": "未执行",
                }

        # 汇总每个帖子的结果并计算任务整体状态
        items = [items_by_key[key] for key in post_keys]
        success = sum(1 for item in items if item["status"] == "success")
        no_update = sum(1 for item in items if item["status"] == "no_update")
        failed = sum(1 for item in items if item["status"] == "error")

        if failed == 0:
            if success > 0:
                overall = "success"
            elif no_update > 0:
                overall = "no_update"
            else:
                overall = "failed"
        elif success > 0 or no_update > 0:
            overall = "partial"
        else:
            overall = "failed"

        result: dict[str, Any] = {
            "task_id": task_id,
            "task_name": task_name,
            "action": action,
            "started_at": started_at,
            "finished_at": _now_str(),
            "status": overall,
            "total": total,
            "success": success,
            "no_update": no_update,
            "failed": failed,
            "items": items,
        }

        # 上报完成事件并写入日志
        emit({
            "type": "task_finished",
            "task_id": task_id,
            "task_name": task_name,
            "result": result,
        })
        logger.info(
            f"定时任务「{task_name}」执行完成：状态={overall}，"
            f"成功 {success}，无更新 {no_update}，失败 {failed}"
        )
        return result


def run_task_and_record(
    task_manager: TaskManager,
    task_id: int,
    on_event: ProgressCallback | None = None,
    spider_factory: Callable[[], TiebaShelf] | None = None,
) -> dict[str, Any]:
    """按任务 ID 执行任务并把最近一次运行结果（含整体异常）写回 tasks.json。"""
    task = task_manager.find_task(task_id)
    if task is None:
        raise ValueError(f"任务不存在: {task_id}")
    try:
        result = TaskRunner(spider_factory=spider_factory).run(task, on_event=on_event)
    except Exception as exc:
        # 记录一次失败运行，避免到期检查反复触发同一个异常任务
        try:
            task_manager.record_run(task_id, build_failed_result(task, str(exc)))
        except Exception as record_error:
            logger.error(f"记录定时任务失败状态时出错: {record_error}")
        raise
    try:
        task_manager.record_run(task_id, result)
    except Exception as e:
        logger.error(f"保存定时任务运行结果失败: {e}")
    return result
