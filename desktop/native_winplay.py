"""使用 Windows Media Foundation 将视频和声音输出到原生窗口。"""

import ctypes as C
from ctypes import wintypes as W


class VariantValue(C.Union):
    _fields_ = [("ticks", C.c_longlong), ("reserved", C.c_uint64 * 2)]


class Position(C.Structure):
    _fields_ = [("type", W.USHORT), ("reserved", W.USHORT * 3), ("value", VariantValue)]


# Windows SDK mfplay.h: MFP_POSITIONTYPE_100NS 是 GUID_NULL，时间单位为 100 纳秒。
TIME_UNIT = (C.c_byte * 16)()
VT_I8 = 20
PLAYING = 2


class WindowsPlayer:
    def __init__(self, surface, path, video, volume):
        create = C.WinDLL("MFPlay.dll").MFPCreateMediaPlayer
        create.argtypes = (
            W.LPCWSTR,
            W.BOOL,
            W.DWORD,
            C.c_void_p,
            W.HWND,
            C.POINTER(C.c_void_p),
        )
        create.restype = W.LONG
        self.pointer = C.c_void_p()
        result = create(
            str(path),
            True,
            0,
            None,
            surface.GetHandle() if video else None,
            C.byref(self.pointer),
        )
        if result < 0 or not self.pointer.value:
            self.close()
            raise OSError(f"系统解码器无法读取此文件（0x{result & 0xFFFFFFFF:08X}）")
        self.volume(volume)

    def call(self, slot, *signature, returns=W.LONG):
        # IMFPMediaPlayer 的 COM 方法顺序由 Windows SDK 定义。
        table = C.cast(self.pointer, C.POINTER(C.POINTER(C.c_void_p)))[0]
        return C.WINFUNCTYPE(returns, C.c_void_p, *signature)(table[slot])

    def play(self):
        return self.call(3)(self.pointer) >= 0

    def pause(self):
        return self.call(4)(self.pointer) >= 0

    def seek(self, milliseconds):
        variant = Position()
        variant.type = VT_I8
        variant.value.ticks = milliseconds * 10000
        return (
            self.call(7, C.c_void_p, C.POINTER(Position))(
                self.pointer, C.byref(TIME_UNIT), C.byref(variant)
            )
            >= 0
        )

    def read_time(self, slot):
        variant = Position()
        result = self.call(slot, C.c_void_p, C.POINTER(Position))(
            self.pointer, C.byref(TIME_UNIT), C.byref(variant)
        )
        return (
            max(0, variant.value.ticks // 10000)
            if result >= 0 and variant.type in (VT_I8, 21)
            else 0
        )

    def position(self):
        return self.read_time(8)

    def duration(self):
        return self.read_time(9)

    def playing(self):
        state = C.c_int()
        return (
            self.call(13, C.POINTER(C.c_int))(self.pointer, C.byref(state)) >= 0
            and state.value == PLAYING
        )

    def volume(self, value):
        self.call(20, C.c_float)(self.pointer, value)

    def refresh(self):
        self.call(32)(self.pointer)

    def close(self):
        if self.pointer.value:
            self.call(38)(self.pointer)
            self.call(2, returns=W.ULONG)(self.pointer)
            self.pointer = C.c_void_p()
