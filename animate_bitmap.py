"""读取 Animate 的 JPEG、PNG 及已验证的 lossless 位图资源。"""

import io
import struct
import zlib

from design_previews import DesignPreviewUnavailable


MAX_BITMAP_PIXELS = 12000000
BITMAP_HEADER = struct.Struct("<BBHHHiiiiB")
U16 = struct.Struct("<H")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def unpack_rows(data, offset, size, checkpoint):
    if offset >= len(data) or data[offset] not in {0, 1}:
        raise DesignPreviewUnavailable("Animate 位图压缩标记无效")
    if data[offset] == 0:
        pixels = memoryview(data)[offset + 1:]
        if len(pixels) != size:
            raise DesignPreviewUnavailable("Animate 位图像素长度不符")
        return pixels

    offset += 1
    packed = bytearray()
    for index in range(20000):
        if index % 128 == 0:
            checkpoint()
        if offset + U16.size > len(data):
            break
        length, = U16.unpack_from(data, offset)
        offset += U16.size
        if not length:
            try:
                decoder = zlib.decompressobj()
                pixels = decoder.decompress(packed, size + 1)
            except zlib.error as error:
                raise DesignPreviewUnavailable("Animate 位图的压缩像素不可读") from error
            if len(pixels) != size or not decoder.eof or decoder.unused_data:
                raise DesignPreviewUnavailable("Animate 位图像素长度不符")
            return pixels
        if offset + length > len(data):
            break
        packed.extend(memoryview(data)[offset:offset + length])
        offset += length
    raise DesignPreviewUnavailable("Animate 位图压缩分块不完整")


def restore_rgba(argb, transparent):
    import numpy as np

    rgba = np.empty_like(argb)
    rgb = argb[..., 1:4].astype(np.uint16)
    alpha = argb[..., :1] if transparent else np.full((*argb.shape[:-1], 1), 255, dtype=np.uint8)
    # Flash 保存预乘颜色。先恢复直通颜色，再交给 PNG 或 SVG 合成。
    restored = (rgb * 256 + alpha // 2) // np.maximum(alpha, 1)
    rgba[..., :3] = np.minimum(restored, 255)
    rgba[..., 3:] = alpha
    return rgba


def lossless_image(data, checkpoint):
    import numpy as np
    from PIL import Image

    if len(data) <= BITMAP_HEADER.size:
        raise DesignPreviewUnavailable("Animate 位图头部不完整")
    revision, mode, stride, width, height, _, _, _, _, flags = BITMAP_HEADER.unpack_from(data)
    if revision != 3 or mode not in {3, 5}:
        raise DesignPreviewUnavailable("此 Animate 无损位图编码需要在原应用中查看")
    if not 0 < width * height <= MAX_BITMAP_PIXELS or stride * height > 4 * MAX_BITMAP_PIXELS:
        raise DesignPreviewUnavailable("Animate 位图尺寸超出预览范围")
    if stride < width * (1 if mode == 3 else 3):
        raise DesignPreviewUnavailable("Animate 位图行宽无效")

    offset = BITMAP_HEADER.size
    transparent = bool(flags & 1)
    if mode == 3:
        if offset + U16.size > len(data):
            raise DesignPreviewUnavailable("Animate 位图调色板不完整")
        entries, = U16.unpack_from(data, offset)
        offset += U16.size
        if not 1 <= entries <= 256 or offset + 4 * entries >= len(data):
            raise DesignPreviewUnavailable("Animate 位图调色板不完整")
        palette = np.frombuffer(data, dtype=np.uint8, count=4 * entries, offset=offset).reshape(entries, 4)
        offset += 4 * entries
    pixels = unpack_rows(data, offset, stride * height, checkpoint)
    rows = np.frombuffer(pixels, dtype=np.uint8).reshape(height, stride)
    if mode == 3:
        indices = rows[:, :width]
        if int(indices.max()) >= entries:
            raise DesignPreviewUnavailable("Animate 位图调色板索引无效")
        return Image.fromarray(restore_rgba(palette, transparent)[indices])
    if stride == width * 3 and not transparent:
        return Image.fromarray(rows.reshape(height, width, 3))
    if stride < width * 4:
        raise DesignPreviewUnavailable("Animate 位图行宽与透明像素不符")
    return Image.fromarray(restore_rgba(rows[:, :width * 4].reshape(height, width, 4), transparent))


def bitmap_image(data, checkpoint):
    from PIL import Image

    if data.startswith((PNG_SIGNATURE, b"\xff\xd8\xff")):
        try:
            with Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]) as image:
                width, height = image.size
                if not 0 < width * height <= MAX_BITMAP_PIXELS:
                    raise DesignPreviewUnavailable("Animate 位图尺寸超出预览范围")
                mime = "png" if image.format == "PNG" else "jpeg"
                image.verify()
                return width, height, mime, data
        except (OSError, SyntaxError, Image.DecompressionBombError) as error:
            raise DesignPreviewUnavailable("Animate 位图文件不完整或超出预览范围") from error
    with lossless_image(data, checkpoint) as image, io.BytesIO() as output:
        image.save(output, "PNG", compress_level=2)
        return image.width, image.height, "png", output.getvalue()
