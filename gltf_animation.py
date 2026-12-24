"""以原有 glTF 材质预览网格采样关键帧、蒙皮和形变目标。"""

from dataclasses import dataclass
from math import acos, isfinite, sin

from gltf_compression import ACCESSOR_WIDTHS, COMPONENT_TYPES


_PATHS = {"translation", "rotation", "scale", "weights"}


def gltf_clips(header):
    accessors = header.get("accessors", ())
    clips = []
    for index, animation in enumerate(header.get("animations", ())[:64]):
        samplers = animation.get("samplers", ())
        duration = 0
        for channel in animation.get("channels", ()):
            if channel.get("target", {}).get("path") not in _PATHS:
                continue
            try:
                end = accessors[samplers[channel["sampler"]]["input"]]["max"][0]
                if isfinite(end) and 0 < end <= 86400:
                    duration = max(duration, round(end * 1000))
            except (IndexError, KeyError, TypeError):
                continue
        if duration:
            name = animation.get("name") or f"片段 {index + 1}"
            clips.append({"id": index, "name": str(name)[:512], "duration_ms": duration})
    return clips


def _unit(rotation):
    import numpy as np

    length = np.linalg.norm(rotation)
    if not np.isfinite(length) or length < 1e-12:
        raise ValueError("glTF 动画旋转无效")
    return rotation / length


def _sample(keys, values, kind, path, second):
    import numpy as np

    left = min(max(int(np.searchsorted(keys, second, side="right")) - 1, 0), len(keys) - 1)
    if kind == "STEP" or left == len(keys) - 1 or second <= keys[0]:
        value = values[left, 1 if kind == "CUBICSPLINE" else 0]
    else:
        right = left + 1
        span = float(keys[right] - keys[left])
        t = (second - keys[left]) / span
        if kind == "CUBICSPLINE":
            t2, t3 = t * t, t * t * t
            value = ((2 * t3 - 3 * t2 + 1) * values[left, 1] + (t3 - 2 * t2 + t) * span * values[left, 2]
                     + (-2 * t3 + 3 * t2) * values[right, 1] + (t3 - t2) * span * values[right, 0])
        elif path == "rotation":
            a, b = _unit(values[left, 0]), _unit(values[right, 0])
            cosine = float(a @ b)
            if cosine < 0:
                cosine, b = -cosine, -b
            if cosine > 0.9995:
                value = (1 - t) * a + t * b
            else:
                angle = acos(min(1, cosine))
                value = (sin((1 - t) * angle) * a + sin(t * angle) * b) / sin(angle)
        else:
            value = (1 - t) * values[left, 0] + t * values[right, 0]
    return _unit(value) if path == "rotation" else value


def _transform(node, changed):
    import numpy as np

    if "matrix" in node:
        return np.asarray(node["matrix"], dtype=float).reshape(4, 4).T
    x, y, z, w = _unit(np.asarray(changed.get("rotation", node.get("rotation", (0, 0, 0, 1))), dtype=float))
    matrix = np.eye(4)
    matrix[:3, :3] = np.array([
        [1 - 2 * (y*y + z*z), 2 * (x*y - z*w), 2 * (x*z + y*w)],
        [2 * (x*y + z*w), 1 - 2 * (x*x + z*z), 2 * (y*z - x*w)],
        [2 * (x*z - y*w), 2 * (y*z + x*w), 1 - 2 * (x*x + y*y)],
    ]) * changed.get("scale", node.get("scale", (1, 1, 1)))
    matrix[:3, 3] = changed.get("translation", node.get("translation", (0, 0, 0)))
    return matrix


def _apply(points, matrix):
    return points @ matrix[:3, :3].T + matrix[:3, 3]


@dataclass
class _Primitive:
    position: object
    faces: object
    style: object
    uv: object
    colors: object
    morph: tuple
    weights: object
    joints: object


class GltfAnimation:
    def __init__(self, header, buffers, materials, *, cancelled, max_triangles):
        self.header, self.buffers, self.materials = header, buffers, materials
        self.nodes = header.get("nodes", ())
        self.parents = {child: index for index, node in enumerate(self.nodes) for child in node.get("children", ())}
        roots = [index for index in range(len(self.nodes)) if index not in self.parents]
        self.order = list(roots)
        for node in self.order:
            self.order.extend(self.nodes[node].get("children", ()))
        scenes = header.get("scenes", ())
        visible = list(scenes[header.get("scene", 0)].get("nodes", ())) if scenes else roots.copy()
        for node in visible:
            visible_node = self.nodes[node]
            visible.extend(visible_node.get("children", ()))
            if len(visible) > len(self.nodes):
                raise ValueError("glTF 动画场景层级无效")

        self.transforms = [_transform(node, {}) for node in self.nodes]
        self.accessors, self.tracks, self.bounds = {}, {}, {}
        self.meshes = {}
        self.instances = []
        self.skins = {}
        self.clips = {clip["id"]: clip for clip in gltf_clips(header)}
        triangles = vertices = 0
        for index in visible:
            if cancelled is not None:
                cancelled()
            node = self.nodes[index]
            if "mesh" not in node:
                continue
            mesh_id = node["mesh"]
            if mesh_id not in self.meshes:
                mesh = header["meshes"][mesh_id]
                self.meshes[mesh_id] = tuple(self._primitive(primitive) for primitive in mesh["primitives"]
                                             if primitive.get("mode", 4) in (4, 5, 6))
            parts = self.meshes[mesh_id]
            triangles += sum(len(primitive.faces) for primitive in parts)
            vertices += sum(len(primitive.position) for primitive in parts)
            if triangles > max_triangles or vertices > 3 * max_triangles:
                raise ValueError("glTF 动画超出网格预览范围")
            skin = node.get("skin")
            if skin is not None and skin not in self.skins:
                self.skins[skin] = self._skin(header["skins"][skin])
            self.instances.append((index, mesh_id, skin))
        if not triangles:
            raise ValueError("glTF 动画未包含可见三角网格")

    def _accessor(self, index):
        import numpy as np

        if index in self.accessors:
            return self.accessors[index]
        accessor = self.header["accessors"][index]
        dtype = np.dtype(COMPONENT_TYPES[accessor["componentType"]])
        width = ACCESSOR_WIDTHS[accessor["type"]]
        shape = (accessor["count"], width)
        if "bufferView" not in accessor:
            data = np.zeros(shape, dtype=dtype)
        else:
            view = self.header["bufferViews"][accessor["bufferView"]]
            start = view.get("byteOffset", 0)
            payload = memoryview(self.buffers[view["buffer"]])[start:start + view["byteLength"]]
            stride = view.get("byteStride", width * dtype.itemsize)
            if stride < width * dtype.itemsize:
                raise ValueError("glTF 动画访问器步长无效")
            data = np.ndarray(shape, dtype, payload, offset=accessor.get("byteOffset", 0), strides=(stride, dtype.itemsize))
        if accessor.get("normalized") and np.issubdtype(dtype, np.integer):
            data = np.maximum(-1, data.astype(np.float32) / np.iinfo(dtype).max)
        self.accessors[index] = data
        return data

    def _primitive(self, primitive):
        import numpy as np

        attrs = primitive["attributes"]

        def optional(name):
            return self._accessor(attrs[name]) if name in attrs else None

        position = self._accessor(attrs["POSITION"]).astype(np.float32, copy=False)
        if position.shape[1] != 3:
            raise ValueError("glTF 动画顶点坐标无效")
        indexes = (self._accessor(primitive["indices"]).ravel() if "indices" in primitive else
                   np.arange(len(position), dtype=np.int32))
        if indexes.dtype.kind not in "ui" or len(indexes) < 3 or indexes.min() < 0 or indexes.max() >= len(position):
            raise ValueError("glTF 动画网格索引无效")
        mode = primitive.get("mode", 4)
        if mode == 4:
            faces = indexes.reshape(-1, 3)
        elif mode == 5:
            faces = np.column_stack((indexes[:-2], indexes[1:-1], indexes[2:]))
            faces[1::2] = faces[1::2][:, [1, 0, 2]]
        else:
            faces = np.column_stack((np.full(len(indexes) - 2, indexes[0]), indexes[1:-1], indexes[2:]))
        uv, colors = optional("_preview_uv"), optional("_preview_color")
        if uv is not None and (uv.shape != (len(position), 2) or not np.isfinite(uv).all()):
            uv = None
        if colors is not None:
            if len(colors) != len(position) or colors.shape[1] not in (3, 4) or not np.isfinite(colors).all():
                colors = None
            elif colors.shape[1] == 3:
                colors = np.column_stack((colors, np.ones(len(colors), dtype=colors.dtype)))

        morph = tuple(self._accessor(target["POSITION"]) if "POSITION" in target else None
                      for target in primitive.get("targets", ()))
        if len(morph) > 64 or any(delta is not None and delta.shape != position.shape for delta in morph):
            raise ValueError("glTF 动画形变目标超出预览范围")
        labels = sorted(name for name in attrs if name.startswith("JOINTS_"))
        if len(labels) > 4:
            raise ValueError("glTF 顶点骨骼权重集合过多")
        joint_sets, weight_sets = [], []
        for label in labels:
            joints = self._accessor(attrs[label])
            weights = self._accessor(attrs["WEIGHTS_" + label[7:]])
            if (joints.shape != (len(position), 4) or weights.shape != joints.shape or
                    joints.dtype.kind not in "ui" or weights.dtype.kind != "f" or
                    np.any(joints < 0) or not np.isfinite(weights).all()):
                raise ValueError("glTF 动画骨骼权重无效")
            joint_sets.append(joints)
            weight_sets.append(weights)
        weights = joints = None
        if joint_sets:
            joints = np.concatenate(joint_sets, axis=1)
            weights = np.maximum(0, np.concatenate(weight_sets, axis=1))
            total = weights.sum(axis=1, keepdims=True)
            weights = np.divide(weights, total, out=np.zeros_like(weights), where=total > 0)
        return _Primitive(position, faces, self.materials[primitive["material"]], uv, colors, morph, weights, joints)

    def _skin(self, skin):
        import numpy as np

        joints = skin["joints"]
        if not joints or len(joints) > len(self.nodes) or any(joint < 0 or joint >= len(self.nodes) for joint in joints):
            raise ValueError("glTF 动画关节索引无效")
        if "inverseBindMatrices" in skin:
            bases = self._accessor(skin["inverseBindMatrices"]).reshape(-1, 4, 4).transpose(0, 2, 1)
            if len(bases) < len(joints):
                raise ValueError("glTF 动画绑定矩阵不完整")
            bases = bases[:len(joints)]
        else:
            bases = np.broadcast_to(np.eye(4), (len(joints), 4, 4))
        return joints, bases

    def _tracks(self, clip):
        import numpy as np

        if clip in self.tracks:
            return self.tracks[clip]
        animation = self.header["animations"][clip]
        tracks = []
        if len(animation["channels"]) > len(self.nodes) * len(_PATHS):
            raise ValueError("glTF 动画轨道过多")
        for channel in animation["channels"]:
            path = channel["target"].get("path")
            if path not in _PATHS:
                continue
            index = channel["target"]["node"]
            if not 0 <= index < len(self.nodes):
                raise ValueError("glTF 动画轨道节点无效")
            node = self.nodes[index]
            sampler = animation["samplers"][channel["sampler"]]
            kind = sampler.get("interpolation", "LINEAR")
            keys = self._accessor(sampler["input"]).ravel()
            values = self._accessor(sampler["output"])
            width = 4 if path == "rotation" else 3
            if path == "weights":
                width = len(self.header["meshes"][node["mesh"]]["primitives"][0].get("targets", ()))
            if (kind not in {"LINEAR", "STEP", "CUBICSPLINE"} or not len(keys) or not width or
                    not np.isfinite(keys).all() or keys[0] < 0 or np.any(np.diff(keys) <= 0) or not np.isfinite(values).all()):
                raise ValueError("glTF 动画关键帧数据无效")
            values = values.reshape(len(keys), 3 if kind == "CUBICSPLINE" else 1, width)
            tracks.append((index, path, kind, keys, values))
        self.tracks[clip] = tracks
        return tracks

    def _pose(self, clip, offset_ms, cancelled):
        import numpy as np

        changes = {}
        for index, path, kind, keys, values in self._tracks(clip):
            changes.setdefault(index, {})[path] = _sample(keys, values, kind, path, offset_ms / 1000)
        world = [None] * len(self.nodes)
        for index in self.order:
            matrix = _transform(self.nodes[index], changes[index]) if index in changes else self.transforms[index]
            world[index] = world[self.parents[index]] @ matrix if index in self.parents else matrix
        skin_matrices = {index: np.array([world[joint] for joint in joints]) @ bases
                         for index, (joints, bases) in self.skins.items()}
        parts = []
        for index, mesh, skin in self.instances:
            base = self.header["meshes"][mesh]
            blend = changes.get(index, {}).get("weights", self.nodes[index].get("weights", base.get("weights", ())))
            mirrored = skin is None and np.linalg.det(world[index][:3, :3]) < 0
            for primitive in self.meshes[mesh]:
                if cancelled is not None:
                    cancelled()
                points = primitive.position
                for weight, delta in zip(blend, primitive.morph):
                    if weight and delta is not None:
                        points = points + weight * delta
                if skin is not None and primitive.weights is not None:
                    matrices = skin_matrices[skin]
                    if primitive.joints.max() >= len(matrices):
                        raise ValueError("glTF 顶点骨骼索引超出范围")
                    result = np.zeros((len(points), 3), dtype=float)
                    for joint, weight in zip(primitive.joints.T, primitive.weights.T):
                        if weight.any():
                            selected = matrices[joint]
                            changed = np.einsum("nij,nj->ni", selected[:, :3, :3], points) + selected[:, :3, 3]
                            result += changed * weight[:, None]
                    missing = ~primitive.weights.any(axis=1)
                    if missing.any():
                        result[missing] = _apply(points[missing], world[index])
                else:
                    result = _apply(points, world[index])
                if not np.isfinite(result).all():
                    raise ValueError("glTF 动画顶点坐标无效")
                faces = primitive.faces[:, ::-1] if mirrored else primitive.faces
                parts.append((result, faces, primitive.style, primitive.uv, primitive.colors))
        return parts

    def frame(self, clip, offset_ms, cancelled):
        import numpy as np

        try:
            duration = self.clips[clip]["duration_ms"]
            offset_ms = min(offset_ms, duration)
            requested = None
            if clip not in self.bounds:
                minima, maxima = [], []
                for moment in sorted({0, duration // 2, duration}):
                    parts = self._pose(clip, moment, cancelled)
                    if moment == offset_ms:
                        requested = parts
                    for position, *_ in parts:
                        minima.append(position.min(axis=0))
                        maxima.append(position.max(axis=0))
                self.bounds[clip] = (*np.min(minima, axis=0), *np.max(maxima, axis=0))
            return (requested if requested is not None else self._pose(clip, offset_ms, cancelled)), self.bounds[clip]
        except (IndexError, KeyError, TypeError, OverflowError) as error:
            raise ValueError("无法读取 glTF 动画姿态") from error
