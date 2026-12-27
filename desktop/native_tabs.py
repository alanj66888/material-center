"""素材库标签页只保存浏览位置，复用窗口现有的素材列表。"""

import wx

from desktop.native_navigation import BrowseState
from desktop.native_workspace import restore_browse_position, save_browse_position


class LibraryTabs(wx.Panel):
    def __init__(self, parent, owner):
        super().__init__(parent)
        self.owner = owner
        self.routes = {}
        self.aggregate = BrowseState()
        self.keys = []
        self.refreshing = False
        self.book = wx.Notebook(self, style=wx.NB_TOP, name="素材库标签页")
        self.book.SetMinSize(self.FromDIP(wx.Size(150, 36)))
        self.book.Bind(wx.EVT_NOTEBOOK_PAGE_CHANGED, self.on_changed)
        self.add_button = wx.Button(self, label="+", style=wx.BU_EXACTFIT, name="新建素材库标签页")
        self.add_button.SetToolTip("打开素材库标签页")
        self.add_button.Bind(wx.EVT_BUTTON, self.show_add_menu)
        self.close_button = wx.Button(self, label="×", style=wx.BU_EXACTFIT, name="关闭当前标签页")
        self.close_button.SetToolTip("关闭当前标签页")
        self.close_button.Bind(wx.EVT_BUTTON, self.close_current)
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(self.book, 1, wx.EXPAND)
        for button in (self.add_button, self.close_button):
            row.Add(button, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, self.FromDIP(5))
        self.SetSizer(row)
        self.Hide()

    def roots(self):
        return {root["path"]: root for root in self.owner.summary["roots"]} if self.owner.summary else {}

    def remember(self, state):
        if state.source is None:
            self.aggregate = state
        elif state.source in self.roots():
            self.routes[state.source] = state

    def restore(self, saved, kinds, sorts):
        if not isinstance(saved, list):
            return
        roots = self.roots()
        shares = {root["smb_address"]: root for root in roots.values() if root.get("smb_address")}
        for entry in saved:
            if not isinstance(entry, dict) or not isinstance(scope := entry.get("scope"), dict):
                continue
            previous, address, folder = scope.get("source"), scope.get("smb_address"), scope.get("folder")
            if not isinstance(previous, str) or not isinstance(folder, str):
                continue
            root = shares.get(address) if isinstance(address, str) and address else roots.get(previous)
            if not root:
                continue
            sort = entry.get("sort")
            state = BrowseState(
                mode="folder", source=root["path"], folder=folder, sort=sort if isinstance(sort, str) and sort in sorts else "modified",
                recursive=entry.get("include_children") is True, grid=entry.get("grid") is not False,
                smart_id=entry.get("smart_id") if isinstance(entry.get("smart_id"), str) else None,
            )
            self.routes[state.source] = restore_browse_position(entry, state, root, kinds)

    def saved(self):
        roots = self.roots()
        return [{
            "scope": {"mode": "folder", "source": source, "smb_address": roots[source].get("smb_address"),
                      "folder": state.folder},
            "browse_position": save_browse_position(state),
            "sort": state.sort, "include_children": state.recursive, "grid": state.grid, "smart_id": state.smart_id,
        } for source, state in self.routes.items() if source in roots]

    def refresh(self):
        roots = self.roots()
        root = self.owner.current_root()
        current = root["path"] if root and not self.owner.trash_active else None
        self.routes = {source: state for source, state in self.routes.items() if source in roots}
        if current is not None:
            self.routes.setdefault(current, self.owner.capture_route())
        keys = list(self.routes)
        if current is None or len(roots) > 1:
            keys.insert(0, None)
        self.refreshing = True
        try:
            if keys != self.keys:
                self.book.DeleteAllPages()
                self.keys = keys
                for _ in keys:
                    self.book.AddPage(wx.Panel(self.book), "")
            for index, source in enumerate(keys):
                label = self.owner.root_label(roots[source]).removesuffix(" · 共享") if source is not None else "全部库"
                if self.book.GetPageText(index) != label:
                    self.book.SetPageText(index, label)
            if self.book.GetSelection() != keys.index(current):
                self.book.ChangeSelection(keys.index(current))
            self.close_button.Enable(current is not None)
        finally:
            self.refreshing = False
        if self.Show(bool(roots)):
            self.GetParent().Layout()

    def on_changed(self, event):
        if not self.refreshing and 0 <= event.GetSelection() < len(self.keys):
            self.select(self.keys[event.GetSelection()])
        event.Skip()

    def select(self, source, *, remember=True):
        if self.owner.stopped.is_set() or not self.owner.summary:
            return
        current = self.owner.current_root()
        if remember and source == (current["path"] if current else None) and not self.owner.trash_active:
            return
        if remember:
            self.owner.remember_route()
        if source is None:
            target = self.aggregate
        elif source in self.roots():
            target = self.routes.get(source, BrowseState(mode="folder", source=source, recursive=True, grid=self.owner.view_grid))
        else:
            return
        self.owner.history.visit(target)
        self.owner.restore_route(target)

    def close_current(self, event=None):
        root = self.owner.current_root()
        if root is None or root["path"] not in self.routes:
            return
        previous = list(self.routes).index(root["path"])
        self.routes.pop(root["path"])
        sources = list(self.routes)
        self.select(sources[min(previous, len(sources) - 1)] if sources else None, remember=False)

    def show_add_menu(self, event=None):
        menu = wx.Menu()
        try:
            for source, root in self.roots().items():
                if source in self.routes:
                    continue
                item = menu.Append(wx.ID_ANY, self.owner.root_label(root))
                menu.Bind(wx.EVT_MENU, lambda event, path=source: self.select(path), item)
            if menu.GetMenuItemCount():
                menu.AppendSeparator()
            folder = menu.Append(wx.ID_ANY, "连接文件夹…")
            address = menu.Append(wx.ID_ANY, "通过路径连接…")
            for item, command in ((folder, self.owner.choose), (address, self.owner.enter_path)):
                item.Enable(not self.owner.connection_busy())
                menu.Bind(wx.EVT_MENU, command, item)
            self.add_button.PopupMenu(menu)
        finally:
            menu.Destroy()
