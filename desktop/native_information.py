"""可见素材的扩展信息：去重读取、淘汰旧缓存，不阻塞窗口。"""

import math
import threading
import time
from collections import OrderedDict
from datetime import datetime


INFORMATION_LIMIT = 2000
INFORMATION_WORKERS = 2
CARD_INFORMATION = {
    "name": ("文件名", True),
    "type": ("文件格式", True),
    "tags": ("标签", True),
    "size": ("文件大小", False),
    "dimensions": ("尺寸", False),
    "duration": ("时长", False),
}


def restored_card_information(value):
    saved = value if isinstance(value, dict) else {}
    return {
        key: saved[key] if type(saved.get(key)) is bool else default
        for key, (_, default) in CARD_INFORMATION.items()
    }


def information_key(row):
    return row["path"], row["modified"], row["size"]


def supports_information(row):
    return row["kind"] in {"image", "video", "audio", "font"} or row[
        "ext"
    ].lower().lstrip(".") in {"pdf", "ai", "eps", "ps", "svg", "svgz", "xps", "oxps"}


def file_size(size):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def duration_label(seconds):
    if (
        not isinstance(seconds, (int, float))
        or not math.isfinite(seconds)
        or seconds < 0
    ):
        return ""
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def dimensions_label(meta):
    if meta.get("page_width") and meta.get("page_height"):
        return f"{meta['page_width']:g} × {meta['page_height']:g} pt"
    if meta.get("width") and meta.get("height"):
        return f"{meta['width']} × {meta['height']}"
    return ""


def card_lines(row, options, meta):
    lines = []
    if options["name"]:
        lines.append((("★ " if row["favorite"] else "") + row["name"], False))
    context = [
        row["ext"].lstrip(".").upper() if options["type"] else "",
        row["tags"] if options["tags"] else "",
    ]
    if any(context):
        lines.append(("  ·  ".join(filter(None, context)), True))
    extra = []
    if options["size"]:
        extra.append(file_size(row["size"]))
    if options["dimensions"] and supports_information(row) and row["kind"] != "audio":
        value = dimensions_label(meta)
        if value:
            extra.append(value)
    if options["duration"] and row["kind"] in {"audio", "video"}:
        if duration := duration_label(meta.get("duration")):
            extra.append(duration)
    if extra:
        lines.append(("  ·  ".join(extra), True))
    return lines


def card_line_count(options):
    return (
        int(options["name"])
        + int(options["type"] or options["tags"])
        + int(any(options[key] for key in ("size", "dimensions", "duration")))
    )


def file_details(row, meta):
    try:
        modified = datetime.fromtimestamp(row["modified"]).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        modified = "未知"
    fields = []
    if value := dimensions_label(meta):
        fields.append(("页面尺寸" if meta.get("page_width") else "尺寸", value))
    if value := duration_label(meta.get("duration")):
        fields.append(("时长", value))
    for key, label in (
        ("codec", "视频编码"),
        ("font_family", "字体家族"),
        ("font_style", "字体样式"),
        ("font_glyphs", "字形数量"),
        ("page_count", "页数"),
    ):
        if meta.get(key):
            fields.append((label, str(meta[key])))
    fields.extend((("修改时间", modified), ("原文件路径", row["path"])))
    return fields


class Information:
    def __init__(self, service, dispatch, updated, readable):
        self.service, self.dispatch, self.updated, self.readable = (
            service,
            dispatch,
            updated,
            readable,
        )
        self.cache = OrderedDict()
        self.active = set()
        self.wanted = {}
        self.closed = False
        self.focused_ids = None

    def peek(self, row):
        key = information_key(row)
        if key not in self.cache:
            return {}
        self.cache.move_to_end(key)
        return self.cache[key][0]

    def focus(self, rows, selected=None):
        if self.closed:
            return
        candidates = ([selected] if selected else []) + list(rows)
        self.wanted = {
            information_key(row): (
                row,
                selected is not None
                and information_key(row) == information_key(selected),
            )
            for row in candidates
            if supports_information(row)
        }
        if service := self.service():
            identifiers = tuple(row["id"] for row, _ in self.wanted.values())
            if identifiers != self.focused_ids:
                self.focused_ids = identifiers
                service.information_focus(identifiers)
        self.pump()

    def pump(self):
        if self.closed or not (service := self.service()):
            return
        now = time.monotonic()
        for key, (row, interactive) in self.wanted.items():
            if len(self.active) >= INFORMATION_WORKERS:
                break
            if key in self.active:
                continue
            if key in self.cache and self.cache[key][1] > now:
                if not self.cache[key][0].get("unavailable") or not self.readable(row):
                    continue
            self.active.add(key)
            threading.Thread(
                target=self.read,
                args=(service, key, row, interactive, self.readable(row)),
                daemon=True,
            ).start()

    def read(self, service, key, row, interactive, readable):
        try:
            result = service.information(
                row, interactive=interactive, readable=readable
            )
        except (OSError, ValueError, RuntimeError, TimeoutError) as error:
            result = {
                "error": str(error),
                "retryable": getattr(error, "status", None) == 429,
            }
        if not self.closed:
            self.dispatch(self.receive, key, result)

    def receive(self, key, result):
        if self.closed:
            return
        self.active.discard(key)
        # 无法访问的目录稍后可重试；成功结果按文件版本复用。
        retry = (
            time.monotonic() + (0.5 if result.get("retryable") else 10)
            if result.get("error")
            else float("inf")
        )
        self.cache[key] = (result, retry)
        self.cache.move_to_end(key)
        while len(self.cache) > INFORMATION_LIMIT:
            self.cache.popitem(last=False)
        if key in self.wanted:
            self.updated(key)
        self.pump()

    def close(self):
        self.closed = True
        self.wanted.clear()
        if service := self.service():
            service.information_focus([])
