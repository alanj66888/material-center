"""只读取 Blender 项目前部保存的预览和文件版本。"""

from contextlib import nullcontext
import gzip
import struct
import zlib

try:
    from compression import zstd
except ImportError:
    zstd = None


# 正常文件的预览紧跟场景索引。限制读取范围避免遇到异常文件时解压整个工程。
MAX_SCENE_HEADERS = 2 * 1024**2
MAX_PREVIEW_PIXELS = 4 * 1024**2
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
DECOMPRESSION_ERRORS = (EOFError, zlib.error) + ((zstd.ZstdError,) if zstd is not None else ())


def read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("Blender 预览数据不完整")
    return data


def read_blend_header(stream):
    header = read_exact(stream, 12)
    if not header.startswith(b"BLENDER"):
        raise ValueError("无效的 Blender 文件头")
    if header[7:12] == b"17-01":
        version = read_exact(stream, 5)
        if version[:1] == b"v" and version[1:].isdigit():
            return int(version[1:]), "<", struct.Struct("<4s12xq8x")
    if header[7:8] in (b"-", b"_") and header[8:9] in (b"v", b"V") and header[9:].isdigit():
        endian = "<" if header[8:9] == b"v" else ">"
        trailing = 16 if header[7:8] == b"-" else 12
        return int(header[9:]), endian, struct.Struct(f"{endian}4si{trailing}x")
    raise ValueError("此 Blender 文件头版本暂不可读")


def read_blend_preview(path, *, pixels=False):
    with path.open("rb") as source:
        magic = source.peek(4)[:4]
        compression = "无"
        if magic == ZSTD_MAGIC:
            if zstd is None:
                raise ValueError("此运行环境需要 Zstandard 解码支持才能读取该 Blender 文件")
            compression = "Zstandard"
            reader = zstd.ZstdFile(source, options={zstd.DecompressionParameter.window_log_max: 26})
        elif magic[:2] == b"\x1f\x8b":
            compression = "gzip"
            reader = gzip.GzipFile(fileobj=source)
        else:
            reader = nullcontext(source)
        try:
            with reader as stream:
                return read_thumbnail_block(stream, compression, pixels)
        except DECOMPRESSION_ERRORS as error:
            raise ValueError("Blender 的压缩预览无法解压") from error


def read_thumbnail_block(stream, compression, pixels):
    version, endian, block = read_blend_header(stream)
    major, minor = divmod(version, 100)
    details = {"blender_version": f"{major}.{minor}", "project_compression": compression}
    remaining = MAX_SCENE_HEADERS
    while remaining >= block.size:
        data = stream.read(block.size)
        if not data:
            return details, None
        if len(data) != block.size:
            raise ValueError("Blender 数据块文件头不完整")
        code, length = block.unpack(data)
        remaining -= block.size
        if code != b"REND":
            break
        if not 0 <= length <= remaining:
            raise ValueError("Blender 场景数据长度无效")
        read_exact(stream, length)
        remaining -= length
    else:
        return details, None
    if code != b"TEST":
        return details, None
    if not 8 < length <= 8 + 4 * MAX_PREVIEW_PIXELS:
        raise ValueError("Blender 封面长度无效")
    width, height = struct.unpack(endian + "ii", read_exact(stream, 8))
    if not 0 < width <= 4096 or not 0 < height <= 4096 or 4 * width * height > length - 8:
        raise ValueError("Blender 封面尺寸无效")
    details.update(preview_width=width, preview_height=height)
    return details, read_exact(stream, 4 * width * height) if pixels else None


def blend_preview_image(path):
    from PIL import Image

    metadata, rgba = read_blend_preview(path, pixels=True)
    if rgba is None:
        return None
    size = metadata["preview_width"], metadata["preview_height"]
    # Blender 按由下到上的顺序存储 RGBA 行。
    return Image.frombytes("RGBA", size, rgba, "raw", "RGBA", 0, -1)
