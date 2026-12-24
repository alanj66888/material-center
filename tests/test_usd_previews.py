import os

import numpy as np
from pxr import Gf, Sdf, Usd, UsdGeom, UsdSkel, UsdUtils, Vt
import pytest

from design_previews import bind_project_previews
from media_support import MediaSupport
from mesh_previews import load_mesh, mesh_image
import server
from usd_previews import UsdPreview


def _leaf(path, color=(1, 0, 0)):
    stage = Usd.Stage.CreateNew(str(path))
    mesh = UsdGeom.Mesh.Define(stage, "/Shape")
    stage.SetDefaultPrim(mesh.GetPrim())
    mesh.CreatePointsAttr([(0, 0, 0), (2, 0, 0), (2, 1, 0), (1, 1, 0), (1, 2, 0), (0, 2, 0)])
    mesh.CreateFaceVertexCountsAttr([6])
    mesh.CreateFaceVertexIndicesAttr([0, 1, 2, 3, 4, 5])
    mesh.CreateDisplayColorPrimvar().Set(Vt.Vec3fArray([Gf.Vec3f(*color)]))
    assert stage.GetRootLayer().Save()


def _linked(path, source):
    stage = Usd.Stage.CreateNew(str(path))
    parent = UsdGeom.Xform.Define(stage, "/Instance")
    parent.AddTranslateOp().Set(Gf.Vec3d(3, 4, 5))
    prim = stage.DefinePrim("/Instance/Model")
    prim.GetReferences().AddReference(source)
    prim.SetInstanceable(True)
    stage.SetDefaultPrim(parent.GetPrim())
    assert stage.GetRootLayer().Save()


def test_usd_index_updates_referenced_crate_and_keeps_offline_angle(tmp_path, monkeypatch):
    data = tmp_path / "索引"
    monkeypatch.setattr(server, "DATA", data)
    server.initialize()
    library = tmp_path / "素材库"
    library.mkdir()
    leaf, root = library / "零件.usdc", library / "场景.usda"
    _leaf(leaf)
    _linked(root, "./零件.usdc")
    server.scan(library)

    def indexed():
        with server.db() as connection:
            row = dict(connection.execute("SELECT * FROM files WHERE path=?", (str(root),)).fetchone())
            bind_project_previews(connection, [row])
            return row

    previous = indexed()
    assert previous["kind"] == "project" and set(previous["usd_versions"]) == {leaf.name}
    positions, triangles = load_mesh(root, "usda", library=library, versions=previous["usd_versions"])
    np.testing.assert_allclose(positions.min(axis=0), [3, 4, 5])
    flat = positions[triangles]
    np.testing.assert_allclose(np.linalg.norm(np.cross(flat[:, 1] - flat[:, 0], flat[:, 2] - flat[:, 0]), axis=1).sum(), 6)
    media = MediaSupport(data)
    first = media.poster(previous, mesh_view=1)
    assert media.cached_metadata(previous)["mesh_triangles"] == 4

    updated = Usd.Stage.Open(str(leaf))
    UsdGeom.Mesh(updated.GetPrimAtPath("/Shape")).GetDisplayColorPrimvar().Set(Vt.Vec3fArray([Gf.Vec3f(0, 0, 1)]))
    assert updated.GetRootLayer().Save()
    del updated
    changed = leaf.stat().st_mtime + 2
    os.utime(leaf, (changed, changed))
    server.refresh_catalog_entries(library, [{"path": leaf.name}])
    current = indexed()
    second = media.poster(current, mesh_view=1)
    assert first != second and first.read_bytes() != second.read_bytes()
    assert current["project_preview_revision"] != previous["project_preview_revision"]
    library.rename(tmp_path / "断开共享")
    assert media.poster(current, mesh_view=1) == second


def test_usdz_composes_package_relative_layers_with_unicode_name(tmp_path):
    leaf, root = tmp_path / "零件.usdc", tmp_path / "场景.usda"
    _leaf(leaf)
    _linked(root, "./零件.usdc")
    package = tmp_path / "模型.usdz"
    assert UsdUtils.CreateNewUsdzPackage(Sdf.AssetPath(str(root)), str(package))
    with mesh_image(package, "usdz", 256)[0] as rendered:
        rgb = np.asarray(rendered, dtype=int)
        assert np.any((rgb[:, :, 0] - rgb[:, :, 1]) > 100)
    retained = UsdPreview(package, max_triangles=100, max_vertices=100, retain=True)
    moved = tmp_path / "已改名.usdz"
    package.rename(moved)
    assert retained.preview(False, None)[1]["mesh_triangles"] == 4


def test_usd_does_not_compose_layer_outside_library(tmp_path):
    library = tmp_path / "素材库"
    library.mkdir()
    outside, root = tmp_path / "外部.usda", library / "场景.usda"
    _leaf(outside)
    _linked(root, "../外部.usda")
    with pytest.raises(ValueError, match="引用超出素材库"):
        load_mesh(root, "usda", library=library)


def _triangle_mesh(stage, path):
    mesh = UsdGeom.Mesh.Define(stage, path)
    mesh.CreatePointsAttr([(0, 0, 0), (1, 0, 0), (0, 1, 0)])
    mesh.CreateFaceVertexCountsAttr([3])
    mesh.CreateFaceVertexIndicesAttr([0, 1, 2])
    return mesh


def test_usd_animation_applies_blends_before_skinning_and_uses_fixed_bounds(tmp_path):
    file = tmp_path / "骨骼.usda"
    stage = Usd.Stage.CreateNew(str(file))
    stage.SetStartTimeCode(10)
    stage.SetEndTimeCode(30)
    stage.SetTimeCodesPerSecond(20)
    rig = UsdSkel.Root.Define(stage, "/Rig")
    UsdGeom.Xformable(rig).AddTranslateOp().Set(Gf.Vec3d(3, 4, 5))
    skeleton = UsdSkel.Skeleton.Define(stage, "/Rig/Bones")
    skeleton.CreateJointsAttr(["body"])
    skeleton.CreateRestTransformsAttr([Gf.Matrix4d(1)])
    skeleton.CreateBindTransformsAttr([Gf.Matrix4d(1)])
    clip = UsdSkel.Animation.Define(stage, "/Rig/Motion")
    clip.CreateJointsAttr(["body"])
    clip.CreateRotationsAttr([Gf.Quatf(1)])
    clip.CreateScalesAttr([Gf.Vec3h(1)])
    clip.CreateTranslationsAttr().Set([(0, 0, 0)], 10)
    clip.GetTranslationsAttr().Set([(2, 0, 0)], 30)
    clip.CreateBlendShapesAttr(["grow"])
    clip.CreateBlendShapeWeightsAttr().Set([0], 10)
    clip.GetBlendShapeWeightsAttr().Set([1], 30)
    UsdSkel.BindingAPI.Apply(skeleton.GetPrim()).CreateAnimationSourceRel().SetTargets([clip.GetPath()])

    mesh = _triangle_mesh(stage, "/Rig/Surface")
    binding = UsdSkel.BindingAPI.Apply(mesh.GetPrim())
    binding.CreateSkeletonRel().SetTargets([skeleton.GetPath()])
    binding.CreateJointIndicesPrimvar(True, 1).Set([0])
    binding.CreateJointWeightsPrimvar(True, 1).Set([1.0])
    binding.CreateBlendShapesAttr(["grow"])
    blend = UsdSkel.BlendShape.Define(stage, "/Rig/Grow")
    blend.CreatePointIndicesAttr([2])
    blend.CreateOffsetsAttr([(0, 3, 0)])
    binding.CreateBlendShapeTargetsRel().SetTargets([blend.GetPath()])
    assert stage.GetRootLayer().Save()

    scene = UsdPreview(file, max_triangles=100, max_vertices=100)
    _, metadata = scene.preview(False, None)
    assert metadata["mesh_clips"][0]["duration_ms"] == 1000
    first, bounds = scene.frame(0, 0, None)
    last, end_bounds = scene.frame(0, 1000, None)
    np.testing.assert_allclose(first[0][0], [[3, 4, 5], [4, 4, 5], [3, 5, 5]])
    np.testing.assert_allclose(last[0][0], [[5, 4, 5], [6, 4, 5], [5, 8, 5]])
    np.testing.assert_allclose(bounds, end_bounds)
    assert first[0][1] is last[0][1]


def test_usd_discovers_transform_and_point_samples_without_stage_time_range(tmp_path):
    file = tmp_path / "keyframes.usda"
    stage = Usd.Stage.CreateNew(str(file))
    stage.SetTimeCodesPerSecond(30)
    parent = UsdGeom.Xform.Define(stage, "/Group")
    offset = parent.AddTranslateOp()
    offset.Set(Gf.Vec3d(0), 7)
    offset.Set(Gf.Vec3d(3, 0, 0), 17)
    mesh = _triangle_mesh(stage, "/Group/Surface")
    mesh.GetPointsAttr().Set([(0, 0, 0), (1, 0, 0), (0, 1, 0)], 7)
    mesh.GetPointsAttr().Set([(0, 0, 0), (1, 0, 0), (0, 4, 0)], 17)
    assert stage.GetRootLayer().Save()

    scene = UsdPreview(file, max_triangles=100, max_vertices=100)
    assert (scene.start, scene.end, scene.duration_ms) == (7, 17, 333)
    midpoint, _ = scene.frame(0, 100, None)
    np.testing.assert_allclose(midpoint[0][0], [[0.9, 0, 0], [1.9, 0, 0], [0.9, 1.9, 0]])
    ending, _ = scene.frame(0, 333, None)
    np.testing.assert_allclose(ending[0][0], [[3, 0, 0], [4, 0, 0], [3, 4, 0]])
