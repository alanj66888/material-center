"""连续浏览的稀疏目录：界面使用绝对行号，只缓存少量 SQLite 分段。"""

from collections import OrderedDict


CHUNK = 160
MAX_CHUNKS = 8


def chunk_start(index):
    return max(0, index) // CHUNK * CHUNK


class CatalogRows:
    def __init__(self, total=0):
        self.total = total
        self.chunks = OrderedDict()

    def __len__(self):
        return self.total

    def get(self, index):
        if not 0 <= index < self.total:
            return None
        start = chunk_start(index)
        rows = self.chunks.get(start, ())
        pos = index - start
        return rows[pos] if pos < len(rows) else None

    def indexed(self):
        for start, rows in self.chunks.items():
            yield from enumerate(rows, start)

    def copied_span(self, start, end):
        rows = [self.get(index) for index in range(start, end + 1)]
        return rows if all(row is not None for row in rows) else None

    def wanted(self, first, stop):
        stop = min(self.total, stop)
        if first >= stop:
            return ()
        first, last = chunk_start(first), chunk_start(stop - 1)
        # 首先读取露出的素材，之后只预读前后各一段。
        visible = tuple(range(first, last + 1, CHUNK))[: MAX_CHUNKS - 2]
        offsets = (*visible, visible[-1] + CHUNK, first - CHUNK)
        return tuple(offset for offset in offsets if 0 <= offset < self.total)

    def touch(self, offsets):
        for offset in reversed(offsets):
            if offset in self.chunks:
                self.chunks.move_to_end(offset)

    def put(self, offset, rows, wanted=()):
        self.chunks[offset] = rows
        self.chunks.move_to_end(offset)
        while len(self.chunks) > MAX_CHUNKS:
            evict = next(key for key in self.chunks if key not in wanted)
            self.chunks.pop(evict)
