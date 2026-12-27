"""以本机 ufbx 读取静态 FBX 网格，复用材质封面和旋转预览。"""

import ctypes
from functools import lru_cache
from pathlib import Path
import sys
from urllib.parse import quote
from weakref import finalize

from glb_materials import BaseColor, IMAGE_PIXELS, read_base_texture
from gltf_resources import GltfResourceChanged, GltfResources, MAX_RESOURCES, local_uri_path


MAX_FBX_BYTES = 32 << 20
TEXTURE_FORMATS = ("PNG", "JPEG", "WEBP", "BMP", "TGA", "TIFF", "DDS")


class _Part(ctypes.Structure):
    _fields_ = [
        ("vertices", ctypes.POINTER(ctypes.c_float)), ("triangles", ctypes.c_size_t),
        ("image", ctypes.c_void_p), ("image_size", ctypes.c_size_t),
        ("image_path", ctypes.c_void_p), ("image_path_length", ctypes.c_size_t), ("image_id", ctypes.c_uint32),
        ("factor", ctypes.c_float * 4), ("clamp_u", ctypes.c_uint8), ("clamp_v", ctypes.c_uint8),
    ]


_EMIT = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(_Part))
_CHECK = ctypes.CFUNCTYPE(ctypes.c_int)
_TEXTURE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t)
_CLIP = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32)


@lru_cache(maxsize=1)
def _decoder():
    platforms = {"win32": ("win-x64", "materialcenter_fbx_preview.dll"),
                 "darwin": ("mac-arm64", "libmaterialcenter_fbx_preview.dylib")}
    if sys.platform in platforms:
        target, filename = platforms[sys.platform]
        root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        for folder in (root / "vendor" / target / "fbx", root / ".build/fbx-decoder" / target):
            path = folder / filename
            if path.is_file():
                library = ctypes.CDLL(str(path))
                pointer, size, number = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32
                signatures = (
                    ("preview", [ctypes.c_char_p, size, ctypes.POINTER(number), _EMIT, _CHECK, _CLIP], ctypes.c_int),
                    ("external_textures", [ctypes.c_char_p, size, _TEXTURE, _CHECK], ctypes.c_int),
                    ("animation_open", [ctypes.c_char_p, size, _CHECK], pointer),
                    ("animation_close", [pointer], None),
                    ("animation_bounds", [pointer, number, ctypes.POINTER(ctypes.c_float), _CHECK], ctypes.c_int),
                    ("animation_frame", [pointer, number, number, _EMIT, _CHECK], ctypes.c_int),
                )
                for name, arguments, result in signatures:
                    function = getattr(library, f"materialcenter_fbx_{name}")
                    function.argtypes, function.restype = arguments, result
                return library
    raise ValueError("缺少 FBX 本机解码器")


def read_fbx_source(path, cancelled=None):
    if cancelled is not None:
        cancelled()
    with open(path, "rb") as file:
        data = file.read(MAX_FBX_BYTES + 1)
    if not data or len(data) > MAX_FBX_BYTES:
        raise ValueError("FBX 文件超出 32 MiB 预览范围")
    return data


def _texture_uri(pointer, length, path, library):
    if not pointer or not 0 < length <= 4096:
        return None
    try:
        name = ctypes.string_at(pointer, length).decode("utf-8").replace("\\", "/")
        uri = quote(name, safe="/")
        local_uri_path(path, uri, library)
        return uri
    except (ValueError, UnicodeError):
        return None


def _check_callback(cancelled, errors):
    if cancelled is None:
        return _CHECK()

    @_CHECK
    def check():
        try:
            cancelled()
        except Exception as error:
            errors.append(error)
            return 0
        return 1

    return check


def external_fbx_textures(data, path, library, cancelled=None):
    uris, errors = set(), []

    @_TEXTURE
    def add(pointer, size):
        if uri := _texture_uri(pointer, size, path, library):
            uris.add(uri)
        return int(len(uris) <= MAX_RESOURCES)

    textures = _decoder().materialcenter_fbx_external_textures
    status = textures(data, len(data), add, _check_callback(cancelled, errors))
    if errors:
        raise errors[0]
    if status:
        raise ValueError("无法读取 FBX 贴图引用，或引用数量超出预览范围")
    return sorted(uris)


class _FbxTextures:
    def __init__(self, path, library, versions):
        self.resources = GltfResources(path, library, versions, None, format_name="FBX")
        self.indexed = versions is not None
        self.images = {}
        self.pixels, self.bytes = IMAGE_PIXELS, 24 << 20

    def read(self, part):
        if part.image and part.image_size:
            return ctypes.string_at(part.image, part.image_size) if part.image_size <= self.bytes else None
        uri = _texture_uri(part.image_path, part.image_path_length, self.resources.path, self.resources.library)
        if uri is None or (self.indexed and uri not in self.resources.versions) or not self.bytes:
            return None
        try:
            return self.resources.read(uri, self.bytes)
        except GltfResourceChanged:
            raise
        except OSError as error:
            if self.indexed:
                raise GltfResourceChanged("FBX 引用的贴图已变化，请刷新目录") from error
            return None
        except ValueError:
            return None

    def get(self, part):
        if not part.image_size and not part.image_path_length:
            return None
        if part.image_id not in self.images:
            payload = self.read(part)
            self.images[part.image_id], used = read_base_texture(payload, self.pixels, formats=TEXTURE_FORMATS)
            self.pixels -= used
            self.bytes -= len(payload) if payload is not None else 0
        return self.images[part.image_id]


def _validate_result(status, errors):
    if errors:
        raise errors[0]
    if status == 2:
        raise ValueError("FBX 的场景或网格超出预览范围")
    if status:
        raise ValueError("无法读取 FBX 中可显示的网格或动画姿态")


def _collect_parts(run, textures, cancelled, *, allow_hidden=False):
    import numpy as np

    parts, errors = [], []
    textures.resources.checkpoint = cancelled

    @_EMIT
    def emit(pointer):
        try:
            part = pointer.contents
            count = part.triangles * 3
            attributes = np.ctypeslib.as_array(part.vertices, shape=(count * 5,)).reshape(count, 5).copy()
            vertices, uv = attributes[:, :3], attributes[:, 3:]
            if not np.isfinite(vertices).all():
                raise ValueError("FBX 顶点坐标无效")
            texture = textures.get(part)
            factor = tuple(float(value) for value in np.nan_to_num(part.factor, nan=0.0).clip(0, 1))
            material = BaseColor(factor=factor, texture=texture, cutoff=0.5, double_sided=True,
                                 wrap=(33071 if part.clamp_u else 10497, 33071 if part.clamp_v else 10497))
            faces = np.arange(count, dtype=np.int32).reshape(-1, 3)
            parts.append((vertices, faces, material, uv if texture is not None and np.isfinite(uv).all() else None, None))
        except Exception as error:
            errors.append(error)
            return 0
        return 1

    status = run(emit, _check_callback(cancelled, errors))
    if allow_hidden and status == 4 and not errors:
        return []
    _validate_result(status, errors)
    if not parts:
        raise ValueError("FBX 中没有可显示的网格")
    return parts


def read_fbx(path, *, render=False, cancelled=None, library=None, versions=None, data=None, include_clips=False):
    if data is None:
        data = read_fbx_source(path, cancelled)
    counts = (ctypes.c_uint32 * 2)()
    decode = _decoder().materialcenter_fbx_preview
    clips = []

    @_CLIP
    def add_clip(index, pointer, length, duration):
        name = ctypes.string_at(pointer, min(length, 512)).decode("utf-8", errors="replace").strip()
        clips.append({"id": index, "name": name or f"片段 {index + 1}", "duration_ms": duration})
        return 1

    def run(emit, check):
        return decode(data, len(data), counts, emit, check, add_clip if include_clips else _CLIP())

    if render:
        parts = _collect_parts(run, _FbxTextures(path, library, versions), cancelled)
    else:
        parts, errors = [], []
        _validate_result(run(_EMIT(), _check_callback(cancelled, errors)), errors)
    details = {"mesh_vertices": counts[0], "mesh_triangles": counts[1]}
    if include_clips:
        details["fbx_clips"] = clips
    return parts, details


class FbxAnimation:
    """复用一个动画场景和贴图，连续取景不再重复读取 NAS 原工程。"""

    def __init__(self, path, library, versions, cancelled):
        self._library = _decoder()
        self._data = read_fbx_source(path, cancelled)
        errors = []
        self._scene = self._library.materialcenter_fbx_animation_open(
            self._data, len(self._data), _check_callback(cancelled, errors),
        )
        _validate_result(0 if self._scene else 1, errors)
        self.close = finalize(self, self._library.materialcenter_fbx_animation_close, self._scene)
        self._textures = _FbxTextures(path, library, versions)
        self._bounds = {}

    def frame(self, clip, offset_ms, cancelled):
        if clip not in self._bounds:
            bounds = (ctypes.c_float * 6)()
            errors = []
            status = self._library.materialcenter_fbx_animation_bounds(
                self._scene, clip, bounds, _check_callback(cancelled, errors),
            )
            _validate_result(status, errors)
            self._bounds[clip] = tuple(bounds)

        def run(emit, check):
            return self._library.materialcenter_fbx_animation_frame(self._scene, clip, offset_ms, emit, check)

        return _collect_parts(run, self._textures, cancelled, allow_hidden=True), self._bounds[clip]
