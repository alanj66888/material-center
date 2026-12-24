"""Bounded geometry previews for common interchange meshes."""

import io
import json
import struct

from fbx_previews import read_fbx
from glb_materials import image_from_view, prepare_materials, prepare_styles
from gltf_animation import GltfAnimation, gltf_clips
from gltf_compression import ACCESSOR_WIDTHS, COMPONENT_TYPES, compressed_geometry, decode_geometry, meshopt_fallback_buffers
from gltf_resources import GltfResources, MAX_BUFFER_BYTES, MAX_RESOURCES, read_gltf
from mesh_raster import MaterialPreviewTooLarge, render_materials
from three_mf_previews import ThreeMFPreviewLimit, read_3mf, three_mf_thumbnail
from usd_previews import USD_FORMATS, read_usd


MESH_FORMATS = frozenset({"obj", "stl", "ply", "glb", "gltf", "fbx", "3mf"}) | USD_FORMATS
ANIMATED_MESH_FORMATS = frozenset({"glb", "gltf", "fbx"}) | USD_FORMATS
MESH_VIEWS = 8
MAX_MESH_BYTES = 32 * 1024**2
MAX_TRIANGLES = 250_000
MAX_VERTICES = MAX_TRIANGLES * 3


def mesh_preview_resources(file):
    if file["ext"] in USD_FORMATS:
        return dict(library=file.get("usd_root"), versions=file.get("usd_versions"),
                    source_data=file.get("_usd_scene"))
    if file["ext"] == "fbx":
        return dict(library=file.get("fbx_root"), versions=file.get("fbx_versions"),
                    source_data=file.get("_fbx_source"))
    return dict(library=file.get("gltf_root"), versions=file.get("gltf_versions"))


def _check_glb(data):
    magic, version, length, json_size, chunk = struct.unpack_from("<4sIII4s", data)
    if (magic, version, length, chunk) != (b"glTF", 2, len(data), b"JSON") or not 0 < json_size <= 2 * 1024**2:
        raise ValueError("需要 GLB 2.0 工程")
    header = json.loads(data[20:20 + json_size])
    if header["asset"]["version"] != "2.0":
        raise ValueError("需要 GLB 2.0 工程")
    if any("uri" in entry for entry in header.get("buffers", [])):
        raise ValueError("GLB 预览需要内嵌几何")
    _check_gltf(header)
    return header, 20 + json_size


def _check_gltf(header):
    accessors = header.get("accessors", [])
    if (len(accessors) > 4096 or any(
        not 0 < entry["count"] <= MAX_VERTICES
        for entry in accessors
    ) or sum(entry["count"] * ACCESSOR_WIDTHS[entry["type"]] * 4 for entry in accessors) > MAX_MESH_BYTES * 2):
        raise ValueError("glTF 几何超出预览范围")
    nodes = header.get("nodes", [])
    if len(nodes) > 1024:
        raise ValueError("glTF 场景节点过多")
    children = [node.get("children", []) for node in nodes]
    pending = {child for group in children for child in group}
    if len(pending) != sum(map(len, children)) or any(child < 0 or child >= len(nodes) for child in pending):
        raise ValueError("glTF 场景层级无效")
    roots = list(set(range(len(nodes))) - pending)
    while roots:
        for child in children[roots.pop()]:
            pending.remove(child)
            roots.append(child)
    if pending:
        raise ValueError("glTF 场景层级包含循环")


def _dense_accessors(header, buffers):
    import numpy as np

    views = header.get("bufferViews", [])

    def view_data(location):
        view = views[location["bufferView"]]
        start = view.get("byteOffset", 0)
        end = start + view["byteLength"]
        return memoryview(buffers[view["buffer"]])[start:end], location.get("byteOffset", 0)

    remaining = 2 * MAX_MESH_BYTES
    for accessor in header.get("accessors", ()):
        sparse = accessor.get("sparse")
        if not sparse:
            continue
        columns = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}.get(accessor["type"])
        if columns is None or not 0 < sparse["count"] <= accessor["count"]:
            raise ValueError("glTF 稀疏网格索引无效")
        dtype = np.dtype(COMPONENT_TYPES[accessor["componentType"]])
        width = dtype.itemsize * columns
        shape = (accessor["count"], columns)
        remaining -= shape[0] * width
        if remaining < 0:
            raise ValueError("glTF 稀疏网格超出预览范围")
        if "bufferView" in accessor:
            source, offset = view_data(accessor)
            stride = views[accessor["bufferView"]].get("byteStride", width)
            dense = np.ndarray(shape, dtype, source, offset=offset, strides=(stride, dtype.itemsize)).copy()
        else:
            dense = np.zeros(shape, dtype=dtype)
        keys, offset = view_data(sparse["indices"])
        key_type = {5121: "u1", 5123: "<u2", 5125: "<u4"}[sparse["indices"]["componentType"]]
        indexes = np.frombuffer(keys, dtype=key_type, count=sparse["count"], offset=offset)
        if indexes[-1] >= shape[0] or np.any(indexes[1:] <= indexes[:-1]):
            raise ValueError("glTF 稀疏网格索引超出范围或顺序无效")
        values, offset = view_data(sparse["values"])
        dense[indexes] = np.frombuffer(values, dtype=dtype, count=columns * sparse["count"], offset=offset).reshape(-1, columns)
        payload = dense.tobytes()
        accessor.update(bufferView=len(views), byteOffset=0)
        del accessor["sparse"]
        views.append({"buffer": len(buffers), "byteLength": len(payload)})
        header["buffers"].append({"byteLength": len(payload)})
        buffers.append(payload)


def _external_gltf(path, *, render, library, versions, cancelled):
    header = read_gltf(path)
    _check_gltf(header)
    segments = header.get("buffers", [])
    if len(segments) + len(header.get("images", ())) > MAX_RESOURCES:
        raise ValueError("glTF 资源数量超出预览范围")
    resources = GltfResources(path, library, versions, cancelled)
    remaining = MAX_BUFFER_BYTES
    buffers = []
    fallback = meshopt_fallback_buffers(header)
    for index, segment in enumerate(segments):
        if index in fallback:
            # 只读取压缩流，无需从 NAS 下载一份可能存在的未压缩备份。
            buffers.append(b"")
            continue
        length = segment["byteLength"]
        if type(length) is not int or not 0 < length <= remaining:
            raise ValueError("glTF 几何缓冲超出 32 MiB 预览范围")
        data = resources.read(segment.get("uri"), length)
        if len(data) != length:
            raise ValueError("glTF 几何缓冲长度与声明不符")
        buffers.append(data)
        remaining -= len(data)
    return _prepare_gltf(header, buffers, resources=resources, render=render, cancelled=cancelled)


def _embedded_gltf(data, header, start, render, cancelled):
    segments = header.get("buffers", [])
    if not segments or len(segments) > MAX_RESOURCES or start + 8 > len(data):
        raise ValueError("GLB 缺少内嵌几何缓冲")
    length, chunk = struct.unpack_from("<I4s", data, start)
    end = start + 8 + length
    if chunk != b"BIN\x00" or end > len(data) or not 0 < segments[0]["byteLength"] <= length:
        raise ValueError("GLB 二进制区段无效")
    buffers = [memoryview(data)[start + 8:end], *([b""] * (len(segments) - 1))]
    return _prepare_gltf(header, buffers, resources=None, render=render, cancelled=cancelled)


def _prepare_gltf(header, buffers, *, resources, render, cancelled):
    views = header.get("bufferViews", [])
    if len(views) > 16_384:
        raise ValueError("glTF 缓冲区布局超出预览范围")
    if compressed_geometry(header):
        decode_geometry(header, buffers, cancelled)
    if sum(view["byteLength"] for view in views) > MAX_BUFFER_BYTES * 3:
        raise ValueError("glTF 缓冲区布局超出预览范围")
    for view in views:
        index = view["buffer"]
        start, length = view.get("byteOffset", 0), view["byteLength"]
        if not 0 <= index < len(buffers) or not 0 <= start < start + length <= len(buffers[index]):
            raise ValueError("glTF 缓冲区布局无效")

    image_budget = 24 << 20

    def read_image(index):
        nonlocal image_budget
        image = header["images"][index]
        if "bufferView" in image:
            return image_from_view(header, buffers, image)
        if resources is not None and "uri" in image and image_budget:
            payload = resources.read(image["uri"], image_budget)
            image_budget -= len(payload)
            return payload
        return None

    materials = prepare_styles(header, read_image) if render else []
    if any("sparse" in accessor for accessor in header.get("accessors", ())):
        _dense_accessors(header, buffers)
    return header, buffers, materials


def _serialize_gltf(header, buffers):
    resolver = {}
    for index, (segment, payload) in enumerate(zip(header["buffers"], buffers)):
        name = f"buffer-{index}.bin"
        segment["uri"] = name
        resolver[name] = payload
    return json.dumps(header, separators=(",", ":")).encode("utf-8"), resolver


def _read_mesh_bytes(path):
    with open(path, "rb") as source:
        data = source.read(MAX_MESH_BYTES + 1)
    if not data or len(data) > MAX_MESH_BYTES:
        raise ValueError("网格文件超出 32 MiB 预览范围")
    return data


def read_gltf_animation(path, extension, *, library, versions, cancelled):
    try:
        if cancelled is not None:
            cancelled()
        if extension == "glb":
            data = _read_mesh_bytes(path)
            header, start = _check_glb(data)
            prepared = _embedded_gltf(data, header, start, True, cancelled)
        else:
            prepared = _external_gltf(path, render=True, library=library, versions=versions, cancelled=cancelled)
        return GltfAnimation(*prepared, cancelled=cancelled, max_triangles=MAX_TRIANGLES)
    except (IndexError, KeyError, TypeError, OverflowError, struct.error) as error:
        raise ValueError("无法读取 glTF 动画工程") from error


def _check_ply(data):
    # 在解析器读取元素之前先限制声明的顶点与三角面规模。
    count = 0
    for line in data[:32 * 1024].splitlines():
        if line == b"end_header":
            return
        if line.startswith(b"element "):
            size = int(line.split()[2])
            count += size
            if not 0 <= size <= MAX_VERTICES or count > MAX_VERTICES + MAX_TRIANGLES:
                raise ValueError("PLY 几何超出预览范围")
    raise ValueError("PLY 文件头不完整")


def _scene(path, extension, *, render=False, library=None, versions=None, cancelled=None):
    import trimesh

    if extension not in MESH_FORMATS:
        raise ValueError("此格式暂无网格预览")
    try:
        materials = []
        resolver = {}
        header = None
        file_type = extension
        if extension == "gltf":
            header, buffers, materials = _external_gltf(path, render=render, library=library,
                                                        versions=versions, cancelled=cancelled)
            data, resolver = _serialize_gltf(header, buffers)
        else:
            data = _read_mesh_bytes(path)
        if extension == "glb":
            header, binary_start = _check_glb(data)
            if compressed_geometry(header) or any("sparse" in item or "bufferView" not in item
                                                  for item in header.get("accessors", ())):
                header, buffers, materials = _embedded_gltf(data, header, binary_start, render, cancelled)
                data, resolver = _serialize_gltf(header, buffers)
                file_type = "gltf"
            elif render:
                data, materials = prepare_materials(data, header, binary_start)
        elif extension == "ply":
            _check_ply(data)
        scene = trimesh.load_scene(io.BytesIO(data), file_type=file_type, process=False,
                                   skip_materials=not materials, ignore_broken=False, resolver=resolver)
        if header is not None:
            scene.metadata["mesh_clips"] = gltf_clips(header)
        # 在展开场景实例前统计大小，避免复制大量重复网格。
        vertex_count = triangle_count = 0
        for node in scene.graph.nodes_geometry:
            _, name = scene.graph[node]
            part = scene.geometry[name]
            if isinstance(part, trimesh.Trimesh):
                vertex_count += len(part.vertices)
                triangle_count += len(part.faces)
        if not 0 < triangle_count <= MAX_TRIANGLES or not 0 < vertex_count <= MAX_VERTICES:
            raise ValueError("网格没有可显示的三角面，或超出预览范围")
        return scene, materials
    except (AssertionError, IndexError, KeyError, TypeError, OverflowError, struct.error, UnicodeError) as error:
        raise ValueError("无法读取网格几何") from error


def _geometry(mesh):
    import numpy as np

    vertices, faces = np.asarray(mesh.vertices), np.asarray(mesh.faces)
    if not len(faces) or not np.isfinite(vertices).all() or faces.min() < 0 or faces.max() >= len(vertices):
        raise ValueError("网格坐标或面索引无效")
    return vertices, faces


def load_mesh(path, extension, *, library=None, versions=None):
    if extension == "3mf":
        parts, _ = read_3mf(path, max_triangles=MAX_TRIANGLES, max_vertices=MAX_VERTICES, render=False)
        return _mesh_arrays(parts)
    if extension in USD_FORMATS:
        parts, _ = read_usd(path, max_triangles=MAX_TRIANGLES, max_vertices=MAX_VERTICES,
                            library=library, versions=versions, render=False)
        return _mesh_arrays(parts)
    if extension == "fbx":
        parts, _ = read_fbx(path, render=True, library=library, versions=versions)
        return _mesh_arrays(parts)
    scene, _ = _scene(path, extension, library=library, versions=versions)
    return _geometry(scene.to_mesh())


def mesh_details(path, extension, *, library=None, versions=None):
    if extension == "3mf":
        return read_3mf(path, max_triangles=MAX_TRIANGLES, max_vertices=MAX_VERTICES, render=False)[1]
    if extension in USD_FORMATS:
        return read_usd(path, max_triangles=MAX_TRIANGLES, max_vertices=MAX_VERTICES,
                        library=library, versions=versions, render=False)[1]
    if extension == "fbx":
        return read_fbx(path, include_clips=True)[1]
    scene, _ = _scene(path, extension, library=library, versions=versions)
    vertices, faces = _geometry(scene.to_mesh())
    return _mesh_details(scene, len(vertices), len(faces))


def _mesh_details(scene, vertices, triangles):
    details = {"mesh_vertices": vertices, "mesh_triangles": triangles}
    if "mesh_clips" in scene.metadata:
        details["mesh_clips"] = scene.metadata["mesh_clips"]
    return details


def _projection(vertices, extension, size, view, frame_bounds=None):
    import numpy as np

    # GLB/OBJ 与 STL/PLY 的常见上轴不同。归一化只作用于预览坐标。
    if extension in {"stl", "ply", "3mf"}:
        vertices = vertices[:, [0, 2, 1]] * [1, 1, -1]
    bounds = np.array(frame_bounds, dtype=float).reshape(2, 3) if frame_bounds is not None else None
    magnitude = np.abs(vertices if bounds is None else bounds).max()
    if magnitude == 0 or not np.isfinite(magnitude):
        raise ValueError("网格没有可显示的尺寸")
    vertices = vertices / magnitude
    low, high = (vertices.min(axis=0), vertices.max(axis=0)) if bounds is None else bounds / magnitude
    vertices -= (low + high) * 0.5
    yaw = np.deg2rad(32 + view * 360 / MESH_VIEWS)
    tilt = np.deg2rad(24)
    sy, cy, st, ct = np.sin(yaw), np.cos(yaw), np.sin(tilt), np.cos(tilt)
    projected = vertices @ np.array([[cy, -sy * st, sy * ct], [0, ct, st], [-sy, -cy * st, cy * ct]])
    # 使用统一缩放，使转动视角时模型尺寸保持稳定。
    radius = np.linalg.norm(high - low)
    if not radius:
        raise ValueError("网格没有可显示的尺寸")
    return projected, 0.86 * size / radius


def _shaded_mesh(projected, faces, size, scale, cancelled):
    import numpy as np
    from PIL import Image, ImageDraw

    screen = np.round(projected[:, :2] * [scale, -scale] + size / 2).astype(int)
    triangles = projected[faces]
    normals = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    drawable = np.flatnonzero((lengths > 0) & (normals[:, 2] != 0))
    if not len(drawable):
        raise ValueError("此角度没有可显示的网格表面")
    lit = np.abs(normals[drawable] @ [-0.35, 0.55, 0.76]) / lengths[drawable]
    shades = (np.array([94, 128, 153]) + lit[:, None] * np.array([103, 93, 82])).clip(0, 255).astype(int)
    order = np.argsort(triangles[drawable, :, 2].mean(axis=1), kind="stable")
    image = Image.new("RGB", (size, size), (234, 239, 244))
    draw = ImageDraw.Draw(image)
    points = screen[faces[drawable[order]]].reshape(-1, 6).tolist()
    for index, (polygon, color) in enumerate(zip(points, shades[order].tolist())):
        if cancelled is not None and index % 4096 == 0:
            cancelled()
        draw.polygon(polygon, fill=tuple(color))
    return image


def _attribute(mesh, key, columns):
    import numpy as np

    value = mesh.vertex_attributes.get(key)
    if value is None or value.ndim != 2 or value.shape[1] not in columns or len(value) != len(mesh.vertices):
        return None
    if not np.isfinite(value).all():
        return None
    if np.issubdtype(value.dtype, np.integer):
        value = value / np.iinfo(value.dtype).max
    if key == "_preview_color":
        value = np.clip(value, 0, 1)
        if value.shape[1] == 3:
            value = np.column_stack((value, np.ones(len(value))))
    return value


def _mesh_arrays(parts):
    import numpy as np

    offsets = np.r_[0, np.cumsum([len(part[0]) for part in parts])]
    vertices = np.concatenate([part[0] for part in parts])
    faces = np.concatenate([part[1] + start for part, start in zip(parts, offsets)])
    return vertices, faces


def _material_image(parts, extension, size, view, cancelled, frame_bounds=None):
    import numpy as np

    vertices = np.concatenate([part[0] for part in parts])
    projected, scale = _projection(vertices, extension, size, view, frame_bounds)
    offset = 0
    draw_parts = []
    for positions, faces, material, uv, colors in parts:
        draw_parts.append((projected[offset:offset + len(positions)], faces, material, uv, colors))
        offset += len(positions)
    try:
        return render_materials(draw_parts, size, scale, cancelled)
    except MaterialPreviewTooLarge:
        # 高重叠场景仍可使用原有网格预览路径。
        offsets = np.r_[0, np.cumsum([len(part[0]) for part in parts])]
        faces = np.concatenate([part[1] + start for part, start in zip(parts, offsets)])
        return _shaded_mesh(projected, faces, size, scale, cancelled)


def mesh_frame_image(animation, clip, offset_ms, view, cancelled):
    parts, bounds = animation.frame(clip, offset_ms, cancelled)
    if not parts:
        from PIL import Image

        return Image.new("RGB", (448, 448), (234, 239, 244))
    return _material_image(parts, "fbx", 448, view, cancelled, bounds)


def mesh_image(path, extension, extent, view=0, cancelled=None, *, library=None, versions=None, source_data=None,
               prefer_thumbnail=False):
    size = min(extent, 768)
    if extension == "3mf":
        if prefer_thumbnail and (cover := three_mf_thumbnail(path, cancelled)) is not None:
            return cover, {}
        try:
            parts, details = read_3mf(path, max_triangles=MAX_TRIANGLES, max_vertices=MAX_VERTICES,
                                      cancelled=cancelled)
        except ThreeMFPreviewLimit:
            if view == 0 and not prefer_thumbnail and (cover := three_mf_thumbnail(path, cancelled)) is not None:
                return cover, {}
            raise
        return _material_image(parts, extension, size, view, cancelled), details
    if extension in USD_FORMATS:
        if source_data is None:
            source_data = read_usd(path, max_triangles=MAX_TRIANGLES, max_vertices=MAX_VERTICES,
                                   library=library, versions=versions, cancelled=cancelled)
        parts, details = source_data
        return _material_image(parts, extension, size, view, cancelled), details
    if extension == "fbx":
        parts, details = read_fbx(path, render=True, cancelled=cancelled, library=library,
                                  versions=versions, data=source_data)
        return _material_image(parts, extension, size, view, cancelled), details
    scene, materials = _scene(path, extension, render=True, library=library, versions=versions, cancelled=cancelled)
    if cancelled is not None:
        cancelled()
    if materials:
        import trimesh

        parts = []
        for part in scene.dump():
            if not isinstance(part, trimesh.Trimesh) or not len(part.faces):
                continue
            positions, faces = _geometry(part)
            material = materials[int(part.visual.material.name)]
            uv = _attribute(part, "_preview_uv", (2,))
            colors = _attribute(part, "_preview_color", (3, 4))
            parts.append((positions, faces, material, uv, colors))
        details = _mesh_details(scene, sum(len(part[0]) for part in parts), sum(len(part[1]) for part in parts))
        return _material_image(parts, extension, size, view, cancelled), details
    vertices, faces = _geometry(scene.to_mesh())
    projected, scale = _projection(vertices, extension, size, view)
    return _shaded_mesh(projected, faces, size, scale, cancelled), _mesh_details(scene, len(vertices), len(faces))
