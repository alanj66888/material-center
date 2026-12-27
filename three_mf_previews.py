"""读取 3MF 包的打印场景、材质与封面，原件保持只读。"""

from io import BytesIO
import re
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from glb_materials import BaseColor, IMAGE_PIXELS, read_base_texture
from mesh_raster import _linear


CORE = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
MATERIAL = "{http://schemas.microsoft.com/3dmanufacturing/material/2015/02}"
PRODUCTION_PATH = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}path"
RELATIONSHIP = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
MODEL_RELATIONSHIP = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
THUMBNAIL_RELATIONSHIP = "http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail"
UNIT_MM = {"micron": 0.001, "millimeter": 1, "centimeter": 10, "inch": 25.4, "foot": 304.8, "meter": 1000}
WRAP = {"wrap": 10497, "mirror": 33648, "clamp": 33071, "none": 33071}
DEFAULT_STYLE = BaseColor(factor=(0.38, 0.55, 0.72, 1), double_sided=True)


class ThreeMFPreviewLimit(ValueError):
    pass


def _part_name(path):
    path = unquote(path, errors="strict")
    name = path.removeprefix("/")
    if any(char in name for char in "\\:\0?#") or any(item in {"", ".", ".."} for item in name.split("/")):
        raise ValueError("3MF 包内路径无效")
    return name.casefold()


def _color(text):
    if not re.fullmatch(r"#[a-fA-F0-9]{6}(?:[a-fA-F0-9]{2})?", text):
        raise ValueError("3MF 材质颜色无效")
    return [value / 255 for value in bytes.fromhex(text[1:] + ("ff" if len(text) == 7 else ""))]


def _transform(entry, unit_ratio):
    import numpy as np

    matrix = np.identity(4)
    if value := entry.get("transform"):
        matrix[:, :3] = np.array([float(number) for number in value.split()]).reshape(4, 3)
    matrix[:3] *= unit_ratio
    if not np.isfinite(matrix).all():
        raise ValueError("3MF 物体变换无效")
    return matrix


class _Package:
    def __init__(self, archive, cancelled):
        self.archive = archive
        self.cancelled = cancelled
        entries = archive.infolist()
        if len(entries) > 8192:
            raise ThreeMFPreviewLimit("3MF 包内资源过多")
        self.entries = {}
        for entry in entries:
            if not entry.is_dir():
                name = _part_name(entry.filename)
                if name in self.entries:
                    raise ValueError("3MF 包内路径重复")
                self.entries[name] = entry
        self.models = {}
        self.styles = {}
        self.xml_budget = 32 << 20
        self.image_budget = 24 << 20
        self.texture_pixels = IMAGE_PIXELS
        self.composited_pixels = IMAGE_PIXELS
        self.read_meshes = {}
        self.relationships = self.xml("_rels/.rels", 128 << 10)

    def read(self, name, limit):
        if self.cancelled is not None:
            self.cancelled()
        entry = self.entries[name]
        if entry.flag_bits & 1:
            raise ValueError("此 3MF 部件已加密")
        if not 0 < entry.file_size <= limit:
            raise ThreeMFPreviewLimit("3MF 部件超出预览读取预算")
        return self.archive.read(entry)

    def xml(self, name, limit):
        payload = self.read(name, min(limit, self.xml_budget))
        self.xml_budget -= len(payload)
        if b"<!DOCTYPE" in payload or b"\0" in payload:
            raise ValueError("3MF XML 必须为不含文档类型声明的 UTF-8")
        return ET.fromstring(payload.decode("utf-8-sig"))

    def related_part(self, kind):
        return next((_part_name(item.attrib["Target"]) for item in self.relationships.findall(RELATIONSHIP)
                     if item.get("Type") == kind and item.get("TargetMode", "Internal") == "Internal"), None)

    def thumbnail(self):
        from PIL import Image, ImageOps

        try:
            part = self.related_part(THUMBNAIL_RELATIONSHIP)
            if part is None:
                return None
            with Image.open(BytesIO(self.read(part, 8 << 20)), formats=["PNG", "JPEG"]) as image:
                if image.width * image.height <= IMAGE_PIXELS:
                    with ImageOps.exif_transpose(image).convert("RGBA") as art:
                        with Image.new("RGBA", art.size, (234, 239, 244, 255)) as background:
                            return Image.alpha_composite(background, art).convert("RGB")
        except (Image.DecompressionBombError, ValueError, OSError, KeyError):
            return None
        return None

    def model(self, name):
        if name not in self.models:
            if len(self.models) >= 256:
                raise ThreeMFPreviewLimit("3MF 模型部件过多")
            root = self.xml(name, self.xml_budget)
            resources = root.find(CORE + "resources")
            if root.tag != CORE + "model" or resources is None:
                raise ValueError("3MF 缺少模型资源")
            indexed = {}
            for item in resources:
                if identifier := item.get("id"):
                    if identifier in indexed or len(indexed) >= 8192:
                        raise ValueError("3MF 模型资源编号重复或过多")
                    indexed[identifier] = item
            self.models[name] = (root, indexed, UNIT_MM[root.get("unit", "millimeter")])
        return self.models[name]

    def style(self, name, resources, identifier):
        import numpy as np

        key = (name, identifier)
        if key not in self.styles:
            resource = resources.get(identifier)
            values, style = None, DEFAULT_STYLE
            if resource is not None and resource.tag in {CORE + "basematerials", MATERIAL + "colorgroup"}:
                base = resource.tag == CORE + "basematerials"
                tag, key_name = (CORE + "base", "displaycolor") if base else (MATERIAL + "color", "color")
                colors = np.array([_color(item.attrib[key_name]) for item in resource.findall(tag)]).reshape(-1, 4)
                colors[:, :3] = _linear(colors[:, :3])
                values = colors
                style = BaseColor(double_sided=True)
            elif resource is not None and resource.tag == MATERIAL + "texture2dgroup":
                texture = resources[resource.attrib["texid"]]
                image_key = (name, texture.attrib["id"])
                if image_key not in self.styles:
                    path = _part_name(texture.attrib["path"])
                    payload = self.read(path, self.image_budget)
                    self.image_budget -= len(payload)
                    pixels, used = read_base_texture(payload, self.texture_pixels, formats=("PNG", "JPEG"))
                    self.texture_pixels -= used
                    self.styles[image_key] = pixels
                coords = np.array([(float(item.attrib["u"]), 1 - float(item.attrib["v"]))
                                   for item in resource.findall(MATERIAL + "tex2coord")]).reshape(-1, 2)
                if not np.isfinite(coords).all():
                    raise ValueError("3MF 贴图坐标无效")
                values = coords
                style = BaseColor(texture=self.styles[image_key], double_sided=True, wrap=(
                    WRAP[texture.get("tilestyleu", "wrap")], WRAP[texture.get("tilestylev", "wrap")]))
            elif resource is not None and resource.tag == MATERIAL + "multiproperties":
                values, style = self.layered_texture(name, resources, resource)
            self.styles[key] = (values, style)
        return self.styles[key]

    def layered_texture(self, name, resources, resource):
        import numpy as np

        identifiers = resource.attrib["pids"].split()
        tags = [resources[item].tag for item in identifiers]
        base_layer = tags[0] == CORE + "basematerials" if tags else False
        if not 2 <= len(tags) <= 5 or tags[0] not in {CORE + "basematerials", MATERIAL + "colorgroup"} or any(
                tag != MATERIAL + "texture2dgroup" for tag in tags[1:]):
            return None, DEFAULT_STYLE
        methods = resource.get("blendmethods", "").split()
        if len(methods) >= len(tags) or any(method not in {"mix", "multiply"} for method in methods):
            raise ValueError("3MF 材质混合方式无效")
        methods.extend(["mix"] * (len(tags) - 1 - len(methods)))
        # 公开样本中也有使用核心命名空间的 multi，按原顺序读取两种写法。
        rows = [item.attrib["pindices"].split(maxsplit=len(tags))[:len(tags)]
                for item in resource if item.tag in {CORE + "multi", MATERIAL + "multi"}]
        if not rows:
            raise ValueError("3MF 叠加材质索引无效")
        indices = np.array([row + ["0"] * (len(tags) - len(row)) for row in rows], dtype=np.int64)
        attributes, styles = zip(*(self.style(name, resources, identifier) for identifier in identifiers))
        for column, values in zip(indices.T, attributes):
            if not 0 <= column.min() <= column.max() < len(values):
                raise ValueError("3MF 叠加材质索引无效")
        if np.any(indices[:, 0] != indices[0, 0]):
            return None, DEFAULT_STYLE
        coordinates = attributes[1][indices[:, 1]]
        texture_styles = styles[1:]
        first = texture_styles[0]
        if first.texture is None or any(
            style.texture is None or style.texture.shape != first.texture.shape or style.wrap != first.wrap
            or not np.array_equal(coordinates, values[column])
            for style, values, column in zip(texture_styles[1:], attributes[2:], indices.T[2:])
        ):
            return None, DEFAULT_STYLE
        height, width = first.texture.shape[:2]
        if height * width > self.composited_pixels:
            return None, DEFAULT_STYLE
        self.composited_pixels -= height * width
        background = attributes[0][indices[0, 0], :3]
        rgb = np.broadcast_to(background, (height, width, 3)).copy()
        opacity = 1.0
        # 相同 UV 和采样方式的贴图在本机按规范合成一次，随后复用现有光栅化路径。
        for index, (style, method) in enumerate(zip(texture_styles, methods)):
            if self.cancelled is not None:
                self.cancelled()
            layer = _linear(style.texture[..., :3] / 255)
            alpha = style.texture[..., 3:4] / 255
            if index == 0 and base_layer:
                rgb, opacity = layer, alpha
            elif method == "multiply":
                rgb *= layer
                opacity = opacity * alpha
            else:
                rgb = layer * alpha + rgb * (1 - alpha)
                opacity = alpha + opacity * (1 - alpha)
        if base_layer:
            rgb = rgb * opacity + background * (1 - opacity)
        srgb = np.where(rgb <= 0.0031308, rgb * 12.92, 1.055 * rgb ** (1 / 2.4) - 0.055)
        texture = np.full(first.texture.shape, 255, dtype=np.uint8)
        texture[..., :3] = np.round(np.clip(srgb, 0, 1) * 255).astype(np.uint8)
        return coordinates, BaseColor(texture=texture, double_sided=True, wrap=first.wrap)

    def geometry(self, name, identifier, mesh, max_vertices, max_triangles):
        import numpy as np

        key = (name, identifier)
        if key not in self.read_meshes:
            points, cells = mesh.find(CORE + "vertices"), mesh.find(CORE + "triangles")
            if points is None or cells is None:
                raise ValueError("3MF 网格结构不完整")
            if len(points) > max_vertices or len(cells) > max_triangles:
                raise ThreeMFPreviewLimit("3MF 网格超出预览范围")
            triangles = cells.findall(CORE + "triangle")
            vertices = np.array([[float(item.attrib[axis]) for axis in "xyz"]
                                 for item in points.findall(CORE + "vertex")]).reshape(-1, 3)
            faces = np.array([[int(item.attrib[f"v{i}"]) for i in (1, 2, 3)] for item in triangles],
                             dtype=np.int64).reshape(-1, 3)
            if not len(faces) or not np.isfinite(vertices).all() or faces.min() < 0 or faces.max() >= len(vertices):
                raise ValueError("3MF 网格坐标或面索引无效")
            self.read_meshes[key] = (vertices, faces, triangles)
        return self.read_meshes[key]


def _draw_parts(package, name, resources, obj, positions, faces, triangles, mirrored):
    import numpy as np

    object_group = obj.get("pid")
    object_index = int(obj.get("pindex", "0"))
    groups = {}
    for i, triangle in enumerate(triangles):
        groups.setdefault(triangle.get("pid", object_group), []).append(i)
    if len(groups) == 1 and next(iter(groups)) is None:
        yield positions, faces, DEFAULT_STYLE, None, None
        return
    for group, indexes in groups.items():
        values, style = package.style(name, resources, group)
        corner_vertices = faces[indexes].ravel()
        if values is None:
            used, inverse = np.unique(corner_vertices, return_inverse=True)
            yield positions[used], inverse.reshape(-1, 3), style, None, None
            continue
        properties = []
        for index in indexes:
            triangle = triangles[index]
            p1 = int(triangle.get("p1", object_index))
            p2, p3 = (int(triangle.get(name, p1)) for name in ("p2", "p3"))
            properties.extend((p1, p3, p2) if mirrored else (p1, p2, p3))
        if not 0 <= min(properties) <= max(properties) < len(values):
            raise ValueError("3MF 材质或贴图索引无效")
        used, inverse = np.unique(np.column_stack((corner_vertices, properties)), axis=0, return_inverse=True)
        attributes = values[used[:, 1]]
        uv, colors = (attributes, None) if values.shape[1] == 2 else (None, attributes)
        yield positions[used[:, 0]], inverse.reshape(-1, 3), style, uv, colors


def _read_scene(package, root_name, max_triangles, max_vertices, render):
    import numpy as np

    root, _, unit = package.model(root_name)
    build = root.find(CORE + "build")
    if build is None:
        raise ValueError("3MF 缺少打印场景")
    active = set()
    parts = []
    vertices = triangles = visits = 0

    def visit(current, entry, parent_transform, parent_unit):
        nonlocal vertices, triangles, visits
        visits += 1
        if visits > 4096 or len(active) >= 24:
            raise ThreeMFPreviewLimit("3MF 组件层级超出预览范围")
        if package.cancelled is not None:
            package.cancelled()
        path = entry.get(PRODUCTION_PATH)
        name = _part_name(path) if path else current
        _, resources, model_unit = package.model(name)
        identifier = entry.attrib["objectid"]
        key = (name, identifier)
        if key in active:
            raise ValueError("3MF 组件含循环引用")
        obj = resources[identifier]
        matrix = _transform(entry, model_unit / parent_unit) @ parent_transform
        if not np.isfinite(matrix).all() or obj.tag != CORE + "object":
            raise ValueError("3MF 组件引用或变换无效")
        mesh = obj.find(CORE + "mesh")
        if mesh is None:
            active.add(key)
            components = obj.find(CORE + "components")
            if components is not None:
                for child in components.findall(CORE + "component"):
                    visit(name, child, matrix, model_unit)
            active.remove(key)
            return
        positions, faces, cells = package.geometry(name, identifier, mesh, max_vertices - vertices, max_triangles - triangles)
        vertices += len(positions)
        triangles += len(faces)
        if vertices > max_vertices or triangles > max_triangles:
            raise ThreeMFPreviewLimit("3MF 网格实例展开后超出预览范围")
        positions = positions @ matrix[:3, :3] + matrix[3, :3]
        if not np.isfinite(positions).all():
            raise ValueError("3MF 变换后的坐标无效")
        mirrored = np.linalg.slogdet(matrix[:3, :3])[0] < 0
        if mirrored:
            faces = faces[:, [0, 2, 1]]
        if render:
            parts.extend(_draw_parts(package, name, resources, obj, positions, faces, cells, mirrored))
        else:
            parts.append((positions, faces, DEFAULT_STYLE, None, None))

    for entry in build.findall(CORE + "item"):
        visit(root_name, entry, np.identity(4), unit)
    if not triangles:
        raise ValueError("3MF 没有可显示的打印网格")
    return parts, {"mesh_vertices": vertices, "mesh_triangles": triangles}


def read_3mf(path, *, max_triangles, max_vertices, render=True, cancelled=None):
    try:
        with ZipFile(path) as archive:
            package = _Package(archive, cancelled)
            name = package.related_part(MODEL_RELATIONSHIP)
            if name is None:
                raise ValueError("3MF 缺少根模型关系")
            return _read_scene(package, name, max_triangles, max_vertices, render)
    except (BadZipFile, ET.ParseError, IndexError, KeyError, OverflowError, RuntimeError, TypeError, UnicodeError) as error:
        raise ValueError("无法读取 3MF 模型包") from error


def three_mf_thumbnail(path, cancelled=None):
    try:
        with ZipFile(path) as archive:
            return _Package(archive, cancelled).thumbnail()
    except (BadZipFile, ET.ParseError, OSError, RuntimeError, KeyError, ValueError):
        if cancelled is not None:
            cancelled()
        return None
