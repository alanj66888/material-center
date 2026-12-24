"""按需读取 Krita 和 OpenRaster 保存的图层。"""

from contextlib import contextmanager
from dataclasses import dataclass
import io
import math
from pathlib import PurePosixPath
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from design_previews import DesignPreviewUnavailable


MAX_XML = 8 << 20
MAX_LAYER = 128 << 20
TILE = 64
PIXEL_FORMATS = {
    "RGBA": ("BGRA", 1), "RGBA16": ("BGRA", 2),
    "GRAYA": ("LA", 1), "GRAYA16": ("LA", 2),
    "CMYK": ("CMYKA", 1), "CMYK16": ("CMYKA", 2),
    "mask": ("L", 1),
}


@contextmanager
def _package(path):
    try:
        with ZipFile(path) as archive:
            yield archive
    except (BadZipFile, KeyError, NotImplementedError, ET.ParseError) as error:
        raise DesignPreviewUnavailable("无法读取工程保存的图层数据") from error


def _entry(archive, name, maximum):
    parts = PurePosixPath(name)
    if not name or parts.is_absolute() or ".." in parts.parts or "\\" in name:
        return None
    entry = archive.NameToInfo.get(name)
    if entry and 0 < entry.file_size <= maximum and not entry.is_dir() and not entry.flag_bits & 1:
        return entry
    return None


def _read(archive, name, maximum, required=True):
    if entry := _entry(archive, name, maximum):
        return archive.read(entry)
    if required:
        raise DesignPreviewUnavailable("工程图层索引或数据块不可读")
    return None


def _xml(data):
    if b"<!ENTITY" in data.replace(b"\x00", b""):
        raise DesignPreviewUnavailable("工程图层索引含不支持的 XML 实体")
    return ET.fromstring(data)


def _tag(element):
    return element.tag.rsplit("}", 1)[-1]


def _integer(value):
    number = int(value)
    if not -(1 << 31) <= number < (1 << 31):
        raise ValueError("工程画布坐标超出范围")
    return number


def _dimensions(archive, extension):
    if extension == "kra":
        root = _xml(_read(archive, "maindoc.xml", MAX_XML))
        image = next((item for item in root if _tag(item) == "IMAGE"), None)
        if image is None or _tag(root) != "DOC" or image.get("mime") != "application/x-kra":
            raise DesignPreviewUnavailable("无效的 Krita 画布索引")
        width, height = (_integer(image.get(key, "0")) for key in ("width", "height"))
    else:
        image = _xml(_read(archive, "stack.xml", MAX_XML))
        if _tag(image) != "image":
            raise DesignPreviewUnavailable("无效的 OpenRaster 画布索引")
        width, height = (_integer(image.get(key, "0")) for key in ("w", "h"))
    if min(width, height) < 1:
        raise DesignPreviewUnavailable("工程画布尺寸无效")
    return image, width, height


def raster_details(path, extension):
    with _package(path) as archive:
        image, width, height = _dimensions(archive, extension)
        details = {"width": width, "height": height, "raster_document": True}
        dpi = float(image.get("x-res" if extension == "kra" else "xres", "0"))
        if math.isfinite(dpi) and 0 < dpi <= 100_000:
            details["resolution_dpi"] = dpi
        return details


@dataclass(frozen=True)
class Layer:
    info: dict
    member: str
    encoding: str
    x: int
    y: int
    color_space: str = ""


class RasterLayerIndex:
    def __init__(self, path, checkpoint):
        self.path = path
        self.extension = path.suffix.lower()[1:]
        self.layers = []
        with _package(path) as archive:
            image, self.width, self.height = _dimensions(archive, self.extension)
            self.prefix = image.get("name", "") + "/layers/"
            self._catalogue(archive, image, checkpoint)

    def _catalogue(self, archive, image, checkpoint):
        krita = self.extension == "kra"
        containers = {"layers", "masks"} if krita else {"stack"}
        node_tags = {"layer", "mask"} if krita else {"stack", "layer"}
        roots = [child for wrapper in image if _tag(wrapper).lower() in containers for child in wrapper]
        pending = [(node, 0, True, 0, 0) for node in reversed(roots)]
        while pending:
            checkpoint()
            node, depth, parent_visible, parent_x, parent_y = pending.pop()
            tag = _tag(node).lower()
            if tag not in node_tags:
                continue
            if len(self.layers) >= 32_768 or depth > 128:
                raise DesignPreviewUnavailable("工程图层层级超出预览范围")
            x, y = (_integer(node.get(axis, "0")) for axis in ("x", "y"))
            kind = node.get("nodetype", node.get("layertype", "paintlayer")) if krita else tag
            group = kind in {"grouplayer", "stack"}
            visible = parent_visible and (node.get("visible", "1") != "0" if krita else node.get("visibility") != "hidden")
            color_space = node.get("colorspacename", image.get("colorspacename", "RGBA"))
            if krita:
                member = self.prefix + node.get("filename", "")
                encoding = ""
                if kind == "paintlayer" and color_space in PIXEL_FORMATS:
                    encoding = "tiles"
                elif kind == "shapelayer":
                    member += ".shapelayer/content.svg"
                    encoding = "svg"
                elif kind in {"transparencymask", "selectionmask", "filtermask"}:
                    member += ".pixelselection"
                    color_space, encoding = "mask", "tiles"
                children = [child for wrapper in node if _tag(wrapper).lower() in containers for child in wrapper]
            else:
                x, y = x + parent_x, y + parent_y
                member = node.get("src", "")
                encoding = PurePosixPath(member).suffix.lower()[1:]
                children = list(node) if group else []
            limit = MAX_XML if encoding == "svg" else MAX_LAYER
            available = not group and encoding in {"tiles", "png", "svg"} and _entry(archive, member, limit) is not None
            name = node.get("name") or ("图层组" if group else "蒙版" if tag == "mask" else "未命名图层")
            info = {"name": name[:240], "id": len(self.layers), "depth": depth, "visible": visible,
                    "kind": "group" if group else "layer", "previewable": available}
            self.layers.append(Layer(info, member, encoding, x, y, color_space))
            pending.extend((child, depth + 1, visible, x, y) for child in reversed(children))

    def catalogue(self):
        return [layer.info for layer in self.layers]

    def render(self, index, output, checkpoint):
        from PIL import Image

        if not 0 <= index < len(self.layers) or not self.layers[index].info["previewable"]:
            raise DesignPreviewUnavailable("此图层没有可读取的存档画面")
        layer = self.layers[index]
        scale = min(1, 1600 / max(self.width, self.height))
        size = tuple(max(1, round(length * scale)) for length in (self.width, self.height))
        with _package(self.path) as archive, Image.new("RGBA", size) as canvas:
            if layer.encoding == "tiles":
                self._krita_tiles(archive, canvas, layer, scale, checkpoint)
            elif layer.encoding == "svg":
                self._svg(archive, canvas, layer, scale)
            else:
                self._png(archive, canvas, layer, scale)
            checkpoint()
            canvas.save(output, "PNG", compress_level=2)

    def _place(self, canvas, image, x, y, scale):
        from PIL import Image

        left, top = max(0, x), max(0, y)
        right, bottom = min(self.width, x + image.width), min(self.height, y + image.height)
        if left >= right or top >= bottom:
            return
        start = round(left * scale), round(top * scale)
        size = round(right * scale) - start[0], round(bottom * scale) - start[1]
        if min(size) < 1:
            return
        with image.crop((left - x, top - y, right - x, bottom - y)) as cropped:
            if cropped.size == size:
                canvas.paste(cropped, start)
            else:
                with cropped.resize(size, Image.Resampling.BOX, reducing_gap=2) as reduced:
                    canvas.paste(reduced, start)

    def _png(self, archive, canvas, layer, scale):
        from PIL import Image

        entry = _entry(archive, layer.member, MAX_LAYER)
        with archive.open(entry) as stream, Image.open(stream, formats=["PNG"]) as source:
            if source.width * source.height > 64_000_000:
                raise DesignPreviewUnavailable("图层尺寸超出预览范围")
            transform = _transform(source.info.get("icc_profile"), "RGBA")
            with source.convert("RGBA") as pixels, _convert_color(pixels, transform) as image:
                self._place(canvas, image, layer.x, layer.y, scale)

    def _svg(self, archive, canvas, layer, scale):
        import resvg_py
        from PIL import Image
        from document_previews import sanitize_svg

        source = _xml(_read(archive, layer.member, MAX_XML))
        sanitize_svg(source)
        offset = round(layer.x * scale), round(layer.y * scale)
        if self.extension == "ora":
            source.set("x", str(layer.x))
            source.set("y", str(layer.y))
            wrapper = ET.Element("{http://www.w3.org/2000/svg}svg", {
                "width": str(self.width), "height": str(self.height), "viewBox": f"0 0 {self.width} {self.height}",
            })
            wrapper.append(source)
            source, offset = wrapper, (0, 0)
        data = resvg_py.svg_to_bytes(svg_string=ET.tostring(source, encoding="unicode"), resources_dir=None,
                                     width=canvas.width, height=canvas.height, dpi=96)
        with Image.open(io.BytesIO(data)) as image, image.convert("RGBA") as pixels:
            canvas.paste(pixels, offset)

    def _krita_tiles(self, archive, canvas, layer, scale, checkpoint):
        channels, depth = PIXEL_FORMATS[layer.color_space]
        stride = len(channels) * depth
        mode = {"BGRA": "RGBA", "CMYKA": "CMYK", "LA": "L", "L": "L"}[channels]
        transform = _transform(_read(archive, layer.member + ".icc", 2 << 20, required=False), mode)
        default = _read(archive, layer.member + ".defaultpixel", stride, required=False)
        if default and len(default) == stride:
            with _krita_pixels(default, channels, depth, 1, transform) as pixel:
                canvas.paste(pixel.getpixel((0, 0)), (0, 0, *canvas.size))
        with archive.open(_entry(archive, layer.member, MAX_LAYER)) as stream:
            for x, y, pixels in _tiles(stream, stride):
                checkpoint()
                x, y = x + layer.x, y + layer.y
                if -TILE < x < self.width and -TILE < y < self.height:
                    with _krita_pixels(pixels, channels, depth, TILE, transform) as image:
                        self._place(canvas, image, x, y, scale)


def _line(stream):
    line = stream.readline(96)
    if not line.endswith(b"\n"):
        raise DesignPreviewUnavailable("Krita 瓦片头不完整")
    return line.strip()


def _tiles(stream, stride):
    from imagecodecs import lzf_decode
    import numpy as np

    initial = _line(stream)
    modern = initial == b"VERSION 2"
    if modern:
        header = [_line(stream) for _ in range(4)]
        if header[:3] != [b"TILEWIDTH 64", b"TILEHEIGHT 64", f"PIXELSIZE {stride}".encode()] or not header[3].startswith(b"DATA "):
            raise DesignPreviewUnavailable("此 Krita 瓦片像素格式暂无法读取")
        count = int(header[3][5:])
    else:
        count = int(initial)
    if not 0 <= count <= 131_072:
        raise DesignPreviewUnavailable("Krita 瓦片数量超出预览范围")
    length = TILE * TILE * stride
    for _ in range(count):
        x, y, encoding, size = _line(stream).split(b",")
        x, y = _integer(x), _integer(y)
        if modern:
            amount = int(size)
            if encoding != b"LZF" or not 1 < amount <= length + 1:
                raise DesignPreviewUnavailable("Krita 瓦片大小或压缩格式无效")
            data = stream.read(amount)
            if len(data) != amount:
                raise DesignPreviewUnavailable("Krita 瓦片数据不完整")
            if data[0] == 1:
                planar = lzf_decode(data[1:], out=length)
                if len(planar) != length:
                    raise DesignPreviewUnavailable("Krita 瓦片解压长度不符")
                data = np.frombuffer(planar, np.uint8).reshape(stride, -1).T.tobytes()
            elif data[0] == 0:
                data = data[1:]
            else:
                raise DesignPreviewUnavailable("Krita 瓦片标记无效")
        else:
            if (encoding, size) != (b"64", b"64"):
                raise DesignPreviewUnavailable("Krita 旧版瓦片尺寸无效")
            data = stream.read(length)
        if len(data) != length:
            raise DesignPreviewUnavailable("Krita 瓦片数据长度不符")
        yield x, y, data


def _transform(payload, mode):
    from PIL import ImageCms

    if payload and len(payload) <= 2 << 20:
        try:
            profile = ImageCms.ImageCmsProfile(io.BytesIO(payload))
            return ImageCms.buildTransform(profile, ImageCms.createProfile("sRGB"), mode,
                                           "RGBA" if mode == "RGBA" else "RGB")
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass
    return None


def _convert_color(image, transform, alpha=None):
    from PIL import ImageCms

    if transform:
        with ImageCms.applyTransform(image, transform) as converted:
            result = converted.convert("RGBA")
    else:
        result = image.convert("RGBA")
    if alpha is not None:
        with alpha:
            result.putalpha(alpha)
    return result


def _krita_pixels(data, channels, depth, side, transform):
    from PIL import Image
    import numpy as np

    size = side, side
    if depth == 2:
        data = (np.frombuffer(data, "<u2").view(np.uint8)[1::2]).tobytes()
    if channels == "BGRA":
        with Image.frombytes("RGBA", size, data, "raw", "BGRA") as image:
            return _convert_color(image, transform)
    if channels == "CMYKA":
        values = np.frombuffer(data, np.uint8).reshape(-1, 5)
        alpha = Image.frombytes("L", size, values[:, 4].tobytes())
        with Image.frombytes("CMYK", size, values[:, :4].tobytes()) as image:
            return _convert_color(image, transform, alpha)
    if channels == "LA":
        with Image.frombytes("LA", size, data) as image, image.getchannel("L") as gray:
            return _convert_color(gray, transform, image.getchannel("A"))
    with Image.frombytes("L", size, data) as image:
        return image.convert("RGBA")
