"""TiebaShelf CLI 入口与命令分发（不依赖 PySide6）。"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

from tiebashelf import management, operations, queries
from tiebashelf.config import APP_VERSION
from tiebashelf.instance_guard import acquire_instance_lock
from tiebashelf.logger import logger
from tiebashelf.queries import QueryError


class InstanceLockedError(Exception):
    code = "already_running"


class UserInterruptedError(Exception):
    code = "interrupted"


class _ChineseArgumentParser(argparse.ArgumentParser):
    """把 argparse 自带的 help 选项说明改成中文。"""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("add_help", False)
        super().__init__(*args, **kwargs)
        self._positionals.title = "位置参数"
        self._optionals.title = "选项"
        self.add_argument("-h", "--help", action="help", help="显示帮助信息并退出")

    @staticmethod
    def _localize_usage(text: str) -> str:
        if text.startswith("usage: "):
            return "用法: " + text[len("usage: ") :]
        return text

    def format_usage(self) -> str:
        return self._localize_usage(super().format_usage())

    def format_help(self) -> str:
        return self._localize_usage(super().format_help())


ACTION_LABELS = {
    "crawl": "爬取",
    "update": "增量更新",
    "recrawl": "重新爬取",
    "delete": "删除",
    "tag": "更新标签",
    "pin": "置顶",
    "unpin": "取消置顶",
    "export": "导出",
    "import": "导入",
}
ITEM_STATUS_LABELS = {
    "success": "成功",
    "no_update": "无更新",
    "skipped": "跳过",
    "error": "失败",
}
TASK_STATUS_LABELS = {
    "success": "成功",
    "no_update": "无更新",
    "partial": "部分成功",
    "failed": "失败",
}


def _reconfigure_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _extract_global_flags(argv: list[str]) -> tuple[list[str], bool, bool]:
    cleaned: list[str] = []
    json_mode = False
    verbose = False
    for arg in argv:
        if arg == "--json":
            json_mode = True
        elif arg in ("-v", "--verbose"):
            verbose = True
        else:
            cleaned.append(arg)
    return cleaned, json_mode, verbose


def _configure_cli_logging(verbose: bool) -> None:
    level = logging.INFO if verbose else logging.WARNING
    logger.setLevel(level)
    for handler in logger.handlers:
        handler.setLevel(level)
        if isinstance(handler, logging.StreamHandler):
            try:
                handler.setStream(sys.stderr)
            except Exception:
                pass


def _add_default_mode_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--mode",
        choices=("full", "see_lz"),
        default=argparse.SUPPRESS,
        help="纯数字帖子 ID 的默认模式（默认 full）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _ChineseArgumentParser(
        prog="tiebashelf",
        description="TiebaShelf 命令行工具：查询、爬取与管理本地帖子存档和定时任务。",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出命令结果")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出详细日志到 stderr")
    parser.add_argument(
        "--mode",
        choices=("full", "see_lz"),
        default=None,
        help="爬取与管理命令的默认模式（默认 full；单个参数后缀优先）",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"TiebaShelf v{APP_VERSION}",
        help="显示程序版本号并退出",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("stats", help="显示存档和定时任务统计")

    post_parser = subparsers.add_parser("post", help="查询或爬取帖子")
    post_subparsers = post_parser.add_subparsers(dest="post_command", required=True)

    post_list = post_subparsers.add_parser("list", help="列出帖子")
    post_list.add_argument(
        "--mode",
        choices=("full", "see_lz"),
        default=argparse.SUPPRESS,
        help="按爬取模式过滤",
    )
    post_list.add_argument("--tag", help="按标签过滤")
    post_list.add_argument("--pinned", action="store_true", help="只看置顶帖子")
    post_list.add_argument("--unpinned", action="store_true", help="只看未置顶帖子")
    post_list.add_argument("--limit", type=int, help="最多返回多少条")

    post_get = post_subparsers.add_parser("get", help="查看帖子内容")
    post_get.add_argument("post_key", help="post_key，例如 123456_full 或 123456_see_lz")
    post_get.add_argument("--floor", type=int, help="只查看指定楼层号")

    post_search = post_subparsers.add_parser("search", help="搜索帖子")
    post_search.add_argument("keyword", help="搜索关键词")
    post_search.add_argument("--title-only", action="store_true", help="只搜索标题、标签等元数据")
    post_search.add_argument("--limit", type=int, help="最多返回多少条")

    for action, help_text in (
        ("crawl", "爬取新帖子"),
        ("update", "增量更新本地已有帖子"),
        ("recrawl", "强制重新爬取本地已有帖子"),
    ):
        crawl_parser = post_subparsers.add_parser(action, help=help_text)
        crawl_parser.add_argument(
            "posts",
            nargs="+",
            metavar="POST",
            help="帖子 ID、post_key 或贴吧链接；可一次传多个",
        )
        crawl_parser.add_argument(
            "--mode",
            choices=("full", "see_lz"),
            default=argparse.SUPPRESS,
            help="本次命令的默认模式（默认 full；单个参数后缀优先）",
        )

    post_delete = post_subparsers.add_parser("delete", help="删除本地帖子及关联数据")
    post_delete.add_argument(
        "posts", nargs="+", metavar="POST", help="帖子 ID、post_key；可一次传多个"
    )
    post_delete.add_argument("--yes", action="store_true", help="确认删除（必需）")
    _add_default_mode_argument(post_delete)

    post_tag = post_subparsers.add_parser("tag", help="添加、移除或设置帖子标签")
    post_tag.add_argument(
        "posts", nargs="+", metavar="POST", help="帖子 ID、post_key；可一次传多个"
    )
    post_tag.add_argument(
        "--add", action="append", default=[], metavar="TAG", help="添加标签，可重复"
    )
    post_tag.add_argument(
        "--remove", action="append", default=[], metavar="TAG", help="移除标签，可重复"
    )
    post_tag.add_argument(
        "--set",
        dest="set_tags",
        action="append",
        default=None,
        metavar="TAG",
        help="覆盖设置为指定标签，可重复",
    )
    post_tag.add_argument("--clear", action="store_true", help="清空所有标签")
    _add_default_mode_argument(post_tag)

    for action, help_text in (("pin", "置顶帖子"), ("unpin", "取消置顶帖子")):
        pin_parser = post_subparsers.add_parser(action, help=help_text)
        pin_parser.add_argument(
            "posts", nargs="+", metavar="POST", help="帖子 ID、post_key；可一次传多个"
        )
        _add_default_mode_argument(pin_parser)

    export_parser = subparsers.add_parser("export", help="导出帖子为分享包")
    export_parser.add_argument(
        "posts", nargs="+", metavar="POST", help="帖子 ID、post_key；可一次传多个"
    )
    export_parser.add_argument(
        "-o", "--output", default=".", metavar="DIR", help="导出父目录（默认当前目录）"
    )
    _add_default_mode_argument(export_parser)

    import_parser = subparsers.add_parser("import", help="从分享包导入帖子")
    import_parser.add_argument(
        "export_dir", metavar="DIR", help="TiebaShelf 导出文件夹（包含 export.json）"
    )
    import_parser.add_argument(
        "--posts",
        nargs="+",
        metavar="POST",
        help="只导入指定帖子；默认导入包内全部条目",
    )
    import_parser.add_argument(
        "--conflict",
        choices=("merge", "skip"),
        help="本地冲突处理方式（存在冲突但未指定时报错）",
    )

    task_parser = subparsers.add_parser("task", help="查询、执行或管理定时任务")
    task_subparsers = task_parser.add_subparsers(dest="task_command", required=True)
    task_subparsers.add_parser("list", help="列出定时任务")
    task_get = task_subparsers.add_parser("get", help="查看单个定时任务")
    task_get.add_argument("task_id", type=int, help="任务 ID")
    task_subparsers.add_parser("status", help="查看定时任务启用与到期概况")
    task_run = task_subparsers.add_parser("run", help="立即执行一个定时任务")
    task_run.add_argument("task_id", type=int, help="任务 ID")

    task_add = task_subparsers.add_parser("add", help="新建增量更新定时任务")
    task_add.add_argument("--name", required=True, help="任务名称")
    task_add.add_argument(
        "--posts",
        nargs="+",
        required=True,
        metavar="POST",
        help="要更新的帖子 ID 或 post_key",
    )
    task_add.add_argument(
        "--repeat",
        choices=("hourly", "daily", "weekly"),
        required=True,
        help="周期类型",
    )
    task_add.add_argument(
        "--interval",
        type=int,
        metavar="MINUTES",
        help="按小时间隔（30 分钟到 24 小时，30 的整数倍）",
    )
    task_add.add_argument("--time", metavar="HH:MM", help="按天/按周的执行时间")
    task_add.add_argument(
        "--weekday",
        metavar="DAY",
        help="按周的星期：1-7（周一至周日）或 周一…周日",
    )
    task_add.add_argument("--disabled", action="store_true", help="创建为暂停状态")
    _add_default_mode_argument(task_add)

    task_remove = task_subparsers.add_parser("remove", help="删除定时任务")
    task_remove.add_argument("task_id", type=int, help="任务 ID")
    task_remove.add_argument("--yes", action="store_true", help="确认删除（必需）")

    for action, help_text in (("enable", "启用定时任务"), ("disable", "暂停定时任务")):
        task_toggle = task_subparsers.add_parser(action, help=help_text)
        task_toggle.add_argument("task_id", type=int, help="任务 ID")

    return parser


def _command_name(args: argparse.Namespace) -> str:
    if args.command == "post":
        return f"post {args.post_command}"
    if args.command == "task":
        return f"task {args.task_command}"
    return str(args.command)


def _make_event_printer():
    def on_event(event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "task_start":
            total = event.get("total", 0)
            if event.get("task_name") is not None or event.get("task_id") is not None:
                print(
                    f"开始执行任务 #{event.get('task_id')}「{event.get('task_name', '')}」"
                    f"（{total} 个帖子）",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                action = event.get("action", "")
                label = ACTION_LABELS.get(action, action or "执行")
                print(f"开始{label}：共 {total} 个帖子", file=sys.stderr, flush=True)
        elif event_type == "post_done":
            item = event.get("item") or event
            key = item.get("post_key") or item.get("raw") or "?"
            status = item.get("status") or event.get("status")
            status_text = ITEM_STATUS_LABELS.get(status, str(status))
            detail = ""
            error_text = item.get("error") or event.get("error")
            title_text = item.get("title") or event.get("title")
            if status == "error" and error_text:
                detail = f"：{error_text}"
            elif title_text:
                detail = f"：{title_text}"
            print(
                f"[{event.get('done', '?')}/{event.get('total', '?')}] "
                f"{key} {status_text}{detail}",
                file=sys.stderr,
                flush=True,
            )

    return on_event


def _make_import_preview_printer():
    def on_analysis(summary: dict[str, Any]) -> None:
        total = summary.get("total", 0)
        selected = summary.get("selected") or []
        print(
            f"导出包共 {total} 个帖子，本次选择 {len(selected)} 个",
            file=sys.stderr,
            flush=True,
        )
        conflicts = summary.get("conflicts") or []
        if conflicts:
            print(f"发现 {len(conflicts)} 个本地冲突：", file=sys.stderr, flush=True)
            for item in conflicts:
                print(
                    f"  {item.get('post_key')} {item.get('display_name', '')}  "
                    f"本地 {item.get('local_max_floor')} 楼 / "
                    f"导入 {item.get('import_max_floor')} 楼",
                    file=sys.stderr,
                    flush=True,
                )
        invalid = summary.get("invalid") or []
        if invalid:
            print(f"发现 {len(invalid)} 个不完整条目：", file=sys.stderr, flush=True)
            for item in invalid:
                print(
                    f"  {item.get('post_key')} {item.get('reason', '')}",
                    file=sys.stderr,
                    flush=True,
                )

    return on_analysis


def _run_command(args: argparse.Namespace) -> Any:
    if args.command == "stats":
        return queries.get_stats()

    if args.command == "post":
        if args.post_command == "list":
            if args.pinned and args.unpinned:
                raise QueryError("--pinned 和 --unpinned 不能同时使用")
            pinned: bool | None = None
            if args.pinned:
                pinned = True
            elif args.unpinned:
                pinned = False
            return queries.list_posts(
                mode=args.mode,
                tag=args.tag,
                pinned=pinned,
                limit=args.limit,
            )
        if args.post_command == "get":
            return queries.get_post(args.post_key, floor=args.floor)
        if args.post_command == "search":
            return queries.search_posts(
                args.keyword,
                include_content=not args.title_only,
                limit=args.limit,
            )
        if args.post_command in operations.CRAWL_ACTIONS:
            return operations.crawl_posts(
                args.post_command,
                args.posts,
                default_mode=getattr(args, "mode", None),
                on_event=_make_event_printer(),
            )
        if args.post_command == "delete":
            return management.delete_posts(
                args.posts,
                yes=args.yes,
                default_mode=getattr(args, "mode", None),
            )
        if args.post_command == "tag":
            return management.update_tags(
                args.posts,
                add=args.add,
                remove=args.remove,
                set_tags=args.set_tags,
                clear=args.clear,
                default_mode=getattr(args, "mode", None),
            )
        if args.post_command == "pin":
            return management.set_pinned(
                args.posts, True, default_mode=getattr(args, "mode", None)
            )
        if args.post_command == "unpin":
            return management.set_pinned(
                args.posts, False, default_mode=getattr(args, "mode", None)
            )

    if args.command == "export":
        return management.export_package(
            args.posts,
            args.output,
            default_mode=getattr(args, "mode", None),
        )

    if args.command == "import":
        return management.import_package(
            args.export_dir,
            selected_keys=args.posts,
            conflict_policy=args.conflict,
            on_analysis=_make_import_preview_printer(),
        )

    if args.command == "task":
        if args.task_command == "list":
            return queries.list_tasks()
        if args.task_command == "get":
            return queries.get_task(args.task_id)
        if args.task_command == "status":
            return queries.get_task_status()
        if args.task_command == "run":
            return operations.run_task_action(
                args.task_id,
                on_event=_make_event_printer(),
            )
        if args.task_command == "add":
            schedule = management.build_schedule(
                args.repeat,
                interval=args.interval,
                time_str=args.time,
                weekday=args.weekday,
            )
            return management.add_task(
                args.name,
                args.posts,
                schedule,
                enabled=not args.disabled,
                default_mode=getattr(args, "mode", None),
            )
        if args.task_command == "remove":
            return management.remove_task(args.task_id, yes=args.yes)
        if args.task_command == "enable":
            return management.set_task_enabled(args.task_id, True)
        if args.task_command == "disable":
            return management.set_task_enabled(args.task_id, False)

    raise QueryError("未知命令")


def _render_floor(floor: dict[str, Any]) -> None:
    number = floor.get("floor_number", "?")
    author = floor.get("author") or "未知作者"
    post_time = floor.get("post_time") or ""
    header = f"#{number} {author}"
    if post_time:
        header += f"  {post_time}"
    print(header)
    content = floor.get("content")
    if content:
        print(content)
    images = floor.get("images") or []
    if images:
        print(f"[图片 {len(images)} 张]")
    print()


def _render_post_list(posts: list[dict[str, Any]]) -> None:
    if not posts:
        print("没有匹配的帖子")
        return
    for entry in posts:
        title = entry.get("display_name") or entry.get("title") or ""
        mode_label = "只看楼主" if entry.get("see_lz") else "完整版"
        extras: list[str] = []
        if entry.get("pinned"):
            extras.append("置顶")
        tags = entry.get("tags") or []
        if tags:
            extras.append(f"标签: {', '.join(str(t) for t in tags)}")
        extra_text = f"  [{' | '.join(extras)}]" if extras else ""
        print(
            f"{entry.get('post_key', '')}  {title}  [{mode_label}]  "
            f"楼层 {entry.get('total_floors', 0)}  更新 {entry.get('last_crawled', '-')}{extra_text}"
        )


def _render_post_get(data: dict[str, Any]) -> None:
    if "post" not in data:
        print(f"帖子: {data.get('post_key')}  {data.get('title') or ''}")
        print(f"链接: {data.get('url') or '-'}")
        print(f"楼层: {data.get('floor_number')}")
        print()
        for floor in data.get("floors") or []:
            _render_floor(floor)
        return

    entry = data.get("index") or {}
    post = data.get("post") or {}
    print(f"post_key: {data.get('post_key')}")
    print(f"标题: {post.get('title') or entry.get('title') or ''}")
    print(f"链接: {entry.get('url') or post.get('url') or '-'}")
    print(f"模式: {'只看楼主' if entry.get('see_lz') else '完整版'}")
    print(f"爬取时间: {entry.get('last_crawled') or post.get('crawl_time') or '-'}")
    print(f"页数: {entry.get('total_pages', post.get('total_pages', 0))}")
    print(f"楼层数: {entry.get('total_floors', post.get('total_floors', 0))}")
    tags = entry.get("tags") or []
    print(f"标签: {', '.join(str(t) for t in tags) if tags else '-'}")
    print(f"置顶: {'是' if entry.get('pinned') else '否'}")
    print("-" * 40)
    for floor in post.get("floors") or []:
        if isinstance(floor, dict):
            _render_floor(floor)


def _render_task_list(tasks: list[dict[str, Any]]) -> None:
    if not tasks:
        print("没有定时任务")
        return
    for task in tasks:
        state = "启用" if task.get("enabled") else "暂停"
        due_mark = " [已到期]" if task.get("due") else ""
        last_run = task.get("last_run") or {}
        if last_run:
            last_text = f"上次: {last_run.get('status', '-')} {last_run.get('finished_at', '')}".strip()
        else:
            last_text = "上次: 未执行"
        print(
            f"#{task.get('id')} [{state}] {task.get('name')} | "
            f"{task.get('schedule_text')} | 下次: {task.get('next_run') or '-'} | "
            f"帖子 {len(task.get('post_keys') or [])} | {last_text}{due_mark}"
        )


def _render_task_get(task: dict[str, Any]) -> None:
    print(f"任务 #{task.get('id')}: {task.get('name')}")
    print(f"状态: {'启用' if task.get('enabled') else '暂停'}")
    print(f"操作: {task.get('action')}")
    print(f"周期: {task.get('schedule_text')}")
    print(f"下次执行: {task.get('next_run') or '-'}")
    print(f"当前到期: {'是' if task.get('due') else '否'}")
    post_keys = task.get("post_keys") or []
    print(f"帖子 ({len(post_keys)}): {', '.join(post_keys) if post_keys else '-'}")
    print(f"创建时间: {task.get('created_at') or '-'}")
    print(f"更新时间: {task.get('updated_at') or '-'}")
    last_run = task.get("last_run")
    if isinstance(last_run, dict):
        print("上次执行:")
        print(
            f"  状态: {last_run.get('status', '-')}  "
            f"开始: {last_run.get('started_at', '-')}  结束: {last_run.get('finished_at', '-')}"
        )
        print(
            f"  总数: {last_run.get('total', 0)}  "
            f"成功: {last_run.get('success', 0)}  "
            f"无更新: {last_run.get('no_update', 0)}  "
            f"失败: {last_run.get('failed', 0)}"
        )
    else:
        print("上次执行: 无")


def _render_task_status(status: dict[str, Any]) -> None:
    print(
        f"定时任务: {status.get('total', 0)} 个"
        f"（启用 {status.get('enabled', 0)}，暂停 {status.get('disabled', 0)}）"
    )
    due = status.get("due") or []
    if due:
        print(f"已到期: {len(due)} 个")
        for item in due:
            print(f"  #{item.get('id')} {item.get('name')}  下次: {item.get('next_run') or '-'}")
    else:
        print("当前没有到期任务")


def _render_stats(stats: dict[str, Any]) -> None:
    posts = stats.get("posts") or {}
    tasks = stats.get("tasks") or {}
    print(f"数据目录: {stats.get('data_dir')}")
    print(
        f"帖子: {posts.get('total', 0)} 个"
        f"（完整版 {posts.get('full', 0)}，只看楼主 {posts.get('see_lz', 0)}）"
    )
    print(f"置顶: {posts.get('pinned', 0)} 个，有标签: {posts.get('tagged', 0)} 个")
    print(f"楼层总数: {posts.get('total_floors', 0)}，页数总计: {posts.get('total_pages', 0)}")
    print(
        f"定时任务: {tasks.get('total', 0)} 个"
        f"（启用 {tasks.get('enabled', 0)}，暂停 {tasks.get('disabled', 0)}，"
        f"到期 {tasks.get('due', 0)}）"
    )


def _render_batch_result(data: dict[str, Any]) -> None:
    action_label = ACTION_LABELS.get(data.get("action"), str(data.get("action")))
    print(f"{action_label}结束：共 {data.get('total', 0)} 个帖子")
    print(
        f"成功 {data.get('success', 0)}，无更新 {data.get('no_update', 0)}，"
        f"跳过 {data.get('skipped', 0)}，失败 {data.get('failed', 0)}"
    )
    if data.get("interrupted"):
        print("操作已被用户中断")
    for item in data.get("items") or []:
        key = item.get("post_key") or item.get("raw") or "?"
        status = ITEM_STATUS_LABELS.get(item.get("status"), str(item.get("status")))
        detail = ""
        if item.get("error"):
            detail = f"：{item.get('error')}"
        elif item.get("title"):
            detail = f"：{item.get('title')}"
        print(f"  {key}  {status}{detail}")


def _render_task_run(result: dict[str, Any]) -> None:
    status = TASK_STATUS_LABELS.get(result.get("status"), str(result.get("status")))
    print(f"任务 #{result.get('task_id')}「{result.get('task_name', '')}」执行结束")
    print(f"结果: {status}")
    print(
        f"总数 {result.get('total', 0)}，成功 {result.get('success', 0)}，"
        f"无更新 {result.get('no_update', 0)}，失败 {result.get('failed', 0)}"
    )
    print(f"开始: {result.get('started_at', '-')}  结束: {result.get('finished_at', '-')}")
    for item in result.get("items") or []:
        key = item.get("post_key") or "?"
        item_status = ITEM_STATUS_LABELS.get(item.get("status"), str(item.get("status")))
        detail = ""
        if item.get("error"):
            detail = f"：{item.get('error')}"
        elif item.get("title"):
            detail = f"：{item.get('title')}"
        print(f"  {key}  {item_status}{detail}")


def _render_management_result(data: dict[str, Any]) -> None:
    action_label = ACTION_LABELS.get(data.get("action"), str(data.get("action")))
    print(f"{action_label}结束：共 {data.get('total', 0)} 个帖子")
    print(
        f"成功 {data.get('success', 0)}，跳过 {data.get('skipped', 0)}，"
        f"失败 {data.get('failed', 0)}"
    )
    if data.get("action") == "delete":
        task_sync = data.get("task_sync") or {}
        updated = task_sync.get("updated") or []
        deleted = task_sync.get("deleted") or []
        if updated:
            names = "、".join(
                f"「{item.get('name', item.get('id', ''))}」" for item in updated
            )
            print(f"已更新定时任务: {names}")
        if deleted:
            names = "、".join(
                f"「{item.get('name', item.get('id', ''))}」" for item in deleted
            )
            print(f"已删除无剩余帖子的定时任务: {names}")
        if task_sync.get("error"):
            print(f"同步定时任务失败: {task_sync['error']}")
    for item in data.get("items") or []:
        key = item.get("post_key") or item.get("raw") or "?"
        status = ITEM_STATUS_LABELS.get(item.get("status"), str(item.get("status")))
        detail = ""
        if item.get("error"):
            detail = f"：{item.get('error')}"
        elif item.get("tags") is not None:
            tags_text = ", ".join(str(tag) for tag in item.get("tags") or [])
            detail = f"：标签 {tags_text or '无'}"
        elif item.get("title"):
            detail = f"：{item.get('title')}"
        print(f"  {key}  {status}{detail}")


def _render_export_result(data: dict[str, Any]) -> None:
    if data.get("export_dir"):
        print(f"导出目录: {data.get('export_dir')}")
    print(f"导出结束：共 {data.get('total', 0)} 个帖子")
    print(
        f"成功 {data.get('success', 0)}，跳过 {data.get('skipped', 0)}，"
        f"失败 {data.get('failed', 0)}"
    )
    if data.get("error"):
        print(f"错误: {data.get('error')}")
    for item in data.get("items") or []:
        key = item.get("post_key") or "?"
        status = ITEM_STATUS_LABELS.get(item.get("status"), str(item.get("status")))
        detail = ""
        if item.get("error"):
            detail = f"：{item.get('error')}"
        elif item.get("title"):
            detail = f"：{item.get('title')}"
        print(f"  {key}  {status}{detail}")


def _render_import_result(data: dict[str, Any]) -> None:
    print(f"导入结束：共 {data.get('total', 0)} 个帖子")
    print(
        f"成功 {data.get('success', 0)}，跳过 {data.get('skipped', 0)}，"
        f"失败 {data.get('failed', 0)}"
    )
    for item in data.get("items") or []:
        key = item.get("post_key") or "?"
        status = ITEM_STATUS_LABELS.get(item.get("status"), str(item.get("status")))
        detail = ""
        if item.get("error"):
            detail = f"：{item.get('error')}"
        elif item.get("display_name"):
            detail = f"：{item.get('display_name')}"
        print(f"  {key}  {status}{detail}")


def _render_task_removed(data: dict[str, Any]) -> None:
    print(f"已删除任务 #{data.get('task_id')}「{data.get('name', '')}」")


def _render_human(command_name: str, data: Any) -> None:
    if command_name == "stats":
        _render_stats(data)
    elif command_name == "post list":
        _render_post_list(data)
    elif command_name == "post get":
        _render_post_get(data)
    elif command_name == "post search":
        print(f"找到 {len(data)} 个匹配帖子")
        _render_post_list(data)
    elif command_name in ("post crawl", "post update", "post recrawl"):
        _render_batch_result(data)
    elif command_name in (
        "post delete",
        "post tag",
        "post pin",
        "post unpin",
    ):
        _render_management_result(data)
    elif command_name == "export":
        _render_export_result(data)
    elif command_name == "import":
        _render_import_result(data)
    elif command_name == "task list":
        _render_task_list(data)
    elif command_name == "task get":
        _render_task_get(data)
    elif command_name == "task status":
        _render_task_status(data)
    elif command_name == "task run":
        _render_task_run(data)
    elif command_name == "task remove":
        _render_task_removed(data)
    elif command_name in ("task add", "task enable", "task disable"):
        _render_task_get(data)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def _emit_error(command_name: str, error: Exception, json_mode: bool) -> None:
    if json_mode:
        error_payload: dict[str, Any] = {
            "type": getattr(error, "code", "error"),
            "message": str(error),
        }
        details = getattr(error, "details", None)
        if details is not None:
            error_payload["details"] = details
        payload = {
            "ok": False,
            "command": command_name,
            "error": error_payload,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"错误: {error}", file=sys.stderr)


def _result_exit_code(command_name: str, data: Any) -> int:
    if command_name in (
        "post crawl",
        "post update",
        "post recrawl",
        "post delete",
        "post tag",
        "post pin",
        "post unpin",
        "export",
        "import",
    ):
        if isinstance(data, dict):
            if data.get("interrupted"):
                return 130
            if data.get("failed", 0) > 0:
                return 1
    elif command_name == "task run":
        if isinstance(data, dict):
            if data.get("failed", 0) > 0 or data.get("status") == "failed":
                return 1
    if command_name == "export" and isinstance(data, dict) and data.get("error"):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    _reconfigure_streams()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    cleaned_args, json_mode, verbose = _extract_global_flags(raw_args)
    _configure_cli_logging(verbose)

    parser = build_parser()
    if not cleaned_args:
        parser.print_help()
        return 0

    args = parser.parse_args(cleaned_args)
    command_name = _command_name(args)

    lock = acquire_instance_lock()
    if lock is None:
        _emit_error(
            command_name,
            InstanceLockedError(
                "TiebaShelf 正在运行（GUI 或另一个命令行任务正在执行），请等待结束后重试"
            ),
            json_mode,
        )
        return 1

    try:
        try:
            data = _run_command(args)
        except QueryError as e:
            _emit_error(command_name, e, json_mode)
            return 1
        except KeyboardInterrupt:
            _emit_error(
                command_name,
                UserInterruptedError("操作已被用户取消"),
                json_mode,
            )
            return 130
        except Exception as e:
            logger.exception("命令执行失败")
            _emit_error(command_name, e, json_mode)
            return 1

        if json_mode:
            payload = {
                "ok": True,
                "command": command_name,
                "data": data,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _render_human(command_name, data)
        return _result_exit_code(command_name, data)
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
