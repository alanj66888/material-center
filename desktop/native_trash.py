"""查看和还原共享素材库的回收站。"""

import io
from datetime import datetime

import wx

from desktop.native_filters import AssetFilters, edit_asset_filters
from desktop.native_peek import QuickPreview
from desktop.native_player import Playback, PlaybackView
from desktop.native_style import PreviewWell


def trash_key(row):
    return row["root"], row["id"]


class TrashList(wx.ListCtrl):
    def __init__(self, parent):
        super().__init__(parent, style=wx.LC_REPORT | wx.LC_VIRTUAL | wx.BORDER_NONE)
        self.rows = []
        for i, (name, width) in enumerate(
            (("素材", 190), ("来源素材库", 125), ("原路径", 245), ("移入时间", 135))
        ):
            self.InsertColumn(i, name, width=parent.FromDIP(width))
        self.SetName("回收站素材")
        self.Bind(wx.EVT_SIZE, self.resize_columns)

    def resize_columns(self, event):
        event.Skip()
        width = max(240, self.GetClientSize().width - self.FromDIP(16))
        for column, share in enumerate((0.29, 0.20, 0.29, 0.22)):
            self.SetColumnWidth(column, round(width * share))

    def OnGetItemText(self, index, column):
        if not 0 <= index < len(self.rows):
            return ""
        row = self.rows[index]
        if column == 3:
            return datetime.fromtimestamp(row["deleted"]).strftime("%Y-%m-%d %H:%M")
        return row[("name", "root_name", "relative")[column]]

    def selected(self):
        index = self.GetFirstSelected()
        while index >= 0:
            row = self.rows[index]
            yield {"root": row["root"], "id": row["id"]}
            index = self.GetNextSelected(index)

    def show_rows(self, rows):
        selected = {(row["root"], row["id"]) for row in self.selected()}
        if rows == self.rows:
            return
        first = max(0, self.GetTopItem()) if self.rows else 0
        while (index := self.GetFirstSelected()) >= 0:
            self.Select(index, False)
        self.rows = rows
        self.SetItemCount(len(rows))
        for index, row in enumerate(rows):
            if trash_key(row) in selected:
                self.Select(index)
        if rows:
            self.EnsureVisible(min(first, len(rows) - 1))
        self.Refresh()


class TrashInspector:
    def __init__(self, panel, owner, activate):
        self.owner, self.panel = owner, panel
        self.cycle = 0
        self.key = self.image = None
        self.picture = PreviewWell(panel)
        owner.surfaces.append(self.picture)
        self.stage = wx.Panel(panel)
        self.stage.Hide()
        layout = wx.BoxSizer(wx.VERTICAL)
        margin = owner.FromDIP(14)
        layout.Add(
            owner.text(panel, "预览与还原信息", 11, "muted", bold=True),
            0,
            wx.EXPAND | wx.ALL,
            margin,
        )
        for widget in (self.picture, self.stage):
            layout.Add(widget, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, margin)
        self.playback = Playback(
            PlaybackView(panel, self.picture, self.stage, layout, compact=True, activate=activate),
            owner.playback_lane,
            lambda: owner.service,
            readable=owner.playback_readable,
        )
        style = wx.ALIGN_CENTER | wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE
        self.name = owner.text(panel, "未选择素材", 13, bold=True, style=style)
        self.origin = owner.text(panel, "", 10, "muted", style=style)
        self.detail = owner.text(panel, "", 10, "muted", style=style)
        for widget in (self.name, self.origin, self.detail):
            layout.Add(widget, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, margin)
        panel.SetSizer(layout)
        self.picture.Bind(wx.EVT_SIZE, self.resize)

    def resize(self, event):
        event.Skip()
        if self.picture.IsShownOnScreen():
            self.picture.fit_image(self.image)

    def clear(self, label="未选择素材"):
        self.cycle += 1
        self.key = self.image = None
        if self.playback.row:
            self.playback.clear()
        self.picture.SetBitmap(wx.NullBitmap)
        self.picture.set_icon("trash")
        self.picture.set_hint("选择一个回收站素材")
        self.name.SetLabel(label)
        self.origin.SetLabel("")
        self.origin.UnsetToolTip()
        self.detail.SetLabel("")
        if service := self.owner.service:
            service.trash_focus([], service.trash_inspect_client)

    def inspect(self, row, count):
        if count != 1 or row is None:
            self.clear(f"已选择 {count:,} 项" if count else "未选择素材")
            return
        identity = trash_key(row)
        if identity == self.key:
            return
        self.clear()
        self.key = identity
        self.name.SetLabel(row["name"])
        self.origin.SetLabel(row["root_name"] + " / " + row["relative"])
        self.origin.SetToolTip(
            row.get("root_path", row["root_name"]) + " / " + row["relative"]
        )
        stamp = datetime.fromtimestamp(row["deleted"]).strftime("%Y-%m-%d %H:%M")
        self.detail.SetLabel(f"移入时间 {stamp}")
        self.picture.set_icon(
            row["kind"] if row["kind"] in {"audio", "video", "image"} else "document"
        )
        self.picture.set_hint("正在读取预览…")
        service = self.owner.service
        cycle, client = self.cycle, service.trash_inspect_client
        service.trash_focus([row["id"]], client)

        def current():
            return (
                not self.owner.stopped.is_set()
                and self.owner.trash_active
                and self.cycle == cycle
            )

        def poster(data, error):
            if not current():
                return
            if data:
                image = wx.Image(io.BytesIO(data), wx.BITMAP_TYPE_ANY)
                if image.IsOk():
                    self.image = image
                    self.picture.fit_image(image, animate=True)
                    return
            if not self.playback.row:
                self.picture.set_hint("此格式暂无可用预览")

        def ready(item, error):
            if not current():
                return
            if error:
                self.picture.set_hint("素材不可访问")
                return
            if item["kind"] in {"audio", "video"}:
                self.playback.show(item, autoplay=False)
            if item["kind"] in {"image", "video", "font", "document"}:
                self.owner.trash_inspect_lane.submit(
                    lambda: service.trash_poster(item, client), poster
                )
            elif not self.playback.row:
                self.picture.set_hint("此格式暂无可用预览")

        self.owner.trash_inspect_lane.submit(
            lambda: service.trash_asset(*identity), ready
        )


class TrashPane(wx.Panel):
    def __init__(self, parent, owner):
        super().__init__(parent)
        self.owner = owner
        self.busy = False
        self.refresh_pending = False
        self.selection_pending = False
        self.entries = []
        self.revision = None
        self.query = ""
        self.filters = AssetFilters()
        self.peek = self.peek_key = self.image = None
        self.preview_cycle = 0
        split = self.split = wx.SplitterWindow(
            self, style=wx.SP_LIVE_UPDATE | wx.SP_NOBORDER
        )
        owner.flat_panels.extend((self, split))
        listing, inspector = owner.surface(split), owner.surface(split)
        self.inspect = TrashInspector(inspector, owner, self.close_preview)
        self.items = TrashList(listing)
        self.heading = owner.text(listing, "回收站", 17, bold=True)
        self.help = owner.text(listing, "还原时会检查原位置的同名文件", 9, "muted")
        self.message = owner.text(
            listing,
            "正在读取回收站…",
            10,
            "muted",
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        self.empty = owner.text(
            listing, "回收站为空", 14, "muted", style=wx.ALIGN_CENTER
        )
        self.empty.Hide()
        self.refresh_button = wx.Button(listing, label="刷新")
        self.filter_button = owner.action_button(listing, "", "filter")
        self.filter_button.SetName("回收站高级筛选")
        self.filter_button.SetToolTip("回收站高级筛选")
        self.filter_button.Bind(wx.EVT_BUTTON, self.edit_filters)
        self.preview_button = wx.Button(listing, label="快速预览")
        self.preview_button.Disable()
        self.restore_button = wx.Button(listing, label="还原选中项")
        self.restore_button.Disable()
        self.back_button = owner.action_button(listing, "返回素材", "previous")
        self.back_button.Bind(wx.EVT_BUTTON, owner.return_to_browse)
        self.refresh_button.Bind(wx.EVT_BUTTON, lambda event: self.refresh_items())
        self.preview_button.Bind(wx.EVT_BUTTON, self.preview_selected)
        self.restore_button.Bind(wx.EVT_BUTTON, self.restore)
        self.items.Bind(wx.EVT_LIST_ITEM_SELECTED, self.selected)
        self.items.Bind(wx.EVT_LIST_ITEM_DESELECTED, self.selected)
        self.items.Bind(
            wx.EVT_LIST_ITEM_ACTIVATED, lambda event: self.preview_at(event.GetIndex())
        )
        self.items.Bind(wx.EVT_KEY_DOWN, self.list_key)
        margin = self.FromDIP(14)
        actions = wx.BoxSizer(wx.HORIZONTAL)
        actions.Add(self.back_button, 0, wx.RIGHT, self.FromDIP(6))
        actions.AddStretchSpacer()
        actions.Add(self.refresh_button, 0, wx.RIGHT, self.FromDIP(6))
        actions.Add(self.preview_button, 0, wx.RIGHT, self.FromDIP(6))
        actions.Add(self.restore_button)
        heading = wx.BoxSizer(wx.VERTICAL)
        title = wx.BoxSizer(wx.HORIZONTAL)
        title.Add(self.heading, 1, wx.ALIGN_CENTER_VERTICAL)
        title.Add(self.filter_button, 0, wx.ALIGN_CENTER_VERTICAL)
        heading.Add(title, 0, wx.EXPAND | wx.BOTTOM, self.FromDIP(8))
        heading.Add(self.help)
        layout = wx.BoxSizer(wx.VERTICAL)
        layout.Add(heading, 0, wx.EXPAND | wx.ALL, margin)
        layout.Add(actions, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, margin)
        layout.Add(self.items, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, margin)
        layout.Add(self.empty, 1, wx.EXPAND | wx.TOP | wx.LEFT | wx.RIGHT, margin)
        layout.Add(self.message, 0, wx.EXPAND | wx.ALL, margin)
        listing.SetSizer(layout)
        self.listing = listing
        split.SetMinimumPaneSize(self.FromDIP(222))
        split.SetSashGravity(1)
        split.SplitVertically(listing, inspector, -self.FromDIP(288))
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(split, 1, wx.EXPAND)
        self.SetSizer(outer)

    def selected(self, event):
        count = self.items.GetSelectedItemCount()
        self.preview_button.Enable(not self.busy and count == 1)
        self.restore_button.Enable(not self.busy and count > 0)
        if self.owner.trash_active and not self.selection_pending:
            self.selection_pending = True
            wx.CallAfter(self.inspect_selection)

    def inspect_selection(self):
        self.selection_pending = False
        if self.owner.stopped.is_set() or not self.owner.trash_active:
            return
        count = self.items.GetSelectedItemCount()
        self.inspect.inspect(
            self.items.rows[self.items.GetFirstSelected()] if count == 1 else None,
            count,
        )

    def set_busy(self, busy):
        self.busy = busy
        self.refresh_button.Enable(not busy)
        self.selected(None)

    def refresh_items(self, note=""):
        if self.busy:
            self.refresh_pending = True
            return
        self.set_busy(True)
        self.message.SetLabel("正在读取回收站…")
        service = self.owner.service

        def ready(result, error):
            if self.owner.stopped.is_set():
                return
            pending, self.refresh_pending = self.refresh_pending, False
            self.set_busy(False)
            if error:
                self.message.SetLabel(str(error))
                return
            self.entries = result["items"]
            self.revision = result.get("trash_revision")
            self.owner.update_trash_count(len(self.entries))
            errors = result["errors"]
            self.render_entries()
            text = note or self.summary_text()
            if errors:
                text += " · 部分共享目录不可读"
            if result.get("pending_roots"):
                text += " · 其余目录正在后台读取"
            self.message.SetLabel(text)
            self.message.SetToolTip("\n".join(errors) if errors else note)
            self.Layout()
            if pending and self.owner.trash_active:
                self.refresh_items()

        self.owner.trash_read_lane.submit(lambda: service.request("/api/trash"), ready)

    def summary_text(self):
        return (
            f"显示 {len(self.items.rows):,} / {len(self.entries):,} 项"
            if self.query or self.filters
            else f"{len(self.items.rows):,} 项可还原"
        )

    def filter(self, query):
        self.query = query.strip().casefold()
        self.render_entries()
        if not self.busy:
            self.message.SetLabel(self.summary_text())

    def edit_filters(self, event=None):
        filters = edit_asset_filters(self.owner, self.filters, include_visual_filters=False)
        if filters is None or filters == self.filters or not self.owner.trash_active:
            return
        self.filters = filters
        label = "回收站高级筛选（已应用）" if filters else "回收站高级筛选"
        self.filter_button.SetName(label)
        self.filter_button.SetToolTip(label)
        self.filter(self.query)

    def render_entries(self):
        bounds = self.filters.query()
        extensions = set(self.filters.extensions)

        def matches(row):
            size = row.get("size")
            modified = row.get("modified")
            return (
                (not extensions or row.get("ext", "").lstrip(".").lower() in extensions)
                and ("min_size" not in bounds or size is not None and size >= bounds["min_size"])
                and ("max_size" not in bounds or size is not None and size <= bounds["max_size"])
                and ("modified_after" not in bounds or modified is not None and modified >= bounds["modified_after"])
                and ("modified_before" not in bounds or modified is not None and modified < bounds["modified_before"])
            )

        rows = [
            row
            for row in self.entries
            if (not bounds or matches(row)) and (not self.query or any(
                self.query in row[key].casefold()
                for key in ("name", "relative", "root_name")
            ))
        ]
        self.items.show_rows(rows)
        self.items.Show(bool(rows))
        self.empty.SetLabel("没有匹配的素材" if self.query or self.filters else "回收站为空")
        self.empty.Show(not rows)
        if self.peek_key and self.peek_index() < 0:
            self.close_preview()
        self.selected(None)
        self.listing.Layout()

    def list_key(self, event):
        if event.GetKeyCode() == wx.WXK_SPACE:
            self.preview_selected()
        else:
            event.Skip()

    def preview_selected(self, event=None):
        if self.items.GetSelectedItemCount() == 1:
            self.preview_at(self.items.GetFirstSelected())

    def peek_index(self):
        return next(
            (
                i
                for i, row in enumerate(self.items.rows)
                if (row["root"], row["id"]) == self.peek_key
            ),
            -1,
        )

    def move_preview(self, step):
        index = self.peek_index()
        if index >= 0:
            self.preview_at(index + step)

    def reset_preview(self):
        self.preview_cycle += 1
        self.peek_key = self.image = None
        if self.owner.service:
            self.owner.service.trash_focus([])

    def close_preview(self):
        if self.peek and self.peek.IsShown():
            self.peek.Close()
        else:
            self.reset_preview()

    def deactivate(self):
        self.close_preview()
        self.inspect.clear()

    def preview_at(self, index):
        if self.busy or not 0 <= index < len(self.items.rows):
            return
        self.owner.inline.stop_and_arm()
        self.inspect.playback.stop_and_arm()
        if self.owner.quick_preview and self.owner.quick_preview.IsShown():
            self.owner.quick_preview.Close()
        self.owner.gallery.hover.clear()
        row = self.items.rows[index]
        service = self.owner.service
        self.preview_cycle += 1
        cycle = self.preview_cycle
        self.peek_key = (row["root"], row["id"])
        service.trash_focus([row["id"]])
        self.image = None
        if self.peek:
            self.peek.playback.clear()
            self.peek.picture.SetBitmap(wx.NullBitmap)
            self.peek.picture.set_hint("正在读取回收站素材…")
        self.message.SetLabel("正在打开回收站素材…")

        def current():
            return (
                not self.owner.stopped.is_set()
                and self.IsShown()
                and cycle == self.preview_cycle
            )

        def ready(item, error):
            if not current():
                return
            if error:
                self.close_preview()
                self.message.SetLabel(str(error))
                return
            if self.peek is None:
                self.peek = QuickPreview(
                    self.owner,
                    self.move_preview,
                    None,
                    self.owner.playback_lane,
                    lambda: self.owner.service,
                    on_hide=self.reset_preview,
                    readable=self.owner.playback_readable,
                )

                def resized(event):
                    event.Skip()
                    if self.peek.picture.IsShown():
                        self.peek.picture.fit_image(self.image)

                self.peek.picture.Bind(wx.EVT_SIZE, resized)
            self.message.SetLabel(f"{len(self.items.rows)} 项可还原")
            self.peek.picture.set_hint("正在加载预览…")
            self.peek.show_file(item, self.peek_index(), len(self.items.rows))
            self.peek.Raise()
            if item["kind"] in {"audio", "video"}:
                return
            if item["kind"] not in {"image", "font", "document"}:
                self.peek.picture.set_hint("此格式暂无可用预览")
                return

            def poster(data, problem):
                if not current() or not self.peek.IsShown():
                    return
                if data:
                    image = wx.Image(io.BytesIO(data), wx.BITMAP_TYPE_ANY)
                    if image.IsOk():
                        self.image = image
                        self.peek.picture.fit_image(image, animate=True)
                        return
                self.peek.picture.set_hint("此格式暂无可用预览")

            self.owner.trash_lane.submit(lambda: service.trash_poster(item), poster)

        self.owner.trash_lane.submit(
            lambda: service.trash_asset(row["root"], row["id"]), ready
        )

    def restore(self, event=None):
        targets = list(self.items.selected())
        if self.busy or not targets:
            return
        self.close_preview()
        self.inspect.clear()
        self.set_busy(True)
        self.message.SetLabel("正在还原素材…")
        service = self.owner.service

        def ready(result, error):
            if self.owner.stopped.is_set():
                return
            self.set_busy(False)
            if error:
                self.message.SetLabel(str(error))
                return
            self.owner.load_catalog(keep=True)
            errors = result["errors"]
            note = f"已还原 {len(result['processed'])} 项"
            if errors:
                note += " · " + errors[0]["error"]
            self.refresh_items(note)

        self.owner.actions.submit(lambda: service.post("restore", items=targets), ready)
