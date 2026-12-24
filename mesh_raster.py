"""正交网格预览的底色采样、遮罩和深度测试。"""

from mesh_raster_native import draw_material, raster_kernel

MAX_FRAGMENT_TESTS = 16_000_000
FRAGMENT_BATCH = 65_536


class MaterialPreviewTooLarge(ValueError):
    """超出预览光栅预算，可回退到网格着色。"""


def _linear(color):
    import numpy as np

    return np.where(color <= 0.04045, color / 12.92, ((color + 0.055) / 1.055) ** 2.4)


def _wrap(coordinates, mode):
    import numpy as np

    if mode == 33071:
        return np.clip(coordinates, 0, 1)
    if mode == 33648:
        return 1 - np.abs(np.mod(coordinates, 2) - 1)
    return np.mod(coordinates, 1)


def _base_color(style, weights, vertex_ids, uv, colors, lookup):
    import numpy as np

    rgba = np.broadcast_to(np.clip(style.factor, 0, 1), (len(weights), 4)).copy()
    if colors is not None:
        rgba *= np.einsum("ij,ijk->ik", weights, colors[vertex_ids])
    if uv is not None and style.texture is not None:
        coordinates = np.einsum("ij,ijk->ik", weights, uv[vertex_ids]) * style.scale
        if style.rotation:
            c, s = np.cos(style.rotation), np.sin(style.rotation)
            coordinates = coordinates @ [[c, s], [-s, c]]
        coordinates += style.offset
        height, width = style.texture.shape[:2]
        u = np.minimum((_wrap(coordinates[:, 0], style.wrap[0]) * width).astype(int), width - 1)
        v = np.minimum((_wrap(coordinates[:, 1], style.wrap[1]) * height).astype(int), height - 1)
        sampled = style.texture[v, u]
        rgba[:, :3] *= lookup[sampled[:, :3]]
        rgba[:, 3] *= sampled[:, 3] / 255
    return rgba


def render_materials(parts, size, scale, cancelled=None):
    import numpy as np
    from PIL import Image

    rgb = np.tile(_linear(np.array([234, 239, 244]) / 255), (size * size, 1))
    zbuffer = np.full(size * size, -np.inf)
    lookup = _linear(np.arange(256) / 255)
    remaining = MAX_FRAGMENT_TESTS
    kernel = raster_kernel()
    for projected, faces, style, uv, colors in parts:
        if cancelled is not None:
            cancelled()
        triangles = projected[faces]
        normals = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
        use = normals[:, 2] != 0 if style.double_sided else normals[:, 2] > 0
        faces, triangles, normals = faces[use], triangles[use], normals[use]
        if not len(faces):
            continue
        if style.unlit:
            light = np.ones(len(faces))
        else:
            light = np.abs(normals @ [-0.36, 0.52, 0.78]) / np.linalg.norm(normals, axis=1)
            light = 0.46 + np.clip(light, 0, 1) * 0.54
        # 屏幕坐标按逐像素中心测试，深度仍使用相机空间的第三维。
        screen = triangles[:, :, :2] * [scale, -scale] + size * 0.5
        lo = np.clip(np.floor(screen.min(axis=1)).astype(int), 0, size - 1)
        hi = np.clip(np.ceil(screen.max(axis=1)).astype(int), 0, size - 1)
        width, height = (hi - lo + 1).T
        ends = np.cumsum(width * height, dtype=np.int64)
        total = int(ends[-1])
        remaining -= total
        if remaining < 0:
            raise MaterialPreviewTooLarge("网格的材质预览复杂度超出预算")
        if kernel is not None:
            bounds = np.column_stack((lo, hi)).astype(np.int32)
            draw_material(kernel, screen, triangles[:, :, 2], bounds, faces, light, uv, colors, len(projected),
                          style, lookup, ends, FRAGMENT_BATCH, size, rgb, zbuffer, cancelled)
            continue
        starts = np.r_[0, ends[:-1]]
        edge1, edge2 = screen[:, 1] - screen[:, 0], screen[:, 2] - screen[:, 0]
        denominator = edge1[:, 0] * edge2[:, 1] - edge1[:, 1] * edge2[:, 0]
        for start in range(0, total, FRAGMENT_BATCH):
            if cancelled is not None:
                cancelled()
            positions = np.arange(start, min(total, start + FRAGMENT_BATCH))
            tri = np.searchsorted(ends, positions, side="right")
            local = positions - starts[tri]
            x = lo[tri, 0] + local % width[tri]
            y = lo[tri, 1] + local // width[tri]
            dx = x + 0.5 - screen[tri, 0, 0]
            dy = y + 0.5 - screen[tri, 0, 1]
            area = denominator[tri]
            valid = area != 0
            w1 = np.divide(dx * edge2[tri, 1] - dy * edge2[tri, 0], area, where=valid, out=np.zeros(len(area)))
            w2 = np.divide(dy * edge1[tri, 0] - dx * edge1[tri, 1], area, where=valid, out=np.zeros(len(area)))
            w0 = 1 - w1 - w2
            inside = valid & (w0 >= -1e-9) & (w1 >= -1e-9) & (w2 >= -1e-9)
            tri = tri[inside]
            indices = (y * size + x)[inside]
            weights = np.column_stack((w0[inside], w1[inside], w2[inside]))
            depth = np.einsum("ij,ij->i", weights, triangles[tri, :, 2])
            visible = depth >= zbuffer[indices]
            tri, indices, weights, depth = tri[visible], indices[visible], weights[visible], depth[visible]
            rgba = _base_color(style, weights, faces[tri], uv, colors, lookup)
            if style.cutoff is not None:
                solid = rgba[:, 3] >= style.cutoff
                tri, indices, depth, rgba = tri[solid], indices[solid], depth[solid], rgba[solid]
            # 同一批内也可能覆盖同一像素，深度近的几何才可写入颜色。
            np.maximum.at(zbuffer, indices, depth)
            nearest = depth == zbuffer[indices]
            rgb[indices[nearest]] = rgba[nearest, :3] * light[tri[nearest], None]
    rgb = np.clip(rgb, 0, 1)
    srgb = np.where(rgb <= 0.0031308, rgb * 12.92, 1.055 * rgb ** (1 / 2.4) - 0.055)
    return Image.fromarray(np.round(srgb * 255).astype(np.uint8).reshape(size, size, 3))
