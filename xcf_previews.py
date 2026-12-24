"""按需读取 GIMP XCF 的图层目录、像素瓦片与常见画布。"""

from dataclasses import dataclass, replace
from functools import lru_cache
import math
from pathlib import Path
import struct
import zlib

from design_previews import DesignPreviewUnavailable


TILE = 64
MAX_PIXELS = 16_000_000
MAX_TOTAL_PIXELS = 40_000_000
MAX_LAYERS = 4096
MODE_CHANNELS = (3, 4, 1, 2, 1, 2)
PRECISION_DTYPES = {100: "u1", 150: "u1", 175: "u1", 200: ">u2", 250: ">u2", 275: ">u2",
                    300: ">u4", 350: ">u4", 375: ">u4", 500: ">f2", 550: ">f2", 575: ">f2",
                    600: ">f4", 650: ">f4", 675: ">f4", 700: ">f8", 750: ">f8", 775: ">f8"}


class XcfNeedsGimp(DesignPreviewUnavailable):
    """遇到需由 GIMP 保真渲染的图像属性。"""


class Reader:
    def __init__(self, stream, size):
        self.stream = stream
        self.size = size
        self.pointer_bytes = 4

    def seek(self, offset):
        if not 0 <= offset <= self.size:
            raise ValueError("XCF 数据位置无效")
        self.stream.seek(offset)

    def read(self, size):
        if size < 0 or self.stream.tell() + size > self.size:
            raise ValueError("XCF 数据不完整")
        data = self.stream.read(size)
        if len(data) != size:
            raise ValueError("XCF 数据不完整")
        return data

    def uint(self):
        return int.from_bytes(self.read(4), "big")

    def pointer(self):
        value = int.from_bytes(self.read(self.pointer_bytes), "big")
        if value >= self.size:
            raise ValueError("XCF 指针无效")
        return value

    def name(self):
        size = self.uint()
        if size > 64 * 1024:
            raise ValueError("XCF 图层名称过长")
        return self.read(size).rstrip(b"\0").decode("utf-8", errors="replace")[:240]

    def properties(self, retained):
        values = {}
        for _ in range(4096):
            tag, length = struct.unpack(">II", self.read(8))
            if tag == 0:
                if length != 0:
                    raise ValueError("XCF 属性结束标记无效")
                return values
            if tag == 48 and tag in retained:
                # GIMP 3.2 写入非空路径时，属性长度可能漏算字符串的 4 字节长度字段。
                prefix = self.read(8)
                name_bytes = int.from_bytes(prefix[4:], "big")
                if name_bytes > 64 * 1024 or length not in {name_bytes + 12, name_bytes + 16}:
                    raise ValueError("XCF 外部图层路径无效")
                values[tag] = prefix + self.read(name_bytes + 8)
            elif tag in retained and length <= 4 * 1024**2:
                values[tag] = self.read(length)
            else:
                self.seek(self.stream.tell() + length)
        raise ValueError("XCF 属性数量超出预览上限")


def _read_header(reader):
    suffix = reader.read(14)
    if suffix == b"gimp xcf file\0":
        version = 0
    elif suffix.startswith(b"gimp xcf v") and suffix[-1:] == b"\0" and suffix[10:13].isdigit():
        version = int(suffix[10:13])
    else:
        raise ValueError("无法识别 GIMP XCF 文件头")
    reader.pointer_bytes = 8 if version >= 11 else 4
    width, height, mode = struct.unpack(">III", reader.read(12))
    if not 0 < width <= 1_000_000 or not 0 < height <= 1_000_000 or mode not in range(3):
        raise ValueError("XCF 画布尺寸或颜色模式无效")
    precision = reader.uint() if version >= 4 else 150
    return version, width, height, mode, precision


def xcf_details(path):
    with path.open("rb") as stream:
        version, width, height, mode, precision = _read_header(Reader(stream, path.stat().st_size))
    kind = PRECISION_DTYPES.get(precision)
    return {"width": width, "height": height, "color_mode": ("RGB", "灰度", "索引色")[mode],
            "bit_depth": int(kind[-1]) * 8 if kind else None, "xcf_version": version}


def _word(values, tag, default=0, *, signed=False):
    data = values.get(tag, b"")
    return int.from_bytes(data, "big", signed=signed) if len(data) == 4 else default


def _opacity(values):
    if len(values.get(33, b"")) == 4:
        value = struct.unpack(">f", values[33])[0]
        if math.isfinite(value):
            return max(0.0, min(1.0, value))
    return max(0, min(255, _word(values, 6, 255))) / 255


@dataclass(frozen=True)
class Layer:
    id: int
    name: str
    width: int
    height: int
    mode: int
    offset: tuple
    path: tuple
    visible: bool
    opacity: float
    blend: int
    space: int
    composite: int
    group: bool
    complex: bool
    external: bool
    pixels: int
    mask: int


def _read_layer(reader, identifier, position, version):
    reader.seek(position)
    width, height, mode = struct.unpack(">III", reader.read(12))
    if width > 1_000_000 or height > 1_000_000 or mode not in range(6):
        raise ValueError("XCF 图层尺寸或像素类型无效")
    name = reader.name()
    values = reader.properties({5, 6, 7, 8, 11, 13, 15, 29, 30, 33, 35, 36, 47, 48, 49})
    coordinates = values.get(15, b"")
    offset = struct.unpack(">ii", coordinates) if len(coordinates) == 8 else (0, 0)
    group_path = values.get(30, b"")
    if len(group_path) > 256 or len(group_path) % 4:
        raise ValueError("XCF 图层分组无效")
    nested = tuple(v[0] for v in struct.iter_unpack(">I", group_path))
    pixels, mask = reader.pointer(), reader.pointer()
    effect = reader.pointer() if version >= 20 else 0
    blend = _word(values, 7)
    space = abs(_word(values, 36, 2 if blend == 0 else 1, signed=True))
    composite = abs(_word(values, 35, 1, signed=True))
    complex_layer = bool(effect or 5 in values or 47 in values or 48 in values or 49 in values or _word(values, 13))
    return Layer(identifier, name or "未命名图层", width, height, mode, offset, nested, bool(_word(values, 8, 1)),
                 _opacity(values), blend, space, composite, 29 in values, complex_layer, 48 in values, pixels,
                 mask if _word(values, 11, 1) else 0)


def _rle(payload, pixels, channels):
    output = bytearray(pixels * channels)
    source = memoryview(payload)
    cursor = 0
    for channel in range(channels):
        written = 0
        while written < pixels:
            if cursor >= len(source):
                raise ValueError("XCF 压缩瓦片不完整")
            opcode = source[cursor]
            cursor += 1
            literal = opcode >= 128
            if opcode in (127, 128):
                if cursor + 2 > len(source):
                    raise ValueError("XCF 压缩瓦片不完整")
                count = int.from_bytes(source[cursor:cursor + 2], "big")
                cursor += 2
            else:
                count = 256 - opcode if literal else opcode + 1
            if count <= 0 or written + count > pixels or cursor + (count if literal else 1) > len(source):
                raise ValueError("XCF 压缩瓦片长度无效")
            data = source[cursor:cursor + count] if literal else bytes([source[cursor]]) * count
            output[written * channels + channel:(written + count) * channels + channel:channels] = data
            cursor += count if literal else 1
            written += count
    return output


def _to_srgb(values):
    import numpy as np

    return np.where(values <= 0.0031308, 12.92 * values, 1.055 * np.power(values, 1 / 2.4) - 0.055)


@lru_cache(maxsize=1)
def _linear_lut():
    import numpy as np

    values = np.arange(256, dtype=np.float32) / 255
    return np.where(values <= 0.04045, values / 12.92, np.power((values + 0.055) / 1.055, 2.4))


class XcfDocument:
    def __init__(self, path, cancelled=None):
        self.path = Path(path)
        self.size = self.path.stat().st_size
        with self.path.open("rb") as stream:
            reader = Reader(stream, self.size)
            self.version, self.width, self.height, self.mode, self.precision = _read_header(reader)
            properties = reader.properties({1, 17, 21})
            compression = properties.get(17, b"\0")
            if len(compression) != 1:
                raise ValueError("XCF 压缩类型无效")
            self.compression = compression[0]
            self.palette = properties.get(1, b"")
            self.profile = b"icc-profile\x00" in properties.get(21, b"")
            positions = []
            while position := reader.pointer():
                positions.append(position)
                if len(positions) > MAX_LAYERS:
                    raise ValueError("XCF 图层数量超出预览上限")
            layers = []
            root_position = -1
            hidden_groups = set()
            for index, position in enumerate(positions):
                if cancelled is not None:
                    cancelled()
                layer = _read_layer(reader, index, position, self.version)
                if not layer.path:
                    root_position += 1
                    layer = replace(layer, path=(root_position,))
                elif len(layer.path) == 1:
                    root_position = layer.path[0]
                if layer.visible and any(layer.path[:size] in hidden_groups for size in range(1, len(layer.path))):
                    layer = replace(layer, visible=False)
                if layer.group and not layer.visible:
                    hidden_groups.add(layer.path)
                layers.append(layer)
            self.layers = tuple(layers)

    @property
    def uses_external_layers(self):
        return self.version > 26 or any(layer.external for layer in self.layers)

    def can_read(self, layer):
        return (bool(layer.pixels and layer.width and layer.height and not layer.group)
                and layer.width * layer.height <= MAX_PIXELS and self.compression in (0, 1, 2)
                and self.version <= 26 and not (self.version >= 26 and layer.mask)
                and not self.profile and self.precision in PRECISION_DTYPES
                and (self.version >= 12 or PRECISION_DTYPES[self.precision] == "u1"))

    def catalogue(self):
        return [{"id": layer.id, "name": layer.name, "depth": max(0, len(layer.path) - 1),
                 "kind": "group" if layer.group else "layer", "visible": layer.visible}
                for layer in self.layers]

    def _drawable(self, reader, pointer, width, height, mode, cancelled, *, as_mask=False):
        from PIL import Image

        reader.seek(pointer)
        w, h, bpp = struct.unpack(">III", reader.read(12))
        sample_type = PRECISION_DTYPES[self.precision]
        sample_bytes = int(sample_type[-1])
        channels = MODE_CHANNELS[mode]
        if (w, h, bpp) != (width, height, channels * sample_bytes):
            raise ValueError("XCF 像素层尺寸与索引不一致")
        level = reader.pointer()
        reader.seek(level)
        if not level or (reader.uint(), reader.uint()) != (width, height):
            raise ValueError("XCF 最高分辨率像素层无效")
        cols = (width + TILE - 1) // TILE
        rows = (height + TILE - 1) // TILE
        table = [reader.pointer() for _ in range(cols * rows)]
        if reader.pointer() != 0 or any(a >= b for a, b in zip(table, table[1:])) or not table[0]:
            raise ValueError("XCF 瓦片位置无效")
        image_modes = ("RGB", "RGBA", "L", "LA", "P", "PA")
        result = Image.new(image_modes[mode], (width, height))
        for index, offset in enumerate(table):
            if cancelled is not None and index % 16 == 0:
                cancelled()
            x, y = index % cols * TILE, index // cols * TILE
            tw, th = min(TILE, width - x), min(TILE, height - y)
            count = tw * th * bpp
            reader.seek(offset)
            if self.compression:
                next_offset = table[index + 1] if index + 1 < len(table) else self.size
                packed = reader.read(min(next_offset - offset, max(64, count * 2 + 64)))
                if self.compression == 1:
                    data = _rle(packed, tw * th, bpp)
                else:
                    decoder = zlib.decompressobj()
                    data = decoder.decompress(packed, count + 1)
                    if len(data) != count or not decoder.eof:
                        raise ValueError("XCF zlib 瓦片长度无效")
            else:
                data = reader.read(count)
            if sample_bytes > 1 or self.precision % 100 == 0:
                import numpy as np

                dtype = np.dtype(sample_type)
                samples = np.frombuffer(data, dtype=dtype).reshape(-1, channels).astype(np.float32)
                if dtype.kind == "u":
                    samples *= 1.0 / np.iinfo(dtype).max
                np.nan_to_num(samples, copy=False, nan=0, posinf=1, neginf=0)
                np.clip(samples, 0, 1, out=samples)
                if self.precision % 100 == 0 and not as_mask:
                    colors = samples[:, :-1] if mode in (1, 3) else samples
                    colors[:] = _to_srgb(colors)
                data = np.rint(samples * 255).astype(np.uint8).tobytes()
            with Image.frombytes(image_modes[mode], (tw, th), data) as tile:
                result.paste(tile, (x, y))
        if mode in (4, 5):
            palette = self.palette
            count = int.from_bytes(palette[:4], "big")
            if not 1 <= count <= 256 or len(palette) != 4 + count * 3:
                raise ValueError("XCF 调色板无效")
            result.putpalette(palette[4:])
        return result

    def _layer_image(self, reader, layer, cancelled):
        from PIL import ImageChops

        with self._drawable(reader, layer.pixels, layer.width, layer.height, layer.mode, cancelled) as pixels:
            image = pixels.convert("RGBA")
        if layer.mask:
            reader.seek(layer.mask)
            if (reader.uint(), reader.uint()) != (layer.width, layer.height):
                raise XcfNeedsGimp("此 XCF 的蒙版尺寸需要 GIMP 合成")
            reader.name()
            reader.properties(set())
            mask = reader.pointer()
            with self._drawable(reader, mask, layer.width, layer.height, 2, cancelled, as_mask=True) as channel:
                image.putalpha(ImageChops.multiply(image.getchannel("A"), channel))
        if layer.opacity < 1:
            image.putalpha(image.getchannel("A").point(lambda value: round(value * layer.opacity)))
        return image

    def render_layer(self, identifier, extent, cancelled=None):
        if type(identifier) is not int or not 0 <= identifier < len(self.layers):
            raise ValueError("无效的 XCF 图层编号")
        layer = self.layers[identifier]
        if not self.can_read(layer) or layer.complex:
            raise XcfNeedsGimp("该图层需要在 GIMP 中查看")
        with self.path.open("rb") as stream:
            reader = Reader(stream, self.size)
            reader.pointer_bytes = 8 if self.version >= 11 else 4
            image = self._layer_image(reader, layer, cancelled)
        image.thumbnail((extent, extent), reducing_gap=2)
        return image

    def render(self, identifier, output, checkpoint):
        try:
            image = self.render_layer(identifier, 1600, checkpoint)
        except XcfNeedsGimp:
            from gimp_preview import render_gimp

            image = render_gimp(self.path, 1024, checkpoint, layer=self.layers[identifier],
                                file_plugins=self.uses_external_layers)
        with image:
            image.save(output, "PNG", compress_level=2)

    def render_canvas(self, extent, cancelled=None):
        from PIL import Image

        visible = [layer for layer in self.layers if layer.visible and layer.opacity > 0]
        if self.width * self.height > MAX_PIXELS or sum(layer.width * layer.height for layer in visible) > MAX_TOTAL_PIXELS or any(
            layer.group or len(layer.path) > 1 or layer.complex or not self.can_read(layer)
            or layer.blend not in {0, 28} or layer.space not in {1, 2, 4} or layer.composite not in {0, 1}
            for layer in visible
        ):
            raise XcfNeedsGimp("此 XCF 的图层结构或色彩设置需要 GIMP 合成")
        canvas = Image.new("RGBA", (self.width, self.height))
        with self.path.open("rb") as stream:
            reader = Reader(stream, self.size)
            reader.pointer_bytes = 8 if self.version >= 11 else 4
            placed = False
            for layer in reversed(visible):
                x, y = layer.offset
                left, top = max(0, -x), max(0, -y)
                right, bottom = min(layer.width, self.width - x), min(layer.height, self.height - y)
                if left >= right or top >= bottom:
                    continue
                with self._layer_image(reader, layer, cancelled) as backing:
                    with backing.crop((left, top, right, bottom)) as pixels:
                        if layer.space == 1 and placed:
                            _linear_composite(canvas, pixels, x + left, y + top)
                        else:
                            canvas.alpha_composite(pixels, (x + left, y + top))
                placed = True
        canvas.thumbnail((extent, extent), reducing_gap=2)
        return canvas


def _linear_composite(canvas, pixels, x, y):
    import numpy as np
    from PIL import Image

    lut = _linear_lut()
    # 每次转换有限高度的条带，避免为整个大画布分配多份浮点数组。
    for top in range(0, pixels.height, 128):
        bottom = min(top + 128, pixels.height)
        with canvas.crop((x, y + top, x + pixels.width, y + bottom)) as lower, pixels.crop((0, top, pixels.width, bottom)) as upper:
            dst, src = np.asarray(lower), np.asarray(upper)
            src_alpha = src[..., 3:4].astype(np.float32) / 255
            dst_alpha = dst[..., 3:4].astype(np.float32) / 255 * (1 - src_alpha)
            alpha = src_alpha + dst_alpha
            color = (lut[src[..., :3]] * src_alpha + lut[dst[..., :3]] * dst_alpha) / np.maximum(alpha, 1e-8)
            rgb = _to_srgb(np.clip(color, 0, 1))
            composite = np.rint(np.concatenate((rgb, alpha), axis=2) * 255).astype(np.uint8)
            with Image.fromarray(composite) as result:
                canvas.paste(result, (x, y + top))
