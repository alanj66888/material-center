"""把旧 Mac 工作区的浏览偏好映射到 SwiftUI 工作区。"""

from pathlib import Path
from uuid import uuid4

from desktop.native_navigation import BrowseState, restore_smart_folders
from desktop.native_workspace import restore_browse_position, restored_folder_pins, startup_scope


KINDS = {"all", "image", "video", "audio", "document", "font", "project", "archive", "other"}
SORTS = {"modified", "name", "size"}


def swift_filters(filters):
    def text(value):
        return "" if value is None else str(value)

    return {
        "extensions": ",".join(filters.extensions),
        "minSize": text(None if filters.min_size is None else filters.min_size / 1048576),
        "maxSize": text(None if filters.max_size is None else filters.max_size / 1048576),
        "from": text(filters.modified_from), "through": text(filters.modified_through),
        "colors": list(filters.colors), "shape": filters.shape, "rating": filters.rating,
        "minWidth": text(filters.min_width), "maxWidth": text(filters.max_width),
        "minHeight": text(filters.min_height), "maxHeight": text(filters.max_height),
    }


def swift_route(route, root):
    return {
        "root": root, "folder": route.folder, "mode": route.mode, "search": route.search,
        "kind": route.kind, "sort": route.sort, "recursive": route.recursive,
        "filters": swift_filters(route.filters),
    }


def migrate_workspace(legacy, summary):
    by_path = {row["path"]: row for row in summary["roots"]}
    by_share = {row["smb_address"]: row for row in summary["roots"] if row.get("smb_address")}
    by_id = {row["id"]: row for row in summary["roots"]}
    (mode, active_root, folder), recursive = startup_scope(legacy, summary)
    entries = legacy.get("library_tabs")
    entries = entries if isinstance(entries, list) else []
    tabs = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(scope := entry.get("scope"), dict):
            continue
        path, share = scope.get("source"), scope.get("smb_address")
        root = by_share.get(share) if isinstance(share, str) and share else by_path.get(path) if isinstance(path, str) else None
        if root is None or not isinstance(scope.get("folder"), str):
            continue
        sort = entry.get("sort")
        route = BrowseState(mode="folder", source=root["path"], folder=scope["folder"],
                            sort=sort if isinstance(sort, str) and sort in SORTS else "modified",
                            recursive=entry.get("include_children") is True)
        state = restore_browse_position(entry, route, root, KINDS)
        tabs[root["id"]] = {"id": str(uuid4()), "route": swift_route(state, root["id"]), "first": state.top,
                            "selectedIDs": [identifier for identifier, _ in state.selected]}
    if mode == "folder" and active_root not in tabs:
        root = by_id[active_root]
        sort = legacy.get("sort")
        route = BrowseState(mode="folder", source=root["path"], folder=folder, recursive=recursive,
                            sort=sort if isinstance(sort, str) and sort in SORTS else "modified")
        state = restore_browse_position(legacy, route, root, KINDS)
        tabs[active_root] = {"id": str(uuid4()), "route": swift_route(state, active_root), "first": state.top,
                             "selectedIDs": [identifier for identifier, _ in state.selected]}
    pins = [
        {"id": str(uuid4()), "name": folder.rsplit("/", 1)[-1] or Path(source).name,
         "route": swift_route(BrowseState(mode="folder", source=source, folder=folder, recursive=True), by_path[source]["id"])}
        for source, folder in restored_folder_pins(legacy) if source in by_path
    ]
    smart = []
    for item in restore_smart_folders(legacy.get("smart_folders"), KINDS, SORTS).values():
        root = by_path.get(item.rule.source)
        if item.rule.mode == "folder" and root is None:
            continue
        smart.append({"id": str(uuid4()), "name": item.name, "route": swift_route(item.rule, root["id"] if root else None)})
    width = legacy.get("thumbnail_size")
    fields = legacy.get("card_information")
    fields = fields if isinstance(fields, dict) else {}
    endpoint, model, limit = (legacy.get("organizer_" + name) for name in ("endpoint", "model", "limit"))
    folder_sort = legacy.get("folder_sort")
    preferences = {
        "restoreWorkspace": legacy.get("restore_workspace") is not False,
        "backgroundThumbnails": legacy.get("background_thumbnails") is not False,
        "thumbnailSize": min(275, max(100, width)) if type(width) in {int, float} else 156.0,
        "showList": legacy.get("grid") is False,
        "folderSort": {"name-desc": "descending", "count-desc": "count", "count-asc": "countAscending"}.get(
            folder_sort, "name") if isinstance(folder_sort, str) else "name",
        "showType": fields.get("type") is not False, "showTags": fields.get("tags") is not False,
        "theme": "system",
        "endpoint": endpoint if isinstance(endpoint, str) else "",
        "model": model if isinstance(model, str) else "",
        "budget": limit if type(limit) is int and 0 <= limit <= 100 else 20,
        "team": legacy.get("organizer_share") is not False,
    }
    return {"tabs": list(tabs.values()), "active": tabs.get(active_root, {}).get("id"),
            "lastRoot": active_root, "pinned": pins, "smart": smart, "preferences": preferences}
