import io
import json
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image
import pytest

from desktop.winui_service import Bridge
from media_support import MediaSupport


def test_xd_manifest_is_independent_of_graphics_and_selected_board_is_cached(tmp_path):
    file = tmp_path / "产品.xd"
    board_id = "fc0e2f3c-c53d-4c25-bb2b-1db5edf6907e"
    board_path = "artboard-" + board_id
    member = f"artwork/{board_path}/graphics/graphicContent.agc"
    manifest = {"children": [{"path": "artwork", "children": [{
        "path": board_path, "name": "产品", "uxdesign#bounds": {"width": 48, "height": 24, "x": 100, "y": -50},
    }]}]}
    rectangle = {"type": "shape", "shape": {"type": "rect", "width": 24, "height": 16},
                 "style": {"fill": {"type": "pattern", "pattern": {"meta": {"ux": {"uid": "bitmap", "scaleBehavior": "cover"}}}}}}
    resource = {"type": "group", "id": "template", "group": {"children": [rectangle]}}
    reference = {"type": "syncRef", "syncSourceGuid": "template", "transform": {"tx": 112, "ty": -46}}
    graphics = {"children": [{"type": "artboard", "id": board_id, "artboard": {"children": [reference]}}],
                "resources": {"href": "/resources/graphics/graphicContent.agc"}}
    with ZipFile(file, "w") as archive:
        archive.writestr("manifest", json.dumps(manifest))
        archive.writestr(member, json.dumps(graphics))
        archive.writestr("resources/graphics/graphicContent.agc",
                         json.dumps({"resources": {"meta": {"ux": {"symbols": [resource]}}}}))
        with Image.new("RGB", (48, 12), "#dd2200") as image, io.BytesIO() as output:
            image.save(output, "PNG")
            archive.writestr("resources/bitmap", output.getvalue())
        with Image.new("RGB", (20, 30), "green") as cover, io.BytesIO() as output:
            cover.save(output, "PNG")
            archive.writestr("preview.png", output.getvalue())
    stats = file.stat()
    row = dict(path=str(file), ext="xd", kind="project", size=stats.st_size, modified=stats.st_mtime)
    media = MediaSupport(tmp_path / "索引")
    opened = []
    original = ZipFile.open

    def observed(archive, name, *args, **kwargs):
        opened.append(name.filename if hasattr(name, "filename") else name)
        return original(archive, name, *args, **kwargs)

    with patch("xd_previews.ZipFile.open", observed):
        metadata = media.metadata(row)
    assert metadata["artboard_catalogue"] == [{"name": "产品"}]
    assert metadata["preview_width"] == 20
    assert opened == ["manifest", "preview.png"]
    with Image.open(media.poster(row, grid=True)) as cover:
        assert cover.size == (20, 30)
    target = media.poster(row, document_page=0)
    with Image.open(target) as image:
        assert image.size == (48, 24)
        assert image.getpixel((20, 12))[0] > 190 and image.getpixel((20, 12))[1] < 60
        assert min(image.getpixel((5, 12))) >= 248
    file.rename(file.with_suffix(".offline"))
    assert media.poster(row, document_page=0) == target


@pytest.mark.parametrize("extension", ["xd", "sketch"])
def test_offline_artboard_zero_does_not_fall_back_to_unrelated_cover(tmp_path, extension):
    path = tmp_path / f"还未浏览的画板.{extension}"
    media = MediaSupport(tmp_path)
    row = dict(path=str(path), ext=extension, kind="project", size=512, modified=0)
    bridge = Bridge.__new__(Bridge)
    bridge.asset = lambda _: row
    bridge.service = SimpleNamespace(media=media, cached_poster_path=lambda _: "已缓存的封面.jpg")
    assert bridge.dispatch("poster", {"cached_only": True})["path"] == "已缓存的封面.jpg"
    assert bridge.dispatch("poster", {"cached_only": True, "document_page": 0})["path"] is None
