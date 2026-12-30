"""只读查询核心：不依赖 Qt，返回普通 Python 数据对象。"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from tiebashelf.config import DATA_DIR
from tiebashelf.logger import logger
from tiebashelf.task_manager import (
    TaskManager,
    describe_schedule,
    format_datetime,
    is_task_due,
    next_run_time,
    now_local,
)


class QueryError(Exception):
    code = "query_error"


class PostNotFoundError(QueryError):
    code = "not_found"


class AmbiguousPostKeyError(QueryError):
    code = "ambiguous_post_key"


def _resolve_data_dir(data_dir: str | Path | None) -> Path:
    return Path(data_dir) if data_dir is not None else DATA_DIR


def _load_index(data_dir: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    index_path = data_dir / "index.json"
    if not index_path.exists():
        return {}, {}

    try:
        with open(index_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise QueryError(f"读取索引失败: {e}") from e

    if not isinstance(data, dict):
        raise QueryError("索引文件格式错误: 顶层必须是对象")

    posts: dict[str, dict[str, Any]] = {}
    meta: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, dict) and "post_id" in value:
            posts[key] = value
        else:
            meta[key] = value
    return posts, meta


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _entry_view(post_key: str, entry: dict[str, Any]) -> dict[str, Any]:
    item = copy.deepcopy(entry)
    item["post_key"] = post_key
    return item


def _resolve_post_key(index: dict[str, dict[str, Any]], raw_key: str) -> str:
    key = str(raw_key).strip()
    if not key:
        raise QueryError("post_key 不能为空")
    if key in index:
        return key

    # 允许 123_full / 123_see_lz 形式规范化后匹配
    if "_" in key:
        post_id, mode = key.rsplit("_", 1)
        normalized = f"{post_id}_{mode}"
        if mode in ("full", "see_lz") and normalized in index:
            return normalized

    # 只给数字时，如果仅存在一种模式则自动选择
    if key.isdigit():
        candidates = [f"{key}_full", f"{key}_see_lz"]
        existing = [candidate for candidate in candidates if candidate in index]
        if len(existing) == 1:
            return existing[0]
        if len(existing) > 1:
            raise AmbiguousPostKeyError(
                f"帖子 {key} 同时存在多种模式，请指定完整 post_key: {', '.join(existing)}"
            )

    raise PostNotFoundError(f"未找到帖子: {key}")


def resolve_post_key(index: dict[str, dict[str, Any]], raw_key: str) -> str:
    """在索引中解析 post_key：支持完整 key 或唯一模式的纯数字 ID。"""
    return _resolve_post_key(index, raw_key)


def list_posts(
    data_dir: str | Path | None = None,
    *,
    mode: str | None = None,
    tag: str | None = None,
    pinned: bool | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """列出索引中的帖子，支持模式、标签、置顶和数量过滤。"""
    if mode not in (None, "full", "see_lz"):
        raise QueryError("mode 只能是 full 或 see_lz")
    if limit is not None and limit < 0:
        raise QueryError("limit 不能小于 0")

    index, _ = _load_index(_resolve_data_dir(data_dir))
    tag_folded = tag.casefold() if tag else None
    results: list[dict[str, Any]] = []

    for post_key, entry in index.items():
        see_lz = bool(entry.get("see_lz"))
        if mode == "full" and see_lz:
            continue
        if mode == "see_lz" and not see_lz:
            continue
        if pinned is not None and bool(entry.get("pinned")) != pinned:
            continue
        if tag_folded is not None:
            tags = [str(t).casefold() for t in (entry.get("tags") or [])]
            if tag_folded not in tags:
                continue
        results.append(_entry_view(post_key, entry))

    if limit is not None:
        results = results[:limit]
    return results


def _post_matches_content(post_data: dict[str, Any], needle: str) -> bool:
    text_fields = [post_data.get("title"), post_data.get("bar")]
    for field in text_fields:
        if needle in str(field or "").casefold():
            return True

    for floor in post_data.get("floors") or []:
        if not isinstance(floor, dict):
            continue
        for name in ("content", "author"):
            if needle in str(floor.get(name) or "").casefold():
                return True
    return False


def search_posts(
    keyword: str,
    data_dir: str | Path | None = None,
    *,
    include_content: bool = True,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """按标题、标签、URL 及帖子正文/作者搜索帖子。"""
    needle = str(keyword).strip().casefold()
    if not needle:
        raise QueryError("搜索关键词不能为空")
    if limit is not None and limit < 0:
        raise QueryError("limit 不能小于 0")

    root = _resolve_data_dir(data_dir)
    index, _ = _load_index(root)
    results: list[dict[str, Any]] = []

    for post_key, entry in index.items():
        if limit is not None and len(results) >= limit:
            break

        tags = entry.get("tags") or []
        metadata = " ".join([
            str(entry.get("title") or ""),
            str(entry.get("display_name") or ""),
            str(entry.get("post_id") or ""),
            str(entry.get("url") or ""),
            post_key,
            " ".join(str(t) for t in tags),
        ]).casefold()
        matched = needle in metadata

        if not matched and include_content:
            file_path = entry.get("file_path")
            if file_path:
                json_path = root / str(file_path)
                try:
                    with open(json_path, "r", encoding="utf-8") as f:
                        post_data = json.load(f)
                    if isinstance(post_data, dict):
                        matched = _post_matches_content(post_data, needle)
                except (OSError, json.JSONDecodeError) as e:
                    logger.warning(f"读取帖子内容失败 {json_path}: {e}")

        if matched:
            results.append(_entry_view(post_key, entry))

    return results


def get_post(
    raw_key: str,
    data_dir: str | Path | None = None,
    *,
    floor: int | None = None,
) -> dict[str, Any]:
    """获取帖子完整数据，或仅获取指定楼层。"""
    root = _resolve_data_dir(data_dir)
    index, _ = _load_index(root)
    post_key = _resolve_post_key(index, raw_key)
    entry = index[post_key]

    file_path = entry.get("file_path")
    if not file_path:
        raise QueryError(f"帖子 {post_key} 缺少 file_path")
    json_path = root / str(file_path)

    try:
        with open(json_path, "r", encoding="utf-8") as f:
            post_data = json.load(f)
    except FileNotFoundError as e:
        raise PostNotFoundError(f"帖子文件不存在: {json_path}") from e
    except (OSError, json.JSONDecodeError) as e:
        raise QueryError(f"读取帖子文件失败: {e}") from e

    if not isinstance(post_data, dict):
        raise QueryError(f"帖子文件格式错误: {json_path}")

    if floor is not None:
        matched_floors: list[dict[str, Any]] = []
        for item in post_data.get("floors") or []:
            if not isinstance(item, dict):
                continue
            try:
                floor_number = int(item.get("floor_number"))
            except (TypeError, ValueError):
                continue
            if floor_number == floor:
                matched_floors.append(copy.deepcopy(item))
        if not matched_floors:
            raise PostNotFoundError(f"帖子 {post_key} 中未找到 {floor} 楼")
        return {
            "post_key": post_key,
            "post_id": entry.get("post_id"),
            "title": post_data.get("title") or entry.get("title"),
            "url": entry.get("url"),
            "floor_number": floor,
            "floors": matched_floors,
        }

    return {
        "post_key": post_key,
        "index": copy.deepcopy(entry),
        "post": copy.deepcopy(post_data),
    }


def enrich_task(task: dict[str, Any], now: Any = None) -> dict[str, Any]:
    item = copy.deepcopy(task)
    schedule = item.get("schedule") or {}
    current = now or now_local()
    next_dt = next_run_time(item, current)
    item["schedule_text"] = describe_schedule(schedule)
    item["next_run"] = format_datetime(next_dt) if next_dt is not None else None
    item["due"] = is_task_due(item, current)
    return item


def _enrich_task(task: dict[str, Any], now: Any) -> dict[str, Any]:
    return enrich_task(task, now)


def _task_manager_for(data_dir: str | Path | None) -> TaskManager:
    if data_dir is None:
        return TaskManager()
    return TaskManager(Path(data_dir) / "tasks.json")


def list_tasks(data_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """列出定时任务，附带周期描述、下次执行时间和是否到期。"""
    manager = _task_manager_for(data_dir)
    now = now_local()
    return [_enrich_task(task, now) for task in manager.list_tasks()]


def get_task(task_id: int, data_dir: str | Path | None = None) -> dict[str, Any]:
    manager = _task_manager_for(data_dir)
    task = manager.find_task(task_id)
    if task is None:
        raise PostNotFoundError(f"任务不存在: {task_id}")
    return _enrich_task(task, now_local())


def get_task_status(data_dir: str | Path | None = None) -> dict[str, Any]:
    tasks = list_tasks(data_dir)
    due = [
        {
            "id": task["id"],
            "name": task["name"],
            "next_run": task["next_run"],
        }
        for task in tasks
        if task.get("due")
    ]
    enabled = sum(1 for task in tasks if task.get("enabled"))
    return {
        "total": len(tasks),
        "enabled": enabled,
        "disabled": len(tasks) - enabled,
        "due": due,
    }


def get_stats(data_dir: str | Path | None = None) -> dict[str, Any]:
    """汇总帖子存档与定时任务统计。"""
    root = _resolve_data_dir(data_dir)
    index, _ = _load_index(root)
    tasks = list_tasks(root)

    full = 0
    see_lz = 0
    pinned = 0
    tagged = 0
    total_floors = 0
    total_pages = 0
    for entry in index.values():
        if entry.get("see_lz"):
            see_lz += 1
        else:
            full += 1
        if entry.get("pinned"):
            pinned += 1
        if entry.get("tags"):
            tagged += 1
        total_floors += _as_int(entry.get("total_floors"))
        total_pages += _as_int(entry.get("total_pages"))

    enabled_tasks = sum(1 for task in tasks if task.get("enabled"))
    due_tasks = sum(1 for task in tasks if task.get("due"))
    return {
        "data_dir": str(root),
        "posts": {
            "total": len(index),
            "full": full,
            "see_lz": see_lz,
            "pinned": pinned,
            "tagged": tagged,
            "total_floors": total_floors,
            "total_pages": total_pages,
        },
        "tasks": {
            "total": len(tasks),
            "enabled": enabled_tasks,
            "disabled": len(tasks) - enabled_tasks,
            "due": due_tasks,
        },
    }
