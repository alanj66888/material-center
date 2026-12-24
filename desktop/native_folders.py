"""侧栏按同级目录排序，计数包含所有子文件夹中的素材。"""

from collections import defaultdict
from unicodedata import name as unicode_name, normalize
from dataclasses import dataclass


FOLDER_SORTS = {
    "name-asc": "名称：从 A 到 Z",
    "name-desc": "名称：从 Z 到 A",
    "count-desc": "素材数量：从多到少",
    "count-asc": "素材数量：从少到多",
}
FOLDER_SEARCH_LIMIT = 300


@dataclass(frozen=True)
class FolderCard:
    name: str
    source: str
    root: int
    folder: str
    count: int

    @property
    def scope(self):
        return "folder", self.root, self.folder

    @property
    def cover_key(self):
        return self.source, self.folder


@dataclass
class FolderMatches:
    roots: list
    directories: list
    expanded: set
    count: int


def search_folders(roots, directories, query, current):
    query = query.strip().casefold().replace("\\", "/")
    if not query:
        return FolderMatches(roots, directories, set(), 0)
    visible, expanded = set(), set()
    total, admitted = 0, 0

    def include(identifier, folder):
        parts = folder.split("/") if folder else []
        visible.add((identifier, ""))
        for end in range(1, len(parts) + 1):
            visible.add((identifier, "/".join(parts[:end])))
        expanded.update(
            (identifier, "/".join(parts[:end])) for end in range(len(parts))
        )

    for root in roots:
        name = root["path"].rstrip("/\\").replace("\\", "/").rsplit("/", 1)[-1]
        if query in name.casefold():
            total += 1
            if admitted < FOLDER_SEARCH_LIMIT:
                include(root["id"], "")
                admitted += 1
    for row in directories:
        folder = row["folder"]
        if folder == ".":
            continue
        name = folder if "/" in query else folder.rsplit("/", 1)[-1]
        if query in name.casefold():
            total += 1
            if admitted < FOLDER_SEARCH_LIMIT:
                include(row["root"], folder)
                admitted += 1
    if current[0] == "folder" and any(root["id"] == current[1] for root in roots):
        include(current[1], current[2])
    return FolderMatches(
        [root for root in roots if (root["id"], "") in visible],
        [
            row
            for row in directories
            if (row["root"], "" if row["folder"] == "." else row["folder"]) in visible
        ],
        expanded,
        total,
    )


def sort_folders(rows, mode, name, count):
    rows = list(rows)
    if len(rows) < 2:
        return rows
    # 使用目录索引已有的中文拼音和数字自然顺序。
    from catalog_index import name_key

    def key(row):
        label = name(row)
        first = normalize("NFKC", label).lstrip()[:1].lower()
        group = 3
        if "0" <= first <= "9":
            group = 0
        elif "a" <= first <= "z":
            group = 1
        elif first and unicode_name(first, "").startswith(
            ("CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH")
        ):
            group = 2
        return group, name_key(label), label

    rows.sort(key=key)
    if mode.startswith("count-"):
        return sorted(rows, key=count, reverse=mode == "count-desc")
    return rows[::-1] if mode == "name-desc" else rows


def folder_children(directories):
    children = defaultdict(list)
    for row in directories:
        path = row["folder"]
        if path != ".":
            parent, _, name = path.rpartition("/")
            children[(row["root"], parent)].append((name, path, row.get("count", 0)))
    return children
