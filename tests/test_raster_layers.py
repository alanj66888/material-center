import io
from pathlib import Path
from zipfile import ZipFile

from PIL import Image

from media_support import MediaSupport


def _row(path):
    info = path.stat()
    return dict(path=str(path), ext=path.suffix[1:], kind="project", size=info.st_size, modified=info.st_mtime)


def _png(color, size):
    with Image.new("RGBA", size, color) as image, io.BytesIO() as buffer:
        image.save(buffer, "PNG")
        return buffer.getvalue()


def test_krita_lzf_tiles_and_default_pixel_preserve_original_alpha(tmp_path):
    import imagecodecs

    path = tmp_path / "画布.kra"
    # 第一块用分通道 LZF 存储，第二块是原始交错 BGRA。
    plane = bytes(64 * 64)
    planar = plane + plane + bytes([255]) * len(plane) + bytes([128]) * len(plane)
    compressed = b"\x01" + imagecodecs.lzf_encode(planar)
    raw = b"\x00" + bytes((0, 255, 0, 255)) * len(plane)
    tiles = (b"VERSION 2\nTILEWIDTH 64\nTILEHEIGHT 64\nPIXELSIZE 4\nDATA 2\n"
             + f"0,0,LZF,{len(compressed)}\n".encode() + compressed
             + f"64,0,LZF,{len(raw)}\n".encode() + raw)
    with ZipFile(path, "w") as archive:
        archive.writestr("maindoc.xml", """<DOC xmlns="http://www.calligra.org/DTD/krita">
            <IMAGE name="画布" mime="application/x-kra" width="132" height="64" x-res="300">
              <layers><layer name="隐藏图层组" nodetype="grouplayer" visible="0">
                <layers><layer name="图层" nodetype="paintlayer" filename="layer1" x="-1"/></layers>
              </layer></layers>
            </IMAGE></DOC>""".encode("utf-8"))
        archive.writestr("画布/layers/layer1", tiles)
        archive.writestr("画布/layers/layer1.defaultpixel", bytes((255, 0, 0, 255)))
        archive.writestr("preview.png", _png("red", (2, 1)))
        archive.writestr("mergedimage.png", _png("green", (132, 64)))
    media = MediaSupport(tmp_path / "索引")
    row = _row(path)
    assert media.metadata(row)["resolution_dpi"] == 300
    layers = media.raster_layer_preview(row)["layers"]
    assert [(x["depth"], x["visible"], x["previewable"]) for x in layers] == [(0, False, False), (1, False, True)]
    target = media.raster_layer_preview(row, layer=1)["path"]
    with Image.open(target) as layer:
        assert layer.getpixel((0, 0)) == (255, 0, 0, 128)
        assert layer.getpixel((63, 0)) == (0, 255, 0, 255)
        assert layer.getpixel((128, 0)) == (0, 0, 255, 255)
    with Image.open(media.poster(row, grid=True)) as image:
        assert image.size == (2, 1)
    with Image.open(media.poster(row)) as image:
        assert image.size == (132, 64)
    path.rename(path.with_suffix(".offline"))
    assert media.raster_layer_preview(row, cached_only=True)["layers"] == layers
    assert media.raster_layer_preview(row, layer=1, cached_only=True)["path"] == target


def test_openraster_preserves_signed_offsets_for_raster_and_vector_layers(tmp_path):
    path = tmp_path / "图层.ora"
    with ZipFile(path, "w") as archive:
        archive.writestr("stack.xml", """<image w="8" h="8"><stack>
            <stack name="Hidden" x="2" y="1" visibility="hidden">
                <layer src="data/paint.png" name="Pixels" x="-3" y="2"/>
                <layer src="data/shape.svg" name="Vector" x="2"/>
            </stack>
            <layer src="../../bad.png" name="Missing"/>
            </stack></image>""")
        archive.writestr("data/paint.png", _png((13, 45, 89, 93), (3, 3)))
        archive.writestr("data/shape.svg", """<svg xmlns="http://www.w3.org/2000/svg" width="2" height="3">
            <rect width="2" height="3" fill="#ff007f"/></svg>""")
    media = MediaSupport(tmp_path / "索引")
    row = _row(path)
    layers = media.raster_layer_preview(row)["layers"]
    assert [x["previewable"] for x in layers] == [False, True, True, False]
    with Image.open(Path(media.raster_layer_preview(row, layer=1)["path"])) as layer:
        assert layer.getbbox() == (0, 3, 2, 6)
        assert layer.getpixel((1, 5)) == (13, 45, 89, 93)
    with Image.open(Path(media.raster_layer_preview(row, layer=2)["path"])) as layer:
        assert layer.getbbox() == (4, 1, 6, 4)
        assert layer.getpixel((4, 1)) == (255, 0, 127, 255)
