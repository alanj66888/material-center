"""用系统目录变更通知唤醒标签同步。"""

from contextlib import closing
import ctypes
from ctypes import wintypes
import errno
import math
import os
import select
import stat
import struct
import sys
import threading
import time


class TagNotifications:
    def __init__(self):
        self.condition = threading.Condition()
        self.generation = 0
        self.watchers = {}
        self.waiters = threading.BoundedSemaphore(8)
        self.closed = False

    def cursor(self):
        with self.condition:
            return self.generation

    def notify(self):
        with self.condition:
            self.generation += 1
            self.condition.notify_all()

    def wait(self, after, timeout=2):
        if not self.waiters.acquire(blocking=False):
            return False
        try:
            with self.condition:
                self.condition.wait_for(
                    lambda: self.closed or self.generation != after, timeout
                )
            return True
        finally:
            self.waiters.release()

    def update(self, folders):
        if sys.platform not in {"win32", "darwin"}:
            return False
        wanted = set(folders[:24])
        with self.condition:
            if self.closed:
                return False
            for folder in self.watchers.keys() - wanted:
                self.watchers.pop(folder).set()
            for folder in wanted - self.watchers.keys():
                stop = threading.Event()
                self.watchers[folder] = stop
                threading.Thread(
                    target=self.watch, args=(folder, stop), daemon=True
                ).start()
        return bool(wanted)

    def watch(self, folder, stop):
        mac = sys.platform == "darwin"
        observe = watch_macos if mac else watch_windows
        while not stop.is_set():
            try:
                observe(folder, stop, self.notify)
            except OSError:
                # 目录通知不可用时，客户端仍会按等待超时核对共享记录。
                stop.wait(2 if mac else 15)

    def close(self):
        with self.condition:
            for stop in self.watchers.values():
                stop.set()
            self.watchers.clear()
            self.closed = True
            self.condition.notify_all()


def watch_macos(folder, stop, notify):
    events = folder / "events"
    flags = os.O_EVTONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        descriptor = os.open(events, flags)
        target = events
    except FileNotFoundError:
        # 空库的事件目录在第一次写标签时才会出现，先监听其上级目录。
        descriptor = os.open(folder, flags)
        target = folder
    try:
        with closing(select.kqueue()) as queue:
            name_changed = select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME
            registration = select.kevent(
                descriptor,
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=(
                    name_changed | select.KQ_NOTE_REVOKE | select.KQ_NOTE_WRITE
                    | select.KQ_NOTE_EXTEND | select.KQ_NOTE_ATTRIB | select.KQ_NOTE_LINK
                ),
            )
            queue.control([registration], 0, 0)
            if stop.is_set():
                return
            # 补查注册监听之前发生的变更。
            notify()
            probe_at = time.monotonic() + 2
            while not stop.is_set():
                changes = queue.control(None, 1, 0.5)
                if stop.is_set():
                    return
                if changes:
                    change = changes[0]
                    if (
                        change.flags & (select.KQ_EV_ERROR | select.KQ_EV_EOF)
                        or change.fflags & select.KQ_NOTE_REVOKE
                    ):
                        notify()
                        raise OSError(errno.ENXIO, "共享标签目录监听已中断")
                    if change.fflags & name_changed:
                        # SMB 的子项改名也可能通知到目录，只有目录本身变化才重开。
                        try:
                            same = os.path.samestat(
                                os.fstat(descriptor), os.stat(target, follow_symlinks=False)
                            )
                        except FileNotFoundError:
                            same = False
                        if not same:
                            return
                if target == folder and (changes or time.monotonic() >= probe_at):
                    probe_at = time.monotonic() + 2
                    try:
                        if stat.S_ISDIR(os.stat(events, follow_symlinks=False).st_mode):
                            return
                    except FileNotFoundError:
                        pass
                if changes and not stop.wait(0.035):
                    notify()
    finally:
        os.close(descriptor)


class DirectoryRead(ctypes.Structure):
    _fields_ = [
        ("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
        ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD),
        ("event", wintypes.HANDLE),
    ]


def includes_tag_change(buffer, size, metadata, tags):
    # 缓冲溢出时 Windows 返回零字节，由同步流程核对漏掉的标签变更。
    if not size:
        return True
    offset = 0
    while offset + 12 <= size:
        next_entry, _, length = struct.unpack_from("<III", buffer, offset)
        filename = buffer[offset + 12:offset + 12 + length].decode("utf-16-le", "surrogatepass").casefold()
        if filename in (metadata, tags) or filename.startswith(tags + "\\"):
            return True
        if not next_entry:
            break
        offset += next_entry
    return False


def watch_windows(folder, stop, notify):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle_type = wintypes.HANDLE
    dword = wintypes.DWORD
    boolean = wintypes.BOOL
    pointer = wintypes.LPVOID
    read_pointer = ctypes.POINTER(DirectoryRead)
    size_pointer = ctypes.POINTER(dword)

    def bind(name, result, *arguments):
        function = getattr(kernel, name)
        function.restype, function.argtypes = result, arguments
        return function

    open_dir = bind("CreateFileW", handle_type, wintypes.LPCWSTR, dword, dword, pointer, dword, dword, handle_type)
    create_event = bind("CreateEventW", handle_type, pointer, boolean, boolean, wintypes.LPCWSTR)
    read_changes = bind("ReadDirectoryChangesW", boolean, handle_type, pointer, dword, boolean,
                        dword, size_pointer, read_pointer, pointer)
    get_result = bind("GetOverlappedResult", boolean, handle_type, read_pointer, size_pointer, boolean)
    cancel = bind("CancelIoEx", boolean, handle_type, read_pointer)
    close = bind("CloseHandle", boolean, handle_type)
    wait = bind("WaitForSingleObject", dword, handle_type, dword)
    root = folder.parent.parent
    tags = str(folder.relative_to(root)).casefold()
    metadata = folder.parent.name.casefold()
    path = os.fsdecode(root)
    if not path.startswith("\\\\?\\"):
        path = (
            "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path
        )
    # 只持有支持共享删除的素材库根目录句柄。持有其子目录句柄会挡住根目录改名。
    handle = open_dir(path, 1, 7, None, 3, 0x02000000 | 0x40000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    event = None
    read = DirectoryRead()
    size = dword()
    pending = False
    first = True
    wake_at = None
    # SMB 要求通知缓冲不超过 64 KiB。
    buffer = ctypes.create_string_buffer(32 * 1024)
    try:
        event = create_event(None, True, False, None)
        if not event:
            raise ctypes.WinError(ctypes.get_last_error())
        read.event = event
        while not stop.is_set():
            if not read_changes(handle, buffer, len(buffer), True, 3, None, ctypes.byref(read), None):
                raise ctypes.WinError(ctypes.get_last_error())
            pending = True
            if first:
                # 注册监听后补查它启动前可能发生的变更。
                notify()
                first = False
            while not stop.is_set():
                timeout = 500
                if wake_at is not None:
                    remaining = math.ceil((wake_at - time.monotonic()) * 1000)
                    if remaining <= 0:
                        notify()
                        wake_at = None
                    else:
                        timeout = min(timeout, remaining)
                result = wait(event, timeout)
                if result == 258:
                    continue
                if result != 0:
                    raise ctypes.WinError(ctypes.get_last_error())
                pending = False
                if not get_result(handle, ctypes.byref(read), ctypes.byref(size), False):
                    error = ctypes.get_last_error()
                    if error != 1022:
                        raise ctypes.WinError(error)
                    size.value = 0
                # 忽略普通素材的增删和改名，只处理标签目录中的记录。
                if wake_at is None and includes_tag_change(buffer, size.value, metadata, tags):
                    # 先重挂读取，再等待临时文件改名完成，避免错过合并窗口内的 SMB 通知。
                    wake_at = time.monotonic() + 0.035
                break
    finally:
        if pending:
            cancel(handle, ctypes.byref(read))
            get_result(handle, ctypes.byref(read), ctypes.byref(size), True)
        if event:
            close(event)
        close(handle)
