"""通过操作系统连接 SMB，只保存共享地址。"""

import ctypes as ct
from dataclasses import dataclass
import errno
from functools import lru_cache
from ipaddress import IPv6Address
import os
from pathlib import Path
import re
import sys
from urllib.parse import quote, unquote, urlsplit


UTF8 = 0x08000100


class ConnectionCancelled(Exception):
    pass


@dataclass(frozen=True)
class SMBAddress:
    host: str
    parts: tuple
    port: int | None = None

    @property
    def volume(self):
        return SMBAddress(self.host, self.parts[:1], self.port)

    @property
    def url(self):
        authority = f"[{self.host}]" if ":" in self.host else self.host
        if self.port:
            authority += f":{self.port}"
        return "smb://" + authority + "/" + "/".join(quote(part, safe="") for part in self.parts)

    @property
    def volume_identity(self):
        return self.host, self.port, self.parts[0].casefold()


def smb_address(value, *, system=False):
    if not isinstance(value, str) or len(value) > 4096 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("SMB 地址无效。")
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        raise ValueError("请输入完整的共享地址，例如 smb://NAS/素材库。") from None
    if not system and (parsed.username is not None or parsed.password is not None):
        raise ValueError("请从地址删除账号或密码，登录由 macOS 处理。")
    try:
        host = parsed.hostname
        if parsed.scheme != "smb" or not host or parsed.query or parsed.fragment:
            raise ValueError
        if ":" in host:
            host = IPv6Address(host).compressed
        else:
            host = host.encode("idna").decode("ascii").lower().rstrip(".")
            if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", host):
                raise ValueError
        port = parsed.port
        if port == 0:
            raise ValueError
        encoded = parsed.path[1:].removesuffix("/") if parsed.path.startswith("/") else ""
        parts = tuple(unquote(part, errors="strict") for part in encoded.split("/"))
        if any(
            part in {"", ".", ".."} or any(
                char in {"/", "\\", ":"} or ord(char) < 32 or ord(char) == 127
                for char in part
            )
            for part in parts
        ):
            raise ValueError
    except (ValueError, UnicodeError):
        raise ValueError("请输入完整的共享地址，例如 smb://NAS/素材库。") from None
    return SMBAddress(host, parts, port if port != 445 else None)


def mounted_folder(mountpoint, parts):
    base = Path(mountpoint).resolve(strict=True)
    candidate = base.joinpath(*parts).resolve(strict=True)
    if not candidate.is_relative_to(base):
        raise ValueError("所选子文件夹指向共享目录以外的位置。")
    with os.scandir(candidate):
        pass
    return str(candidate)


class MacSMB:
    def __init__(self):
        self.cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.netfs = ct.CDLL("/System/Library/Frameworks/NetFS.framework/NetFS")
        ptr, index, boolean = ct.c_void_p, ct.c_long, ct.c_ubyte
        for lib, name, result, arguments in (
            (self.cf, "CFRelease", None, [ptr]),
            (self.cf, "CFURLCreateWithBytes", ptr, [ptr, ct.c_char_p, index, ct.c_uint32, ptr]),
            (self.cf, "CFURLGetString", ptr, [ptr]),
            (self.cf, "CFURLCopyFileSystemPath", ptr, [ptr, index]),
            (self.cf, "CFURLCopyResourcePropertyForKey", boolean, [ptr, ptr, ct.POINTER(ptr), ptr]),
            (self.cf, "CFStringCreateWithCString", ptr, [ptr, ct.c_char_p, ct.c_uint32]),
            (self.cf, "CFStringGetLength", index, [ptr]),
            (self.cf, "CFStringGetMaximumSizeForEncoding", index, [index, ct.c_uint32]),
            (self.cf, "CFStringGetCString", boolean, [ptr, ct.c_char_p, index, ct.c_uint32]),
            (self.cf, "CFArrayGetCount", index, [ptr]),
            (self.cf, "CFArrayGetValueAtIndex", ptr, [ptr, index]),
            (self.cf, "CFDictionaryCreateMutable", ptr, [ptr, index, ptr, ptr]),
            (self.cf, "CFDictionarySetValue", None, [ptr, ptr, ptr]),
            (self.netfs, "NetFSCopyURLForRemountingVolume", ptr, [ptr]),
            (self.netfs, "NetFSMountURLSync", ct.c_int, [ptr] * 6 + [ct.POINTER(ptr)]),
        ):
            function = getattr(lib, name)
            function.restype = result
            function.argtypes = arguments

    def url(self, value):
        encoded = value.encode("utf-8")
        result = self.cf.CFURLCreateWithBytes(None, encoded, len(encoded), UTF8, None)
        if not result:
            raise ValueError("macOS 无法读取该连接地址。")
        return result

    def string(self, reference):
        length = self.cf.CFStringGetLength(reference)
        capacity = self.cf.CFStringGetMaximumSizeForEncoding(length, UTF8) + 1
        buffer = ct.create_string_buffer(capacity)
        if not self.cf.CFStringGetCString(reference, buffer, capacity, UTF8):
            raise ValueError("macOS 返回了无法读取的目录路径。")
        return buffer.value.decode("utf-8")

    def mount_location(self, path):
        local = Path(path).resolve(strict=True)
        item = self.url(local.as_uri())
        volume = ct.c_void_p()
        address = mountpoint = None
        try:
            key = ct.c_void_p.in_dll(self.cf, "kCFURLVolumeURLKey")
            if not self.cf.CFURLCopyResourcePropertyForKey(item, key, ct.byref(volume), None):
                return None
            address = self.netfs.NetFSCopyURLForRemountingVolume(volume)
            if not address:
                return None
            raw = self.string(self.cf.CFURLGetString(address))
            try:
                remote = smb_address(raw, system=True)
            except ValueError:
                return None
            mountpoint = self.cf.CFURLCopyFileSystemPath(volume, 0)
            if not mountpoint:
                return None
            base = Path(self.string(mountpoint)).resolve(strict=True)
            relative = local.relative_to(base).parts
            return smb_address(SMBAddress(remote.host, (*remote.parts, *relative), remote.port).url)
        finally:
            for reference in (mountpoint, address, volume, item):
                if reference:
                    self.cf.CFRelease(reference)

    def mount(self, address, *, interactive=True, known_volume=None):
        url = self.url(address.volume.url)
        points = ct.c_void_p()
        options = key = value = None
        try:
            keys = ct.addressof(ct.c_char.in_dll(self.cf, "kCFTypeDictionaryKeyCallBacks"))
            values = ct.addressof(ct.c_char.in_dll(self.cf, "kCFTypeDictionaryValueCallBacks"))
            options = self.cf.CFDictionaryCreateMutable(None, 0, keys, values)
            key = self.cf.CFStringCreateWithCString(None, b"UIOption", UTF8)
            value = self.cf.CFStringCreateWithCString(None, b"AllowUI" if interactive else b"NoUI", UTF8)
            if not options or not key or not value:
                raise ValueError("macOS 无法打开共享连接。")
            self.cf.CFDictionarySetValue(options, key, value)
            status = self.netfs.NetFSMountURLSync(url, None, None, None, options, None, ct.byref(points))
            if status in (-128, errno.ECANCELED):
                raise ConnectionCancelled()
            if status not in (0, errno.EEXIST):
                raise OSError(f"无法连接 SMB 共享（macOS 错误 {status}）。")
            candidates = [
                self.string(self.cf.CFArrayGetValueAtIndex(points, index))
                for index in range(self.cf.CFArrayGetCount(points))
            ] if points else []
        finally:
            for reference in (points, value, key, options, url):
                if reference:
                    self.cf.CFRelease(reference)
        if not candidates and status == errno.EEXIST:
            expected = known_volume or address.volume
            for entry in Path("/Volumes").iterdir():
                try:
                    observed = self.mount_location(entry)
                    if observed and observed.volume_identity == expected.volume_identity:
                        candidates.append(entry)
                        break
                except (OSError, ValueError):
                    continue
        if not candidates:
            raise OSError("macOS 未返回共享目录的位置，请重试连接。")
        for point in candidates:
            path = mounted_folder(point, address.parts[1:])
            mounted = self.mount_location(path)
            if mounted and mounted.volume.parts[0].casefold() == address.volume.parts[0].casefold():
                return path, mounted
        raise OSError("macOS 返回了无法确认的 SMB 共享目录。")


@lru_cache(maxsize=1)
def mac_smb():
    return MacSMB()


def same_location(observed, saved):
    return (
        observed is not None and observed.volume_identity == saved.volume_identity
        and observed.parts[1:] == saved.parts[1:]
    )


def require_saved_share(root):
    # 有些旧索引和测试数据库只包含路径列。
    if sys.platform == "darwin" and "smb_location" in root.keys() and root["smb_location"]:
        saved = smb_address(root["smb_location"])
        if not same_location(mac_smb().mount_location(root["path"]), saved):
            raise ValueError("此路径上的 SMB 共享已变化，请从素材库重试连接。")
