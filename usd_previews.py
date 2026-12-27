"""用 OpenUSD 合成只读场景，再交给本地网格预览。"""

import math
import os
from pathlib import Path, PurePosixPath
import posixpath
import shutil
import tempfile
from zipfile import BadZipFile, ZIP_STORED, ZipFile

from glb_materials import IMAGE_PIXELS, BaseColor, read_base_texture
from source_identity import source_identity
from usd_skeleton import UsdSkeletons


USD_LAYERS = frozenset({"usd", "usda", "usdc"})
USD_FORMATS = USD_LAYERS | {"usdz"}
MAX_LAYERS = 128
MAX_LAYER_BYTES = 32 * 1024**2
MAX_STAGE_BYTES = 96 * 1024**2


def _relative_layer(name):
    if (not name or len(name) > 4096 or name.startswith("/") or any(c in name for c in "\\:[]%")
            or any(ord(c) < 32 for c in name) or PurePosixPath(name).suffix[1:].lower() not in USD_LAYERS):
        raise ValueError("USD 场景引用需要本地 USD 图层")
    return name


def _open_layer(Sdf, identifier):
    layer = Sdf.Layer.FindOrOpen(identifier)
    if not layer:
        raise ValueError("无法读取 USD 图层")
    return layer


def _layer_dependencies(layer):
    from pxr import UsdUtils

    # 值剪辑也会在求取几何属性时加载图层，因此需要一样的范围检查。
    dependencies = set(layer.GetCompositionAssetDependencies())
    _, references, _ = UsdUtils.ExtractExternalReferences(layer.identifier)
    dependencies.update(name for name in references
                        if PurePosixPath(name).suffix[1:].lower() in USD_FORMATS)
    return dependencies


def _plain_layers(path, library, versions=None, cancelled=None, *, scan=False):
    from pxr import Sdf

    root = Path(library).resolve(strict=True) if library else path.parent.resolve(strict=True)
    first = path.resolve(strict=True)
    pending = [first]
    dirty = {}
    layers = {}
    remaining = MAX_STAGE_BYTES
    while pending:
        current = pending.pop()
        if current in layers:
            continue
        if len(layers) >= MAX_LAYERS:
            raise ValueError("USD 图层数量超出预览范围")
        if cancelled is not None:
            cancelled()
        if not current.is_relative_to(root):
            raise ValueError("USD 场景引用超出素材库")
        try:
            status = current.stat()
        except FileNotFoundError:
            if scan:
                continue
            raise
        if not 0 < status.st_size <= min(remaining, MAX_LAYER_BYTES):
            raise ValueError("USD 图层大小超出预览范围")
        remaining -= status.st_size
        if current != first and versions is not None:
            uri = os.path.relpath(current, first.parent).replace(os.sep, "/")
            seen = [status.st_mtime, status.st_size, source_identity(status)]
            if versions.get(uri) != seen:
                raise ValueError("USD 引用图层已变化，请刷新目录后重试")
        # 默认文件解析器会按图层位置查找这里预先确认的相对路径。
        layer = _open_layer(Sdf, str(current))
        layers[current] = layer
        for name in _layer_dependencies(layer):
            expected = Path(os.path.abspath(current.parent / _relative_layer(name)))
            target = expected.resolve()
            if not target.is_relative_to(root) or target != expected:
                raise ValueError("USD 场景引用超出素材库或指向链接文件")
            if target == first:
                continue
            uri = os.path.relpath(target, first.parent).replace(os.sep, "/")
            dirty[uri] = target
            if len(dirty) >= MAX_LAYERS:
                raise ValueError("USD 引用图层数量超出预览范围")
            pending.append(target)
    return layers[first], tuple(layers.values()), sorted(dirty)


def usd_resource_uris(path, library):
    try:
        from pxr import Tf
    except ImportError:
        return None
    try:
        return _plain_layers(Path(path), library, scan=True)[2]
    except OSError:
        return None
    except (Tf.ErrorException, ValueError, RuntimeError):
        return ()


def _package_layers(path, cancelled, snapshot=None):
    from pxr import Ar, Sdf

    if not 0 < path.stat().st_size <= MAX_STAGE_BYTES:
        raise ValueError("USDZ 大小超出预览范围")
    with ZipFile(path) as archive:
        entries = archive.infolist()
        if not entries or len(entries) > 512 or sum(entry.file_size for entry in entries) > MAX_STAGE_BYTES:
            raise ValueError("USDZ 内容超出预览范围")
        if any(entry.compress_type != ZIP_STORED or entry.flag_bits & 1 or entry.filename.startswith("/")
               or any(c in entry.filename for c in "\\:[]") or ".." in PurePosixPath(entry.filename).parts
               for entry in entries):
            raise ValueError("不支持此 USDZ 压缩方式或资源路径")
        by_name = {_package_member(entry): entry for entry in entries}
        if len(by_name) != len(entries):
            raise ValueError("USDZ 包含重复资源名")
        first = _relative_layer(_package_member(entries[0]))
        pending, layers = [first], {}
        while pending:
            member = pending.pop()
            if member in layers:
                continue
            if len(layers) >= MAX_LAYERS or not 0 < by_name[member].file_size <= MAX_LAYER_BYTES:
                raise ValueError("USDZ 图层超出预览范围")
            if cancelled is not None:
                cancelled()
            if snapshot is not None:
                target = snapshot / member
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(by_name[member]) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                identifier = str(target)
            else:
                identifier = Ar.JoinPackageRelativePath(str(path), member)
            layer = _open_layer(Sdf, identifier)
            layers[member] = layer
            parent = posixpath.dirname(member)
            for name in _layer_dependencies(layer):
                relative = _relative_layer(name)
                target = posixpath.normpath(posixpath.join(parent, relative))
                if target not in by_name:
                    if relative.startswith(("./", "../")) or relative not in by_name:
                        raise ValueError("USDZ 引用的图层不在包内")
                    target = relative
                pending.append(target)
    return layers[first], tuple(layers.values())


def _snapshot_plain(path, library, versions, checkpoint, snapshot):
    original, held_layers, _ = _plain_layers(path, library, versions, checkpoint)
    home = Path(library).resolve(strict=True) if library else path.parent
    root_relative = Path(original.realPath).relative_to(home)
    sources = [Path(layer.realPath) for layer in held_layers]
    # 放弃 OpenUSD 对原图层的引用，由普通短时文件读取制作快照。
    del original, held_layers
    for source in sources:
        checkpoint()
        target = snapshot / source.relative_to(home)
        target.parent.mkdir(parents=True, exist_ok=True)
        before = source.stat()
        if versions is not None and source != path:
            uri = os.path.relpath(source, path.parent).replace(os.sep, "/")
            if versions.get(uri) != [before.st_mtime, before.st_size, source_identity(before)]:
                raise ValueError("USD 引用图层已变化，请刷新目录后重试")
        shutil.copyfile(source, target)
        after = source.stat()
        if (before.st_mtime_ns, before.st_size, source_identity(before)) != (
            after.st_mtime_ns, after.st_size, source_identity(after)
        ):
            raise ValueError("制作预览时 USD 图层已变化，请刷新目录后重试")
    root, layers, _ = _plain_layers(snapshot / root_relative, snapshot, cancelled=checkpoint)
    return root, layers


def _package_member(entry):
    if not entry.flag_bits & 0x800:
        # OpenUSD 的部分打包器写 UTF-8 文件名时未设置 ZIP 的 UTF-8 位。
        try:
            return entry.filename.encode("cp437").decode("utf-8")
        except (UnicodeDecodeError, UnicodeEncodeError):
            pass
    return entry.filename


def _triangles(vertices, counts, indices, holes, maximum):
    import numpy as np

    if (counts.ndim != 1 or indices.ndim != 1 or not len(counts) or counts.min() < 3
            or counts.sum() != len(indices) or indices.min() < 0 or indices.max() >= len(vertices)
            or int(counts.sum()) - 2 * len(counts) > maximum):
        raise ValueError("USD 的面索引无效或超出预览范围")
    excluded = set(holes)
    if np.all(counts == 3):
        faces = np.arange(len(indices), dtype=np.int64).reshape(-1, 3)
        if excluded:
            keep = [i for i in range(len(faces)) if i not in excluded]
            faces = faces[keep]
        return faces
    from mapbox_earcut import triangulate_float64

    if not excluded and np.all(counts == 4):
        positions = vertices[indices.reshape(-1, 4)]
        edges = np.roll(positions, -1, axis=1) - positions
        turns = np.cross(edges, np.roll(edges, -1, axis=1))
        normals = turns.sum(axis=1)
        convex = np.min(np.einsum("ijk,ik->ij", turns, normals), axis=1) >= 0
        faces = np.arange(len(indices), dtype=np.int64).reshape(-1, 4)[:, [0, 1, 2, 0, 2, 3]]
        # 普通四边面批量展开，只对凹面调用完整的多边形剖分。
        for index in np.flatnonzero(~convex):
            points = positions[index] - positions[index, 0]
            flat = np.delete(points, np.argmax(np.abs(normals[index])), axis=1)
            order = triangulate_float64(flat, np.array([4], dtype=np.uint32))
            if len(order) == 6:
                faces[index] = index * 4 + order
        return faces.reshape(-1, 3)

    batches = []
    offset = 0
    for number, count in enumerate(counts):
        corners = np.arange(offset, offset + count, dtype=np.int64)
        offset += count
        if number in excluded:
            continue
        if count == 3:
            batches.append(corners.reshape(1, 3))
            continue
        points = vertices[indices[corners]]
        origin = points[0]
        local = points - origin
        normal = np.cross(local, np.roll(local, -1, axis=0)).sum(axis=0)
        projected = np.delete(local, int(np.argmax(np.abs(normal))), axis=1)
        order = triangulate_float64(projected, np.array([count], dtype=np.uint32))
        if len(order):
            batches.append(corners[order].reshape(-1, 3))
    return np.concatenate(batches) if batches else np.empty((0, 3), dtype=np.int64)


def _texture_coordinates(shader, mesh, time):
    from pxr import UsdGeom, UsdShade

    st = shader.GetInput("st")
    connection = st.GetConnectedSource() if st else None
    if connection:
        reader = UsdShade.Shader(connection[0].GetPrim())
        name_input = reader.GetInput("varname")
        name = name_input.Get(time) if name_input else None
        # 预览使用标准 UV 读取器，其他材质网络仍可显示基础颜色。
        if not name:
            return None
    else:
        name = "st"
    primvar = UsdGeom.PrimvarsAPI(mesh).FindPrimvarWithInheritance(str(name))
    return primvar if primvar else None


def _appearance(mesh, time, texture_lookup, bound_prim):
    import numpy as np
    from pxr import UsdShade

    material, _ = UsdShade.MaterialBindingAPI(bound_prim).ComputeBoundMaterial()
    if material:
        source, _, _ = material.ComputeSurfaceSource()
        if source:
            diffuse = source.GetInput("diffuseColor")
            connected = diffuse.GetConnectedSource() if diffuse and texture_lookup is not None else None
            if connected:
                shader = UsdShade.Shader(connected[0].GetPrim())
                if shader and shader.GetIdAttr().Get() == "UsdUVTexture":
                    file_input = shader.GetInput("file")
                    asset = file_input.Get(time) if file_input else None
                    coordinates = _texture_coordinates(shader, mesh, time)
                    if asset and asset.path and coordinates is not None:
                        values = coordinates.ComputeFlattened(time)
                        if values is not None and len(values):
                            uv = np.array(values, dtype=float)
                            if uv.ndim == 2 and uv.shape[1] == 2 and np.isfinite(uv).all():
                                uv[:, 1] = 1 - uv[:, 1]
                                texture = texture_lookup(asset, file_input.GetAttr(), time)
                                if texture is not None:
                                    wraps = {"clamp": 33071, "mirror": 33648}
                                    wrap = tuple(wraps.get(shader.GetInput(key).Get(time), 10497)
                                                 if shader.GetInput(key) else 10497 for key in ("wrapS", "wrapT"))
                                    return BaseColor(texture=texture, wrap=wrap, double_sided=True), uv, coordinates.GetInterpolation(), None
            value = diffuse.Get(time) if diffuse else None
            if value is not None:
                return BaseColor(factor=(*value, 1.0), double_sided=True), None, None, None
    display = mesh.GetDisplayColorPrimvar()
    colors = display.ComputeFlattened(time) if display else None
    if colors is not None and len(colors):
        if len(colors) == 1:
            return BaseColor(factor=(*colors[0], 1.0), double_sided=True), None, None, None
        if display.GetInterpolation() in {"vertex", "varying"}:
            return BaseColor(double_sided=True), None, None, np.column_stack((np.asarray(colors), np.ones(len(colors))))
    return BaseColor(factor=(0.39, 0.56, 0.70, 1.0), double_sided=True), None, None, None


def _part_template(mesh, time, texture_lookup, bound_prim, vertex_count, indices, corners):
    import numpy as np

    style, uv, interpolation, colors = _appearance(mesh, time, texture_lookup, bound_prim)
    if colors is not None and (len(colors) != vertex_count or not np.isfinite(colors).all()):
        colors = None
    faces = indices[corners]
    lookup = None
    if uv is not None and interpolation == "faceVarying" and len(uv) == len(indices):
        used, remapped = np.unique(corners, return_inverse=True)
        lookup, uv = indices[used], uv[used]
        faces = remapped.reshape(-1, 3)
    elif uv is not None and (interpolation not in {"vertex", "varying"} or len(uv) != vertex_count):
        uv = None
    return lookup, faces, style, uv, colors


def _material_groups(mesh, time, counts, corners):
    import numpy as np
    from pxr import UsdShade

    prim = mesh.GetPrim()
    subsets = UsdShade.MaterialBindingAPI(prim).GetMaterialBindSubsets()
    if subsets:
        polygons = np.searchsorted(np.cumsum(counts), corners[:, 0], side="right")
        taken = np.zeros(len(corners), dtype=bool)
        for subset in subsets:
            indexes = subset.GetIndicesAttr().Get(time)
            if indexes is None or not len(indexes):
                continue
            selected = np.isin(polygons, np.asarray(indexes)) & ~taken
            taken |= selected
            if selected.any():
                yield subset.GetPrim(), corners[selected]
        corners = corners[~taken]
    if len(corners):
        yield prim, corners


def _package_textures(path, snapshot=None):
    from pxr import Ar

    textures = {}
    remaining = IMAGE_PIXELS

    def load(asset, attribute, time):
        nonlocal remaining
        if snapshot is None:
            resolved = asset.resolvedPath
            if not Ar.IsPackageRelativePath(resolved):
                return None
            archive, member = Ar.SplitPackageRelativePathOuter(resolved)
            if Path(archive) != path or "[" in member:
                return None
            members = (member,)
        else:
            name = asset.path
            stack = attribute.GetPropertyStack(time)
            if not stack or name.startswith("/") or any(c in name for c in "\\:[]"):
                return None
            author = Path(stack[0].layer.realPath)
            if not author.is_relative_to(snapshot):
                return None
            parent = author.parent.relative_to(snapshot).as_posix()
            member = posixpath.normpath(posixpath.join(parent, name))
            members = (member,) if name.startswith(("./", "../")) else (member, name)
        for member in members:
            if member not in textures:
                textures[member] = None
                with ZipFile(path) as package:
                    entry = next((item for item in package.infolist() if _package_member(item) == member), None)
                    if entry is not None and entry.file_size <= MAX_LAYER_BYTES:
                        texture, pixels = read_base_texture(package.read(entry), remaining)
                        textures[member] = texture
                        remaining -= pixels
            if textures[member] is not None:
                return textures[member]
        return None

    return load


class UsdPreview:
    def __init__(self, path, *, max_triangles, max_vertices, library=None, versions=None, cancelled=None, retain=False):
        from pxr import Ar, Tf, Usd, UsdGeom

        self.max_triangles, self.max_vertices = max_triangles, max_vertices
        self.snapshot = tempfile.TemporaryDirectory(prefix="materialcenter-usd-", ignore_cleanup_errors=True) if retain and os.name == "nt" else None
        local = Path(self.snapshot.name).resolve() if self.snapshot else None
        self.context = Ar.ResolverContext(Ar.DefaultResolverContext([str(local)] if local else []))
        self.templates = {}
        self.bounds = None
        self.meshes = []
        self.texture_lookup = None
        checkpoint = cancelled or (lambda: None)
        try:
            path = Path(path).resolve(strict=True)
            with Ar.ResolverContextBinder(self.context):
                if path.suffix.lower() == ".usdz":
                    root, self.layers = _package_layers(path, checkpoint, local)
                    self.texture_lookup = _package_textures(path, local)
                elif local:
                    root, self.layers = _snapshot_plain(path, library, versions, checkpoint, local)
                else:
                    root, self.layers, _ = _plain_layers(path, library, versions, checkpoint)
                self.stage = Usd.Stage.Open(root, Usd.Stage.LoadAll)
                prims = []
                for number, prim in enumerate(Usd.PrimRange.Stage(self.stage, Usd.TraverseInstanceProxies())):
                    if number >= 10_000:
                        raise ValueError("USD 场景节点数量超出预览范围")
                    if number % 64 == 0:
                        checkpoint()
                    prims.append(prim)
                    mesh = UsdGeom.Mesh(prim)
                    if mesh and mesh.ComputePurpose() != UsdGeom.Tokens.guide:
                        self.meshes.append(mesh)
                self.skeletons = UsdSkeletons(prims, checkpoint)
                self.start, self.end, self.rate = self._timeline(prims)
                self.z_up = UsdGeom.GetStageUpAxis(self.stage) == UsdGeom.Tokens.z
        except (Tf.ErrorException, BadZipFile, RuntimeError) as error:
            raise ValueError("无法读取此 USD 场景") from error
        self.duration_ms = round((self.end - self.start) / self.rate * 1000) if self.start is not None else 0
        if not 0 <= self.duration_ms < 2**31:
            raise ValueError("USD 动画时间超出预览范围")

    def __del__(self):
        snapshot = getattr(self, "snapshot", None)
        if snapshot is not None:
            # Windows 不允许删除仍被 OpenUSD 映射的本地图层，先释放场景引用。
            self.meshes = []
            self.skeletons = None
            self.stage = None
            self.layers = ()
            snapshot.cleanup()

    def _timeline(self, prims):
        from pxr import UsdGeom

        attributes = list(self.skeletons.animation_attributes.values())
        for prim in prims:
            xform = UsdGeom.Xformable(prim)
            if xform and xform.TransformMightBeTimeVarying():
                attributes.extend(operation.GetAttr() for operation in xform.GetOrderedXformOps())
            imageable = UsdGeom.Imageable(prim)
            if imageable:
                attributes.append(imageable.GetVisibilityAttr())
        for mesh in self.meshes:
            attributes.extend((mesh.GetPointsAttr(), mesh.GetFaceVertexIndicesAttr(),
                               mesh.GetFaceVertexCountsAttr(), mesh.GetHoleIndicesAttr()))
        rate = self.stage.GetTimeCodesPerSecond()
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("USD 场景帧率无效")
        if self.stage.HasAuthoredTimeCodeRange():
            start, end = self.stage.GetStartTimeCode(), self.stage.GetEndTimeCode()
            if math.isfinite(start) and math.isfinite(end) and start <= end:
                varying = any(attr and attr.GetNumTimeSamples() > 1 for attr in attributes)
                return start, end if varying else start, rate
        varying = [attr for attr in attributes if attr and attr.GetNumTimeSamples() > 1]
        if varying:
            first = [attr.GetBracketingTimeSamples(-1e15) for attr in varying]
            last = [attr.GetBracketingTimeSamples(1e15) for attr in varying]
            start = min(sample[0] for sample in first if sample)
            end = max(sample[-1] for sample in last if sample)
            if math.isfinite(start) and math.isfinite(end):
                return start, end, rate
        return None, None, rate

    def _geometry(self, time, checkpoint):
        import numpy as np
        from pxr import UsdGeom

        world = UsdGeom.XformCache(time)
        joint_cache = {}
        vertex_count = 0
        for number, mesh in enumerate(self.meshes):
            if number % 32 == 0:
                checkpoint()
            if mesh.ComputeVisibility(time) == UsdGeom.Tokens.invisible:
                continue
            points = mesh.GetPointsAttr().Get(time)
            if points is None or not len(points):
                continue
            vertex_count += len(points)
            if vertex_count > self.max_vertices:
                raise ValueError("USD 场景网格超出预览范围")
            points, transform = self.skeletons.points(mesh.GetPrim(), points, time, joint_cache)
            matrix = np.asarray(world.GetLocalToWorldTransform(transform), dtype=float)
            positions = np.asarray(points, dtype=float) @ matrix[:3, :3] + matrix[3, :3]
            if not np.isfinite(positions).all():
                raise ValueError("USD 场景存在无效坐标")
            if self.z_up:
                positions = positions[:, [0, 2, 1]] * [1, 1, -1]
            yield mesh, positions

    def _parts(self, time, render, checkpoint):
        import numpy as np
        from pxr import UsdShade

        parts, triangles, vertices = [], 0, 0
        for mesh, positions in self._geometry(time, checkpoint):
            count = len(positions)
            path = mesh.GetPath()
            cached = self.templates.get(path) if render else None
            if cached is not None and cached[0] == count:
                _, mesh_triangles, templates = cached
            else:
                attributes = (mesh.GetFaceVertexCountsAttr(), mesh.GetFaceVertexIndicesAttr(), mesh.GetHoleIndicesAttr())
                counts, indices, holes = (attr.Get(time) for attr in attributes)
                if counts is None or indices is None or not len(counts) or not len(indices):
                    continue
                if len(indices) > self.max_triangles * 3:
                    raise ValueError("USD 场景网格超出预览范围")
                counts, indices = np.asarray(counts, dtype=np.int64), np.asarray(indices, dtype=np.int64)
                corners = _triangles(positions, counts, indices, holes or (), self.max_triangles - triangles)
                if not len(corners):
                    continue
                mesh_triangles = len(corners)
                if render:
                    templates = [_part_template(mesh, time, self.texture_lookup, material, count, indices, group)
                                 for material, group in _material_groups(mesh, time, counts, corners)]
                    subsets = UsdShade.MaterialBindingAPI(mesh.GetPrim()).GetMaterialBindSubsets()
                    topology_varies = any(attr.ValueMightBeTimeVarying() for attr in attributes)
                    if not topology_varies and not any(s.GetIndicesAttr().ValueMightBeTimeVarying() for s in subsets):
                        self.templates[path] = count, mesh_triangles, templates
                else:
                    templates = [(None, indices[corners], None, None, None)]
            triangles += mesh_triangles
            vertices += count
            if triangles > self.max_triangles:
                raise ValueError("USD 场景网格超出预览范围")
            for lookup, faces, material, uv, colors in templates:
                parts.append((positions if lookup is None else positions[lookup], faces, material, uv, colors))
        clips = [{"id": 0, "name": "场景动画", "duration_ms": self.duration_ms}] if self.duration_ms else []
        return parts, {"mesh_vertices": vertices, "mesh_triangles": triangles, "mesh_clips": clips}

    def preview(self, render, cancelled):
        from pxr import Ar, Tf, Usd

        checkpoint = cancelled or (lambda: None)
        try:
            with Ar.ResolverContextBinder(self.context):
                times = [Usd.TimeCode.EarliestTime() if self.start is None else Usd.TimeCode(self.start)]
                if self.duration_ms:
                    times += [Usd.TimeCode((self.start + self.end) / 2), Usd.TimeCode(self.end)]
                for time in times:
                    parts, details = self._parts(time, render, checkpoint)
                    if parts:
                        return parts, details
        except Tf.ErrorException as error:
            raise ValueError("无法读取此 USD 场景") from error
        raise ValueError("此 USD 场景没有可显示的多边形网格")

    def frame(self, clip, offset_ms, cancelled):
        import numpy as np
        from pxr import Ar, Tf, Usd

        if clip != 0 or not self.duration_ms:
            raise ValueError("此 USD 场景没有可播放的动画")
        checkpoint = cancelled or (lambda: None)
        try:
            with Ar.ResolverContextBinder(self.context):
                offset_seconds = max(0, offset_ms) / 1000
                time = Usd.TimeCode(self.end if offset_ms >= self.duration_ms else
                                    min(self.end, self.start + offset_seconds * self.rate))
                parts, _ = self._parts(time, True, checkpoint)
                if self.bounds is None:
                    # 先抽样建立统一取景，播放及旋转时不按单帧重新缩放。
                    ranges = [(positions.min(axis=0), positions.max(axis=0))
                              for value in np.linspace(self.start, self.end, 5)
                              for _, positions in self._geometry(Usd.TimeCode(value), checkpoint)]
                    if ranges:
                        samples = np.asarray(ranges)
                        low, high = samples[:, 0].min(axis=0), samples[:, 1].max(axis=0)
                        self.bounds = low, high
                return parts, self.bounds
        except Tf.ErrorException as error:
            raise ValueError("无法读取 USD 的动画姿态") from error


def read_usd(path, *, max_triangles, max_vertices, library=None, versions=None, cancelled=None, render=True):
    scene = UsdPreview(path, max_triangles=max_triangles, max_vertices=max_vertices,
                       library=library, versions=versions, cancelled=cancelled)
    return scene.preview(render, cancelled)
