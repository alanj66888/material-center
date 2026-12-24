"""合并鼠标滑动中的抽帧请求，只在后台保留一个工作。"""

import io
import threading
from collections import OrderedDict

import wx


def poster_key(row):
    identity = row["preview_identity"] if "preview_identity" in row.keys() else None
    return row["id"], identity or row["path"], row["modified"], row["size"]


def thumbnail_pixels(data, size=(400, 260)):
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        if image.format == "JPEG":
            image.draft("RGB", size)
        image.thumbnail(size)
        image = image.convert("RGB")
        return image.width, image.height, image.tobytes()


def scrub_position(fraction):
    # 和网页共享 0..80 的抽帧缓存，用 2.5% 的步长限制快速滑动的请求量。
    return min(80, max(0, round(fraction * 40) * 2))


class HoverFrames:
    def __init__(self, service, repaint):
        self.service, self.repaint = service, repaint
        self.cache = OrderedDict()
        self.sheet = None
        self.row = self.key = self.requested = self.pending = None
        self.position = 0
        self.busy = self.closed = False

    def aim(self, row, fraction):
        service = self.service()
        if not service or not service.backend.CACHED_CAPABILITIES["ffmpeg"]:
            return
        key = poster_key(row)
        position = scrub_position(fraction)
        same = key == self.key
        if same and position == self.position:
            return
        if not same:
            self.sheet = self.requested = None
            service.hover_focus([row["id"]])
        self.row, self.key, self.position = row, key, position
        current = (key, position)
        if current in self.cache:
            self.cache.move_to_end(current)
            self.sheet = self.cache[current]
        self.repaint()
        self.schedule()

    def schedule(self):
        if self.closed or self.key is None or self.busy or self.pending:
            return
        current = (self.key, self.position)
        if current != self.requested and current not in self.cache:
            self.pending = wx.CallLater(65, self.start)

    def start(self):
        self.pending = None
        if self.closed or self.key is None:
            return
        key = (self.key, self.position)
        if key in self.cache:
            return
        self.requested = key
        self.busy = True
        service, row = self.service(), self.row

        def work():
            result = None
            try:
                data, duration = service.hover_frame(row, key[1])
                result = (thumbnail_pixels(data), duration)
            except (OSError, RuntimeError, ValueError):
                pass
            if not self.closed:
                wx.CallAfter(self.loaded, key, result)

        threading.Thread(target=work, name="native-hover", daemon=True).start()

    def loaded(self, key, result):
        self.busy = False
        if self.closed:
            return
        if result:
            pixels, duration = result
            frame = (wx.Bitmap.FromBuffer(*pixels), duration, key[1])
            self.cache[key] = frame
            while len(self.cache) > 24:
                self.cache.popitem(last=False)
            if key[0] == self.key and (self.key, self.position) not in self.cache:
                self.sheet = frame
                self.repaint()
            elif key == (self.key, self.position):
                self.sheet = frame
                self.repaint()
        self.schedule()

    def clear(self):
        if self.pending:
            self.pending.Stop()
            self.pending = None
        if self.key is None:
            return
        self.row = self.key = self.sheet = self.requested = None
        service = self.service()
        if service:
            service.hover_focus([])
        self.repaint()

    def close(self):
        self.closed = True
        self.clear()
