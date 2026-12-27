from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from subprocess import CompletedProcess

import ezdxf
import numpy as np
import pytest
from PIL import Image

import cad_previews
import media_support
from media_support import MediaSupport
from server import file_kind


def make_drawing(path, fmt="asc"):
    document = ezdxf.new("R2018")
    document.layers.new("隐藏线").off()
    model = document.modelspace()
    model.add_line((-8, 0), (72, 0), dxfattribs={"layer": "隐藏线", "color": 6})
    model.add_lwpolyline([(-4, -1), (4, -1), (4, 1), (-4, 1)], close=True,
                         dxfattribs={"color": 5, "lineweight": 90})
    model.add_circle((0, 0), 0.7, dxfattribs={"color": 3})
    model.add_leader([(0, 0)])
    sheet = document.layouts.new("零件详图")
    sheet.add_lwpolyline([(0, 0), (4, 0), (4, 8), (0, 8)], close=True,
                         dxfattribs={"color": 1, "lineweight": 90})
    sheet.add_viewport(center=(2, 4), size=(3, 2), view_center_point=(0, 0), view_height=3)
    document.saveas(path, fmt=fmt)


@pytest.mark.parametrize("format", ["asc", "bin"])
def test_dxf_previews_named_layouts_and_caches_independently(tmp_path, format):
    path = tmp_path / "装配图.DXF"
    make_drawing(path, format)
    digest = sha256(path.read_bytes()).digest()
    support = MediaSupport(tmp_path / "索引")
    version = path.stat()
    file = {"path": str(path), "ext": "dxf", "kind": file_kind(path.suffix.lower()),
            "modified": version.st_mtime, "size": version.st_size}
    assert file["kind"] == "project"
    cover = support.poster(file, grid=True)
    assert support.metadata(file)["artboard_catalogue"] == [{"name": "模型空间"}, {"name": "零件详图"}]
    model, sheet = support.poster(file), support.poster(file, document_page=1)
    assert support.poster(file, document_page=0) == model
    with Image.open(cover) as image:
        assert image.width == 512 and image.height == 128
    with Image.open(sheet) as image:
        assert image.height == 1600 and image.width == 800
        red, green, blue = np.asarray(image, dtype=np.int16).transpose(2, 0, 1)
        assert np.any((red > green + 50) & (red > blue + 50))
        # 布局视口里显示模型空间的蓝色零件外框。
        assert np.any((blue > red + 35) & (blue > green + 35))
    with pytest.raises(ValueError, match="编号超出范围"):
        support.poster(file, document_page=2)
    assert sha256(path.read_bytes()).digest() == digest
    path.rename(tmp_path / "离线.DXF")
    assert support.poster_path(file, document_page=1) == sheet and sheet.is_file()
    assert support.cached_metadata(file)["page_count"] == 2


def test_dwg_conversion_is_shared_by_metadata_and_previews_and_tracks_source_version(tmp_path, monkeypatch):
    source = tmp_path / "原图.dwg"
    source.write_bytes(b"AC1032")
    drawing = tmp_path / "转换样本.dxf"
    make_drawing(drawing, "bin")
    calls = []

    def convert(path, output, run, cancelled):
        assert path == source and output.parent != source.parent
        copyfile(drawing, output)
        calls.append(path)

    monkeypatch.setattr(media_support, "convert_dwg", convert)
    version = source.stat()
    file = {"path": str(source), "ext": "dwg", "kind": file_kind(source.suffix),
            "modified": version.st_mtime, "size": version.st_size}
    support = MediaSupport(tmp_path / "索引")
    assert file["kind"] == "project"
    assert support.metadata(file)["page_count"] == 2
    assert support.poster(file, grid=True).is_file()
    assert support.poster(file, document_page=1).is_file()
    assert calls == [source]
    assert source.read_bytes() == b"AC1032"

    source.write_bytes(b"AC1032changed")
    updated = {**file, "size": source.stat().st_size, "modified": source.stat().st_mtime}
    assert support.poster(updated, document_page=1) != support.poster(file, document_page=1)
    assert calls == [source, source]


def test_dwg_decoder_success_without_dxf_eof_does_not_publish_a_cache(tmp_path, monkeypatch):
    source = tmp_path / "未完成.dwg"
    source.write_bytes(b"AC1032")
    monkeypatch.setattr(cad_previews, "dwg_converter", lambda: tmp_path / "dwg2dxf")

    def run(arguments, **options):
        output = Path(arguments[2])
        output.write_bytes(b"0\r\nSECTION\r\n")
        return CompletedProcess(arguments, 0)

    monkeypatch.setattr(media_support, "run", run)
    support = MediaSupport(tmp_path / "索引")
    file = {"path": str(source), "ext": "dwg", "kind": "project"}
    with pytest.raises(ValueError, match="完整的二维预览"):
        support.poster(file)
    assert not list(support.cache.rglob("*.dxf"))
