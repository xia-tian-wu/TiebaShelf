"""
软件更新检查（纯标准库，不依赖 Qt）。
"""
from __future__ import annotations

import json
import re
from urllib import error, request

from tiebashelf.config import APP_VERSION

RELEASES_API_URL = "https://api.github.com/repos/xia-tian-wu/TiebaShelf/releases/latest"
RELEASES_PAGE_URL = "https://github.com/xia-tian-wu/TiebaShelf/releases"

_VERSION_PREFIX = re.compile(r"^[vV]?\s*(\d+(?:\.\d+)*)")


class UpdateCheckError(RuntimeError):
    """获取或解析更新信息失败。"""


def parse_version(value: str) -> tuple[int, ...] | None:
    """从版本号或 tag 中提取数字部分，例如 v2.8.1 -> (2, 8, 1)。"""
    if not isinstance(value, str):
        return None
    match = _VERSION_PREFIX.match(value.strip())
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def is_newer_version(latest: str, current: str) -> bool:
    """latest 是否比 current 更新。"""
    latest_parts = parse_version(latest)
    current_parts = parse_version(current)
    if latest_parts is None or current_parts is None:
        return False

    length = max(len(latest_parts), len(current_parts))
    latest_padded = latest_parts + (0,) * (length - len(latest_parts))
    current_padded = current_parts + (0,) * (length - len(current_parts))
    return latest_padded > current_padded


def parse_latest_release(payload: object) -> dict[str, str]:
    """从 GitHub Releases API 响应中提取更新信息。"""
    if not isinstance(payload, dict):
        raise UpdateCheckError("更新接口返回格式异常")

    tag = str(payload.get("tag_name") or payload.get("name") or "").strip()
    if not tag or parse_version(tag) is None:
        raise UpdateCheckError("无法识别最新版本号")

    version = tag[1:].strip() if tag[:1] in ("v", "V") else tag
    url = str(payload.get("html_url") or RELEASES_PAGE_URL).strip()
    notes = str(payload.get("body") or "").strip()
    name = str(payload.get("name") or tag).strip()
    published_at = str(payload.get("published_at") or "").strip()

    return {
        "version": version,
        "tag": tag,
        "name": name,
        "url": url or RELEASES_PAGE_URL,
        "notes": notes,
        "published_at": published_at,
    }


def fetch_latest_release(timeout: float = 8.0) -> dict[str, str]:
    """请求 GitHub 最新 Release 信息。"""
    req = request.Request(
        RELEASES_API_URL,
        headers={
            "User-Agent": f"TiebaShelf/{APP_VERSION}",
            "Accept": "application/vnd.github+json",
        },
    )

    try:
        with request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except error.HTTPError as e:
        if e.code == 404:
            raise UpdateCheckError("当前没有可用的 Release 版本") from e
        if e.code == 403:
            raise UpdateCheckError("GitHub API 访问受限（可能触发频率限制）") from e
        raise UpdateCheckError(f"更新服务器返回错误（HTTP {e.code}）") from e
    except error.URLError as e:
        raise UpdateCheckError(f"网络连接失败：{e.reason}") from e
    except TimeoutError as e:
        raise UpdateCheckError("检查更新超时") from e
    except OSError as e:
        raise UpdateCheckError(f"检查更新失败：{e}") from e

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        raise UpdateCheckError("更新接口返回内容无法解析") from e

    return parse_latest_release(payload)
