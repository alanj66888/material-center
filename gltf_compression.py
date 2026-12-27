"""将 glTF 的压缩网格还原为预览器可读取的缓冲和访问器。"""

import ctypes
from functools import lru_cache
from pathlib import Path
import sys

from gltf_resources import MAX_BUFFER_BYTES


DRACO = "KHR_draco_mesh_compression"
MESHOPT = ("KHR_meshopt_compression", "EXT_meshopt_compression")
GEOMETRY_EXTENSIONS = frozenset((DRACO, *MESHOPT))
COMPONENT_TYPES = {5120: "i1", 5121: "u1", 5122: "<i2", 5123: "<u2", 5125: "<u4", 5126: "<f4"}
ACCESSOR_WIDTHS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT2": 4, "MAT3": 9, "MAT4": 16}
MAX_DECODED_BYTES = 2 * MAX_BUFFER_BYTES
MAX_INDEXES = 750_000


def _meshopt_view(view):
    extensions = view.get("extensions") or {}
    return next((extensions[key] for key in MESHOPT if key in extensions), None)


def compressed_geometry(header):
    return bool(GEOMETRY_EXTENSIONS.intersection(
        (*header.get("extensionsUsed", ()), *header.get("extensionsRequired", ()))
    ))


def meshopt_fallback_buffers(header):
    fallback, needed = set(), set()
    for view in header.get("bufferViews", ()):
        spec = _meshopt_view(view)
        if spec is not None:
            fallback.add(view["buffer"])
            needed.add(spec["buffer"])
        else:
            needed.add(view["buffer"])
    return fallback - needed


@lru_cache(maxsize=1)
def _meshopt_decoder():
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    if sys.platform == "win32":
        platform, lib = "win-x64", "materialcenter_meshopt_preview.dll"
    elif sys.platform == "darwin":
        platform, lib = "mac-arm64", "libmaterialcenter_meshopt_preview.dylib"
    else:
        raise ValueError("当前平台缺少 Meshopt 本机解码器")
    paths = (root / "vendor" / platform / "meshopt" / lib, root / ".build/meshopt-decoder" / platform / lib)
    for path in paths:
        if path.is_file():
            function = ctypes.CDLL(str(path)).materialcenter_meshopt_decode
            function.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t,
                                 ctypes.c_char_p, ctypes.c_size_t, ctypes.c_ubyte, ctypes.c_ubyte]
            function.restype = ctypes.c_int
            return function
    raise ValueError("缺少 Meshopt 本机解码器")


def _content(buffers, index, start, length):
    if type(index) is not int or not 0 <= index < len(buffers):
        raise ValueError("glTF 压缩缓冲编号无效")
    data = buffers[index]
    if not 0 <= start < start + length <= len(data):
        raise ValueError("glTF 压缩缓冲范围无效")
    return data[start:start + length]


def _new_buffer(header, buffers, payload):
    index = len(buffers)
    buffers.append(payload)
    header.setdefault("buffers", []).append({"byteLength": len(payload)})
    return index


def _meshopt_buffers(header, buffers, remaining, checkpoint):
    modes = {"ATTRIBUTES": 0, "TRIANGLES": 1, "INDICES": 2}
    filters = {"NONE": 0, "OCTAHEDRAL": 1, "QUATERNION": 2, "EXPONENTIAL": 3, "COLOR": 4}
    for view in header.get("bufferViews", ()):
        spec = _meshopt_view(view)
        if spec is None:
            continue
        if checkpoint:
            checkpoint()
        count, stride = spec["count"], spec["byteStride"]
        if type(count) is not int or type(stride) is not int or count < 1 or stride < 1:
            raise ValueError("Meshopt 压缩缓冲布局无效")
        length = count * stride
        if length != view["byteLength"] or length > min(remaining, MAX_BUFFER_BYTES):
            raise ValueError("Meshopt 解压后超出网格预览范围")
        mode, filter_id = modes[spec["mode"]], filters[spec.get("filter", "NONE")]
        compressed = bytes(_content(buffers, spec["buffer"], spec.get("byteOffset", 0), spec["byteLength"]))
        output = ctypes.create_string_buffer(length)
        result = _meshopt_decoder()(output, length, count, stride, compressed, len(compressed), mode, filter_id)
        if result:
            raise ValueError("无法解码 Meshopt 网格缓冲")
        view.update(buffer=_new_buffer(header, buffers, output.raw), byteOffset=0)
        for extension in MESHOPT:
            view["extensions"].pop(extension, None)
        if not view["extensions"]:
            del view["extensions"]
        remaining -= length
    return remaining


def _draco_buffers(header, buffers, remaining, checkpoint):
    for mesh in header.get("meshes", ()):
        for primitive in mesh["primitives"]:
            extensions = primitive.get("extensions") or {}
            spec = extensions.get(DRACO)
            if spec is None:
                continue
            if checkpoint:
                checkpoint()
            remaining = _draco_primitive(header, buffers, primitive, spec, remaining)
            del extensions[DRACO]
            if not extensions:
                del primitive["extensions"]
    return remaining


def _draco_primitive(header, buffers, primitive, spec, remaining):
    import numpy as np

    try:
        import DracoPy
    except ImportError as error:
        raise ValueError("缺少 Draco 本机解码器") from error

    view = header["bufferViews"][spec["bufferView"]]
    payload = bytes(_content(buffers, view["buffer"], view.get("byteOffset", 0), view["byteLength"]))
    try:
        decoded = DracoPy.decode(payload)
    except (DracoPy.FileTypeException, ValueError, RuntimeError, TypeError, OverflowError) as error:
        raise ValueError("无法解码 Draco 网格") from error

    accessors = header["accessors"]
    views = header["bufferViews"]

    def store(data, declared):
        nonlocal remaining
        dtype = np.dtype(COMPONENT_TYPES[declared["componentType"]])
        count = declared["count"]
        columns = ACCESSOR_WIDTHS[declared["type"]]
        length = count * columns * dtype.itemsize
        if length > remaining or data.size != count * columns:
            raise ValueError("Draco 几何大小与访问器不符")
        if np.issubdtype(dtype, np.integer):
            bounds = np.iinfo(dtype)
            if data.min() < bounds.min or data.max() > bounds.max:
                raise ValueError("Draco 值超出访问器分量范围")
        buffer = _new_buffer(header, buffers, data.astype(dtype, copy=False).tobytes())
        descriptor = {key: value for key, value in declared.items() if key != "sparse"}
        descriptor.update(bufferView=len(views), byteOffset=0)
        views.append({"buffer": buffer, "byteLength": length})
        accessors.append(descriptor)
        remaining -= length
        return len(accessors) - 1

    for name, index in spec["attributes"].items():
        attribute = decoded.get_attribute_by_unique_id(index)
        if not attribute or name not in primitive["attributes"]:
            raise ValueError("Draco 缺少声明的顶点属性")
        source = accessors[primitive["attributes"][name]]
        values = np.asarray(attribute["data"])
        if len(values) != source["count"]:
            raise ValueError("Draco 顶点数量与访问器不符")
        primitive["attributes"][name] = store(values, source)
    if primitive.get("mode", 4) in (4, 5):
        faces = np.asarray(getattr(decoded, "faces", None))
        if faces.ndim != 2 or faces.shape[1] != 3 or not 0 < faces.size <= MAX_INDEXES:
            raise ValueError("Draco 三角面数量超出预览范围")
        source = accessors[primitive["indices"]] if "indices" in primitive else {"componentType": 5125, "type": "SCALAR"}
        if primitive.get("mode", 4) == 5 or "indices" not in primitive:
            source = {**source, "count": faces.size}
        primitive["indices"] = store(faces, source)
        primitive["mode"] = 4
    return remaining


def decode_geometry(header, buffers, checkpoint=None):
    remaining = _meshopt_buffers(header, buffers, MAX_DECODED_BYTES, checkpoint)
    _draco_buffers(header, buffers, remaining, checkpoint)
    for name in ("extensionsUsed", "extensionsRequired"):
        if name in header:
            header[name] = [extension for extension in header[name] if extension not in GEOMETRY_EXTENSIONS]
