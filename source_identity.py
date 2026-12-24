"""从目录批量枚举取得可用于核对移动的文件标识。"""

import os
import struct
from typing import NamedTuple

WINDOWS_EPOCH = 116_444_736_000_000_000
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


class WindowsDirectoryEntry(NamedTuple):
    size: int
    created_ns: int
    modified_ns: int
    identity: str | None
    attributes: int


def birth_ns(status):
    exact = getattr(status, "st_birthtime_ns", None)
    if exact is not None:
        return exact
    seconds = getattr(status, "st_birthtime", None)
    if seconds is None and os.name == "nt":
        return status.st_ctime_ns
    return None if seconds is None else round(seconds * 1_000_000_000)


def identity_key(device, number, created):
    if number and created:
        return f"{device:x}:{number:x}:{created:x}"
    return None


def source_identity(status):
    return identity_key(status.st_dev, status.st_ino, birth_ns(status))


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_directory = kernel.CreateFileW
    open_directory.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    open_directory.restype = wintypes.HANDLE
    file_information = kernel.GetFileInformationByHandleEx
    file_information.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
    ]
    file_information.restype = wintypes.BOOL
    close_directory = kernel.CloseHandle
    close_directory.argtypes = [wintypes.HANDLE]
    close_directory.restype = wintypes.BOOL

    FILE_LIST_DIRECTORY = 1
    FILE_READ_ATTRIBUTES = 0x80
    SHARE_ALL = 7
    OPEN_EXISTING = 3
    DIRECTORY_NO_FOLLOW = 0x02200000
    FILE_BASIC_INFO = 0
    FILE_ID_INFO = 18
    FILE_ID_EXTD_DIRECTORY_INFO = 19
    FILE_ID_BOTH_DIRECTORY_RESTART_INFO = 11
    FILE_ID_BOTH_DIRECTORY_INFO = 10
    ERROR_NO_MORE_FILES = 18
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    DIRECTORY_RECORD = struct.Struct("<II6q2I")


def windows_directory_handle(directory, access):
    path = str(directory)
    if path.startswith("\\\\") and not path.startswith("\\\\?\\"):
        path = "\\\\?\\UNC\\" + path[2:]
    elif not path.startswith("\\\\?\\"):
        path = "\\\\?\\" + path
    return open_directory(
        path, access, SHARE_ALL, None,
        OPEN_EXISTING, DIRECTORY_NO_FOLLOW, None,
    )


def directory_source_identity(directory):
    if os.name != "nt":
        return source_identity(directory.lstat())
    handle = windows_directory_handle(directory, FILE_READ_ATTRIBUTES)
    if handle == INVALID_HANDLE or handle is None:
        return None
    try:
        buffer = ctypes.create_string_buffer(40)
        if not file_information(handle, FILE_ID_INFO, buffer, len(buffer)):
            return None
        device, low, high = struct.unpack_from("<QQQ", buffer)
        if not file_information(handle, FILE_BASIC_INFO, buffer, len(buffer)):
            return None
        (created,) = struct.unpack_from("<q", buffer)
        if created:
            return identity_key(device, low | (high << 64), (created - WINDOWS_EPOCH) * 100)
    finally:
        close_directory(handle)


def windows_directory_entries(directory):
    """一次枚举返回目录条目的文件编号、属性和时间戳。失败时由调用方回退。"""
    if os.name != "nt":
        return None
    handle = windows_directory_handle(directory, FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES)
    if handle == INVALID_HANDLE or handle is None:
        return None
    try:
        buffer = ctypes.create_string_buffer(65_536)
        if not file_information(handle, FILE_ID_INFO, buffer, len(buffer)):
            return None
        device = struct.unpack_from("<Q", buffer)[0]
        info_class = FILE_ID_EXTD_DIRECTORY_INFO
        id_offset, name_offset = 72, 88
        entries = {}
        while True:
            if not file_information(handle, info_class, buffer, len(buffer)):
                if ctypes.get_last_error() == ERROR_NO_MORE_FILES:
                    return entries
                if info_class != FILE_ID_EXTD_DIRECTORY_INFO or entries:
                    return None
                # 部分 SMB 卷只支持 64 位的目录文件编号。
                info_class = FILE_ID_BOTH_DIRECTORY_RESTART_INFO
                id_offset, name_offset = 96, 104
                continue
            if info_class == FILE_ID_BOTH_DIRECTORY_RESTART_INFO:
                info_class = FILE_ID_BOTH_DIRECTORY_INFO
            offset = 0
            while True:
                if offset + name_offset > len(buffer):
                    return None
                step, _, created, _, modified, _, size, _, attributes, name_bytes = (
                    DIRECTORY_RECORD.unpack_from(buffer, offset)
                )
                start = offset + name_offset
                end = start + name_bytes
                if name_bytes % 2 or end > len(buffer) or (
                    step and (offset + step < end or offset + step >= len(buffer))
                ):
                    return None
                name = buffer[start:end].decode("utf-16-le", errors="surrogatepass")
                number = int.from_bytes(buffer[offset + id_offset:start], "little")
                created_ns = (created - WINDOWS_EPOCH) * 100
                identity = None if not created or attributes & FILE_ATTRIBUTE_REPARSE_POINT else identity_key(device, number, created_ns)
                entries[name] = WindowsDirectoryEntry(size, created_ns, (modified - WINDOWS_EPOCH) * 100, identity, attributes)
                if not step:
                    break
                offset += step
    finally:
        close_directory(handle)
