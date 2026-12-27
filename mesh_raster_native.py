"""为可用平台加载原生像素循环，沿用 Python 渲染器的顶点与材质数据。"""

import ctypes
from functools import lru_cache
from pathlib import Path
import sys


class _MeshBatch(ctypes.Structure):
    _fields_ = [(name, ctypes.c_void_p) for name in (
        "screen", "depths", "bounds", "faces", "light", "uv", "colors", "linear",
    )] + [("vertices", ctypes.c_size_t), ("triangles", ctypes.c_size_t)]


class _Material(ctypes.Structure):
    _fields_ = [
        ("texture", ctypes.c_void_p), ("width", ctypes.c_size_t), ("height", ctypes.c_size_t),
        ("factor", ctypes.c_double * 4), ("scale", ctypes.c_double * 2), ("offset", ctypes.c_double * 2),
        ("rotation", ctypes.c_double * 2), ("wrap", ctypes.c_uint32 * 2), ("cutoff", ctypes.c_double),
    ]


@lru_cache(maxsize=1)
def raster_kernel():
    flavors = {"win32": ("win-x64", "materialcenter_mesh_raster.dll"),
               "darwin": ("mac-arm64", "libmaterialcenter_mesh_raster.dylib")}
    if sys.platform not in flavors:
        return None
    target, filename = flavors[sys.platform]
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    for folder in (root / "vendor" / target / "mesh-raster", root / ".build/mesh-raster-decoder" / target):
        path = folder / filename
        if not path.is_file():
            continue
        try:
            draw = ctypes.CDLL(str(path)).materialcenter_rasterize
        except (AttributeError, OSError):
            continue
        draw.argtypes = [ctypes.POINTER(_MeshBatch), ctypes.POINTER(_Material), ctypes.c_size_t,
                         ctypes.c_size_t, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
        draw.restype = ctypes.c_int
        return draw
    return None


def draw_material(kernel, screen, depth, bounds, faces, light, uv, colors, vertex_count, style, lookup,
                  ends, fragment_budget, size, rgb, zbuffer, cancelled):
    import numpy as np

    screen = np.ascontiguousarray(screen, dtype=np.float64)
    depths = np.ascontiguousarray(depth, dtype=np.float64)
    indexes = np.ascontiguousarray(faces, dtype=np.uint32)
    coords = np.ascontiguousarray(uv, dtype=np.float64) if uv is not None else None
    vertex_colors = np.ascontiguousarray(colors, dtype=np.float64) if colors is not None else None
    texture = np.ascontiguousarray(style.texture, dtype=np.uint8) if coords is not None and style.texture is not None else None
    height, width = texture.shape[:2] if texture is not None else (0, 0)

    def pointer(array):
        return array.ctypes.data if array is not None else None

    job = _MeshBatch(screen.ctypes.data, depths.ctypes.data, bounds.ctypes.data, indexes.ctypes.data,
                     light.ctypes.data, pointer(coords), pointer(vertex_colors), lookup.ctypes.data,
                     vertex_count, len(faces))
    pair = ctypes.c_double * 2
    material = _Material(pointer(texture), width, height, (ctypes.c_double * 4)(*np.clip(style.factor, 0, 1)),
                         pair(*style.scale), pair(*style.offset), pair(np.cos(style.rotation), np.sin(style.rotation)),
                         (ctypes.c_uint32 * 2)(*style.wrap), -1 if style.cutoff is None else style.cutoff)
    first, before = 0, 0
    while first < len(faces):
        if cancelled is not None:
            cancelled()
        # 每批限定预计测试的像素数，保留滚动或连续拖动时的取消检查。
        stop = max(first + 1, int(np.searchsorted(ends, before + fragment_budget, side="right")))
        if kernel(ctypes.byref(job), ctypes.byref(material), first, stop, size, rgb.ctypes.data, zbuffer.ctypes.data):
            raise ValueError("网格光栅化数据范围无效")
        first, before = stop, int(ends[stop - 1])
