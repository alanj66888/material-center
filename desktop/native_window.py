"""素材库原生窗口。网络和 SQLite 请求都在事件循环之外执行。"""

import io
import queue
import threading
import time
import uuid
from dataclasses import replace
from collections import defaultdict, deque
from pathlib import Path

import wx
import wx.dataview as dv

from desktop.native_backend import LocalService, ServiceError
from desktop.native_catalog import CHUNK, MAX_CHUNKS, CatalogRows, chunk_start
from desktop.native_folders import (
    FOLDER_SEARCH_LIMIT,
    FOLDER_SORTS,
    FolderCard,
    folder_children,
    search_folders,
    sort_folders,
)
from desktop.native_navigation import (
    MEDIA_VIEWS,
    BrowseHistory,
    BrowseState,
    SmartFolder,
    moved_folder,
    restore_smart_folders,
)
from desktop.native_details import FileDetails
from desktop.native_information import (
    CARD_INFORMATION,
    Information,
    file_details,
    file_size,
    information_key,
    restored_card_information,
)
from desktop.native_gallery import (
    THUMBNAIL_DEFAULT,
    THUMBNAIL_MAX,
    THUMBNAIL_MIN,
    Gallery,
)
from desktop.native_filters import AssetFilters, edit_asset_filters
from desktop.native_organizer import OrganizerFlow
from desktop.native_tabs import LibraryTabs
from desktop.native_peek import QuickPreview
from desktop.native_player import Playback, PlaybackView
from desktop.native_selection import (
    SELECTION_LIMIT,
    AssetSelection,
    CatalogSnapshot,
    asset_paths,
)
from desktop.native_grid_cache import GridCacheBuilder
from desktop.native_settings import show_settings
from desktop.native_smb import ConnectionCancelled, mac_smb, same_location, smb_address
from desktop.native_source_watch import MAX_FILE_PROBES, PROBE_INTERVAL, SourceMonitor, in_folder
from desktop.native_trash import TrashPane
from desktop.native_tags import TagEditor
from desktop.native_tree import FolderRow, FolderTree
from desktop.native_workspace import (
    PANEL_DEFAULTS,
    RootAvailability,
    Workspace,
    restored_expanded_folders,
    restored_folder_pins,
    restored_panel_widths,
    restore_browse_position,
    save_browse_position,
    startup_scope,
    save_expanded_folders,
)
from desktop.native_style import (
    MAC,
    WINDOWS,
    PreviewWell,
    Surface,
    button,
    font,
    icon,
    motion_enabled,
    palette,
    window_chrome,
)


KINDS = {
    "all": "全部格式",
    "image": "图片",
    "video": "视频",
    "audio": "音频",
    "document": "文档",
    "font": "字体",
    "project": "工程",
    "archive": "压缩包",
    "other": "其他",
}
SORTS = {"modified": "最近修改", "name": "名称", "size": "文件大小"}
TREE_GLYPHS = ("library", "favorite", "folder", "tag", "trash", "filter", *MEDIA_VIEWS)
TRASH_SCOPE = ("trash", None, "")
UNAVAILABLE_SMART_SCOPE = ("smart-unavailable", None, "")


class Lane:
    """串行执行后台工作；列表和预览只保留最新的待执行请求。"""

    def __init__(self, latest=False):
        self.jobs = queue.Queue(maxsize=1 if latest else 0)
        self.closed = threading.Event()
        threading.Thread(target=self.run, daemon=True).start()

    def submit(self, task, done):
        if self.jobs.full():
            try:
                self.jobs.get_nowait()
            except queue.Empty:
                pass
        self.jobs.put_nowait((task, done))

    def run(self):
        while not self.closed.is_set():
            item = self.jobs.get()
            if item is None or self.closed.is_set():
                return
            task, done = item
            try:
                result = task()
            except Exception as error:
                if not self.closed.is_set():
                    wx.CallAfter(done, None, error)
            else:
                if not self.closed.is_set():
                    wx.CallAfter(done, result, None)

    def close(self):
        self.closed.set()
        try:
            self.jobs.put_nowait(None)
        except queue.Full:
            pass


class AssetList(wx.ListCtrl):
    def __init__(self, parent, request_rows):
        super().__init__(
            parent,
            style=wx.LC_REPORT | wx.LC_VIRTUAL | wx.BORDER_NONE,
        )
        self.rows = CatalogRows()
        self.folders = ()
        self.request_rows = request_rows
        self.viewport_pending = False
        self.SetName("素材列表")
        for index, (label, width) in enumerate(
            (("名称", 245), ("格式", 64), ("标签", 180), ("大小", 86))
        ):
            self.InsertColumn(index, label, width=self.FromDIP(width))
        self.Bind(wx.EVT_SIZE, self.resize_columns)
        self.Bind(wx.EVT_LIST_CACHE_HINT, self.schedule_viewport)
        self.Bind(wx.EVT_MOUSEWHEEL, self.schedule_viewport)
        self.Bind(wx.EVT_SCROLLWIN, self.schedule_viewport)
        self.Bind(wx.EVT_KEY_UP, self.schedule_viewport)
        self.style_rows(palette())

    def resize_columns(self, event):
        event.Skip()
        width = max(self.FromDIP(275), self.GetClientSize().width - self.FromDIP(20))
        for i, share in enumerate((0.48, 0.15, 0.23, 0.14)):
            self.SetColumnWidth(i, round(width * share))

    def style_rows(self, colours):
        if WINDOWS:
            glyphs = ("document", "image", "video", "audio", "folder")
            self.SetSmallImages(
                [icon(glyph, colours.muted, 29, inset=6) for glyph in glyphs]
            )
        self.SetBackgroundColour(colours.surface)
        self.SetForegroundColour(colours.text)
        self.Refresh()

    def OnGetItemImage(self, row):
        if WINDOWS and self.folder_at(row):
            return 4
        if WINDOWS and (item := self.rows.get(self.asset_index(row))):
            return {"image": 1, "video": 2, "audio": 3}.get(item["kind"], 0)
        return -1

    def OnGetItemText(self, row, column):
        if folder := self.folder_at(row):
            return (folder.name, "文件夹", "", f"{folder.count:,} 项")[column]
        row = self.asset_index(row)
        if item := self.rows.get(row):
            return (
                ("★ " if item["favorite"] else "") + item["name"],
                item["ext"].lstrip(".").upper(),
                item["tags"],
                file_size(item["size"]),
            )[column]
        if column == 0 and 0 <= row < len(self.rows):
            self.schedule_viewport()
            return "正在读取…"
        return ""

    def folder_at(self, index):
        return self.folders[index] if 0 <= index < len(self.folders) else None

    def asset_index(self, index):
        return max(-1, index - len(self.folders))

    def native_index(self, index):
        return len(self.folders) + index

    def selected_rows(self):
        current = self.GetFirstSelected()
        while current >= 0:
            yield current
            current = self.GetNextSelected(current)

    def positions(self):
        return {self.asset_index(index) for index in self.selected_rows() if not self.folder_at(index)}

    def choose_positions(self, positions, folder=None):
        current = set(self.selected_rows())
        target = {self.native_index(index) for index in positions}
        if folder is not None and folder in self.folders:
            target.add(self.folders.index(folder))
        for index in current - target:
            self.Select(index, False)
        for index in target - current:
            self.Select(index)

    def show_rows(self, rows, folders=()):
        self.choose_positions(set())
        self.rows = rows
        self.folders = folders
        self.SetItemCount(len(rows) + len(folders))
        self.Refresh()

    def top_index(self):
        return max(0, self.asset_index(self.GetTopItem())) if self.rows else 0

    def scroll_to_folder(self, index):
        if self.folders:
            self.EnsureVisible(min(index, len(self.folders) - 1))
        elif self.rows:
            self.EnsureVisible(0)

    def scroll_to(self, index):
        if not self.rows:
            return
        index = min(len(self.rows) - 1, max(0, index))
        bottom = min(len(self.rows) - 1, index + max(1, self.GetCountPerPage()) - 1)
        self.EnsureVisible(self.native_index(bottom))
        self.EnsureVisible(self.native_index(index))
        self.schedule_viewport()

    def schedule_viewport(self, event=None):
        if event is not None:
            event.Skip()
        if not self.viewport_pending:
            self.viewport_pending = True
            wx.CallAfter(self.viewport)

    def viewport(self):
        if not self:
            return
        self.viewport_pending = False
        if self.rows and self.IsShownOnScreen():
            first = self.top_index()
            self.request_rows(first, first + max(10, self.GetCountPerPage() + 1))


def source_name(path):
    return path.rstrip("/\\").replace("\\", "/").rsplit("/", 1)[-1] or path


def library_name(root):
    if root.get("smb_address"):
        return smb_address(root["smb_address"]).parts[-1]
    return source_name(root["path"])


class FolderDropTarget(wx.FileDropTarget):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.SetDefaultAction(wx.DragCopy)

    def OnEnter(self, x, y, suggested):
        return self.OnDragOver(x, y, suggested)

    def OnDragOver(self, x, y, suggested):
        if suggested in (wx.DragCopy, wx.DragMove, wx.DragLink) and self.window.can_drop_folders():
            return wx.DragCopy
        return wx.DragNone

    def OnDropFiles(self, x, y, filenames):
        return self.window.drop_folders(filenames)


class LibraryWindow(wx.Frame):
    def __init__(self, directory, *, watch_sources=True, warm_thumbnails=True):
        super().__init__(None, title="素材中心", size=wx.Size(1200, 750))
        self.SetSize(self.FromDIP(wx.Size(1200, 750)))
        self.SetMinSize(self.FromDIP(wx.Size(900, 570)))
        self.CreateStatusBar(3)
        self.SetStatusWidths([-2, -1, 0])
        self.warm_thumbnails = warm_thumbnails
        self.grid_cache = None
        self.restore_workspace_on_start = True
        self.background_thumbnails = True
        self.cache_status = ""
        self.cache_ready = 0
        self.catalog_lane = Lane(latest=True)
        self.viewport_lane = Lane(latest=True)
        self.range_lane = Lane(latest=True)
        self.quick_lane = Lane(latest=True)
        self.quick_poster_lane = Lane(latest=True)
        self.preview_lane = Lane(latest=True)
        self.playback_lane = Lane(latest=True)
        self.trash_lane = Lane(latest=True)
        self.trash_read_lane = Lane(latest=True)
        self.trash_inspect_lane = Lane(latest=True)
        self.actions = Lane()
        self.organizer_lane = Lane()
        self.organizer = OrganizerFlow(self, directory, self.organizer_lane)
        self.smb_provider = mac_smb if MAC else None
        self.smb_lane = Lane()
        self.smb_connecting = False
        self.dropped_folders = None
        self.drop_opened = False
        self.drop_errors = []
        self.dragging_originals = False
        self.list_drag_rows = ()
        self.smb_rebinding = False
        self.startup_share = None
        self.scan_completion = None
        self.source_watch_lane = Lane() if watch_sources else None
        self.source_monitor = SourceMonitor()
        self.watched_scope = None
        self.source_watch_cancelled = threading.Event()
        self.source_watch_pending = False
        self.source_watch_publishing = False
        self.next_source_probe = 0
        self.stopped = threading.Event()
        self.service = None
        self.information = Information(
            lambda: self.service,
            wx.CallAfter,
            self.information_ready,
            self.information_readable,
        )
        self.card_options = restored_card_information(None)
        self.current_total_size = 0
        self.workspace = Workspace(directory)
        self.workspace_loaded = False
        self.workspace_timer = None
        self.panel_widths = dict(PANEL_DEFAULTS)
        self.pane_pending = False
        self.applying_panes = False
        self.dragged_panes = set()
        self.zoom_timer = None
        self.zoom_anchor = None
        self.root_monitor = RootAvailability(
            lambda: (
                wx.CallAfter(self.poll_root_status)
                if not self.stopped.is_set()
                else None
            ),
            self.verify_smb,
        )
        self.root_items = {}
        self.total_visible = None
        self.scope = ("all", None, "")
        self.asset_filters = AssetFilters()
        self.last_library = None
        self.summary = None
        self.tree_key = None
        self.folder_sort = "name-asc"
        self.folder_query = ""
        self.folder_search_delay = None
        self.history = BrowseHistory()
        self.pending_restore = None
        self.expanded_folders = set()
        self.folder_pins = []
        self.pin_rows = {}
        self.pin_group = None
        self.pin_group_open = True
        self.smart_folders = {}
        self.smart_id = None
        self.smart_watch_paths = ()
        self.directory_items = {}
        self.nav_items = {}
        self.trash_item = None
        self.trash_count = None
        self.trash_active = False
        self.browse_before_trash = 0
        self.browse_search = ""
        self.catalog_cycle = 0
        self.preview_cycle = 0
        self.current_page = None
        self.viewport_pending = None
        self.visible_offsets = ()
        self.failed_offsets = set()
        self.pending_pick = None
        self.chosen = AssetSelection()
        self.range_cycle = 0
        self.range_loading = False
        self.quick_page = None
        self.quick_position = -1
        self.quick_cycle = 0
        self.quick_image = None
        self.quick_reading = False
        self.quick_neighbors = {}
        self.selected = None
        self.selected_folder = None
        self.selected_key = None
        self.preview_image = None
        self.quick_preview = None
        self.quick_loan = None
        self.scan_id = None
        self.scan_pending = False
        self.scan_tracks_paths = False
        self.scan_recovery = None
        self.scan_open_library = False
        self.pending_source_recovery = {}
        self.rebuilding = False
        self.loading_catalog = False
        self.view_grid = True
        self.list_selection_waiting = False
        self.list_active = -1
        self.command_items = defaultdict(list)
        self.command_ids = {}
        self.status = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.poll_scan, self.status)
        self.Bind(wx.EVT_CLOSE, self.on_close)
        self.build()
        self.Bind(wx.EVT_SYS_COLOUR_CHANGED, self.system_colours)
        self.set_ready(False)
        self.SetStatusText("正在打开本地素材索引…")
        self.actions.submit(lambda: LocalService(directory, video_streams=MAC), self.started)

    def build(self):
        self.make_menus()
        self.colours = palette()
        self.content = content = wx.Panel(self)
        self.surfaces = []
        self.text_styles = []
        self.icon_widgets = []
        self.icon_buttons = []
        self.flat_panels = [content]
        self.catalog_title = "全部素材"
        layout = wx.BoxSizer(wx.VERTICAL)
        if MAC:
            self.build_mac_toolbar()
        else:
            self.build_windows_bar(content, layout)
        self.library_tabs = LibraryTabs(content, self)
        layout.Add(self.library_tabs, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, self.FromDIP(12))
        split = wx.SplitterWindow(content, style=wx.SP_LIVE_UPDATE | wx.SP_NOBORDER)
        self.navigation_split = split
        self.flat_panels.append(split)
        sidebar = self.surface(split, tone="shell", outline=False)
        sidebar_layout = wx.BoxSizer(wx.VERTICAL)
        sidebar_header = wx.BoxSizer(wx.HORIZONTAL)
        sidebar_header.Add(
            self.text(sidebar, "素材库", 11, "muted", bold=True),
            1,
            wx.ALIGN_CENTER_VERTICAL,
        )
        self.folder_sort_button = self.action_button(sidebar, "", "sort")
        self.folder_sort_button.SetName("文件夹排序")
        self.folder_sort_button.SetToolTip("文件夹排序")
        self.folder_sort_button.Bind(wx.EVT_BUTTON, self.show_folder_sort)
        sidebar_header.Add(self.folder_sort_button, 0, wx.ALIGN_CENTER_VERTICAL)
        sidebar_layout.Add(sidebar_header, 0, wx.EXPAND | wx.ALL, self.FromDIP(12))
        self.folder_search = wx.SearchCtrl(sidebar, style=wx.TE_PROCESS_ENTER)
        self.folder_search.SetName("查找素材文件夹")
        self.folder_search.SetDescriptiveText("查找文件夹")
        self.folder_search.ShowCancelButton(False)
        self.folder_search.Bind(wx.EVT_TEXT, self.schedule_folder_search)
        self.folder_search.Bind(wx.EVT_TEXT_ENTER, self.folder_search_changed)
        self.folder_search.Bind(
            wx.EVT_SEARCHCTRL_CANCEL_BTN, lambda event: self.folder_search.Clear()
        )
        sidebar_layout.Add(
            self.folder_search,
            0,
            wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            self.FromDIP(12),
        )
        self.folder_search_note = self.text(
            sidebar, "", 9, "muted", style=wx.ST_NO_AUTORESIZE | wx.ST_ELLIPSIZE_END
        )
        self.folder_search_note.Hide()
        sidebar_layout.Add(
            self.folder_search_note,
            0,
            wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            self.FromDIP(8),
        )
        self.sidebar = sidebar
        self.tree = FolderTree(sidebar, self.populate_folders)
        self.tree.Bind(dv.EVT_DATAVIEW_ITEM_EXPANDING, self.expand)
        self.tree.Bind(dv.EVT_DATAVIEW_ITEM_COLLAPSED, self.collapse)
        self.tree.Bind(dv.EVT_DATAVIEW_SELECTION_CHANGED, self.choose_scope)
        self.tree.Bind(dv.EVT_DATAVIEW_ITEM_CONTEXT_MENU, self.show_folder_menu)
        sidebar_layout.Add(
            self.tree, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, self.FromDIP(8)
        )
        self.library_counts = self.text(
            sidebar, "", 9, "muted", style=wx.ST_NO_AUTORESIZE
        )
        sidebar_layout.Add(self.library_counts, 0, wx.EXPAND | wx.ALL, self.FromDIP(14))
        sidebar.SetSizer(sidebar_layout)
        self.work_area = wx.Panel(split)
        self.flat_panels.append(self.work_area)
        middle = self.browse_area = wx.SplitterWindow(
            self.work_area, style=wx.SP_LIVE_UPDATE | wx.SP_NOBORDER
        )
        self.flat_panels.append(middle)
        listing = self.surface(middle)
        list_layout = wx.BoxSizer(wx.VERTICAL)
        header = wx.BoxSizer(wx.HORIZONTAL)
        titles = wx.BoxSizer(wx.VERTICAL)
        self.heading = self.text(
            listing,
            self.catalog_title,
            17,
            bold=True,
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        self.heading.SetMinSize(self.FromDIP(wx.Size(72, -1)))
        titles.Add(self.heading, 0, wx.EXPAND | wx.BOTTOM, self.FromDIP(3))
        self.scope_meta = self.text(
            listing, "", 9, "muted", style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE
        )
        meta = wx.BoxSizer(wx.HORIZONTAL)
        meta.Add(self.scope_meta, 1, wx.ALIGN_CENTER_VERTICAL)
        self.retry_library = wx.Button(listing, label="重试连接")
        self.retry_library.Bind(wx.EVT_BUTTON, self.retry_current_library)
        meta.Add(self.retry_library, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, self.FromDIP(8))
        self.retry_library.Hide()
        titles.Add(meta, 0, wx.EXPAND)
        header.Add(titles, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, self.FromDIP(12))
        self.include_children = wx.CheckBox(listing, label="包含子文件夹")
        self.include_children.Bind(wx.EVT_CHECKBOX, self.filter_changed)
        header.Add(
            self.include_children,
            0,
            wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            self.FromDIP(10),
        )
        self.include_children.Hide()
        self.kind = self.choice(listing, header, KINDS, "素材格式")
        self.sort = self.choice(listing, header, SORTS, "排序")
        self.view_button = self.action_button(listing, "", "list")
        self.view_button.SetName("切换到列表视图")
        self.view_button.SetToolTip("切换到列表视图")
        self.view_button.Bind(wx.EVT_BUTTON, self.toggle_view)
        header.Add(self.view_button, 0, wx.ALIGN_CENTER_VERTICAL)
        list_layout.Add(
            header,
            0,
            wx.EXPAND | wx.TOP | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            self.FromDIP(15),
        )
        navigation = wx.BoxSizer(wx.HORIZONTAL)
        self.back_button = self.action_button(listing, "", "previous")
        self.forward_button = self.action_button(listing, "", "next")
        self.up_button = self.action_button(listing, "", "up")
        for control, label, action in (
            (self.back_button, "后退", self.go_back),
            (self.forward_button, "前进", self.go_forward),
            (self.up_button, "返回上一级文件夹", self.go_parent),
        ):
            control.SetName(label)
            control.SetToolTip(label)
            control.Bind(wx.EVT_BUTTON, action)
            navigation.Add(
                control, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, self.FromDIP(4)
            )
            control.Disable()
        self.location = self.text(
            listing,
            "全部素材",
            10,
            "muted",
            style=wx.ST_NO_AUTORESIZE | wx.ST_ELLIPSIZE_END,
        )
        self.location.SetName("当前浏览位置")
        self.location.Bind(wx.EVT_LEFT_UP, self.show_location)
        navigation.Add(
            self.location, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, self.FromDIP(6)
        )
        self.save_smart_button = wx.Button(listing, label="保存筛选")
        self.save_smart_button.SetToolTip("保存为智能文件夹")
        self.save_smart_button.Bind(wx.EVT_BUTTON, self.save_smart_folder)
        self.save_smart_button.Hide()
        navigation.Add(self.save_smart_button, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, self.FromDIP(6))
        self.filter_button = self.action_button(listing, "", "filter")
        self.filter_button.SetName("高级筛选")
        self.filter_button.SetToolTip("高级筛选")
        self.filter_button.Bind(wx.EVT_BUTTON, self.show_asset_filters)
        navigation.Add(self.filter_button, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, self.FromDIP(4))
        self.location_menu_button = self.action_button(listing, "", "more")
        self.location_menu_button.SetName("跳转到上级文件夹")
        self.location_menu_button.SetToolTip("选择上级文件夹")
        self.location_menu_button.Bind(wx.EVT_BUTTON, self.show_location)
        navigation.Add(self.location_menu_button, 0, wx.ALIGN_CENTER_VERTICAL)
        list_layout.Add(
            navigation, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, self.FromDIP(12)
        )
        self.files = AssetList(listing, self.request_rows)
        self.files.Bind(wx.EVT_LIST_ITEM_SELECTED, self.file_selected)
        self.files.Bind(wx.EVT_LIST_ITEM_DESELECTED, self.file_selected)
        self.files.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.activate_row)
        self.files.Bind(wx.EVT_LEFT_DOWN, self.list_click)
        self.files.Bind(wx.EVT_LEFT_UP, self.list_release)
        self.files.Bind(wx.EVT_LIST_ITEM_RIGHT_CLICK, self.row_menu)
        self.files.Bind(wx.EVT_LIST_BEGIN_DRAG, self.drag_file)
        self.files.Bind(wx.EVT_KEY_DOWN, self.list_key)
        self.files.Bind(wx.EVT_CONTEXT_MENU, self.keyboard_menu)
        self.listing = listing
        list_layout.Add(self.files, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, self.FromDIP(12))
        self.gallery = Gallery(
            listing,
            self.pick_index,
            self.select_all,
            self.open_index,
            self.show_row_menu,
            self.drag_index,
            lambda: self.service,
            self.request_rows,
            self.select_rectangle,
            self.information,
            self.refresh_information,
            self.card_options,
            self.select_folder_card,
            self.open_folder_card,
            self.folder_card_context,
        )
        list_layout.Add(
            self.gallery, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, self.FromDIP(5)
        )
        self.gallery.Hide()
        self.empty_card = wx.Panel(listing)
        empty_layout = wx.BoxSizer(wx.VERTICAL)
        empty_layout.AddStretchSpacer()
        empty_layout.Add(
            self.glyph(self.empty_card, "folder", 40),
            0,
            wx.ALIGN_CENTER_HORIZONTAL | wx.BOTTOM,
            self.FromDIP(12),
        )
        self.empty_title = self.text(
            self.empty_card, "正在打开素材库…", 15, bold=True, style=wx.ALIGN_CENTER
        )
        self.empty_note = self.text(
            self.empty_card, "", 10, "muted", style=wx.ALIGN_CENTER
        )
        empty_layout.Add(self.empty_title, 0, wx.EXPAND | wx.BOTTOM, self.FromDIP(8))
        empty_layout.Add(self.empty_note, 0, wx.EXPAND | wx.BOTTOM, self.FromDIP(15))
        self.empty_connect = self.action_button(
            self.empty_card, "连接文件夹…", "connect"
        )
        self.empty_connect.Bind(wx.EVT_BUTTON, self.choose)
        connect_controls = wx.BoxSizer(wx.HORIZONTAL)
        connect_controls.Add(self.empty_connect, 0, wx.ALIGN_CENTER_VERTICAL)
        self.empty_nas = wx.Button(self.empty_card, label="输入 NAS 地址…")
        self.empty_nas.Bind(wx.EVT_BUTTON, self.enter_path)
        connect_controls.Add(
            self.empty_nas, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, self.FromDIP(8)
        )
        self.empty_nas.Hide()
        empty_layout.Add(connect_controls, 0, wx.ALIGN_CENTER_HORIZONTAL)
        empty_layout.AddStretchSpacer()
        self.empty_card.SetSizer(empty_layout)
        list_layout.Add(
            self.empty_card, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, self.FromDIP(12)
        )
        self.files.Hide()
        self.empty_connect.Hide()
        footer = wx.BoxSizer(wx.HORIZONTAL)
        self.browse_text = self.text(
            listing,
            "0 项",
            10,
            "muted",
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        footer.Add(
            self.browse_text, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, self.FromDIP(8)
        )
        self.card_information_button = self.action_button(listing, "显示信息", "more")
        self.card_information_button.SetName("卡片显示信息")
        self.card_information_button.SetToolTip(
            "选择卡片显示的文件名、尺寸和时长等信息"
        )
        self.card_information_button.Bind(wx.EVT_BUTTON, self.show_card_information)
        footer.Add(
            self.card_information_button,
            0,
            wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            self.FromDIP(8),
        )
        self.zoom_label = self.text(listing, "缩略图", 9, "muted")
        footer.Add(
            self.zoom_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, self.FromDIP(8)
        )
        self.zoom = wx.Slider(
            listing,
            value=THUMBNAIL_DEFAULT,
            minValue=THUMBNAIL_MIN,
            maxValue=THUMBNAIL_MAX,
        )
        self.zoom.SetName("缩略图大小")
        self.zoom.SetToolTip("拖动调整缩略图大小")
        self.zoom.SetMinSize(self.FromDIP(wx.Size(96, -1)))
        self.zoom.Bind(wx.EVT_SLIDER, self.zoom_changed)
        footer.Add(self.zoom, 0, wx.ALIGN_CENTER_VERTICAL)
        list_layout.Add(footer, 0, wx.EXPAND | wx.ALL, self.FromDIP(13))
        listing.SetSizer(list_layout)
        info = self.surface(middle)
        details = wx.BoxSizer(wx.VERTICAL)
        details.Add(
            self.text(info, "预览与详情", 11, "muted", bold=True),
            0,
            wx.EXPAND | wx.ALL,
            self.FromDIP(15),
        )
        self.picture = PreviewWell(info)
        self.picture.SetMinSize(self.FromDIP(wx.Size(144, 96)))
        self.surfaces.append(self.picture)
        self.picture.Bind(wx.EVT_SIZE, self.resize_poster)
        details.Add(
            self.picture,
            1,
            wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            self.FromDIP(14),
        )
        self.inline_stage = wx.Panel(info)
        self.inline_stage.Hide()
        details.Add(
            self.inline_stage,
            1,
            wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            self.FromDIP(14),
        )
        self.inline = self.new_inline_playback(
            PlaybackView(info, self.picture, self.inline_stage, details, compact=True, activate=self.activate_inline)
        )
        self.properties = wx.ScrolledWindow(info, style=wx.VSCROLL | wx.BORDER_NONE)
        self.properties.SetScrollRate(0, self.FromDIP(16))
        self.properties.SetMinSize(self.FromDIP(wx.Size(144, 230)))
        self.flat_panels.append(self.properties)
        properties = wx.BoxSizer(wx.VERTICAL)
        centered = wx.ALIGN_CENTER | wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE
        self.name = self.text(
            self.properties, "未选择素材", 13, bold=True, style=centered
        )
        self.file_meta = self.text(self.properties, "", 10, "muted", style=centered)
        self.detail = self.text(self.properties, "", 10, "muted", style=centered)
        self.detail.Hide()
        for widget in (self.name, self.file_meta):
            properties.Add(widget, 0, wx.EXPAND | wx.BOTTOM, self.FromDIP(8))
        self.extra_details = FileDetails(self.properties, self)
        self.extra_details.SetMinSize(self.FromDIP(wx.Size(120, 74)))
        properties.Add(
            self.extra_details,
            0,
            wx.EXPAND | wx.BOTTOM,
            self.FromDIP(10),
        )
        self.tag_editor = TagEditor(self.properties, self)
        self.edit = self.tag_editor.input
        self.rating_pending = False
        self.rating_button = wx.Button(self.properties, label="未评分")
        self.rating_button.Bind(wx.EVT_BUTTON, self.edit_rating)
        self.rating_button.Hide()
        properties.Add(self.rating_button, 0, wx.BOTTOM, self.FromDIP(8))
        self.organize_button = wx.Button(self.properties, label="AI 整理…", name="AI 整理")
        self.organize_button.Bind(wx.EVT_BUTTON, self.organizer.open)
        self.organize_button.Hide()
        properties.Add(self.organize_button, 0, wx.BOTTOM, self.FromDIP(8))
        properties.Add(self.tag_editor, 0, wx.EXPAND)
        self.properties.SetSizer(properties)
        details.Add(
            self.properties,
            0,
            wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            self.FromDIP(14),
        )
        info.SetSizer(details)
        info.Bind(wx.EVT_SIZE, self.resize_details)
        middle.SetMinimumPaneSize(self.FromDIP(222))
        middle.SetSashGravity(1)
        middle.SplitVertically(listing, info, -self.FromDIP(288))
        split.SetMinimumPaneSize(self.FromDIP(165))
        work_layout = wx.BoxSizer(wx.VERTICAL)
        work_layout.Add(middle, 1, wx.EXPAND)
        self.trash = TrashPane(self.work_area, self)
        work_layout.Add(self.trash, 1, wx.EXPAND)
        self.trash.Hide()
        self.work_area.SetSizer(work_layout)
        split.SplitVertically(sidebar, self.work_area, self.FromDIP(204))
        layout.Add(split, 1, wx.EXPAND | wx.ALL, self.FromDIP(12))
        content.SetSizer(layout)
        self.bind_pane(split, "sidebar")
        self.bind_pane(middle, "inspector")
        self.bind_pane(self.trash.split, "inspector")
        for area in (self.sidebar, self.tree, self.listing, self.empty_card, self.gallery, self.files):
            area.SetDropTarget(FolderDropTarget(self))
        self.Bind(wx.EVT_SIZE, self.resize_workspace)
        self.search_delay = None
        self.list_mouse = -1
        self.apply_palette()
        self.Center()

    def surface(self, parent, **options):
        panel = Surface(parent, **options)
        self.surfaces.append(panel)
        return panel

    def resize_details(self, event):
        event.Skip()
        panel = event.GetEventObject()
        height = min(246, max(158, panel.ToDIP(panel.GetClientSize().height) - 330))
        desired = panel.FromDIP(height)
        if self.properties.GetMinSize().height != desired:
            self.properties.SetMinSize((-1, desired))
            panel.Layout()
            self.properties.FitInside()

    def show_card_information(self, event):
        menu = wx.Menu()
        try:
            for key, (label, _) in CARD_INFORMATION.items():
                item = menu.AppendCheckItem(wx.ID_ANY, label)
                item.Check(self.card_options[key])
                menu.Bind(
                    wx.EVT_MENU,
                    lambda event, field=key: self.set_card_option(
                        field, event.IsChecked()
                    ),
                    item,
                )
            self.card_information_button.PopupMenu(menu)
        finally:
            menu.Destroy()

    def set_card_option(self, key, enabled):
        if key in CARD_INFORMATION:
            self.card_options = {**self.card_options, key: bool(enabled)}
            self.gallery.set_card_options(self.card_options)
            self.schedule_workspace()

    def playback_readable(self, row):
        root = self.indexed_root(row["root"])
        return root is not None and self.root_monitor.status(root) is not False

    def information_readable(self, row):
        return (
            (
                row["root"],
                next(
                    (
                        source["path"]
                        for source in self.summary["roots"]
                        if source["id"] == row["root"]
                    ),
                    None,
                ),
            )
            in self.root_monitor.reachable()
            if self.summary
            else False
        )

    def refresh_information(self):
        if self.stopped.is_set() or not hasattr(self, "gallery"):
            return
        visible = []
        if self.card_options["dimensions"] or self.card_options["duration"]:
            if (
                not self.trash_active
                and self.view_grid
                and self.gallery.IsShownOnScreen()
            ):
                visible = [
                    row
                    for index in self.gallery.visible()
                    if (row := self.files.rows.get(index))
                ]
        selected = (
            self.selected
            if not self.trash_active and len(self.chosen.rows) == 1
            else None
        )
        self.information.focus(visible, selected)

    def information_ready(self, key):
        if self.stopped.is_set():
            return
        if (
            self.selected
            and information_key(self.selected) == key
            and len(self.chosen.rows) == 1
        ):
            self.update_file_details()
        if self.gallery.IsShownOnScreen():
            self.gallery.fitted_text.clear()
            self.gallery.Refresh()

    def update_file_details(self):
        if not hasattr(self, "extra_details"):
            return
        count = len(self.chosen.rows)
        if self.selected and count == 1:
            row = self.selected
            fields = file_details(row, self.information.peek(row))
        elif count:
            fields = [
                ("已选素材", f"{count:,} 项"),
                (
                    "文件总大小",
                    file_size(sum(row["size"] for row in self.chosen.rows.values())),
                ),
            ]
        else:
            fields = [
                ("文件数量", f"{self.total_visible or 0:,} 项"),
                ("文件总大小", file_size(self.current_total_size)),
            ]
        self.extra_details.show_fields(fields)

    def bind_pane(self, splitter, kind):
        splitter.Bind(
            wx.EVT_SPLITTER_SASH_POS_CHANGING,
            lambda event: self.limit_pane(event, splitter, kind),
        )
        splitter.Bind(
            wx.EVT_SPLITTER_SASH_POS_CHANGED,
            lambda event: self.save_pane(event, splitter, kind),
        )

    def pane_position(self, splitter, kind, desired):
        available = splitter.GetClientSize().width - splitter.GetSashSize()
        low, other = (165, 570) if kind == "sidebar" else (340, 222)
        minimum = splitter.FromDIP(low)
        maximum = max(minimum, available - splitter.FromDIP(other))
        return min(maximum, max(minimum, desired))

    def limit_pane(self, event, splitter, kind):
        if event.GetEventObject() is not splitter:
            event.Skip()
            return
        if not self.applying_panes:
            self.dragged_panes.add(splitter.GetId())
        event.SetSashPosition(
            self.pane_position(splitter, kind, event.GetSashPosition())
        )

    def save_pane(self, event, splitter, kind):
        if event.GetEventObject() is not splitter:
            event.Skip()
            return
        identifier = splitter.GetId()
        was_dragged = identifier in self.dragged_panes
        self.dragged_panes.discard(identifier)
        # wx 在窗口缩放时也会产生变化事件，只保存由用户拖动产生的宽度。
        if self.applying_panes or not was_dragged:
            return
        position = self.pane_position(splitter, kind, event.GetSashPosition())
        width = (
            position
            if kind == "sidebar"
            else splitter.GetClientSize().width - splitter.GetSashSize() - position
        )
        self.panel_widths[kind] = splitter.ToDIP(width)
        self.schedule_workspace()
        self.schedule_pane_layout()

    def resize_workspace(self, event):
        event.Skip()
        if event.GetEventObject() is self:
            self.dragged_panes.clear()
            self.schedule_pane_layout()

    def schedule_pane_layout(self):
        if not self.pane_pending and not self.stopped.is_set():
            self.pane_pending = True
            wx.CallAfter(self.apply_pane_widths)

    def apply_pane_widths(self):
        self.pane_pending = False
        if self.stopped.is_set() or not self.IsShownOnScreen():
            return
        self.applying_panes = True
        try:
            active = self.trash.split if self.trash_active else self.browse_area
            for splitter, kind in (
                (self.navigation_split, "sidebar"),
                (active, "inspector"),
            ):
                width = splitter.FromDIP(self.panel_widths[kind])
                desired = (
                    width
                    if kind == "sidebar"
                    else splitter.GetClientSize().width - splitter.GetSashSize() - width
                )
                position = self.pane_position(splitter, kind, desired)
                if splitter.GetSashPosition() != position:
                    splitter.SetSashPosition(position)
        finally:
            self.applying_panes = False

    def text(self, parent, label, size, tone="text", bold=False, style=0):
        widget = wx.StaticText(parent, label=label, style=style)
        font(widget, size, bold)
        self.text_styles.append((widget, tone))
        return widget

    def glyph(self, parent, name, size):
        widget = wx.StaticBitmap(parent, bitmap=icon(name, self.colours.accent, size))
        self.icon_widgets.append((widget, name, size))
        return widget

    def action_button(self, parent, label, glyph, left=False):
        control = button(parent, label, glyph, left)
        self.icon_buttons.append((control, glyph))
        return control

    def make_search(self, parent):
        self.search = wx.SearchCtrl(parent, style=wx.TE_PROCESS_ENTER)
        self.search.SetName("搜索素材")
        self.search.SetDescriptiveText("搜索名称、路径或标签")
        self.search.ShowCancelButton(False)
        self.search.Bind(
            wx.EVT_SEARCHCTRL_CANCEL_BTN, lambda event: self.search.Clear()
        )
        self.search.Bind(wx.EVT_TEXT, self.schedule_search)
        self.search.Bind(wx.EVT_TEXT_ENTER, self.search_changed)
        self.search.SetMinSize(self.FromDIP(wx.Size(232, 32)))

    def build_windows_bar(self, parent, layout):
        bar = self.surface(parent, outline=False)
        row = wx.BoxSizer(wx.HORIZONTAL)
        start = wx.BoxSizer(wx.HORIZONTAL)
        end = wx.BoxSizer(wx.HORIZONTAL)
        commands = wx.BoxSizer(wx.HORIZONTAL)
        start.Add(
            self.glyph(bar, "library", 25),
            0,
            wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            self.FromDIP(8),
        )
        start.Add(
            self.text(bar, "素材中心", 13, bold=True), 0, wx.ALIGN_CENTER_VERTICAL
        )
        self.make_search(bar)
        more = self.action_button(bar, "", "more")
        more.SetName("更多命令")
        more.SetToolTip("更多命令")
        more.Bind(wx.EVT_BUTTON, self.show_app_menu)
        commands.Add(more, 0, wx.ALIGN_CENTER_VERTICAL)
        side = max(start.GetMinSize().width, commands.GetMinSize().width)
        start.SetMinSize((side, -1))
        end.SetMinSize((side, -1))
        end.AddStretchSpacer()
        end.Add(commands, 0, wx.ALIGN_CENTER_VERTICAL)
        row.Add(start, 1, wx.ALIGN_CENTER_VERTICAL)
        row.Add(
            self.search,
            2,
            wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT,
            self.FromDIP(12),
        )
        row.Add(end, 1, wx.ALIGN_CENTER_VERTICAL)
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(row, 1, wx.EXPAND | wx.ALL, self.FromDIP(12))
        bar.SetSizer(outer)
        layout.Add(bar, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, self.FromDIP(12))

    def build_mac_toolbar(self):
        # Frame 工具栏会由 Cocoa 安装为 NSToolbar，让系统绘制最新材质。
        self.toolbar = self.CreateToolBar(wx.TB_HORIZONTAL | wx.TB_FLAT | wx.TB_TEXT)
        self.toolbar.AddStretchableSpace()
        self.make_search(self.toolbar)
        self.search.SetSize(self.FromDIP(wx.Size(256, 32)))
        self.toolbar.AddControl(self.search, "搜索素材")
        self.toolbar.Realize()

    def apply_palette(self):
        colours = self.colours = palette()
        for panel in self.flat_panels:
            panel.SetBackgroundColour(colours.shell)
        for surface in self.surfaces:
            surface.set_palette(colours)
        for widget, tone in self.text_styles:
            widget.SetForegroundColour(getattr(colours, tone))
        for widget, name, size in self.icon_widgets:
            widget.SetBitmap(icon(name, colours.accent, size))
        for widget, name in self.icon_buttons:
            widget.SetBitmap(icon(name, colours.text))
        self.empty_card.SetBackgroundColour(colours.surface)
        self.tree.set_palette(
            colours,
            [icon(glyph, colours.accent, 18, inset=1) for glyph in TREE_GLYPHS],
        )
        self.files.style_rows(colours)
        self.extra_details.SetBackgroundColour(colours.surface)
        self.properties.SetBackgroundColour(colours.surface)
        self.tag_editor.SetBackgroundColour(colours.surface)
        self.trash.items.SetBackgroundColour(colours.surface)
        self.trash.items.SetForegroundColour(colours.text)
        self.gallery.set_palette(colours)
        self.picture.motion = motion_enabled()
        self.update_view_button()
        window_chrome(self, colours.dark)
        self.content.Refresh()

    def system_colours(self, event):
        event.Skip()

        def update():
            if not self.stopped.is_set():
                self.apply_palette()
                self.tree_key = None
                if self.summary:
                    self.rebuild_tree(self.summary)

        wx.CallAfter(update)

    def choice(self, parent, bar, values, name):
        widget = wx.Choice(parent, choices=list(values.values()))
        widget.SetSelection(0)
        widget.SetName(name)
        widget.Bind(wx.EVT_CHOICE, self.filter_changed)
        bar.Add(widget, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, self.FromDIP(8))
        return widget

    def make_menus(self):
        bar = wx.MenuBar()
        library, asset = wx.Menu(), wx.Menu()
        self.commands = {
            "back": ("后退\t" + ("Ctrl+[" if MAC else "Alt+Left"), self.go_back),
            "forward": ("前进\t" + ("Ctrl+]" if MAC else "Alt+Right"), self.go_forward),
            "up": ("返回上一级\t" + ("Ctrl+Up" if MAC else "Alt+Up"), self.go_parent),
            "connect": ("连接文件夹…\tCtrl+O", self.choose),
            "path": ("通过地址连接…" if MAC else "通过路径连接…", self.enter_path),
            "search": ("搜索素材\tCtrl+F", lambda event: self.search.SetFocus()),
            "folder-search": (
                "查找文件夹\tCtrl+Shift+F",
                lambda event: self.folder_search.SetFocus(),
            ),
            "rescan": ("刷新当前文件夹\t" + ("Ctrl+R" if MAC else "F5"), self.rescan),
            "disconnect": ("断开当前文件夹…", self.disconnect_current),
            "trash": ("素材回收站", self.show_trash),
            "settings": ("设置…", self.open_settings),
            "ai-queue": ("AI 整理任务…", self.organizer.jobs.open),
            "view": ("切换缩略图／列表\tCtrl+Shift+L", self.toggle_view),
            "open": ("打开原文件", self.open),
            "rename": ("重命名…\tF2", self.rename_selected),
            "quick": ("快速预览", self.show_selected_preview),
            "locate": ("在素材库中定位", self.locate_selected),
            "reveal": (
                (
                    "在 Finder 中显示"
                    if wx.Platform == "__WXMAC__"
                    else "在资源管理器中显示"
                )
                + "\tCtrl+Shift+R",
                lambda event: self.file_action("reveal"),
            ),
            "tags": ("编辑标签…\tCtrl+T", self.edit_tags),
            "rating": ("设置评分…", self.edit_rating),
            "organize": ("AI 整理…", self.organizer.open),
            "favorite": ("切换收藏\tCtrl+D", self.favorite),
            "copy": ("复制文件路径\tCtrl+Shift+C", self.copy_path),
            "recycle": ("移入素材回收站…", self.recycle_selected),
        }
        for key, (label, callback) in self.commands.items():
            menu = (
                library
                if key
                in {
                    "connect",
                    "path",
                    "search",
                    "folder-search",
                    "rescan",
                    "disconnect",
                    "view",
                    "trash",
                    "settings",
                    "ai-queue",
                    "back",
                    "forward",
                    "up",
                }
                else asset
            )
            item = menu.Append(wx.ID_ANY, label)
            self.command_items[key].append(item)
            self.command_ids[key] = item.GetId()
            self.Bind(wx.EVT_MENU, callback, item)
        library.AppendSeparator()
        library.Append(wx.ID_EXIT)
        self.Bind(wx.EVT_MENU, lambda event: self.Close(), id=wx.ID_EXIT)
        bar.Append(library, "素材库")
        bar.Append(asset, "素材")
        if MAC:
            self.SetMenuBar(bar)
        else:
            self.menu_model = bar
            accelerators = []
            for key, (label, _) in self.commands.items():
                if "\t" in label:
                    entry = wx.AcceleratorEntry()
                    entry.FromString(label)
                    entry.Set(
                        entry.GetFlags(), entry.GetKeyCode(), self.command_ids[key]
                    )
                    accelerators.append(entry)
            self.SetAcceleratorTable(wx.AcceleratorTable(accelerators))

    def show_app_menu(self, event):
        menu = wx.Menu()
        try:
            for key in self.commands:
                if key == "open":
                    menu.AppendSeparator()
                command = self.command_items[key][0]
                item = menu.Append(self.command_ids[key], command.GetItemLabel())
                item.Enable(command.IsEnabled())
            menu.AppendSeparator()
            menu.Append(wx.ID_EXIT, "退出")
            event.GetEventObject().PopupMenu(menu)
        finally:
            menu.Destroy()

    def connection_busy(self):
        return bool(self.scan_pending or self.scan_id or self.smb_connecting or self.dropped_folders is not None)

    def set_connect_enabled(self, enabled):
        enabled = bool(enabled and not self.connection_busy())
        self.empty_connect.Enable(enabled)
        self.empty_nas.Enable(enabled)
        for key in ("connect", "path"):
            self.command_items[key][0].Enable(enabled)

    def set_ready(self, ready):
        self.set_connect_enabled(ready)
        self.search.Enable(ready)
        self.kind.Enable(ready)
        self.sort.Enable(ready)
        self.zoom.Enable(ready)
        self.filter_button.Enable(ready)
        for key in (
            "search",
            "folder-search",
            "rescan",
            "disconnect",
            "trash",
            "settings",
            "ai-queue",
        ):
            self.command_items[key][0].Enable(
                ready and key not in {"rescan", "disconnect"}
            )
        self.selection_commands()
        self.refresh_navigation_controls()

    def started(self, service, error):
        if self.stopped.is_set():
            return
        if error:
            self.SetStatusText("无法打开本地素材索引：" + str(error))
            self.show_empty("无法打开素材库", "请检查本机资料库目录后重新启动。")
            return
        self.service = service
        self.organizer.start(service)
        self.grid_cache = GridCacheBuilder(service)
        self.status.Start(450)
        threading.Thread(target=self.watch_tags, args=(service,), daemon=True).start()
        self.catalog_lane.submit(
            lambda: (self.workspace.read(), service.request("/api/catalog")),
            self.restore_workspace,
        )

    def restore_workspace(self, result, error):
        if self.stopped.is_set():
            return
        self.set_ready(True)
        self.workspace_loaded = not error
        if error:
            if self.warm_thumbnails:
                self.grid_cache.enable()
            self.load_catalog()
            return
        prefs, self.summary = result
        self.restore_workspace_on_start = prefs.get("restore_workspace") is not False
        self.background_thumbnails = prefs.get("background_thumbnails") is not False
        if self.warm_thumbnails or not self.background_thumbnails:
            self.grid_cache.set_enabled(self.background_thumbnails)
        self.organizer.restore(prefs)
        self.tag_editor.restore_drafts(prefs.get("tag_drafts"))
        startup = prefs if self.restore_workspace_on_start else {
            key: prefs.get(key) for key in ("last_library", "last_library_share")
        }
        self.scope, recursive = startup_scope(startup, self.summary)
        saved_tabs = startup.get("library_tabs")
        self.library_tabs.restore(saved_tabs, KINDS, SORTS)
        saved_scope = prefs.get("scope")
        if saved_tabs == [] and isinstance(saved_scope, dict) and saved_scope.get("mode") == "all":
            self.scope, recursive = ("all", None, ""), False
        self.smart_folders = restore_smart_folders(prefs.get("smart_folders"), KINDS, SORTS)
        smart_id = startup.get("smart_folder_id")
        if isinstance(smart_id, str) and smart_id in self.smart_folders:
            self.smart_id = smart_id
            rule = self.smart_folders[smart_id].rule
            self.scope = rule.scope(self.summary, exact=True) or UNAVAILABLE_SMART_SCOPE
            recursive = rule.recursive
        root = self.current_root()
        if self.smb_provider and root and root.get("smb_address"):
            self.startup_share = root["id"]
        roots = {root["path"] for root in self.summary["roots"]}
        pending = prefs.get("pending_source_recovery")
        if isinstance(pending, list):
            for item in pending:
                if not isinstance(item, dict):
                    continue
                source = item.get("Source")
                folder = item.get("Folder")
                pending_recursive = item.get("Recursive")
                if (
                    isinstance(source, str)
                    and source in roots
                    and isinstance(folder, str)
                    and isinstance(pending_recursive, bool)
                ):
                    self.queue_source_recovery((source, folder, pending_recursive))
        if root and self.scope[0] == "folder":
            self.queue_source_recovery((root["path"], self.scope[2], False))
        self.panel_widths = restored_panel_widths(prefs)
        self.expanded_folders = restored_expanded_folders(prefs, self.summary)
        self.folder_pins = restored_folder_pins(prefs)
        self.pin_group_open = prefs.get("pinned_folders_expanded") is not False
        self.schedule_pane_layout()
        mode = prefs.get("folder_sort")
        if isinstance(mode, str) and mode in FOLDER_SORTS:
            self.folder_sort = mode
        self.folder_sort_button.SetToolTip(
            "文件夹排序 · " + FOLDER_SORTS[self.folder_sort]
        )
        self.view_grid = prefs.get("grid") is not False
        self.card_options = restored_card_information(prefs.get("card_information"))
        self.gallery.set_card_options(self.card_options)
        zoom = prefs.get("thumbnail_size")
        if type(zoom) is int and THUMBNAIL_MIN <= zoom <= THUMBNAIL_MAX:
            self.zoom.SetValue(zoom)
            self.gallery.set_thumbnail_size(zoom)
        self.include_children.SetValue(recursive)
        sort = prefs.get("sort")
        if sort in SORTS:
            self.sort.SetSelection(list(SORTS).index(sort))
        self.update_view_button()
        initial = self.capture_route()
        if self.smart_id:
            initial = replace(self.smart_folders[self.smart_id].rule, smart_id=self.smart_id, grid=self.view_grid)
        state = restore_browse_position(startup, initial, root, KINDS)
        self.asset_filters = state.filters
        self.search.ChangeValue(state.search)
        self.search.ShowCancelButton(bool(state.search))
        self.kind.SetSelection(list(KINDS).index(state.kind))
        self.sort.SetSelection(list(SORTS).index(state.sort))
        self.sync_root_state()
        self.history.visit(state)
        self.refresh_navigation_controls()
        self.load_catalog(restore=state if state is not initial else None)

    def sync_root_state(self):
        if not self.summary:
            return
        roots = self.summary["roots"]
        command = self.command_items["connect"][0]
        label = "连接其他文件夹…\tCtrl+O" if roots else self.commands["connect"][0]
        if command.GetItemLabel() != label:
            command.SetItemLabel(label)
        self.root_monitor.update(roots)
        self.root_monitor.start_due()
        self.gallery.set_online_roots(identifier for identifier, _ in self.root_monitor.reachable())
        self.rebuild_tree(self.summary)
        self.update_library_chrome()

    def open_settings(self, event=None):
        if self.workspace_loaded and self.service and not self.trash_active:
            show_settings(self, FOLDER_SORTS, CARD_INFORMATION, THUMBNAIL_MIN, THUMBNAIL_MAX, MAC)

    def write_workspace(self, *, report_failure=False):
        timer, self.workspace_timer = self.workspace_timer, None
        if timer:
            timer.Stop()
        if not self.workspace_loaded or self.stopped.is_set():
            return
        mode, identifier, folder = self.scope
        root = next(
            (row for row in self.summary["roots"] if row["id"] == identifier), None
        )
        recent_share = next(
            (row.get("smb_address") for row in self.summary["roots"] if row["path"] == self.last_library),
            None,
        )
        sort = list(SORTS)[max(0, self.sort.GetSelection())]
        position = None
        if mode == "folder" and root and not self.trash_active:
            state = self.capture_route()
            if self.loading_catalog:
                previous = self.pending_restore or self.history.current
                if previous and previous.route == state.route and previous.grid == state.grid:
                    state = previous
            else:
                state = self.capture_browse_position(state)
            position = save_browse_position(state)
            self.library_tabs.remember(state)
        try:
            self.workspace.write(
                {
                    "scope": {
                        "mode": mode,
                        "source": root["path"] if root else None,
                        "smb_address": root.get("smb_address") if root else None,
                        "folder": folder,
                    },
                    "last_library": self.last_library,
                    "last_library_share": recent_share,
                    "library_tabs": self.library_tabs.saved(),
                    "browse_position": position,
                    "grid": self.view_grid,
                    "thumbnail_size": self.gallery.thumbnail_size,
                    "card_information": self.card_options,
                    "include_children": self.include_children.GetValue(),
                    "sort": sort,
                    "folder_sort": self.folder_sort,
                    "panel_widths": self.panel_widths,
                    "expanded_folders": save_expanded_folders(
                        self.summary["roots"], self.expanded_folders
                    ),
                    "pinned_folders": [
                        {"Source": source, "Folder": folder} for source, folder in self.folder_pins
                    ],
                    "pinned_folders_expanded": self.pin_group_open,
                    "smart_folders": [folder.save() for folder in self.smart_folders.values()],
                    "smart_folder_id": self.smart_id,
                    "restore_workspace": self.restore_workspace_on_start,
                    "background_thumbnails": self.background_thumbnails,
                    "tag_drafts": self.tag_editor.saved_drafts(),
                    **self.organizer.saved(),
                    "pending_source_recovery": [
                        {"Source": source, "Folder": folder, "Recursive": recursive}
                        for source, folder, recursive in self.pending_source_recovery
                    ],
                }
            )
        except OSError:
            if report_failure:
                raise

    def schedule_workspace(self):
        if not self.workspace_loaded:
            return
        if self.workspace_timer:
            self.workspace_timer.Stop()
        self.workspace_timer = wx.CallLater(220, self.write_workspace)

    def show_empty(self, title=None, message="", connect=False):
        self.empty_card.Show(title is not None)
        self.files.Show(title is None and not self.view_grid)
        self.gallery.Show(title is None and self.view_grid)
        self.empty_connect.Show(connect)
        self.empty_nas.Show(connect and self.smb_provider is not None)
        self.zoom.Show(title is None and self.view_grid)
        self.zoom_label.Show(title is None and self.view_grid)
        self.card_information_button.Show(title is None and self.view_grid)
        if title is not None:
            self.empty_title.SetLabel(title)
            self.empty_note.SetLabel(message)
            self.empty_card.Layout()
        self.listing.Layout()
        if title is None and self.view_grid:
            self.gallery.viewport()
        elif title is None:
            self.files.schedule_viewport()

    def update_view_button(self):
        label = "切换到列表视图" if self.view_grid else "切换到缩略图视图"
        self.view_button.SetBitmap(
            icon("list" if self.view_grid else "grid", self.colours.text)
        )
        self.view_button.SetName(label)
        self.view_button.SetToolTip(label)

    def toggle_view(self, event=None):
        if self.trash_active:
            return
        first = self.browse_top()
        self.view_grid = not self.view_grid
        self.update_view_button()
        self.schedule_workspace()
        if self.files.rows or self.gallery.folders:
            self.show_empty()
            if self.selected_folder:
                index = self.gallery.folders.index(self.selected_folder)
                if self.view_grid:
                    self.gallery.ensure_area_visible(self.gallery.folder_rect(index))
                else:
                    self.files.scroll_to_folder(index)
            elif first > 0 or not self.gallery.folders:
                (self.gallery if self.view_grid else self.files).scroll_to(first)
            elif self.view_grid:
                self.gallery.Scroll(0, 0)
                self.gallery.after_scroll()
            else:
                self.files.scroll_to_folder(0)

    def browse_top(self):
        if self.trash_active:
            return self.browse_before_trash
        return (
            self.gallery.visible().start if self.view_grid else self.files.top_index()
        )

    def zoom_changed(self, event=None):
        if self.zoom_anchor is None:
            self.gallery.remember_scroll()
            self.zoom_anchor = self.gallery.scroll_anchor
        if self.zoom_timer:
            self.zoom_timer.Stop()
        self.gallery.set_thumbnail_size(self.zoom.GetValue(), self.zoom_anchor)
        self.zoom_timer = wx.CallLater(200, self.finish_zoom)
        self.schedule_workspace()

    def finish_zoom(self):
        self.zoom_timer = self.zoom_anchor = None

    def watch_tags(self, service):
        next_trash_check = time.monotonic() + 15
        while not self.stopped.is_set():
            try:
                check_trash = time.monotonic() >= next_trash_check
                if check_trash:
                    next_trash_check = time.monotonic() + 15
                state = service.post("sync-tags", tags_only=not check_trash)
                if not self.stopped.is_set():
                    wx.CallAfter(self.shared_status, state)
                if service.post("wait-tags", after=state["cursor"])["waited"]:
                    continue
            except Exception as error:
                if not self.stopped.is_set():
                    wx.CallAfter(
                        self.shared_status, {"errors": [{"error": str(error)}]}
                    )
            self.stopped.wait(2)

    def shared_status(self, state):
        if self.stopped.is_set():
            return
        errors = state["errors"]
        enabled = sum(row["enabled"] for row in state.get("shared_roots", []))
        self.SetStatusText(
            "共享标签："
            + (
                "部分目录同步失败"
                if errors
                else "改名后的标签正在后台同步"
                if state.get("pending_moves")
                else "部分目录正在后台同步"
                if state.get("pending_tags")
                else f"已连接 {enabled} 个共享库"
                if enabled
                else "暂无共享库"
            ),
            1,
        )
        count = state.get("trash_count")
        if count is not None:
            changed = self.trash_count != count
            self.update_trash_count(count)
            revised = state.get("trash_revision", self.trash.revision) != self.trash.revision
            if (changed or revised or state.get("trash_changed")) and self.trash_active:
                self.trash.refresh_items()
        if (
            self.summary
            and not self.source_watch_publishing
            and not self.smb_rebinding
            and state.get("revision", self.summary["revision"])
            != self.summary["revision"]
        ):
            # 从本机索引刷新。标签通知后保留当前页和当前选择。
            if not self.loading_catalog:
                self.load_catalog(keep=True)

    def schedule_search(self, event):
        self.search.ShowCancelButton(bool(self.search.GetValue()))
        if self.search_delay is not None:
            self.search_delay.Stop()
        self.search_delay = wx.CallLater(180, self.search_changed)

    def stop_search_delay(self):
        if self.search_delay is not None:
            self.search_delay.Stop()
            self.search_delay = None

    def search_changed(self, event=None):
        self.stop_search_delay()
        if self.trash_active:
            self.trash.filter(self.search.GetValue())
        else:
            self.filter_changed()

    def schedule_folder_search(self, event=None):
        self.folder_search.ShowCancelButton(bool(self.folder_search.GetValue()))
        if self.folder_search_delay:
            self.folder_search_delay.Stop()
        self.folder_search_delay = wx.CallLater(160, self.folder_search_changed)

    def folder_search_changed(self, event=None):
        if self.folder_search_delay:
            self.folder_search_delay.Stop()
            self.folder_search_delay = None
        self.folder_query = self.folder_search.GetValue().strip()
        self.folder_search.ShowCancelButton(bool(self.folder_query))
        if self.summary:
            self.rebuild_tree(self.summary)

    def capture_route(self):
        mode, _, folder = self.scope
        root = self.current_root()
        source = root["path"] if root else None
        if smart := self.smart_folders.get(self.smart_id):
            mode, source, folder = smart.rule.mode, smart.rule.source, smart.rule.folder
        return BrowseState(
            mode=mode,
            source=source,
            folder=folder,
            search=self.browse_search if self.trash_active else self.search.GetValue(),
            kind=list(KINDS)[max(0, self.kind.GetSelection())],
            sort=list(SORTS)[max(0, self.sort.GetSelection())],
            recursive=self.include_children.GetValue(),
            grid=self.view_grid,
            filters=self.asset_filters,
            smart_id=self.smart_id,
        )

    def capture_browse_position(self, state):
        top = self.browse_top()
        row = self.files.rows.get(top)
        return replace(
            state,
            grid=self.view_grid,
            top=top,
            top_path=row["path"] if row else None,
            top_id=row["id"] if row else None,
            selected=tuple(
                (row["id"], row["path"]) for row in self.chosen.rows.values()
            ),
            active=(self.selected["id"], self.selected["path"]) if self.selected else None,
            active_index=self.list_active,
            revision=self.current_page.query["revision"] if self.current_page else "",
            folder_offset=(
                self.gallery.scroll_top()
                if self.view_grid and self.gallery.folders and self.gallery.scroll_top() < self.gallery.assets_top
                else self.files.GetTopItem()
                if not self.view_grid and self.files.folder_at(self.files.GetTopItem())
                else None
            ),
            folder_choice=self.selected_folder.scope if self.selected_folder else None,
        )

    def remember_route(self):
        if self.history.current and not self.loading_catalog and not self.trash_active:
            state = self.capture_browse_position(self.history.current)
            self.history.update(state)
            self.library_tabs.remember(state)

    def refresh_navigation_controls(self):
        ready = self.service is not None and self.summary is not None
        flags = {
            "back": ready and (self.trash_active or self.history.can_go(-1)),
            "forward": ready and not self.trash_active and self.history.can_go(1),
            "up": ready and not self.trash_active and self.scope[0] == "folder",
        }
        for key, control in (
            ("back", self.back_button),
            ("forward", self.forward_button),
            ("up", self.up_button),
        ):
            control.Enable(flags[key])
            self.command_items[key][0].Enable(flags[key])
        root = self.current_root()
        self.location.SetLabel(
            library_name(root) + (" / " + self.scope[2] if self.scope[2] else "")
            if root
            else self.catalog_title
        )
        self.location.SetToolTip(
            root["path"] + (" / " + self.scope[2] if self.scope[2] else "")
            if root
            else self.catalog_title
        )
        self.location_menu_button.Enable(ready and root is not None)
        rule = self.capture_route()
        selected = self.smart_folders.get(self.smart_id)
        show_save = bool(ready and self.summary["roots"] and not self.trash_active
                         and self.scope != UNAVAILABLE_SMART_SCOPE and rule.has_filter
                         and (not selected or replace(rule, smart_id=None).route != selected.rule.route))
        if self.save_smart_button.Show(show_save):
            self.listing.Layout()

    def go_back(self, event=None):
        if self.trash_active:
            self.return_to_browse()
        else:
            self.travel(-1)

    def go_forward(self, event=None):
        if not self.trash_active:
            self.travel(1)

    def travel(self, step):
        if not self.summary or not self.history.can_go(step):
            return
        self.remember_route()
        self.restore_route(self.history.go(step))

    def restore_route(self, state):
        self.stop_search_delay()
        if self.trash_active:
            self.leave_trash(restore=False)
        self.smart_id = state.smart_id if state.smart_id in self.smart_folders else None
        self.scope = state.scope(self.summary, exact=self.smart_id is not None) or UNAVAILABLE_SMART_SCOPE
        self.asset_filters = state.filters
        self.search.ChangeValue(state.search)
        self.search.ShowCancelButton(bool(state.search))
        self.kind.SetSelection(list(KINDS).index(state.kind))
        self.sort.SetSelection(list(SORTS).index(state.sort))
        self.include_children.SetValue(state.recursive)
        self.view_grid = state.grid
        self.update_view_button()
        resolved = self.capture_route()
        state = replace(
            state, mode=resolved.mode, source=resolved.source, folder=resolved.folder, smart_id=self.smart_id
        )
        self.history.update(state)
        self.tree_key = None
        self.rebuild_tree(self.summary)
        self.chosen = AssetSelection()
        if self.quick_preview and self.quick_preview.IsShown():
            self.quick_preview.Close()
        self.total_visible = None
        self.update_library_chrome()
        self.schedule_workspace()
        self.load_catalog(restore=state)

    def navigate_scope(self, scope, clear_search=True):
        if not self.summary:
            return
        if self.trash_active:
            self.leave_trash(restore=False)
        self.leave_smart_folder()
        self.scope = scope
        if clear_search:
            self.search.ChangeValue("")
            self.search.ShowCancelButton(False)
        self.tree_key = None
        self.rebuild_tree(self.summary)
        self.total_visible = None
        self.update_library_chrome()
        self.filter_changed()

    def go_parent(self, event=None):
        mode, identifier, folder = self.scope
        if mode == "folder" and not self.trash_active:
            self.navigate_scope(
                ("folder", identifier, folder.rpartition("/")[0])
                if folder
                else ("all", None, "")
            )

    def show_location(self, event=None):
        root = self.current_root()
        if not root:
            return
        paths = [
            (("all", None, ""), "全部素材"),
            (("folder", root["id"], ""), library_name(root)),
        ]
        current = ""
        for part in filter(None, self.scope[2].split("/")):
            current = "/".join(filter(None, (current, part)))
            paths.append(
                (
                    ("folder", root["id"], current),
                    library_name(root) + " / " + current,
                )
            )
        menu = wx.Menu()
        try:
            for scope, label in paths:
                item = menu.Append(wx.ID_ANY, label.replace("&", "&&"))
                item.Enable(scope != self.scope)
                menu.Bind(
                    wx.EVT_MENU,
                    lambda event, target=scope: self.navigate_scope(target),
                    item,
                )
            self.location_menu_button.PopupMenu(menu)
        finally:
            menu.Destroy()

    def filter_changed(self, event=None):
        self.stop_search_delay()
        self.remember_route()
        self.history.visit(self.capture_route())
        self.pending_restore = None
        self.refresh_navigation_controls()
        self.browse_before_trash = 0
        self.chosen = AssetSelection()
        if self.quick_preview and self.quick_preview.IsShown():
            self.quick_preview.Close()
        self.schedule_workspace()
        self.load_catalog()

    def show_asset_filters(self, event=None):
        if not self.summary or self.trash_active:
            return
        self.stop_search_delay()
        filters = edit_asset_filters(self, self.asset_filters)
        if self.stopped.is_set():
            return
        if filters is not None and filters != self.asset_filters:
            self.asset_filters = filters
            self.total_visible = None
            self.update_library_chrome()
        if self.history.current and self.history.current.route != self.capture_route().route:
            self.filter_changed()

    def smart_folder_name(self, title, selected=None):
        value = selected.name if selected else ""
        others = {folder.name.casefold() for folder in self.smart_folders.values() if folder != selected}
        while not self.stopped.is_set():
            with wx.TextEntryDialog(self, "名称", title, value) as dialog:
                dialog.SetMaxLength(60)
                if dialog.ShowModal() != wx.ID_OK:
                    return None
                value = dialog.GetValue().strip()
            if 0 < len(value) <= 60 and value.casefold() not in others:
                return value
            wx.MessageBox("请输入一个未使用的名称，最多 60 个字符。", title, wx.OK | wx.ICON_INFORMATION, self)

    def save_smart_folder(self, event=None):
        if not self.summary or self.trash_active or self.scope == UNAVAILABLE_SMART_SCOPE:
            return
        self.stop_search_delay()
        if not self.capture_route().has_filter:
            return
        name = self.smart_folder_name("保存为智能文件夹")
        if name and not self.stopped.is_set():
            # 命名窗口打开期间，后台补查可能已确认原目录改名。
            rule = replace(self.capture_route(), smart_id=None)
            if self.scope == UNAVAILABLE_SMART_SCOPE or not rule.has_filter:
                self.SetStatusText("当前目录或筛选已变化，请恢复后重新保存。")
                return
            folder = SmartFolder(uuid.uuid4().hex, name, rule)
            self.smart_folders[folder.id] = folder
            self.open_smart_folder(folder.id)
        elif self.history.current and self.history.current.route != self.capture_route().route:
            self.filter_changed()

    def open_smart_folder(self, identifier):
        folder = self.smart_folders.get(identifier)
        if folder is None or not self.summary or self.stopped.is_set():
            return
        target = replace(folder.rule, smart_id=identifier, grid=self.view_grid)
        if not self.trash_active and target.route == self.capture_route().route:
            return
        self.remember_route()
        self.history.visit(target)
        self.restore_route(target)

    def leave_smart_folder(self):
        if self.smart_id is None:
            return False
        self.smart_id = None
        self.asset_filters = AssetFilters()
        self.kind.SetSelection(0)
        return True

    def rename_smart_folder(self, folder):
        name = self.smart_folder_name("重命名智能文件夹", folder)
        if name and folder.id in self.smart_folders and not self.stopped.is_set():
            self.smart_folders[folder.id] = replace(self.smart_folders[folder.id], name=name)
            self.rebuild_tree(self.summary)
            self.update_library_chrome()
            self.schedule_workspace()

    def update_smart_folder(self, identifier):
        if identifier != self.smart_id or self.scope == UNAVAILABLE_SMART_SCOPE:
            return
        rule = replace(self.capture_route(), smart_id=None)
        if rule.has_filter and (folder := self.smart_folders.get(identifier)):
            self.smart_folders[identifier] = replace(folder, rule=rule)
            self.refresh_navigation_controls()
            self.schedule_workspace()

    def remove_smart_folder(self, identifier):
        if self.smart_folders.pop(identifier, None) is None:
            return
        self.history.entries[:] = [replace(state, smart_id=None) if state.smart_id == identifier else state
                                   for state in self.history.entries]
        if self.smart_id == identifier:
            if self.scope == UNAVAILABLE_SMART_SCOPE:
                self.navigate_scope(("all", None, ""))
            else:
                self.smart_id = None
                self.load_catalog(keep=True)
        self.rebuild_tree(self.summary)
        self.update_library_chrome()
        self.schedule_workspace()

    def load_catalog(self, keep=False, restore=None, notice=None):
        if self.service is None or self.stopped.is_set():
            return
        self.catalog_cycle += 1
        if restore is not None:
            self.pending_restore = restore
        elif keep:
            restore = self.pending_restore
        cycle = self.catalog_cycle
        self.loading_catalog = True
        self.cancel_range()
        self.pending_pick = None
        self.selection_commands()
        mode, root, folder = self.scope
        smart_rule = self.capture_route() if self.smart_id is not None else None
        if smart_rule:
            mode, folder = smart_rule.mode, smart_rule.folder
        if self.grid_cache:
            self.grid_cache.prefer(root if mode == "folder" else None, folder if mode == "folder" else "")
        tag = folder if mode == "tag" else ""
        first = restore.top if restore else self.browse_top() if keep else 0
        cached = self.summary if not keep else None
        previous = self.current_page
        retained = dict(self.chosen.rows)
        if not keep:
            self.selected_folder = None
            self.gallery.selected_folder = None
            self.rebuilding = True
            try:
                self.current_page = None
                self.viewport_pending = None
                self.visible_offsets = ()
                self.files.show_rows(CatalogRows())
                self.gallery.show_rows(self.files.rows)
            finally:
                self.rebuilding = False
            self.select(None)
            self.list_active = -1
            self.browse_text.SetLabel("正在读取…")
        service = self.service
        available = self.root_monitor.reachable()
        advanced = self.asset_filters.query()
        params = {
            "root": root or "",
            "folder": folder if mode == "folder" else "",
            "recursive": int(mode != "folder" or self.include_children.GetValue()),
            "view": mode if mode in ("favorite", *MEDIA_VIEWS) else "all",
            "tag": tag,
            "search": self.browse_search
            if self.trash_active
            else self.search.GetValue(),
            "kind": list(KINDS)[self.kind.GetSelection()],
            "sort": list(SORTS)[self.sort.GetSelection()],
            "limit": CHUNK,
            **advanced,
        }

        def fetch():
            # 修订号变化时重取目录和当前页，避免混合两个版本的索引。
            for attempt in range(3):
                summary = (
                    cached
                    if attempt == 0 and cached
                    else service.request("/api/catalog")
                )
                items_params = {
                    **params,
                    "revision": summary["revision"],
                }
                smart_scope = None
                if smart_rule:
                    smart_scope = smart_rule.scope(summary, exact=True)
                    if smart_scope is None:
                        empty = {"files": [], "total": 0, "size": 0, "offset": 0}
                        return summary, empty, items_params, {}, -1, 0, UNAVAILABLE_SMART_SCOPE
                    items_params["root"] = smart_scope[1] or ""
                if not items_params["root"]:
                    sources = {(row["id"], row["path"]) for row in summary["roots"]}
                    admitted = sources & available
                    if not sources or sources != admitted:
                        items_params["available_roots"] = ",".join(
                            str(key[0]) for key in sorted(admitted)
                        )
                try:
                    position = first
                    active_position = restore.active_index if restore else -1
                    if restore and restore.top_path and restore.revision != items_params["revision"]:
                        anchor = (restore.top_id, restore.top_path) if restore.top_id is not None else None
                        if anchor is None and restore.active and restore.active[1] == restore.top_path:
                            anchor = restore.active
                        if anchor and restore.folder_offset is None:
                            location = service.asset_location(*anchor, restore.sort, query=items_params)
                            if location:
                                position = location["position"]
                                if anchor == restore.active:
                                    active_position = position
                    page_offset = chunk_start(position)
                    items = service.catalog_items({**items_params, "offset": page_offset})
                    last = chunk_start(max(0, items["total"] - 1))
                    if page_offset > last:
                        items = service.catalog_items({**items_params, "offset": last})
                    checked = None
                    if restore and restore.selected:
                        checked = service.selection_rows(
                            items_params, [key for key, _ in restore.selected]
                        )
                    elif retained and (
                        previous is None or previous.query != items_params
                    ):
                        checked = service.selection_rows(items_params, retained)
                    active_index = -1
                    if (
                        restore
                        and restore.active
                        and checked
                        and restore.active[0] in checked
                    ):
                        if restore.revision == items_params["revision"]:
                            active_index = active_position
                        elif 0 <= active_position < items["total"]:
                            # 索引更新后只验证原位置的一条记录，不按旧行号误预览新素材。
                            candidate = service.catalog_items({
                                **items_params,
                                "offset": active_position,
                                "limit": 1,
                            })["files"]
                            if (
                                candidate
                                and (candidate[0]["id"], candidate[0]["path"])
                                == restore.active
                            ):
                                active_index = active_position
                    return summary, items, items_params, checked, active_index, position, smart_scope
                except ServiceError as error:
                    if error.status != 409 or attempt == 2:
                        raise

        def ready(result, error):
            if self.stopped.is_set() or cycle != self.catalog_cycle:
                return
            self.loading_catalog = False
            # 只在扫描提交阶段等待路径映射，遍历素材时仍刷新标签。
            if keep and self.scan_tracks_paths and service.backend.SCANS.status(self.scan_id).get("phase") in ("publishing", "done"):
                self.selection_commands()
                return
            if error:
                if restore is self.pending_restore:
                    self.pending_restore = None
                self.SetStatusText("读取素材失败：" + str(error))
                if keep and previous:
                    self.update_navigation()
                    self.selection_commands()
                else:
                    self.browse_text.SetLabel("读取失败")
                    self.show_empty("暂时无法读取素材", "可以切换目录或重新搜索。")
                self.refresh_navigation_controls()
                return
            self.summary, items, query, checked, active_index, position, smart_scope = result
            self.workspace_loaded = True
            if self.trash_count is None:
                self.update_trash_count(self.summary.get("trash_count"))
            if smart_scope is not None:
                self.scope = smart_scope
            elif root is not None and not self.current_root():
                self.scope = ("all", None, "")
                self.filter_changed()
                return
            elif root is not None and folder and not any(
                row["root"] == root and row["folder"] == folder
                for row in self.summary["directories"]
            ):
                self.scope = self.capture_route().scope(self.summary)
                self.filter_changed()
                return
            if checked is not None:
                if restore:
                    self.chosen.replace(
                        checked[key]
                        for key, path in restore.selected
                        if key in checked and checked[key]["path"] == path
                    )
                else:
                    self.chosen.reconcile(retained, checked)
            if restore is self.pending_restore:
                self.pending_restore = None
            if previous and previous.query != query:
                self.chosen.anchor = None
            total = items["total"]
            children = self.folder_cards(self.summary)
            folder_scope = restore.folder_choice if restore else self.selected_folder.scope if self.selected_folder else None
            self.selected_folder = next((folder for folder in children if folder.scope == folder_scope), None)
            self.gallery.selected_folder = self.selected_folder
            same_query = (
                previous is not None
                and previous.query == query
                and previous.total == total
                and self.gallery.folders == children
                and keep
            )
            if not same_query:
                self.viewport_pending = None
                self.failed_offsets.clear()
                self.visible_offsets = ()
                self.current_page = CatalogSnapshot(query, total)
            cache = self.files.rows if same_query else CatalogRows(total)
            cache.put(items["offset"], items["files"], self.visible_offsets)
            self.total_visible = total
            self.current_total_size = items["size"]
            self.sync_root_state()
            target = min(max(0, position), max(0, total - 1))
            if restore and restore.top_path:
                target = next(
                    (
                        items["offset"] + i
                        for i, row in enumerate(items["files"])
                        if row["path"] == restore.top_path
                    ),
                    target,
                )
            self.rebuilding = True
            try:
                if not same_query:
                    self.files.show_rows(cache, children)
                    if restore:
                        self.gallery.scroll_anchor = (
                            (-1, restore.folder_offset)
                            if restore.grid and restore.folder_offset is not None
                            else (target, 0)
                        )
                    self.gallery.show_rows(
                        cache, keep=keep or restore is not None, folders=children, revision=query["revision"]
                    )
                    if restore and not restore.grid and restore.folder_offset is not None:
                        self.files.scroll_to_folder(restore.folder_offset)
                    elif total and restore:
                        self.files.scroll_to(target)
                    elif not keep:
                        self.files.scroll_to_folder(0)
                    elif keep and total and not self.view_grid:
                        self.files.scroll_to(first)
                else:
                    self.files.Refresh()
                    self.gallery.rows_changed()
            finally:
                self.rebuilding = False
            preferred = (
                restore.active[0]
                if restore and restore.active
                else self.selected["id"]
                if self.selected and keep
                else None
            )
            self.restore_choice(preferred, same_query)
            if (
                restore
                and restore.active
                and preferred in self.chosen.rows
                and self.chosen.rows[preferred]["path"] == restore.active[1]
                and self.list_active < 0
                and active_index >= 0
            ):
                self.list_active = active_index
                self.sync_view_selection(self.cached_selection(), self.list_active)
            if self.quick_page and self.quick_preview.asset:
                asset = self.quick_preview.asset
                known = cache.get(self.quick_position)
                if known and (known["id"], known["path"]) == (
                    asset["id"],
                    asset["path"],
                ):
                    if self.quick_page.query != query:
                        self.quick_neighbors.clear()
                    self.quick_page = self.current_page
                    if not self.quick_reading:
                        self.quick_preview.set_position(self.quick_position, total)
            if total or children:
                self.show_empty()
            elif smart_scope == UNAVAILABLE_SMART_SCOPE:
                self.show_empty("保存的目录不可用", "连接素材库或恢复原目录后可继续查看。")
            elif not self.summary["roots"]:
                self.show_empty(
                    "连接你的第一个素材库",
                    "拖入本机或 NAS 文件夹。",
                    True,
                )
            elif self.current_root() is None and not self.root_monitor.reachable():
                waiting = any(
                    self.root_monitor.status(source) is None
                    for source in self.summary["roots"]
                )
                self.show_empty(
                    "正在检查文件夹…" if waiting else "已保存的文件夹暂不可访问",
                    "重新连接 NAS 或磁盘后，全部素材会自动恢复显示。",
                )
            elif params["search"] or params["kind"] != "all" or tag or advanced:
                self.show_empty("没有匹配的素材", "可调整关键词或筛选条件。")
            elif mode == "favorite":
                self.show_empty("还没有收藏", "右键点击素材，即可添加到收藏。")
            elif mode in MEDIA_VIEWS:
                self.show_empty(f"没有{MEDIA_VIEWS[mode]}", "当前在线素材库中没有此类素材。")
            else:
                self.show_empty(
                    "此处还没有素材", "选择其他文件夹，或重新扫描此素材库。"
                )
            self.update_navigation()
            self.refresh_navigation_controls()
            if not self.scan_id:
                self.SetStatusText(
                    notice or (
                        "就绪" if self.summary["roots"]
                        else "连接一个本地文件夹或 NAS 共享目录开始使用"
                    )
                )
            self.poll_source_recovery()

        self.catalog_lane.submit(fetch, ready)

    def update_navigation(self):
        page = self.current_page
        if not page:
            return
        count = len(self.chosen.rows)
        text = f"{page.total:,} 项"
        if self.range_loading:
            text += " · 正在选择…"
        elif count:
            text += f" · 已选 {count:,} 项"
        self.browse_text.SetLabel(text)

    def request_rows(self, first, stop):
        if self.stopped.is_set() or not self.current_page or self.loading_catalog:
            return
        wanted = self.files.rows.wanted(first, stop)
        if wanted != self.visible_offsets:
            self.failed_offsets.clear()
        self.visible_offsets = wanted
        self.files.rows.touch(wanted)
        self.fill_viewport()

    def fill_viewport(self):
        page = self.current_page
        if (
            self.stopped.is_set()
            or self.loading_catalog
            or not page
            or self.viewport_pending
        ):
            return
        cache, service = self.files.rows, self.service
        wanted = self.visible_offsets
        if self.pending_pick:
            urgent = chunk_start(self.pending_pick[0])
            wanted = tuple(dict.fromkeys((urgent, *wanted)))[:MAX_CHUNKS]
        offset = next(
            (
                key
                for key in wanted
                if key not in cache.chunks and key not in self.failed_offsets
            ),
            None,
        )
        if offset is None:
            return
        token = object()
        self.viewport_pending = token

        def ready(items, error):
            if (
                self.stopped.is_set()
                or self.viewport_pending is not token
                or self.current_page is not page
            ):
                return
            if error:
                self.viewport_pending = None
                if isinstance(error, ServiceError) and error.status == 409:
                    if not self.loading_catalog and not self.source_watch_publishing:
                        self.load_catalog(keep=True)
                    return
                self.failed_offsets.add(offset)
                self.SetStatusText("读取素材失败：" + str(error))
                self.fill_viewport()
                return
            # 快速拖动时不提交已离开视口的过期预读。
            urgent = chunk_start(self.pending_pick[0]) if self.pending_pick else None
            if not self.loading_catalog and (
                offset in self.visible_offsets or offset == urgent
            ):
                cache.put(offset, items["files"], self.visible_offsets)
                self.sync_view_selection(self.cached_selection(), self.list_active)
                if items["files"] and self.files.IsShownOnScreen():
                    self.files.RefreshItems(offset, offset + len(items["files"]) - 1)
                self.gallery.rows_changed()
                if self.pending_pick and cache.get(self.pending_pick[0]):
                    choice, self.pending_pick = self.pending_pick, None
                    self.pick_index(*choice)
            self.viewport_pending = None
            self.fill_viewport()

        self.viewport_lane.submit(
            lambda: service.catalog_items({**page.query, "offset": offset}),
            ready,
        )

    def cached_selection(self):
        return {
            index
            for index, row in self.files.rows.indexed()
            if self.chosen.matches(row)
        }

    def sync_view_selection(self, positions, active):
        self.rebuilding = True
        try:
            self.files.choose_positions(positions, self.selected_folder)
        finally:
            self.rebuilding = False
        self.gallery.selected_folder = self.selected_folder
        self.gallery.selection(positions, active)

    def restore_choice(self, preferred, same_query):
        positions = self.cached_selection()
        active = next(
            (i for i in positions if self.files.rows.get(i)["id"] == preferred), -1
        )
        if active < 0 and preferred in self.chosen.rows:
            row = self.chosen.rows[preferred]
            if same_query:
                active = self.list_active
        else:
            if active < 0:
                active = min(positions, default=-1)
            row = self.files.rows.get(active)
        self.list_active = active
        self.sync_view_selection(positions, active)
        self.select(row)

    def index_saved_folders(self, summary):
        rules = tuple((folder.rule.source, folder.rule.folder) for folder in self.smart_folders.values()
                      if folder.rule.mode == "folder")
        if not (self.folder_pins or rules):
            self.smart_watch_paths = ()
            return {}, {}
        roots = {row["path"]: row for row in summary["roots"]}
        requested = {
            (roots[source]["id"], folder)
            for source, folder in (*self.folder_pins, *rules) if source in roots and folder
        }
        indexed = {
            (row["root"], row["folder"]): row.get("count", 0)
            for row in summary["directories"] if (row["root"], row["folder"]) in requested
        } if requested else {}
        self.smart_watch_paths = tuple(
            (source, folder) for source, folder in rules
            if source in roots and (roots[source]["id"], folder) in indexed
        )
        return roots, indexed

    def build_pin_rows(self, roots, indexed):
        rows = []
        for source, folder in self.folder_pins:
            root = roots.get(source)
            name = folder.rsplit("/", 1)[-1] if folder else source_name(source)
            if not folder and root:
                name = library_name(root)
            scope = count = None
            if root is None:
                status = "未连接"
            elif folder and (root["id"], folder) not in indexed:
                status = "未找到"
            else:
                scope = ("folder", root["id"], folder)
                count = indexed[(root["id"], folder)] if folder else root.get("count", 0)
                available = self.root_monitor.status(root)
                status = "离线" if available is False else "检查中" if available is None else ""
            label = f"{name} · {status}" if status else name
            rows.append(FolderRow(label, scope, count, glyph=2, pin=(source, folder)))
        return rows

    def rebuild_tree(self, summary):
        pin_rows = self.build_pin_rows(*self.index_saved_folders(summary))
        nav_counts = dict.fromkeys(("all", *MEDIA_VIEWS), 0)
        for root in summary["roots"]:
            if self.root_monitor.status(root) is True:
                nav_counts["all"] += root.get("count", 0)
                kinds = root.get("kind_counts", {})
                for kind in MEDIA_VIEWS:
                    nav_counts[kind] += kinds.get(kind, 0)
        # 只更新数量列，保留目录树的展开、滚动和选中位置。
        for mode, count in nav_counts.items():
            item = self.nav_items.get((mode, None, ""))
            if item and item.count != count:
                item.count = count
                self.tree.model.ValueChanged(self.tree.item(item), 1)
        roots = sort_folders(
            summary["roots"],
            self.folder_sort,
            library_name,
            lambda row: row.get("count", 0),
        )
        directories = summary["directories"]
        tags = summary["tags"]
        self.tree.set_count_limit(max(summary["total"], self.trash_count or 0))
        matches = search_folders(roots, directories, self.folder_query, self.scope)
        roots, directories = matches.roots, matches.directories
        if self.folder_query:
            note = f"{matches.count:,} 个匹配"
            if matches.count > FOLDER_SEARCH_LIMIT:
                note += f" · 显示前 {FOLDER_SEARCH_LIMIT} 项"
            self.folder_search_note.SetLabel(note)
        self.folder_search_note.Show(bool(self.folder_query))
        self.sidebar.Layout()
        key = (
            tuple(
                (
                    row["id"],
                    row["path"],
                    row["shared_tags"],
                    self.root_monitor.status(row),
                    row.get("count", 0),
                )
                for row in roots
            ),
            tuple(
                (row["root"], row["folder"], row.get("count", 0)) for row in directories
            ),
            tuple((row["tag"], row["count"]) for row in tags),
            self.folder_sort,
            self.folder_query,
            self.scope if self.folder_query else None,
            tuple((row.pin, row.scope, row.label, row.count) for row in pin_rows),
            tuple((folder.id, folder.name) for folder in self.smart_folders.values()),
            self.smart_id,
        )
        if self.tree_key == key:
            return
        if (
            self.tree_key
            and self.tree_key[1:] == key[1:]
            and tuple((*row[:2], row[-1]) for row in self.tree_key[0])
            == tuple((*row[:2], row[-1]) for row in key[0])
        ):
            for root in roots:
                item = self.root_items[root["id"]]
                item.label = self.root_label(root)
                self.tree.model.ValueChanged(self.tree.item(item), 0)
            self.tree_key = key
            return
        self.tree_key = key
        self.children = folder_children(directories)
        self.rebuilding = True
        self.tree.Freeze()
        try:
            navigation = (
                ("all", "全部素材", "library"),
                ("favorite", "我的收藏", "favorite"),
                *((mode, label, mode) for mode, label in MEDIA_VIEWS.items()),
            )
            self.nav_items = {
                (mode, None, ""): FolderRow(
                    label, (mode, None, ""), nav_counts.get(mode), TREE_GLYPHS.index(glyph)
                )
                for mode, label, glyph in navigation
            }
            self.trash_item = FolderRow("回收站", TRASH_SCOPE, self.trash_count or None, 4)
            selected = (
                self.trash_item
                if self.trash_active
                else self.nav_items.get(self.scope, self.nav_items[("all", None, "")])
            )
            self.root_items.clear()
            self.directory_items.clear()
            folders = FolderRow("已保存的文件夹")
            rows = [*self.nav_items.values(), self.trash_item]
            self.pin_rows = {row.pin: row for row in pin_rows}
            self.pin_group = FolderRow("快速访问", children=pin_rows) if pin_rows else None
            if self.pin_group:
                for row in pin_rows:
                    row.parent = self.pin_group
                rows.append(self.pin_group)
            smart_group = FolderRow("智能文件夹") if self.smart_folders else None
            smart_row = None
            if smart_group:
                rows.append(smart_group)
                for folder in self.smart_folders.values():
                    row = FolderRow(folder.name, ("smart", None, folder.id), glyph=5, parent=smart_group)
                    smart_group.children.append(row)
                    if self.smart_id == folder.id:
                        smart_row = row
            rows.append(folders)
            for root in roots:
                identifier = root["id"]
                item = FolderRow(
                    self.root_label(root),
                    ("folder", identifier, ""),
                    root.get("count", 0),
                    2,
                    parent=folders,
                    children=None if self.children[(identifier, "")] else [],
                )
                folders.children.append(item)
                self.root_items[identifier] = item
                self.directory_items[(identifier, "")] = item
            group = None
            if tags:
                group = FolderRow("标签")
                rows.append(group)
                for tag in tags:
                    name = tag["tag"]
                    scope = ("tag", None, name)
                    item = FolderRow(name, scope, tag["count"], 3, parent=group)
                    group.children.append(item)
                    self.nav_items[scope] = item
                    if not self.trash_active and self.scope == scope:
                        selected = item
            self.tree.set_rows(rows)
            if self.pin_group and self.pin_group_open:
                self.tree.Expand(self.tree.item(self.pin_group))
            if smart_group:
                self.tree.Expand(self.tree.item(smart_group))
            if roots:
                self.tree.Expand(self.tree.item(folders))
            _, root, folder = self.scope
            expanded = set(self.expanded_folders) | matches.expanded
            if root is not None and folder:
                parts = folder.split("/")
                expanded.update((root, "/".join(parts[:i])) for i in range(len(parts)))
            for identity in sorted(
                expanded, key=lambda value: (bool(value[1]), value[1].count("/"), value)
            ):
                item = self.directory_items.get(identity)
                if item and self.tree.model.children_of(item):
                    self.tree.Expand(self.tree.item(item))
            if root is not None and not self.trash_active:
                selected = self.directory_items.get(
                    (root, folder), self.root_items.get(root, selected)
                )
            if group:
                self.tree.Expand(self.tree.item(group))
            if smart_row and not self.trash_active:
                selected = smart_row
            self.tree.Select(self.tree.item(selected))
            self.tree.fit_columns()
        finally:
            self.tree.Thaw()
            self.rebuilding = False

    def expand(self, event):
        row = self.tree.model.row(event.GetItem())
        if row is not None and row is self.pin_group and not self.rebuilding:
            self.pin_group_open = True
            self.schedule_workspace()
        payload = row.scope if row else None
        if not payload or payload[0] != "folder":
            return
        _, identifier, folder = payload
        if not self.rebuilding:
            if not self.folder_query:
                self.expanded_folders.add((identifier, folder))
                self.schedule_workspace()

    def collapse(self, event):
        row = self.tree.model.row(event.GetItem())
        if row is not None and row is self.pin_group and not self.rebuilding:
            self.pin_group_open = False
            self.schedule_workspace()
        payload = row.scope if row else None
        if (
            not self.rebuilding
            and not self.folder_query
            and payload
            and payload[0] == "folder"
        ):
            self.expanded_folders.discard(payload[1:])
            self.schedule_workspace()

    def populate_folders(self, parent):
        _, identifier, folder = parent.scope
        children = []
        for name, path, count in sort_folders(
            self.children[(identifier, folder)],
            self.folder_sort,
            lambda row: row[0],
            lambda row: row[2],
        ):
            node = FolderRow(
                name,
                ("folder", identifier, path),
                count,
                2,
                parent=parent,
                children=None if self.children.get((identifier, path)) else [],
            )
            self.directory_items[(identifier, path)] = node
            children.append(node)
        return children

    def choose_scope(self, event):
        self.activate_navigation(self.tree.model.row(event.GetItem()))

    def activate_navigation(self, row):
        if self.rebuilding or self.stopped.is_set():
            return
        if not row:
            return
        scope = row.scope
        if row.pin is not None and not scope:
            connected = any(root["path"] == row.pin[0] for root in self.summary["roots"])
            self.SetStatusText("索引中已找不到这个固定目录。" if connected else "连接原素材库后可打开固定目录。")
            return
        if not scope:
            item = self.tree.item(row)
            if self.tree.IsExpanded(item):
                self.tree.Collapse(item)
            elif row.children:
                self.tree.Expand(item)
            return
        if scope == TRASH_SCOPE:
            self.enter_trash()
            return
        if scope[0] == "smart":
            wx.CallAfter(self.open_smart_folder, scope[2])
            return
        if self.trash_active:
            self.leave_trash(restore=scope == self.scope and self.smart_id is None)
        left_smart = self.leave_smart_folder()
        if scope != self.scope or left_smart:
            self.scope = scope
            if scope[0] in MEDIA_VIEWS:
                self.kind.SetSelection(0)
                self.asset_filters = AssetFilters()
            if scope[0] == "folder" or left_smart:
                self.search.ChangeValue("")
                self.search.ShowCancelButton(False)
            self.total_visible = None
            self.update_library_chrome()
            self.filter_changed()

    def root_label(self, root):
        available = self.root_monitor.status(root)
        label = library_name(root)
        if available is None:
            label += " · 检查中"
        elif not available:
            label += " · 离线"
        elif root["shared_tags"]:
            label += " · 共享"
        return label

    def show_folder_sort(self, event):
        menu = wx.Menu()
        try:
            for mode, label in FOLDER_SORTS.items():
                item = menu.AppendRadioItem(wx.ID_ANY, label)
                if self.folder_sort == mode:
                    item.Check(True)
                menu.Bind(
                    wx.EVT_MENU,
                    lambda event, choice=mode: self.set_folder_sort(choice),
                    item,
                )
            self.folder_sort_button.PopupMenu(menu)
        finally:
            menu.Destroy()

    def set_folder_sort(self, mode):
        if mode in FOLDER_SORTS and self.folder_sort != mode:
            self.folder_sort = mode
            self.folder_sort_button.SetToolTip("文件夹排序 · " + FOLDER_SORTS[mode])
            if self.summary:
                self.rebuild_tree(self.summary)
                if self.scope[0] == "folder" and not self.trash_active:
                    self.load_catalog(keep=True)
            self.schedule_workspace()

    def indexed_root(self, identifier):
        return (
            next(
                (row for row in self.summary["roots"] if row["id"] == identifier),
                None,
            )
            if self.summary
            else None
        )

    def current_root(self):
        return self.indexed_root(self.scope[1])

    def update_library_chrome(self):
        mode, _, folder = self.scope
        root = self.current_root()
        status = self.root_monitor.status(root) if root else None
        if root and root["path"] != self.last_library:
            self.last_library = root["path"]
            self.schedule_workspace()
        title = (
            {"favorite": "我的收藏", "tag": folder, **MEDIA_VIEWS}.get(mode, "全部素材")
            if not root
            else folder.rsplit("/", 1)[-1]
            if folder
            else library_name(root)
        )
        if smart := self.smart_folders.get(self.smart_id):
            title = smart.name
        self.catalog_title = title
        self.heading.SetLabel(title)
        self.heading.SetToolTip(
            root["path"] + (" / " + folder if folder else "") if root else title
        )
        notes = []
        if self.scope == UNAVAILABLE_SMART_SCOPE:
            notes.append("原目录不可用")
        elif root and status is not True:
            notes.append(
                "离线 · 本地索引" if status is False else "正在检查 · 本地索引"
            )
        elif root and folder:
            notes.append(library_name(root))
        elif root and root["shared_tags"]:
            notes.append("共享素材库")
        if self.total_visible is not None:
            notes.append(f"{self.total_visible:,} 项")
        if self.asset_filters:
            notes.append("已筛选")
        filter_label = "高级筛选（已应用）" if self.asset_filters else "高级筛选"
        self.filter_button.SetName(filter_label)
        self.filter_button.SetToolTip(filter_label)
        self.scope_meta.SetLabel("  ·  ".join(notes) or "正在读取…")
        roots = self.summary["roots"] if self.summary else []
        counts = [f"已连接 {len(self.root_monitor.reachable())}"]
        for state, label in ((False, "离线"), (None, "检查中")):
            count = sum(self.root_monitor.status(row) is state for row in roots)
            if count:
                counts.append(f"{label} {count}")
        self.library_counts.SetLabel(
            "  ·  ".join(counts) if roots else "尚未连接文件夹"
        )
        self.include_children.Show(root is not None)
        self.retry_library.Show(status is False and not self.trash_active)
        idle = not self.connection_busy()
        self.retry_library.Enable(idle)
        self.library_tabs.refresh()
        self.listing.Layout()
        self.command_items["rescan"][0].Enable(
            not self.trash_active and bool(root) and status is True and idle
        )
        self.command_items["disconnect"][0].Enable(
            not self.trash_active and bool(root) and idle
        )
        self.command_items["view"][0].Enable(
            not self.trash_active and self.service is not None
        )
        self.refresh_navigation_controls()

    def selection_commands(self):
        count = len(self.chosen.rows)
        ready = count > 0 and not (
            self.trash_active or self.loading_catalog or self.range_loading
        )
        writable = ready and self.selection_writable()
        self.tag_editor.present(list(self.chosen.rows.values()), writable, ready)
        ratings = {row.get("rating", 0) for row in self.chosen.rows.values()}
        score = next(iter(ratings), 0)
        label = "评分混合" if len(ratings) > 1 else f"评分  {'★' * score}{'☆' * (5 - score)}" if score else "未评分"
        self.rating_button.SetLabel(label)
        self.rating_button.SetName("设置评分，" + label)
        self.rating_button.Show(count > 0)
        self.rating_button.Enable(writable and not self.rating_pending and count <= 5000)
        self.command_items["rating"][0].Enable(self.rating_button.IsEnabled())
        assets = self.chosen.rows.values()
        if self.organize_button.Show(not self.trash_active and any(row["kind"] in ("image", "video") for row in assets)):
            self.properties.Layout()
        self.organize_button.Enable(self.organizer.enabled(ready, assets))
        self.command_items["organize"][0].Enable(self.organize_button.IsEnabled())
        for key in ("quick", "open", "locate", "reveal", "tags", "favorite", "copy", "recycle"):
            self.command_items[key][0].Enable(
                ready
                and (
                    key in {"tags", "copy", "recycle"}
                    or (count == 1 and self.selected is not None)
                )
                and (writable or key in {"quick", "locate", "copy", "favorite", "tags"})
                and (key != "quick" or self.list_active >= 0)
            )
        self.command_items["rename"][0].Enable(self.can_rename_selected())

    def can_rename_selected(self):
        row = self.selected
        return (
            self.service is not None and row is not None
            and len(self.chosen.rows) == 1 and self.chosen.matches(row)
            and not (
                self.trash_active or self.loading_catalog or self.range_loading
                or self.scan_pending or self.scan_id
            )
            and self.selection_writable()
            and not self.tag_editor.has_pending_write((row["id"], row["path"]))
        )

    def selection_writable(self):
        online = {identifier for identifier, _ in self.root_monitor.reachable()}
        return bool(self.chosen.rows) and all(
            row["root"] in online for row in self.chosen.rows.values()
        )

    def list_click(self, event):
        index = self.files.HitTest(event.GetPosition())[0]
        self.list_mouse = -1
        self.list_drag_rows = ()
        if (folder := self.files.folder_at(index)) and (event.ShiftDown() or event.CmdDown()):
            self.files.SetFocus()
            self.files.Focus(index)
            self.select_folder_card(folder)
        elif index >= 0 and (event.ShiftDown() or event.CmdDown()):
            self.files.SetFocus()
            self.files.Focus(index)
            self.pick_index(self.files.asset_index(index), event.ShiftDown(), event.CmdDown())
        else:
            self.list_mouse = index
            row = self.files.rows.get(self.files.asset_index(index))
            if row and len(self.chosen.rows) > 1 and self.chosen.matches(row):
                self.list_drag_rows = tuple(self.chosen.rows.values())
            event.Skip()

    def list_release(self, event):
        index = self.files.HitTest(event.GetPosition())[0]
        if (
            index >= 0
            and index == self.list_mouse
            and not (event.ShiftDown() or event.CmdDown())
        ):
            if folder := self.files.folder_at(index):
                self.select_folder_card(folder)
            else:
                self.pick_index(self.files.asset_index(index))
        self.list_mouse = -1
        self.list_drag_rows = ()
        event.Skip()

    def file_selected(self, event):
        if (
            self.rebuilding
            or self.view_grid
            or self.loading_catalog
            or self.stopped.is_set()
        ):
            return
        if event.GetEventType() == wx.EVT_LIST_ITEM_SELECTED.typeId:
            self.list_active = self.files.asset_index(event.GetIndex())
        if not self.list_selection_waiting:
            self.list_selection_waiting = True
            wx.CallAfter(self.sync_list_selection)

    def sync_list_selection(self):
        self.list_selection_waiting = False
        if self.stopped.is_set() or self.view_grid or self.loading_catalog:
            return
        positions = self.files.positions()
        folder = self.files.folder_at(self.files.GetFirstSelected())
        if folder and self.list_active not in positions:
            self.select_folder_card(folder)
            return
        active = (
            self.list_active
            if self.list_active in positions
            else min(positions, default=-1)
        )
        if active >= 0 and not self.files.rows.get(active):
            self.pick_index(active)
        else:
            self.gallery_select(positions, active)

    def gallery_select(self, positions, active):
        if self.loading_catalog:
            return
        self.cancel_range()
        self.pending_pick = None
        self.chosen.replace(
            row for index in sorted(positions) if (row := self.files.rows.get(index))
        )
        self.chosen.anchor = active if self.current_page and active >= 0 else None
        self.render_selection(active)

    def render_selection(self, preferred):
        self.selected_folder = None
        positions = self.cached_selection()
        active = preferred if preferred in positions else min(positions, default=-1)
        self.list_active = active
        self.sync_view_selection(positions, active)
        self.select(self.files.rows.get(active))
        self.update_navigation()

    def cancel_range(self):
        self.range_cycle += 1
        self.range_loading = False

    def pick_index(self, index, extend=False, toggle=False):
        page = self.current_page
        if self.loading_catalog or not page:
            return
        self.cancel_range()
        self.pending_pick = None
        if not 0 <= index < len(self.files.rows):
            if not extend and not toggle:
                self.gallery_select(set(), -1)
            return
        row = self.files.rows.get(index)
        if row is None:
            self.pending_pick = (index, extend, toggle)
            self.failed_offsets.discard(chunk_start(index))
            self.fill_viewport()
            return
        if extend:
            if self.chosen.anchor is None:
                self.chosen.anchor = index
            start, end = sorted((self.chosen.anchor, index))
            self.choose_range(start, end, index, toggle)
        else:
            accepted = self.chosen.toggle(row) if toggle else self.chosen.replace([row])
            if not accepted:
                self.SetStatusText("最多选择 5,000 个素材。")
            self.chosen.anchor = index
            self.render_selection(index)

    def select_all(self):
        if self.current_page and not self.loading_catalog and self.current_page.total:
            self.cancel_range()
            self.pending_pick = None
            self.choose_range(
                0, self.current_page.total - 1, max(0, self.list_active), False
            )

    def choose_range(self, start, end, active, additive):
        page = self.current_page
        if end - start + 1 > SELECTION_LIMIT:
            self.SetStatusText("最多选择 5,000 个素材，请缩小范围。")
            self.update_navigation()
            return
        if (cached := self.files.rows.copied_span(start, end)) is not None:
            self.commit_selection(cached, active, additive)
            return
        service = self.service
        self.load_selection(
            lambda cancelled: page.read_span(service, start, end, cancelled),
            active,
            additive,
        )

    def select_rectangle(self, indices, additive):
        page = self.current_page
        if self.loading_catalog or self.trash_active or not page:
            return
        self.cancel_range()
        self.pending_pick = None
        if indices is None:
            self.SetStatusText("最多选择 5,000 个素材，请缩小范围。")
            self.update_navigation()
            self.selection_commands()
            return
        if not indices and additive:
            self.update_navigation()
            self.selection_commands()
            return
        active = indices[-1] if indices else -1
        cached = {i: row for i in indices if (row := self.files.rows.get(i))}
        if len(cached) == len(indices):
            self.commit_selection(cached.values(), active, additive, move_anchor=True)
            return
        service = self.service
        self.load_selection(
            lambda cancelled: page.read_indices(service, indices, cached, cancelled),
            active,
            additive,
            move_anchor=True,
        )

    def commit_selection(self, rows, active, additive, move_anchor=False):
        if not self.chosen.replace(rows, additive):
            self.SetStatusText("最多选择 5,000 个素材，请缩小范围。")
        elif move_anchor:
            self.chosen.anchor = active if active >= 0 else None
        self.render_selection(active)

    def load_selection(self, read, active, additive, move_anchor=False):
        cycle = self.range_cycle
        self.range_loading = True
        self.update_navigation()
        self.selection_commands()

        def cancelled():
            return self.stopped.is_set() or self.range_cycle != cycle

        def ready(rows, error):
            if cancelled():
                return
            self.range_loading = False
            if error:
                self.SetStatusText("选择未更新：" + str(error))
                self.update_navigation()
                self.selection_commands()
            else:
                self.commit_selection(rows, active, additive, move_anchor)

        self.range_lane.submit(lambda: read(cancelled), ready)

    def select(self, row):
        self.selected = row
        folder = self.selected_folder
        self.selection_commands()
        count = len(self.chosen.rows)
        self.name.SetLabel(
            f"已选择 {count:,} 项"
            if count > 1 or (count and not row)
            else row["name"]
            if row
            else folder.name
            if folder
            else "未选择素材"
        )
        self.file_meta.SetLabel(
            "  ·  ".join(
                filter(None, (row["ext"].lstrip(".").upper(), file_size(row["size"])))
            )
            if row and count == 1
            else f"文件夹 · {folder.count:,} 项"
            if folder
            else ""
        )
        self.detail.SetLabel(
            "已保留当前选择"
            if count and not row
            else "可批量添加标签或拖出原文件"
            if count > 1
            else row["tags"] or "无标签"
            if row
            else folder.folder
            if folder
            else ""
        )
        if row:
            self.detail.SetToolTip(row["tags"] or "无标签")
            self.name.SetToolTip(row["path"])
        else:
            self.detail.UnsetToolTip()
            self.name.UnsetToolTip()
        if not row:
            self.picture.set_icon("folder" if folder else "image")
            self.picture.set_hint("文件夹" if folder else "选择一个素材")
        self.update_file_details()
        self.refresh_information()
        key = (row["id"], row["modified"], row["size"]) if row else None
        playable = row and count == 1 and row["kind"] in {"audio", "video"}
        loan_matches = self.quick_loan is not None and self.quick_loan.matches(row)
        if key == self.selected_key:
            if playable and self.inline.row is None and not loan_matches:
                self.inline.show(row, autoplay=False)
            elif self.inline.row and not playable:
                self.inline.clear()
            return
        if self.inline.row:
            self.inline.clear()
        self.selected_key = key
        self.preview_cycle += 1
        cycle = self.preview_cycle
        self.preview_image = None
        self.picture.SetBitmap(wx.NullBitmap)
        self.picture.set_icon(
            row["kind"] if row and row["kind"] in {"audio", "video"} else "folder" if folder else "image"
        )
        self.picture.set_hint(
            "点播放试听"
            if row and row["kind"] == "audio"
            else "正在加载预览…"
            if row
            else "文件夹"
            if folder
            else "选择一个素材"
        )
        if playable and loan_matches:
            self.picture.set_hint("正在快速预览")
        elif playable:
            self.inline.show(row, autoplay=False)
        service = self.service
        if service is None:
            return

        def fetch():
            service.post(
                "preview-focus",
                client=service.preview_client,
                ids=[row["id"]] if row else [],
            )
            if not row or row["kind"] not in ("image", "video", "document", "font"):
                return None
            for attempt in range(4):
                if cycle != self.preview_cycle or self.stopped.is_set():
                    return None
                try:
                    return service.poster(row["id"])
                except ServiceError as error:
                    if error.status not in (202, 429) or attempt == 3:
                        raise
                    self.stopped.wait(0.15)

        def ready(data, error):
            if self.stopped.is_set() or cycle != self.preview_cycle:
                return
            if data:
                self.preview_image = wx.Image(io.BytesIO(data), wx.BITMAP_TYPE_ANY)
                if self.preview_image.IsOk():
                    self.render_poster(animate=True)
                    return
            if self.inline.row is None:
                self.picture.set_hint("可打开原文件" if row else "选择一个素材")

        self.preview_lane.submit(fetch, ready)

    def resize_poster(self, event):
        event.Skip()
        self.render_poster()

    def render_poster(self, animate=False):
        if self.picture.IsShown():
            self.fit_poster(self.picture, animate)

    def fit_poster(self, target, animate=False):
        target.fit_image(self.preview_image, animate)

    def row_menu(self, event):
        self.show_native_row_menu(event.GetIndex())

    def show_native_row_menu(self, index):
        if folder := self.files.folder_at(index):
            self.folder_card_context(folder, self.files, wx.DefaultPosition)
        else:
            self.show_row_menu(self.files.asset_index(index))

    def keyboard_menu(self, event):
        # 鼠标右键由列表行事件处理；菜单键或 Shift+F10 使用当前行。
        if event.GetPosition() == wx.DefaultPosition:
            self.show_native_row_menu(self.files.GetFirstSelected())
        else:
            event.Skip()

    def show_row_menu(self, index, parent=None, position=wx.DefaultPosition):
        row = self.files.rows.get(index)
        if self.loading_catalog or not row:
            return
        if self.chosen.matches(row):
            self.render_selection(index)
        else:
            self.gallery_select({index}, index)
        menu = self.make_row_menu()
        try:
            (parent or self).PopupMenu(menu, position)
        finally:
            menu.Destroy()

    def make_row_menu(self):
        menu = wx.Menu()
        multiple = len(self.chosen.rows) > 1
        keys = (
            ("tags", "rating", "organize", "copy", "recycle")
            if multiple
            else ("quick", "open", "locate", "reveal", "rename", "tags", "rating", "organize", "favorite", "copy", "recycle")
        )
        for key in keys:
            label = self.commands[key][0]
            if multiple and key in {"tags", "copy"}:
                label = "批量添加标签…" if key == "tags" else "复制所选文件路径"
            if key == "favorite":
                label = "取消收藏" if self.selected["favorite"] else "添加到收藏"
            entry = menu.Append(self.command_ids[key], label)
            entry.Enable(self.command_items[key][0].IsEnabled())
        return menu

    def locate_selected(self, event=None):
        if (
            self.loading_catalog or self.trash_active or not self.selected
            or len(self.chosen.rows) != 1
        ):
            return
        identity = (self.selected["id"], self.selected["path"])
        origin = self.capture_route()
        service = self.service

        def ready(location, error):
            if (
                self.stopped.is_set()
                or self.trash_active
                or self.capture_route().route != origin.route
                or not self.selected
                or (self.selected["id"], self.selected["path"]) != identity
            ):
                return
            if error or not location:
                self.SetStatusText("无法定位素材：" + (str(error) if error else "请刷新后再试。"))
                return
            self.remember_route()
            position = location["position"]
            destination = BrowseState(
                mode="folder",
                source=location["source"],
                folder=location["folder"],
                sort=origin.sort,
                grid=origin.grid,
                top=position,
                top_path=identity[1],
                selected=(identity,),
                active=identity,
                active_index=position,
                revision=location["revision"],
            )
            self.history.visit(destination)
            self.restore_route(destination)

        self.actions.submit(lambda: service.asset_location(*identity, origin.sort), ready)

    def list_key(self, event):
        key = event.GetKeyCode()
        if event.CmdDown() and key == ord("A") and self.files.rows:
            self.select_all()
        elif key == wx.WXK_ESCAPE:
            self.gallery_select(set(), -1)
        elif key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER) and self.selected_folder:
            self.open_folder_card(self.selected_folder)
        elif (
            event.ShiftDown()
            and self.files.rows
            and key in (wx.WXK_UP, wx.WXK_DOWN, wx.WXK_HOME, wx.WXK_END)
        ):
            last = len(self.files.rows) - 1
            target = {
                wx.WXK_UP: self.list_active - 1,
                wx.WXK_DOWN: self.list_active + 1,
                wx.WXK_HOME: 0,
                wx.WXK_END: last,
            }[key]
            index = min(last, max(0, target))
            self.pick_index(index, True, event.CmdDown())
            self.files.EnsureVisible(self.files.native_index(index))
        elif key == wx.WXK_SPACE and self.selected:
            self.show_selected_preview()
        else:
            event.Skip()

    def open(self, event=None):
        self.file_action("open")

    def activate_row(self, event):
        if folder := self.files.folder_at(event.GetIndex()):
            self.open_folder_card(folder)
        else:
            self.open_index(self.files.asset_index(event.GetIndex()))

    def open_index(self, index):
        if self.loading_catalog:
            return
        row = self.files.rows.get(index)
        if row:
            if self.chosen.matches(row):
                self.render_selection(index)
            else:
                self.gallery_select({index}, index)
        elif index != self.list_active or not self.selected:
            return
        self.show_selected_preview()

    def show_selected_preview(self, event=None):
        if (
            self.trash_active
            or self.loading_catalog
            or not self.selected
            or self.list_active < 0
            or not self.current_page
        ):
            return
        self.gallery.hover.clear()
        if self.quick_preview is None:
            self.quick_preview = QuickPreview(
                self,
                self.move_quick_preview,
                lambda row: self.perform(
                    "open", id=row["id"], expected_paths=asset_paths([row])
                ),
                self.playback_lane,
                lambda: self.service,
                on_hide=self.reset_quick_preview,
                readable=self.playback_readable,
                borrow=self.borrow_inline_playback,
                return_playback=self.return_inline_playback,
            )

            def resized(event):
                event.Skip()
                if (
                    self.quick_preview.IsShown()
                    and self.quick_preview.picture.IsShown()
                ):
                    self.quick_preview.picture.fit_image(self.quick_image)

            self.quick_preview.picture.Bind(wx.EVT_SIZE, resized)
        self.quick_page = self.current_page
        self.quick_neighbors.clear()
        self.show_quick_asset(
            self.selected,
            self.list_active,
            image=self.preview_image,
        )
        self.quick_preview.Raise()

    def new_inline_playback(self, view):
        return Playback(view, self.playback_lane, lambda: self.service, readable=self.playback_readable)

    def borrow_inline_playback(self, row, view):
        playback = self.inline
        if not MAC and not hasattr(playback.player, "attach"):
            playback.stop_and_arm()
            return None
        if not playback.matches(row) or playback.armed:
            playback.set_playing(False)
            return None
        old_view = playback.view
        if not playback.move_to(view):
            playback.stop_and_arm()
            return None
        self.quick_loan = playback
        self.inline = self.new_inline_playback(old_view)
        self.picture.set_hint("正在快速预览")
        return playback

    def return_inline_playback(self, playback, resume):
        self.quick_loan = None
        if (
            not self.stopped.is_set()
            and not self.trash_active
            and self.selected_key is not None
            and len(self.chosen.rows) == 1
            and playback.matches(self.selected)
        ):
            self.inline.clear()
            if playback.move_to(self.inline.view):
                self.inline = playback
                playback.set_playing(resume)
                return
            self.inline.show(self.selected, autoplay=False)
        playback.clear()

    def reset_quick_preview(self):
        self.quick_cycle += 1
        self.quick_page = self.quick_image = None
        self.quick_position = -1
        self.quick_reading = False
        self.quick_neighbors.clear()
        if self.service:
            self.service.quick_focus([])

    def show_quick_asset(self, row, position, image=None):
        panel, service = self.quick_preview, self.service
        self.quick_cycle += 1
        cycle = self.quick_cycle
        self.quick_position, self.quick_image = position, image
        self.quick_reading = False
        panel.picture.SetBitmap(wx.NullBitmap)
        panel.picture.set_hint("正在加载预览…")
        panel.show_file(row, position, self.quick_page.total)
        service.quick_focus([row["id"]])
        if panel.playback.ready and panel.video_surface.IsShown():
            return
        if image and image.IsOk():
            panel.picture.fit_image(image, animate=True)
            return
        if row["kind"] not in ("image", "video", "document", "font"):
            if not panel.playback.row:
                panel.picture.set_hint("可打开原文件")
            return

        def fetch():
            for attempt in range(4):
                if self.stopped.is_set() or self.quick_cycle != cycle:
                    return None
                try:
                    return service.poster(row["id"], service.quick_client)
                except ServiceError as error:
                    if error.status not in (202, 429) or attempt == 3:
                        raise
                    self.stopped.wait(0.15)

        def ready(data, error):
            if (
                self.stopped.is_set()
                or self.quick_cycle != cycle
                or not panel.IsShown()
            ):
                return
            if data:
                self.quick_image = wx.Image(io.BytesIO(data), wx.BITMAP_TYPE_ANY)
                panel.picture.fit_image(self.quick_image, animate=True)
            elif not panel.playback.row:
                panel.picture.set_hint("可打开原文件")

        self.quick_poster_lane.submit(fetch, ready)

    def activate_inline(self):
        self.gallery.hover.clear()
        if self.quick_preview and self.quick_preview.IsShown():
            self.quick_preview.Close()

    def move_quick_preview(self, step, retry=True):
        original, page = self.quick_page, self.current_page
        position = self.quick_position + step
        if not original or not page or self.quick_reading:
            return
        asset = self.quick_preview.asset
        identity = (asset["id"], asset["path"])
        needs_anchor = original.query != page.query
        if needs_anchor:
            # 索引刷新后先核对当前素材还在同一位置，避免沿新的排序翻到错误素材。
            anchor = self.files.rows.get(self.quick_position)
            if anchor:
                if (anchor["id"], anchor["path"]) != identity:
                    self.quick_preview.waiting("请重开预览")
                    return
                self.quick_page = page
                self.quick_neighbors.clear()
                needs_anchor = False
        if not 0 <= position < page.total:
            self.quick_preview.set_position(self.quick_position, page.total)
            return
        if not needs_anchor:
            if row := self.files.rows.get(position):
                self.show_quick_asset(row, position)
                return
            if position in self.quick_neighbors:
                self.show_quick_asset(self.quick_neighbors[position], position)
                return
        self.quick_reading = True
        self.quick_preview.waiting("读取中…")
        cycle, service = self.quick_cycle, self.service
        start = max(0, position - 8)
        end = min(page.total - 1, position + 8)

        def ready(rows, error):
            if self.stopped.is_set() or cycle != self.quick_cycle:
                return
            self.quick_reading = False
            if retry and self.current_page and self.current_page.query != page.query:
                self.move_quick_preview(step, retry=False)
                return
            window = dict(enumerate(rows or (), start))
            anchor = window.get(self.quick_position)
            if (
                not error
                and position in window
                and (
                    not needs_anchor
                    or (anchor and (anchor["id"], anchor["path"]) == identity)
                )
                and self.current_page.query == page.query
            ):
                self.quick_page, self.quick_neighbors = page, window
                self.show_quick_asset(self.quick_neighbors[position], position)
            elif (
                (error and isinstance(error, ServiceError) and error.status == 409)
                or needs_anchor
                or self.current_page.query != page.query
            ):
                self.quick_preview.waiting("请重开预览")
            else:
                self.quick_preview.set_position(self.quick_position, page.total)
                self.quick_preview.position.SetToolTip(
                    str(error) if error else "没有找到该素材"
                )

        self.quick_lane.submit(lambda: page.read_span(service, start, end), ready)

    def file_action(self, action):
        if self.selected and len(self.chosen.rows) == 1 and self.selection_writable():
            row = self.selected
            self.perform(action, id=row["id"], expected_paths=asset_paths([row]))

    def copy_path(self, event=None):
        if self.chosen.rows and wx.TheClipboard.Open():
            try:
                paths = [row["path"] for row in self.chosen.rows.values()]
                wx.TheClipboard.SetData(wx.TextDataObject("\n".join(paths)))
            finally:
                wx.TheClipboard.Close()

    def drag_file(self, event):
        index = self.files.asset_index(event.GetIndex())
        initial, self.list_drag_rows = self.list_drag_rows, ()
        self.list_mouse = -1
        row = self.files.rows.get(index)
        if row and any(item["id"] == row["id"] and item["path"] == row["path"] for item in initial):
            self.chosen.replace(initial)
            self.render_selection(index)
        self.drag_index(index, self.files)

    def drag_index(self, index, parent):
        row = self.files.rows.get(index)
        if self.loading_catalog or self.range_loading or self.trash_active or not row:
            return
        rows = self.chosen.rows.values() if self.chosen.matches(row) else (row,)
        online = {identifier for identifier, _ in self.root_monitor.reachable()}
        if any(item["root"] not in online for item in rows):
            self.SetStatusText("部分素材所在目录离线，请连接后再拖出。")
            return
        payload = wx.FileDataObject()
        for item in rows:
            payload.AddFile(item["path"])
        source = wx.DropSource(parent)
        source.SetData(payload)
        self.dragging_originals = True
        try:
            return source.DoDragDrop(wx.Drag_CopyOnly)
        finally:
            self.dragging_originals = False

    def edit_tags(self, event=None):
        if not self.tag_editor.input.IsEnabled():
            return
        self.tag_editor.focus()

    def edit_rating(self, event=None):
        if not self.rating_button.IsEnabled() or self.service is None:
            return
        rows = list(self.chosen.rows.values())
        scores = {row.get("rating", 0) for row in rows}
        choices = ["清除评分", *(f"{'★' * score}  {score} 星" for score in range(1, 6))]
        with wx.SingleChoiceDialog(self, f"设置 {len(rows):,} 项素材的评分", "素材评分", choices) as dialog:
            if len(scores) == 1:
                dialog.SetSelection(next(iter(scores)))
            if dialog.ShowModal() != wx.ID_OK:
                return
            rating = dialog.GetSelection()
        if self.stopped.is_set() or rating < 0:
            return
        service = self.service
        paths = {str(row["id"]): row["path"] for row in rows}
        self.rating_pending = True
        self.selection_commands()

        def done(result, error):
            if self.stopped.is_set():
                return
            self.rating_pending = False
            if error:
                self.SetStatusText(str(error))
            else:
                saved = result["ratings"]
                self.update_asset_values([row for row in rows if str(row["id"]) in saved], "rating", saved)
                self.load_catalog(keep=True)
                if result["errors"]:
                    self.SetStatusText(f"已处理 {len(saved):,} 项。{result['errors'][0]['error']}")
                else:
                    self.SetStatusText(f"已保存 {len(saved):,} 项评分")
            self.selection_commands()

        self.actions.submit(lambda: service.post("rating", ids=list(paths), rating=rating, expected_paths=paths), done)

    def update_asset_values(self, targets, field, values):
        updates = {
            row["id"]: (row["path"], values.get(str(row["id"]), values.get(row["id"])))
            for row in targets
        }
        for row in (
            *self.chosen.rows.values(),
            *(row for _, row in self.files.rows.indexed()),
        ):
            if row["id"] in updates:
                path, value = updates[row["id"]]
                if row["path"] == path:
                    row[field] = value
        self.files.Refresh()
        self.gallery.fitted_text.clear()
        self.gallery.Refresh()
        self.select(self.selected)

    def tags_saved(self, targets, actual):
        values = {str(targets[0]["id"]): actual} if isinstance(actual, str) else actual
        self.update_asset_values(targets, "tags", values)
        self.load_catalog(keep=True)

    def favorite_saved(self, row, value):
        self.update_asset_values([row], "favorite", {str(row["id"]): int(value)})
        self.load_catalog(keep=True)

    def add_tags(self, identifiers, text, expected_paths=None):
        tags = [
            value.strip()
            for value in text.replace("，", ",").split(",")
            if value.strip()
        ]
        if tags and identifiers:
            self.perform(
                "tags", ids=identifiers, tags=tags, expected_paths=expected_paths
            )

    def favorite(self, event=None):
        self.tag_editor.favorite()

    def show_trash(self, event=None):
        if not self.service:
            return
        if self.trash_item and not self.trash_active:
            self.tree.Select(self.tree.item(self.trash_item))
        self.enter_trash()

    def update_trash_count(self, count):
        if count is not None and count != self.trash_count:
            self.trash_count = count
            self.tree.set_count_limit(max(count, (self.summary or {}).get("total", 0)))
            if self.trash_item:
                self.trash_item.count = count or None
                self.tree.model.ValueChanged(self.tree.item(self.trash_item), 1)

    def enter_trash(self):
        if self.trash_active or not self.service:
            return
        self.remember_route()
        self.browse_before_trash = self.browse_top()
        self.browse_search = self.search.GetValue()
        self.stop_search_delay()
        self.trash_active = True
        self.refresh_information()
        self.inline.stop_and_arm()
        self.gallery.hover.clear()
        if self.quick_preview and self.quick_preview.IsShown():
            self.quick_preview.Close()
        self.search.ChangeValue("")
        self.search.ShowCancelButton(False)
        self.search.SetDescriptiveText("搜索回收站名称或原位置")
        self.browse_area.Hide()
        self.trash.Show()
        self.work_area.Layout()
        self.apply_pane_widths()
        self.trash.filter("")
        self.trash.refresh_items()
        self.update_library_chrome()
        self.selection_commands()
        self.refresh_information()

    def leave_trash(self, restore=True):
        if not self.trash_active:
            return
        self.stop_search_delay()
        self.trash_active = False
        self.trash.deactivate()
        self.trash.Hide()
        self.browse_area.Show()
        self.search.SetDescriptiveText("搜索名称、路径或标签")
        self.search.ChangeValue(self.browse_search)
        self.search.ShowCancelButton(bool(self.browse_search))
        self.work_area.Layout()
        self.apply_pane_widths()
        if restore and self.files.rows:
            if (
                self.current_page
                and self.current_page.query["search"] != self.browse_search
            ):
                self.filter_changed()
            else:
                (self.gallery if self.view_grid else self.files).scroll_to(
                    self.browse_before_trash
                )
        self.update_library_chrome()
        self.selection_commands()

    def return_to_browse(self, event=None):
        if self.trash_active and self.smart_id:
            self.leave_trash()
            self.tree_key = None
            self.rebuild_tree(self.summary)
            return
        _, root, folder = self.scope
        item = (
            self.directory_items.get((root, folder))
            if root is not None
            else self.nav_items.get(self.scope)
        )
        item = item or self.nav_items.get(("all", None, ""))
        if item:
            self.tree.Select(self.tree.item(item))
            self.activate_navigation(item)
        else:
            self.leave_trash()

    def rename_selected(self, event=None):
        if not self.can_rename_selected():
            return
        row = self.selected
        identity = (row["id"], row["path"])
        result = self.rename_dialog(row)
        if self.stopped.is_set():
            return
        if not result:
            self.select(self.selected)
            return
        path = result["path"]
        renamed = (row["id"], path)
        self.tag_editor.remap_paths({identity[1]: path})
        # 清除旧路径的预览身份。改名不会改变文件大小或修改时间。
        self.selected_key = None
        position = max(0, self.list_active)
        state = replace(
            self.capture_route(),
            top=position,
            top_path=path,
            selected=(renamed,),
            active=renamed,
            active_index=position,
        )
        self.history.update(state)
        self.load_catalog(
            keep=True, restore=state,
            notice=result.get("warning") or f"已重命名为 {Path(path).name}",
        )

    def rename_dialog(self, row):
        service = self.service
        original = Path(row["name"])
        result = None
        saving = False
        with wx.Dialog(self, title="重命名素材") as dialog:
            body = wx.BoxSizer(wx.VERTICAL)
            label = "文件名" + (f"（保留扩展名 {original.suffix}）" if original.suffix else "")
            body.Add(wx.StaticText(dialog, label=label), 0, wx.BOTTOM, self.FromDIP(6))
            name = wx.TextCtrl(dialog, value=original.stem, style=wx.TE_PROCESS_ENTER)
            name.SetMinSize(self.FromDIP(wx.Size(336, -1)))
            body.Add(name, 0, wx.EXPAND | wx.BOTTOM, self.FromDIP(8))
            message = wx.StaticText(dialog, label="")
            body.Add(message, 0, wx.EXPAND | wx.BOTTOM, self.FromDIP(8))
            message.Hide()
            body.Add(dialog.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND)
            outer = wx.BoxSizer(wx.VERTICAL)
            outer.Add(body, 1, wx.EXPAND | wx.ALL, self.FromDIP(16))
            dialog.SetSizerAndFit(outer)
            confirm = dialog.FindWindow(wx.ID_OK)
            cancel = dialog.FindWindow(wx.ID_CANCEL)
            confirm.SetLabel("重命名")
            cancel.SetLabel("取消")
            confirm.SetDefault()
            confirm.Disable()

            def changed(event):
                stem = name.GetValue()
                confirm.Enable(not saving and bool(stem.strip()) and stem != original.stem)

            def submitted(event):
                nonlocal saving
                if not confirm.IsEnabled():
                    return
                stem = name.GetValue()
                saving = True
                name.Disable()
                cancel.Disable()
                confirm.Disable()
                dialog.SetEscapeId(wx.ID_NONE)
                message.SetLabel("正在重命名…")
                message.Show()
                dialog.Fit()
                self.gallery.hover.clear()
                if self.inline.row:
                    self.inline.clear()

                def done(response, error):
                    nonlocal result, saving
                    if self.stopped.is_set() or not dialog:
                        return
                    saving = False
                    if error:
                        message.SetLabel(str(error))
                        message.Wrap(self.FromDIP(336))
                        dialog.Fit()
                        name.Enable()
                        cancel.Enable()
                        dialog.SetEscapeId(wx.ID_CANCEL)
                        changed(None)
                        name.SetFocus()
                        return
                    result = response
                    dialog.EndModal(wx.ID_OK)

                self.actions.submit(
                    lambda: service.post("rename", id=row["id"], path=row["path"], stem=stem),
                    done,
                )

            def cancel_clicked(event):
                if not saving:
                    dialog.EndModal(wx.ID_CANCEL)

            def closing(event):
                if saving and event.CanVeto():
                    event.Veto()
                else:
                    event.Skip()

            name.Bind(wx.EVT_TEXT, changed)
            name.Bind(wx.EVT_TEXT_ENTER, submitted)
            dialog.Bind(wx.EVT_BUTTON, submitted, id=wx.ID_OK)
            dialog.Bind(wx.EVT_BUTTON, cancel_clicked, id=wx.ID_CANCEL)
            dialog.Bind(wx.EVT_CLOSE, closing)
            name.SetFocus()
            name.SelectAll()
            dialog.CentreOnParent()
            dialog.ShowModal()
        return result

    def recycle_selected(self, event=None):
        if self.loading_catalog or self.range_loading or not self.selection_writable():
            return
        targets = list(self.chosen.rows.values())
        identifiers = [row["id"] for row in targets]
        with wx.MessageDialog(
            self,
            f"将 {len(identifiers)} 项原文件移入素材库的回收站，其他成员也会看到。稍后可还原到原位置。",
            "移入素材回收站",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
        ) as dialog:
            dialog.SetYesNoLabels("移入回收站", "取消")
            if dialog.ShowModal() == wx.ID_YES:
                self.perform(
                    "recycle", ids=identifiers, expected_paths=asset_paths(targets)
                )

    def perform(self, action, **body):
        service = self.service
        if service is None:
            return
        count_before = self.trash_count

        def done(result, error):
            if self.stopped.is_set():
                return
            if error:
                self.SetStatusText(str(error))
            elif action in {"update", "tags", "recycle"}:
                self.load_catalog(keep=True)
                if action == "recycle":
                    if count_before is not None and self.trash_count == count_before:
                        self.update_trash_count(count_before + len(result["processed"]))
                    if self.trash_active:
                        self.trash.refresh_items()
                    if result["errors"]:
                        wx.MessageBox(
                            f"已移入 {len(result['processed'])} 项。\n"
                            + result["errors"][0]["error"],
                            "部分素材未移入回收站",
                            wx.OK | wx.ICON_WARNING,
                            self,
                        )

        self.actions.submit(lambda: service.post(action, **body), done)

    def choose(self, event=None):
        with wx.DirDialog(
            self, "选择本地或 NAS 素材文件夹", style=wx.DD_DIR_MUST_EXIST
        ) as dialog:
            if dialog.ShowModal() == wx.ID_OK:
                self.connect_library(dialog.GetPath())

    def enter_path(self, event=None):
        example = (
            "输入 SMB 地址或本地目录，例如 smb://NAS/素材库。"
            if self.smb_provider else r"输入目录路径，例如 \\NAS\素材。"
        )
        with wx.TextEntryDialog(self, example, "通过地址连接素材库") as dialog:
            if dialog.ShowModal() == wx.ID_OK:
                self.connect_library(dialog.GetValue())

    def verify_smb(self, path, location):
        if not self.smb_provider:
            return False
        return same_location(self.smb_provider().mount_location(path), smb_address(location))

    def inspect_folder(self, path):
        canonical = Path(path).expanduser().resolve(strict=True)
        if not canonical.is_dir():
            raise NotADirectoryError("请选择要连接的素材文件夹。")
        share = None
        if self.smb_provider:
            try:
                volume = self.smb_provider().mount_location(canonical)
                if volume:
                    share = (volume, volume)
            except (OSError, ValueError):
                pass
        return canonical, share

    def connect_library(self, path):
        path = path.strip()
        if not path or not self.service or self.connection_busy():
            return
        if not self.smb_provider:
            self.scan_path(path, open_library=True)
            return
        if path.lower().startswith("smb:"):
            try:
                address = smb_address(path)
            except ValueError as error:
                self.SetStatusText(str(error))
                return
            root = next(
                (item for item in self.summary["roots"] if item.get("smb_address") == address.url),
                None,
            ) if self.summary else None
            self.connect_smb(address, root, interactive=True, open_library=True)
            return

        def identify():
            try:
                canonical, share = self.inspect_folder(path)
            except (OSError, ValueError):
                return path, None
            return str(canonical), share

        def found(result, error):
            if self.stopped.is_set():
                return
            self.set_smb_connecting(False)
            if error:
                self.SetStatusText(str(error))
                return
            path_on_disk, share = result
            self.scan_path(path_on_disk, open_library=True, share=share)

        self.set_smb_connecting(True)
        self.smb_lane.submit(identify, found)

    def can_drop_folders(self):
        return bool(
            self.service and self.summary and not self.stopped.is_set()
            and not self.connection_busy() and not self.dragging_originals
        )

    def drop_folders(self, filenames):
        if not filenames or not self.can_drop_folders():
            return False
        filenames = tuple(filenames)
        self.dropped_folders = deque()
        self.drop_opened = False
        self.drop_errors.clear()
        self.set_connect_enabled(False)
        self.update_library_chrome()
        self.SetStatusText("正在检查拖入的文件夹…")

        def inspect():
            folders = {}
            unreadable = []
            for path in filenames:
                if self.stopped.is_set():
                    break
                try:
                    folder, share = self.inspect_folder(path)
                except NotADirectoryError:
                    continue
                except (OSError, ValueError):
                    unreadable.append(Path(path).name)
                    continue
                folders.setdefault(folder, share)
            # 同一次拖入父文件夹和子文件夹只连接父目录。
            return [
                (folder, share) for folder, share in folders.items()
                if not any(parent in folders for parent in folder.parents)
            ], unreadable

        def ready(result, error):
            if self.stopped.is_set():
                return
            if error:
                self.drop_errors.append(str(error))
            else:
                folders, unreadable = result
                self.dropped_folders.extend(folders)
                self.drop_errors.extend(f"无法读取 {name}" for name in unreadable)
            self.connect_next_drop()

        self.smb_lane.submit(inspect, ready)
        return True

    def connect_next_drop(self):
        if self.stopped.is_set():
            return
        if not self.dropped_folders:
            self.dropped_folders = None
            self.set_connect_enabled(True)
            self.update_library_chrome()
            notice = "拖入的文件夹已就绪" if self.drop_opened else "请拖入要连接的素材文件夹。"
            if self.drop_errors:
                notice = self.drop_errors[0] if len(self.drop_errors) == 1 else f"{len(self.drop_errors)} 个文件夹未连接 · {self.drop_errors[0]}"
            if self.drop_opened:
                self.load_catalog(keep=True, notice=notice)
            else:
                self.SetStatusText(notice)
            return

        path, share = self.dropped_folders.popleft()
        self.SetStatusText(f"正在连接 {path.name}…")
        service = self.service
        containing = [
            row for row in self.summary["roots"] if path.is_relative_to(row["path"])
        ]
        if containing:
            root = max(containing, key=lambda row: len(Path(row["path"]).parts))
            folder = path.relative_to(root["path"]).as_posix()
            folder = "" if folder == "." else folder
            if not folder or any(
                row["root"] == root["id"] and row["folder"] == folder
                for row in self.summary["directories"]
            ):
                self.finish_drop(("folder", root["id"], folder), self.summary, None)
                return

            def index_branch():
                result = service.backend.refresh_catalog_entries(
                    root["path"], [{"path": folder, "tree": True}]
                )
                if result is None:
                    raise ValueError("索引正在刷新，请稍后再拖入该文件夹。")
                summary = service.request("/api/catalog")
                if not any(
                    row["root"] == root["id"] and row["folder"] == folder
                    for row in summary["directories"]
                ):
                    raise ValueError(f"无法读取 {path.name}")
                return summary

            self.smb_lane.submit(
                index_branch,
                lambda summary, error: self.finish_drop(("folder", root["id"], folder), summary, error),
            )
            return

        if any(Path(row["path"]).is_relative_to(path) for row in self.summary["roots"]):
            self.finish_drop(None, None, f"{path.name} 包含已连接的素材库，请从侧栏打开现有素材库。")
            return

        def scanned(result, error):
            if error:
                self.finish_drop(None, None, f"{path.name} · {error}")
                return
            source = result.get("source")

            def indexed(summary, failure):
                root = next(
                    (row for row in summary["roots"] if row["path"] == source), None
                ) if summary else None
                scope = ("folder", root["id"], "") if root else None
                self.finish_drop(scope, summary, failure)

            self.smb_lane.submit(lambda: service.request("/api/catalog"), indexed)

        self.scan_path(str(path), share=share, completion=scanned)

    def finish_drop(self, scope, summary, error):
        if self.stopped.is_set():
            return
        if error or scope is None:
            self.drop_errors.append(str(error) if error else "拖入的目录未能加入索引。")
        else:
            self.summary = summary
            self.sync_root_state()
            if not self.drop_opened:
                self.drop_opened = True
                if scope != self.scope:
                    self.include_children.SetValue(True)
                    self.kind.SetSelection(0)
                    self.navigate_scope(scope)
        wx.CallAfter(self.connect_next_drop)

    def set_smb_connecting(self, busy):
        self.smb_connecting = busy
        self.set_connect_enabled(not (self.scan_id or self.scan_pending))
        self.update_library_chrome()

    def connect_smb(self, address, root, *, interactive, open_library=False):
        if self.connection_busy():
            return
        self.set_smb_connecting(True)
        self.SetStatusText("正在连接 SMB 共享…")
        service = self.service
        expected = smb_address(root["smb_location"]) if root else None

        def connect():
            provider = self.smb_provider()
            if root:
                try:
                    observed = provider.mount_location(root["path"])
                except (OSError, ValueError):
                    observed = None
                if same_location(observed, expected):
                    return root["path"], observed
            return provider.mount(
                address, interactive=interactive, known_volume=expected.volume if expected else None
            )

        def mounted(result, error):
            if self.stopped.is_set():
                return
            if error:
                self.set_smb_connecting(False)
                if isinstance(error, ConnectionCancelled):
                    self.SetStatusText("已取消连接")
                elif interactive:
                    self.SetStatusText(str(error))
                else:
                    self.SetStatusText("素材库仍离线，可点「重试连接」登录")
                return
            path, observed = result
            if root is None:
                self.set_smb_connecting(False)
                self.scan_path(path, open_library=True, share=(address, observed))
                return
            if not same_location(observed, expected):
                self.set_smb_connecting(False)
                self.SetStatusText("macOS 返回了不同的共享位置，已保留当前素材库。")
                return
            self.smb_rebinding = True

            def rebind():
                service.rebind_smb(root, path, observed)
                return service.request("/api/catalog")

            def rebound(summary, failure):
                if self.stopped.is_set():
                    return
                self.smb_rebinding = False
                self.set_smb_connecting(False)
                if failure:
                    self.SetStatusText(str(failure))
                    return
                self.restore_smb_connection(root, path, summary, open_library=open_library)

            self.smb_lane.submit(rebind, rebound)

        self.smb_lane.submit(connect, mounted)

    def restore_smb_connection(self, root, path, summary, *, open_library):
        old = root["path"]
        was_online = self.root_monitor.status(root) is True
        state = self.pending_restore
        if old != path:
            self.remember_route()

            def relocated(value):
                if value:
                    local = Path(value)
                    if local.is_relative_to(old):
                        return str(Path(path) / local.relative_to(old))
                return value

            def relocate_route(item):
                paths = {value: relocated(value) for _, value in item.selected}
                if item.top_path:
                    paths[item.top_path] = relocated(item.top_path)
                if item.active:
                    paths[item.active[1]] = relocated(item.active[1])
                item = item.remap_source(root["id"], old, paths, {})
                return replace(item, source=path) if item.source == old else item

            self.history.entries[:] = [relocate_route(item) for item in self.history.entries]
            self.folder_pins = list(dict.fromkeys(
                (path if source == old else source, folder) for source, folder in self.folder_pins
            ))
            for identifier, folder in self.smart_folders.items():
                if folder.rule.source == old:
                    self.smart_folders[identifier] = replace(folder, rule=replace(folder.rule, source=path))
            state = relocate_route(state) if state else self.history.current
            self.tag_editor.remap_paths({
                value: relocated(value)
                for entries in (self.tag_editor.drafts, self.tag_editor.messages)
                for targets in entries
                for _, value in targets if relocated(value) != value
            })
            for recovery in tuple(self.pending_source_recovery):
                if recovery[0] == old:
                    self.pending_source_recovery.pop(recovery)
                    self.pending_source_recovery[(path, *recovery[1:])] = (0, 0)
            if self.last_library == old:
                self.last_library = path
            if self.selected and relocated(self.selected["path"]) != self.selected["path"]:
                self.inline.clear()
                self.selected_key = None
                if self.quick_preview and self.quick_preview.IsShown():
                    self.quick_preview.Close()
        if old != path or not was_online:
            if self.scope[1] == root["id"]:
                self.queue_source_recovery((path, self.scope[2], self.include_children.GetValue()))
                key = self.pending_recovery_scope(path, self.scope[2])
                self.pending_source_recovery[key] = (0, 0)
            elif open_library:
                self.queue_source_recovery((path, "", True))
                self.pending_source_recovery[(path, "", True)] = (0, 0)
        self.summary = summary
        self.sync_root_state()
        self.root_monitor.recheck(path)
        self.root_monitor.start_due()
        self.schedule_workspace()
        if open_library and self.scope[1] != root["id"]:
            self.include_children.SetValue(True)
            self.kind.SetSelection(0)
            self.navigate_scope(("folder", root["id"], ""))
        else:
            self.load_catalog(keep=True, restore=state, notice="SMB 共享已连接")

    def open_connected_library(self, source):
        service = self.service

        def ready(summary, error):
            if self.stopped.is_set():
                return
            root = next(
                (row for row in summary["roots"] if row["path"] == source), None
            ) if summary and not error else None
            if root is None:
                self.load_catalog(
                    keep=True,
                    notice=f"素材已扫描，连接信息暂未读取：{error}" if error else None,
                )
                return
            self.summary = summary
            self.root_monitor.update(summary["roots"])
            self.root_monitor.start_due()
            self.include_children.SetValue(True)
            self.kind.SetSelection(0)
            self.navigate_scope(("folder", root["id"], ""))

        self.actions.submit(lambda: service.request("/api/catalog"), ready)

    def retry_current_library(self, event=None):
        root = self.current_root()
        if root and self.root_monitor.status(root) is False and not self.connection_busy():
            if self.smb_provider and root.get("smb_address"):
                self.startup_share = None
                self.connect_smb(smb_address(root["smb_address"]), root, interactive=True)
                return
            self.root_monitor.recheck(root["path"])
            self.root_monitor.start_due()
            self.SetStatusText("已请求重新检查素材库连接")

    def rescan(self, event=None):
        self.refresh_indexed_scope(self.scope)

    def refresh_indexed_scope(self, scope):
        mode, identifier, folder = scope
        root = self.indexed_root(identifier) if mode == "folder" else None
        if root and self.root_monitor.status(root) is True and not self.connection_busy():
            self.scan_path(root["path"], folder=folder, refresh=True)

    def folder_cards(self, summary):
        mode, identifier, parent = self.scope
        root = self.current_root()
        if self.smart_id or mode != "folder" or not root:
            return ()
        query = (self.browse_search if self.trash_active else self.search.GetValue()).strip().casefold()
        entries = [
            FolderCard(
                row["folder"].rsplit("/", 1)[-1], root["path"], identifier, row["folder"], row.get("count", 0)
            )
            for row in summary["directories"]
            if row["root"] == identifier and row["folder"] != "."
            and row["folder"].rpartition("/")[0] == parent
            and query in row["folder"].rsplit("/", 1)[-1].casefold()
        ]
        return tuple(sort_folders(entries, self.folder_sort, lambda folder: folder.name, lambda folder: folder.count))

    def select_folder_card(self, folder):
        if self.loading_catalog or folder not in self.gallery.folders:
            return
        self.cancel_range()
        self.pending_pick = None
        self.chosen = AssetSelection()
        self.list_active = -1
        self.selected_folder = folder
        self.sync_view_selection(set(), -1)
        self.select(None)
        self.update_navigation()

    def open_folder_card(self, folder):
        if not self.loading_catalog and folder in self.gallery.folders:
            self.navigate_scope(folder.scope)

    def folder_card_context(self, folder, control, position):
        if self.loading_catalog or folder not in self.gallery.folders:
            return
        self.select_folder_card(folder)
        menu = self.make_folder_menu(folder.scope)
        command = menu.Insert(0, wx.ID_ANY, "打开文件夹")
        menu.Bind(wx.EVT_MENU, lambda event: self.open_folder_card(folder), command)
        try:
            control.PopupMenu(menu, position)
        finally:
            menu.Destroy()

    def make_folder_menu(self, scope):
        menu = wx.Menu()
        root = self.indexed_root(scope[1])
        command = menu.Append(wx.ID_ANY, "刷新此文件夹" if scope[2] else "重新扫描此素材库")
        command.Enable(bool(
            root and self.root_monitor.status(root) is True and not self.connection_busy()
        ))
        menu.Bind(wx.EVT_MENU, lambda event: self.refresh_indexed_scope(scope), command)
        if root:
            menu.AppendSeparator()
            self.append_pin_command(menu, (root["path"], scope[2]))
        return menu

    def append_pin_command(self, menu, pin):
        pinned = pin in self.folder_pins
        command = menu.Append(wx.ID_ANY, "取消固定" if pinned else "固定到快速访问")
        menu.Bind(wx.EVT_MENU, lambda event: self.set_folder_pin(pin, not pinned), command)

    def set_folder_pin(self, pin, pinned):
        if self.stopped.is_set() or not self.summary or (pin in self.folder_pins) == pinned:
            return
        if pinned:
            self.pin_group_open = True
            self.folder_pins.append(pin)
        else:
            self.folder_pins.remove(pin)
        self.rebuild_tree(self.summary)
        self.schedule_workspace()
        self.SetStatusText("已固定到快速访问" if pinned else "已取消固定")

    def make_smart_folder_menu(self, folder):
        menu = wx.Menu()
        actions = [
            ("打开智能文件夹", lambda event: self.open_smart_folder(folder.id)),
            ("重命名…", lambda event: self.rename_smart_folder(folder)),
        ]
        if folder.id == self.smart_id and self.scope != UNAVAILABLE_SMART_SCOPE:
            rule = replace(self.capture_route(), smart_id=None)
            if rule.has_filter and rule.route != folder.rule.route:
                actions.append(("用当前筛选更新", lambda event: self.update_smart_folder(folder.id)))
        for label, action in actions:
            item = menu.Append(wx.ID_ANY, label)
            menu.Bind(wx.EVT_MENU, action, item)
        menu.AppendSeparator()
        remove = menu.Append(wx.ID_ANY, "移除智能文件夹")
        menu.Bind(wx.EVT_MENU, lambda event: self.remove_smart_folder(folder.id), remove)
        return menu

    def show_folder_menu(self, event):
        row = self.tree.model.row(event.GetItem())
        scope = row.scope if row else None
        if row and row.pin is not None and not scope:
            menu = wx.Menu()
            self.append_pin_command(menu, row.pin)
        elif scope and scope[0] == "smart":
            folder = self.smart_folders.get(scope[2])
            if folder is None:
                return
            menu = self.make_smart_folder_menu(folder)
        elif scope and scope[0] == "folder":
            menu = self.make_folder_menu(scope)
            if row.pin is not None:
                command = menu.Insert(0, wx.ID_ANY, "打开文件夹")
                menu.Bind(wx.EVT_MENU, lambda event: self.activate_navigation(row), command)
        else:
            return
        try:
            self.tree.PopupMenu(menu)
        finally:
            menu.Destroy()

    def disconnect_current(self, event=None):
        root = self.current_root()
        if not root or self.connection_busy():
            return
        with wx.MessageDialog(
            self,
            f"从本机移除「{library_name(root)}」的索引和本地收藏？\n"
            "原文件和 NAS 上的共享标签会保留。仅保存在本机的标签也会被移除。",
            "移除文件夹",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION,
        ) as dialog:
            dialog.SetYesNoLabels("移除文件夹", "取消")
            if dialog.ShowModal() == wx.ID_YES:
                self.disconnect_root(root["id"])

    def disconnect_root(self, identifier):
        if self.connection_busy():
            return
        service = self.service
        root = self.indexed_root(identifier)

        def done(result, error):
            if self.stopped.is_set():
                return
            if error:
                self.SetStatusText(str(error))
                return
            if root:
                if self.last_library == root["path"]:
                    self.last_library = None
                for scope in list(self.pending_source_recovery):
                    if scope[0] == root["path"]:
                        self.pending_source_recovery.pop(scope)
                self.schedule_workspace()
            if self.scope[1] == identifier:
                self.scope = ("all", None, "")
                self.filter_changed()
            else:
                self.load_catalog(keep=True)

        self.actions.submit(lambda: service.post("remove", id=identifier), done)

    def scan_path(
        self, path, *, folder="", refresh=False, recovery=None, open_library=False,
        share=None, completion=None
    ):
        service = self.service
        if not service or self.scan_pending or self.scan_id or not path.strip():
            return
        tracked = self.tracked_source_paths()
        self.scan_pending = True
        self.scan_tracks_paths = True
        self.scan_recovery = recovery
        self.scan_open_library = open_library
        self.scan_completion = completion
        self.set_connect_enabled(False)
        self.command_items["rescan"][0].Enable(False)
        self.command_items["disconnect"][0].Enable(False)
        label = "正在刷新文件夹…" if refresh else "正在连接素材文件夹…"
        if recovery:
            label = "正在后台补查目录…"
        self.SetStatusText(label)

        def done(result, error):
            if self.stopped.is_set():
                return
            self.scan_pending = False
            if error:
                self.scan_finished(str(error))
            else:
                self.scan_id = result["id"]

        self.actions.submit(
            lambda: service.backend.start_catalog_scan({
                "path": path.strip(),
                "folder": folder,
                "reconcile": recovery is not None,
                "recursive": recovery[2] if recovery is not None else True,
                "tracked": tracked,
            }, smb=share),
            done,
        )

    def poll_scan(self, event=None):
        self.information.pump()
        self.poll_root_status()
        self.poll_thumbnail_cache()
        self.try_startup_share()
        self.poll_source_recovery()
        self.poll_source_watch()
        if not self.scan_id or self.scan_pending:
            return
        self.scan_pending = True
        identifier, service = self.scan_id, self.service

        def done(result, error):
            if self.stopped.is_set():
                return
            self.scan_pending = False
            if error:
                self.SetStatusText(str(error))
            elif result["running"]:
                label = "正在后台补查目录" if self.scan_recovery else "正在扫描"
                self.SetStatusText(f"{label} · 已读取 {result.get('files', 0):,} 项")
            else:
                self.scan_finished(result.get("error"), result=result)

        self.actions.submit(
            lambda: service.request("/api/scan-status", query={"id": identifier}), done
        )

    def poll_thumbnail_cache(self):
        if not self.grid_cache or not self.summary:
            return
        reachable = self.root_monitor.reachable()
        state = self.grid_cache.observe(
            [{**root, "available": (root["id"], root["path"]) in reachable}
             for root in self.summary["roots"]],
            self.summary["revision"],
        )
        ready, total = state.get("ready", 0), state.get("total", 0)
        status = ""
        if reachable and total:
            status = f"缩略图 {ready:,}/{total:,}"
            suffix = {"space": "空间不足", "paused": "暂缓", "limit": "已达缓存上限"}.get(state.get("phase"))
            if suffix:
                status += f" · {suffix}"
        if status != self.cache_status:
            if bool(status) != bool(self.cache_status):
                self.SetStatusWidths([-2, -1, -1 if status else 0])
            self.cache_status = status
            self.SetStatusText(status, 2)
        if ready != self.cache_ready:
            self.cache_ready = ready
            self.gallery.retry_uncached_folder_covers()

    def poll_root_status(self):
        if self.stopped.is_set() or not self.summary:
            return
        self.root_monitor.focus(self.current_root())
        if not self.root_monitor.poll():
            return
        self.gallery.set_online_roots(identifier for identifier, _ in self.root_monitor.reachable())
        self.poll_source_recovery()
        self.rebuild_tree(self.summary)
        self.update_library_chrome()
        self.selection_commands()
        self.refresh_information()
        if self.scope[1] is None:
            self.load_catalog(keep=True)

    def try_startup_share(self):
        root = self.current_root()
        if not root or root["id"] != self.startup_share or self.connection_busy():
            return
        status = self.root_monitor.status(root)
        if status is not None:
            self.startup_share = None
        if status is False:
            self.connect_smb(smb_address(root["smb_address"]), root, interactive=False)

    def recovery_route(self):
        root = self.current_root()
        if not root or self.trash_active or self.scope[0] != "folder":
            return ()
        return root["path"], self.scope[2], self.include_children.GetValue()

    def pending_recovery_scope(self, source, folder):
        recursive = (source, folder, True)
        return recursive if recursive in self.pending_source_recovery else (source, folder, False)

    def queue_source_recovery(self, scope):
        # 切换浏览范围时保留已经记录的递归补查。
        source, folder, recursive = scope
        if not recursive and self.pending_recovery_scope(source, folder)[2]:
            return False
        replaced = recursive and self.pending_source_recovery.pop((source, folder, False), None) is not None
        added = scope not in self.pending_source_recovery
        self.pending_source_recovery.setdefault(scope, (0, 0))
        return added or replaced

    def poll_source_recovery(self):
        if self.stopped.is_set():
            return
        scope = self.recovery_route()
        if not scope:
            return
        status = self.root_monitor.status(self.current_root())
        if status is False:
            if self.queue_source_recovery(scope):
                self.schedule_workspace()
        elif status is True and not (self.connection_busy() or self.loading_catalog):
            pending = self.pending_recovery_scope(*scope[:2])
            retry = self.pending_source_recovery.get(pending)
            if retry and time.monotonic() >= retry[0]:
                self.scan_path(pending[0], folder=pending[1], recovery=pending)

    def poll_source_watch(self):
        if not self.source_watch_lane or self.stopped.is_set():
            return
        root = self.current_root()
        route = self.recovery_route()
        scope = (root["id"], *route) if route and self.root_monitor.status(root) is True else None
        if scope != self.watched_scope:
            self.source_watch_cancelled.set()
            self.source_watch_cancelled = threading.Event()
            self.watched_scope = scope
            self.next_source_probe = 0
        now = time.monotonic()
        if (
            scope is None or self.source_watch_pending or self.loading_catalog
            or self.connection_busy() or self.pending_recovery_scope(*route[:2]) in self.pending_source_recovery
            or now < self.next_source_probe
        ):
            return
        cancelled = self.source_watch_cancelled
        service = self.service
        directories = self.summary["directories"]
        top = self.browse_top()
        nearby = (
            row for index in range(top, top + MAX_FILE_PROBES)
            if (row := self.files.rows.get(index))
        )
        visible = {}
        for row in (self.selected, *nearby):
            if row and row["root"] == scope[0] and in_folder(row["folder"], scope[2]):
                visible[row["id"]] = row
        rows = tuple(visible.values())[:MAX_FILE_PROBES]
        pins = tuple(
            pin for pin, row in self.pin_rows.items() if pin[1] and row.scope
        )
        saved_folders = tuple(dict.fromkeys(
            folder for source, folder in (*pins, *self.smart_watch_paths)
            if source == scope[1]
            and now >= self.pending_source_recovery.get(self.pending_recovery_scope(source, folder), (0, 0))[0]
        ))
        self.source_watch_pending = True
        self.next_source_probe = now + PROBE_INTERVAL

        def discovered(changes, error):
            self.source_watch_pending = False
            if self.stopped.is_set() or cancelled.is_set() or self.recovery_route() != route:
                return
            if error:
                self.next_source_probe = time.monotonic() + 5
                self.root_monitor.recheck(scope[1])
                return
            if not changes or self.scan_id or self.scan_pending or self.dropped_folders is not None:
                return
            if "recovery" in changes:
                folder = changes["recovery"]
                recovery = self.pending_recovery_scope(scope[1], folder)
                due, _ = self.pending_source_recovery.get(recovery, (0, 0))
                if time.monotonic() >= due:
                    self.scan_path(scope[1], folder=folder, recovery=recovery)
                return
            self.publish_source_changes(service, scope, changes, cancelled)

        self.source_watch_lane.submit(
            lambda: self.source_monitor.probe(service.backend, scope, directories, rows, cancelled, saved_folders=saved_folders),
            discovered,
        )

    def tracked_source_paths(self):
        paths = dict.fromkeys(row["path"] for row in self.chosen.rows.values())
        for entries in (self.tag_editor.drafts, self.tag_editor.messages):
            for targets in entries:
                paths.update((path, None) for _, path in targets)
        for state in self.history.entries:
            paths.update((path, None) for _, path in state.selected)
            if state.top_path:
                paths[state.top_path] = None
        return list(paths)[:10000]

    def publish_source_changes(self, service, scope, changes, cancelled):
        renames = changes["renames"]
        if renames and (
            self.loading_catalog or any(draft.saving for draft in self.tag_editor.drafts.values())
            or self.tag_editor.pending_favorites
        ):
            return
        tracked = self.tracked_source_paths() if renames else []
        self.source_watch_pending = True
        self.source_watch_publishing = bool(renames)

        def published(result, error):
            self.source_watch_pending = self.source_watch_publishing = False
            if self.stopped.is_set():
                return
            if error:
                self.next_source_probe = time.monotonic() + 5
                return
            if result and result["changed"]:
                self.apply_source_changes(scope, result)

        self.source_watch_lane.submit(
            lambda: service.backend.refresh_catalog_entries(
                scope[1], changes["entries"], renames, tracked
            ) if not cancelled.is_set() else None,
            published,
        )

    def apply_source_changes(self, scope, result):
        identifier, source, _, _ = scope
        paths, folders = result["renamed"], result["renamed_folders"]
        if not (paths or folders):
            self.load_catalog(keep=True)
            return
        self.remember_route()
        self.history.entries[:] = [
            state.remap_source(identifier, source, paths, folders)
            for state in self.history.entries
        ]
        self.library_tabs.routes = {
            key: state.remap_source(identifier, source, paths, folders)
            for key, state in self.library_tabs.routes.items()
        }
        self.tag_editor.remap_paths(paths)
        if folders:
            self.folder_pins = list(dict.fromkeys(
                (key, moved_folder(folder, folders) if key == source else folder)
                for key, folder in self.folder_pins
            ))
            for smart_id, smart in self.smart_folders.items():
                if smart.rule.source == source:
                    rule = smart.rule.remap_source(identifier, source, {}, folders)
                    self.smart_folders[smart_id] = replace(smart, rule=rule)
            self.schedule_workspace()
            self.expanded_folders = {
                (key, moved_folder(folder, folders) if key == identifier else folder)
                for key, folder in self.expanded_folders
            }
        if self.trash_active or not self.history.current:
            self.load_catalog(keep=True)
            return
        state = self.history.current
        if self.scope[1] == identifier and state.source == source:
            self.scope = ("folder", identifier, state.folder)
            self.schedule_workspace()
        if self.selected and self.selected["path"] in paths:
            self.inline.clear()
            self.selected_key = None
            if self.quick_preview and self.quick_preview.IsShown():
                self.quick_preview.Close()
            if state.active and state.active_index >= 0:
                state = replace(
                    state, top=state.active_index, top_path=state.active[1], top_id=state.active[0],
                    folder_offset=None
                )
                self.history.update(state)
        self.load_catalog(keep=True, restore=state)

    def scan_finished(self, error=None, *, result=None):
        self.scan_id = None
        self.scan_tracks_paths = False
        recovery, self.scan_recovery = self.scan_recovery, None
        open_library, self.scan_open_library = self.scan_open_library, False
        completion, self.scan_completion = self.scan_completion, None
        if recovery:
            if not error:
                self.pending_source_recovery.pop(recovery, None)
                if recovery[2]:
                    self.pending_source_recovery.pop((*recovery[:2], False), None)
                self.schedule_workspace()
            elif self.pending_recovery_scope(*recovery[:2]) == recovery:
                failures = min(5, self.pending_source_recovery.get(recovery, (0, 0))[1] + 1)
                self.pending_source_recovery[recovery] = (
                    time.monotonic() + min(60, 5 * 2 ** (failures - 1)), failures
                )
        if error:
            self.SetStatusText(f"暂时无法补查 · 将自动重试 · {error}" if recovery else error)
        self.set_connect_enabled(True)
        self.update_library_chrome()
        if completion:
            completion(result, error)
        elif not error and result:
            self.root_monitor.recheck()
            source = result.get("source")
            renamed = result.get("renamed", {})
            folders = result.get("renamed_folders", {})
            if open_library:
                self.open_connected_library(source)
            elif (renamed or folders) and (root := next((row for row in self.summary["roots"] if row["path"] == source), None)):
                self.apply_source_changes(
                    (root["id"], source, result.get("folder", ""), False),
                    {"renamed": renamed, "renamed_folders": folders},
                )
            else:
                self.load_catalog(keep=True)

    def on_close(self, event):
        if self.folder_search_delay:
            self.folder_search_delay.Stop()
        self.information.close()
        for surface in self.surfaces:
            if isinstance(surface, PreviewWell):
                # 先停止子控件的绘制定时器，再销毁原生窗口和绘制资源。
                surface.stop_animation()
        if self.zoom_timer:
            self.zoom_timer.Stop()
        self.write_workspace()
        self.stopped.set()
        self.organizer.close()
        if self.grid_cache:
            self.grid_cache.close()
        self.source_watch_cancelled.set()
        if self.source_watch_lane:
            self.source_watch_lane.close()
        self.gallery.close()
        self.inline.clear()
        if self.quick_preview:
            self.quick_preview.picture.stop_animation()
            self.quick_preview.playback.clear()
            self.quick_preview.Destroy()
        self.trash.deactivate()
        self.status.Stop()
        if self.search_delay is not None:
            self.search_delay.Stop()
        for lane in (
            self.catalog_lane,
            self.viewport_lane,
            self.range_lane,
            self.quick_lane,
            self.quick_poster_lane,
            self.preview_lane,
            self.playback_lane,
            self.trash_lane,
            self.trash_read_lane,
            self.trash_inspect_lane,
            self.smb_lane,
            self.actions,
            self.organizer_lane,
        ):
            lane.close()
        if self.service is not None:
            self.service.stop()
        event.Skip()
