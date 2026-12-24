"""原生缩略图画廊：只绘制可见卡片，限制解码和内存占用。"""

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Error as DatabaseError

import wx

from desktop.native_backend import ServiceError
from desktop.native_catalog import CatalogRows
from desktop.native_information import card_line_count, card_lines
from desktop.native_hover import HoverFrames, poster_key, thumbnail_pixels
from desktop.native_player import time_label
from desktop.native_selection import rectangle_indices
from desktop.native_style import icon


POSTERS = {"image", "video", "font"}
BITMAP_LIMIT = 192
IN_FLIGHT = 2
DISK_BATCH = 16
DISK_WORKERS = 4
CARD_THUMB_SIZE = (320, 200)
THUMBNAIL_MIN, THUMBNAIL_MAX, THUMBNAIL_DEFAULT = 120, 300, 170


@dataclass
class Marquee:
    origin: tuple
    pointer: wx.Point
    top: int
    down_index: int
    additive: bool
    started: bool = False


def has_thumbnail(row):
    return row["kind"] in POSTERS or row["ext"].lower().lstrip(".") == "pdf"


class Gallery(wx.ScrolledWindow):
    def __init__(
        self,
        parent,
        pick,
        select_all,
        open_item,
        context,
        drag,
        service,
        request_rows,
        select_box,
        information,
        update_information,
        card_options,
        pick_folder,
        open_folder,
        folder_context,
    ):
        super().__init__(parent, style=wx.VSCROLL | wx.BORDER_NONE | wx.WANTS_CHARS)
        self.SetName("素材缩略图")
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.SetScrollRate(0, self.FromDIP(14))
        self.EnableScrolling(False, False)
        self.pick, self.open_item, self.context, self.drag, self.service = (
            pick,
            open_item,
            context,
            drag,
            service,
        )
        self.rows = CatalogRows()
        self.folders = ()
        self.selected_folder = None
        self.folder_covers = OrderedDict()
        self.folder_covers_checked = set()
        self.folder_generation = 0
        self.folder_revision = ""
        self.folder_busy = False
        self.pick_folder, self.open_folder, self.folder_context = (
            pick_folder, open_folder, folder_context
        )
        self.assets_top = 0
        self.folder_top = 0
        self.folder_height = 0
        self.request_rows = request_rows
        self.select_box = select_box
        self.information = information
        self.update_information = update_information
        self.card_options = card_options
        self.thumbnail_size = THUMBNAIL_DEFAULT
        self.select_all = select_all
        self.chosen = set()
        self.active = self.hot = -1
        self.down_at = None
        self.marquee = None
        self.marquee_clock = wx.Timer(self)
        self.columns = 1
        self.card_width = self.FromDIP(180)
        self.card_height = self.FromDIP(157)
        self.gap = self.FromDIP(10)
        self.bitmaps = OrderedDict()
        self.page_posters = set()
        self.cache_misses = set()
        self.loading = set()
        self.cold_jobs = set()
        self.cold_paused = {}
        self.cold_timer = None
        self.disk_work = None
        self.disk_draining = None
        self.online_roots = frozenset()
        self.thumbs_pending = {}
        self.thumbs_timer = None
        self.thumb_interest = ()
        self.stopped = False
        self.pending = None
        self.scroll_anchor = (0, 0)
        self.fitted_text = {}
        self.hover = HoverFrames(service, self.Refresh)
        self.Bind(wx.EVT_PAINT, self.paint)
        self.Bind(wx.EVT_SIZE, self.on_size)
        self.Bind(wx.EVT_SCROLLWIN, self.on_scroll)
        self.Bind(wx.EVT_SHOW, self.on_show)
        self.Bind(wx.EVT_LEFT_DOWN, self.on_click)
        self.Bind(wx.EVT_LEFT_UP, self.on_release)
        self.Bind(wx.EVT_LEFT_DCLICK, self.on_double_click)
        self.Bind(wx.EVT_RIGHT_UP, self.on_context)
        self.Bind(wx.EVT_MOTION, self.on_motion)
        self.Bind(wx.EVT_LEAVE_WINDOW, self.on_leave)
        self.Bind(wx.EVT_KEY_DOWN, self.on_key)
        self.Bind(wx.EVT_SET_FOCUS, self.on_focus)
        self.Bind(wx.EVT_KILL_FOCUS, self.on_focus)
        self.Bind(wx.EVT_MOUSE_CAPTURE_LOST, self.on_capture_lost)
        self.Bind(wx.EVT_TIMER, self.scroll_marquee, self.marquee_clock)

    def set_palette(self, colours):
        self.colours = colours
        self.SetBackgroundColour(colours.surface)
        self.glyphs = {
            kind: icon(kind, colours.muted, 26).GetBitmapFor(self)
            for kind in ("image", "video", "audio", "document", "folder")
        }
        self.Refresh()

    def show_rows(self, rows, chosen=(), active=-1, keep=False, *, folders=(), revision=""):
        self.hover.clear()
        if self.rows is not rows:
            self.cancel_marquee()
        self.rows = rows
        if self.folders != folders or self.folder_revision != revision:
            self.folder_covers_checked.clear()
            self.folder_generation += 1
            self.folder_revision = revision
        self.folders = folders
        self.chosen = set(chosen)
        self.active = active
        if not keep:
            self.scroll_anchor = (-1 if folders else 0, 0)
            self.Scroll(0, 0)
            self.hot = -1
            self.bitmaps = OrderedDict(
                (key, bitmap) for key, bitmap in self.bitmaps.items() if bitmap
            )
        self.measure()
        if keep:
            self.restore_scroll()
        self.rows_changed()

    def rows_changed(self):
        self.fitted_text.clear()
        self.page_posters = {
            poster_key(row) for _, row in self.rows.indexed() if has_thumbnail(row)
        }
        self.cache_misses.intersection_update(self.page_posters)
        self.cold_paused = {key: due for key, due in self.cold_paused.items() if key in self.page_posters}
        self.viewport()

    def set_thumbnail_size(self, size, anchor=None):
        if size == self.thumbnail_size:
            return
        # 缩放时以视口顶部的素材为锚，避免仅按滚动条的百分比定位。
        if anchor is None:
            self.remember_scroll()
        else:
            self.scroll_anchor = anchor
        self.thumbnail_size = size
        self.cancel_marquee()
        self.hover.clear()
        self.fitted_text.clear()
        self.measure()
        self.restore_scroll()
        self.viewport()

    def set_card_options(self, options):
        self.remember_scroll()
        self.card_options = options
        self.cancel_marquee()
        self.fitted_text.clear()
        self.measure()
        self.restore_scroll()
        self.viewport()

    def scroll_to(self, index):
        self.scroll_anchor = (index, 0)
        self.restore_scroll()
        self.viewport()

    def selection(self, chosen, active, scroll=False):
        self.chosen = set(chosen)
        self.active = active
        if scroll and active >= 0:
            self.ensure_visible(active)
        self.Refresh()

    def measure(self):
        width = self.GetClientSize().width
        self.gap = self.FromDIP(10)
        cell = self.FromDIP(self.thumbnail_size) + self.gap
        self.columns = max(1, (width - self.gap) // cell)
        self.card_width = max(1, (width - self.gap) // self.columns - self.gap)
        self.cover_height = min(
            self.FromDIP(224), max(self.FromDIP(74), self.card_width * 5 // 8)
        )
        self.card_height = self.cover_height + self.FromDIP(
            8 + 20 * card_line_count(self.card_options)
        )
        count = (len(self.rows) + self.columns - 1) // self.columns
        self.folder_top = self.gap + self.FromDIP(26)
        self.folder_cover_height = min(self.FromDIP(96), max(self.FromDIP(44), self.card_width * 4 // 7))
        self.folder_height = self.folder_cover_height + self.FromDIP(28)
        folder_rows = (len(self.folders) + self.columns - 1) // self.columns
        self.assets_top = (
            self.folder_top + folder_rows * (self.folder_height + self.gap)
            + (self.FromDIP(29) if self.rows else 0)
            if folder_rows else 0
        )
        self.SetVirtualSize(width, self.assets_top + self.gap + count * (self.card_height + self.gap))

    def on_size(self, event):
        event.Skip()
        if self.stopped:
            return
        if self.pending:
            self.remember_scroll()
        self.cancel_marquee()
        self.hover.clear()
        self.fitted_text.clear()
        self.measure()
        self.restore_scroll()
        self.viewport()

    def on_scroll(self, event):
        event.Skip()
        if self.stopped:
            return
        self.hover.clear()
        if not self.pending:
            self.pending = wx.CallLater(34, self.after_scroll)
        self.Refresh()

    def after_scroll(self):
        if not self.stopped:
            self.remember_scroll()
            self.viewport()

    def on_show(self, event):
        event.Skip()
        if self.stopped:
            return
        if event.IsShown():
            self.viewport()
        else:
            self.cancel_marquee()
            self.hover.clear()
            if self.disk_work:
                self.disk_work[0].set()
            self.focus_thumbs(self.service(), ())
            self.trim_bitmaps()
            self.update_information()

    def viewport(self):
        if self.stopped:
            return
        if self.pending:
            self.pending.Stop()
            self.pending = None
        if self.IsShownOnScreen():
            visible = self.visible()
            self.request_rows(visible.start, visible.stop)
        self.trim_bitmaps()
        self.Refresh()
        self.fill()
        self.fill_folder_covers()
        self.update_information()

    def scroll_top(self):
        return self.GetViewStart()[1] * self.GetScrollPixelsPerUnit()[1]

    def remember_scroll(self):
        step = self.card_height + self.gap
        position = self.scroll_top()
        if self.folders and position < self.assets_top:
            self.scroll_anchor = (-1, position)
            return
        row, offset = divmod(max(0, position - self.assets_top), step)
        self.scroll_anchor = (row * self.columns, offset)

    def restore_scroll(self):
        index, offset = self.scroll_anchor
        step = self.card_height + self.gap
        unit = self.GetScrollPixelsPerUnit()[1]
        if index < 0 or not self.rows:
            target = min(offset, max(0, self.assets_top - 1)) // max(1, unit)
            if target != self.GetViewStart()[1]:
                self.Scroll(0, target)
            return
        # 以素材所在行重新计算滚动位置。全屏装得下时，缩回去仍保留原来的锚点。
        row = min(index, len(self.rows) - 1) // self.columns
        if unit:
            target = (self.assets_top + row * step + min(offset, step - 1) + unit - 1) // unit
            if target != self.GetViewStart()[1]:
                self.Scroll(0, target)

    def visible(self):
        step = self.card_height + self.gap
        top = self.scroll_top() - self.assets_top
        bottom = top + self.GetClientSize().height
        if bottom <= 0:
            return range(0)
        first = min(len(self.rows), (max(0, top) // step) * self.columns)
        last = (bottom // step + 1) * self.columns
        return range(first, min(last, len(self.rows)))

    def rect(self, index):
        row, column = divmod(index, self.columns)
        x = self.gap + column * (self.card_width + self.gap)
        y = self.assets_top + self.gap + row * (self.card_height + self.gap) - self.scroll_top()
        return wx.Rect(x, y, self.card_width, self.card_height)

    def hit(self, position):
        y = position.y + self.scroll_top() - self.assets_top - self.gap
        x = position.x - self.gap
        if x < 0 or y < 0:
            return -1
        row = y // (self.card_height + self.gap)
        col = x // (self.card_width + self.gap)
        index = row * self.columns + col
        if (
            col < self.columns
            and index < len(self.rows)
            and self.rect(index).Contains(position)
        ):
            return index
        return -1

    def ensure_visible(self, index):
        self.ensure_area_visible(self.rect(index))

    def ensure_area_visible(self, area):
        height = self.GetClientSize().height
        top = self.scroll_top()
        unit = self.GetScrollPixelsPerUnit()[1]
        if unit and area.y < 0:
            self.Scroll(0, max(0, (top + area.y) // unit))
            self.remember_scroll()
        elif unit and area.GetBottom() >= height:
            self.Scroll(0, (top + area.GetBottom() - height + unit) // unit)
            self.remember_scroll()
        self.viewport()

    def folder_rect(self, index):
        row, column = divmod(index, self.columns)
        x = self.gap + column * (self.card_width + self.gap)
        y = self.folder_top + row * (self.folder_height + self.gap) - self.scroll_top()
        return wx.Rect(x, y, self.card_width, self.folder_height)

    def visible_folders(self):
        if not self.folders:
            return range(0)
        step = self.folder_height + self.gap
        top = self.scroll_top() - self.folder_top
        bottom = top + self.GetClientSize().height
        first = max(0, top // step) * self.columns
        last = max(0, bottom // step + 1) * self.columns
        return range(first, min(last, len(self.folders)))

    def folder_hit(self, position):
        x = position.x - self.gap
        y = position.y + self.scroll_top() - self.folder_top
        if self.folders and x >= 0 and y >= 0:
            column = x // (self.card_width + self.gap)
            index = y // (self.folder_height + self.gap) * self.columns + column
            if column < self.columns and index < len(self.folders) and self.folder_rect(index).Contains(position):
                return index
        return -1

    def fill_folder_covers(self):
        service = self.service()
        if not service or self.folder_busy or not self.IsShownOnScreen():
            return
        visible = [self.folders[index] for index in self.visible_folders()]
        for folder in visible:
            if folder.cover_key in self.folder_covers:
                self.folder_covers.move_to_end(folder.cover_key)
        batch = [
            folder for folder in visible if folder.cover_key not in self.folder_covers_checked
        ][:12]
        if not batch:
            return
        self.folder_busy = True
        generation = self.folder_generation

        def read():
            try:
                paths = service.cached_folder_covers(
                    [{"source": folder.source, "folder": folder.folder} for folder in batch]
                )
            except (OSError, ValueError, RuntimeError, DatabaseError):
                paths = [None] * len(batch)
            results = []
            for folder, path in zip(batch, paths):
                try:
                    pixels = thumbnail_pixels(Path(path).read_bytes(), CARD_THUMB_SIZE) if path else None
                except (OSError, ValueError):
                    pixels = None
                results.append((folder, pixels))
            if not self.stopped:
                wx.CallAfter(self.folder_covers_ready, generation, results)

        threading.Thread(target=read, daemon=True).start()

    def folder_covers_ready(self, generation, results):
        self.folder_busy = False
        if self.stopped:
            return
        if generation == self.folder_generation:
            for folder, pixels in results:
                key = folder.cover_key
                self.folder_covers[key] = wx.Bitmap.FromBuffer(*pixels) if pixels else None
                self.folder_covers_checked.add(key)
            limit = max(64, len(self.visible_folders()))
            while len(self.folder_covers) > limit:
                key, _ = self.folder_covers.popitem(last=False)
                self.folder_covers_checked.discard(key)
            self.Refresh()
        self.fill_folder_covers()

    def draw_folders(self, gc, dc, labels):
        if not self.folders:
            return
        top = self.scroll_top()
        gap = self.gap
        if top < self.folder_top:
            labels.append((f"子文件夹 · {len(self.folders):,}", gap, gap - top, self.colours.text, True))
        if self.rows and 0 <= self.assets_top - top < self.GetClientSize().height + self.FromDIP(28):
            labels.append((f"素材 · {len(self.rows):,}", gap, self.assets_top - top - self.FromDIP(22), self.colours.text, True))
        for index in self.visible_folders():
            folder = self.folders[index]
            x, y, width, height = self.folder_rect(index).Get()
            selected = folder == self.selected_folder
            gc.SetPen(wx.Pen(self.colours.accent if selected else self.colours.line, 2 if selected else 1))
            gc.SetBrush(wx.Brush(self.colours.surface))
            gc.DrawRoundedRectangle(x, y, width, height, self.FromDIP(8))
            cover = self.folder_cover_height
            gc.SetPen(wx.TRANSPARENT_PEN)
            gc.SetBrush(wx.Brush(self.colours.well))
            gc.DrawRoundedRectangle(x + 2, y + 2, width - 4, cover, self.FromDIP(6))
            bitmap = self.folder_covers.get(folder.cover_key)
            if bitmap:
                scale = min((width - 6) / bitmap.GetWidth(), (cover - 4) / bitmap.GetHeight())
                bw, bh = bitmap.GetWidth() * scale, bitmap.GetHeight() * scale
                gc.DrawBitmap(bitmap, x + (width - bw) / 2, y + (cover - bh) / 2 + 2, bw, bh)
            else:
                size = self.FromDIP(26)
                gc.DrawBitmap(self.glyphs["folder"], x + (width - size) / 2, y + (cover - size) / 2, size, size)
            pad = self.FromDIP(7)
            text_y = y + cover + self.FromDIP(7)
            count = f"{folder.count:,}"
            count_width = dc.GetTextExtent(count)[0]
            labels.append((count, x + width - pad - count_width, text_y, self.colours.muted, False))
            self.add_caption(dc, labels, folder.name, x, width - count_width - pad, pad, text_y, self.colours.text)

    def set_online_roots(self, roots):
        roots = frozenset(roots)
        if roots != self.online_roots:
            self.online_roots = roots
            self.cache_misses.clear()
            self.cold_paused.clear()
            self.fill()

    def retry_uncached_folder_covers(self):
        self.folder_covers_checked.difference_update(
            key for key, bitmap in self.folder_covers.items() if bitmap is None
        )
        self.fill_folder_covers()

    def fill(self):
        if self.stopped or not self.IsShownOnScreen():
            return
        service = self.service()
        if service is None:
            return
        visible = self.visible()
        visible_keys = {
            poster_key(row) for index in visible
            if (row := self.rows.get(index)) and has_thumbnail(row)
        }
        anchor = (self.rows, visible.start, visible.stop)
        if self.disk_work:
            cancel, running, previous = self.disk_work
            needs_visible = any(
                key not in self.loading and key not in self.bitmaps
                and key not in self.cache_misses and key not in self.thumbs_pending
                for key in visible_keys
            )
            if (anchor != previous or needs_visible) and visible_keys.isdisjoint(running):
                cancel.set()
                if self.disk_draining is None:
                    # 旧读取可能正在等磁盘，当前视口可以用另一条读取线程。
                    self.disk_draining, self.disk_work = self.disk_work, None
        near = min(
            max(self.columns * 2, len(visible)),
            max(0, (BITMAP_LIMIT - len(visible)) // 2),
        )
        lookahead = (
            *visible,
            *range(visible.stop, min(len(self.rows), visible.stop + near)),
            *range(max(0, visible.start - near), visible.start),
        )
        waiting = [
            (poster_key(row), row)
            for index in lookahead
            if (row := self.rows.get(index)) and has_thumbnail(row)
        ]
        for key, _ in waiting:
            if key in self.bitmaps:
                self.bitmaps.move_to_end(key)
        missing = [
            (key, row)
            for key, row in waiting
            if key not in self.loading
            and key not in self.bitmaps
            and key not in self.thumbs_pending
        ]
        # 冷素材只预热相邻一行；较大的邻域仅查本机已有的缩略图。
        ids = tuple(
            row["id"]
            for index in range(
                max(0, visible.start - self.columns), visible.stop + self.columns
            )
            if (row := self.rows.get(index)) and row["root"] in self.online_roots and has_thumbnail(row)
        )
        self.focus_thumbs(service, ids)
        if self.disk_work is None:
            candidates = [(key, row) for key, row in missing if key not in self.cache_misses]
            foreground = [item for item in candidates if item[0] in visible_keys]
            # 当前画面先整批提交。相邻文件的读取只在可见缓存完成后开始。
            batch = foreground[:40] if foreground else candidates[:DISK_BATCH]
            if batch:
                cancel = threading.Event()
                keys = {key for key, _ in batch}
                self.disk_work = (cancel, keys, anchor)
                self.loading.update(keys)
                threading.Thread(
                    target=self.probe_disk, args=(service, batch, cancel), daemon=True
                ).start()
        for key, row in missing:
            if len(self.cold_jobs) >= IN_FLIGHT:
                break
            if (
                key in self.cache_misses
                and key not in self.cold_paused
                and row["id"] in ids
            ):
                self.loading.add(key)
                self.cold_jobs.add(key)
                threading.Thread(
                    target=self.read_cold, args=(service, key, row), daemon=True
                ).start()

    def focus_thumbs(self, service, ids):
        if service and ids != self.thumb_interest:
            self.thumb_interest = ids
            service.thumbnail_focus(ids)

    def trim_bitmaps(self):
        # 屏幕内的封面不淘汰，其余按最近浏览顺序保留，离开的封面仍留在本机磁盘。
        if len(self.bitmaps) <= BITMAP_LIMIT:
            return
        pinned = (
            {
                poster_key(row)
                for index in self.visible()
                if (row := self.rows.get(index)) and has_thumbnail(row)
            }
            if self.IsShownOnScreen()
            else set()
        )
        limit = max(BITMAP_LIMIT, len(pinned))
        if len(self.bitmaps) > limit:
            for key in tuple(self.bitmaps):
                if key not in pinned:
                    self.bitmaps.pop(key)
                    if len(self.bitmaps) <= limit:
                        break

    def probe_disk(self, service, batch, cancel):
        results = [None] * len(batch)

        def read(index):
            key, row = batch[index]
            try:
                data = service.cached_thumbnail(row)
                pixels = thumbnail_pixels(data, CARD_THUMB_SIZE) if data else None
            except (OSError, RuntimeError, ValueError):
                pixels = None
            results[index] = (key, pixels)

        if not self.stopped and not cancel.is_set():
            # 首次读取若已卡住，只占用这一条线程，跳转时可以马上取消余下的条目。
            read(0)
        if len(batch) > 1 and not self.stopped and not cancel.is_set():
            remaining = iter(range(1, len(batch)))
            lock = threading.Lock()

            def decode():
                while not self.stopped and not cancel.is_set():
                    with lock:
                        index = next(remaining, None)
                    if index is None or cancel.is_set():
                        return
                    read(index)

            workers = [
                threading.Thread(target=decode, daemon=True)
                for _ in range(min(DISK_WORKERS - 1, len(batch) - 2))
            ]
            for worker in workers:
                worker.start()
            decode()
            for worker in workers:
                worker.join()
        if not self.stopped:
            wx.CallAfter(self.disk_ready, cancel, [result for result in results if result is not None])

    def disk_ready(self, cancel, results):
        if self.stopped:
            return
        if self.disk_work and self.disk_work[0] is cancel:
            _, keys, _ = self.disk_work
            self.disk_work = None
        elif self.disk_draining and self.disk_draining[0] is cancel:
            _, keys, _ = self.disk_draining
            self.disk_draining = None
        else:
            return
        self.loading.difference_update(keys)
        for key, pixels in results:
            if key not in self.page_posters:
                continue
            if pixels:
                self.cache_misses.discard(key)
                self.thumbs_pending[key] = pixels
            else:
                self.cache_misses.add(key)
        if self.thumbs_pending:
            # 磁盘命中已经是一批，直接提交，不再等一次合并计时。
            if self.thumbs_timer:
                self.thumbs_timer.Stop()
            self.show_thumbs()
        else:
            self.fill()

    def read_cold(self, service, key, row):
        temporary = False
        try:
            result = thumbnail_pixels(service.thumbnail(row, grid=True), CARD_THUMB_SIZE)
        except ServiceError as error:
            result = None
            temporary = error.status == 429
        except (OSError, RuntimeError, ValueError):
            result = None
        if not self.stopped:
            wx.CallAfter(self.cold_ready, key, result, temporary)

    def cold_ready(self, key, result, temporary):
        self.loading.discard(key)
        self.cold_jobs.discard(key)
        if self.stopped:
            return
        # 离屏的解码任务可能已取消，不把取消缓存成空图。
        if key in self.page_posters:
            if result:
                self.cache_misses.discard(key)
                self.queue_thumb(key, result)
            elif key[0] in self.thumb_interest:
                delay = 120 if temporary else 5000
                self.cold_paused[key] = time.monotonic() + delay / 1000
                self.schedule_cold_retry()
        self.fill()

    def schedule_cold_retry(self):
        if self.cold_timer:
            self.cold_timer.Stop()
            self.cold_timer = None
        if self.cold_paused:
            delay = (min(self.cold_paused.values()) - time.monotonic()) * 1000
            self.cold_timer = wx.CallLater(max(1, int(delay) + 1), self.retry_cold)

    def retry_cold(self):
        self.cold_timer = None
        now = time.monotonic()
        for key, due in tuple(self.cold_paused.items()):
            if due <= now:
                self.cold_paused.pop(key)
                self.cache_misses.discard(key)
        self.schedule_cold_retry()
        self.fill()

    def queue_thumb(self, key, pixels):
        self.thumbs_pending[key] = pixels
        if self.thumbs_timer is None:
            self.thumbs_timer = wx.CallLater(24, self.show_thumbs)

    def show_thumbs(self):
        self.thumbs_timer = None
        if self.stopped:
            return
        visible = {
            poster_key(row) for index in self.visible() if (row := self.rows.get(index))
        }
        repaint = False
        for key, pixels in self.thumbs_pending.items():
            if key in self.page_posters:
                self.bitmaps[key] = wx.Bitmap.FromBuffer(*pixels) if pixels else None
                repaint = repaint or (pixels is not None and key in visible)
        self.thumbs_pending.clear()
        self.trim_bitmaps()
        if repaint and self.IsShownOnScreen():
            self.Refresh()
        self.fill()

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        dc.SetBackground(wx.Brush(self.colours.surface))
        dc.Clear()
        gc = wx.GraphicsContext.Create(dc)
        if not gc:
            return
        bounds = self.GetClientSize()
        gc.Clip(0, 0, bounds.width, bounds.height)
        font = self.GetFont()
        dc.SetFont(font)
        labels = []
        box = self.marquee_box()
        self.draw_folders(gc, dc, labels)
        for index in self.visible():
            row = self.rows.get(index)
            area = self.rect(index)
            x, y, width, height = area.Get()
            pad = self.FromDIP(8)
            cover = self.cover_height
            selected = index in self.chosen
            if box:
                selected = area.Intersects(box) or (self.marquee.additive and selected)
            colour = (
                self.colours.accent
                if selected or (not box and index == self.hot)
                else self.colours.line
            )
            gc.SetPen(wx.Pen(colour, self.FromDIP(2) if selected else 1))
            gc.SetBrush(wx.Brush(self.colours.surface))
            gc.DrawRoundedRectangle(x, y, width, height, self.FromDIP(8))
            gc.SetPen(wx.TRANSPARENT_PEN)
            gc.SetBrush(wx.Brush(self.colours.well))
            gc.DrawRoundedRectangle(x + 2, y + 2, width - 4, cover, self.FromDIP(6))
            if row is None:
                continue
            key = poster_key(row)
            hovering = self.hover.key == key
            sheet = self.hover.sheet if hovering else None
            bitmap = sheet[0] if sheet else self.bitmaps.get(key)
            if bitmap:
                scale = min(
                    (width - 6) / bitmap.GetWidth(), (cover - 4) / bitmap.GetHeight()
                )
                bw, bh = bitmap.GetWidth() * scale, bitmap.GetHeight() * scale
                gc.DrawBitmap(
                    bitmap, x + (width - bw) / 2, y + (cover - bh) / 2 + 2, bw, bh
                )
            else:
                glyph = self.glyphs.get(row["kind"], self.glyphs["document"])
                size = self.FromDIP(26)
                gc.DrawBitmap(
                    glyph, x + (width - size) / 2, y + (cover - size) / 2, size, size
                )
            if hovering:
                self.scrub_overlay(gc, dc, labels, x, y, width, cover, sheet)
            for line, (text, muted) in enumerate(
                card_lines(row, self.card_options, self.information.peek(row))
            ):
                self.add_caption(
                    dc, labels, text, x, width, pad,
                    y + cover + self.FromDIP(7 + 20 * line),
                    self.colours.muted if muted else self.colours.text,
                )
        if box:
            accent = self.colours.accent
            gc.SetPen(wx.Pen(accent))
            gc.SetBrush(
                wx.Brush(wx.Colour(accent.Red(), accent.Green(), accent.Blue(), 45))
            )
            gc.DrawRectangle(box.x, box.y, box.width, box.height)
        # 先完成图形绘制，再用窗口已有的原生字体绘制文字。
        gc.Flush()
        del gc
        bold_font = False
        for text, x, y, colour, bold in labels:
            if bold != bold_font:
                dc.SetFont(font.Bold() if bold else font)
                bold_font = bold
            dc.SetTextForeground(colour)
            dc.DrawText(text, int(x), int(y))

    def add_caption(self, dc, labels, caption, x, width, padding, y, colour):
        if not caption:
            return
        available = width - 2 * padding
        key = (caption, available)
        if key not in self.fitted_text:
            # 每页记住文字尺寸，滚动和悬停时不用重新测量。
            size = dc.GetTextExtent(caption)[0]
            if size > available:
                low, high = 0, len(caption)
                while low < high:
                    middle = (low + high + 1) // 2
                    if dc.GetTextExtent(caption[:middle] + "…")[0] <= available:
                        low = middle
                    else:
                        high = middle - 1
                caption = caption[:low] + "…"
                size = dc.GetTextExtent(caption)[0]
            self.fitted_text[key] = (caption, size)
        caption, size = self.fitted_text[key]
        labels.append((caption, x + (width - size) / 2, y, colour, False))

    def scrub_overlay(self, gc, dc, labels, x, y, width, cover, sheet):
        pad = self.FromDIP(5)
        progress = self.hover.position / 80
        track = self.FromDIP(4)
        gc.SetPen(wx.TRANSPARENT_PEN)
        gc.SetBrush(wx.Brush(wx.Colour(25, 31, 43, 200)))
        gc.DrawRoundedRectangle(x + pad, y + cover - pad, width - 2 * pad, track, 2)
        gc.SetBrush(wx.Brush(self.colours.accent))
        gc.DrawRoundedRectangle(
            x + pad,
            y + cover - pad,
            max(track, (width - 2 * pad) * progress),
            track,
            2,
        )
        duration = sheet[1] if sheet else None
        label = (
            time_label(round(duration * progress * 1000))
            if duration
            else f"{round(progress * 100)}%"
        )
        label_width, label_height = dc.GetTextExtent(label)
        box_width = label_width + 2 * pad
        box_x = x + width - box_width - pad
        gc.SetBrush(wx.Brush(wx.Colour(25, 31, 43, 230)))
        gc.DrawRoundedRectangle(box_x, y + pad, box_width, label_height + pad, 3)
        labels.append((label, box_x + pad, y + pad * 1.5, wx.WHITE, False))

    def scrub_at(self, position):
        index = self.hit(position)
        if index >= 0:
            row = self.rows.get(index)
            area = self.rect(index)
            if (
                row
                and row["kind"] == "video"
                and row["root"] in self.online_roots
                and area.y <= position.y < area.y + self.cover_height
            ):
                self.hover.aim(row, (position.x - area.x) / max(1, area.width - 1))
                return
        self.hover.clear()

    def choose(self, index, extend=False, toggle=False):
        self.pick(index, extend, toggle)

    def on_click(self, event):
        self.hover.clear()
        self.SetFocus()
        folder = self.folder_hit(event.GetPosition())
        if folder >= 0:
            self.down_at = None
            self.pick_folder(self.folders[folder])
            return
        index = self.hit(event.GetPosition())
        if self.rows and not self.rows.get(index):
            x, y = event.GetPosition()
            top = self.scroll_top()
            self.marquee = Marquee(
                (x, y + top), event.GetPosition(), top, index, event.CmdDown()
            )
            self.down_at = None
            if not self.HasCapture():
                self.CaptureMouse()
            return
        self.down_at = (
            index,
            event.GetPosition(),
            event.ShiftDown() or event.CmdDown(),
        )
        if index not in self.chosen or event.ShiftDown() or event.CmdDown():
            self.choose(index, event.ShiftDown(), event.CmdDown())

    def on_release(self, event):
        if drag := self.marquee:
            if drag.started:
                drag.pointer = event.GetPosition()
                end = self.marquee_end()
                indices = rectangle_indices(
                    (drag.origin[0], drag.origin[1] - self.assets_top),
                    (end[0], end[1] - self.assets_top),
                    self.columns,
                    self.card_width,
                    self.card_height,
                    self.gap,
                    len(self.rows),
                )
                additive = drag.additive
                self.cancel_marquee()
                self.select_box(indices, additive)
            else:
                self.cancel_marquee()
                if not drag.additive:
                    self.choose(drag.down_index)
            return
        if self.down_at:
            index, _, modified = self.down_at
            if index == self.hit(event.GetPosition()) and not (
                modified or event.ShiftDown() or event.CmdDown()
            ):
                self.choose(index)
        self.down_at = None

    def on_double_click(self, event):
        folder = self.folder_hit(event.GetPosition())
        if folder >= 0:
            self.open_folder(self.folders[folder])
            return
        index = self.hit(event.GetPosition())
        if index >= 0:
            self.open_item(index)

    def on_context(self, event):
        self.hover.clear()
        folder = self.folder_hit(event.GetPosition())
        if folder >= 0:
            self.folder_context(self.folders[folder], self, event.GetPosition())
            return
        index = self.hit(event.GetPosition())
        if index >= 0:
            self.context(index, self, event.GetPosition())

    def on_motion(self, event):
        point = event.GetPosition()
        if drag := self.marquee:
            drag.pointer = point
            if not drag.started and max(
                abs(point.x - drag.origin[0]), abs(point.y + drag.top - drag.origin[1])
            ) >= self.FromDIP(5):
                drag.started = True
                self.hot = -1
                self.UnsetToolTip()
                self.marquee_clock.Start(30)
            if drag.started:
                self.Refresh()
            return
        index = self.hit(point)
        if index != self.hot:
            self.hot = index
            row = self.rows.get(index)
            tip = "\n".join(filter(None, (row["name"], row["tags"]))) if row else ""
            self.SetToolTip(tip) if tip else self.UnsetToolTip()
            self.Refresh()
        if not event.LeftIsDown():
            self.scrub_at(point)
        if self.down_at and event.Dragging() and event.LeftIsDown():
            down_index, origin, _ = self.down_at
            if down_index >= 0 and max(
                abs(point.x - origin.x), abs(point.y - origin.y)
            ) >= self.FromDIP(8):
                self.down_at = None
                self.drag(down_index, self)

    def on_leave(self, event):
        self.hover.clear()
        self.hot = -1
        self.Refresh()
        event.Skip()

    def on_focus(self, event):
        self.Refresh()
        event.Skip()

    def marquee_end(self):
        width, height = self.GetClientSize()
        x, y = self.marquee.pointer
        return min(width, max(0, x)), self.scroll_top() + min(height, max(0, y))

    def marquee_box(self):
        if not self.marquee or not self.marquee.started:
            return None
        start, end = self.marquee.origin, self.marquee_end()
        left, right = sorted((start[0], end[0]))
        top, bottom = sorted((start[1], end[1]))
        return wx.Rect(left, top - self.scroll_top(), right - left, bottom - top)

    def scroll_marquee(self, event=None):
        if not self.marquee or not self.marquee.started:
            return
        edge = self.FromDIP(30)
        y = self.marquee.pointer.y
        distance = y - edge if y < edge else y - self.GetClientSize().height + edge
        if edge <= y <= self.GetClientSize().height - edge:
            return
        step = min(5, 1 + abs(distance) // max(1, edge))
        old = self.GetViewStart()[1]
        self.Scroll(0, max(0, old + (step if distance > 0 else -step)))
        if self.GetViewStart()[1] != old:
            self.after_scroll()

    def cancel_marquee(self):
        if not self.marquee:
            return
        self.marquee = None
        self.marquee_clock.Stop()
        if self.HasCapture():
            self.ReleaseMouse()
        if not self.stopped:
            self.Refresh()

    def on_capture_lost(self, event):
        self.cancel_marquee()

    def on_key(self, event):
        key = event.GetKeyCode()
        if event.AltDown() and key in (wx.WXK_LEFT, wx.WXK_RIGHT, wx.WXK_UP):
            event.Skip()
            return
        if self.marquee:
            if key == wx.WXK_ESCAPE:
                self.cancel_marquee()
            return
        if event.CmdDown() and key == ord("A"):
            self.select_all()
        elif key == wx.WXK_ESCAPE:
            self.choose(-1)
        elif self.selected_folder in self.folders and key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self.open_folder(self.selected_folder)
        elif self.selected_folder in self.folders and (
            key == wx.WXK_MENU or key == wx.WXK_F10 and event.ShiftDown()
        ):
            area = self.folder_rect(self.folders.index(self.selected_folder))
            self.folder_context(self.selected_folder, self, area.GetPosition())
        elif self.folders and self.active < 0 and key in (wx.WXK_LEFT, wx.WXK_RIGHT, wx.WXK_UP, wx.WXK_DOWN):
            if self.selected_folder not in self.folders:
                index = 0
            else:
                index = self.folders.index(self.selected_folder)
                step = {wx.WXK_LEFT: -1, wx.WXK_RIGHT: 1, wx.WXK_UP: -self.columns, wx.WXK_DOWN: self.columns}
                target = index + step[key]
                if target >= len(self.folders) and self.rows:
                    asset = min(len(self.rows) - 1, target - len(self.folders))
                    self.choose(asset)
                    self.ensure_visible(asset)
                    return
                index = max(0, min(len(self.folders) - 1, target))
            self.pick_folder(self.folders[index])
            self.ensure_area_visible(self.folder_rect(index))
        elif (
            key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER, wx.WXK_SPACE)
            and self.active >= 0
        ):
            self.open_item(self.active)
        elif (
            key == wx.WXK_MENU or key == wx.WXK_F10 and event.ShiftDown()
        ) and self.active >= 0:
            area = self.rect(self.active)
            self.context(self.active, self, area.GetPosition())
        elif (
            key
            in (
                wx.WXK_LEFT,
                wx.WXK_RIGHT,
                wx.WXK_UP,
                wx.WXK_DOWN,
                wx.WXK_HOME,
                wx.WXK_END,
            )
            and self.rows
        ):
            if key == wx.WXK_HOME:
                index = 0
            elif key == wx.WXK_END:
                index = len(self.rows) - 1
            elif self.active < 0:
                index = 0
            else:
                step = {
                    wx.WXK_LEFT: -1,
                    wx.WXK_RIGHT: 1,
                    wx.WXK_UP: -self.columns,
                    wx.WXK_DOWN: self.columns,
                }
                index = min(len(self.rows) - 1, max(0, self.active + step[key]))
            self.choose(index, event.ShiftDown())
            self.ensure_visible(index)
        else:
            event.Skip()

    def close(self):
        self.stopped = True
        if self.disk_work:
            self.disk_work[0].set()
        self.cancel_marquee()
        self.hover.close()
        self.focus_thumbs(self.service(), ())
        if self.pending:
            self.pending.Stop()
        if self.thumbs_timer:
            self.thumbs_timer.Stop()
        if self.cold_timer:
            self.cold_timer.Stop()
