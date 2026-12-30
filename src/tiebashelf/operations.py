"""CLI 写操作核心：爬取/更新/重爬与定时任务执行（不依赖 Qt）。"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any, Callable

from tiebashelf.logger import logger
from tiebashelf.queries import QueryError

EventCallback = Callable[[dict[str, Any]], None]
CRAWL_ACTIONS = ("crawl", "update", "recrawl")


class InvalidPostSpecError(QueryError):
    code = "invalid_post"


class TaskNotFoundError(QueryError):
    code = "not_found"


class OperationError(QueryError):
    code = "operation_error"


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_post_spec(raw: str, default_mode: str | None = None) -> dict[str, str]:
    """把帖子 ID、post_key 或贴吧链接解析为统一的 post_key 与模式。

    模式优先级：单个参数后缀（_full/_see_lz 或 URL 的 see_lz=1）
    > default_mode > full。
    """
    text = str(raw).strip()
    if not text:
        raise InvalidPostSpecError("帖子参数不能为空")
    mode_default = default_mode or "full"
    if mode_default not in ("full", "see_lz"):
        raise InvalidPostSpecError("mode 只能是 full 或 see_lz")

    post_id = ""
    mode: str | None = None

    if "/p/" in text:
        match = re.search(r"/p/(\d+)", text)
        if not match:
            raise InvalidPostSpecError(f"无法从链接中解析帖子 ID: {text}")
        post_id = match.group(1)
        if re.search(r"[?&]see_lz=1(?:&|$)", text):
            mode = "see_lz"
    else:
        match = re.fullmatch(r"(\d+)(?:_(full|see_lz))?", text)
        if not match:
            if re.fullmatch(r"\d+_[\w-]+", text):
                raise InvalidPostSpecError(
                    f"不支持的帖子模式后缀: {text}（只支持 _full 或 _see_lz）"
                )
            raise InvalidPostSpecError(f"无法解析的帖子标识: {text}")
        post_id = match.group(1)
        mode = match.group(2)

    final_mode = mode or mode_default
    url = f"https://tieba.baidu.com/p/{post_id}"
    if final_mode == "see_lz":
        url += "?see_lz=1"

    return {
        "raw": text,
        "post_id": post_id,
        "mode": final_mode,
        "post_key": f"{post_id}_{final_mode}",
        "url": url,
    }


def crawl_posts(
    action: str,
    raw_posts: list[str],
    default_mode: str | None = None,
    on_event: EventCallback | None = None,
    index_manager: Any = None,
    spider_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """批量爬取/增量更新/重爬帖子，单个失败不会中断其余任务。"""
    if action not in CRAWL_ACTIONS:
        raise OperationError(f"不支持的爬取操作: {action}")
    if not raw_posts:
        raise OperationError("至少需要一个帖子")

    total = len(raw_posts)
    started_at = _now_str()
    interrupted = False
    done = 0

    def emit(event: dict[str, Any]) -> None:
        if on_event is None:
            return
        try:
            on_event(event)
        except Exception as e:
            logger.warning(f"进度回调失败: {e}")

    def emit_post_done(item: dict[str, Any]) -> None:
        nonlocal done
        done += 1
        emit(
            {
                "type": "post_done",
                "action": action,
                "done": done,
                "total": total,
                "post_key": item.get("post_key") or item.get("raw"),
                "status": item.get("status"),
                "error": item.get("error"),
                "title": item.get("title"),
                "item": item,
            }
        )

    emit(
        {
            "type": "task_start",
            "action": action,
            "total": total,
            "started_at": started_at,
        }
    )

    if index_manager is None:
        from tiebashelf.spider.index_manage import IndexManager

        index_manager = IndexManager()
    try:
        index, _ = index_manager.load_index()
    except Exception as e:
        raise OperationError(f"读取索引失败: {e}") from e
    if not isinstance(index, dict):
        index = {}

    items: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for raw in raw_posts:
        try:
            spec = parse_post_spec(raw, default_mode)
        except QueryError as e:
            items.append(
                {
                    "raw": str(raw),
                    "action": action,
                    "status": "error",
                    "error": str(e),
                }
            )
            continue

        item: dict[str, Any] = {
            "raw": str(raw),
            "post_id": spec["post_id"],
            "post_key": spec["post_key"],
            "mode": spec["mode"],
            "action": action,
            "url": spec["url"],
            "status": "pending",
        }
        items.append(item)

        key = spec["post_key"]
        if key in seen_keys:
            item["status"] = "skipped"
            item["error"] = "重复参数"
            continue
        seen_keys.add(key)

        exists = key in index
        if action == "crawl":
            if exists:
                item["status"] = "skipped"
                item["error"] = "帖子已存在，请使用 update 或 recrawl"
                continue
        else:
            if not exists:
                item["status"] = "error"
                item["error"] = "帖子不在本地存档中"
                continue
            existing = index.get(key) or {}
            if isinstance(existing, dict) and existing.get("url"):
                item["url"] = str(existing["url"])

        pending.append(item)

    # 先上报无需联网的已跳过/失败项
    for item in items:
        if item["status"] != "pending":
            emit_post_done(item)

    if pending:
        try:
            if spider_factory is None:
                from tiebashelf.spider.re_spider import TiebaShelf

                spider = TiebaShelf()
            else:
                spider = spider_factory()

            url_to_items: dict[str, list[dict[str, Any]]] = {}
            for item in pending:
                url_to_items.setdefault(item["url"], []).append(item)

            def on_post_done(result: dict[str, Any]) -> None:
                url = str(result.get("url") or "")
                waiting = url_to_items.get(url)
                if not waiting:
                    logger.warning(f"收到未知帖子的进度回调: {url}")
                    return
                item = waiting.pop(0)
                if item["status"] != "pending":
                    return
                status = result.get("status", "error")
                if status == "error":
                    item["status"] = "error"
                    item["error"] = result.get("error", "未知错误")
                else:
                    item["status"] = "success" if status == "success" else "no_update"
                    data = result.get("data")
                    if isinstance(data, dict):
                        item["title"] = data.get("title")
                emit_post_done(item)

            urls = [item["url"] for item in pending]
            recrawl_urls = urls if action == "recrawl" else []

            async def _run() -> None:
                await spider.crawl_multi_posts(
                    urls=urls,
                    recrawl_urls=recrawl_urls,
                    on_post_done=on_post_done,
                )

            try:
                asyncio.run(_run())
            except KeyboardInterrupt:
                interrupted = True
                for item in pending:
                    if item["status"] == "pending":
                        item["status"] = "skipped"
                        item["error"] = "用户中断"
                        emit_post_done(item)
        except Exception as e:
            logger.error(f"批量爬取执行失败: {e}")
            for item in pending:
                if item["status"] == "pending":
                    item["status"] = "error"
                    item["error"] = str(e)
                    emit_post_done(item)

    # 防御性补齐：回调缺失的帖子标记失败
    for item in pending:
        if item["status"] == "pending":
            item["status"] = "error"
            item["error"] = "未执行"
            emit_post_done(item)

    success = sum(1 for item in items if item["status"] == "success")
    no_update = sum(1 for item in items if item["status"] == "no_update")
    skipped = sum(1 for item in items if item["status"] == "skipped")
    failed = sum(1 for item in items if item["status"] == "error")

    result: dict[str, Any] = {
        "action": action,
        "started_at": started_at,
        "finished_at": _now_str(),
        "total": total,
        "success": success,
        "no_update": no_update,
        "skipped": skipped,
        "failed": failed,
        "interrupted": interrupted,
        "items": items,
    }
    emit({"type": "task_finished", "action": action, "result": result})
    return result


def run_task_action(
    task_id: int,
    on_event: EventCallback | None = None,
    spider_factory: Callable[[], Any] | None = None,
    task_manager: Any = None,
    runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """立即执行指定定时任务并把结果记录到 tasks.json。"""
    if task_manager is None:
        from tiebashelf.task_manager import TaskManager

        task_manager = TaskManager()
    if task_manager.find_task(task_id) is None:
        raise TaskNotFoundError(f"任务不存在: {task_id}")

    if runner is None:
        from tiebashelf.task_runner import run_task_and_record as runner

    try:
        return runner(task_manager, task_id, on_event=on_event, spider_factory=spider_factory)
    except ValueError as e:
        raise TaskNotFoundError(str(e)) from e
