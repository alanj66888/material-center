"""桌面控件的颜色、图标和平台外观。"""

import sys
import time
from dataclasses import dataclass

import wx


MAC = wx.Platform == "__WXMAC__"
WINDOWS = wx.Platform == "__WXMSW__"
VIDEO_MATTE = "#000000"

ICONS = {
    "library": '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><path d="M9 5v14M12 9h5m-5 4h5"/>',
    "folder": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>',
    "connect": '<path d="M14 19H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v3m-3 2v6m-3-3h6"/>',
    "favorite": '<path d="m12 3 2.7 5.7 6.3.8-4.6 4.5 1.1 6.3-5.5-3-5.5 3 1.1-6.3L3 9.5l6.3-.8Z"/>',
    "tag": '<path d="M3.5 4.5h7l10 10-6 6-11-10Z"/><circle cx="7.5" cy="8.5" r="0.8"/>',
    "trash": '<path d="M4.5 6.5h15M9 6.5V4h6v2.5M6.5 7.5l1 12h9l1-12M10 10.5v6m4-6v6"/>',
    "sort": '<path d="M4.5 7h13m-13 5h9m-9 5h5m7-3.5 3 3 3-3"/>',
    "filter": '<path d="M4 5h16l-6 7v5l-4 2v-7Z"/>',
    "image": '<rect x="3.5" y="4.5" width="17" height="15" rx="2.5"/><circle cx="9" cy="9" r="1.25"/><path d="m4 16 4-3.5 3 2.5 4-5 5 5"/>',
    "video": '<rect x="3.5" y="5.5" width="17" height="13" rx="2.5"/><path d="m10 9 5 3-5 3Z"/>',
    "audio": '<path d="M10 17V6l10-2v11m-10-3 10-2"/><ellipse cx="7" cy="17" rx="3" ry="2"/><ellipse cx="17" cy="15" rx="3" ry="2"/>',
    "document": '<path d="M6 3.5h8l4 4v13H6Z"/><path d="M14 4v4h4M9 12h6m-6 4h6"/>',
    "open": '<path d="M15 5h4v4m0-4-8 8m8-1v6a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h6"/>',
    "previous": '<path d="m14.5 6-6 6 6 6"/>',
    "up": '<path d="m6 14 6-6 6 6"/>',
    "next": '<path d="m9.5 6 6 6-6 6"/>',
    "more": '<circle cx="5.5" cy="12" r="0.8"/><circle cx="12" cy="12" r="0.8"/><circle cx="18.5" cy="12" r="0.8"/>',
    "grid": '<rect x="4" y="4" width="6" height="6" rx="1"/><rect x="14" y="4" width="6" height="6" rx="1"/><rect x="4" y="14" width="6" height="6" rx="1"/><rect x="14" y="14" width="6" height="6" rx="1"/>',
    "list": '<path d="M9 6h11M9 12h11M9 18h11M4 6h1m-1 6h1m-1 6h1"/>',
}


@dataclass(frozen=True)
class Palette:
    shell: wx.Colour
    surface: wx.Colour
    well: wx.Colour
    line: wx.Colour
    text: wx.Colour
    muted: wx.Colour
    accent: wx.Colour
    dark: bool


def windows_high_contrast():
    if not WINDOWS:
        return False
    import ctypes
    from ctypes import wintypes

    class HighContrast(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.UINT),
            ("flags", wintypes.DWORD),
            ("scheme", wintypes.LPWSTR),
        ]

    options = HighContrast(ctypes.sizeof(HighContrast))
    read = ctypes.windll.user32.SystemParametersInfoW
    read.argtypes = (wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT)
    return bool(
        read(0x0042, options.size, ctypes.byref(options), 0) and options.flags & 1
    )


def motion_enabled():
    if not WINDOWS or windows_high_contrast():
        return False
    import ctypes
    from ctypes import wintypes

    value = wintypes.BOOL()
    return bool(
        ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(value), 0)
        and value.value
    )


def ease(started, now, duration=0.167):
    progress = min(1, max(0, (now - started) / duration))
    return 1 - (1 - progress) ** 3


def palette():
    colour = wx.SystemSettings.GetColour
    dark = wx.SystemSettings.GetAppearance().IsUsingDarkBackground()
    if MAC or windows_high_contrast():
        return Palette(
            colour(wx.SYS_COLOUR_3DFACE),
            colour(wx.SYS_COLOUR_WINDOW),
            colour(wx.SYS_COLOUR_3DFACE),
            colour(wx.SYS_COLOUR_3DSHADOW),
            colour(wx.SYS_COLOUR_WINDOWTEXT),
            colour(wx.SYS_COLOUR_WINDOWTEXT),
            colour(wx.SYS_COLOUR_HOTLIGHT),
            dark,
        )
    if dark:
        values = (
            "#20242B",
            "#282D36",
            "#232831",
            "#393F4A",
            "#F2F4FA",
            "#ADB6C8",
            "#AFCAFF",
        )
    else:
        values = (
            "#EEF2F8",
            "#FFFFFF",
            "#F1F5FC",
            "#DAE2EF",
            "#172237",
            "#52627B",
            "#245CAD",
        )
    return Palette(*(wx.Colour(value) for value in values), dark)


def font(window, size, bold=False):
    base = window.GetFont()
    base.SetPointSize(size)
    if bold:
        base.SetWeight(wx.FONTWEIGHT_SEMIBOLD)
    window.SetFont(base)


def button(parent, label, glyph=None, left=False):
    style = wx.BU_EXACTFIT | (wx.BU_LEFT if left else 0)
    item = wx.Button(parent, label=label, style=style)
    if glyph:
        item.SetBitmap(icon(glyph, palette().text))
        item.SetBitmapMargins(parent.FromDIP(wx.Size(8, 0)))
    best = item.GetBestSize()
    width = max(parent.FromDIP(36), best.width + (parent.FromDIP(10) if label else 0))
    item.SetMinSize(wx.Size(width, max(parent.FromDIP(32), best.height)))
    return item


def icon(name, colour, size=18, inset=0):
    stroke = colour.GetAsString(wx.C2S_HTML_SYNTAX)
    pad = 24 * inset / (size - 2 * inset)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="{-pad} {-pad} {24 + 2 * pad} {24 + 2 * pad}">'
        f'<g fill="none" stroke="{stroke}" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">'
        + ICONS[name]
        + "</g></svg>"
    )
    return wx.BitmapBundle.FromSVG(svg.encode("utf-8"), wx.Size(size, size))


def window_chrome(window, dark):
    if not WINDOWS or sys.getwindowsversion().build < 22000:
        return
    import ctypes
    from ctypes import wintypes

    set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
    set_attribute.argtypes = (
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    for attribute, number in ((20, int(dark)), (33, 2)):
        value = ctypes.c_int(number)
        set_attribute(
            window.GetHandle(), attribute, ctypes.byref(value), ctypes.sizeof(value)
        )


class Surface(wx.Panel):
    """用低开销的原生绘制承载内容区，控件继续使用系统事件和焦点。"""

    def __init__(self, parent, tone="surface", outline=True):
        super().__init__(parent)
        self.tone = tone
        self.outline = outline
        self.colours = palette()
        self.SetBackgroundColour(getattr(self.colours, tone))
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.Bind(wx.EVT_PAINT, self.paint)
        self.Bind(wx.EVT_SIZE, self.resized)

    def resized(self, event):
        self.Refresh()
        event.Skip()

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        self.draw(dc)

    def draw(self, dc):
        dc.SetBackground(wx.Brush(self.GetParent().GetBackgroundColour()))
        dc.Clear()
        width, height = self.GetClientSize()
        if width < 2 or height < 2:
            return
        colours = self.colours
        dc.SetBrush(wx.Brush(getattr(colours, self.tone)))
        dc.SetPen(wx.Pen(colours.line) if self.outline else wx.TRANSPARENT_PEN)
        dc.DrawRoundedRectangle(0, 0, width, height, self.FromDIP(10 if MAC else 8))

    def set_palette(self, colours):
        self.colours = colours
        self.SetBackgroundColour(getattr(colours, self.tone))
        self.Refresh()


class PreviewWell(Surface):
    def __init__(self, parent):
        super().__init__(parent, tone="well", outline=False)
        self.bitmap = wx.NullBitmap
        self.kind_icon = "image"
        self.video_stage = False
        self.fade = 0.0
        self.motion = motion_enabled()
        self.clock = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.animate, self.clock)
        self.SetName("素材预览图")
        self.SetMinSize(parent.FromDIP(wx.Size(144, 164)))
        self.hint_icon = wx.StaticBitmap(
            self, bitmap=icon("image", self.colours.accent, 32)
        )
        self.hint = wx.StaticText(self, label="选择一个素材", style=wx.ALIGN_CENTER)
        layout = wx.BoxSizer(wx.VERTICAL)
        layout.AddStretchSpacer()
        layout.Add(
            self.hint_icon, 0, wx.ALIGN_CENTER_HORIZONTAL | wx.BOTTOM, self.FromDIP(12)
        )
        layout.Add(self.hint, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, self.FromDIP(8))
        layout.AddStretchSpacer()
        self.SetSizer(layout)
        self.set_palette(self.colours)

    def set_palette(self, colours):
        self.colours = colours
        background = wx.Colour(VIDEO_MATTE) if self.video_stage else colours.well
        self.SetBackgroundColour(background)
        self.hint.SetBackgroundColour(background)
        self.hint.SetForegroundColour(
            wx.Colour("#E2E7F0") if self.video_stage else colours.muted
        )
        self.update_hint_icon()
        self.Refresh()

    def set_video_stage(self, enabled):
        if self.video_stage != enabled:
            self.video_stage = enabled
            self.clock.Stop()
            self.fade = 0.0
            self.set_palette(self.colours)

    def update_hint_icon(self):
        colour = wx.Colour("#CAD4E6") if self.video_stage else self.colours.accent
        self.hint_icon.SetBitmap(icon(self.kind_icon, colour, 32))

    def set_icon(self, glyph):
        if self.kind_icon != glyph:
            self.kind_icon = glyph
            self.update_hint_icon()
            self.Layout()

    def SetBitmap(self, bitmap, animate=False):
        self.bitmap = bitmap
        if not bitmap.IsOk():
            self.clock.Stop()
            self.fade = 0.0
        elif animate and self.motion and not self.video_stage:
            self.fade = time.perf_counter()
            self.clock.Start(16)
        self.hint.Show(not bitmap.IsOk())
        self.hint_icon.Show(not bitmap.IsOk())
        self.Layout()
        self.Refresh()

    def animate(self, event):
        if not self.motion or time.perf_counter() - self.fade >= 0.167:
            self.stop_animation()
        self.Refresh()

    def stop_animation(self):
        self.clock.Stop()
        self.fade = 0.0

    def GetBitmap(self):
        return self.bitmap

    def fit_image(self, image, animate=False):
        if not image or not image.IsOk():
            return
        width, height = self.GetClientSize()
        # 高 DPI 下按物理像素缩放，但保留位图的逻辑显示尺寸。
        dpi = self.GetContentScaleFactor()
        # 视频封面使用与原生播放器相同的视口，避免封面切到视频时缩放。
        inset = 0 if self.video_stage else self.FromDIP(18)
        scale = min(
            (width - inset) * dpi / image.GetWidth(),
            (height - inset) * dpi / image.GetHeight(),
            float("inf") if self.video_stage else 1,
        )
        if scale > 0:
            resized = image.Scale(
                max(1, round(image.GetWidth() * scale)),
                max(1, round(image.GetHeight() * scale)),
                wx.IMAGE_QUALITY_HIGH,
            )
            bitmap = wx.Bitmap(resized)
            bitmap.SetScaleFactor(dpi)
            self.SetBitmap(bitmap, animate=animate)

    def set_hint(self, label):
        self.hint.SetLabel(label)
        self.Layout()

    def draw(self, dc):
        if self.video_stage:
            dc.SetBackground(wx.Brush(self.GetBackgroundColour()))
            dc.Clear()
        else:
            super().draw(dc)
        if self.bitmap.IsOk():
            width, height = self.GetClientSize()
            x = round((width - self.bitmap.GetLogicalWidth()) / 2)
            y = round((height - self.bitmap.GetLogicalHeight()) / 2)
            if not self.fade:
                dc.DrawBitmap(self.bitmap, x, y, True)
                return
            alpha = ease(self.fade, time.perf_counter())
            gc = wx.GraphicsContext.Create(dc)
            if gc:
                gc.BeginLayer(alpha)
                gc.DrawBitmap(
                    self.bitmap,
                    x,
                    y + self.FromDIP(6) * (1 - alpha),
                    self.bitmap.GetLogicalWidth(),
                    self.bitmap.GetLogicalHeight(),
                )
                gc.EndLayer()
            else:
                dc.DrawBitmap(self.bitmap, x, y, True)
