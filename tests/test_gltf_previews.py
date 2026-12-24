import base64
import ctypes
import io
import json
import os
import struct

from PIL import Image
import pytest

import server
import ktx2_textures
from design_previews import bind_project_previews
from gltf_animation import _sample
from glb_materials import image_from_view, prepare_styles
from gltf_resources import GltfResources
from media_support import MediaSupport
from mesh_previews import mesh_details, mesh_image


def _triangle():
    vertices = (-1, -1, 0, 1, -1, 0, 0, 1, 0)
    return {
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}], "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 1}}]}],
        "bufferViews": [{"buffer": 0, "byteLength": 36}, {"buffer": 0, "byteOffset": 36, "byteLength": 24}],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5126, "count": 3, "type": "VEC2"},
        ],
    }, struct.pack("<15f", *vertices, 0, 0, 1, 0, .5, 1)


def test_gltf_scan_tracks_percent_encoded_external_textures_and_offline_versions(tmp_path, monkeypatch):
    data = tmp_path / "索引"
    monkeypatch.setattr(server, "DATA", data)
    server.initialize()
    source = tmp_path / "素材库"
    models, assets = source / "模型", source / "外部资源"
    models.mkdir(parents=True)
    assets.mkdir()
    file = models / "样片.gltf"
    image_path = assets / "底色 1.png"
    with Image.new("RGB", (8, 8), (255, 25, 12)) as image:
        image.save(image_path)
    document, buffer = _triangle()
    buffer_uri = "../外部资源/网格.bin"
    image_uri = "../外部资源/底色%201.png"
    (assets / "网格.bin").write_bytes(buffer)
    document.update(
        buffers=[{"uri": buffer_uri, "byteLength": len(buffer)}], images=[{"uri": image_uri}],
        textures=[{"source": 0}],
        materials=[{"doubleSided": True, "pbrMetallicRoughness": {"baseColorTexture": {"index": 0},
                                                               "baseColorFactor": [1, 1, 1, 1]},
                    "extensions": {"KHR_materials_unlit": {}}}],
    )
    document["meshes"][0]["primitives"][0]["material"] = 0
    file.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    def indexed():
        with server.db() as connection:
            row = dict(connection.execute("SELECT * FROM files WHERE ext='gltf' AND missing=0").fetchone())
            bind_project_previews(connection, [row])
        return row

    server.scan(source)
    media = MediaSupport(data)
    previous = indexed()
    assert set(previous["gltf_versions"]) == {buffer_uri, image_uri}
    first = media.poster(previous, grid=True)
    with Image.open(first) as image:
        first_color = image.getpixel((256, 256))
        assert first_color[0] > 200 and first_color[2] < 55
    first_angle = media.poster(previous, mesh_view=1)
    assert media.cached_metadata(previous)["mesh_triangles"] == 1

    with Image.new("RGB", (8, 8), (14, 50, 255)) as image:
        image.save(image_path)
    timestamp = previous["gltf_versions"][image_uri][0] + 2
    os.utime(image_path, (timestamp, timestamp))
    server.refresh_catalog_entries(source, [{"path": "外部资源/底色 1.png"}])
    current = indexed()
    assert current["modified"] == previous["modified"]
    assert current["project_preview_revision"] != previous["project_preview_revision"]
    second = media.poster(current, grid=True)
    assert first != second
    with Image.open(second) as image:
        second_color = image.getpixel((256, 256))
        assert second_color[2] > 200 and second_color[0] < 60

    second_angle = media.poster(current, mesh_view=1)
    parked = source.with_suffix(".offline")
    source.rename(parked)
    assert second_angle == media.poster(current, mesh_view=1)
    assert second_angle != first_angle


def test_gltf_sparse_embedded_geometry_keeps_the_original_vertices(tmp_path):
    document, buffer = _triangle()
    resource = bytes((0, 1, 2, 0)) + buffer[:36]
    document["buffers"] = [{"byteLength": len(resource), "uri": "data:application/octet-stream;base64," +
                            base64.b64encode(resource).decode()}]
    document["bufferViews"] = [{"buffer": 0, "byteLength": 3}, {"buffer": 0, "byteOffset": 4, "byteLength": 36}]
    document["accessors"] = [{"componentType": 5126, "count": 3, "type": "VEC3",
                              "sparse": {"count": 3, "indices": {"bufferView": 0, "componentType": 5121},
                                         "values": {"bufferView": 1}}}]
    del document["meshes"][0]["primitives"][0]["attributes"]["TEXCOORD_0"]
    path = tmp_path / "稀疏.gltf"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert mesh_details(path, "gltf") == {"mesh_vertices": 3, "mesh_triangles": 1, "mesh_clips": []}
    image, _ = mesh_image(path, "gltf", 72)
    with image:
        assert image.getpixel((36, 36)) != image.getpixel((0, 0))


def test_gltf_external_paths_stay_inside_the_connected_library(tmp_path):
    source = tmp_path / "库"
    source.mkdir()
    (tmp_path / "图.png").write_bytes(b"outside")
    resources = GltfResources(source / "设计.gltf", source, {}, None)
    for uri in ("../图.png", "%2e%2e/图.png", "https://example.org/a.png", "C%3A/image.png", "%5c%5cserver/file.png"):
        with pytest.raises(ValueError):
            resources.read(uri, 64)


@pytest.mark.parametrize("extension", ["gltf", "glb"])
def test_draco_mesh_decodes_geometry_and_reports_invalid_payload(tmp_path, extension):
    import DracoPy
    import numpy as np

    document, buffer = _triangle()
    points = np.frombuffer(buffer[:36], dtype="<f4").reshape(3, 3).astype(float)
    payload = DracoPy.encode(points, np.array([[0, 1, 2]], dtype=np.uint32))
    position = DracoPy.decode(payload).get_attribute_by_type(0)
    compression = "KHR_draco_mesh_compression"
    document.update(extensionsUsed=[compression], extensionsRequired=[compression])
    document["accessors"] = [{"componentType": 5126, "count": 3, "type": "VEC3",
                              "min": [-1, -1, 0], "max": [1, 1, 0]},
                             {"componentType": 5123, "count": 3, "type": "SCALAR"}]
    document["meshes"][0]["primitives"][0] = {
        "attributes": {"POSITION": 0}, "indices": 1,
        "extensions": {compression: {"bufferView": 0, "attributes": {"POSITION": position["unique_id"]}}},
    }
    path = tmp_path / f"压缩三角.{extension}"

    def write(data):
        document["bufferViews"] = [{"buffer": 0, "byteLength": len(data)}]
        document["buffers"] = [{"byteLength": len(data)}]
        if extension == "gltf":
            document["buffers"][0]["uri"] = "模型.bin"
            path.with_name("模型.bin").write_bytes(data)
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        else:
            header = json.dumps(document).encode("utf-8")
            header += b" " * (-len(header) % 4)
            data += b"\x00" * (-len(data) % 4)
            path.write_bytes(struct.pack("<4sIII4s", b"glTF", 2, 28 + len(header) + len(data), len(header), b"JSON")
                             + header + struct.pack("<I4s", len(data), b"BIN\x00") + data)

    write(payload)
    image, details = mesh_image(path, extension, 72)
    with image:
        assert image.getpixel((36, 36)) != image.getpixel((0, 0))
    assert details == {"mesh_vertices": 3, "mesh_triangles": 1, "mesh_clips": []}
    write(b"not draco")
    with pytest.raises(ValueError, match="无法解码 Draco"):
        mesh_details(path, extension)


def test_basisu_texture_selects_mip_preserves_alpha_and_uses_fallback(monkeypatch):
    calls = []

    def decode(data, length, output, pixels, level):
        calls.append((pixels, level))
        for index in range(pixels):
            ctypes.memmove(ctypes.addressof(output) + index * 4, bytes((128, 64, 20, 17)), 4)
        return 1

    monkeypatch.setattr(ktx2_textures, "_decoder", lambda: decode)
    identifier = ktx2_textures.KTX2_IDENTIFIER
    header = identifier + struct.pack("<9I", 0, 1, 2048, 4, 0, 0, 1, 2, 2) + bytes(32)
    data = header + struct.pack("<6Q", 129, 1, 8192, 128, 1, 4096) + b"AB"
    png = io.BytesIO()
    with Image.new("RGB", (1, 1), (10, 20, 30)) as fallback:
        fallback.save(png, format="PNG")

    def style(compressed):
        document, _ = _triangle()
        document["bufferViews"] = [{"buffer": 0, "byteLength": len(compressed)}]
        document["textures"] = [{"source": 1, "extensions": {"KHR_texture_basisu": {"source": 0}}}]
        document["materials"] = [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}]
        document["images"] = [{"mimeType": "image/ktx2", "bufferView": 0}, {"mimeType": "image/png"}]

        def read_image(index):
            return png.getvalue() if index == 1 else image_from_view(document, [compressed], document["images"][0])

        return prepare_styles(document, read_image)[0].texture

    assert tuple(style(data)[0, 0]) == (128, 64, 20, 17)
    assert calls == [(2048, 1)]
    assert tuple(style(data[:104])[0, 0]) == (10, 20, 30, 255)
    assert calls == [(2048, 1)]


def test_gltf_pose_sampling_preserves_steps_quaternion_shortest_arc_and_cubic_tangents():
    import numpy as np

    keys = np.array([0, 2], dtype=np.float32)
    translations = np.array([[[0, 0, 0]], [[0, 4, 0]]], dtype=float)
    assert np.array_equal(_sample(keys, translations, "STEP", "translation", 1.5), [0, 0, 0])
    assert np.array_equal(_sample(keys, translations, "STEP", "translation", 2), [0, 4, 0])
    rotations = np.array([[[0, 0, 0, 1]], [[0, 0, -0.5, -np.sqrt(3) / 2]]])
    halfway = _sample(keys, rotations, "LINEAR", "rotation", 1)
    assert np.allclose(halfway, [0, 0, np.sin(np.pi / 12), np.cos(np.pi / 12)])
    cubic = np.array([[[0], [0], [2]], [[0], [4], [0]]], dtype=float)
    assert np.allclose(_sample(keys, cubic, "CUBICSPLINE", "weights", 1), [2.5])
