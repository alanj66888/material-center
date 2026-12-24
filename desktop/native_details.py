"""检查器中的固定高度详情区，长路径与更多字段在区内滚动。"""

import wx


class FileDetails(wx.ScrolledWindow):
    def __init__(self, parent, owner):
        super().__init__(parent, style=wx.VSCROLL | wx.BORDER_NONE)
        self.SetName("文件详细信息")
        self.SetScrollRate(0, owner.FromDIP(16))
        self.SetMinSize(owner.FromDIP(wx.Size(120, 98)))
        owner.flat_panels.append(self)
        self.owner = owner
        self.fields = []
        self.cells = []
        self.grid = wx.FlexGridSizer(
            cols=2, hgap=owner.FromDIP(9), vgap=owner.FromDIP(6)
        )
        self.grid.AddGrowableCol(1)
        self.SetSizer(self.grid)

    def show_fields(self, fields):
        if fields == self.fields:
            return
        self.fields = fields
        if len(self.cells) < len(fields):
            for _ in range(len(fields) - len(self.cells)):
                label = self.owner.text(self, "", 9, "muted", style=wx.ST_NO_AUTORESIZE)
                label.SetMinSize(self.FromDIP(wx.Size(62, -1)))
                value = self.owner.text(
                    self, "", 9, style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE
                )
                value.SetMinSize(self.FromDIP(wx.Size(30, -1)))
                self.cells.append((label, value))
                self.grid.Add(label, 0, wx.ALIGN_CENTER_VERTICAL)
                self.grid.Add(value, 1, wx.EXPAND | wx.ALIGN_CENTER_VERTICAL)
        for i, (label, value) in enumerate(self.cells):
            shown = i < len(fields)
            self.grid.Show(label, shown)
            self.grid.Show(value, shown)
            if shown:
                label.SetLabel(fields[i][0])
                value.SetLabel(fields[i][1])
                value.SetToolTip(fields[i][1])
        self.Scroll(0, 0)
        self.FitInside()
        self.Layout()
