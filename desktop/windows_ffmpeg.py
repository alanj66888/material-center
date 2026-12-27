"""在 Windows 的较快本机盘上复用随包解码器。"""

import ctypes
from ctypes import wintypes
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import threading
import uuid


_stage_lock = threading.Lock()


def seek_penalty(path):
    drive = path.drive
    if len(drive) != 2 or drive[1] != ":":
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                       wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW("\\\\.\\" + drive, 0, 7, None, 3, 0, None)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        return None
    try:
        # 查询设备的寻道开销，卷句柄只用于读属性。
        query = ctypes.create_string_buffer(struct.pack("<III", 7, 0, 0))
        result = ctypes.create_string_buffer(12)
        size = wintypes.DWORD()
        ok = kernel.DeviceIoControl(handle, 0x2D1400, query, len(query), result, len(result), ctypes.byref(size), None)
        return bool(result.raw[8]) if ok and size.value >= 9 else None
    finally:
        kernel.CloseHandle(handle)


def _copy(source, target):
    # 让 Windows 一并保留文件的安全属性和数据流。
    copy = ctypes.WinDLL("kernel32", use_last_error=True).CopyFileW
    copy.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.BOOL]
    if not copy(str(source), str(target), True):
        raise ctypes.WinError(ctypes.get_last_error())


def _verified(path, expected):
    try:
        with path.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest() == expected
    except OSError:
        return False


def _stage(source, local):
    manifest = json.loads(source.with_name("build.json").read_text(encoding="utf-8"))
    expected = manifest.get("binary_sha256")
    if not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected):
        return None
    target = local / "素材屿" / "runtime" / expected / source.name
    if _verified(target, expected):
        return str(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{uuid.uuid4().hex}.tmp")
    try:
        _copy(source, temporary)
        if not _verified(temporary, expected):
            return None
        try:
            temporary.replace(target)
        except OSError:
            # 另一个窗口可能已经完成同版本的复制并打开了它。
            if not _verified(target, expected):
                return None
        return str(target)
    finally:
        temporary.unlink(missing_ok=True)


@cache
def _select(source, local):
    try:
        source, local = source.resolve(), local.resolve()
        if source.drive.casefold() != local.drive.casefold() and seek_penalty(source) is True and seek_penalty(local) is False:
            return _stage(source, local)
    except (OSError, ValueError, AttributeError):
        pass
    return None


def staged_ffmpeg(binary):
    local = os.environ.get("LOCALAPPDATA")
    if sys.platform == "win32" and getattr(sys, "frozen", False) and local:
        try:
            # 同一窗口只校验一次，多个并发流共用结果。
            with _stage_lock:
                return _select(Path(binary), Path(local))
        except OSError:
            pass
    return None


def launch_decoder(arguments, *, staged=None, **options):
    if staged:
        try:
            return subprocess.Popen([staged, *arguments[1:]], **options), True
        except OSError:
            # 本机副本不可执行时保留 Windows 原有执行规则，改用随包路径。
            pass
    return subprocess.Popen(arguments, **options), False
