import os
import tempfile
from pathlib import Path
from queue import Empty, Queue
from types import SimpleNamespace

from PIL import Image, ImageDraw
import pytest

import server
from desktop.native_backend import LocalService, ServiceError
from desktop.native_grid_cache import GridCacheBuilder
from desktop.winui_service import Bridge
from catalog_index import CatalogReader
from media_colors import poster_colors, save_colors


def test_catalog_sends_the_directory_tree_only_when_its_contents_change(tmp_path):
    source = tmp_path / "素材库"
    folder = source / "场景"
    folder.mkdir(parents=True)
    (folder / "样片.txt").write_text("素材", encoding="utf-8")
    bridge = Bridge(tmp_path / "索引", workspace_name="swiftui")
    try:
        bridge.dispatch("grid-cache-config", {"enabled": False})
        backend = bridge.service.backend
        backend.scan(source)
        summary = bridge.dispatch("catalog", {"include_directories": False})
        assert summary["total"] == 1 and "directories" not in summary
        assert bridge.ordered_directories is None
        initial = bridge.dispatch("catalog", {})
        revision = initial["directory_revision"]
        query = {"known_directory_revision": revision}
        root = initial["roots"][0]["id"]
        row = bridge.dispatch("items", {"root": str(root), "recursive": "1"})["files"][0]

        bridge.dispatch("action", {"action": "tags", "ids": [row["id"]], "tags": ["已整理"]})
        metadata = bridge.dispatch("catalog", query)
        assert metadata["directory_revision"] == revision
        assert metadata["browse_revisions"]["items"] != initial["browse_revisions"]["items"]
        assert {"tag": "已整理", "count": 1} in metadata["tags"]
        assert "directories" not in metadata

        (folder / "另一条.txt").write_text("素材", encoding="utf-8")
        backend.scan(source)
        modified = bridge.dispatch("catalog", query)
        assert modified["directory_revision"] > revision
        assert next(item for item in modified["directories"] if item["folder"] == "场景")["count"] == 2
        assert "directories" not in bridge.dispatch("catalog", {"include_directories": False})
    finally:
        bridge.close()


def test_grid_builder_prewarms_engineering_movie_without_clicking_it(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DATA", tmp_path / "index")
    server.initialize()
    source = tmp_path / "工程"
    source.mkdir()
    (source / "成片.aep").write_bytes(b"project")
    (source / "成片.aep.preview.MOV").write_bytes(b"movie")
    server.scan(source)

    service = LocalService.__new__(LocalService)
    service.backend = server
    service.media = server.MediaSupport(server.DATA)
    service.gallery_client = "design-motion-preview"
    builder = GridCacheBuilder(service)
    with server.db() as connection:
        root = connection.execute("SELECT id FROM roots WHERE path=?", (str(source),)).fetchone()[0]
    builder.observe([{"id": root, "available": True}], "motion")
    warmed = {}

    def thumbnail(row, **options):
        target = service.media.poster_path(row, grid=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (16, 12), "purple").save(target)
        warmed[Path(row["path"]).name] = (target, row.get("project_preview_video"))
        return target

    service.thumbnail = thumbnail
    builder.build((root,))
    assert builder.state["ready"] == builder.state["total"] == 2
    target, companion = warmed["成片.aep"]
    assert Path(companion["path"]).suffix == ".MOV"
    assert target.is_file()


def test_background_cache_can_pause_and_resume_without_a_catalog_change():
    demand = []
    service = SimpleNamespace(
        gallery_client="test",
        backend=SimpleNamespace(PREVIEWS=SimpleNamespace(focus=lambda _, assets: demand.append(assets))),
    )
    builder = GridCacheBuilder(service)
    sweeps = Queue()
    builder.build = sweeps.put
    roots = [{"id": 1, "available": True}]
    try:
        builder.observe(roots, "unchanged")
        builder.set_enabled(False)
        builder.request(7)
        assert builder.observe(roots, "unchanged") == {"phase": "disabled"}
        assert demand[-1] == () and (7,) not in demand
        with pytest.raises(Empty):
            sweeps.get(timeout=0.1)
        builder.set_enabled(True)
        assert sweeps.get(timeout=2) == (1,)
        builder.set_enabled(False)
        builder.set_enabled(True)
        assert sweeps.get(timeout=2) == (1,)
    finally:
        builder.close()
        if builder.thread:
            builder.thread.join(timeout=2)


def test_current_folder_warms_first_and_a_new_folder_can_take_precedence():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        database = root / "index"
        source = root / "library"
        paths = [
            source / "其他项目" / "先入库.jpg",
            source / "后打开" / "直接素材.jpg",
            source / "后打开" / "分支" / "后代素材.jpg",
            source / "后打开归档" / "归档素材.jpg",
            source / "先打开" / "当前素材.jpg",
            source / "先打开" / "仍未处理.jpg",
        ]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (32, 24), "green").save(path)
        previous = server.DATA
        try:
            server.DATA = database
            server.initialize()
            with server.db() as connection:
                connection.execute("INSERT INTO roots(id,path) VALUES(1,?)", (str(source),))
                connection.executemany(
                    """INSERT INTO files(id,root,path,name,folder,ext,kind,size,modified)
                       VALUES(?,1,?,?,?,'jpg','image',?,?)""",
                    (
                        (identifier, str(path), path.name, path.parent.relative_to(source).as_posix(),
                         path.stat().st_size, float(100 - identifier))
                        for identifier, path in enumerate(paths, 1)
                    ),
                )
        finally:
            server.DATA = previous

        service = LocalService.__new__(LocalService)
        service.backend = SimpleNamespace(
            DATA=database,
            db=lambda: server.db(database),
            cache_maintenance=server.cache_maintenance,
            PREVIEWS=SimpleNamespace(focus=lambda *_: None),
        )
        service.media = server.MediaSupport(database)
        service.gallery_client = "test"
        builder = GridCacheBuilder(service)
        builder.observe([{"id": 1, "available": True}], "test")
        builder.prefer(1, "先打开")
        order = []

        def shade(row, **options):
            order.append(row["id"])
            if len(order) == 1:
                builder.prefer(1, "后打开")
                raise ServiceError("旧目录缩略图已取消", 429)
            return service.media.poster(row, grid=True)

        service.thumbnail = shade
        builder.build((1,))
        assert order == [5, 2, 3, 1, 4, 5, 6]
        assert builder.state["failed"] == 0
        assert builder.state["phase"] == "complete"
        assert builder.state["ready"] == builder.state["total"] == len(paths)
        with service.backend.db() as connection:
            row = connection.execute("SELECT * FROM files WHERE id=3").fetchone()
            assert connection.execute(
                "SELECT COUNT(*) FROM file_colors WHERE family='green'"
            ).fetchone()[0] == len(paths)
            assert connection.execute(
                "SELECT COUNT(*) FROM file_dimensions WHERE shape='landscape' AND width=32 AND height=24"
            ).fetchone()[0] == len(paths)
        cover = service.cached_folder_covers([{"source": str(source), "folder": "后打开/分支"}])
        assert cover == [str(service.media.poster_path(row, grid=True))]
        assert service.cached_folder_covers([{"source": str(source), "folder": "后打"}]) == [None]


def test_legacy_preview_uses_original_dimensions_and_invalidates_on_change(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DATA", tmp_path / "index")
    server.initialize()
    source = tmp_path / "尺寸测试"
    source.mkdir()
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (900, 600), "red").save(source / "相机转向.jpg", exif=exif)
    Image.new("RGB", (512, 512), "blue").save(source / "方形.jpg")
    server.scan(source)
    with server.db() as connection:
        rows = connection.execute("SELECT * FROM files").fetchall()
    service = LocalService.__new__(LocalService)
    service.backend = server
    service.media = server.MediaSupport(server.DATA)
    service.gallery_client = "test-dimensions"
    builder = GridCacheBuilder(service)
    roots = (rows[0]["root"],)
    builder.observe([{"id": roots[0], "available": True}], "legacy")
    for row in rows:
        thumbnail = service.media.poster_path(row, grid=True)
        thumbnail.parent.mkdir(parents=True)
        Image.new("RGB", (48, 48), "red").save(thumbnail)
    reader = CatalogReader()
    try:
        def names(**fields):
            query = {"root": [str(roots[0])], **{name: [value] for name, value in fields.items()}}
            return [row["name"] for row in reader.items(server.DATA, query)["files"]]

        builder.build(roots)
        assert names(shape="portrait") == []
        builder.backfill_dimensions(roots)
        assert names(shape="portrait", min_width="600", max_height="900", colors="red") == ["相机转向.jpg"]
        assert names(shape="square", min_height="512", max_width="512") == ["方形.jpg"]
        assert names(max_width="599", shape="portrait") == []
        with pytest.raises(ValueError, match="最小值"):
            names(min_height="900", max_height="899")
        with server.db() as connection:
            connection.execute("UPDATE files SET modified=modified+1 WHERE name='相机转向.jpg'")
        assert names(shape="portrait") == []
        assert names(shape="square") == ["方形.jpg"]
    finally:
        builder.close()
        reader.connection.close()


def test_color_filters_use_multiple_families_and_follow_the_media_version(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DATA", tmp_path / "index")
    server.initialize()
    source = tmp_path / "颜色测试库"
    source.mkdir()
    image = Image.new("RGB", (160, 100), "#e43a3a")
    ImageDraw.Draw(image).rectangle((104, 0, 159, 99), fill="#245ac1")
    image.save(source / "交付红蓝.png")
    Image.new("RGB", (100, 100), "#999999").save(source / "参考灰.png")
    server.scan(source)
    with server.db() as connection:
        rows = {row["name"]: row for row in connection.execute("SELECT * FROM files")}
        mixed, neutral = rows["交付红蓝.png"], rows["参考灰.png"]
        colors = poster_colors(source / mixed["name"])
        assert set(colors) == {"red", "blue"}
        save_colors(connection, [(mixed, colors), (neutral, poster_colors(source / neutral["name"]))])

    reader = CatalogReader()
    try:
        def matching(colors, **fields):
            result = reader.items(server.DATA, {"colors": [colors], **fields})
            return [row["name"] for row in result["files"]]

        assert matching("red") == ["交付红蓝.png"]
        assert matching("blue", search=["交付"]) == ["交付红蓝.png"]
        assert matching("red,blue") == ["交付红蓝.png"]
        assert set(matching("red,gray")) == {"交付红蓝.png", "参考灰.png"}
        assert matching("blue", available_roots=[""]) == []
        assert matching("blue", extensions=["jpg"]) == []
        with pytest.raises(ValueError, match="色系"):
            matching("unknown")

        with server.db() as connection:
            connection.execute("UPDATE files SET size=size+1 WHERE id=?", (mixed["id"],))
            save_colors(connection, [(mixed, colors)])
        assert matching("red") == []
        assert matching("gray") == ["参考灰.png"]

        with server.db() as connection:
            connection.executemany(
                "INSERT INTO files(root,path,name,folder,kind,ext,size,modified) VALUES(?,?,?,?,?,?,?,?)",
                ((mixed["root"], str(source / f"样片{index}.png"), f"样片{index}.png", ".", "image", "png", 1, index)
                 for index in range(4200)),
            )
            for family in ("blue", "red"):
                connection.execute("INSERT INTO file_colors SELECT id,? FROM files WHERE name LIKE '样片%'", (family,))
        assert matching("red,blue", sort=["modified"], limit=["2"]) == ["样片4199.png", "样片4198.png"]
        assert matching("red,blue", sort=["modified"], offset=["4198"], limit=["2"]) == ["样片1.png", "样片0.png"]
    finally:
        reader.connection.close()



def test_combined_page_looks_up_only_viewport_posters_using_the_index_version(tmp_path):
    service = LocalService.__new__(LocalService)
    service.backend = server
    service.media = server.MediaSupport(tmp_path / "index")
    bridge = Bridge.__new__(Bridge)
    bridge.service = service
    rows = [
        {"id": index + 1, "kind": "image", "path": str(tmp_path / "断线目录" / f"{index}.jpg"),
         "size": 50, "modified": 10.0}
        for index in range(160)
    ]
    current, stale = rows[19], {**rows[20], "modified": 9.0}
    for row in (current, stale):
        target = service.media.poster_path(row, grid=True)
        target.parent.mkdir(parents=True)
        Image.new("RGB", (32, 24), "green").save(target)
    looked_up = []
    locate = service.cached_poster_path

    def measured(row):
        looked_up.append(row["id"])
        return locate(row)

    service.cached_poster_path = measured
    page = {"offset": 320, "files": rows}
    bridge.include_page_posters(page, 339)
    assert looked_up == list(range(20, 60))
    assert rows[19]["cached_poster"] == str(service.media.poster_path(current, grid=True))
    assert rows[20]["cached_poster"] is None
    assert "cached_poster" not in rows[18] and "cached_poster" not in rows[59]



def test_renamed_legacy_preview_survives_rescan_and_reuse_of_old_name(tmp_path, monkeypatch):
    root = tmp_path / "library"
    root.mkdir()
    original = root / "镜头.bmp"
    Image.new("RGB", (32, 24), "red").save(original)
    monkeypatch.setattr(server, "DATA", tmp_path / "index")
    server.initialize()
    server.scan(root)
    with server.db() as connection:
        # 模拟早期安装版本已生成的路径缓存。
        connection.execute("UPDATE files SET preview_identity=NULL")
        old = dict(connection.execute("SELECT * FROM files").fetchone())
    media = server.MediaSupport(server.DATA)
    thumbnail = media.poster(old, grid=True)
    status = original.stat()

    renamed = root / "成片.bmp"
    original.rename(renamed)
    server.refresh_catalog_entries(
        root, [{"path": original.name}, {"path": renamed.name}],
        [{"old": original.name, "new": renamed.name}],
    )
    Image.new("RGB", (32, 24), "blue").save(original)
    os.utime(original, ns=(status.st_atime_ns, status.st_mtime_ns))
    server.scan(root)
    with server.db() as connection:
        by_name = {row["name"]: dict(row) for row in connection.execute("SELECT * FROM files WHERE missing=0")}
    assert by_name[renamed.name]["id"] == old["id"]
    assert media.poster_path(by_name[renamed.name], grid=True) == thumbnail
    updated = by_name[original.name]
    assert (updated["size"], updated["modified"]) == (old["size"], old["modified"])
    assert media.poster_path(updated, grid=True) != thumbnail
    with Image.open(media.poster(updated, grid=True)) as picture:
        assert picture.getpixel((0, 0))[2] > 200
    with Image.open(thumbnail) as picture:
        assert picture.getpixel((0, 0))[0] > 200


def test_same_path_replacement_with_same_mtime_gets_a_fresh_cache(tmp_path, monkeypatch):
    root = tmp_path / "library"
    root.mkdir()
    original = root / "样本.bmp"
    Image.new("RGB", (32, 24), "red").save(original)
    monkeypatch.setattr(server, "DATA", tmp_path / "index")
    server.initialize()
    server.scan(root)
    with server.db() as connection:
        previous = dict(connection.execute("SELECT * FROM files").fetchone())
    if not previous["source_identity"]:
        pytest.skip("测试卷未提供文件编号和创建时间")
    media = server.MediaSupport(server.DATA)
    old_poster = media.poster(previous, grid=True)
    replacement = root / ".替换.bmp"
    Image.new("RGB", (32, 24), "blue").save(replacement)
    modified = original.stat()
    os.utime(replacement, ns=(modified.st_atime_ns, modified.st_mtime_ns))
    os.replace(replacement, original)
    server.scan(root)
    with server.db() as connection:
        updated = dict(connection.execute("SELECT * FROM files WHERE missing=0").fetchone())
    assert updated["id"] == previous["id"]
    assert updated["source_identity"] != previous["source_identity"]
    assert updated["modified"] == previous["modified"]
    assert media.poster_path(updated, grid=True) != old_poster
    with pytest.raises(ValueError, match="原素材已变化"):
        media.poster(previous)
    assert not media.poster_path(previous).exists()
