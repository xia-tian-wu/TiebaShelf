"""
GUI 专用的 PDF 导出（复用 QtWebEngine / Chromium printToPdf）。

该模块依赖 PySide6 与 QtWebEngine，只允许 GUI 延迟导入；
核心模块与 CLI 不应导入本模块。
"""

import html
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from markdown_it import MarkdownIt
from PySide6.QtCore import QObject, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile

from tiebashelf.logger import logger
from tiebashelf.spider.utils import json_to_md_path
from tiebashelf.ui.pages.widgets.markdown_viewer import build_standalone_html

PDF_FOLDER_PREFIX = "TiebaShelf_pdf"
MAX_PDF_EXPORT_ITEMS = 8
RENDER_DELAY_MS = 1000
# 大帖子图片较多时 Chromium 打印可能耗时数分钟，避免过早超时
ITEM_TIMEOUT_MS = 10 * 60 * 1000

# 将长图预切成独立小图，让 Chromium 可以在切片之间分页，避免整图跳到下一页造成大块空白
STRIP_HEIGHT_MM = 20.0
PX_TO_MM = 25.4 / 96.0
# A4 打印内容区宽度（预留 body/p/img 的内边距与边框及安全余量）
IMG_MAX_CONTENT_PX = 671.70
STRIP_TARGET_WIDTH_PX = 1200
STRIP_JPEG_QUALITY = 88
IMG_SRC_RE = re.compile(r'<img\b[^>]*\bsrc="([^"]+)"[^>]*/?>', re.IGNORECASE)

PRINT_EXTRA_CSS = """
.strip-stack {
    display: block;
    margin: 0 auto;
    padding: 0;
    break-inside: auto;
}
.pdf-strip {
    display: block;
    margin: 0 auto;
    padding: 0;
    border: 0;
    border-radius: 0;
    max-width: none;
    max-height: none;
    background: transparent;
    break-inside: avoid;
    page-break-inside: avoid;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
}
"""


def create_pdf_export_dir(export_root: str | Path) -> Path:
    """生成唯一的 PDF 导出目录路径（尚未创建）。"""
    export_root = Path(export_root)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    export_dir = export_root / f"{PDF_FOLDER_PREFIX}_{timestamp}"
    suffix = 2
    while export_dir.exists():
        export_dir = export_root / f"{PDF_FOLDER_PREFIX}_{timestamp}_{suffix}"
        suffix += 1
    return export_dir


def render_markdown_to_print_html(md_path: Path, work_dir: Path) -> Path:
    """渲染 PDF 专用 HTML：把图片预切成独立切片，便于分页时在切片之间断开。"""
    md_text = md_path.read_text(encoding="utf-8")
    md = MarkdownIt("commonmark", {"html": False})
    html_body = md.render(md_text)
    strips_dir = work_dir / "strips"
    strips_dir.mkdir(parents=True, exist_ok=True)
    strip_no = 0

    def replace_img(match):
        nonlocal strip_no
        src = html.unescape(match.group(1))
        img_path = (md_path.parent / unquote(src)).resolve()
        if not img_path.exists():
            return match.group(0)
        qi = QImage(str(img_path))
        if qi.isNull():
            return match.group(0)

        iw, ih = qi.width(), qi.height()
        content_w_px = min(iw, IMG_MAX_CONTENT_PX)
        w_mm = content_w_px * PX_TO_MM
        h_mm = w_mm * ih / iw

        if iw > STRIP_TARGET_WIDTH_PX:
            scaled = qi.scaledToWidth(
                STRIP_TARGET_WIDTH_PX, Qt.TransformationMode.SmoothTransformation
            )
        else:
            scaled = qi
        sw, sh = scaled.width(), scaled.height()
        n = max(1, int((h_mm + STRIP_HEIGHT_MM - 0.0001) // STRIP_HEIGHT_MM))
        parts = []
        y = 0
        for i in range(n):
            offset_mm = i * STRIP_HEIGHT_MM
            h_mm_this = min(STRIP_HEIGHT_MM, h_mm - offset_mm)
            y2 = sh if i == n - 1 else min(sh, y + max(1, round(sh * h_mm_this / h_mm)))
            if y2 <= y:
                y2 = min(sh, y + 1)
            crop = scaled.copy(0, y, sw, y2 - y)
            canvas = QImage(crop.width(), crop.height(), QImage.Format.Format_RGB32)
            canvas.fill(Qt.GlobalColor.white)
            painter = QPainter(canvas)
            painter.drawImage(0, 0, crop)
            painter.end()
            strip_no += 1
            target = strips_dir / f"strip_{strip_no:05d}.jpg"
            if not canvas.save(str(target), "JPG", STRIP_JPEG_QUALITY):
                return match.group(0)
            px_h = y2 - y
            css_h_mm = h_mm * px_h / sh
            strip_uri = target.resolve().as_uri()
            parts.append(
                f'<img class="pdf-strip" src="{strip_uri}" '
                f'style="width:{w_mm:.3f}mm;height:{css_h_mm:.3f}mm" />'
            )
            y = y2
            if y >= sh:
                break
        return '<span class="strip-stack">' + "".join(parts) + "</span>"

    print_body = IMG_SRC_RE.sub(replace_img, html_body)
    doc = build_standalone_html(md_path, print_body)
    doc = doc.replace("</style>", PRINT_EXTRA_CSS + "</style>", 1)
    html_path = work_dir / "render.html"
    html_path.write_text(doc, encoding="utf-8")
    return html_path


def build_pdf_export_plan(
    post_keys: list[str],
    index_manager,
    export_root: str | Path,
) -> dict[str, Any]:
    """解析需要导出的帖子并生成导出计划。

    返回的 items 按输入顺序排列，status 为 pending / skipped / error。
    只有存在 pending 项时 export_dir 才非空。
    """
    unique_keys = list(dict.fromkeys(post_keys))
    if len(unique_keys) > MAX_PDF_EXPORT_ITEMS:
        error = (
            f"单次最多导出 {MAX_PDF_EXPORT_ITEMS} 个帖子，"
            f"当前选择了 {len(unique_keys)} 个"
        )
        items = [
            {"post_key": post_key, "status": "error", "error": error}
            for post_key in unique_keys
        ]
        return {"export_dir": None, "items": items, "error": error}

    export_dir = create_pdf_export_dir(export_root)
    items: list[dict[str, Any]] = []
    try:
        index, _ = index_manager.load_index()
    except Exception as e:
        logger.error(f"加载索引失败: {e}")
        for post_key in dict.fromkeys(post_keys):
            items.append({
                "post_key": post_key,
                "status": "error",
                "error": f"加载索引失败: {e}",
            })
        return {"export_dir": None, "items": items, "error": f"加载索引失败: {e}"}

    emitted: set[str] = set()
    for post_key in post_keys:
        if post_key in emitted:
            items.append({
                "post_key": post_key,
                "status": "skipped",
                "error": "重复参数",
            })
            continue
        emitted.add(post_key)

        if post_key not in index:
            items.append({
                "post_key": post_key,
                "status": "skipped",
                "error": "索引中未找到帖子",
            })
            continue

        post_info = index[post_key]
        title = post_info.get("title") or post_info.get("display_name") or post_key
        json_rel_path = post_info.get("file_path")
        if not json_rel_path:
            items.append({
                "post_key": post_key,
                "title": title,
                "status": "skipped",
                "error": "索引缺少 file_path",
            })
            continue

        md_path = json_to_md_path(json_rel_path)
        if not md_path.exists():
            items.append({
                "post_key": post_key,
                "title": title,
                "status": "skipped",
                "error": f"Markdown 文件不存在: {md_path}",
            })
            continue

        items.append({
            "post_key": post_key,
            "title": title,
            "status": "pending",
            "md_path": str(md_path),
            "pdf_path": str(export_dir / f"{md_path.stem}.pdf"),
        })

    has_pending = any(item["status"] == "pending" for item in items)
    return {
        "export_dir": str(export_dir) if has_pending else None,
        "items": items,
        "error": None if has_pending else "没有可导出的帖子",
    }


class PdfExportJob(QObject):
    """串行导出多个帖子为 PDF，单个失败不中断后续任务。"""

    progress = Signal(int, int, str)  # current, total, display_name
    finished = Signal(dict)

    def __init__(self, export_dir: str | Path, items: list[dict[str, Any]], parent=None):
        super().__init__(parent)
        self.export_dir = Path(export_dir)
        self.items = items
        self._pending = [item for item in items if item.get("status") == "pending"]
        self._total = len(self._pending)
        self._completed = 0
        self._page = None
        self._temp_html = None
        self._temp_dir = None
        self._current_item = None
        self._started = False
        self._finished_emitted = False
        # 使用独立的 off-the-record profile，避免继承阅读器的深浅色等本地状态
        self._profile = QWebEngineProfile(self)
        self._timeout_timer = QTimer(self)
        self._timeout_timer.setSingleShot(True)
        self._timeout_timer.timeout.connect(self._on_timeout)

    def start(self):
        if self._started:
            return
        self._started = True
        try:
            self.export_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.error(f"创建 PDF 导出目录失败: {e}")
            for item in self._pending:
                item["status"] = "error"
                item["error"] = f"创建导出目录失败: {e}"
            self._emit_finished()
            return

        if not self._pending:
            self._emit_finished()
            return
        QTimer.singleShot(0, self._start_next)

    @staticmethod
    def _display_name(item: dict[str, Any]) -> str:
        return (
            item.get("title")
            or Path(item.get("md_path", "")).stem
            or item.get("post_key", "")
        )

    def _start_next(self):
        if self._finished_emitted:
            return
        if not self._pending:
            self._emit_finished()
            return

        item = self._pending.pop(0)
        self._current_item = item
        self._completed += 1
        display_name = self._display_name(item)
        self.progress.emit(self._completed, self._total, display_name)

        md_path = Path(item["md_path"])
        try:
            if not md_path.exists():
                raise FileNotFoundError(f"Markdown 文件不存在: {md_path}")
            self._temp_dir = Path(tempfile.mkdtemp(prefix="Tshelf_pdf_"))
            temp_html = render_markdown_to_print_html(md_path, self._temp_dir)
        except Exception as e:
            logger.error(f"PDF 导出失败: {display_name}（渲染 HTML 失败: {e}）")
            self._record_current("error", f"渲染 HTML 失败: {e}")
            self._cleanup_current()
            QTimer.singleShot(0, self._start_next)
            return

        self._temp_html = Path(temp_html)
        page = QWebEnginePage(self._profile, self)
        self._page = page
        page.loadFinished.connect(lambda ok, p=page: self._on_load_finished(p, ok))
        page.pdfPrintingFinished.connect(
            lambda file_path, success, p=page: self._on_pdf_finished(p, file_path, success)
        )
        self._timeout_timer.start(ITEM_TIMEOUT_MS)
        page.load(QUrl.fromLocalFile(str(self._temp_html.resolve())))

    def _on_load_finished(self, page, ok: bool):
        if page is not self._page:
            return
        if not ok:
            logger.error(f"加载临时 HTML 失败: {self._temp_html}")
            self._record_current("error", "加载临时 HTML 失败")
            self._cleanup_current()
            QTimer.singleShot(0, self._start_next)
            return
        # 等待图片等资源完成解码后再打印
        QTimer.singleShot(RENDER_DELAY_MS, lambda p=page: self._print_current(p))

    def _print_current(self, page):
        if self._finished_emitted or page is not self._page:
            return
        item = self._current_item
        if item is None:
            return
        pdf_path = Path(item["pdf_path"])
        try:
            pdf_path.parent.mkdir(parents=True, exist_ok=True)
            page.printToPdf(str(pdf_path))
        except Exception as e:
            logger.error(f"启动 PDF 导出失败 {item.get('post_key')}: {e}")
            self._record_current("error", f"启动 PDF 导出失败: {e}")
            self._remove_current_pdf()
            self._cleanup_current()
            QTimer.singleShot(0, self._start_next)

    def _on_pdf_finished(self, page, file_path: str, success: bool):
        if page is not self._page:
            return
        item = self._current_item
        if item is None:
            return
        display_name = self._display_name(item)
        if success:
            self._record_current("success")
            logger.info(f"PDF 导出成功: {display_name}")
        else:
            logger.error(f"PDF 导出失败: {display_name}")
            self._remove_current_pdf(file_path)
            self._record_current("error", "PDF 打印失败")
        self._cleanup_current()
        QTimer.singleShot(0, self._start_next)

    def _on_timeout(self):
        if self._page is None:
            return
        item = self._current_item
        display_name = self._display_name(item) if item else ""
        logger.error(f"PDF 导出超时: {display_name}")
        self._record_current("error", "导出超时（超过 10 分钟）")
        self._remove_current_pdf()
        self._cleanup_current()
        QTimer.singleShot(0, self._start_next)

    def _record_current(self, status: str, error: str | None = None):
        if self._current_item is None:
            return
        self._current_item["status"] = status
        if error:
            self._current_item["error"] = error

    def _remove_current_pdf(self, file_path: str | None = None):
        if not file_path:
            item = self._current_item
            file_path = item.get("pdf_path") if item else None
        if not file_path:
            return
        try:
            partial = Path(file_path)
            if partial.exists():
                partial.unlink()
        except OSError:
            pass

    def _cleanup_current(self):
        self._timeout_timer.stop()
        page = self._page
        self._page = None
        if page is not None:
            try:
                page.loadFinished.disconnect()
            except (RuntimeError, TypeError):
                pass
            try:
                page.pdfPrintingFinished.disconnect()
            except (RuntimeError, TypeError):
                pass
            page.deleteLater()
        if self._temp_html is not None:
            try:
                if self._temp_html.exists():
                    self._temp_html.unlink()
            except OSError:
                pass
            self._temp_html = None
        temp_dir = self._temp_dir
        self._temp_dir = None
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
        self._current_item = None

    def _emit_finished(self):
        if self._finished_emitted:
            return
        self._finished_emitted = True
        report = {
            "export_dir": str(self.export_dir),
            "items": self.items,
            "error": None,
        }
        self.finished.emit(report)
