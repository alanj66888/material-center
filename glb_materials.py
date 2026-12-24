"""读取 glTF 与 GLB 封面使用的底色和贴图。"""

import io
import json
from math import isfinite
import struct
from dataclasses import dataclass

from gltf_resources import GltfResourceChanged
from ktx2_textures import KTX2_IDENTIFIER, read_basisu

IMAGE_PIXELS = 16 * 1024**2
TEXTURE_SIZE = 1024
DEFAULT_FACTOR = (1.0, 1.0, 1.0, 1.0)


@dataclass
class BaseColor:
    factor: tuple = DEFAULT_FACTOR
    texture: object = None
    wrap: tuple = (10497, 10497)
    offset: tuple = (0.0, 0.0)
    scale: tuple = (1.0, 1.0)
    rotation: float = 0.0
    cutoff: float = None
    double_sided: bool = False
    unlit: bool = False


def read_base_texture(data, remaining, *, formats=("PNG", "JPEG", "WEBP")):
    from PIL import Image
    import numpy as np

    try:
        if not data:
            return None, 0
        if data[:12] == KTX2_IDENTIFIER:
            rgba = read_basisu(data, TEXTURE_SIZE, remaining)
            pixels = rgba.width * rgba.height
        else:
            with Image.open(io.BytesIO(data), formats=formats) as source:
                pixels = source.width * source.height
                if pixels > remaining or max(source.size) > 4096:
                    return None, 0
                rgba = source.convert("RGBA")
        # GLB 的 UV 以图像左上角为原点，忽略文件中的显示方向标签。
        with rgba:
            rgba.thumbnail((TEXTURE_SIZE, TEXTURE_SIZE), resample=Image.Resampling.LANCZOS)
            return np.array(rgba), pixels
    except (Image.DecompressionBombError, OSError, ValueError, KeyError, IndexError, TypeError):
        return None, 0


def _texture(image_bytes, image_index, remaining):
    try:
        return read_base_texture(image_bytes(image_index), remaining)
    except GltfResourceChanged:
        raise
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None, 0


def _numbers(values, count):
    result = tuple(values)
    if len(result) != count or not all(isfinite(value) for value in result):
        raise ValueError("glTF 材质参数无效")
    return tuple(float(value) for value in result)


def prepare_styles(header, image_bytes):
    """只把材质编号和顶点属性交给网格解析器，图片由读取器按需提供。"""
    if not header.get("meshes"):
        return []
    materials = []
    channel_ids = []
    images = {}
    remaining = IMAGE_PIXELS
    for material in header.get("materials", []):
        pbr = material.get("pbrMetallicRoughness", {})
        texture_info = pbr.get("baseColorTexture", {})
        extensions = material.get("extensions", {})
        transform = texture_info.get("extensions", {}).get("KHR_texture_transform", {})
        alpha_mode = material.get("alphaMode")
        # 素材封面用遮罩近似 BLEND，保留明显的镂空部分。
        cutoff = {"MASK": material.get("alphaCutoff", 0.5), "BLEND": 0.5}.get(alpha_mode)
        rotation = transform.get("rotation", 0)
        if not isfinite(rotation) or (cutoff is not None and not isfinite(cutoff)):
            raise ValueError("glTF 材质参数无效")
        style = BaseColor(
            factor=_numbers(pbr.get("baseColorFactor", DEFAULT_FACTOR), 4),
            offset=_numbers(transform.get("offset", (0, 0)), 2),
            scale=_numbers(transform.get("scale", (1, 1)), 2),
            rotation=rotation,
            cutoff=cutoff,
            double_sided=material.get("doubleSided", False),
            unlit="KHR_materials_unlit" in extensions,
        )
        if "index" in texture_info:
            texture = header["textures"][texture_info["index"]]
            extensions = texture.get("extensions", {})
            candidates = (extensions.get("KHR_texture_basisu", {}).get("source"),
                          extensions.get("EXT_texture_webp", {}).get("source"), texture.get("source"))
            for image_index in candidates:
                if image_index is None:
                    continue
                if image_index not in images:
                    images[image_index], used = _texture(image_bytes, image_index, remaining)
                    remaining -= used
                style.texture = images[image_index]
                if style.texture is not None:
                    break
            if "sampler" in texture:
                sampler = header["samplers"][texture["sampler"]]
                style.wrap = sampler.get("wrapS", 10497), sampler.get("wrapT", 10497)
        materials.append(style)
        channel_ids.append(transform.get("texCoord", texture_info.get("texCoord", 0)))
    default_material = len(materials)
    materials.append(BaseColor())
    channel_ids.append(0)
    for mesh in header["meshes"]:
        for primitive in mesh["primitives"]:
            material_id = primitive.setdefault("material", default_material)
            if type(material_id) is not int or not 0 <= material_id < len(materials):
                raise ValueError("glTF 材质索引无效")
            attributes = primitive["attributes"]
            source_uv = f"TEXCOORD_{channel_ids[material_id]}"
            if source_uv in attributes:
                attributes["_preview_uv"] = attributes[source_uv]
            # 使用原始访问器保留无符号整数 UV 与顶点颜色，避免解析器提前转换。
            attributes.pop("TEXCOORD_0", None)
            if "COLOR_0" in attributes:
                attributes["_preview_color"] = attributes.pop("COLOR_0")
    header["materials"] = [{"name": str(index)} for index in range(len(materials))]
    header.pop("images", None)
    header.pop("textures", None)
    return materials


def image_from_view(header, buffers, image):
    view = header["bufferViews"][image["bufferView"]]
    binary = buffers[view["buffer"]]
    start = view.get("byteOffset", 0)
    end = start + view["byteLength"]
    if image.get("mimeType") in {"image/png", "image/jpeg", "image/webp", "image/ktx2"} and 0 <= start < end <= len(binary):
        return binary[start:end]
    return None


def prepare_materials(data, header, binary_start):
    binary = b""
    if binary_start + 8 <= len(data):
        length, kind = struct.unpack_from("<I4s", data, binary_start)
        if kind == b"BIN\x00" and binary_start + 8 + length <= len(data):
            binary = memoryview(data)[binary_start + 8:binary_start + 8 + length]

    def read_image(index):
        return image_from_view(header, (binary,), header["images"][index])

    materials = prepare_styles(header, read_image)
    json_data = json.dumps(header, separators=(",", ":")).encode("utf-8")
    padding = b" " * (-len(json_data) % 4)
    chunk = json_data + padding
    tail = memoryview(data)[binary_start:]
    return struct.pack("<4sIII4s", b"glTF", 2, 20 + len(chunk) + len(tail), len(chunk), b"JSON") + chunk + tail, materials
