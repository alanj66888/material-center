from contextlib import closing
import io
import sqlite3
import struct
import zlib

from PIL import Image
import pytest

from clip_previews import BLOCK_BEGIN, BLOCK_END, ClipLayerIndex
from design_previews import DesignPreviewUnavailable
from media_support import MediaSupport


def _chunk(tag, data):
    return struct.pack(">8sQ", tag, len(data)) + data


def _project(path, *, sql_hint=True, cycle=False):
    def words(*values):
        return struct.pack(f">{len(values)}I", *values)

    identity = "extrnlid" + "A" * 32
    with Image.new("RGB", (3, 2), (215, 70, 28)) as image, io.BytesIO() as output:
        image.save(output, "PNG")
        preview = output.getvalue()
    pixels = b"\x80" * (256**2) + bytes((200, 70, 15, 0)) * (256**2)
    payload = zlib.compress(pixels)
    record = (words(len(payload) + 112, 19) + BLOCK_BEGIN + words(0, len(pixels), 256, 256, 1, len(payload) + 4) +
              struct.pack("<I", len(payload)) + payload + words(17) + BLOCK_END)
    extension = _chunk(b"CHNKExta", struct.pack(">Q40sQ", 40, identity.encode(), len(record)) + record)
    parameters = words(9) + "Parameter".encode("utf-16-be") + words(
        3, 2, 1, 1, 33, 1, 4, 5, 65536, 4, 1024, 1, 256, 65536, 256, 256, 8, 8, 0, 0)
    color = words(9) + "InitColor".encode("utf-16-be") + words(20, 0, 0, 0, 4)
    blocks = words(9) + "BlockSize".encode("utf-16-be") + words(12, 1, 4, len(record))
    attribute = words(16, len(parameters), len(color), len(blocks)) + parameters + color + blocks
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE Canvas(MainId,CanvasWidth,CanvasHeight,CanvasResolution,CanvasRootFolder);
            INSERT INTO Canvas VALUES(1,3,2,300,2);
            CREATE TABLE CanvasPreview(CanvasId,ImageType,ImageWidth,ImageHeight,ImageData);
            CREATE TABLE Layer(MainId,CanvasId,LayerName,LayerFolder,LayerVisibility,LayerType,
                               LayerFirstChildIndex,LayerNextIndex,LayerRenderMipmap);
            INSERT INTO Layer VALUES(2,1,'',1,1,256,3,0,0),(3,1,'隐藏组',1,0,2,4,0,0);
            CREATE TABLE Mipmap(MainId,CanvasId,BaseMipmapInfo);
            INSERT INTO Mipmap VALUES(5,1,7);
            CREATE TABLE MipmapInfo(MainId,CanvasId,Offscreen);
            INSERT INTO MipmapInfo VALUES(7,1,9);
            CREATE TABLE Offscreen(MainId,CanvasId,Attribute,BlockData);
            CREATE TABLE ExternalChunk(ExternalID,Offset);
        """)
        db.execute("INSERT INTO CanvasPreview VALUES(1,1,3,2,?)", (preview,))
        db.execute("INSERT INTO Layer VALUES(4,1,'带透明度的图层',0,1,1,0,?,5)", (4 if cycle else 0,))
        db.execute("INSERT INTO Offscreen VALUES(9,1,?,?)", (attribute, identity.encode()))
        db.execute("INSERT INTO ExternalChunk VALUES(?,80)", (identity,))
        data = _chunk(b"CHNKSQLi", db.serialize())
    footer = _chunk(b"CHNKFoot", b"")
    offset = 80 + len(extension)
    head = _chunk(b"CHNKHead", struct.pack(">5Q", 256, offset if sql_hint else 0, 16, 0, 0))
    path.write_bytes(struct.pack(">8sQQ", b"CSFCHUNK", offset + len(data) + len(footer), 24) +
                     head + extension + data + footer)


@pytest.mark.parametrize("sql_hint", [True, False])
def test_clip_reads_saved_canvas_tree_and_layer_and_reopens_offline(tmp_path, sql_hint):
    path = tmp_path / "设计稿.clip"
    _project(path, sql_hint=sql_hint)
    stat = path.stat()
    asset = dict(path=str(path), kind="project", ext="clip", size=stat.st_size, modified=stat.st_mtime)
    media = MediaSupport(tmp_path / "缓存")
    poster = media.poster(asset)
    assert media.metadata(asset)["resolution_dpi"] == 300
    with Image.open(poster) as image:
        assert image.size == (3, 2) and image.getpixel((0, 0))[0] > 200
    layers = media.clip_preview(asset)["layers"]
    assert [(row["name"], row["depth"], row["visible"], row["previewable"]) for row in layers] == [
        ("隐藏组", 0, False, False), ("带透明度的图层", 1, False, True),
    ]
    layer = media.clip_preview(asset, layer=1)["path"]
    path.rename(path.with_suffix(".离线"))
    assert media.clip_preview(asset, cached_only=True)["layers"] == layers
    assert media.clip_preview(asset, layer=1, cached_only=True)["path"] == layer
    with Image.open(layer) as image:
        assert image.size == (3, 2) and image.getpixel((0, 0)) == (15, 70, 200, 128)


def test_clip_reports_a_cycle_in_layer_order(tmp_path):
    path = tmp_path / "层级循环.clip"
    _project(path, cycle=True)
    with pytest.raises(DesignPreviewUnavailable, match="图层层级无效"):
        ClipLayerIndex(path)
