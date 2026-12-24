"""在 USD 的骨架空间求取蒙皮及混合形状，再由预览转换到世界空间。"""

from dataclasses import dataclass


@dataclass
class _Binding:
    skeleton: object
    skinning: object
    animation: object
    blend: object = None
    blend_indices: object = None
    blend_offsets: object = None


class UsdSkeletons:
    def __init__(self, prims, checkpoint):
        from pxr import Usd, UsdSkel

        self.cache = UsdSkel.Cache()
        self.bindings = {}
        self.animation_attributes = {}
        predicate = Usd.TraverseInstanceProxies()
        for prim in prims:
            if not prim.IsA(UsdSkel.Root):
                continue
            checkpoint()
            root = UsdSkel.Root(prim)
            self.cache.Populate(root, predicate)
            for group in self.cache.ComputeSkelBindings(root, predicate):
                checkpoint()
                skeleton = self.cache.GetSkelQuery(group.GetSkeleton())
                if not skeleton:
                    continue
                animation = skeleton.GetAnimQuery()
                for skin in group.GetSkinningTargets():
                    target = skin.GetPrim()
                    if not target or target.GetPath() in self.bindings:
                        continue
                    binding = _Binding(skeleton, skin, animation)
                    if animation and skin.HasBlendShapes():
                        binding.blend = UsdSkel.BlendShapeQuery(UsdSkel.BindingAPI(target))
                        binding.blend_indices = binding.blend.ComputeBlendShapePointIndices()
                        binding.blend_offsets = binding.blend.ComputeSubShapePointOffsets()
                    self.bindings[target.GetPath()] = binding
                    if not animation:
                        continue
                    anim_prim = animation.GetPrim()
                    names = []
                    if skin.HasJointInfluences() and animation.JointTransformsMightBeTimeVarying():
                        names.extend(("translations", "rotations", "scales"))
                    if binding.blend and animation.BlendShapeWeightsMightBeTimeVarying():
                        names.append("blendShapeWeights")
                    for name in names:
                        attribute = anim_prim.GetAttribute(name)
                        if attribute:
                            self.animation_attributes[attribute.GetPath()] = attribute

    def points(self, prim, source, time, joint_cache):
        from pxr import Vt

        binding = self.bindings.get(prim.GetPath())
        if binding is None:
            return source, prim
        points = Vt.Vec3fArray(source)
        if binding.blend:
            weights = binding.animation.ComputeBlendShapeWeights(time)
            if weights is not None and len(weights):
                mapper = binding.skinning.GetBlendShapeMapper()
                subshapes = binding.blend.ComputeSubShapeWeights(mapper.Remap(weights) if mapper else weights)
                if not binding.blend.ComputeDeformedPoints(
                    *subshapes, binding.blend_indices, binding.blend_offsets, points
                ):
                    raise ValueError("无法计算 USD 的混合形状")
        if not binding.skinning.HasJointInfluences():
            return points, prim
        skeleton = binding.skeleton.GetPrim()
        key = skeleton.GetPath()
        if key not in joint_cache:
            joint_cache[key] = binding.skeleton.ComputeSkinningTransforms(time)
        transforms = joint_cache[key]
        if transforms is None or not binding.skinning.ComputeSkinnedPoints(transforms, points, time):
            raise ValueError("无法计算 USD 的骨架姿态")
        return points, skeleton
