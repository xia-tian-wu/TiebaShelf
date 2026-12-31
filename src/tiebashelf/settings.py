"""
应用设置管理与 JSON 持久化（纯标准库，不依赖 Qt）。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from tiebashelf.config import SETTINGS_PATH
from tiebashelf.logger import logger
from tiebashelf.utils import atomic_write_json

SETTINGS_VERSION = 1

VALID_CLOSE_ACTIONS = ("ask", "minimize_to_tray", "quit")
BOOL_SETTING_KEYS = (
    "notifications_enabled",
    "notify_task_finished",
    "check_update_on_startup",
)

DEFAULT_SETTINGS: dict[str, Any] = {
    "close_action": "ask",
    "notifications_enabled": True,
    "notify_task_finished": True,
    "check_update_on_startup": True,
    "last_update_check": "",
    "cli_path": "",
}


def normalize_settings(raw: Any) -> dict[str, Any]:
    """校验并规范化设置内容，非法或缺失字段回退默认值。"""
    result = copy.deepcopy(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return result

    close_action = raw.get("close_action")
    if close_action in VALID_CLOSE_ACTIONS:
        result["close_action"] = close_action

    for key in BOOL_SETTING_KEYS:
        value = raw.get(key)
        if isinstance(value, bool):
            result[key] = value

    last_update_check = raw.get("last_update_check")
    if isinstance(last_update_check, str):
        result["last_update_check"] = last_update_check.strip()

    cli_path = raw.get("cli_path")
    if isinstance(cli_path, str):
        result["cli_path"] = cli_path.strip()

    return result


class SettingsManager:
    """读取、修改并保存 data/settings.json。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else SETTINGS_PATH
        self._settings: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS)
        self.reload()

    def reload(self) -> dict[str, Any]:
        self._settings = self._load()
        return self.as_dict()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            settings = copy.deepcopy(DEFAULT_SETTINGS)
            self._settings = settings
            try:
                self._save()
                logger.info(f"设置文件不存在，已创建默认设置：{self.path}")
            except Exception as e:
                logger.warning(f"创建设置文件失败，将使用默认设置: {e}")
            return settings

        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as e:
            logger.warning(f"读取设置文件失败，已使用默认设置: {e}")
            return copy.deepcopy(DEFAULT_SETTINGS)

        return normalize_settings(raw)

    def as_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self._settings)

    def get(self, key: str, default: Any = None) -> Any:
        return copy.deepcopy(self._settings.get(key, default))

    def set(self, key: str, value: Any) -> None:
        self.update(**{key: value})

    def update(self, **values: Any) -> None:
        """校验所有待修改项后一次性写入，值未变化时不落盘。"""
        normalized: dict[str, Any] = {}

        for key, value in values.items():
            if key == "close_action":
                if value not in VALID_CLOSE_ACTIONS:
                    raise ValueError(f"无效的关闭行为设置: {value!r}")
                normalized[key] = value
            elif key in BOOL_SETTING_KEYS:
                if not isinstance(value, bool):
                    raise ValueError(f"设置项 {key} 必须为布尔值")
                normalized[key] = value
            elif key in ("last_update_check", "cli_path"):
                if not isinstance(value, str):
                    raise ValueError(f"设置项 {key} 必须为字符串")
                normalized[key] = value.strip()
            else:
                raise ValueError(f"未知的设置项: {key}")

        changed = {
            key: value
            for key, value in normalized.items()
            if self._settings.get(key) != value
        }
        if not changed:
            return

        previous = copy.deepcopy(self._settings)
        self._settings.update(changed)
        try:
            self._save()
        except Exception:
            self._settings = previous
            raise

    def _save(self) -> None:
        payload = {
            "version": SETTINGS_VERSION,
            "close_action": self._settings["close_action"],
            "notifications_enabled": self._settings["notifications_enabled"],
            "notify_task_finished": self._settings["notify_task_finished"],
            "check_update_on_startup": self._settings["check_update_on_startup"],
            "last_update_check": self._settings["last_update_check"],
            "cli_path": self._settings["cli_path"],
        }
        atomic_write_json(self.path, payload)
