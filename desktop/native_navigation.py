"""浏览历史只保存位置和素材身份，不复制整页素材或媒体缓存。"""

from dataclasses import dataclass, replace

from desktop.native_filters import AssetFilters


HISTORY_LIMIT = 32
MEDIA_VIEWS = {"video": "视频素材", "image": "图片素材", "audio": "音频素材"}


def moved_folder(path, moves):
    for old in sorted(moves, key=len, reverse=True):
        if path == old or path.startswith(old + "/"):
            return moves[old] + path[len(old):]
    return path


@dataclass(frozen=True)
class BrowseState:
    mode: str = "all"
    source: str | None = None
    folder: str = ""
    search: str = ""
    kind: str = "all"
    sort: str = "modified"
    recursive: bool = False
    grid: bool = True
    top: int = 0
    top_path: str | None = None
    top_id: int | None = None
    selected: tuple = ()
    active: tuple | None = None
    active_index: int = -1
    revision: str = ""
    folder_offset: int | None = None
    folder_choice: tuple | None = None
    filters: AssetFilters = AssetFilters()
    smart_id: str | None = None

    @property
    def route(self):
        return (
            self.mode,
            self.source,
            self.folder,
            self.search,
            self.kind,
            self.sort,
            self.recursive,
            self.filters,
            self.smart_id,
        )

    @property
    def has_filter(self):
        return bool(
            self.search.strip() or self.kind != "all" or self.filters
            or self.mode in ("tag", "favorite", *MEDIA_VIEWS)
        )

    def remap_source(self, identifier, source, paths, folders):
        def asset(identity):
            key, path = identity
            return key, paths.get(path, path)

        folder_choice = self.folder_choice
        if folder_choice and folder_choice[1] == identifier:
            folder_choice = (
                "folder", identifier, moved_folder(folder_choice[2], folders)
            )
        return replace(
            self,
            folder=moved_folder(self.folder, folders) if self.source == source else self.folder,
            top_path=paths.get(self.top_path, self.top_path),
            selected=tuple(asset(identity) for identity in self.selected),
            active=asset(self.active) if self.active else None,
            folder_choice=folder_choice,
        )

    def scope(self, summary, *, exact=False):
        if self.mode == "folder":
            root = next(
                (row for row in summary["roots"] if row["path"] == self.source), None
            )
            if root:
                if not self.folder:
                    return "folder", root["id"], ""
                if exact:
                    if any(row["root"] == root["id"] and row["folder"] == self.folder for row in summary["directories"]):
                        return "folder", root["id"], self.folder
                    return None
                known = {
                    row["folder"]
                    for row in summary["directories"]
                    if row["root"] == root["id"]
                }
                folder = self.folder
                while folder and folder not in known:
                    folder = folder.rpartition("/")[0]
                return "folder", root["id"], folder
        elif self.mode == "tag" and (
            exact or any(row["tag"] == self.folder for row in summary["tags"])
        ):
            return "tag", None, self.folder
        elif self.mode in ("favorite", *MEDIA_VIEWS):
            return self.mode, None, ""
        if exact and self.mode == "folder":
            return None
        return "all", None, ""


@dataclass(frozen=True)
class SmartFolder:
    id: str
    name: str
    rule: BrowseState

    def save(self):
        rule = self.rule
        return {"Id": self.id, "Name": self.name, "Rule": {
            "Mode": rule.mode, "Source": rule.source, "Folder": rule.folder,
            "Search": rule.search, "Kind": rule.kind, "Sort": rule.sort,
            "Recursive": rule.recursive, "Filters": rule.filters.save(),
        }}


def restore_smart_folders(entries, kinds, sorts):
    folders = {}
    names = set()
    if not isinstance(entries, list):
        return folders
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        identifier, name, values = entry.get("Id"), entry.get("Name"), entry.get("Rule")
        if not (isinstance(identifier, str) and 0 < len(identifier) <= 64 and identifier not in folders
                and isinstance(name, str) and 0 < len(name.strip()) <= 60 and isinstance(values, dict)):
            continue
        name = name.strip()
        if name.casefold() in names:
            continue
        mode, source, folder = values.get("Mode"), values.get("Source"), values.get("Folder", "")
        search, kind, sort = values.get("Search", ""), values.get("Kind", "all"), values.get("Sort", "modified")
        if mode not in ("folder", "all", "favorite", "tag", *MEDIA_VIEWS) or not isinstance(folder, str):
            continue
        if mode == "folder" and (not isinstance(source, str) or not source or (
            folder and any(part in ("", ".", "..") for part in folder.split("/"))
        )):
            continue
        if mode == "tag" and not folder:
            continue
        if not (isinstance(search, str) and isinstance(kind, str) and kind in kinds
                and isinstance(sort, str) and sort in sorts):
            continue
        rule = BrowseState(
            mode=mode, source=source if mode == "folder" else None,
            folder=folder if mode in ("folder", "tag") else "", search=search, kind=kind, sort=sort,
            recursive=values.get("Recursive") is True, filters=AssetFilters.restore(values.get("Filters")),
        )
        if rule.has_filter:
            folders[identifier] = SmartFolder(identifier, name, rule)
            names.add(name.casefold())
    return folders


class BrowseHistory:
    def __init__(self):
        self.entries = []
        self.position = -1

    @property
    def current(self):
        return self.entries[self.position] if self.position >= 0 else None

    def update(self, state):
        if self.position >= 0:
            self.entries[self.position] = state

    def visit(self, state):
        if self.current and self.current.route == state.route:
            return
        del self.entries[self.position + 1 :]
        self.entries.append(state)
        self.entries[:] = self.entries[-HISTORY_LIMIT:]
        self.position = len(self.entries) - 1

    def can_go(self, step):
        return 0 <= self.position + step < len(self.entries)

    def go(self, step):
        if not self.can_go(step):
            return None
        self.position += step
        return self.current
