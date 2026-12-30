"""
Windows 通知身份注册。

在创建 QApplication 之前设置进程的 AppUserModelID，并在当前用户注册表中登记
通知显示名称与图标，避免通知头部显示为 Python 或 AUMID 字符串。
"""
from __future__ import annotations

import ctypes
import os
import shutil
import sys
from pathlib import Path

from tiebashelf.config import PACKAGE_DIR
from tiebashelf.logger import logger

APP_DISPLAY_NAME = "TiebaShelf"
APP_USER_MODEL_ID = "XiaTianWu.TiebaShelf"


def _resolve_icon_path() -> Path | None:
    """返回持久可访问的通知图标路径；必要时复制到 LOCALAPPDATA。"""
    src = PACKAGE_DIR / "ui" / "momo.ico"
    if not src.exists():
        return None

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        try:
            dst = Path(local_app_data) / "XiaTianWu" / "TiebaShelf" / "momo.ico"
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not dst.exists() or dst.read_bytes() != src.read_bytes():
                shutil.copy2(src, dst)
            return dst
        except OSError as e:
            logger.warning(f"复制通知图标失败，将使用程序目录图标: {e}")

    return src.resolve()


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            APP_USER_MODEL_ID
        )
    except Exception as e:
        logger.warning(f"设置 Windows 应用标识失败: {e}")


def _register_in_registry(icon_path: Path | None) -> None:
    if sys.platform != "win32":
        return
    try:
        import winreg

        key_path = rf"Software\Classes\AppUserModelId\{APP_USER_MODEL_ID}"
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            key_path,
            0,
            winreg.KEY_READ | winreg.KEY_SET_VALUE,
        ) as key:
            values: list[tuple[str, int, object]] = [
                ("DisplayName", winreg.REG_EXPAND_SZ, APP_DISPLAY_NAME),
                ("ShowInSettings", winreg.REG_DWORD, 1),
            ]
            if icon_path is not None:
                values.append(("IconUri", winreg.REG_EXPAND_SZ, str(icon_path)))

            for name, value_type, value in values:
                try:
                    current, current_type = winreg.QueryValueEx(key, name)
                    if current == value and current_type == value_type:
                        continue
                except FileNotFoundError:
                    pass
                winreg.SetValueEx(key, name, 0, value_type, value)
    except Exception as e:
        logger.warning(f"注册 Windows 通知身份失败: {e}")


def register_windows_notification_identity() -> None:
    """初始化 Windows 通知身份，应在创建 QApplication 之前调用。"""
    if sys.platform != "win32":
        return
    _set_windows_app_id()
    _register_in_registry(_resolve_icon_path())
