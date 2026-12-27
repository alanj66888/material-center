"""目录页位置、跨页范围和选择身份，相互独立于原生控件。"""

from dataclasses import dataclass
from itertools import groupby

from desktop.native_catalog import chunk_start


SELECTION_LIMIT = 5000


def asset_paths(rows):
    return {str(row["id"]): row["path"] for row in rows}


def rectangle_indices(origin, end, columns, width, height, gap, total):
    """按内容坐标命中真实卡片，忽略间距；超过选择上限时立即返回。"""
    left, right = sorted((origin[0], end[0]))
    top, bottom = sorted((origin[1], end[1]))
    if left == right or top == bottom or not total:
        return ()
    dx, dy = width + gap, height + gap
    cols = [
        c for c in range(columns) if (x := gap + c * dx) < right and x + width > left
    ]
    if not cols:
        return ()
    first = max(0, (top - gap) // dy)
    last = min((total - 1) // columns, (bottom - 1 - gap) // dy)
    indices = []
    for row in range(first, last + 1):
        if gap + row * dy + height <= top:
            continue
        for col in cols:
            index = row * columns + col
            if index < total:
                indices.append(index)
        if len(indices) > SELECTION_LIMIT:
            return None
    return tuple(indices)


@dataclass(frozen=True)
class CatalogSnapshot:
    query: dict
    total: int

    def read_span(self, service, start, end, cancelled=lambda: False):
        """按同一索引版本读取闭区间；只读指定区间，取消时不再继续。"""
        rows = []
        for offset in range(start, min(end + 1, self.total), 200):
            if cancelled():
                return []
            page = service.request(
                "/api/items",
                query={
                    **self.query,
                    "offset": offset,
                    "limit": min(200, end + 1 - offset),
                },
            )
            rows.extend(page["files"])
        return rows

    def read_indices(self, service, indices, cached, cancelled):
        cached = dict(cached)
        missing = (index for index in indices if index not in cached)
        # 同一索引分段的一列或几列只查询一次，提交时再取命中的行。
        for _, group in groupby(missing, key=chunk_start):
            if cancelled():
                return []
            positions = tuple(group)
            first, last = positions[0], positions[-1]
            rows = self.read_span(service, first, last, cancelled)
            if cancelled():
                return []
            if len(rows) != last - first + 1:
                raise ValueError("素材范围已变化，请重新选择")
            cached.update((i, rows[i - first]) for i in positions)
        return [cached[index] for index in indices]


class AssetSelection:
    def __init__(self):
        self.rows = {}
        self.anchor = None

    def replace(self, rows, additive=False):
        chosen = dict(self.rows) if additive else {}
        chosen.update((row["id"], row) for row in rows)
        if len(chosen) > SELECTION_LIMIT:
            return False
        self.rows = chosen
        return True

    def toggle(self, row):
        if self.matches(row):
            del self.rows[row["id"]]
            return True
        return self.replace([row], additive=True)

    def matches(self, row):
        known = self.rows.get(row["id"])
        return known is not None and known["path"] == row["path"]

    def reconcile(self, snapshot, rows):
        # 后台刷新可能与用户点击相交，只更新读取时已选、现在仍是同一条记录的项。
        for identifier, previous in snapshot.items():
            if self.rows.get(identifier) is not previous:
                continue
            current = rows.get(identifier)
            if current and current["path"] == previous["path"]:
                self.rows[identifier] = current
            else:
                self.rows.pop(identifier, None)
