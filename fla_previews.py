"""按需读取 Adobe Animate 的场景，并绘制可直接解析的静态舞台。"""

import base64
from collections import defaultdict
from contextlib import contextmanager
from functools import partial
import io
import math
from pathlib import Path, PurePosixPath
import re
import struct
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from animate_bitmap import bitmap_image
from design_previews import DesignPreviewUnavailable, parse_project_xml
from xfl_assets import XflAssets


XML_LIMIT = 8 * 1024**2
IMAGE_LIMIT = 12 * 1024**2
ZIP_DIRECTORY_LIMIT = 16 * 1024**2
ZIP_END = struct.Struct("<4s4H2IH")
EDGE_TOKEN = re.compile(r"[!|/\[\]S]|#[0-9a-fA-F]{1,6}(?:\.[0-9a-fA-F]{1,2})?|[-+]?(?:\d+(?:\.\d*)?|\.\d+)|\s+")
NUMBERS = {"!": 2, "|": 2, "/": 2, "[": 4, "]": 4, "S": 1}
GRADIENT_RADIUS = 819.2


class CorrectedDirectory:
    """仅在读取时替换部分 Animate 文件多写的 ZIP 目录长度。"""

    def __init__(self, source, position, replacement):
        self.source = source
        self.position = position
        self.replacement = replacement
        self.seek = source.seek
        self.tell = source.tell
        self.seekable = source.seekable

    def read(self, size=-1):
        offset = self.tell()
        data = self.source.read(size)
        left = max(offset, self.position)
        right = min(offset + len(data), self.position + len(self.replacement))
        if left < right:
            data = data[:left - offset] + self.replacement[left - self.position:right - self.position] + data[right - offset:]
        return data


@contextmanager
def open_fla(path):
    with path.open("rb") as source:
        total = source.seek(0, 2)
        trailer = source.seek(max(0, total - ZIP_END.size - 65535))
        tail = source.read()
        end = tail.rfind(b"PK\x05\x06")
        if end < 0 or len(tail) - end < ZIP_END.size:
            raise DesignPreviewUnavailable("此 FLA 使用旧版 Flash 工程结构，请在 Animate 中打开")
        _, disk, directory_disk, local_count, count, declared, offset, comment = ZIP_END.unpack_from(tail, end)
        if disk or directory_disk or local_count != count or len(tail) - end != ZIP_END.size + comment:
            raise DesignPreviewUnavailable("无法读取 FLA 压缩目录")
        if count > 32768 or declared > ZIP_DIRECTORY_LIMIT:
            raise DesignPreviewUnavailable("FLA 工程压缩目录超出预览范围")
        # ZipFile 从目录长度反推起点。只为已知的 54 字节偏差改用文件声明的目录偏移。
        eocd = trailer + end
        if count and declared - (eocd - offset) == 54 and 0 <= offset < eocd:
            source.seek(offset)
            if source.read(4) == b"PK\x01\x02":
                source = CorrectedDirectory(source, eocd + 12, struct.pack("<I", eocd - offset))
        try:
            with ZipFile(source) as archive:
                yield archive
        except (BadZipFile, KeyError, NotImplementedError) as error:
            raise DesignPreviewUnavailable("无法读取 FLA 工程中的舞台或资源") from error


def member(archive, name, limit):
    info = archive.getinfo(name)
    if info.file_size > limit or info.flag_bits & 1:
        raise DesignPreviewUnavailable("FLA 舞台或资源超出预览范围")
    return archive.read(info)


def xml(payload, expected):
    root = parse_project_xml(payload)
    if root.tag.rsplit("}", 1)[-1] != expected:
        raise DesignPreviewUnavailable("无法识别 Adobe Animate 舞台结构")
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    return root


@contextmanager
def document(file):
    path = Path(file["path"])
    if file["ext"] == "xfl":
        linked = file.get("xfl_document")
        if linked is None:
            raise DesignPreviewUnavailable("XFL 缺少同目录的 DOMDocument.xml")
        with Path(linked["path"]).open("rb") as source:
            payload = source.read(XML_LIMIT + 1)
        if len(payload) > XML_LIMIT:
            raise DesignPreviewUnavailable("XFL 舞台数据超出预览范围")
        yield xml(payload, "DOMDocument"), XflAssets(path.parent, file.get("xfl_assets", {})).read
    else:
        with open_fla(path) as archive:
            yield xml(member(archive, "DOMDocument.xml", XML_LIMIT), "DOMDocument"), partial(member, archive)


def number(value, default, lower=-1e7, upper=1e7):
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return converted if lower <= converted <= upper else default


def count(value, default=0):
    return int(number(value, default, 0, 10000000))


def frame_count(frames):
    return max((count(frame.get("index")) + count(frame.get("duration"), 1) for frame in frames), default=0)


def scene_frames(scene):
    return scene.findall("./layers/DOMLayer/frames/DOMFrame")


def project_details(root, scenes):
    frame_rate = number(root.get("frameRate"), 24, 1, 240)
    widths = [int(number(root.get(key), value, 1, 32768)) for key, value in (("width", 550), ("height", 400))]
    frames = [frame_count(scene_frames(scene)) for scene in scenes]
    return {"width": widths[0], "height": widths[1], "animate_frame_rate": frame_rate,
            "animate_scene_count": len(scenes), "preview_page_count": len(scenes),
            "duration": (sum(frames) / frame_rate) if frames else None,
            "animate_scenes": [
                f"{scene.get('name', '')[:120] or f'场景 {i + 1}'} · {len(scene.findall('./layers/DOMLayer'))} 层 · {frames[i]} 帧"
                for i, scene in enumerate(scenes[:24])
            ]}


def fla_details(file):
    with document(file) as (root, _):
        return project_details(root, root.findall("./timelines/DOMTimeline"))


def keyframe_indexes(scene):
    return sorted({count(frame.get("index")) for frame in scene_frames(scene)})


def fla_keyframes(file, scene_index, checkpoint):
    with document(file) as (root, _):
        checkpoint()
        scenes = root.findall("./timelines/DOMTimeline")
        if not 0 <= scene_index < len(scenes):
            raise DesignPreviewUnavailable("Animate 场景编号超出范围")
        return keyframe_indexes(scenes[scene_index])


def coordinate(token):
    if token.startswith("#"):
        whole, _, part = token[1:].partition(".")
        value = int(whole, 16)
        if value >= 0x800000:
            value -= 0x1000000
        return (value + int(part.ljust(2, "0"), 16) / 256) / 20
    value = float(token)
    if not math.isfinite(value) or abs(value) > 1e8:
        raise ValueError("Animate 路径坐标超出范围")
    return value / 20


def segments(payload):
    if len(payload) > 512 * 1024:
        raise DesignPreviewUnavailable("Animate 矢量路径过长")
    tokens = [match.group() for match in EDGE_TOKEN.finditer(payload) if not match.group().isspace()]
    if "".join(tokens) != re.sub(r"\s+", "", payload):
        raise DesignPreviewUnavailable("此 Animate 矢量路径需要在原应用中查看")
    point = None
    cursor = 0
    while cursor < len(tokens):
        operator = tokens[cursor]
        length = NUMBERS.get(operator, 0)
        values = tokens[cursor + 1:cursor + length + 1]
        if not length or len(values) != length:
            raise DesignPreviewUnavailable("Animate 矢量路径不完整")
        cursor += length + 1
        if operator == "S":
            continue
        coords = tuple(coordinate(token) for token in values)
        end = coords[-2:]
        if operator != "!" and point is not None and (point != end or length == 4):
            yield point, coords[:2] if length == 4 else None, end
        point = end


def outline(edges, *, closed):
    starts = defaultdict(list)
    for start, control, end in edges:
        starts[start].append((control, end))
    path = []
    while starts:
        start = point = next(iter(starts))
        path.append(f"M{start[0]:g} {start[1]:g}")
        while point in starts:
            control, end = starts[point].pop()
            if not starts[point]:
                del starts[point]
            if control is not None:
                path.append(f"Q{control[0]:g} {control[1]:g} {end[0]:g} {end[1]:g}")
            else:
                path.append(f"L{end[0]:g} {end[1]:g}")
            point = end
            if point == start:
                path.append("Z")
                break
        if closed and point != start:
            raise DesignPreviewUnavailable("Animate 填充轮廓不完整")
    return " ".join(path)


def color(value, default):
    return value if value and re.fullmatch(r"#[0-9a-fA-F]{6}", value) else default


def matrix(node, linear_scale=1):
    values = [number(node.get(key), default) for key, default in zip(("a", "b", "c", "d", "tx", "ty"), (1, 0, 0, 1, 0, 0))]
    values[:4] = [value * linear_scale for value in values[:4]]
    return "matrix(" + " ".join(str(value) for value in values) + ")"


def frame_elements(layer, index):
    frame = next((frame for frame in layer.findall("./frames/DOMFrame")
                  if (start := count(frame.get("index"))) <= index < start + count(frame.get("duration"), 1)), None)
    if frame is None:
        return [], 0
    return frame.findall("./elements/*"), index - count(frame.get("index"))


def symbol_frame(node, length, elapsed):
    first = count(node.get("firstFrame"))
    if node.get("symbolType") != "graphic" or node.get("loop") == "single frame":
        return first
    if not length:
        return 0
    offset = first + elapsed
    return min(offset, length - 1) if node.get("loop") == "play once" else offset % length


def alpha_multiplier(node):
    transform = node.find("color")
    if transform is None:
        return 1
    alpha = transform.find("Color")
    if alpha is None or any(key != "alphaMultiplier" for key in alpha.attrib):
        raise DesignPreviewUnavailable("此 Animate 颜色效果需要在原应用中查看")
    return number(alpha.get("alphaMultiplier"), 1, 0, 1)


def linear_component(value):
    value /= 255
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def srgb_component(value):
    return round(255 * (12.92 * value if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055))


def sampled_stops(stops):
    # resvg 的颜色插值在 sRGB 中进行。为 Animate 的线性光渐变补入采样点。
    for left, right in zip(stops, stops[1:]):
        yield left
        offset, ink, alpha = left
        next_offset, next_ink, next_alpha = right
        if offset == next_offset:
            continue
        start = [linear_component(int(ink[i:i + 2], 16)) for i in (1, 3, 5)]
        end = [linear_component(int(next_ink[i:i + 2], 16)) for i in (1, 3, 5)]
        for index in range(1, 32):
            amount = index / 32
            rgb = [srgb_component(a + (b - a) * amount) for a, b in zip(start, end)]
            yield offset + (next_offset - offset) * amount, "#%02x%02x%02x" % tuple(rgb), alpha + (next_alpha - alpha) * amount
    yield stops[-1]


class Stage:
    def __init__(self, root, svg, read, checkpoint):
        self.read = read
        self.checkpoint = checkpoint or (lambda: None)
        self.definitions = ET.SubElement(svg, "defs")
        self.bitmaps = {bitmap.get("name"): bitmap for bitmap in root.findall("./media/DOMBitmapItem")}
        self.symbol_paths = {entry.get("href", "").removesuffix(".xml"): entry.get("href", "")
                             for entry in root.findall("./symbols/Include")}
        self.symbols = {}
        self.images = {}
        self.gradients = {}
        self.patterns = {}
        self.remaining = 100000
        self.remaining_bitmap_bytes = 24 * 1024**2
        self.remaining_bitmap_pixels = 24 * 1024**2
        self.remaining_symbol_bytes = 24 * 1024**2

    def use(self, count=1):
        self.remaining -= count
        if self.remaining < 0:
            raise DesignPreviewUnavailable("Animate 舞台内容过多，请在原应用中查看")
        self.checkpoint()

    def scene(self, svg, timeline, index=0, depth=0, *, clipping=False, opacity=1):
        layers = timeline.findall("./layers/DOMLayer")
        kinds = [layer.get("layerType", "normal") for layer in layers]
        visibility = []
        masks = []
        for position, layer in enumerate(layers):
            self.use()
            visible = layer.get("visible") != "false"
            parent = count(layer.get("parentLayerIndex"), -1)
            inherited = ()
            if 0 <= parent < position:
                inherited = masks[parent]
                if kinds[parent] == "mask":
                    inherited = (*inherited, parent)
                elif kinds[parent] == "folder":
                    visible = visible and visibility[parent]
            if len(inherited) > 12:
                raise DesignPreviewUnavailable("Animate 遮罩嵌套过深")
            visibility.append(visible)
            masks.append(inherited)
        definitions = {}
        for position in range(len(layers) - 1, -1, -1):
            kind = kinds[position]
            if kind in {"guide", "folder", "mask"} or not visibility[position]:
                continue
            elements, elapsed = frame_elements(layers[position], index)
            if not elements:
                continue
            if kind == "masked" and not masks[position]:
                raise DesignPreviewUnavailable("Animate 图层缺少有效遮罩")
            target = svg
            for parent in masks[position]:
                if parent not in definitions:
                    identifier = f"mask{len(self.definitions)}"
                    mask = ET.SubElement(self.definitions, "mask", id=identifier, maskContentUnits="userSpaceOnUse")
                    definitions[parent] = identifier
                    mask_elements, mask_elapsed = frame_elements(layers[parent], index)
                    for element in mask_elements:
                        self.element(mask, element, depth, clipping=True, elapsed=mask_elapsed)
                target = ET.SubElement(target, "g", mask=f"url(#{definitions[parent]})")
            for element in elements:
                self.element(target, element, depth, clipping=clipping, opacity=opacity, elapsed=elapsed)

    def element(self, parent, node, depth, *, clipping=False, opacity=1, elapsed=0):
        self.use()
        if depth > 12:
            raise DesignPreviewUnavailable("Animate 场景嵌套过深")
        if node.get("isVisible") == "false":
            return
        if not clipping and (node.find("filters") is not None or node.get("blendMode", "normal") not in {"normal", "layer"}):
            raise DesignPreviewUnavailable("带滤镜或混合效果的 Animate 场景可使用原应用或已渲染预览")
        if not clipping:
            opacity *= alpha_multiplier(node)
            if not opacity:
                return
            # 符号的透明度应用到内部对象，重叠内容也保留各自的透明度。
            if opacity != 1 and node.tag not in {"DOMGroup", "DOMSymbolInstance"}:
                parent = ET.SubElement(parent, "g", opacity=str(opacity))
        transform = node.find("./matrix/Matrix")
        if transform is not None:
            parent = ET.SubElement(parent, "g", transform=matrix(transform))
        if node.tag == "DOMShape":
            self.shape(parent, node, clipping=clipping)
        elif node.tag == "DOMGroup":
            for child in node.findall("./members/*"):
                self.element(parent, child, depth + 1, clipping=clipping, opacity=opacity, elapsed=elapsed)
        elif node.tag in {"DOMRectangleObject", "DOMOvalObject"}:
            self.primitive(parent, node, clipping=clipping)
        elif node.tag in {"DOMStaticText", "DOMDynamicText", "DOMInputText"}:
            self.text(parent, node, clipping=clipping)
        elif node.tag == "DOMBitmapInstance" and clipping:
            return
        elif node.tag == "DOMBitmapInstance":
            self.bitmap(parent, node.get("libraryItemName", ""))
        elif node.tag == "DOMSymbolInstance":
            name = node.get("libraryItemName", "")
            if name not in self.symbols:
                try:
                    data = self.read(self.resource_name("LIBRARY", self.symbol_paths.get(name, f"{name}.xml")), XML_LIMIT)
                except KeyError as error:
                    raise DesignPreviewUnavailable("Animate 图库缺少符号文件") from error
                self.remaining_symbol_bytes -= len(data)
                if self.remaining_symbol_bytes < 0:
                    raise DesignPreviewUnavailable("Animate 舞台符号超出预览范围")
                timeline = xml(data, "DOMSymbolItem").find("./timeline/DOMTimeline")
                if timeline is None:
                    raise DesignPreviewUnavailable("Animate 符号缺少时间线")
                self.symbols[name] = timeline, frame_count(scene_frames(timeline))
            timeline, length = self.symbols[name]
            self.scene(parent, timeline, symbol_frame(node, length, elapsed), depth + 1, clipping=clipping, opacity=opacity)
        else:
            raise DesignPreviewUnavailable("此 Animate 场景含需由原应用绘制的内容，可使用已渲染预览")

    @staticmethod
    def resource_name(directory, value):
        relative = PurePosixPath(value)
        if not relative.parts or relative.is_absolute() or any(part == ".." or ":" in part or "\\" in part for part in relative.parts):
            raise DesignPreviewUnavailable("Animate 图库引用无效")
        return str(PurePosixPath(directory) / relative)

    def image_definition(self, name):
        if name in self.images:
            return self.images[name]
        item = self.bitmaps.get(name)
        if item is None:
            raise DesignPreviewUnavailable("Animate 位图缺少图库记录")
        original = item.get("href") or name
        binary = item.get("bitmapDataHRef")
        names = [self.resource_name("LIBRARY", original)]
        if binary:
            names.append(self.resource_name("bin", binary))
        decode_error = None
        for resource in names:
            try:
                data = self.read(resource, IMAGE_LIMIT)
            except KeyError:
                continue
            if resource.startswith("LIBRARY/") and not data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
                continue
            try:
                width, height, mime, payload = bitmap_image(data, self.checkpoint)
            except DesignPreviewUnavailable as error:
                decode_error = error
                continue
            self.remaining_bitmap_pixels -= width * height
            self.remaining_bitmap_bytes -= 4 * ((len(payload) + 2) // 3)
            if min(self.remaining_bitmap_pixels, self.remaining_bitmap_bytes) < 0:
                raise DesignPreviewUnavailable("Animate 舞台位图超出预览范围")
            identifier = f"bitmap{len(self.definitions)}"
            encoded = base64.b64encode(payload).decode("ascii")
            ET.SubElement(self.definitions, "image", id=identifier, width=str(width), height=str(height),
                          attrib={"xlink:href": f"data:image/{mime};base64,{encoded}"})
            self.images[name] = identifier, width, height
            return self.images[name]
        if decode_error is not None:
            raise decode_error
        raise DesignPreviewUnavailable("Animate 位图缺少可读取的原始文件或内嵌数据")

    def bitmap(self, parent, name, transform=None):
        identifier, _, _ = self.image_definition(name)
        attributes = {"xlink:href": f"#{identifier}"}
        if transform is not None:
            # 位图填充的线性系数以 twip/像素记录，平移仍是舞台像素。
            attributes["transform"] = matrix(transform, linear_scale=0.05)
        ET.SubElement(parent, "use", attrib=attributes)

    def pattern(self, node):
        name = node.get("bitmapPath", "")
        _, width, height = self.image_definition(name)
        identifier = f"pattern{len(self.definitions)}"
        attributes = {"id": identifier, "patternUnits": "userSpaceOnUse", "width": str(width), "height": str(height)}
        transform = node.find("./matrix/Matrix")
        if transform is not None:
            attributes["patternTransform"] = matrix(transform, linear_scale=0.05)
        self.bitmap(ET.SubElement(self.definitions, "pattern", attrib=attributes), name)
        return identifier

    def paint(self, node, kind):
        if node is not None and node.tag == "SolidColor":
            return {kind: color(node.get("color"), "#000000"),
                    f"{kind}-opacity": str(number(node.get("alpha"), 1, 0, 1))}
        if node is not None and node.tag == "BitmapFill" and node.get("bitmapIsClipped") == "false":
            if node not in self.patterns:
                self.patterns[node] = self.pattern(node)
            return {kind: f"url(#{self.patterns[node]})"}
        if node is None or node.tag not in {"LinearGradient", "RadialGradient"}:
            raise DesignPreviewUnavailable("此 Animate 填充或描边需要在原应用中查看")
        if node not in self.gradients:
            self.gradients[node] = self.gradient(node)
        return {kind: f"url(#{self.gradients[node]})"}

    def filled_geometry(self, parent, tag, geometry, fill, *, clipping=False):
        if fill is None:
            return
        if clipping:
            ET.SubElement(parent, tag, attrib={**geometry, "fill": "#ffffff"})
        elif fill.tag == "BitmapFill" and fill.get("bitmapIsClipped") != "false":
            identifier = f"textureClip{len(self.definitions)}"
            clip = ET.SubElement(self.definitions, "clipPath", id=identifier)
            ET.SubElement(clip, tag, attrib=geometry)
            group = ET.SubElement(parent, "g", attrib={"clip-path": f"url(#{identifier})"})
            self.bitmap(group, fill.get("bitmapPath", ""), fill.find("./matrix/Matrix"))
        else:
            ET.SubElement(parent, tag, attrib={**geometry, **self.paint(fill, "fill")})

    def gradient(self, node):
        identifier = f"gradient{len(self.definitions)}"
        attributes = {"id": identifier, "gradientUnits": "userSpaceOnUse"}
        transform = node.find("./matrix/Matrix")
        if transform is not None:
            attributes["gradientTransform"] = matrix(transform)
        spread = node.get("spreadMethod", "pad")
        if spread in {"reflect", "repeat"}:
            attributes["spreadMethod"] = spread
        if node.tag == "LinearGradient":
            attributes.update({"x1": str(-GRADIENT_RADIUS), "y1": "0", "x2": str(GRADIENT_RADIUS), "y2": "0"})
            name = "linearGradient"
        else:
            focal = number(node.get("focalPointRatio"), 0, -1, 1) * GRADIENT_RADIUS
            attributes.update({"cx": "0", "cy": "0", "fx": str(focal), "fy": "0", "r": str(GRADIENT_RADIUS)})
            name = "radialGradient"
        entries = node.findall("GradientEntry")
        if not 1 <= len(entries) <= 15:
            raise DesignPreviewUnavailable("Animate 渐变颜色点数超出预览范围")
        steps = sorted(((number(entry.get("ratio"), 0, 0, 1), color(entry.get("color"), "#000000"),
                         number(entry.get("alpha"), 1, 0, 1)) for entry in entries), key=lambda item: item[0])
        gradient = ET.SubElement(self.definitions, name, attrib=attributes)
        stops = sampled_stops(steps) if node.get("interpolationMethod") == "linearRGB" else steps
        for offset, ink, alpha in stops:
            self.use()
            ET.SubElement(gradient, "stop", offset=f"{offset:.9g}", attrib={"stop-color": ink, "stop-opacity": str(alpha)})
        return identifier

    def primitive(self, parent, node, *, clipping=False):
        x, y, width, height = (number(node.get(key), 0) for key in ("x", "y", "objectWidth", "objectHeight"))
        if min(width, height) <= 0:
            return
        fill = node.find("./fill/*")
        if node.tag == "DOMRectangleObject":
            corners = {number(node.get(key), 0) for key in ("topLeftRadius", "topRightRadius", "bottomLeftRadius", "bottomRightRadius")}
            if len(corners) > 1 or min(corners) < 0:
                raise DesignPreviewUnavailable("此 Animate 矩形圆角需要在原应用中查看")
            tag = "rect"
            geometry = {"x": str(x), "y": str(y), "width": str(width), "height": str(height), "rx": str(next(iter(corners)))}
        else:
            if number(node.get("startAngle"), 0) != 0 or number(node.get("endAngle"), 360) not in {0, 360} or number(node.get("innerRadius"), 0):
                raise DesignPreviewUnavailable("此 Animate 圆弧需要在原应用中查看")
            tag = "ellipse"
            geometry = {"cx": str(x + width / 2), "cy": str(y + height / 2), "rx": str(width / 2), "ry": str(height / 2)}
        self.filled_geometry(parent, tag, geometry, fill, clipping=clipping)
        stroke = node.find("./stroke/*")
        if not clipping and stroke is not None:
            attrs = self.paint(stroke.find("./fill/*") if stroke.tag == "SolidStroke" else None, "stroke")
            attrs["stroke-width"] = str(number(stroke.get("weight"), 1, 0, 256))
            ET.SubElement(parent, tag, attrib={**geometry, **attrs, "fill": "none"})

    def text(self, parent, node, *, clipping=False):
        runs = [(run.findtext("characters", ""), run.find("./textAttrs/DOMTextAttrs"))
                for run in node.findall("./textRuns/DOMTextRun")]
        if not any(text for text, _ in runs):
            return
        if node.get("renderAsHTML") == "true" or node.get("orientation", "horizontal") != "horizontal":
            raise DesignPreviewUnavailable("此 Animate 文字版式需要在原应用中查看")
        first = next((attrs for text, attrs in runs if text and attrs is not None), ET.Element("attributes"))
        x = number(node.get("left"), 0)
        width = number(node.get("width"), 0, 0)
        alignment = first.get("alignment")
        anchor = "middle" if alignment == "center" else "end" if alignment == "right" else "start"
        x += width / 2 if anchor == "middle" else width if anchor == "end" else 0
        y = number(node.get("top"), 0)
        size = number(first.get("size"), 12, 1, 1024)
        leading = max(1, size + number(first.get("lineSpacing"), 0, -1024, 1024))
        line = ET.SubElement(parent, "text", x=str(x), y=str(y + size), attrib={"text-anchor": anchor, "xml:space": "preserve"})
        for value, attrs in runs:
            self.use(len(value))
            attrs = attrs if attrs is not None else first
            for index, part in enumerate(value.replace("\r\n", "\n").replace("\r", "\n").split("\n")):
                if index:
                    y += leading
                    line = ET.SubElement(parent, "text", x=str(x), y=str(y + size), attrib={"text-anchor": anchor, "xml:space": "preserve"})
                ink = color(attrs.get("fillColor"), "#000000")
                font = attrs.get("face", "sans-serif")[:160]
                properties = {"font-family": font, "fill": "#ffffff" if clipping else ink,
                              "font-size": str(number(attrs.get("size"), size, 1, 1024)),
                              "fill-opacity": "1" if clipping else str(number(attrs.get("alpha"), 1, 0, 1))}
                ET.SubElement(line, "tspan", attrib=properties).text = part

    def shape(self, parent, node, *, clipping=False):
        fills = {style.get("index"): style.find("*") for style in node.findall("./fills/FillStyle")}
        strokes = {style.get("index"): style.find("SolidStroke") for style in node.findall("./strokes/StrokeStyle")}
        groups, lines = defaultdict(list), defaultdict(list)
        for edge in node.findall("./edges/Edge"):
            pieces = list(segments(edge.get("edges", "")))
            self.use(1 + len(pieces))
            right, left, stroke = (edge.get(key, "0") for key in ("fillStyle1", "fillStyle0", "strokeStyle"))
            if right != "0" and right != left:
                groups[right].extend(pieces)
            if left != "0" and left != right:
                groups[left].extend((end, control, start) for start, control, end in pieces)
            if not clipping and stroke != "0":
                lines[stroke].extend(pieces)
        for index, pieces in groups.items():
            if fills.get(index) is None:
                raise DesignPreviewUnavailable("Animate 矢量形状缺少填充记录")
            self.filled_geometry(parent, "path", {"d": outline(pieces, closed=True)}, fills[index], clipping=clipping)
        for index, pieces in lines.items():
            style = strokes.get(index)
            ink = style.find("./fill/*") if style is not None else None
            attrs = self.paint(ink, "stroke")
            attrs.update({"fill": "none", "stroke-width": str(number(style.get("weight"), 1, 0, 256)),
                          "stroke-linecap": "round", "stroke-linejoin": "round"})
            ET.SubElement(parent, "path", d=outline(pieces, closed=False), attrib=attrs)


def fla_image(file, scene_index, extent, checkpoint, *, frame_index=None):
    from PIL import Image
    import resvg_py

    with document(file) as (root, read):
        scenes = root.findall("./timelines/DOMTimeline")
        if not 0 <= scene_index < len(scenes):
            raise DesignPreviewUnavailable("Animate 场景编号超出范围")
        scene = scenes[scene_index]
        if frame_index is not None and frame_index not in keyframe_indexes(scene):
            raise DesignPreviewUnavailable("此帧没有保存关键帧")
        details = project_details(root, scenes)
        width, height = details["width"], details["height"]
        scale = min(1, extent / max(width, height))
        svg = ET.Element("svg", attrib={"xmlns": "http://www.w3.org/2000/svg", "xmlns:xlink": "http://www.w3.org/1999/xlink",
                                        "viewBox": f"0 0 {width} {height}", "width": str(max(1, round(scale * width))),
                                        "height": str(max(1, round(scale * height)))})
        ET.SubElement(svg, "rect", width=str(width), height=str(height), fill=color(root.get("backgroundColor"), "#ffffff"))
        Stage(root, svg, read, checkpoint).scene(svg, scene, frame_index or 0)
        data = resvg_py.svg_to_bytes(svg_string=ET.tostring(svg, encoding="unicode"))
        return Image.open(io.BytesIO(bytes(data))), details
