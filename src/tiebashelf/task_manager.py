"""
定时任务定义管理与调度时间计算（纯标准库，不依赖 Qt）。
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable

from tiebashelf.config import DATA_DIR
from tiebashelf.logger import logger

TASKS_VERSION = 1

VALID_ACTIONS = ("update",)
ACTION_LABELS = {
    "update": "增量更新",
}

SCHEDULE_TYPE_LABELS = {
    "hourly": "按小时",
    "daily": "按天",
    "weekly": "按周",
}
# 按小时周期支持的间隔（分钟）：30 分钟即半小时，其余为整小时
HOURLY_INTERVAL_CHOICES = (
    (30, "30 分钟（半小时）"),
    (60, "1 小时"),
    (120, "2 小时"),
    (180, "3 小时"),
    (240, "4 小时"),
    (360, "6 小时"),
    (480, "8 小时"),
    (720, "12 小时"),
)
WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
DATETIME_FMT = "%Y-%m-%d %H:%M:%S"


def now_local() -> datetime:
    return datetime.now().replace(microsecond=0)


def parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, DATETIME_FMT)
    except (TypeError, ValueError):
        return None


def format_datetime(value: datetime) -> str:
    return value.strftime(DATETIME_FMT)


def parse_time_str(value: str) -> time:
    parts = str(value).strip().split(":")
    if len(parts) != 2:
        raise ValueError("时间格式必须为 HH:MM")

    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("时间超出范围")
    return time(hour=hour, minute=minute)


def format_time_str(value: str) -> str:
    parsed = parse_time_str(value)
    return f"{parsed.hour:02d}:{parsed.minute:02d}"


def normalize_schedule(schedule: dict[str, Any]) -> dict[str, Any]:
    """校验并规范化周期配置。"""
    if not isinstance(schedule, dict):
        raise ValueError("周期配置格式错误")
    schedule_type = schedule.get("type")
    if schedule_type not in SCHEDULE_TYPE_LABELS:
        raise ValueError("不支持的周期类型")

    # 按小时任务只保存间隔
    if schedule_type == "hourly":
        try:
            interval_minutes = int(schedule.get("interval_minutes", 60))
        except (TypeError, ValueError):
            raise ValueError("按小时间隔格式错误")
        if not 30 <= interval_minutes <= 1440 or interval_minutes % 30 != 0:
            raise ValueError("按小时间隔必须为 30 分钟的整数倍，且在 30 分钟到 24 小时之间")
        return {"type": "hourly", "interval_minutes": interval_minutes}

    # 按天 / 按周任务还需要固定的时间和星期
    time_str = format_time_str(schedule.get("time", ""))
    if schedule_type == "daily":
        return {"type": "daily", "time": time_str}
    weekday = int(schedule.get("weekday", -1))
    if not 0 <= weekday <= 6:
        raise ValueError("每周任务必须选择星期几")
    return {"type": "weekly", "weekday": weekday, "time": time_str}


def describe_schedule(schedule: dict[str, Any]) -> str:
    """生成周期的中文展示文本。"""
    schedule_type = schedule.get("type")
    if schedule_type == "hourly":
        try:
            minutes = int(schedule.get("interval_minutes", 60))
        except (TypeError, ValueError):
            minutes = 60
        if minutes == 30:
            return "每 30 分钟（半小时）"
        if minutes % 60 == 0:
            return f"每 {minutes // 60} 小时"
        return f"每 {minutes} 分钟"
    time_str = schedule.get("time", "--:--")
    if schedule_type == "weekly":
        try:
            weekday = WEEKDAY_NAMES[int(schedule.get("weekday", 0))]
        except (ValueError, IndexError, TypeError):
            weekday = "周?"
        return f"每{weekday} {time_str}"
    return f"每天 {time_str}"


def normalize_post_keys(post_keys: list[Any]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in post_keys or []:
        key = str(raw).strip()
        if key and key not in seen:
            seen.add(key)
            result.append(key)
    return result


def atomic_write_json(path: Path, data: Any) -> None:
    """先写同目录临时文件，再原子替换目标文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _scheduled_dt(task: dict[str, Any], day: date) -> datetime | None:
    schedule = task.get("schedule") or {}
    try:
        t = parse_time_str(schedule.get("time", ""))
    except (TypeError, ValueError):
        return None
    if schedule.get("type") == "weekly":
        try:
            if day.weekday() != int(schedule.get("weekday", -1)):
                return None
        except (TypeError, ValueError):
            return None
    elif schedule.get("type") != "daily":
        return None
    return datetime.combine(day, t)


def previous_scheduled_time(task: dict[str, Any], now: datetime | None = None) -> datetime | None:
    """返回不晚于 now 的最近一次计划时间。"""
    now = (now or now_local()).replace(microsecond=0)
    for days_back in range(0, 8):
        candidate = _scheduled_dt(task, now.date() - timedelta(days=days_back))
        if candidate is not None and candidate <= now:
            return candidate
    return None


def _task_baseline(task: dict[str, Any]) -> datetime | None:
    """取任务最近一次创建/修改/启用/运行的起始时间，作为调度基准。"""
    last_run = task.get("last_run") or {}
    baselines = [
        parse_datetime(last_run.get("started_at")),
        parse_datetime(task.get("created_at")),
        parse_datetime(task.get("schedule_changed_at")),
        parse_datetime(task.get("enabled_changed_at")),
    ]
    baselines = [dt for dt in baselines if dt is not None]
    return max(baselines) if baselines else None


def _hourly_interval(task: dict[str, Any]) -> timedelta | None:
    schedule = task.get("schedule") or {}
    if schedule.get("type") != "hourly":
        return None
    try:
        minutes = int(schedule.get("interval_minutes", 60))
    except (TypeError, ValueError):
        return None
    if minutes <= 0:
        return None
    return timedelta(minutes=minutes)


def next_run_time(task: dict[str, Any], now: datetime | None = None) -> datetime | None:
    """返回严格晚于 now 的下一次计划时间（仅已启用任务）。"""
    if not task.get("enabled", True):
        return None
    now = (now or now_local()).replace(microsecond=0)
    schedule = task.get("schedule") or {}

    # 按小时：从调度基准时间按固定间隔向后推算
    if schedule.get("type") == "hourly":
        baseline = _task_baseline(task)
        interval = _hourly_interval(task)
        if baseline is None or interval is None:
            return None
        if baseline > now:
            return baseline + interval
        steps = (now - baseline) // interval + 1
        return baseline + interval * steps

    # 按天 / 按周：查找严格晚于当前时间的下一个计划点
    for days_ahead in range(0, 8):
        candidate = _scheduled_dt(task, now.date() + timedelta(days=days_ahead))
        if candidate is not None and candidate > now:
            return candidate
    return None


def is_task_due(task: dict[str, Any], now: datetime | None = None) -> bool:
    """判断任务是否到期。按小时按间隔到期；按天/按周错过时只补跑最近一次。"""
    if not task.get("enabled", True):
        return False
    now = (now or now_local()).replace(microsecond=0)
    schedule = task.get("schedule") or {}
    baseline = _task_baseline(task)

    # 按小时：距基准时间已满一个间隔即到期
    if schedule.get("type") == "hourly":
        interval = _hourly_interval(task)
        if baseline is None or interval is None:
            return False
        return baseline + interval <= now

    # 按天 / 按周：最近计划点晚于基准时间即到期
    previous = previous_scheduled_time(task, now)
    if previous is None:
        return False
    return baseline is None or baseline < previous


class TaskManager:
    """定时任务定义的增删改查与 JSON 持久化。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else DATA_DIR / "tasks.json"
        self._tasks: list[dict[str, Any]] = []
        self.reload()

    def reload(self) -> list[dict[str, Any]]:
        self._tasks = self._load()
        return self.list_tasks()

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []

        # 读取并解析 JSON，损坏时按空列表处理
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            raw_tasks = raw.get("tasks", []) if isinstance(raw, dict) else []
        except Exception as e:
            logger.warning(f"读取定时任务配置失败: {e}")
            return []

        # 逐条规范化任务记录，无效条目跳过
        tasks: list[dict[str, Any]] = []
        for item in raw_tasks:
            if not isinstance(item, dict):
                continue
            try:
                task_id = int(item.get("id"))
                action = item.get("action", "update")
                if action not in VALID_ACTIONS:
                    # 兼容旧版 "recrawl" 或未知动作，统一按增量更新处理
                    action = "update"
                schedule = normalize_schedule(item.get("schedule") or {})

                task = {
                    "id": task_id,
                    "name": str(item.get("name", "")).strip() or f"任务 {task_id}",
                    "enabled": bool(item.get("enabled", True)),
                    "action": action,
                    "post_keys": normalize_post_keys(item.get("post_keys") or []),
                    "schedule": schedule,
                    "created_at": str(item.get("created_at", "")),
                    "updated_at": str(item.get("updated_at", "")),
                    "schedule_changed_at": str(item.get("schedule_changed_at", "")),
                    "enabled_changed_at": str(item.get("enabled_changed_at", "")),
                    "last_run": item.get("last_run") if isinstance(item.get("last_run"), dict) else None,
                }
            except (TypeError, ValueError) as e:
                logger.warning(f"忽略无效的定时任务记录: {e}")
                continue
            tasks.append(task)

        return sorted(tasks, key=lambda t: t["id"])

    def _save(self) -> None:
        payload = {"version": TASKS_VERSION, "tasks": self._tasks}
        atomic_write_json(self.path, payload)

    def list_tasks(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._tasks)

    def find_task(self, task_id: int) -> dict[str, Any] | None:
        for task in self._tasks:
            if task["id"] == int(task_id):
                return copy.deepcopy(task)
        return None

    def _next_id(self) -> int:
        return max((int(t["id"]) for t in self._tasks), default=0) + 1

    def add_task(
        self,
        name: str,
        action: str,
        post_keys: list[str],
        schedule: dict[str, Any],
        enabled: bool = True,
    ) -> dict[str, Any]:
        # 校验名称唯一性和任务参数
        name = str(name).strip()
        if not name:
            raise ValueError("任务名称不能为空")
        folded_name = name.casefold()
        if any(str(t.get("name", "")).strip().casefold() == folded_name for t in self._tasks):
            raise ValueError("已存在同名任务，请换一个名称")
        if action not in VALID_ACTIONS:
            raise ValueError("不支持的任务操作类型")
        keys = normalize_post_keys(post_keys)
        if not keys:
            raise ValueError("至少需要选择一个帖子")
        normalized_schedule = normalize_schedule(schedule)

        # 生成任务记录并写回 tasks.json
        stamp = format_datetime(now_local())
        task = {
            "id": self._next_id(),
            "name": name,
            "enabled": bool(enabled),
            "action": action,
            "post_keys": keys,
            "schedule": normalized_schedule,
            "created_at": stamp,
            "updated_at": stamp,
            "schedule_changed_at": "",
            "enabled_changed_at": "",
            "last_run": None,
        }
        self._tasks.append(task)
        self._tasks.sort(key=lambda t: t["id"])
        self._save()
        logger.info(f"已创建定时任务「{name}」（id={task['id']}）")
        return copy.deepcopy(task)

    def update_task(
        self,
        task_id: int,
        *,
        name: str | None = None,
        action: str | None = None,
        post_keys: list[str] | None = None,
        schedule: dict[str, Any] | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        task = self._find_mutable(task_id)
        if task is None:
            raise ValueError("任务不存在")

        # 名称不允许与其他任务重复
        if name is not None:
            name = str(name).strip()
            if not name:
                raise ValueError("任务名称不能为空")
            folded_name = name.casefold()
            if any(
                t["id"] != task["id"]
                and str(t.get("name", "")).strip().casefold() == folded_name
                for t in self._tasks
            ):
                raise ValueError("已存在同名任务，请换一个名称")
            task["name"] = name

        # 操作与帖子列表
        if action is not None:
            if action not in VALID_ACTIONS:
                raise ValueError("不支持的任务操作类型")
            task["action"] = action
        if post_keys is not None:
            keys = normalize_post_keys(post_keys)
            if not keys:
                raise ValueError("至少需要选择一个帖子")
            task["post_keys"] = keys

        # 周期或启用状态变化时刷新对应的调度基准时间
        if schedule is not None:
            new_schedule = normalize_schedule(schedule)
            if new_schedule != task.get("schedule"):
                # 修改周期后，新周期从修改时刻开始计算，避免立即补跑旧周期
                task["schedule_changed_at"] = format_datetime(now_local())
            task["schedule"] = new_schedule
        if enabled is not None:
            new_enabled = bool(enabled)
            if new_enabled != bool(task.get("enabled", True)):
                task["enabled_changed_at"] = format_datetime(now_local())
            task["enabled"] = new_enabled

        task["updated_at"] = format_datetime(now_local())
        self._save()
        logger.info(f"已更新定时任务「{task['name']}」（id={task['id']}）")
        return copy.deepcopy(task)

    def set_enabled(self, task_id: int, enabled: bool) -> dict[str, Any]:
        task = self._find_mutable(task_id)
        if task is None:
            raise ValueError("任务不存在")
        enabled = bool(enabled)
        if enabled != bool(task.get("enabled", True)):
            # 重新启用后从当前时刻开始计算周期，避免补跑暂停期间错过的计划
            task["enabled_changed_at"] = format_datetime(now_local())
        task["enabled"] = enabled
        task["updated_at"] = format_datetime(now_local())
        self._save()
        logger.info(f"已{'启用' if enabled else '暂停'}定时任务「{task['name']}」")
        return copy.deepcopy(task)

    def delete_task(self, task_id: int) -> bool:
        task = self._find_mutable(task_id)
        if task is None:
            return False
        name = task["name"]
        self._tasks = [t for t in self._tasks if t["id"] != int(task_id)]
        self._save()
        logger.info(f"已删除定时任务「{name}」（id={task_id}）")
        return True

    def find_tasks_with_posts(self, post_keys: Iterable[str]) -> list[dict[str, Any]]:
        """返回包含任意指定 post_key 的任务副本。"""
        target = {str(k).strip() for k in post_keys if str(k).strip()}
        if not target:
            return []
        return [
            copy.deepcopy(task)
            for task in self._tasks
            if target.intersection(task.get("post_keys") or [])
        ]

    def remove_posts_from_tasks(
        self,
        post_keys: Iterable[str],
        valid_post_keys: Iterable[str] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """
        从所有定时任务中移除以删除帖子对应的 post_key。

        如果提供 valid_post_keys，还会清理任务中已不在本地存档的 post_key；
        任务没有剩余 post_key 时自动删除该任务。
        """
        target = {str(k).strip() for k in post_keys if str(k).strip()}
        if not target:
            return {"updated": [], "deleted": []}
        valid: set[str] | None = None
        if valid_post_keys is not None:
            valid = {str(k).strip() for k in valid_post_keys if str(k).strip()}

        updated: list[dict[str, Any]] = []
        deleted: list[dict[str, Any]] = []
        remaining_tasks: list[dict[str, Any]] = []
        stamp = format_datetime(now_local())
        changed = False

        # 逐个扫描受影响任务，未命中的任务保持原样
        for task in self._tasks:
            old_keys = task.get("post_keys") or []
            if not target.intersection(old_keys):
                remaining_tasks.append(task)
                continue

            new_keys = [k for k in old_keys if k not in target]
            if valid is not None:
                new_keys = [k for k in new_keys if k in valid]
            removed = [k for k in old_keys if k not in new_keys]

            # 已无剩余帖子时自动删除任务
            if not new_keys:
                deleted.append({
                    "id": task["id"],
                    "name": task["name"],
                    "removed": removed,
                })
                logger.info(
                    f"定时任务「{task['name']}」已无有效本地帖子，自动删除（id={task['id']}）"
                )
                changed = True
                continue

            # 仍有剩余帖子时更新任务
            task["post_keys"] = new_keys
            task["updated_at"] = stamp
            updated.append({
                "id": task["id"],
                "name": task["name"],
                "removed": removed,
                "remaining": len(new_keys),
            })
            logger.info(f"已从定时任务「{task['name']}」移除帖子：{', '.join(removed)}")
            changed = True
            remaining_tasks.append(task)

        if changed:
            self._tasks = remaining_tasks
            self._save()
        return {"updated": updated, "deleted": deleted}

    def record_run(self, task_id: int, result: dict[str, Any]) -> dict[str, Any] | None:
        task = self._find_mutable(task_id)
        if task is None:
            return None
        task["last_run"] = copy.deepcopy(result)
        self._save()
        return copy.deepcopy(task)

    def due_tasks(self, now: datetime | None = None) -> list[dict[str, Any]]:
        current = now or now_local()
        due = [task for task in self._tasks if is_task_due(task, current)]
        due.sort(key=lambda t: previous_scheduled_time(t, current) or current)
        return copy.deepcopy(due)

    def _find_mutable(self, task_id: int) -> dict[str, Any] | None:
        for task in self._tasks:
            if task["id"] == int(task_id):
                return task
        return None
