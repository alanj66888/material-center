"""从 Sketch 工程按需读取和绘制单个画板。"""

import base64
from dataclasses import dataclass
import io
import json
import math
from pathlib import PurePosixPath
import re
import textwrap
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from design_previews import ARCHIVED_DESIGNS, DesignPreviewUnavailable, PREVIEW_BYTES
from svg_artboards import number as _number, rasterize_svg, svg_node as _svg


JSON_LIMIT = 32 << 20
ASSET_LIMIT = 24 << 20
PAGE_PATH = re.compile(r"pages/[a-zA-Z0-9_-]+\.json")
POINT = re.compile(r"\{\s*([^,]+),\s*([^}]+)\s*\}")


def _member(archive, name, limit, *, optional=False):
    entry = archive.NameToInfo.get(name)
    if entry is None and optional:
        return None
    if entry is None or entry.flag_bits & 1 or not 0 < entry.file_size <= limit:
        raise DesignPreviewUnavailable("Sketch 工程中的预览数据不可用")
    return archive.read(entry)


def _json(archive, name, *, optional=False):
    data = _member(archive, name, JSON_LIMIT, optional=optional)
    result = {} if data is None else json.loads(data)
    if not isinstance(result, dict):
        raise DesignPreviewUnavailable("Sketch 工程索引结构无效")
    return result


def _frame(layer):
    frame = layer.get("frame") or {}
    return tuple(_number(frame.get(key)) for key in ("x", "y", "width", "height"))


def _layers(node):
    return [layer for layer in node.get("layers", ()) if isinstance(layer, dict)]


@dataclass(frozen=True)
class Artboard:
    identifier: str
    source: str
    name: str
    page: str


def _artboards(archive, checkpoint):
    meta = _json(archive, "meta.json", optional=True)
    indexed = meta.get("pagesAndArtboards") or {}
    pages = [name for name in archive.NameToInfo if PAGE_PATH.fullmatch(name)]
    if len(pages) > 2048:
        raise DesignPreviewUnavailable("Sketch 页面数量超出预览范围")
    entries = []
    for member in pages:
        if checkpoint:
            checkpoint()
        page_id = PurePosixPath(member).stem
        page = indexed.get(page_id) or {}
        page_name = str(page.get("name") or "未命名页面")[:140]
        if page.get("artboards"):
            for identifier, board in (page.get("artboards") or {}).items():
                name = str(board.get("name") or "未命名画板")[:140]
                entries.append(Artboard(identifier, member, name, page_name))
        else:
            content = _json(archive, member)
            for board in _layers(content):
                if board.get("_class") == "artboard" or (
                    board.get("_class") == "group" and board.get("groupBehavior") in (1, 2)
                ):
                    entries.append(Artboard(board["do_objectID"], member, str(board.get("name") or "未命名画板")[:140],
                                            str(content.get("name") or page_name)[:140]))
        if len(entries) > 4_096:
            raise DesignPreviewUnavailable("Sketch 画板数量超出预览范围")
    return entries


def sketch_details(path):
    from PIL import Image

    try:
        with ZipFile(path) as archive:
            boards = _artboards(archive, None)
            dimensions = {}
            for name in ARCHIVED_DESIGNS["sketch"]:
                entry = archive.NameToInfo.get(name)
                if entry and 0 < entry.file_size <= PREVIEW_BYTES and not entry.flag_bits & 1:
                    try:
                        with archive.open(entry) as source, Image.open(source, formats=["PNG", "JPEG"]) as preview:
                            dimensions = {"preview_width": preview.width, "preview_height": preview.height}
                        break
                    except (OSError, ValueError):
                        continue
    except (BadZipFile, ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
        raise DesignPreviewUnavailable("无法读取 Sketch 画板目录") from error
    return {**dimensions, "preview_page_count": len(boards), "sketch_artboards": [
        {"name": board.name, "page": board.page} for board in boards
    ]}


def _color(color):
    color = color or {}
    channels = [round(255 * min(1, max(0, _number(color.get(channel))))) for channel in ("red", "green", "blue")]
    return "#%02x%02x%02x" % tuple(channels), min(1, max(0, _number(color.get("alpha"), 1)))


def _point(text, width=1, height=1):
    match = POINT.fullmatch(text) if isinstance(text, str) else None
    return (_number(match[1]) * width, _number(match[2]) * height) if match else (0, 0)


def _outline(layer, width, height):
    kind = layer.get("_class")
    if kind == "oval":
        x, y = width / 2, height / 2
        return f"M0,{y}A{x},{y} 0 1 0 {width},{y}A{x},{y} 0 1 0 0,{y}Z"
    points = layer.get("points") or []
    if points:
        if len(points) > 20_000:
            raise DesignPreviewUnavailable("Sketch 路径节点过多")
        first = _point(points[0].get("point"), width, height)
        result = [f"M{first[0]},{first[1]}"]
        previous = points[0]
        closed = layer.get("isClosed", True)
        tail = points[1:] + points[:1] if closed else points[1:]
        for point in tail:
            x, y = _point(point.get("point"), width, height)
            if previous.get("hasCurveFrom") or point.get("hasCurveTo"):
                a = _point(previous["curveFrom"] if previous.get("hasCurveFrom") else previous.get("point"), width, height)
                b = _point(point["curveTo"] if point.get("hasCurveTo") else point.get("point"), width, height)
                result.append(f"C{a[0]},{a[1]} {b[0]},{b[1]} {x},{y}")
            else:
                result.append(f"L{x},{y}")
            previous = point
        return " ".join(result) + ("Z" if closed else "")
    if kind not in {"rectangle", "slice"}:
        return ""
    radius = min(width / 2, height / 2, max(0, _number(layer.get("fixedRadius"))))
    if not radius:
        return f"M0,0 H{width} V{height} H0 Z"
    return (f"M{radius},0 H{width-radius} Q{width},0 {width},{radius} V{height-radius} "
            f"Q{width},{height} {width-radius},{height} H{radius} Q0,{height} 0,{height-radius} V{radius} Q0,0 {radius},0 Z")


class SketchRenderer:
    def __init__(self, archive, board, page, extent, checkpoint):
        self.archive = archive
        self.page = page
        self.checkpoint = checkpoint
        self.extent = extent
        _, _, self.width, self.height = _frame(board)
        if not 0 < self.width <= 1_000_000 or not 0 < self.height <= 1_000_000:
            raise DesignPreviewUnavailable("Sketch 画板尺寸无效")
        scale = min(1, extent / max(self.width, self.height))
        self.root = ET.Element("svg", {"xmlns": "http://www.w3.org/2000/svg",
                                     "xmlns:xlink": "http://www.w3.org/1999/xlink",
                                     "viewBox": f"0 0 {self.width} {self.height}",
                                     "width": str(max(1, round(self.width * scale))),
                                     "height": str(max(1, round(self.height * scale)))})
        self.defs = _svg(self.root, "defs")
        self.nodes = self.painted = 0
        self.bitmaps = {}
        self.bitmap_bytes = 0
        self.symbols = None
        if board.get("hasBackgroundColor"):
            paint, opacity = _color(board.get("backgroundColor"))
            _svg(self.root, "rect", width=self.width, height=self.height, fill=paint, fill_opacity=opacity)
            self.painted += 1
        self._children(self.root, _layers(board), 0, {})

    def _children(self, output, layers, depth, overrides):
        group = output
        for layer in layers:
            if layer.get("shouldBreakMaskChain"):
                group = output
            self._layer(group, layer, depth, overrides)
            if layer.get("hasClippingMask") and layer.get("isVisible", True):
                x, y, width, height = _frame(layer)
                if path := _outline(layer, width, height):
                    identifier = f"clip-{self.nodes}"
                    clip = _svg(self.defs, "clipPath", id=identifier)
                    _svg(clip, "path", d=path, transform=self._transform(layer, x, y, width, height))
                    group = _svg(output, "g", clip_path=f"url(#{identifier})")

    @staticmethod
    def _transform(layer, x, y, width, height):
        rx = -1 if layer.get("isFlippedHorizontal") else 1
        ry = -1 if layer.get("isFlippedVertical") else 1
        rotation = -_number(layer.get("rotation"))
        transform = f"translate({x} {y})"
        if rotation or rx != 1 or ry != 1:
            cx, cy = width / 2, height / 2
            transform += f" translate({cx} {cy}) rotate({rotation}) scale({rx} {ry}) translate({-cx} {-cy})"
        return transform

    def _layer(self, output, layer, depth, overrides):
        if not layer.get("isVisible", True):
            return
        self.nodes += 1
        if self.nodes > 20_000 or depth > 48:
            raise DesignPreviewUnavailable("Sketch 画板图层过多，无法生成预览")
        if self.checkpoint and self.nodes % 32 == 1:
            self.checkpoint()
        x, y, width, height = _frame(layer)
        if width < 0 or height < 0:
            return
        kind = layer.get("_class")
        style = layer.get("style") or {}
        opacity = _number((style.get("contextSettings") or {}).get("opacity"), 1)
        group = _svg(output, "g", transform=self._transform(layer, x, y, width, height), opacity=min(1, max(0, opacity)))
        if kind == "text":
            self._text(group, layer, width, overrides)
        elif kind == "bitmap":
            self._bitmap(group, layer.get("image") or {}, width, height)
        elif kind == "symbolInstance":
            self._symbol(group, layer, width, height, depth, overrides)
        elif kind == "shapeGroup":
            self._compound(group, layer)
        elif kind in {"rectangle", "oval", "shapePath", "triangle", "star", "polygon"}:
            if path := _outline(layer, width, height):
                self._paint(group, path, style)
        elif kind in {"group", "artboard", "symbolMaster", "section"}:
            if width and height and (_enabled(style, "fills") or _enabled(style, "borders")):
                self._paint(group, f"M0,0 H{width} V{height} H0 Z", style)
            self._children(group, _layers(layer), depth + 1, overrides)

    def _paint(self, group, path, style):
        for fill in _enabled(style, "fills"):
            paint, opacity = self._fill(fill)
            if paint != "none":
                _svg(group, "path", d=path, fill=paint, fill_opacity=opacity, fill_rule="evenodd")
                self.painted += 1
        for border in _enabled(style, "borders"):
            paint, opacity = self._fill(border)
            thickness = _number(border.get("thickness"), 1)
            if paint != "none" and thickness > 0:
                _svg(group, "path", d=path, fill="none", stroke=paint, stroke_width=thickness, stroke_opacity=opacity)
                self.painted += 1

    def _compound(self, group, layer):
        # 保留复合路径的偶奇填充；复杂布尔组合由 Sketch 复核。
        paths = []
        for child in _layers(layer)[:512]:
            if not child.get("isVisible", True):
                continue
            x, y, width, height = _frame(child)
            if not child.get("rotation") and not child.get("isFlippedHorizontal") and not child.get("isFlippedVertical"):
                points = []
                for start in child.get("points") or []:
                    if not isinstance(start, dict):
                        continue
                    point = dict(start)
                    for name in ("point", "curveFrom", "curveTo"):
                        px, py = _point(point.get(name), width, height)
                        point[name] = f"{{{px+x}, {py+y}}}"
                    points.append(point)
                if points:
                    paths.append(_outline({**child, "points": points}, 1, 1))
                    continue
            if path := _outline(child, width, height):
                child_group = _svg(group, "g", transform=self._transform(child, x, y, width, height))
                self._paint(child_group, path, layer.get("style") or child.get("style") or {})
        if paths:
            self._paint(group, " ".join(paths), layer.get("style") or {})

    def _fill(self, fill):
        kind = fill.get("fillType", 0)
        if kind == 0:
            return _color(fill.get("color"))
        gradient = fill.get("gradient") or {}
        gradient_type = gradient.get("gradientType")
        if kind != 1 or gradient_type not in (0, 1):
            return "none", 1
        start = _point(gradient.get("from"))
        end = _point(gradient.get("to"))
        identifier = f"gradient-{len(self.defs)}"
        if gradient_type == 0:
            node = _svg(self.defs, "linearGradient", id=identifier, x1=start[0], y1=start[1], x2=end[0], y2=end[1])
        else:
            node = _svg(self.defs, "radialGradient", id=identifier, cx=start[0], cy=start[1], r=math.dist(start, end))
        for stop in (gradient.get("stops") or [])[:100]:
            color, opacity = _color(stop.get("color"))
            _svg(node, "stop", offset=min(1, max(0, _number(stop.get("position")))), stop_color=color, stop_opacity=opacity)
        return f"url(#{identifier})", 1

    def _bitmap(self, group, reference, width, height):
        from PIL import Image

        name = reference.get("_ref")
        if not isinstance(name, str) or not name.startswith("images/") or len(PurePosixPath(name).parts) != 2:
            return
        if name not in self.bitmaps:
            try:
                data = _member(self.archive, name, ASSET_LIMIT, optional=True)
                if data is None:
                    return
                with Image.open(io.BytesIO(data)) as image, io.BytesIO() as buffer:
                    if image.width * image.height > 40_000_000:
                        return
                    image.thumbnail((self.extent, self.extent))
                    with image.convert("RGBA") as pixels:
                        pixels.save(buffer, "PNG")
                    payload = buffer.getvalue()
                    self.bitmap_bytes += len(payload)
                    if len(self.bitmaps) >= 64 or self.bitmap_bytes > 48 << 20:
                        raise DesignPreviewUnavailable("Sketch 画板的内嵌图片超出预览范围")
                    identifier = f"bitmap-{len(self.bitmaps)}"
                    image_node = _svg(self.defs, "image", id=identifier, width=1, height=1, preserveAspectRatio="none")
                    image_node.set("xlink:href", "data:image/png;base64," + base64.b64encode(payload).decode("ascii"))
                    self.bitmaps[name] = identifier
            except (OSError, ValueError, BadZipFile):
                return
        image = _svg(group, "use", transform=f"scale({width} {height})")
        image.set("xlink:href", "#" + self.bitmaps[name])
        self.painted += 1

    def _text(self, group, layer, width, overrides):
        content = layer.get("attributedString") or {}
        value = overrides.get((layer.get("do_objectID"), "stringValue"), content.get("string"))
        if not isinstance(value, str) or not value:
            return
        encoded = ((layer.get("style") or {}).get("textStyle") or {}).get("encodedAttributes") or {}
        spans = content.get("attributes") or []
        if spans:
            encoded = {**encoded, **(spans[0].get("attributes") or {})}
        font = (encoded.get("MSAttributedStringFontAttribute") or {}).get("attributes") or {}
        size = min(1000, max(1, _number(font.get("size"), 12)))
        color, opacity = _color(encoded.get("MSAttributedStringColorAttribute"))
        paragraph = encoded.get("paragraphStyle") or {}
        anchor = {1: "end", 2: "middle"}.get(paragraph.get("alignment"), "start")
        offset = {"end": width, "middle": width / 2, "start": 0}[anchor]
        name = str(font.get("name") or "sans-serif")[:100]
        name = re.sub(r"^(?:\.?(?:SFPro|SFCompact|AppleSystemUIFont)[^-]*)(?:-.*)?$", "Arial", name)
        line_height = _number(paragraph.get("maximumLineHeight"), size * 1.2) or size * 1.2
        columns = max(1, int(width / (size * .52)))
        lines = [part for line in value[:40_000].splitlines()
                 for part in (textwrap.wrap(line, width=columns, break_long_words=False, break_on_hyphens=False) or [""])]
        node = _svg(group, "text", font_family=name, font_size=size, fill=color, fill_opacity=opacity, text_anchor=anchor)
        for row, line in enumerate(lines[:200]):
            _svg(node, "tspan", x=offset, y=size + line_height * row).text = line
        self.painted += 1

    def _symbol(self, group, layer, width, height, depth, overrides):
        if self.symbols is None:
            self.symbols = {}
            doc = _json(self.archive, "document.json", optional=True)
            for item in doc.get("foreignSymbols") or ():
                master = item.get("symbolMaster")
                if isinstance(master, dict) and master.get("symbolID"):
                    self.symbols[master["symbolID"]] = master
            members = dict.fromkeys([self.page, *(board.source for board in _artboards(self.archive, self.checkpoint))])
            total = 0
            for page in members:
                total += self.archive.getinfo(page).file_size
                if total > 96 << 20:
                    break
                if self.checkpoint:
                    self.checkpoint()
                for item in _layers(_json(self.archive, page)):
                    if item.get("_class") == "symbolMaster" and item.get("symbolID"):
                        self.symbols[item["symbolID"]] = item
        identifier = overrides.get((layer.get("do_objectID"), "symbolID"), layer.get("symbolID"))
        master = self.symbols.get(identifier)
        if master is None:
            return
        _, _, original_width, original_height = _frame(master)
        if min(original_width, original_height) <= 0:
            return
        values = dict(overrides)
        for item in layer.get("overrideValues") or ():
            target, separator, prop = str(item.get("overrideName", "")).rpartition("_")
            if separator and prop in {"stringValue", "symbolID"} and "/" not in target:
                values[target, prop] = item.get("value")
        child = _svg(group, "g", transform=f"scale({width/original_width} {height/original_height})")
        self._children(child, _layers(master), depth + 1, values)


def _enabled(style, name):
    return [item for item in (style.get(name) or ())[:64] if isinstance(item, dict) and item.get("isEnabled", True)]


def sketch_board_image(path, index, extent, checkpoint):
    try:
        with ZipFile(path) as archive:
            boards = _artboards(archive, checkpoint)
            if not 0 <= index < len(boards):
                raise DesignPreviewUnavailable("Sketch 画板不存在")
            board = boards[index]
            document = _json(archive, board.source)
            layer = next((node for node in _layers(document) if node.get("do_objectID") == board.identifier), None)
            if layer is None:
                raise DesignPreviewUnavailable("Sketch 画板数据不完整")
            drawing = SketchRenderer(archive, layer, board.source, extent, checkpoint)
        if not drawing.painted:
            raise DesignPreviewUnavailable("Sketch 画板没有可显示的内容")
        if checkpoint:
            checkpoint()
        return rasterize_svg(drawing.root)
    except (BadZipFile, ValueError, TypeError, AttributeError, KeyError, RecursionError) as error:
        raise DesignPreviewUnavailable("无法读取此 Sketch 画板") from error
