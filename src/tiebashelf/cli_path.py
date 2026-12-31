"""管理当前用户 PATH 中的 TiebaShelf CLI 命令路径（纯标准库，不依赖 Qt）。"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

try:
    import winreg
except ImportError:  # pragma: no cover - 非 Windows 环境
    winreg = None

CLI_WRAPPER_NAME = "tiebashelf.cmd"
CLI_EXE_NAME = "TiebaShelfCLI.exe"
REGISTRY_SUBKEY = "Environment"
REGISTRY_VALUE_NAME = "Path"


class CliPathError(RuntimeError):
    """定位 CLI 目录或读写用户 PATH 失败。"""


@dataclass(frozen=True)
class CliPathStatus:
    cli_dir: Path | None
    in_user_path: bool
    stale_entries: tuple[str, ...]


def resolve_cli_dir(install_dir: Path | str | None = None) -> Path | None:
    """返回发布包中的有效 cli 目录；目录不存在或缺少文件时返回 None。"""
    if install_dir is None:
        from tiebashelf.config import INSTALL_DIR

        base_dir = INSTALL_DIR
    else:
        base_dir = Path(install_dir)
    cli_dir = (base_dir / "cli").resolve()
    if _is_tiebashelf_cli_dir(cli_dir):
        return cli_dir
    return None


def get_cli_path_status(
    cli_dir: Path,
    previous_cli_dirs: Iterable[Path | str] = (),
) -> CliPathStatus:
    """检查当前 cli 目录是否在用户 PATH 中，并找出旧位置记录。"""
    cli_dir = Path(cli_dir).expanduser().resolve()
    target_norm = _normalize_path_entry(str(cli_dir))
    previous_norms = _normalize_previous(previous_cli_dirs)

    raw, _ = _read_path_value()
    in_user_path = False
    stale_entries: list[str] = []
    seen: set[str] = set()
    for entry in _split_path(raw):
        norm = _normalize_path_entry(entry)
        if not norm:
            continue
        if norm == target_norm:
            in_user_path = True
            continue
        if _is_ours_entry(entry, target_norm, previous_norms) and entry not in seen:
            seen.add(entry)
            stale_entries.append(entry)

    return CliPathStatus(
        cli_dir=cli_dir,
        in_user_path=in_user_path,
        stale_entries=tuple(stale_entries),
    )


def update_cli_path(
    cli_dir: Path,
    previous_cli_dirs: Iterable[Path | str] = (),
) -> bool:
    """把当前 cli 目录写入用户 PATH，并覆盖旧位置或重复记录。返回是否修改了 PATH。"""
    cli_dir = Path(cli_dir).expanduser().resolve()
    if not _is_tiebashelf_cli_dir(cli_dir):
        raise CliPathError(
            "CLI 目录不完整，需要同时包含 tiebashelf.cmd 和 TiebaShelfCLI.exe"
        )

    raw, value_type = _read_path_value()
    target_entry = str(cli_dir)
    target_norm = _normalize_path_entry(target_entry)
    previous_norms = _normalize_previous(previous_cli_dirs)

    new_raw, changed = _plan_path_update(
        raw, target_entry, target_norm, previous_norms
    )
    if not changed or new_raw is None:
        return False

    _write_path_value(new_raw, value_type)
    _update_process_path_after_update(target_entry, target_norm, previous_norms)
    _broadcast_environment_change()
    return True


def remove_cli_path(
    cli_dir: Path,
    previous_cli_dirs: Iterable[Path | str] = (),
) -> bool:
    """从用户 PATH 移除当前及旧位置的 TiebaShelf CLI 记录。返回是否修改了 PATH。"""
    cli_dir = Path(cli_dir).expanduser().resolve()
    target_norm = _normalize_path_entry(str(cli_dir))
    previous_norms = _normalize_previous(previous_cli_dirs)

    raw, value_type = _read_path_value()
    new_raw, changed = _plan_path_removal(raw, target_norm, previous_norms)
    if not changed or new_raw is None:
        return False

    _write_path_value(new_raw, value_type)
    _update_process_path_after_removal(target_norm, previous_norms)
    _broadcast_environment_change()
    return True


def _is_tiebashelf_cli_dir(path: Path) -> bool:
    try:
        return (path / CLI_WRAPPER_NAME).is_file() and (path / CLI_EXE_NAME).is_file()
    except OSError:
        return False


def _normalize_path_entry(entry: str) -> str:
    text = entry.strip().strip('"')
    if not text:
        return ""
    try:
        text = os.path.expandvars(text)
        text = os.path.expanduser(text)
        return os.path.normcase(os.path.normpath(text))
    except (OSError, ValueError):
        return ""


def _normalize_previous(previous_cli_dirs: Iterable[Path | str]) -> set[str]:
    result: set[str] = set()
    for item in previous_cli_dirs:
        if item is None:
            continue
        norm = _normalize_path_entry(str(item))
        if norm:
            result.add(norm)
    return result


def _split_path(raw: str) -> list[str]:
    return [part for part in raw.split(";") if part.strip()]


def _entry_is_cli_dir(entry: str) -> bool:
    text = entry.strip().strip('"')
    if not text:
        return False
    try:
        path = Path(os.path.expandvars(os.path.expanduser(text)))
        return _is_tiebashelf_cli_dir(path)
    except (OSError, ValueError):
        return False


def _entry_looks_like_tiebashelf_cli(entry: str) -> bool:
    """识别已移动/删除后仍残留在 PATH 中的 TiebaShelf\\cli 旧路径。"""
    text = entry.strip().strip('"')
    if not text:
        return False
    try:
        path = Path(os.path.expandvars(os.path.expanduser(text)))
    except (OSError, ValueError):
        return False
    return path.name.casefold() == "cli" and "tiebashelf" in path.parent.name.casefold()


def _is_ours_entry(entry: str, target_norm: str, previous_norms: set[str]) -> bool:
    norm = _normalize_path_entry(entry)
    if not norm:
        return False
    if norm == target_norm or norm in previous_norms:
        return True
    return _entry_is_cli_dir(entry) or _entry_looks_like_tiebashelf_cli(entry)


def _plan_path_update(
    raw: str,
    target_entry: str,
    target_norm: str,
    previous_norms: set[str],
) -> tuple[str | None, bool]:
    entries = _split_path(raw)
    kept: list[str] = []
    removed: list[str] = []
    first_index: int | None = None
    target_match_count = 0

    for entry in entries:
        if _is_ours_entry(entry, target_norm, previous_norms):
            if first_index is None:
                first_index = len(kept)
            removed.append(entry)
            if _normalize_path_entry(entry) == target_norm:
                target_match_count += 1
        else:
            kept.append(entry)

    stale_removed = any(
        _normalize_path_entry(entry) != target_norm for entry in removed
    )
    if target_match_count == 1 and not stale_removed:
        return None, False

    insert_at = first_index if first_index is not None else len(kept)
    insert_at = min(insert_at, len(kept))
    new_entries = kept[:]
    new_entries.insert(insert_at, target_entry)
    new_raw = ";".join(new_entries)
    if new_raw == raw:
        return None, False
    return new_raw, True


def _plan_path_removal(
    raw: str,
    target_norm: str,
    previous_norms: set[str],
) -> tuple[str | None, bool]:
    kept: list[str] = []
    removed = False
    for entry in _split_path(raw):
        if _is_ours_entry(entry, target_norm, previous_norms):
            removed = True
        else:
            kept.append(entry)
    if not removed:
        return None, False
    new_raw = ";".join(kept)
    if new_raw == raw:
        return None, False
    return new_raw, True


def _update_process_path_after_update(
    target_entry: str,
    target_norm: str,
    previous_norms: set[str],
) -> None:
    raw = os.environ.get("PATH", "")
    kept = [
        entry
        for entry in _split_path(raw)
        if not _is_ours_entry(entry, target_norm, previous_norms)
    ]
    kept.append(target_entry)
    os.environ["PATH"] = ";".join(kept)


def _update_process_path_after_removal(
    target_norm: str,
    previous_norms: set[str],
) -> None:
    raw = os.environ.get("PATH", "")
    kept = [
        entry
        for entry in _split_path(raw)
        if not _is_ours_entry(entry, target_norm, previous_norms)
    ]
    os.environ["PATH"] = ";".join(kept)


def _require_winreg():
    if sys.platform != "win32" or winreg is None:
        raise CliPathError("仅支持在 Windows 上管理用户 PATH")
    return winreg


def _read_path_value(key_path: str = REGISTRY_SUBKEY) -> tuple[str, int]:
    wr = _require_winreg()
    try:
        with wr.OpenKey(wr.HKEY_CURRENT_USER, key_path, 0, wr.KEY_READ) as key:
            try:
                value, value_type = wr.QueryValueEx(key, REGISTRY_VALUE_NAME)
            except FileNotFoundError:
                return "", wr.REG_EXPAND_SZ
    except FileNotFoundError:
        return "", wr.REG_EXPAND_SZ
    except OSError as e:
        raise CliPathError(f"读取用户 PATH 失败: {e}") from e

    if not isinstance(value, str):
        value = str(value)
    if value_type not in (wr.REG_SZ, wr.REG_EXPAND_SZ):
        value_type = wr.REG_EXPAND_SZ
    return value, value_type


def _write_path_value(
    value: str,
    value_type: int,
    key_path: str = REGISTRY_SUBKEY,
) -> None:
    wr = _require_winreg()
    try:
        with wr.CreateKeyEx(
            wr.HKEY_CURRENT_USER,
            key_path,
            0,
            wr.KEY_SET_VALUE,
        ) as key:
            wr.SetValueEx(key, REGISTRY_VALUE_NAME, 0, value_type, value)
    except OSError as e:
        raise CliPathError(f"写入用户 PATH 失败: {e}") from e


def _broadcast_environment_change() -> None:
    """通知资源管理器等窗口环境变量已变化；失败不影响 PATH 已写入的结果。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        send_message_timeout = user32.SendMessageTimeoutW
        send_message_timeout.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPCWSTR,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        send_message_timeout.restype = ctypes.c_size_t
        result = ctypes.c_size_t()
        send_message_timeout(
            0xFFFF,  # HWND_BROADCAST
            0x001A,  # WM_SETTINGCHANGE
            0,
            "Environment",
            0x0002,  # SMTO_ABORTIFHUNG
            5000,
            ctypes.byref(result),
        )
    except Exception:
        pass
