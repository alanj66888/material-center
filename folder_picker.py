"""浏览器源码版的系统文件夹选择器。"""

import ctypes
from ctypes import wintypes
import subprocess
import sys
import threading
import uuid


PICKER_LOCK = threading.Lock()
PICKER_TITLE = "选择素材文件夹"
CLSID_FILE_OPEN_DIALOG = "dc1c5a9c-e88a-4dde-a5a1-60f82a20aef7"
IID_FILE_OPEN_DIALOG = "d57c7288-d4ad-4768-be02-9d969532d960"
FOLDER_OPTIONS = 0x00000020 | 0x00000040 | 0x00000800
SIGDN_FILESYSPATH = 0x80058000
HRESULT_CANCELLED = 0x800704C7


def com_call(instance, slot, restype, types=(), args=()):
    table = ctypes.cast(instance, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
    method = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *types)(table[0][slot])
    return method(instance, *args)


def check_hresult(result):
    if result < 0:
        raise OSError(f"Windows 文件夹选择器失败（0x{result & 0xFFFFFFFF:08X}）")


def choose_windows_folder():
    ole = ctypes.WinDLL("ole32")
    ole.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole.CoInitializeEx.restype = wintypes.LONG
    ole.CoUninitialize.argtypes = []
    ole.CoUninitialize.restype = None
    ole.CoCreateInstance.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole.CoCreateInstance.restype = wintypes.LONG
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole.CoTaskMemFree.restype = None
    clsid, iid = (
        (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le)
        for value in (CLSID_FILE_OPEN_DIALOG, IID_FILE_OPEN_DIALOG)
    )
    dialog, item, path = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    # 每个请求线程单独初始化 COM；系统对话框要求单线程单元。
    check_hresult(ole.CoInitializeEx(None, 2))
    try:
        check_hresult(ole.CoCreateInstance(clsid, None, 1, iid, ctypes.byref(dialog)))
        options = wintypes.DWORD()
        # 槽位按 IModalWindow、IFileDialog、IShellItem 的接口声明顺序。
        check_hresult(
            com_call(
                dialog,
                10,
                wintypes.LONG,
                (ctypes.POINTER(wintypes.DWORD),),
                (ctypes.byref(options),),
            )
        )
        check_hresult(
            com_call(
                dialog,
                9,
                wintypes.LONG,
                (wintypes.DWORD,),
                (options.value | FOLDER_OPTIONS,),
            )
        )
        check_hresult(
            com_call(dialog, 17, wintypes.LONG, (wintypes.LPCWSTR,), (PICKER_TITLE,))
        )
        result = com_call(dialog, 3, wintypes.LONG, (wintypes.HWND,), (None,))
        if result & 0xFFFFFFFF == HRESULT_CANCELLED:
            return ""
        check_hresult(result)
        check_hresult(
            com_call(
                dialog,
                20,
                wintypes.LONG,
                (ctypes.POINTER(ctypes.c_void_p),),
                (ctypes.byref(item),),
            )
        )
        check_hresult(
            com_call(
                item,
                5,
                wintypes.LONG,
                (ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)),
                (SIGDN_FILESYSPATH, ctypes.byref(path)),
            )
        )
        return ctypes.wstring_at(path)
    finally:
        if path:
            ole.CoTaskMemFree(path)
        for interface in (item, dialog):
            if interface:
                com_call(interface, 2, wintypes.ULONG)
        ole.CoUninitialize()


def choose_folder():
    if not PICKER_LOCK.acquire(blocking=False):
        raise ValueError("文件夹选择窗口已打开，请先完成选择或取消。")
    try:
        if sys.platform == "win32":
            return choose_windows_folder()
        if sys.platform != "darwin":
            raise ValueError("当前系统的浏览器版不支持打开系统文件夹选择器。")
        result = subprocess.run(
            [
                "/usr/bin/osascript",
                "-e",
                'tell application "System Events"\nactivate\nset chosenFolder to choose folder with prompt "选择素材文件夹（只建立索引，不移动文件）"\nreturn POSIX path of chosenFolder\nend tell',
            ],
            capture_output=True,
            encoding="utf-8",
            timeout=180,
        )
        if result.returncode:
            if "(-128)" in result.stderr:
                return ""
            raise ValueError("系统文件夹选择器无法打开。" + result.stderr.strip()[:250])
        return result.stdout.rstrip("\r\n")
    finally:
        PICKER_LOCK.release()
