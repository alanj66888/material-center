import io
import plistlib
import struct
from pathlib import Path
from zipfile import ZipFile

from PIL import Image

from media_support import MediaSupport
from procreate_previews import _decode_tile, extract_timelapse, procreate_image


def _stored_tile(data):
    return b"bv4-" + struct.pack("<I", len(data)) + data + b"bv4$"


def _project(path, *, broken=False):
    composite = "11111111-1111-1111-1111-111111111111"
    layer = "22222222-2222-2222-2222-222222222222"
    mask = "33333333-3333-3333-3333-333333333333"
    uid = plistlib.UID
    document = {
        "size": "{2, 3}", "tileSize": 16, "orientation": 3, "SilicaDocumentArchiveDPIKey": 300.0,
        "composite": uid(2), "unwrappedLayers": uid(3),
    }
    objects = [
        "$null", document, {"UUID": composite}, {"NS.objects": [uid(4)]},
        {"children": uid(5), "name": "隐藏组", "isHidden": True},
        {"NS.objects": [uid(6)]},
        {"UUID": layer, "name": "像素层", "mask": uid(7)},
        {"UUID": mask, "name": "蒙版", "type": 3},
    ]
    archive = plistlib.dumps({"$archiver": "NSKeyedArchiver", "$top": {"root": uid(1)}, "$objects": objects},
                            fmt=plistlib.FMT_BINARY)
    # 瓦片从底部行开始保存，半透明红色已经预乘。
    colors = bytes((128, 0, 0, 128, 0, 255, 0, 255,
                    0, 0, 255, 255, 255, 255, 255, 255,
                    0, 0, 0, 255, 255, 255, 0, 255))
    with ZipFile(path, "w") as output:
        output.writestr("绘画/Document.archive", archive)
        output.writestr(f"绘画/{composite}/0~0.lz4", b"broken" if broken else _stored_tile(colors))
        output.writestr(f"绘画/{layer}/0~0.lz4", _stored_tile(colors))
        output.writestr(f"绘画/{mask}/0~0.lz4", _stored_tile(bytes((255, 128, 64, 32, 16, 0))))
        with Image.new("RGB", (3, 2), (245, 10, 100)) as image, io.BytesIO() as buffer:
            image.save(buffer, "PNG")
            output.writestr("绘画/QuickLook/Thumbnail.png", buffer.getvalue())


def test_procreate_codec_preserves_the_dictionary_between_apple_blocks():
    first = _stored_tile(b"ABCDEFGH")[:-4]
    # 第二块从第一块回读 8 字节，再写入最后 5 字节。
    linked = b"\x04\x08\x00\x50" + b"12345"
    second = b"bv41" + struct.pack("<II", 13, len(linked)) + linked + b"bv4$"
    assert _decode_tile(first + second, "lz4", 21) == b"ABCDEFGHABCDEFGH12345"


def test_procreate_grid_detail_layer_and_mask_use_their_own_pixels(tmp_path):
    path = tmp_path / "绘画.procreate"
    _project(path)
    stat = path.stat()
    row = dict(path=str(path), ext="procreate", kind="project", size=stat.st_size, modified=stat.st_mtime)
    media = MediaSupport(tmp_path / "索引")
    grid = media.poster(row, grid=True)
    detail = media.poster(row)
    with Image.open(grid) as old, Image.open(detail) as full:
        assert old.getpixel((0, 0))[0] > 200
        assert full.size == (3, 2) and full.getpixel((0, 0)) != old.getpixel((0, 0))
    metadata = media.metadata(row)
    assert (metadata["width"], metadata["height"], metadata["resolution_dpi"]) == (3, 2, 300)
    layers = media.procreate_preview(row)["layers"]
    assert [(item["name"], item["depth"], item["visible"], item["previewable"]) for item in layers] == [
        ("隐藏组", 0, False, False), ("像素层", 1, False, True), ("蒙版", 2, False, True),
    ]
    paint_path = media.procreate_preview(row, layer=1)["path"]
    mask_path = media.procreate_preview(row, layer=2)["path"]
    path.rename(path.with_suffix(".offline"))
    assert media.procreate_preview(row, cached_only=True)["layers"] == layers
    assert media.procreate_preview(row, layer=2, cached_only=True)["path"] == mask_path
    with Image.open(paint_path) as paint, Image.open(mask_path) as mask:
        assert paint.getpixel((2, 1)) == (255, 0, 0, 128)
        assert mask.getpixel((2, 0)) == (128, 128, 128, 255)


def test_procreate_uses_saved_thumbnail_when_composite_is_unreadable(tmp_path):
    path = tmp_path / "破损瓦片.procreate"
    _project(path, broken=True)
    image, details = procreate_image(path, 1600, None, prefer_thumbnail=False)
    with image:
        assert image.getpixel((0, 0)) == (245, 10, 100, 255)
    assert not details


def test_procreate_video_segments_are_numeric_and_metadata_does_not_extract(tmp_path):
    path = tmp_path / "绘画.procreate"
    _project(path)
    with ZipFile(path, "a") as archive:
        for name in ("segment-10", "segment-2", "segment-1"):
            archive.writestr(f"绘画/video/segments/{name}.mp4", name.encode())
        archive.writestr("绘画/video/segments/subfolder/segment-9.mp4", b"ignored")
    checked = tmp_path / "解包"
    checked.mkdir()
    media = MediaSupport(tmp_path / "索引")
    stat = path.stat()
    row = dict(path=str(path), ext="procreate", kind="project", size=stat.st_size, modified=stat.st_mtime)
    assert media.metadata(row)["procreate_timelapse"]
    media.poster(row, grid=True)
    assert not media.procreate_timelapse_path(row).exists()
    clips = extract_timelapse(path, checked, lambda: None)
    assert [(checked / name).read_bytes() for name in clips] == [b"segment-1", b"segment-2", b"segment-10"]


def test_single_procreate_clip_is_cached_by_source_version_and_available_offline(tmp_path):
    path = tmp_path / "绘画.procreate"
    _project(path)
    with ZipFile(path, "a") as archive:
        archive.writestr("绘画/video/segments/segment-1.mp4", b"original clip")
    media = MediaSupport(tmp_path / "索引")
    stat = path.stat()
    row = dict(path=str(path), ext="procreate", kind="project", size=stat.st_size, modified=stat.st_mtime)
    assert media.project_video(row, readable=False) is None
    result = media.project_video(row)
    assert Path(result["path"]).read_bytes() == b"original clip"
    path.rename(path.with_suffix(".offline"))
    assert media.project_video(row, readable=False) == result
    assert media.project_video({**row, "modified": row["modified"] + 1}, readable=False) is None
