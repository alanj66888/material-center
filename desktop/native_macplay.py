"""通过 AVFoundation 异步播放本机和 NAS 音视频。"""

import ctypes as ct
from functools import lru_cache
from pathlib import Path
import sys


@lru_cache(maxsize=1)
def playback_library():
    bundled = getattr(sys, "_MEIPASS", None)
    directory = (
        Path(bundled)
        if bundled
        else Path(__file__).resolve().parents[1] / ".build/native/mac-arm64/playback"
    )
    path = directory / "libMaterialPlayback.dylib"
    if not path.is_file():
        raise FileNotFoundError(f"未找到系统播放组件：{path}")

    library = ct.CDLL(str(path))
    handle = ct.c_void_p
    for name, result, arguments in (
        ("open", handle, [handle, ct.c_char_p, ct.c_int, ct.c_double]),
        ("close", None, [handle]),
        ("play", None, [handle]),
        ("pause", None, [handle]),
        ("seek", None, [handle, ct.c_int64]),
        ("position", ct.c_int64, [handle]),
        ("duration", ct.c_int64, [handle]),
        ("playing", ct.c_int, [handle]),
        ("failed", ct.c_int, [handle]),
        ("frame_ready", ct.c_int, [handle]),
        ("volume", None, [handle, ct.c_double]),
        ("resize", None, [handle]),
        ("attach", None, [handle, handle]),
    ):
        function = getattr(library, f"material_playback_{name}", None)
        if function is None and name == "attach":
            continue
        function.restype = result
        function.argtypes = arguments
    return library


class MacPlayer:
    def __init__(self, surface, path, video, volume):
        self.library = playback_library()
        self.handle = self.library.material_playback_open(
            surface.GetHandle(), str(path).encode("utf-8"), video, volume
        )
        if not self.handle:
            raise OSError("无法打开系统播放器")

    def play(self):
        self.library.material_playback_play(self.handle)

    def pause(self):
        self.library.material_playback_pause(self.handle)

    def seek(self, milliseconds):
        self.library.material_playback_seek(self.handle, milliseconds)

    def position(self):
        return self.library.material_playback_position(self.handle)

    def duration(self):
        return self.library.material_playback_duration(self.handle)

    def playing(self):
        return bool(self.library.material_playback_playing(self.handle))

    def failed(self):
        return bool(self.library.material_playback_failed(self.handle))

    def first_frame(self):
        return bool(self.library.material_playback_frame_ready(self.handle))

    def volume(self, value):
        self.library.material_playback_volume(self.handle, value)

    def refresh(self):
        self.library.material_playback_resize(self.handle)

    def attach(self, surface):
        window = surface.GetHandle()
        attach = getattr(self.library, "material_playback_attach", None)
        if not self.handle or not window or attach is None:
            return False
        attach(self.handle, window)
        return True

    def close(self):
        if self.handle:
            self.library.material_playback_close(self.handle)
            self.handle = None
