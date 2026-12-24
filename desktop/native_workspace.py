"""本机工作区状态和已保存文件夹的可访问状态。"""

import json
import os
import queue
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path

from desktop.native_selection import SELECTION_LIMIT
from desktop.native_filters import AssetFilters


PANEL_DEFAULTS = {"sidebar": 204, "inspector": 288}


def restored_panel_widths(state):
    saved = state.get("panel_widths")
    if not isinstance(saved, dict):
        return dict(PANEL_DEFAULTS)
    return {
        name: value
        if type(value := saved.get(name)) is int and 0 < value <= 4000
        else default
        for name, default in PANEL_DEFAULTS.items()
    }


def restored_expanded_folders(state, summary):
    saved = state.get("expanded_folders")
    if not isinstance(saved, dict):
        return set()
    available = {(row["root"], row["folder"]) for row in summary["directories"]}
    return {
        (root["id"], folder)
        for root in summary["roots"]
        if isinstance(folders := saved.get(root["path"]), list)
        for folder in folders
        if isinstance(folder, str) and (not folder or (root["id"], folder) in available)
    }


def save_expanded_folders(roots, expanded):
    sources = {row["id"]: row["path"] for row in roots}
    saved = {}
    for identifier, folder in sorted(expanded):
        if identifier in sources:
            saved.setdefault(sources[identifier], []).append(folder)
    return saved


def restored_folder_pins(state):
    entries = state.get("pinned_folders")
    if not isinstance(entries, list):
        return []
    pins = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        source, folder = entry.get("Source"), entry.get("Folder")
        if not isinstance(source, str) or not source or not isinstance(folder, str):
            continue
        if folder and any(part in ("", ".", "..") for part in folder.split("/")):
            continue
        pins[(source, folder)] = None
    return list(pins)


class Workspace:
    def __init__(self, directory):
        self.path = Path(directory) / "desktop-workspace.json"

    def read(self):
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def write(self, state):
        temporary = self.path.with_name(f".workspace-{uuid.uuid4().hex}.json")
        try:
            temporary.write_text(
                json.dumps(state, ensure_ascii=False), encoding="utf-8"
            )
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)


def startup_scope(state, summary):
    roots = {root["path"]: root["id"] for root in summary["roots"]}
    shares = {
        root["smb_address"]: root["id"] for root in summary["roots"] if root.get("smb_address")
    }

    def indexed_source(path, address):
        if isinstance(address, str) and address:
            return shares.get(address)
        return roots.get(path) if isinstance(path, str) else None

    saved = state.get("scope")
    if isinstance(saved, dict) and saved.get("mode") == "folder":
        identifier = indexed_source(saved.get("source"), saved.get("smb_address"))
        if identifier is not None:
            folder = saved.get("folder")
            present = any(
                row["root"] == identifier and row["folder"] == folder
                for row in summary["directories"]
            )
            scope = ("folder", identifier, folder if present else "")
            return scope, state.get("include_children") is True
    if roots:
        identifier = indexed_source(state.get("last_library"), state.get("last_library_share"))
        if identifier is None:
            identifier = min(roots.values())
        return ("folder", identifier, ""), True
    return ("all", None, ""), False


def save_browse_position(route):
    return {
        "search": route.search,
        "kind": route.kind,
        "filters": route.filters.save(),
        "top": route.top,
        "anchor": (route.top_id, route.top_path) if route.top_id and route.top_path else None,
        "selected": route.selected,
        "active": route.active,
        "active_index": route.active_index,
        "folder_offset": route.folder_offset,
        "folder_choice": route.folder_choice[2] if route.folder_choice else None,
    }


def restore_browse_position(workspace, route, root, kinds):
    scope, saved = workspace.get("scope"), workspace.get("browse_position")
    if not root or not isinstance(scope, dict) or not isinstance(saved, dict):
        return route
    if scope.get("mode") != "folder" or route.mode != "folder" or scope.get("folder") != route.folder:
        return route
    previous = scope.get("source")
    share = scope.get("smb_address")
    if not isinstance(previous, str) or not Path(previous).is_absolute():
        return route
    if share:
        if share != root.get("smb_address"):
            return route
    elif previous != root["path"]:
        return route
    base = Path(root["path"])

    def identity(value):
        if not isinstance(value, (tuple, list)) or len(value) != 2:
            return None
        key, path = value
        if type(key) is not int or not 0 < key < 2**63 or not isinstance(path, str) or len(path) > 4096:
            return None
        try:
            relative = Path(path).relative_to(previous)
        except ValueError:
            return None
        if not relative.parts or ".." in relative.parts:
            return None
        return key, str(base / relative)

    def index(name, default, minimum=0):
        value = saved.get(name)
        return value if type(value) is int and minimum <= value < 2**31 else default

    raw_selection = saved.get("selected")
    selected = tuple(dict.fromkeys(
        asset for value in raw_selection[:SELECTION_LIMIT] if (asset := identity(value))
    )) if isinstance(raw_selection, list) else ()
    active = identity(saved.get("active"))
    anchor = identity(saved.get("anchor"))
    search, kind = saved.get("search"), saved.get("kind")
    folder = saved.get("folder_choice")
    return replace(
        route,
        search=search if isinstance(search, str) and len(search) <= 4096 else route.search,
        kind=kind if isinstance(kind, str) and kind in kinds else route.kind,
        filters=AssetFilters.restore(saved["filters"]) if "filters" in saved else route.filters,
        top=index("top", 0),
        top_path=anchor[1] if anchor else None,
        top_id=anchor[0] if anchor else None,
        selected=selected,
        active=active if active in selected else None,
        active_index=index("active_index", -1, -1) if active in selected else -1,
        folder_offset=index("folder_offset", None),
        folder_choice=("folder", root["id"], folder) if isinstance(folder, str) and len(folder) <= 4096 else None,
    )


def directory_available(path):
    try:
        # 只验证目录能否打开，不遍历文件，也不在窗口线程等待 NAS。
        with os.scandir(path):
            return True
    except OSError:
        return False


class RootAvailability:
    def __init__(self, wake, verify_share=None):
        self.verify_share = verify_share
        self.shares = {}
        self.states = {}
        self.running = {}
        self.focused = None
        self.results = queue.SimpleQueue()
        self.wake = wake

    def update(self, roots):
        shares = {(row["id"], row["path"]): row.get("smb_location") for row in roots}
        active = shares.keys()
        for key in self.states.keys() - active:
            self.states.pop(key)
        for key in active:
            if key not in self.states or shares[key] != self.shares[key]:
                self.states[key] = [None, 0]
        self.shares = shares
        if self.focused not in shares:
            self.focused = None

    def focus(self, root):
        key = (root["id"], root["path"]) if root else None
        key = key if key in self.states else None
        if key != self.focused:
            self.focused = key
            if key is not None:
                self.states[key][1] = 0

    def status(self, root):
        return self.states.get((root["id"], root["path"]), (None, 0))[0]

    def reachable(self):
        return {key for key, (available, _) in self.states.items() if available is True}

    def recheck(self, path=None):
        for (_, registered_path), state in self.states.items():
            if path is None or path == registered_path:
                state[1] = 0

    def probe(self, key, share):
        available = directory_available(key[1])
        if available and share and self.verify_share:
            try:
                available = self.verify_share(key[1], share)
            except (OSError, ValueError):
                available = False
        self.results.put((key, share, available))
        self.wake()

    def poll(self):
        now = time.monotonic()
        changed = False
        while True:
            try:
                key, share, available = self.results.get_nowait()
            except queue.Empty:
                break
            self.running.pop(key, None)
            if key in self.states and share == self.shares[key]:
                state = self.states[key]
                changed |= state[0] is not available
                if key == self.focused:
                    interval = 2.0 if available else 0.75
                else:
                    interval = 12 if available else 5
                state[:] = [available, now + interval]
        for key, started in tuple(self.running.items()):
            if (
                key in self.states
                and now - started >= 4
                and self.states[key][0] is not False
            ):
                self.states[key][0] = False
                changed = True
        self.start_due(now)
        return changed

    def start_due(self, now=None):
        now = time.monotonic() if now is None else now
        # 留一个探测位置给当前库，其他离线 NAS 的慢请求不会占满它。
        keys = self.states if self.focused is None else (
            self.focused, *(key for key in self.states if key != self.focused)
        )
        for key in keys:
            limit = 8 if key == self.focused or self.focused in self.running else 7
            if len(self.running) >= limit:
                break
            if key not in self.running and now >= self.states[key][1]:
                self.running[key] = now
                threading.Thread(
                    target=self.probe, args=(key, self.shares[key]), daemon=True
                ).start()
