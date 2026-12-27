"""读取 Adobe XD 的画板索引和单画板图形。"""

import base64
from dataclasses import dataclass
import io
import json
import math
import re
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from design_previews import DesignPreviewUnavailable, PREVIEW_BYTES
from svg_artboards import number, rasterize_svg, svg_node


SHARED = "resources/graphics/graphicContent.agc"
PASTEBOARD = "artwork/pasteboard/graphics/graphicContent.agc"
BOARD_PATH = re.compile(r"artwork/(artboard-([0-9a-fA-F-]{36}))/graphics/graphicContent\.agc")
RESOURCE_ID = re.compile(r"[0-9a-zA-Z_-]{1,100}")
MAX_GRAPHICS = 32 << 20
IDENTITY = (1, 0, 0, 1, 0, 0)


@dataclass(frozen=True)
class Board:
    member: str
    identifier: str
    name: str
    bounds: dict


def _payload(archive, member, maximum):
    entry = archive.NameToInfo.get(member)
    if entry and 0 < entry.file_size <= maximum and not entry.flag_bits & 1:
        return archive.read(entry)
    return None


def _json(archive, member):
    data = _payload(archive, member, MAX_GRAPHICS)
    value = json.loads(data) if data is not None else {}
    if not isinstance(value, dict):
        raise DesignPreviewUnavailable("Adobe XD 图形索引结构无效")
    return value


def _boards(archive):
    manifest = _json(archive, "manifest")
    artwork = next((item for item in manifest.get("children", ()) if item.get("path") == "artwork"), {})
    entries = {}
    for item in artwork.get("children", ())[:4096]:
        member = f'artwork/{item.get("path")}/graphics/graphicContent.agc'
        if (match := BOARD_PATH.fullmatch(member)) and member in archive.NameToInfo:
            name = str(item.get("name") or "未命名画板")[:160]
            entries[member] = Board(member, match[2], name, item.get("uxdesign#bounds") or {})
    for member in archive.NameToInfo:
        if member not in entries and (match := BOARD_PATH.fullmatch(member)):
            entries[member] = Board(member, match[2], "未命名画板", {})
        if len(entries) >= 4096:
            break
    if any(not item.bounds or item.name == "未命名画板" for item in entries.values()):
        dimensions = _json(archive, SHARED).get("artboards") or {}
        for member, item in entries.items():
            record = dimensions.get(item.identifier) or {}
            entries[member] = Board(member, item.identifier, str(record.get("name") or item.name)[:160],
                                    item.bounds or record)
    if not entries and (item := archive.NameToInfo.get(PASTEBOARD)) and item.file_size > 140:
        if _json(archive, PASTEBOARD).get("children"):
            return [Board(PASTEBOARD, "", "自由画布", {})]
    return list(entries.values())


def xd_details(path):
    from PIL import Image

    try:
        with ZipFile(path) as archive:
            boards = _boards(archive)
            result = {"artboard_catalogue": [{"name": item.name} for item in boards], "preview_page_count": len(boards)}
            for name in ("preview.png", "thumbnail.png"):
                entry = archive.NameToInfo.get(name)
                if entry and 0 < entry.file_size <= PREVIEW_BYTES and not entry.flag_bits & 1:
                    try:
                        with archive.open(entry) as stream, Image.open(stream, formats=["PNG", "JPEG"]) as image:
                            result.update(preview_width=image.width, preview_height=image.height)
                        break
                    except (OSError, ValueError):
                        continue
        return result
    except (BadZipFile, ValueError, TypeError, AttributeError, KeyError, RecursionError) as error:
        raise DesignPreviewUnavailable("无法读取 Adobe XD 的画板目录") from error


def _matrix(transform):
    source = transform or {}
    return tuple(number(source.get(key), default) for key, default in zip(("a", "b", "c", "d", "tx", "ty"), IDENTITY))


def _matrix_attribute(values):
    return "matrix(" + " ".join(map(str, values)) + ")"


def _ux(node):
    return (node.get("meta") or {}).get("ux") or {}


def _children(node):
    kind = node.get("type")
    branch = node.get("group" if kind == "syncRef" else kind) or {}
    return [child for child in branch.get("children", ()) if isinstance(child, dict)]


def _rgba(value):
    value = value or {}
    components = value.get("value") or {}
    return tuple(round(min(255, max(0, number(components.get(key))))) for key in ("r", "g", "b")) + (
        round(255 * min(1, max(0, number(value.get("alpha"), 1)))),
    )


def _paint(color):
    r, g, b, a = _rgba(color)
    return f"#{r:02x}{g:02x}{b:02x}", a / 255


def _geometry(shape):
    kind = shape.get("type")
    if kind == "rect":
        x, y, w, h = (number(shape.get(key)) for key in ("x", "y", "width", "height"))
        if min(w, h) <= 0:
            return None
        radius = shape.get("r")
        corners = radius if isinstance(radius, list) and len(radius) == 4 else [radius] * 4
        a, b, c, d = (min(w, h, max(0, number(rad))) for rad in corners)
        # 相邻圆角之和超过边长时按比例缩小。
        ratio = min(1, w / max(1, a + b, c + d), h / max(1, a + d, b + c))
        a, b, c, d = (rad * ratio for rad in (a, b, c, d))
        if a or b or c or d:
            right, bottom = x + w, y + h
            return "path", {"d": (f"M{x+a},{y}H{right-b}A{b},{b} 0 0 1 {right},{y+b}"
                                  f"V{bottom-c}A{c},{c} 0 0 1 {right-c},{bottom}"
                                  f"H{x+d}A{d},{d} 0 0 1 {x},{bottom-d}V{y+a}A{a},{a} 0 0 1 {x+a},{y}Z")}
        return "rect", dict(x=x, y=y, width=w, height=h)
    if kind in {"circle", "ellipse", "line"}:
        keys = {"circle": ("cx", "cy", "r"), "ellipse": ("cx", "cy", "rx", "ry"),
                "line": ("x1", "y1", "x2", "y2")}[kind]
        return kind, {key: number(shape.get(key)) for key in keys}
    if kind in {"polygon", "polyline"}:
        points = shape.get("points") or []
        if 2 <= len(points) <= 20_000:
            corners = [(number(point.get("x")), number(point.get("y"))) for point in points]
            radius = number(shape.get("uxdesign#cornerRadius"))
            if kind == "polygon" and radius > 0 and len(corners) >= 3:
                commands = []
                for i, corner in enumerate(corners):
                    before, after = corners[i-1], corners[(i+1) % len(corners)]
                    start, end = (_corner_point(corner, neighbour, radius) for neighbour in (before, after))
                    commands.append(f"{'L' if commands else 'M'}{start[0]},{start[1]}"
                                    f"Q{corner[0]},{corner[1]} {end[0]},{end[1]}")
                return "path", {"d": " ".join(commands) + "Z"}
            return kind, {"points": " ".join(f"{x},{y}" for x, y in corners)}
    if kind == "path":
        path = shape.get("path")
        if isinstance(path, str) and len(path) <= 2 << 20:
            return "path", {"d": path}
    return None


def _corner_point(vertex, neighbour, radius):
    length = math.dist(vertex, neighbour)
    ratio = min(.5, radius / length) if length else 0
    return tuple(a + (b-a)*ratio for a, b in zip(vertex, neighbour))


def _geometry_bounds(geometry):
    kind, data = geometry
    if kind == "rect":
        x, y, w, h = (data[key] for key in ("x", "y", "width", "height"))
        return x, y, x+w, y+h
    if kind == "path":
        from fontTools.pens.boundsPen import BoundsPen
        from fontTools.svgLib.path import parse_path

        pen = BoundsPen(None)
        parse_path(data["d"], pen)
        return pen.bounds
    if kind in {"ellipse", "circle"}:
        cx, cy = data["cx"], data["cy"]
        rx, ry = (data.get(key, data.get("r")) for key in ("rx", "ry"))
        return cx-rx, cy-ry, cx+rx, cy+ry
    if kind in {"polygon", "polyline"}:
        xs, ys = zip(*(tuple(map(float, pair.split(","))) for pair in data["points"].split()))
        return min(xs), min(ys), max(xs), max(ys)
    return None


def _pasteboard_bounds(nodes):
    def coordinates(layers, transform, depth):
        if depth > 48:
            raise DesignPreviewUnavailable("Adobe XD 自由画布的图层嵌套过深")
        for node in layers:
            if not node.get("visible", True):
                continue
            a, b, c, d, x, y = _matrix(node.get("transform"))
            e, f, g, h, u, v = transform
            matrix = (e*a+g*b, f*a+h*b, e*c+g*d, f*c+h*d, e*x+g*y+u, f*x+h*y+v)
            yield from coordinates(_children(node), matrix, depth + 1)
            if (geometry := _geometry(node.get("shape") or {})) and (rect := _geometry_bounds(geometry)):
                e, f, g, h, u, v = matrix
                for px in rect[::2]:
                    for py in rect[1::2]:
                        yield e*px+g*py+u, f*px+h*py+v

    points = list(coordinates(nodes, IDENTITY, 0))
    if not points:
        raise DesignPreviewUnavailable("自由画布没有可绘制的图形范围")
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs)-min(xs), max(ys)-min(ys)


class XdRenderer:
    def __init__(self, archive, bounds, resources, extent, checkpoint):
        self.archive = archive
        self.resources = resources
        self.extent = extent
        self.checkpoint = checkpoint
        x, y, w, h = bounds
        if not 0 < w <= 1_000_000 or not 0 < h <= 1_000_000:
            raise DesignPreviewUnavailable("Adobe XD 画板尺寸无效")
        scale = min(1, extent / max(w, h))
        self.root = ET.Element("svg", {"xmlns": "http://www.w3.org/2000/svg",
                                     "xmlns:xlink": "http://www.w3.org/1999/xlink",
                                     "width": str(max(1, round(w*scale))), "height": str(max(1, round(h*scale))),
                                     "viewBox": f"{x} {y} {w} {h}"})
        self.defs = svg_node(self.root, "defs")
        self.nodes = 0
        self.image_bytes = 0
        self.images = {}
        self.references = {}
        pending = list(_ux(resources).get("symbols") or ())
        indexed = 0
        while pending and indexed < 32_768:
            node = pending.pop()
            indexed += 1
            identifier = node.get("id") or node.get("guid")
            if isinstance(identifier, str):
                self.references.setdefault(identifier, node)
            pending.extend(_children(node))

    def layers(self, target, nodes, depth=0, origin=None):
        for node in nodes:
            if node.get("type") == "syncRef":
                node = self._resolve(node)
            if not node.get("visible", True):
                continue
            self.nodes += 1
            if self.nodes > 24_000 or depth > 48:
                raise DesignPreviewUnavailable("Adobe XD 画板图层超出预览范围")
            if self.checkpoint and self.nodes % 32 == 1:
                self.checkpoint()
            transform = _matrix(node.get("transform"))
            if origin is not None:
                if local := _ux(node).get("localTransform"):
                    transform = _matrix(local)
                else:
                    transform = (*transform[:4], transform[4] - origin[0], transform[5] - origin[1])
            style = node.get("style") or {}
            opacity = min(1, max(0, number(style.get("opacity", node.get("opacity")), 1)))
            layer = svg_node(target, "g", transform=_matrix_attribute(transform), opacity=opacity)
            clip = _ux(node).get("clipPathResources") or self._clip_reference(node)
            if clip:
                clip_id = f"clip-{self.nodes}"
                clip_svg = svg_node(self.defs, "clipPath", id=clip_id)
                for member in clip.get("children", ())[:256]:
                    if geometry := _geometry(member.get("shape") or {}):
                        self._shape(clip_svg, geometry, transform=_matrix_attribute(_matrix(member.get("transform"))))
                layer.set("clip-path", f"url(#{clip_id})")
            self._shadow(layer, style)
            if node.get("type") == "text":
                self._text(layer, node.get("text") or {}, style)
            elif geometry := _geometry(node.get("shape") or {}):
                self._draw(layer, geometry, style)
            else:
                self.layers(layer, _children(node), depth + 1)

    def _resolve(self, node):
        source = self.references.get(node.get("syncSourceGuid")) or {}
        for _ in range(12):
            if source.get("type") != "syncRef":
                break
            source = {**self.references.get(source.get("syncSourceGuid"), {}), **{
                key: value for key, value in source.items() if key not in {"type", "syncSourceGuid"}
            }}
        return {**source, **{key: value for key, value in node.items() if key != "type"},
                "type": source.get("type") or "group"}

    def _shadow(self, layer, style):
        for effect in (style.get("filters") or ())[:8]:
            if effect.get("type") != "dropShadow" or effect.get("visible") is False:
                continue
            shadows = (effect.get("params") or {}).get("dropShadows") or []
            if not shadows:
                continue
            shadow = shadows[0]
            color, opacity = _paint(shadow.get("color"))
            identifier = f"shadow-{len(self.defs)}"
            filt = svg_node(self.defs, "filter", id=identifier, x="-30%", y="-30%", width="160%", height="160%")
            svg_node(filt, "feDropShadow", dx=number(shadow.get("dx")), dy=number(shadow.get("dy")),
                     stdDeviation=min(72, max(0, number(shadow.get("r")))/2), flood_color=color, flood_opacity=opacity)
            layer.set("filter", f"url(#{identifier})")
            return

    def _clip_reference(self, node):
        style = node.get("style") or {}
        value = node.get("clipPath") or style.get("clipPath")
        reference = value.get("ref") if isinstance(value, dict) else value
        return (self.resources.get("clipPaths") or {}).get(reference) if isinstance(reference, str) else None

    @staticmethod
    def _shape(target, geometry, **options):
        tag, attributes = geometry
        return svg_node(target, tag, **attributes, **options)

    def _draw(self, layer, geometry, style):
        treatment = style.get("fill") or {}
        fill, alpha = self._fill(treatment)
        rule = "evenodd" if style.get("fillRule") == "evenodd" else "nonzero"
        if treatment.get("type") == "pattern":
            self._bitmap(layer, treatment.get("pattern") or {}, geometry, rule)
        elif fill != "none":
            self._shape(layer, geometry, fill=fill, fill_opacity=alpha, fill_rule=rule)
        stroke = style.get("stroke") or {}
        paint, opacity = self._fill(stroke)
        width = max(0, number(stroke.get("width")))
        if paint == "none" or width == 0:
            return
        settings = {"fill": "none", "stroke": paint, "stroke_width": width, "stroke_opacity": opacity,
                    "stroke_linecap": stroke.get("cap", "butt"), "stroke_linejoin": stroke.get("join", "miter")}
        if geometry[0] != "line" and stroke.get("align") == "inside":
            clip = f"stroke-{len(self.defs)}"
            self._shape(svg_node(self.defs, "clipPath", id=clip), geometry, clip_rule=rule)
            settings.update(clip_path=f"url(#{clip})", stroke_width=2*width)
        self._shape(layer, geometry, **settings)

    def _fill(self, style):
        kind = style.get("type")
        if kind == "solid":
            return _paint(style.get("color"))
        if kind == "gradient":
            return self._gradient(style.get("gradient") or {}), 1
        return "none", 1

    def _gradient(self, gradient):
        ux = _ux(gradient)
        reference = gradient.get("ref")
        content = ux.get("gradientResources") or (self.resources.get("gradients") or {}).get(reference) or gradient
        stops = [(min(1, max(0, number(stop.get("offset")))), _rgba(stop.get("color")))
                 for stop in (content.get("stops") or ())[:128]]
        if not stops:
            return "none"
        if content.get("type") == "angular":
            return self._angular(ux, stops)
        kind, defaults = ("radialGradient", {"cx": .5, "cy": .5, "r": .5, "fx": .5, "fy": .5}) if content.get(
            "type") == "radial" else ("linearGradient", {"x1": 0, "y1": 0, "x2": 0, "y2": 1})
        identifier = f"paint-{len(self.defs)}"
        attrs = {key: number(gradient.get(key), default) for key, default in defaults.items()}
        if gradient.get("transform"):
            attrs["gradientTransform"] = _matrix_attribute(_matrix(gradient["transform"]))
        attrs["gradientUnits"] = "userSpaceOnUse" if gradient.get("units") == "userSpaceOnUse" else "objectBoundingBox"
        node = svg_node(self.defs, kind, id=identifier, **attrs)
        for offset, (r, g, b, a) in stops:
            svg_node(node, "stop", offset=offset, stop_color=f"#{r:02x}{g:02x}{b:02x}", stop_opacity=a/255)
        return f"url(#{identifier})"

    def _angular(self, ux, stops):
        import numpy as np
        from PIL import Image

        if len(self.defs) > 1024:
            return "none"
        positions, colors = zip(*sorted(stops, key=lambda stop: stop[0]))
        axis = (np.arange(160) + .5) / 160
        turns = (np.arctan2(axis[:, None]-number(ux.get("y"), .5), axis[None, :]-number(ux.get("x"), .5)) /
                 (2 * math.pi) - number(ux.get("rotation"))/360) % 1
        rgba = np.stack([np.interp(turns, positions, values) for values in zip(*colors)], axis=-1)
        identifier = f"paint-{len(self.defs)}"
        pattern = svg_node(self.defs, "pattern", id=identifier, width=1, height=1, patternContentUnits="objectBoundingBox")
        with Image.fromarray(rgba.astype(np.uint8)) as image, io.BytesIO() as buffer:
            image.save(buffer, "PNG")
            image_svg = svg_node(pattern, "image", width=1, height=1, preserveAspectRatio="none")
            image_svg.set("xlink:href", "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii"))
        return f"url(#{identifier})"

    def _bitmap(self, layer, data, geometry, rule):
        from PIL import Image

        ux = _ux(data)
        uid = ux.get("uid")
        if not isinstance(uid, str) or not RESOURCE_ID.fullmatch(uid):
            return
        bounds = _geometry_bounds(geometry)
        if bounds is None:
            return
        if uid not in self.images:
            payload = _payload(self.archive, f"resources/{uid}", 48 << 20)
            if not payload or len(self.images) >= 64 or self.image_bytes > 48 << 20:
                return
            try:
                with Image.open(io.BytesIO(payload), formats=["PNG", "JPEG", "WEBP", "GIF"]) as image, io.BytesIO() as buffer:
                    if image.width * image.height > 80_000_000:
                        return
                    ratio = image.width / image.height
                    mime = "jpeg" if image.format == "JPEG" else "png"
                    # 尺寸合适的 PNG/JPEG 直接交给绘制器，避免先解码再重新压缩。
                    if image.format in {"PNG", "JPEG"} and max(image.size) <= self.extent:
                        embedded = payload
                    else:
                        if mime == "jpeg":
                            image.draft("RGB", (self.extent, self.extent))
                        image.thumbnail((self.extent, self.extent))
                        image.save(buffer, mime.upper(), quality=88, compress_level=2)
                        embedded = buffer.getvalue()
                    uri = f"data:image/{mime};base64," + base64.b64encode(embedded).decode("ascii")
            except (OSError, ValueError):
                return
            self.image_bytes += len(uri)
            identifier = f"image-{len(self.images)}"
            node = svg_node(self.defs, "image", id=identifier, width=1, height=1, preserveAspectRatio="none")
            node.set("xlink:href", uri)
            self.images[uid] = identifier, ratio
        x, y, right, bottom = bounds
        width, height = right-x, bottom-y
        if min(width, height) <= 0:
            return
        image_id, ratio = self.images[uid]
        draw_w, draw_h = width, height
        if ux.get("scaleBehavior") == "cover":
            draw_w, draw_h = max(width, height*ratio), max(height, width/ratio)
        elif ux.get("scaleBehavior") == "contain":
            draw_w, draw_h = min(width, height*ratio), min(height, width/ratio)
        scale = min(40, max(.02, number(ux.get("scale"), 1)))
        draw_w, draw_h = draw_w*scale, draw_h*scale
        px = x + (width-draw_w)/2 + width*number(ux.get("offsetX"))
        py = y + (height-draw_h)/2 + height*number(ux.get("offsetY"))
        identifier = f"bitmap-clip-{len(self.defs)}"
        self._shape(svg_node(self.defs, "clipPath", id=identifier), geometry, clip_rule=rule)
        clipped = svg_node(layer, "g", clip_path=f"url(#{identifier})")
        node = svg_node(clipped, "use", transform=f"translate({px} {py}) scale({draw_w} {draw_h})")
        node.set("xlink:href", "#" + image_id)

    def _text(self, layer, content, style):
        raw = str(content.get("rawText") or "")[:100_000]
        if not raw:
            return
        # XD 的字符区间使用 UTF-16 码元，中文与表情也能按保存的行位置绘制。
        encoded = raw.encode("utf-16-le", errors="replace")
        default = style.get("font") or {}
        paint, opacity = self._fill(style.get("fill") or {})
        if paint == "none":
            paint = "#000000"
        count = 0
        for paragraph in (content.get("paragraphs") or ())[:512]:
            for line in (paragraph.get("lines") or ())[:512]:
                for span in line[:256]:
                    start, end = (max(0, int(number(span.get(key)))) for key in ("from", "to"))
                    text = encoded[2*start:2*end].decode("utf-16-le", errors="replace").strip("\r\n")
                    if not text:
                        continue
                    font = {**default, **((span.get("style") or {}).get("font") or {})}
                    name = str(font.get("family") or "Arial")[:100]
                    if name in {"Helvetica", "Helvetica Neue"}:
                        name = "Arial"
                    detail = str(font.get("style") or "").lower()
                    svg_node(layer, "text", x=number(span.get("x")), y=number(span.get("y")),
                             font_family=name, font_size=min(1000, max(1, number(font.get("size"), 12))),
                             font_weight="bold" if "bold" in detail else "normal",
                             font_style="italic" if "italic" in detail else "normal",
                             fill=paint, fill_opacity=opacity).text = text
                    count += 1
                    if count > 2048:
                        return


def xd_board_image(path, index, extent, checkpoint):
    try:
        with ZipFile(path) as archive:
            boards = _boards(archive)
            if not 0 <= index < len(boards):
                raise DesignPreviewUnavailable("找不到这个 Adobe XD 画板")
            board = boards[index]
            document = _json(archive, board.member)
            shared = _json(archive, SHARED) if (document.get("resources") or {}).get("href") else {}
            resources = {**(shared.get("resources") or {}), **(document.get("resources") or {})}
            nodes = document.get("children") or []
            if board.identifier:
                root = next((node for node in nodes if node.get("type") == "artboard"), {})
                bounds = board.bounds or (shared.get("artboards") or {}).get(board.identifier) or {}
                width, height = (number(bounds.get(key)) for key in ("width", "height"))
                origin = number(bounds.get("x")), number(bounds.get("y"))
                renderer = XdRenderer(archive, (0, 0, width, height), resources, extent, checkpoint)
                fill, opacity = renderer._fill((root.get("style") or {}).get("fill") or {})
                svg_node(renderer.root, "rect", width=width, height=height, fill=fill, fill_opacity=opacity)
                renderer.layers(renderer.root, _children(root), origin=origin)
            else:
                renderer = XdRenderer(archive, _pasteboard_bounds(nodes), resources, extent, checkpoint)
                renderer.layers(renderer.root, nodes)
        if checkpoint:
            checkpoint()
        return rasterize_svg(renderer.root)
    except (BadZipFile, ValueError, TypeError, AttributeError, KeyError, RecursionError) as error:
        raise DesignPreviewUnavailable("无法绘制这个 Adobe XD 画板") from error
