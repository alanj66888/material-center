"""快速预览中的原生播放器和播放控件。"""

import sys
import time
import uuid

import wx

from desktop.native_backend import H264_COPY_PIXEL_FORMATS
from desktop.native_style import MAC, VIDEO_MATTE, WINDOWS, button


class CocoaPlayer:
    def __init__(self, surface, path, video, volume, state_changed):
        import wx.media as media

        self.media = media
        self.surface = surface
        self.control = media.MediaCtrl()
        self.loaded = False
        self.level = volume
        self.state_changed = state_changed
        if not self.control.Create(surface, style=media.MC_NO_AUTORESIZE):
            self.control.Destroy()
            raise OSError("无法打开系统播放器")
        self.control.Bind(media.EVT_MEDIA_LOADED, self.on_loaded)
        self.control.Bind(media.EVT_MEDIA_STATECHANGED, self.on_state)
        self.control.Show(video)
        self.refresh()
        location = str(path)
        load = self.control.LoadURI if location.startswith("http://127.0.0.1:") else self.control.Load
        if not load(location):
            self.close()
            raise OSError("系统不支持此编码")

    def on_loaded(self, event):
        self.loaded = True
        self.volume(self.level)
        self.play()
        self.state_changed()

    def on_state(self, event):
        self.state_changed()

    def play(self):
        return self.control.Play()

    def pause(self):
        return self.control.Pause()

    def seek(self, milliseconds):
        return self.control.Seek(milliseconds) >= 0

    def position(self):
        return max(0, self.control.Tell()) if self.loaded else 0

    def duration(self):
        return max(0, self.control.Length()) if self.loaded else 0

    def playing(self):
        return self.loaded and self.control.GetState() == self.media.MEDIASTATE_PLAYING

    def volume(self, value):
        self.level = value
        if self.loaded:
            self.control.SetVolume(value)

    def refresh(self):
        self.control.SetSize(self.surface.GetClientSize())

    def attach(self, surface):
        if not self.control.Reparent(surface):
            return False
        self.surface = surface
        self.refresh()
        return True

    def close(self):
        self.control.Unbind(self.media.EVT_MEDIA_LOADED)
        self.control.Unbind(self.media.EVT_MEDIA_STATECHANGED)
        if self.loaded:
            self.control.Stop()
        self.control.Destroy()


def create_player(surface, path, video, volume, state_changed):
    if MAC:
        from desktop.native_macplay import MacPlayer

        try:
            return MacPlayer(surface, path, video, volume)
        except FileNotFoundError:
            if getattr(sys, "frozen", False):
                raise
            # 源码直接启动且未构建播放组件时，沿用系统的 wx 播放控件。
            return CocoaPlayer(surface, path, video, volume, state_changed)
    from desktop.native_winplay import WindowsPlayer

    return WindowsPlayer(surface, path, video, volume)


def time_label(milliseconds):
    seconds = max(0, milliseconds) // 1000
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return (
        f"{hours:d}:{minutes:02d}:{seconds:02d}"
        if hours
        else f"{minutes:d}:{seconds:02d}"
    )


class PlaybackView:
    def __init__(self, dialog, picture, stage, layout, *, compact=False, activate=None):
        self.dialog, self.picture, self.stage = dialog, picture, stage
        self.stage.SetBackgroundColour(wx.Colour(VIDEO_MATTE))
        self.stage.SetMinSize(picture.GetMinSize())
        self.activate = activate
        self.playback = None
        self.panel = wx.Panel(dialog)
        self.panel.Hide()
        controls = wx.BoxSizer(wx.HORIZONTAL)
        self.play_button = button(self.panel, "播放")
        self.play_button.SetMinSize(dialog.FromDIP(wx.Size(66, 32)))
        self.seekbar = wx.Slider(self.panel, minValue=0, maxValue=1000)
        self.seekbar.SetName("播放进度")
        self.seekbar.SetMinSize(dialog.FromDIP(wx.Size(48, -1)))
        self.clock_label = wx.StaticText(self.panel, label="0:00 / 0:00")
        self.volume = wx.Slider(self.panel, value=70, minValue=0, maxValue=100)
        self.volume.SetName("播放音量")
        self.volume.SetToolTip("音量")
        self.volume.SetMinSize(dialog.FromDIP(wx.Size(70, -1)))
        volume_label = wx.StaticText(self.panel, label="音量")
        self.note = wx.StaticText(
            self.panel, label="", style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE
        )
        gap = dialog.FromDIP(8)
        for control, grow in (
            (self.play_button, 0),
            (self.seekbar, 1),
            (self.clock_label, 0),
        ):
            controls.Add(control, grow, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, gap)
        section = wx.BoxSizer(wx.VERTICAL)
        section.Add(controls, 0, wx.EXPAND)
        volume_row = wx.BoxSizer(wx.HORIZONTAL) if compact else controls
        volume_row.Add(volume_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, gap)
        volume_row.Add(self.volume, 1 if compact else 0, wx.ALIGN_CENTER_VERTICAL)
        if compact:
            section.Add(volume_row, 0, wx.EXPAND | wx.TOP, dialog.FromDIP(4))
        section.Add(self.note, 0, wx.EXPAND | wx.TOP, dialog.FromDIP(4))
        self.panel.SetSizer(section)
        layout.Add(
            self.panel,
            0,
            wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
            dialog.FromDIP(12),
        )
        for control, event, action in (
            (self.play_button, wx.EVT_BUTTON, "toggle"),
            (self.seekbar, wx.EVT_SCROLL_THUMBTRACK, "scrubbing"),
            (self.seekbar, wx.EVT_SCROLL_THUMBRELEASE, "end_scrub"),
            (self.seekbar, wx.EVT_SLIDER, "seek_action"),
            (self.volume, wx.EVT_SLIDER, "change_volume"),
            (self.stage, wx.EVT_SIZE, "stage_size"),
        ):
            self.bind(control, event, action)
        if WINDOWS:
            self.bind(self.stage, wx.EVT_PAINT, "stage_paint")

    def bind(self, control, event, action):
        def invoke(event):
            if self.playback is not None:
                getattr(self.playback, action)(event)
            else:
                event.Skip()

        control.Bind(event, invoke)


class Playback:
    def __init__(self, view, lane, service, *, readable=None):
        self.view = view
        view.playback = self
        self.lane, self.service = lane, service
        self.readable = readable or (lambda row: True)
        self.client = uuid.uuid4().hex + ":player"
        self.focused = self.armed = False
        self.row = None
        self.key = None
        self.player = None
        self.generation = 0
        self.started = 0
        self.ready = False
        self.proxy = False
        self.mode = "original"
        self.lease = None
        self.dragging = False
        self.last_position = 0
        self.duration = 0
        self.timeline_offset = 0
        self.resume_at = None
        self.restoring_since = None
        self.pending_seek = None
        self.wants_play = True
        self.clock = wx.PyTimer(self.tick)

    @staticmethod
    def asset_key(row):
        return row["id"], row["path"], row["modified"], row["size"]

    def matches(self, row):
        return bool(row and self.key == self.asset_key(row))

    def move_to(self, view):
        old = self.view
        if old is view:
            return True
        if self.player is not None and self.row["kind"] == "video":
            attach = getattr(self.player, "attach", None)
            if not attach or not attach(view.stage):
                return False
        video = old.stage.IsShown()
        view.volume.SetValue(old.volume.GetValue())
        view.play_button.SetLabel(old.play_button.GetLabel())
        view.play_button.Enable(old.play_button.IsEnabled())
        view.seekbar.Enable(old.seekbar.IsEnabled())
        view.seekbar.SetValue(old.seekbar.GetValue())
        view.clock_label.SetLabel(old.clock_label.GetLabel())
        view.note.SetLabel(old.note.GetLabel())
        view.note.SetToolTip(old.note.GetToolTipText())
        view.picture.set_video_stage(self.row["kind"] == "video")
        view.picture.set_icon(self.row["kind"])
        view.picture.set_hint(old.picture.hint.GetLabel())
        old.playback = None
        old.stage.Hide()
        old.picture.Show()
        old.panel.Hide()
        old.dialog.Layout()
        self.view = view
        view.playback = self
        self.dragging = False
        view.stage.Show(video)
        view.picture.Show(not video)
        view.panel.Show()
        view.dialog.Layout()
        if self.player is not None:
            self.player.refresh()
        return True

    def set_playing(self, playing):
        self.wants_play = playing
        if self.player and self.ready:
            if playing:
                if self.ended():
                    self.seek_to(0)
                if self.player:
                    self.player.play()
            else:
                self.player.pause()
            self.tick()

    def ended(self):
        status = self.stream_status()
        return (
            not self.player.playing() and (not status or status["complete"])
            and self.duration > 0 and self.last_position >= self.duration - 100
        )

    def stop_engine(self, *, invalid=False):
        self.clock.Stop()
        if self.player is not None:
            self.player.close()
            self.player = None
        service = self.service()
        if self.lease:
            if service and service.streams is not None:
                service.streams.release(self.lease, invalid=invalid)
            self.lease = None
        self.view.stage.Hide()
        self.view.picture.Show()
        self.ready = False

    def clear(self):
        self.generation += 1
        self.row = self.key = None
        self.armed = False
        self.stop_engine()
        self.view.panel.Hide()
        service = self.service()
        if service and self.focused:
            service.playback_focus(self.client, [])
        self.focused = False
        self.view.picture.set_video_stage(False)
        self.view.picture.set_icon("image")
        self.view.dialog.Layout()

    def show(self, row, *, autoplay=True):
        media = row["kind"] in {"audio", "video"}
        key = self.asset_key(row)
        if key == self.key:
            if autoplay and self.armed:
                self.begin()
            return
        self.clear()
        if not media:
            return
        self.row, self.key = row, key
        self.armed = True
        self.last_position = self.duration = 0
        self.timeline_offset = 0
        self.resume_at = self.restoring_since = self.pending_seek = None
        self.dragging = False
        self.proxy = False
        self.view.picture.set_video_stage(row["kind"] == "video")
        self.view.picture.set_icon("audio" if row["kind"] == "audio" else "video")
        self.view.picture.set_hint(
            "点播放试听" if row["kind"] == "audio" else "点播放查看视频"
        )
        self.view.panel.Show()
        self.view.play_button.SetLabel("播放")
        self.view.play_button.Enable()
        self.view.seekbar.Disable()
        self.view.seekbar.SetValue(0)
        self.view.clock_label.SetLabel("0:00 / 0:00")
        self.view.note.SetLabel("")
        self.view.note.UnsetToolTip()
        self.view.dialog.Layout()
        if autoplay:
            self.begin()

    def stop_and_arm(self):
        if self.row and not self.armed:
            row = self.row
            self.clear()
            self.show(row, autoplay=False)

    def begin(self):
        if not self.armed or not self.row:
            return
        if self.view.activate:
            self.view.activate()
        row = self.row
        self.armed = False
        self.mode = "original"
        self.proxy = False
        self.timeline_offset = 0
        self.resume_at = self.restoring_since = self.pending_seek = None
        self.wants_play = True
        self.duration = self.last_position = 0
        self.view.seekbar.Disable()
        self.view.seekbar.SetValue(0)
        self.show_time(0)
        self.view.play_button.SetLabel("播放")
        self.view.play_button.Disable()
        self.view.picture.set_hint(
            "正在打开音频…" if row["kind"] == "audio" else "正在打开视频…"
        )
        self.view.note.SetLabel("正在打开原文件…")
        generation = self.generation
        service = self.service()
        if not service:
            self.failure("播放器尚未就绪，请重试。")
            return
        self.focused = True
        service.playback_focus(self.client, [row["id"]])
        readable = self.readable(row)
        self.lane.submit(
            lambda: service.playback_source(row, readable=readable),
            lambda plan, error: self.source_ready(generation, plan, error),
        )

    def source_ready(self, generation, plan, error):
        if generation != self.generation:
            service = self.service()
            if plan and plan.get("lease") and service and service.streams is not None:
                service.streams.release(plan["lease"])
            return
        if error:
            self.failure(str(error))
            return
        self.mode = plan.get("mode", "original")
        self.lease = plan.get("lease")
        self.timeline_offset = plan.get("offset_ms", 0)
        self.proxy = self.mode != "original"
        if self.lease:
            self.view.note.SetLabel("正在定位播放片段…" if self.resume_at is not None else "正在准备播放片段…")
        elif self.proxy:
            self.view.note.SetLabel("正在读取本机预览缓存…")
        self.load(plan["path"])

    def load(self, path):
        generation = self.generation
        self.restoring_since = None

        def state_changed():
            if generation == self.generation:
                wx.CallAfter(self.tick)

        if MAC and self.row["kind"] == "video":
            self.view.stage.SetSize(self.view.picture.GetSize())
        try:
            self.player = create_player(
                self.view.stage,
                path,
                self.row["kind"] == "video",
                self.view.volume.GetValue() / 100 if self.resume_at is None and self.wants_play else 0,
                state_changed,
            )
        except (OSError, RuntimeError) as error:
            self.try_compatible(str(error))
            return
        self.started = time.monotonic()
        self.clock.Start(40)
        self.tick()

    def try_compatible(self, reason):
        previous = self.mode
        if self.ready:
            self.resume_at = self.pending_seek[0] if self.pending_seek else self.last_position
        self.pending_seek = None
        self.generation += 1
        self.stop_engine(invalid=True)
        service = self.service()
        generation, row = self.generation, self.row
        if (
            not service or not row or previous == "file" or not self.readable(row)
            or not service.backend.CACHED_CAPABILITIES["ffmpeg"]
        ):
            self.failure(reason)
            return
        if service.streams is None or previous not in {"original", "stream-copy"}:
            self.try_compatible_file(service, row, generation)
            return
        self.prepare_stream(service, row, allow_copy=previous == "original" and self.resume_at is None)

    def prepare_stream(self, service, row, *, allow_copy=False):
        offset = self.resume_at or 0
        mode = self.mode = "stream-audio" if row["kind"] == "audio" else "stream-encode"
        generation = self.generation
        self.view.picture.set_hint("正在准备分段预览…")
        self.view.note.SetLabel("正在定位播放片段…" if self.resume_at is not None else "正在准备播放片段…")

        def stream():
            if generation != self.generation:
                return None
            if mode == "stream-audio":
                return service.playback_stream(row, mode, offset_ms=offset)
            metadata = {} if offset else service.information(row, readable=False)
            if (
                allow_copy and metadata.get("codec") == "h264"
                and metadata.get("pixel_format") in H264_COPY_PIXEL_FORMATS
            ):
                selected_mode = "stream-copy"
            else:
                selected_mode = mode
            return service.playback_stream(
                row, selected_mode, copy_audio=metadata.get("audio_codec") == "aac", offset_ms=offset
            )

        def ready(plan, error):
            if generation != self.generation or plan:
                self.source_ready(generation, plan, error)
            else:
                self.try_compatible_file(service, row, generation)

        self.lane.submit(stream, ready)

    def try_compatible_file(self, service, row, generation):
        self.mode = "file"
        self.view.seekbar.Disable()
        self.view.picture.set_hint("正在准备兼容预览…")
        self.view.note.SetLabel("正在后台生成兼容预览…")

        def delivered(future):
            if generation != self.generation:
                return
            try:
                plan = {"path": future.result(), "mode": "file"}
            except Exception as error:
                wx.CallAfter(self.source_ready, generation, None, error)
            else:
                wx.CallAfter(self.source_ready, generation, plan, None)

        def queued(future, error):
            if generation != self.generation:
                return
            if error:
                self.failure(str(error))
            else:
                future.add_done_callback(delivered)

        # 提交后立即释放准备来源的工作队列，切片时即可打开下一个原文件。
        self.lane.submit(lambda: service.queue_playback_copy(row, self.client), queued)

    def failure(self, reason):
        self.stop_engine()
        self.armed = self.row is not None
        self.view.play_button.SetLabel("重试")
        self.view.play_button.Enable(self.armed)
        self.view.seekbar.Disable()
        self.view.picture.set_hint(
            "无法播放此回收站素材"
            if getattr(self.view.dialog, "readonly", False)
            else "无法播放，可打开原文件"
        )
        self.view.note.SetLabel(reason)
        self.view.note.SetToolTip(reason)

    def stream_status(self):
        service = self.service()
        if self.lease and service and service.streams is not None:
            return service.streams.status(self.lease)

    def restore_position(self, player, position, duration):
        if self.resume_at is None:
            if not self.wants_play:
                player.pause()
            return True
        target = max(0, self.resume_at - self.timeline_offset)
        if duration:
            target = min(target, max(0, duration - 100))
        if target:
            if self.restoring_since is None:
                # 播放器打开时默认启动。兼容文件先定位，再解除静音。
                player.pause()
                self.restoring_since = time.monotonic()
                if player.seek(target) is False:
                    self.try_compatible("兼容播放器无法恢复原播放位置")
                return False
            if abs(position - target) > 240:
                if time.monotonic() - self.restoring_since > 4:
                    self.try_compatible("兼容播放器暂未恢复原播放位置")
                return False
        if not self.wants_play:
            player.pause()
        elif self.restoring_since is not None:
            player.play()
        self.resume_at = self.restoring_since = None
        return True

    def tick(self, event=None):
        player = self.player
        if player is None:
            return
        status = self.stream_status()
        failed = getattr(player, "failed", None)
        if (failed and failed()) or (status and status["failed"]):
            self.try_compatible("系统解码器停止播放" if self.ready else "系统解码器无法打开此素材")
            return
        native_duration = player.duration()
        native_position = player.position()
        position = self.timeline_offset + native_position
        source_duration = status["duration_ms"] if status else 0
        duration = source_duration or max(self.duration, self.timeline_offset + native_duration)
        playing = player.playing()
        if not self.ready:
            first_frame = getattr(player, "first_frame", None)
            if self.row["kind"] == "video":
                has_started = first_frame() if first_frame else native_position > 0
            else:
                has_started = playing or native_position > 0
            if not has_started and self.restoring_since is None:
                if time.monotonic() - self.started > (12 if self.lease else 4):
                    self.try_compatible("系统解码器没有开始播放")
                return
            if not self.restore_position(player, native_position, native_duration):
                return
            self.ready = True
            self.clock.Start(125)
            player.volume(self.view.volume.GetValue() / 100)
            self.view.play_button.Enable()
            self.view.seekbar.Enable(duration > 0)
            if self.row["kind"] == "video":
                self.view.picture.Hide()
                self.view.stage.Show()
                self.view.dialog.Layout()
                player.refresh()
            else:
                self.view.picture.set_hint("音频预览")
            self.view.note.SetLabel("分段兼容播放" if self.lease else "正在使用兼容缓存" if self.proxy else "")
            self.view.note.UnsetToolTip()
        if self.duration != duration:
            self.duration = duration
            self.view.seekbar.Enable(duration > 0)
        self.last_position = position
        if self.pending_seek:
            target, started = self.pending_seek
            if abs(target - position) <= 240 or time.monotonic() - started > 4:
                self.pending_seek = None
            else:
                position = target
        if duration and not self.dragging:
            self.view.seekbar.SetValue(round(1000 * min(position, duration) / duration))
        if not self.dragging:
            self.show_time(position)
        ended = not playing and (not status or status["complete"]) and duration > 0 and position >= duration - 100
        label = "暂停" if self.wants_play and not ended else "播放"
        if self.view.play_button.GetLabel() != label:
            self.view.play_button.SetLabel(label)

    def show_time(self, position):
        label = f"{time_label(position)} / {time_label(self.duration)}"
        if self.view.clock_label.GetLabel() != label:
            self.view.clock_label.SetLabel(label)
            self.view.panel.Layout()

    def toggle(self, event=None):
        if self.armed:
            self.begin()
        elif self.ready and self.player:
            self.set_playing(not self.wants_play or self.ended())

    def scrubbing(self, event):
        self.dragging = True
        self.show_time(self.scaled_position())
        event.Skip()

    def scaled_position(self):
        return round(self.duration * self.view.seekbar.GetValue() / 1000)

    def end_scrub(self, event):
        self.dragging = False
        self.seek_action()

    def seek_action(self, event=None):
        if self.duration and not self.dragging:
            self.seek_to(self.scaled_position())

    def seek_to(self, position):
        position = min(max(0, position), self.duration)
        status = self.stream_status()
        preparing = not self.ready and self.resume_at is not None and self.mode.startswith("stream-")
        if preparing or (self.ready and status and (
            position < self.timeline_offset
            or (not status["complete"] and position >= self.timeline_offset + status["available_ms"])
        )):
            # 从最后一小段开始解码，避免在文件末尾请求空片段。
            position = min(position, max(0, self.duration - 100))
            service = self.service()
            if position == self.resume_at or not service or not self.row or not self.readable(self.row):
                return
            self.resume_at = position
            self.pending_seek = None
            self.generation += 1
            self.stop_engine()
            self.view.play_button.Disable()
            self.show_time(position)
            self.prepare_stream(service, self.row)
        elif self.ready and self.player and (not self.pending_seek or position != self.pending_seek[0]):
            if self.player.seek(position - self.timeline_offset) is not False:
                self.pending_seek = position, time.monotonic()
                self.show_time(position)

    def change_volume(self, event):
        if self.player and self.ready:
            self.player.volume(self.view.volume.GetValue() / 100)

    def stage_size(self, event):
        event.Skip()
        if self.player and self.ready:
            self.player.refresh()

    def stage_paint(self, event):
        dc = wx.PaintDC(self.view.stage)
        if self.player and self.ready:
            self.player.refresh()
        else:
            dc.SetBackground(wx.Brush(self.view.stage.GetBackgroundColour()))
            dc.Clear()
