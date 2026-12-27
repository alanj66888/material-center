"""使用原生窗口显示快速预览，跟随当前素材列表翻看。"""

import wx

from desktop.native_player import Playback, PlaybackView
from desktop.native_style import PreviewWell, button, font


class QuickPreview(wx.Dialog):
    def __init__(
        self,
        parent,
        move,
        open_original,
        media_lane,
        service,
        *,
        on_hide=None,
        readable=None,
        borrow=None,
        return_playback=None,
    ):
        self.readonly = open_original is None
        self.on_hide = on_hide
        self.asset = None
        self.borrow = borrow
        self.return_playback = return_playback
        self.resume_loan = False
        super().__init__(
            parent,
            title="回收站预览" if self.readonly else "快速预览",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.SetSize(parent.FromDIP(wx.Size(780, 570)))
        self.SetMinSize(parent.FromDIP(wx.Size(410, 320)))
        self.move = move
        layout = wx.BoxSizer(wx.VERTICAL)
        self.picture = PreviewWell(self)
        margin = parent.FromDIP(12)
        layout.Add(self.picture, 1, wx.EXPAND | wx.ALL, margin)
        self.video_surface = wx.Panel(self)
        self.video_surface.Hide()
        layout.Add(self.video_surface, 1, wx.EXPAND | wx.ALL, margin)
        view = PlaybackView(self, self.picture, self.video_surface, layout)
        self.local_playback = self.playback = Playback(view, media_lane, service, readable=readable)
        commands = wx.BoxSizer(wx.HORIZONTAL)
        self.previous = button(self, "上一项", "previous")
        self.following = button(self, "下一项", "next")
        self.open_original = button(self, "打开原文件", "open")
        self.name = wx.StaticText(
            self, label="", style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE
        )
        font(self.name, 11, True)
        self.position = wx.StaticText(self, label="", style=wx.ST_NO_AUTORESIZE)
        self.position.SetMinSize(self.FromDIP(wx.Size(78, -1)))
        self.previous.Bind(wx.EVT_BUTTON, lambda event: move(-1))
        self.following.Bind(wx.EVT_BUTTON, lambda event: move(1))
        if self.readonly:
            self.open_original.Hide()
        else:
            self.open_original.Bind(
                wx.EVT_BUTTON, lambda event: self.asset and open_original(self.asset)
            )
        commands.Add(self.previous, 0, wx.RIGHT, parent.FromDIP(6))
        commands.Add(self.following)
        commands.Add(
            self.name, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, margin
        )
        commands.Add(
            self.position, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, self.FromDIP(8)
        )
        commands.Add(self.open_original)
        layout.Add(commands, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, margin)
        self.SetSizer(layout)
        self.Bind(wx.EVT_CLOSE, self.hide)
        for child in (
            self,
            self.picture,
            self.previous,
            self.following,
            self.open_original,
            self.video_surface,
            view.play_button,
        ):
            child.Bind(wx.EVT_KEY_DOWN, self.key_down)
        self.CenterOnParent()

    def show_file(self, row, index, length):
        self.asset = row
        self.name.SetLabel(row["name"])
        self.name.SetToolTip(row["name"])
        self.set_position(index, length)
        if not self.IsShown():
            self.Show()
            if self.readonly:
                self.SetFocus()
            else:
                self.open_original.SetFocus()
        if self.playback.matches(row):
            self.playback.show(row)
            return
        self.release_playback()
        shared = self.borrow(row, self.local_playback.view) if self.borrow else None
        if shared is not None:
            self.playback = shared
            self.resume_loan = shared.wants_play
            shared.set_playing(True)
        else:
            self.playback.show(row)

    def release_playback(self, *, closing=False):
        if self.playback is self.local_playback:
            self.playback.clear()
            return
        shared = self.playback
        self.playback = self.local_playback
        self.return_playback(shared, closing and self.resume_loan and shared.wants_play)
        self.local_playback.view.playback = self.local_playback

    def set_position(self, index, length):
        self.previous.Enable(index > 0)
        self.following.Enable(0 <= index < length - 1)
        self.position.SetLabel(f"{index + 1:,} / {length:,}")
        self.position.SetToolTip(f"第 {index + 1:,} 项，共 {length:,} 项")

    def waiting(self, message):
        self.previous.Disable()
        self.following.Disable()
        self.position.SetLabel(message)
        self.position.SetToolTip(message)

    def key_down(self, event):
        key = event.GetKeyCode()
        if key == wx.WXK_SPACE and self.playback.row:
            self.playback.toggle()
        elif key in (wx.WXK_ESCAPE, wx.WXK_SPACE):
            self.Close()
        elif key in (wx.WXK_LEFT, wx.WXK_RIGHT):
            self.move(-1 if key == wx.WXK_LEFT else 1)
        else:
            event.Skip()

    def hide(self, event):
        self.asset = None
        self.release_playback(closing=True)
        self.picture.SetBitmap(wx.NullBitmap)
        self.Hide()
        if self.on_hide:
            self.on_hide()
