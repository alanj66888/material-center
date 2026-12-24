import os
from threading import Event

import pytest
from PIL import Image

import server
import media_support
from design_previews import bind_project_previews
from desktop.native_source_watch import SourceMonitor
from media_support import MediaCancelled, MediaSupport


def test_fbx_dependencies_are_registered_on_preview_and_follow_texture_changes(tmp_path, monkeypatch):
    data = tmp_path / "索引"
    source = tmp_path / "素材库"
    source.mkdir()
    model = source / "模型.fbx"
    model.write_bytes(b"FBX")
    texture = source / "底色.png"
    texture.write_bytes(b"color-1")
    monkeypatch.setattr(server, "DATA", data)
    calls = []

    def texture_uris(payload, path, library, checkpoint):
        checkpoint()
        calls.append((payload, path, library))
        return ["%E5%BA%95%E8%89%B2.png"]

    monkeypatch.setattr(server, "external_fbx_textures", texture_uris)
    server.initialize()
    server.scan(source)

    def indexed():
        with server.db() as connection:
            row = dict(connection.execute("SELECT * FROM files WHERE ext='fbx'").fetchone())
            bind_project_previews(connection, [row])
        return row

    pending = indexed()
    assert pending["fbx_references_pending"] and not calls
    with pytest.raises(MediaCancelled):
        server.prepare_linked_poster(pending, lambda: True)
    prepared = server.prepare_linked_poster(pending)
    assert calls == [(b"FBX", str(model), str(source))]
    assert prepared["_fbx_source"] == b"FBX"
    previous = indexed()
    assert not previous["fbx_references_pending"]
    assert server.prepare_linked_poster(previous) is previous
    assert len(calls) == 1

    texture.write_bytes(b"color-2")
    timestamp = next(iter(previous["fbx_versions"].values()))[0] + 2
    os.utime(texture, (timestamp, timestamp))
    server.refresh_catalog_entries(source, [{"path": texture.name}])
    current = indexed()
    assert current["modified"] == previous["modified"]
    assert current["project_preview_revision"] != previous["project_preview_revision"]
    media = MediaSupport(data)
    assert media.poster_path(current) != media.poster_path(previous)
    assert media.poster_path(current, mesh_view=1) != media.poster_path(previous, mesh_view=1)


def test_source_monitor_detects_updates_to_linked_textures_outside_view(tmp_path):
    folder = tmp_path / "贴图"
    folder.mkdir()
    texture = folder / "底色.png"
    texture.write_bytes(b"blue")
    relative = texture.relative_to(tmp_path).as_posix()
    observed = texture.stat()
    versions = {relative: [observed.st_mtime, observed.st_size, ""]}
    monitor = SourceMonitor()
    cancelled = Event()
    assert monitor.probe_linked_textures(tmp_path, versions, cancelled) == {}
    texture.write_bytes(b"red")
    assert monitor.probe_linked_textures(tmp_path, versions, cancelled) == {relative: False}
    texture.rename(folder / "已改名.png")
    assert monitor.probe_linked_textures(tmp_path, versions, cancelled) == {relative: False}


def test_fbx_animation_reuses_scene_and_cached_poses_until_file_changes(tmp_path, monkeypatch):
    model = tmp_path / "动画.fbx"
    model.write_bytes(b"FBX")
    row = {"path": str(model), "ext": "fbx", "kind": "project", "modified": 1.0, "size": 3}
    opens, draws = [], []

    def open_scene(path, library, versions, checkpoint):
        checkpoint()
        scene = object()
        opens.append(scene)
        return scene

    def draw(scene, clip, offset, view, checkpoint):
        checkpoint()
        draws.append((scene, clip, offset, view))
        return Image.new("RGB", (32, 32), (offset % 256, 20, 40))

    monkeypatch.setattr(media_support, "FbxAnimation", open_scene)
    monkeypatch.setattr(media_support, "mesh_frame_image", draw)
    media = MediaSupport(tmp_path / "索引")
    first = media.mesh_frame(row, 0, 0, 0)
    other = media.mesh_frame(row, 0, 200, 0)
    assert first != other
    assert media.mesh_frame(row, 0, 200, 0) == other
    assert len(opens) == 1 and len(draws) == 2
    assert draws[0][0] is draws[1][0]
    updated = media.mesh_frame({**row, "modified": 2.0}, 0, 200, 0)
    assert updated != other and len(opens) == 2
