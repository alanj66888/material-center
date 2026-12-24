"""使用随包 Basis Universal 解码 glTF 底色贴图。"""

import ctypes
from functools import lru_cache
from pathlib import Path
import struct
import sys


KTX2_IDENTIFIER = b"\xabKTX 20\xbb\r\n\x1a\n"


@lru_cache(maxsize=1)
def _decoder():
    platform = {
        "win32": ("win-x64", "materialcenter_basisu_preview.dll"),
        "darwin": ("mac-arm64", "libmaterialcenter_basisu_preview.dylib"),
    }.get(sys.platform)
    if platform is None:
        return None
    target, filename = platform
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    for directory in (root / "vendor" / target / "basisu", root / ".build/basisu-decoder" / target):
        path = directory / filename
        if path.is_file():
            decode = ctypes.CDLL(str(path)).materialcenter_basisu_rgba
            decode.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
            decode.restype = ctypes.c_int
            return decode
    return None


def read_basisu(data, extent, remaining):
    from PIL import Image

    if len(data) < 104 or data[:12] != KTX2_IDENTIFIER:
        raise ValueError("KTX2 贴图文件头无效")
    vk_format, type_size, width, height, depth, layers, faces, levels, compression = struct.unpack_from("<9I", data, 12)
    if (vk_format != 0 or type_size != 1 or depth or layers or faces != 1 or compression not in (0, 1, 2)
            or not 1 <= min(width, height) <= max(width, height) <= 4096
            or not 1 <= levels <= max(width, height).bit_length() or len(data) < 80 + 24 * levels):
        raise ValueError("KTX2 贴图超出 Basis Universal 预览范围")
    level = 0
    # 优先解码与预览大小接近的已有 MIP 层。
    while level + 1 < levels and max(width, height) > extent:
        level += 1
        width, height = max(1, width // 2), max(1, height // 2)
    pixels = width * height
    if pixels > remaining:
        raise ValueError("KTX2 贴图超出本次预览的像素预算")
    offset, length, expanded = struct.unpack_from("<3Q", data, 80 + 24 * level)
    if not 80 + 24 * levels <= offset < offset + length <= len(data) or expanded > 32 << 20:
        raise ValueError("KTX2 贴图数据范围无效")
    decoder = _decoder()
    if decoder is None:
        raise ValueError("缺少 Basis Universal 本机解码器")
    output = bytearray(pixels * 4)
    rgba = (ctypes.c_ubyte * len(output)).from_buffer(output)
    if not decoder(bytes(data), len(data), rgba, pixels, level):
        raise ValueError("无法解码 KTX2 贴图")
    return Image.frombuffer("RGBA", (width, height), output, "raw", "RGBA", 0, 1)
