"""素材导航的原生两列表格。目录层级由名称列展示，数量列保持独立。"""

from __future__ import annotations

from dataclasses import dataclass, field

import wx
import wx.dataview as dv


@dataclass(eq=False)
class FolderRow:
    label: str
    scope: tuple | None = None
    count: int | None = None
    glyph: int = -1
    parent: FolderRow | None = None
    children: list[FolderRow] | None = field(default_factory=list)
    pin: tuple[str, str] | None = None


class FolderTreeModel(dv.PyDataViewModel):
    def __init__(self, load_children):
        super().__init__()
        self.UseWeakRefs(True)
        self.load_children = load_children
        self.rows = []
        self.icons = []
        self.count_colour = None

    def row(self, item):
        return self.ItemToObject(item) if item.IsOk() else None

    def children_of(self, row):
        if row.children is None:
            row.children = self.load_children(row)
        return row.children

    def GetChildren(self, parent, children):
        row = self.row(parent)
        rows = self.children_of(row) if row else self.rows
        for child in rows:
            children.append(self.ObjectToItem(child))
        return len(rows)

    def GetParent(self, item):
        row = self.row(item)
        return self.ObjectToItem(row.parent) if row and row.parent else dv.NullDataViewItem

    def IsContainer(self, item):
        row = self.row(item)
        return row is None or row.children is None or bool(row.children)

    def HasContainerColumns(self, item):
        row = self.row(item)
        return row is not None and row.count is not None

    def GetColumnCount(self):
        return 2

    def GetColumnType(self, column):
        return "wxDataViewIconText" if column == 0 else "string"

    def GetValue(self, item, column):
        row = self.row(item)
        if column == 1:
            return f"{row.count:,}" if row and row.count is not None else ""
        if not row:
            return dv.DataViewIconText()
        bitmap = (
            self.icons[row.glyph]
            if 0 <= row.glyph < len(self.icons)
            else wx.BitmapBundle()
        )
        return dv.DataViewIconText(row.label, bitmap)

    def SetValue(self, value, item, column):
        return False

    def GetAttr(self, item, column, attr):
        row = self.row(item)
        if row and column == 0 and row.scope is None and row.pin is None:
            attr.SetBold(True)
            return True
        if column == 1 and self.count_colour is not None:
            attr.SetColour(self.count_colour)
            return True
        return False


class FolderTree(dv.DataViewCtrl):
    def __init__(self, parent, load_children):
        super().__init__(parent, style=dv.DV_NO_HEADER | wx.BORDER_NONE)
        self.SetName("素材库和文件夹")
        self.largest_count = 0
        self.model = FolderTreeModel(load_children)
        self.AssociateModel(self.model)
        self.model.DecRef()
        name = dv.DataViewIconTextRenderer()
        name.EnableEllipsize(wx.ELLIPSIZE_END)
        self.name_column = dv.DataViewColumn("名称", name, 0, 160, wx.ALIGN_LEFT, 0)
        count = dv.DataViewTextRenderer(align=wx.ALIGN_RIGHT | wx.ALIGN_CENTER_VERTICAL)
        self.count_column = dv.DataViewColumn("素材数量", count, 1, 72, wx.ALIGN_RIGHT, 0)
        self.AppendColumn(self.name_column)
        self.AppendColumn(self.count_column)
        self.SetExpanderColumn(self.name_column)
        self.SetIndent(self.FromDIP(13))
        self.SetRowHeight(self.FromDIP(27))
        self.Bind(wx.EVT_SIZE, self.on_size)
        main = self.GetMainWindow()
        if main and main is not self:
            main.Bind(wx.EVT_SIZE, self.on_size)

    def on_size(self, event):
        event.Skip()
        self.fit_columns()

    def fit_columns(self):
        main = self.GetMainWindow()
        width = (main or self).GetClientSize().width
        count_width = max(
            self.FromDIP(42),
            self.GetTextExtent(f"{self.largest_count:,}").width + self.FromDIP(14),
        )
        name_width = max(self.FromDIP(48), width - count_width)
        if self.name_column.GetWidth() != name_width:
            self.name_column.SetWidth(name_width)
        if self.count_column.GetWidth() != count_width:
            self.count_column.SetWidth(count_width)

    def set_count_limit(self, largest_count):
        if self.largest_count != largest_count:
            self.largest_count = largest_count
            self.fit_columns()

    def item(self, row):
        return self.model.ObjectToItem(row)

    def set_rows(self, rows):
        # 让旧行存活到原生控件清除选区和旧节点之后。
        old_rows = self.model.rows
        self.model.rows = rows
        self.model.Cleared()
        del old_rows

    def set_palette(self, colours, icons):
        self.SetBackgroundColour(colours.shell)
        self.SetForegroundColour(colours.text)
        self.model.count_colour = colours.muted
        self.model.icons = icons
        self.Refresh()
