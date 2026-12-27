"""用当前系统账户的凭据设施保护本机模型密钥。"""

import ctypes as c
import sys
import uuid


def _dpapi(value, *, decrypt):
    class Blob(c.Structure):
        _fields_ = [("size", c.c_uint32), ("data", c.c_void_p)]

    api = c.WinDLL("crypt32")
    kernel = c.WinDLL("kernel32")
    reader = c.create_string_buffer(value)
    source, result = Blob(len(value), c.addressof(reader)), Blob()
    operation = api.CryptUnprotectData if decrypt else api.CryptProtectData
    operation.argtypes = [c.POINTER(Blob), c.c_void_p, c.c_void_p, c.c_void_p, c.c_void_p,
                          c.c_uint32, c.POINTER(Blob)]
    operation.restype = c.c_int
    kernel.LocalFree.argtypes = [c.c_void_p]
    kernel.LocalFree.restype = c.c_void_p
    if not operation(c.byref(source), None, None, None, None, 1, c.byref(result)):
        raise ValueError("无法使用当前 Windows 账户访问模型密钥，请重新保存。")
    try:
        return c.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)


def _keychain(action, identifier, value=b""):
    pointer, size = c.c_void_p, c.c_long
    cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    security = c.CDLL("/System/Library/Frameworks/Security.framework/Security")
    cf.CFStringCreateWithCString.argtypes = [pointer, c.c_char_p, c.c_uint32]
    cf.CFStringCreateWithCString.restype = pointer
    cf.CFDataCreate.argtypes = [pointer, c.c_char_p, size]
    cf.CFDataCreate.restype = pointer
    cf.CFDictionaryCreate.argtypes = [pointer, c.POINTER(pointer), c.POINTER(pointer), size, pointer, pointer]
    cf.CFDictionaryCreate.restype = pointer
    cf.CFDataGetLength.argtypes, cf.CFDataGetLength.restype = [pointer], size
    cf.CFDataGetBytePtr.argtypes, cf.CFDataGetBytePtr.restype = [pointer], pointer
    cf.CFRelease.argtypes, cf.CFRelease.restype = [pointer], None
    sec = lambda name: pointer.in_dll(security, name).value
    release = []
    try:
        for text in (b"MaterialCenter.ModelConnection", identifier):
            release.append(cf.CFStringCreateWithCString(None, text, 0x08000100))
        service, account = release
        attributes = {sec("kSecClass"): sec("kSecClassGenericPassword"), sec("kSecAttrService"): service,
                      sec("kSecAttrAccount"): account}
        result = pointer()
        if action == "add":
            data = cf.CFDataCreate(None, value, len(value))
            release.append(data)
            attributes[sec("kSecValueData")] = data
            operation, output = security.SecItemAdd, [None]
        elif action == "read":
            attributes[sec("kSecReturnData")] = pointer.in_dll(cf, "kCFBooleanTrue").value
            operation, output = security.SecItemCopyMatching, [c.byref(result)]
        else:
            operation, output = security.SecItemDelete, []
        keys = (pointer * len(attributes))(*attributes)
        values = (pointer * len(attributes))(*attributes.values())
        query = cf.CFDictionaryCreate(None, keys, values, len(attributes), None, None)
        release.append(query)
        operation.argtypes, operation.restype = [pointer] * (1 + len(output)), c.c_int32
        status = operation(query, *output)
        if status and not (action == "delete" and status == -25300):
            raise ValueError("无法访问 macOS 钥匙串中的模型密钥，请解锁钥匙串或重新保存。")
        if result.value:
            release.append(result.value)
            return c.string_at(cf.CFDataGetBytePtr(result), cf.CFDataGetLength(result))
    finally:
        for item in reversed(release):
            if item:
                cf.CFRelease(item)


def save_key(value):
    if sys.platform == "win32":
        return _dpapi(value.encode("utf-8"), decrypt=False)
    if sys.platform == "darwin":
        identifier = uuid.uuid4().hex.encode("ascii")
        _keychain("add", identifier, value.encode("utf-8"))
        return identifier
    raise ValueError("当前系统不支持保存模型密钥，请使用临时密钥。")


def read_key(reference):
    if not reference:
        return ""
    if sys.platform == "win32":
        return _dpapi(reference, decrypt=True).decode("utf-8")
    if sys.platform == "darwin":
        return _keychain("read", reference).decode("utf-8")
    raise ValueError("当前系统无法读取已保存的模型密钥。")


def discard_key(reference):
    if reference and sys.platform == "darwin":
        _keychain("delete", reference)
