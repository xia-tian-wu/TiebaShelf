"""全局单实例/互斥锁：GUI 与 CLI 共用，不依赖 Qt。"""
from __future__ import annotations

import sys

INSTANCE_MUTEX_NAME = "Local\\TiebaShelf_SingleInstance"


class InstanceLock:
    """持有中的实例锁，退出时调用 release()；进程崩溃时由系统自动释放。"""

    def __init__(self, release_callback=None):
        self._release_callback = release_callback
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._release_callback is not None:
            try:
                self._release_callback()
            except Exception:
                pass


def acquire_instance_lock(name: str = INSTANCE_MUTEX_NAME) -> InstanceLock | None:
    """尝试获取全局实例锁，已有实例（GUI 或 CLI）运行时返回 None。"""
    if sys.platform == "win32":
        return _acquire_windows_mutex(name)
    return _acquire_posix_file_lock(name)


def _acquire_windows_mutex(name: str) -> InstanceLock | None:
    import ctypes
    from ctypes import wintypes

    ERROR_ALREADY_EXISTS = 183
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    create_mutex.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    handle = create_mutex(None, False, name)
    last_error = ctypes.get_last_error()
    if not handle:
        raise OSError(last_error, f"创建实例锁失败: {name}")

    if last_error == ERROR_ALREADY_EXISTS:
        close_handle(handle)
        return None

    return InstanceLock(lambda: close_handle(handle))


def _acquire_posix_file_lock(name: str) -> InstanceLock | None:
    import fcntl
    import tempfile
    from pathlib import Path

    flock = getattr(fcntl, "flock")
    lock_ex = getattr(fcntl, "LOCK_EX")
    lock_nb = getattr(fcntl, "LOCK_NB")
    lock_un = getattr(fcntl, "LOCK_UN")

    safe_name = name.replace("\\", "_").replace("/", "_")
    lock_path = Path(tempfile.gettempdir()) / f"{safe_name}.lock"
    lock_file = open(lock_path, "a+", encoding="utf-8")
    try:
        flock(lock_file.fileno(), lock_ex | lock_nb)
    except OSError:
        lock_file.close()
        return None

    def release() -> None:
        try:
            flock(lock_file.fileno(), lock_un)
        finally:
            lock_file.close()

    return InstanceLock(release)
