import json
import shutil
from pathlib import Path
from typing import Any, Callable, Tuple

from tiebashelf.config import IMAGES_DIR, MARKDOWN_DIR, POSTS_DIR
from tiebashelf.logger import logger
from tiebashelf.markdown_builder import convert_post_json_to_markdown
from tiebashelf.queries import QueryError
from tiebashelf.spider.index_manage import IndexManager
from tiebashelf.spider.type_models import PostData
from tiebashelf.utils import atomic_copy_file, atomic_write_json


class ImportConflictError(QueryError):
    """导入时存在本地冲突且未指定处理策略。"""

    code = "import_conflict"

    def __init__(self, conflicts: list[dict[str, Any]]):
        sanitized = [
            {key: value for key, value in item.items() if not str(key).startswith("_")}
            for item in conflicts
        ]
        self.conflicts = sanitized
        self.details = {"conflicts": sanitized}
        keys = "、".join(str(item.get("post_key")) for item in conflicts)
        super().__init__(
            f"以下帖子与本地存档冲突：{keys}。请使用 --conflict merge 或 --conflict skip 指定处理方式"
        )


def preview_export(export_dir: str | Path) -> dict | None:
    """解析导出文件夹中的 export.json，校验格式。

    Args:
        export_dir: TiebaShelf_share_xxx 文件夹路径

    Returns:
        export.json 数据，或 None（失败时）
    """
    export_dir = Path(export_dir)
    export_json_path = export_dir / "export.json"

    if not export_json_path.exists():
        logger.error(f"未找到 export.json: {export_json_path}")
        return None

    try:
        with open(export_json_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        logger.error(f"export.json 格式错误: {e}")
        return None

    version = data.get("export_version", "")
    if version != "1.0":
        logger.warning(f"不支持的导出版本: {version}")

    return data


def get_post_integrity(export_dir: Path, post_entry: dict) -> tuple[bool, str]:
    """检查单个帖子的文件是否完整。

    Returns:
        (完整?, 缺失描述)
    """
    missing = []
    if not (export_dir / post_entry['file_path']).exists():
        missing.append("原始JSON")
    if not (export_dir / post_entry['markdown']).exists():
        missing.append("Markdown")
    if not (export_dir / post_entry['images_dir']).exists():
        missing.append("图片目录")
    if missing:
        return False, f"数据不完整（缺失: {'/'.join(missing)}）"
    return True, ""


def analyze_export(
    export_dir: str | Path,
    export_data: dict,
    index_manager: IndexManager,
) -> list[dict[str, Any]]:
    """分析导出包中的帖子：完整性、本地冲突及楼层信息。"""
    export_dir = Path(export_dir)
    try:
        index, _ = index_manager.load_index()
    except Exception as e:
        logger.error(f"加载索引失败: {e}")
        index = {}

    posts = export_data.get('posts', []) if isinstance(export_data, dict) else []
    analysis: list[dict[str, Any]] = []
    for post_entry in posts:
        if not isinstance(post_entry, dict):
            continue
        post_id = str(post_entry.get('post_id', ''))
        see_lz = bool(post_entry.get('see_lz'))
        post_key = f"{post_id}_{'see_lz' if see_lz else 'full'}"
        display_name = post_entry.get('display_name', post_key)
        existing = index.get(post_key)
        conflict = existing is not None
        local_floor = existing.get('max_floor_number', '?') if existing else None
        import_floor = post_entry.get('max_floor_number', '?')
        try:
            valid, reason = get_post_integrity(export_dir, post_entry)
        except Exception as e:
            valid, reason = False, f"导出条目格式错误: {e}"
        analysis.append({
            "post_key": post_key,
            "post_id": post_id,
            "see_lz": see_lz,
            "display_name": display_name,
            "conflict": conflict,
            "local_max_floor": local_floor,
            "import_max_floor": import_floor,
            "valid": valid,
            "reason": reason,
            "_entry": post_entry,
        })
    return analysis


def import_posts(
    export_dir: str | Path,
    export_data: dict,
    selected_post_keys: list[str],
    index_manager: IndexManager,
    *,
    conflict_policy: str | None = None,
    on_conflict: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """按选中帖子导入导出包，返回每个帖子的导入结果。"""
    export_dir = Path(export_dir)
    selected = list(dict.fromkeys(str(key) for key in selected_post_keys))
    analysis = analyze_export(export_dir, export_data, index_manager)
    info_by_key = {item["post_key"]: item for item in analysis}

    selected_infos = [info_by_key[key] for key in selected if key in info_by_key]
    conflicts = [
        info for info in selected_infos if info["valid"] and info["conflict"]
    ]
    if conflicts and on_conflict is None and conflict_policy is None:
        raise ImportConflictError(conflicts)
    if (
        conflicts
        and on_conflict is None
        and conflict_policy not in ("merge", "skip")
    ):
        raise ValueError("conflict_policy 只能是 merge 或 skip")

    success = 0
    skipped = 0
    failed = 0
    items: list[dict[str, Any]] = []

    def add_item(info: dict[str, Any], status: str, error: str | None = None) -> None:
        item = {
            "post_key": info["post_key"],
            "display_name": info["display_name"],
            "conflict": info["conflict"],
            "valid": info["valid"],
            "local_max_floor": info["local_max_floor"],
            "import_max_floor": info["import_max_floor"],
            "status": status,
        }
        if error:
            item["error"] = error
        items.append(item)

    for key in selected:
        info = info_by_key.get(key)
        if info is None:
            failed += 1
            items.append({
                "post_key": key,
                "status": "error",
                "error": "导出包中不存在该帖子",
            })
            continue

        if not info["valid"]:
            skipped += 1
            add_item(info, "skipped", info["reason"] or "数据不完整")
            continue

        if info["conflict"]:
            if on_conflict is not None:
                try:
                    decision = on_conflict(info)
                except Exception as e:
                    logger.warning(f"冲突处理回调失败: {e}")
                    decision = "skip"
            else:
                decision = conflict_policy
            if decision not in ("merge", "skip"):
                decision = "skip"
            if decision == "skip":
                logger.info(f"跳过导入: 「{info['display_name']}」")
                skipped += 1
                add_item(info, "skipped", "帖子已存在，已跳过")
                continue

        post_entry = info["_entry"]
        display_name = info["display_name"]

        try:
            # 图片（两种模式一样）
            images_subdir = Path(post_entry['images_dir'])
            src_images = export_dir / images_subdir
            dst_images = IMAGES_DIR / images_subdir.name
            if src_images.exists():
                shutil.copytree(src_images, dst_images, dirs_exist_ok=True)

            json_filename = Path(post_entry['file_path']).name
            src_json = export_dir / "posts" / json_filename
            dst_json = POSTS_DIR / json_filename

            if info["conflict"]:
                # === 合并模式 ===
                if src_json.exists() and dst_json.exists():
                    with open(dst_json, 'r', encoding='utf-8') as f:
                        local_data = json.load(f)
                    with open(src_json, 'r', encoding='utf-8') as f:
                        import_data = json.load(f)

                    local_floors = {f['floor_number']: f for f in local_data['floors']}
                    for f in import_data['floors']:
                        if f['floor_number'] not in local_floors:
                            local_floors[f['floor_number']] = f

                    merged_floors = [local_floors[fn] for fn in sorted(local_floors)]
                    local_data['floors'] = merged_floors
                    local_data['total_floors'] = len(merged_floors)
                    local_data['total_pages'] = max(
                        local_data.get('total_pages', 0),
                        import_data.get('total_pages', 0),
                    )
                    local_data['max_floor_number'] = max(
                        (f['floor_number'] for f in merged_floors), default=0
                    )

                    atomic_write_json(dst_json, local_data)

                    # 从合并后的 JSON 重新生成 MD
                    if dst_json.exists():
                        convert_post_json_to_markdown(dst_json, apply_patch=True)
            else:
                # === 新帖模式 ===
                if src_json.exists():
                    atomic_copy_file(src_json, dst_json)

                md_filename = Path(post_entry['markdown']).name
                src_md = export_dir / "markdowns" / md_filename
                dst_md = MARKDOWN_DIR / md_filename
                if src_md.exists():
                    shutil.copy2(src_md, dst_md)

            # 更新索引
            if dst_json.exists():
                with open(dst_json, 'r', encoding='utf-8') as f:
                    post_data: PostData = json.load(f)
                index_manager.add_to_index(post_data, preserve_last_crawled=True)

            logger.info(f"导入成功: 「{display_name}」")
            success += 1
            add_item(info, "success")
        except Exception as e:
            logger.error(f"导入失败「{display_name}」: {e}")
            failed += 1
            add_item(info, "error", str(e))

    return {
        "total": len(selected),
        "success": success,
        "skipped": skipped,
        "failed": failed,
        "items": items,
    }


def _ask_conflict_with_qmessagebox(info: dict[str, Any], parent) -> str:
    from PySide6.QtWidgets import QMessageBox

    msg_box = QMessageBox(parent)
    msg_box.setWindowTitle("帖子已存在")
    msg_box.setText(
        f"帖子「{info['display_name']}」本地已存在。\n"
        f"本地版本：{info['local_max_floor']}楼 | 导入版本：{info['import_max_floor']}楼\n"
        f"是否将导入内容合并到本地版本？"
    )
    msg_box.addButton("合并", QMessageBox.ButtonRole.YesRole)
    cancel_btn = msg_box.addButton("取消", QMessageBox.ButtonRole.NoRole)
    msg_box.setDefaultButton(cancel_btn)
    msg_box.setIcon(QMessageBox.Icon.Question)
    msg_box.exec()
    return "merge" if msg_box.clickedButton() != cancel_btn else "skip"


def import_selected(
    export_dir: str | Path,
    export_data: dict,
    selected_post_keys: list[str],
    index_manager: IndexManager,
    parent=None,
) -> Tuple[int, int, int]:
    """导入选中的帖子（GUI 使用，冲突时弹出对话框）。

    返回:
        (success_count, skipped_count, failed_count)
    """
    report = import_posts(
        export_dir,
        export_data,
        selected_post_keys,
        index_manager,
        on_conflict=lambda info: _ask_conflict_with_qmessagebox(info, parent),
    )
    return report["success"], report["skipped"], report["failed"]
