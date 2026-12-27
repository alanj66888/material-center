import numpy as np
import pytest

from glb_materials import BaseColor
import mesh_raster


def test_native_raster_matches_texture_mask_vertex_color_and_depth(monkeypatch):
    native = mesh_raster.raster_kernel()
    if native is None:
        pytest.skip("当前环境没有本机网格光栅化库")
    back = np.array([[-0.93, -0.85, 0.0], [0.85, -0.85, 0.0],
                     [0.85, 0.87, 0.0], [-0.93, 0.87, 0.0]])
    front = back + [0.09, 0.12, 1.0]
    indices = np.array([[0, 1, 2], [0, 2, 3]])
    texture = np.array([[[220, 20, 35, 255], [45, 22, 170, 0]],
                        [[55, 190, 120, 255], [220, 180, 42, 178]]], dtype=np.uint8)
    uv = np.array([[-0.5, -0.15], [1.6, -0.1], [1.1, 1.5], [-0.6, 2.05]])
    colors = np.array([[1, 0.4, 0.5, 0.9], [0.7, 0.9, 1, 1],
                       [0.4, 0.9, 0.5, 1], [1, 0.5, 0.8, 0.7]])
    style = BaseColor(texture=texture, wrap=(10497, 33648), offset=(0.15, 0.10),
                      scale=(0.91, 1.12), rotation=0.35, cutoff=0.5)
    parts = [(back, indices, BaseColor(factor=(0.6, 0.25, 0.10, 1)), None, None),
             (front, indices, style, uv, colors),
             (front + [0.1, 0, -1.1], indices, BaseColor(factor=(0.08, 0.7, 0.11, 1)), None, None)]

    monkeypatch.setattr(mesh_raster, "raster_kernel", lambda: None)
    with mesh_raster.render_materials(parts, 96, 44) as original:
        expected = np.array(original)
    monkeypatch.setattr(mesh_raster, "raster_kernel", lambda: native)
    with mesh_raster.render_materials(parts, 96, 44) as accelerated:
        actual = np.array(accelerated)
    assert np.unique(actual.reshape(-1, 3), axis=0).shape[0] > 16
    assert np.array_equal(actual, expected)
