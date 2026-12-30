"""CLI 管理操作核心：删除、标签、置顶、导出导入与定时任务定义（不依赖 Qt）。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from tiebashelf import queries
from tiebashelf.exporter import export_posts_report
from tiebashelf.importer import (
    ImportConflictError,
    analyze_export,
    import_posts,
    preview_export,
)
from tiebashelf.queries import QueryError
from tiebashelf.spider.index_manage import IndexManager
from tiebashelf.task_manager import TaskManager, normalize_schedule

WEEKDAY_ALIASES = {
    "周一": 0,
    "周二": 1,
    "周三": 2,
    "周四": 3,
    "周五": 4,
    "周六": 5,
    "周日": 6,
    "星期一": 0,
    "星期二": 1,
    "星期三": 2,
    "星期四": 3,
    "星期五": 4,
    "星期六": 5,
    "星期日": 6,
    "星期天": 6,
}


class ValidationError(QueryError):
    code = "invalid_argument"


class ConfirmationRequiredError(QueryError):
    code = "confirmation_required"


class NotFoundError(QueryError):
    code = "not_found"


def _resolve_key(
    index: dict[str, dict[str, Any]],
    raw: str,
    default_mode: str | None = None,
) -> str:
    key = str(raw).strip()
    if not key:
        raise ValidationError("帖子参数不能为空")
    if default_mode and key.isdigit():
        key = f"{key}_{default_mode}"
    return queries.resolve_post_key(index, key)


def _sanitize_analysis_item(info: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in info.items() if not str(key).startswith("_")}


def _empty_batch(action: str, raw_posts: list[str]) -> dict[str, Any]:
    return {
        "action": action,
        "total": len(raw_posts),
        "success": 0,
        "skipped": 0,
        "failed": 0,
        "items": [],
    }


def _normalize_tag_list(tags: list[str] | None, *, field: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in tags or []:
        tag = str(raw).strip()
        if not tag:
            raise ValidationError(f"{field} 标签不能为空")
        folded = tag.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        result.append(tag)
    return result


def delete_posts(
    raw_posts: list[str],
    *,
    yes: bool = False,
    default_mode: str | None = None,
    index_manager: Any = None,
    task_manager: Any = None,
) -> dict[str, Any]:
    """删除本地帖子及其全部数据，并同步清理定时任务中的引用。"""
    if not yes:
        raise ConfirmationRequiredError("删除帖子需要明确确认，请添加 --yes")
    if not raw_posts:
        raise ValidationError("至少需要一个帖子")

    manager = index_manager or IndexManager()
    index, _ = manager.load_index()
    result = _empty_batch("delete", raw_posts)
    seen: set[str] = set()
    deleted_keys: list[str] = []

    for raw in raw_posts:
        item: dict[str, Any] = {"raw": str(raw), "status": "error"}
        try:
            key = _resolve_key(index, raw, default_mode)
            item["post_key"] = key
            if key in seen:
                item["status"] = "skipped"
                item["error"] = "重复参数"
                result["skipped"] += 1
                result["items"].append(item)
                continue
            seen.add(key)

            entry = index.get(key) or {}
            item["title"] = entry.get("display_name") or entry.get("title")
            post_id = str(entry.get("post_id") or key.split("_", 1)[0])
            see_lz = bool(entry.get("see_lz"))
            if manager.delete_post(post_id, see_lz):
                item["status"] = "success"
                result["success"] += 1
                deleted_keys.append(key)
            else:
                item["error"] = "删除失败"
                result["failed"] += 1
        except QueryError as e:
            item["status"] = "error"
            item["error"] = str(e)
            result["failed"] += 1
        result["items"].append(item)

    task_sync: dict[str, Any] = {"updated": [], "deleted": []}
    if deleted_keys:
        try:
            tm = task_manager or TaskManager()
            remaining_index, _ = manager.load_index()
            task_sync = tm.remove_posts_from_tasks(
                deleted_keys,
                valid_post_keys=set(remaining_index.keys()),
            )
        except Exception as e:
            task_sync = {"updated": [], "deleted": [], "error": str(e)}
    result["task_sync"] = task_sync
    return result


def update_tags(
    raw_posts: list[str],
    *,
    add: list[str] | None = None,
    remove: list[str] | None = None,
    set_tags: list[str] | None = None,
    clear: bool = False,
    default_mode: str | None = None,
    index_manager: Any = None,
) -> dict[str, Any]:
    """批量添加、移除、覆盖或清空帖子标签。"""
    add_tags = _normalize_tag_list(add, field="--add")
    remove_tags = _normalize_tag_list(remove, field="--remove")
    replace_tags = (
        _normalize_tag_list(set_tags, field="--set")
        if set_tags is not None
        else None
    )
    if replace_tags is not None and (add_tags or remove_tags or clear):
        raise ValidationError("--set 不能与 --add/--remove/--clear 同时使用")
    if clear and (add_tags or remove_tags):
        raise ValidationError("--clear 不能与 --add/--remove 同时使用")
    if replace_tags is None and not (add_tags or remove_tags or clear):
        raise ValidationError("请指定 --add、--remove、--set 或 --clear")
    if not raw_posts:
        raise ValidationError("至少需要一个帖子")

    manager = index_manager or IndexManager()
    index, _ = manager.load_index()
    result = _empty_batch("tag", raw_posts)
    seen: set[str] = set()

    for raw in raw_posts:
        item: dict[str, Any] = {"raw": str(raw), "status": "error"}
        try:
            key = _resolve_key(index, raw, default_mode)
            item["post_key"] = key
            if key in seen:
                item["status"] = "skipped"
                item["error"] = "重复参数"
                result["skipped"] += 1
                result["items"].append(item)
                continue
            seen.add(key)

            entry = index.get(key) or {}
            item["title"] = entry.get("display_name") or entry.get("title")
            current_tags = [str(tag) for tag in (entry.get("tags") or [])]
            if replace_tags is not None:
                new_tags = list(replace_tags)
            elif clear:
                new_tags = []
            else:
                remove_folded = {tag.casefold() for tag in remove_tags}
                new_tags = [
                    tag for tag in current_tags if tag.casefold() not in remove_folded
                ]
                existing_folded = {tag.casefold() for tag in new_tags}
                for tag in add_tags:
                    if tag.casefold() not in existing_folded:
                        new_tags.append(tag)
                        existing_folded.add(tag.casefold())

            if new_tags != current_tags:
                manager.set_tags(key, new_tags)
                item["changed"] = True
            else:
                item["changed"] = False
            item["tags"] = new_tags
            item["status"] = "success"
            result["success"] += 1
        except QueryError as e:
            item["status"] = "error"
            item["error"] = str(e)
            result["failed"] += 1
        result["items"].append(item)

    return result


def set_pinned(
    raw_posts: list[str],
    pinned: bool,
    *,
    default_mode: str | None = None,
    index_manager: Any = None,
) -> dict[str, Any]:
    """批量设置帖子置顶或取消置顶。"""
    if not raw_posts:
        raise ValidationError("至少需要一个帖子")

    manager = index_manager or IndexManager()
    index, _ = manager.load_index()
    result = _empty_batch("pin" if pinned else "unpin", raw_posts)
    seen: set[str] = set()

    for raw in raw_posts:
        item: dict[str, Any] = {"raw": str(raw), "status": "error"}
        try:
            key = _resolve_key(index, raw, default_mode)
            item["post_key"] = key
            if key in seen:
                item["status"] = "skipped"
                item["error"] = "重复参数"
                result["skipped"] += 1
                result["items"].append(item)
                continue
            seen.add(key)

            entry = index.get(key) or {}
            item["title"] = entry.get("display_name") or entry.get("title")
            manager.set_pinned(key, pinned)
            item["pinned"] = pinned
            item["status"] = "success"
            result["success"] += 1
        except QueryError as e:
            item["status"] = "error"
            item["error"] = str(e)
            result["failed"] += 1
        result["items"].append(item)

    return result


def export_package(
    raw_posts: list[str],
    output_dir: str | Path,
    *,
    default_mode: str | None = None,
    index_manager: Any = None,
) -> dict[str, Any]:
    """导出帖子到 TiebaShelf 分享包。"""
    if not raw_posts:
        raise ValidationError("至少需要一个帖子")

    manager = index_manager or IndexManager()
    index, _ = manager.load_index()
    resolved: list[str] = []
    for raw in raw_posts:
        try:
            resolved.append(_resolve_key(index, raw, default_mode))
        except QueryError:
            # 交给 exporter 统一在结果项中报告未找到
            resolved.append(str(raw).strip())

    report = export_posts_report(resolved, output_dir, manager)
    items = report.get("items") or []
    return {
        "action": "export",
        "export_dir": report.get("export_dir"),
        "error": report.get("error"),
        "total": len(items),
        "success": sum(1 for item in items if item.get("status") == "success"),
        "skipped": sum(1 for item in items if item.get("status") == "skipped"),
        "failed": sum(1 for item in items if item.get("status") == "error"),
        "items": items,
    }


def import_package(
    export_dir: str | Path,
    *,
    selected_keys: list[str] | None = None,
    conflict_policy: str | None = None,
    index_manager: Any = None,
    on_analysis: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """查看并导入分享包，冲突时必须显式指定 conflict_policy。"""
    path = Path(export_dir)
    data = preview_export(path)
    if data is None:
        raise QueryError(f"无效的导出文件夹: {path}（缺少 export.json 或格式错误）")

    manager = index_manager or IndexManager()
    analysis = analyze_export(path, data, manager)
    info_by_key = {item["post_key"]: item for item in analysis}
    ids_to_keys: dict[str, list[str]] = {}
    for item in analysis:
        ids_to_keys.setdefault(str(item.get("post_id")), []).append(item["post_key"])

    if selected_keys:
        selected: list[str] = []
        for raw in selected_keys:
            key = str(raw).strip()
            if not key:
                continue
            if key not in info_by_key and key.isdigit():
                candidates = ids_to_keys.get(key) or []
                if len(candidates) == 1:
                    key = candidates[0]
            if key not in selected:
                selected.append(key)
    else:
        selected = list(dict.fromkeys(item["post_key"] for item in analysis))

    if not selected:
        raise ValidationError("导出包中没有可导入的帖子")

    selected_infos = [info_by_key[key] for key in selected if key in info_by_key]
    conflicts = [
        _sanitize_analysis_item(item)
        for item in selected_infos
        if item["valid"] and item["conflict"]
    ]
    invalid = [
        _sanitize_analysis_item(item)
        for item in selected_infos
        if not item["valid"]
    ]
    summary = {
        "export_dir": str(path),
        "total": len(analysis),
        "selected": selected,
        "conflicts": conflicts,
        "invalid": invalid,
        "items": [_sanitize_analysis_item(item) for item in analysis],
    }
    if on_analysis is not None:
        try:
            on_analysis(summary)
        except Exception:
            pass

    if conflicts and conflict_policy is None:
        raise ImportConflictError(conflicts)
    if conflict_policy not in (None, "merge", "skip"):
        raise ValidationError("conflict 只能是 merge 或 skip")

    report = import_posts(
        path,
        data,
        selected,
        manager,
        conflict_policy=conflict_policy,
    )
    report["action"] = "import"
    report["export_dir"] = str(path)
    return report


def parse_weekday(value: Any) -> int:
    text = str(value).strip()
    if text in WEEKDAY_ALIASES:
        return WEEKDAY_ALIASES[text]
    if text.isdigit():
        number = int(text)
        if 1 <= number <= 7:
            return number - 1
    raise ValidationError("星期必须是 1-7（周一至周日）或 周一…周日")


def build_schedule(
    repeat: str,
    *,
    interval: int | None = None,
    time_str: str | None = None,
    weekday: Any = None,
) -> dict[str, Any]:
    """把 CLI 参数转换为 task_manager 可用的 schedule 配置。"""
    try:
        if repeat == "hourly":
            if interval is None:
                raise ValidationError("按小时任务需要指定 --interval")
            if time_str is not None or weekday is not None:
                raise ValidationError("--time/--weekday 仅用于按天或按周任务")
            raw_schedule: dict[str, Any] = {
                "type": "hourly",
                "interval_minutes": interval,
            }
        elif repeat == "daily":
            if not time_str:
                raise ValidationError("按天任务需要指定 --time HH:MM")
            if interval is not None or weekday is not None:
                raise ValidationError("--interval 仅用于按小时任务，--weekday 仅用于按周任务")
            raw_schedule = {"type": "daily", "time": time_str}
        elif repeat == "weekly":
            if not time_str:
                raise ValidationError("按周任务需要指定 --time HH:MM")
            if weekday is None:
                raise ValidationError("按周任务需要指定 --weekday")
            if interval is not None:
                raise ValidationError("--interval 仅用于按小时任务")
            raw_schedule = {
                "type": "weekly",
                "weekday": parse_weekday(weekday),
                "time": time_str,
            }
        else:
            raise ValidationError("repeat 只能是 hourly、daily 或 weekly")
        return normalize_schedule(raw_schedule)
    except ValueError as e:
        raise ValidationError(str(e)) from e


def add_task(
    name: str,
    raw_posts: list[str],
    schedule: dict[str, Any],
    *,
    enabled: bool = True,
    default_mode: str | None = None,
    index_manager: Any = None,
    task_manager: Any = None,
) -> dict[str, Any]:
    """新建增量更新定时任务并返回带展示字段的任务信息。"""
    if not str(name).strip():
        raise ValidationError("任务名称不能为空")
    if not raw_posts:
        raise ValidationError("至少需要一个帖子")

    manager = index_manager or IndexManager()
    index, _ = manager.load_index()
    post_keys: list[str] = []
    for raw in raw_posts:
        key = _resolve_key(index, raw, default_mode)
        if key not in post_keys:
            post_keys.append(key)

    tm = task_manager or TaskManager()
    try:
        task = tm.add_task(str(name).strip(), "update", post_keys, schedule, enabled=enabled)
    except ValueError as e:
        raise ValidationError(str(e)) from e
    return queries.enrich_task(task)


def remove_task(
    task_id: int,
    *,
    yes: bool = False,
    task_manager: Any = None,
) -> dict[str, Any]:
    if not yes:
        raise ConfirmationRequiredError("删除定时任务需要明确确认，请添加 --yes")
    tm = task_manager or TaskManager()
    task = tm.find_task(task_id)
    if task is None:
        raise NotFoundError(f"任务不存在: {task_id}")
    if not tm.delete_task(task_id):
        raise QueryError(f"删除任务失败: {task_id}")
    return {"task_id": int(task_id), "name": task.get("name"), "deleted": True}


def set_task_enabled(
    task_id: int,
    enabled: bool,
    *,
    task_manager: Any = None,
) -> dict[str, Any]:
    tm = task_manager or TaskManager()
    if tm.find_task(task_id) is None:
        raise NotFoundError(f"任务不存在: {task_id}")
    try:
        task = tm.set_enabled(task_id, enabled)
    except ValueError as e:
        raise ValidationError(str(e)) from e
    return queries.enrich_task(task)
