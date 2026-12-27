import struct
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import zlib

from PIL import Image
import pytest

from media_support import MediaSupport
from source_identity import source_identity
from xcf_previews import Reader, XcfDocument, _rle, xcf_details


def _sample(path, compression):
    def words(*values):
        return struct.pack(f">{len(values)}I", *values)

    header = b"gimp xcf file\0" + words(2, 1, 0, 17, 1) + bytes([compression]) + words(0, 0)
    position = len(header) + 12
    name = "隐藏也可查看".encode("utf-8") + b"\0"
    layer = words(2, 1, 0, len(name)) + name + words(8, 4, 1, 0, 0)
    hierarchy = position + len(layer) + 8
    level = hierarchy + 20
    tile = level + 16
    raw = bytes([250, 3, 4, 10, 50, 215])
    payload = (raw, bytes([254, 250, 10, 254, 3, 50, 254, 4, 215]), zlib.compress(raw))[compression]
    path.write_bytes(header + words(position, 0, 0) + layer + words(hierarchy, 0) +
                     words(2, 1, 3, level, 0) + words(2, 1, tile, 0) + payload)
    return [(250, 3, 4), (10, 50, 215)]


@pytest.mark.parametrize("compression", [0, 1, 2])
def test_xcf_can_read_the_three_tile_encodings_without_gimp(tmp_path, compression):
    path = tmp_path / "测试画布.xcf"
    expected = _sample(path, compression)
    assert xcf_details(path)["width"] == 2
    document = XcfDocument(path)
    assert document.catalogue() == [{"id": 0, "name": "隐藏也可查看", "depth": 0, "kind": "layer", "visible": True}]
    with document.render_canvas(512) as image:
        assert [image.getpixel((x, 0))[:3] for x in range(2)] == expected
    stat = path.stat()
    row = {"path": str(path), "size": stat.st_size, "modified": stat.st_mtime, "source_identity": source_identity(stat), "ext": "xcf", "kind": "project"}
    media = MediaSupport(tmp_path / "索引")
    assert media.xcf_preview(row)["layers"] == document.catalogue()
    layer = media.xcf_preview(row, layer=0)["path"]
    path.rename(path.with_suffix(".offline"))
    assert media.xcf_preview(row, layer=0, cached_only=True)["path"] == layer
    with Image.open(layer) as image:
        assert image.mode == "RGBA" and image.getpixel((1, 0)) == (*expected[1], 255)


def test_xcf_rle_rejects_invalid_extended_run():
    with pytest.raises(ValueError, match="长度无效"):
        _rle(b"\x7f\x00\x00\x60", 4, 1)


@pytest.mark.parametrize("omitted", [0, 4])
def test_xcf_link_property_reads_past_path_and_dimensions(omitted):
    name = "外部图层.png".encode("utf-8") + b"\0"
    link = struct.pack(">II", 0, len(name)) + name + bytes(8)
    data = struct.pack(">II", 48, len(link) - omitted) + link + bytes(8) + struct.pack(">Q", 5)
    reader = Reader(BytesIO(data), len(data))
    reader.pointer_bytes = 8
    assert reader.properties({48}) == {48: link}
    assert reader.pointer() == 5


@pytest.mark.parametrize(("file_plugins", "retry", "expected"), [
    (False, False, [True]), (False, True, [True, False]), (True, False, [False]),
])
def test_gimp_previews_use_only_needed_plugins(tmp_path, monkeypatch, file_plugins, retry, expected):
    import gimp_preview

    binary = tmp_path / "bin/gimp-console-3.2.exe"
    evaluator = tmp_path / "lib/gimp/3.0/plug-ins/python-eval/python-eval.py"
    evaluator.parent.mkdir(parents=True)
    evaluator.write_text("# 测试解释器", encoding="utf-8")
    monkeypatch.setenv("SUCAIYU_GIMP", str(binary))
    binary.parent.mkdir()
    binary.touch()
    path = tmp_path / "复杂图层.xcf"
    path.touch()
    attempted = []

    def launch(args, *, timeout, cancelled, env):
        folder = Path(env["GIMP3_DIRECTORY"])
        isolated = (folder / "gimprc").is_file()
        attempted.append(isolated)
        if isolated and retry:
            return SimpleNamespace(returncode=1)
        if isolated:
            assert (folder / "plug-ins/python-eval/python-eval.py").is_file()
        script = args[args.index("--batch") + 1]
        namespace = {}
        exec(script.split("from gi.repository", 1)[0], namespace)
        with Image.new("RGBA", (3, 2), "blue") as image:
            image.save(namespace["output"], "PNG")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(gimp_preview, "run", launch)
    try:
        with gimp_preview.render_gimp(path, 3, file_plugins=file_plugins) as image:
            assert image.getpixel((0, 0)) == (0, 0, 255, 255)
        with gimp_preview.render_gimp(path, 2, file_plugins=file_plugins) as cached:
            assert cached.size == (2, 1)
        assert attempted == expected
    finally:
        gimp_preview._gimp_profile.cache_clear()
