import io
from pathlib import Path
import sqlite3
from struct import pack, pack_into, unpack_from
import zlib
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

from PIL import Image
import pytest

from animate_bitmap import lossless_image
from design_previews import DesignPreviewUnavailable, bind_project_previews
from fla_previews import fla_image
from media_support import MediaSupport
from source_identity import source_identity
from xfl_assets import XflAssets


SHAPE = """<DOMShape><fills><FillStyle index="1"><SolidColor color="#d42130"/></FillStyle></fills>
<edges><Edge fillStyle1="1" edges="!200 #C8.0S2|2200 200!2200 200[2400 800 2200 1500
!2200 1500/200 1500!200 1500|200 200"/></edges></DOMShape>"""
SCENE = """<DOMTimeline name="{name}"><layers><DOMLayer name="画面"><frames>
<DOMFrame duration="{duration}"><elements>{elements}</elements></DOMFrame>
</frames></DOMLayer></layers></DOMTimeline>"""


def animate_xml(*scenes, bitmap=False):
    media = ('<media><DOMBitmapItem name="资源/BG.png" href="资源/BG.png"/></media>'
             '<symbols><Include href="标志.xml"/></symbols>') if bitmap else ""
    return ('<DOMDocument xmlns="http://ns.adobe.com/xfl/2008/" width="160" height="100" frameRate="24" '
            f'backgroundColor="#ffffff">{media}<timelines>{"".join(scenes)}</timelines></DOMDocument>')


def asset(path):
    info = path.stat()
    return {"path": str(path), "size": info.st_size, "modified": info.st_mtime,
            "source_identity": source_identity(info), "kind": "project", "ext": path.suffix[1:]}


@pytest.mark.parametrize("directory_quirk", [False, True])
def test_fla_scene_thumbnails_use_shapes_symbols_and_original_bitmaps(tmp_path, directory_quirk):
    path = tmp_path / "动画工程.fla"
    first = SCENE.format(name="片头", duration=36, elements=SHAPE)
    second = SCENE.format(name="第二场", duration=12, elements='<DOMSymbolInstance libraryItemName="标志"/>')
    logo = SCENE.format(name="标志", duration=1, elements=(
        '<DOMBitmapInstance libraryItemName="资源/BG.png"><matrix><Matrix tx="35" ty="15"/></matrix></DOMBitmapInstance>'))
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive, io.BytesIO() as png:
        archive.writestr("DOMDocument.xml", animate_xml(first, second, bitmap=True))
        archive.writestr("LIBRARY/标志.xml", f"<DOMSymbolItem><timeline>{logo}</timeline></DOMSymbolItem>")
        Image.new("RGB", (40, 40), "blue").save(png, "PNG")
        archive.writestr("LIBRARY/资源/BG.png", png.getvalue())
    if directory_quirk:
        payload = bytearray(path.read_bytes())
        end = payload.rfind(b"PK\x05\x06")
        pack_into("<I", payload, end + 12, unpack_from("<I", payload, end + 12)[0] + 54)
        path.write_bytes(payload)
        with pytest.raises(BadZipFile), ZipFile(path):
            pytest.fail("应由只读目录补偿解包此样本")
    original = path.read_bytes()
    row = asset(path)
    media = MediaSupport(tmp_path / "data")
    info = media.metadata(row)
    assert info["animate_scenes"] == ["片头 · 1 层 · 36 帧", "第二场 · 1 层 · 12 帧"]
    assert info["width"] == 160 and info["height"] == 100 and info["duration"] == 2
    with Image.open(media.poster(row, grid=True)) as cover:
        assert cover.getpixel((35, 25))[0] > 195 and cover.getpixel((35, 25))[2] < 70
    with Image.open(media.poster(row, document_page=1)) as stage:
        assert stage.getpixel((40, 25))[2] > 240 and stage.getpixel((40, 25))[0] < 30
    assert path.read_bytes() == original
    path.unlink()
    assert media.poster_path(row, document_page=1).is_file()
    assert media.cached_metadata(row) == info


def test_xfl_scene_changes_when_indexed_document_changes_with_marker_unchanged(tmp_path):
    marker = tmp_path / "动画.xfl"
    marker.write_bytes(b"PROXY-CS5")
    content = marker.with_name("DOMDocument.xml")
    row = asset(marker)
    store = MediaSupport(tmp_path / "data")
    with sqlite3.connect(":memory:") as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("CREATE TABLE files(path TEXT PRIMARY KEY, size INT, modified REAL, source_identity TEXT, missing INT)")

        def insert_data(label, color):
            content.write_text(animate_xml(SCENE.format(name=label, duration=6, elements=SHAPE.replace("#d42130", color))), encoding="utf-8")
            version = asset(content)
            connection.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,0)", tuple(version[key] for key in ("path", "size", "modified", "source_identity")))
            bind_project_previews(connection, (row,))

        insert_data("红色场景", "#df1010")
        first = store.poster(row, document_page=0)
        first_revision = row["project_preview_revision"]
        assert store.metadata(row)["animate_scenes"] == ["红色场景 · 1 层 · 6 帧"]
        insert_data("蓝色场景（更新）", "#1122f5")
        second = store.poster(row, document_page=0)
        assert row["project_preview_revision"] != first_revision and first != second
        assert store.metadata(row)["animate_scenes"] == ["蓝色场景（更新） · 1 层 · 6 帧"]
        with Image.open(first) as prior, Image.open(second) as current:
            assert prior.getpixel((20, 25))[0] > 200 and current.getpixel((20, 25))[2] > 220
        assert marker.read_bytes() == b"PROXY-CS5"


def test_scene_with_unsupported_content_uses_cover_only_as_project_poster(tmp_path):
    path = tmp_path / "动画.fla"
    with ZipFile(path, "w") as archive:
        archive.writestr("DOMDocument.xml", animate_xml(SCENE.format(name="发布日期", duration=24, elements="<DOMVideoInstance/>")))
    cover = Path(str(path) + ".preview.png")
    Image.new("RGB", (90, 60), "green").save(cover)
    row = {**asset(path), "project_preview_png": asset(cover)}
    support = MediaSupport(tmp_path / "data")
    with Image.open(support.poster(row)) as preview:
        assert preview.getpixel((20, 20))[1] > 100
    with pytest.raises(DesignPreviewUnavailable):
        support.poster(row, document_page=0)


@pytest.mark.parametrize("mode,middle", [("rgb", 128), ("linearRGB", 188)])
def test_fla_gradient_uses_animate_coordinates_and_interpolation(tmp_path, mode, middle):
    path = tmp_path / "渐变.fla"
    stops = """<GradientEntry color="#000000" ratio="0"/><GradientEntry color="#ffffff" ratio="1"/>"""
    linear = (f'<LinearGradient interpolationMethod="{mode}">'
              '<matrix><Matrix a="0.06103515625" d="0.06103515625" tx="60" ty="35"/></matrix>'
              f'{stops}</LinearGradient>')
    radial = ('<RadialGradient focalPointRatio="0.5">'
              '<matrix><Matrix a="0.030517578125" d="0.030517578125" tx="65" ty="60"/></matrix>'
              f'{stops}</RadialGradient>')
    rectangles = f"""<DOMRectangleObject x="10" y="12" objectWidth="100" objectHeight="24"><fill>{linear}</fill></DOMRectangleObject>
    <DOMRectangleObject x="35" y="45" objectWidth="60" objectHeight="40"><fill>{radial}</fill></DOMRectangleObject>"""
    with ZipFile(path, "w") as archive:
        archive.writestr("DOMDocument.xml", animate_xml(SCENE.format(name="渐变", duration=1, elements=rectangles)))
    image, _ = fla_image(asset(path), 0, 512, None)
    with image:
        assert image.getpixel((13, 22))[0] < 60
        assert abs(image.getpixel((59, 22))[0] - middle) <= 5
        assert image.getpixel((106, 22))[0] > 240
        assert image.getpixel((77, 60))[0] < 30
        assert image.getpixel((40, 60))[0] > 245


def test_fla_layer_mask_uses_filled_geometry_and_preserves_independent_layers(tmp_path):
    path = tmp_path / "遮罩.fla"
    masked_stage = """<DOMTimeline name="遮罩场景"><layers>
    <DOMLayer name="前景"><frames><DOMFrame><elements>
        <DOMRectangleObject x="110" y="10" objectWidth="18" objectHeight="18">
            <fill><SolidColor color="#00dd11"/></fill>
        </DOMRectangleObject>
    </elements></DOMFrame></frames></DOMLayer>
    <DOMLayer name="镂空" layerType="mask"><frames><DOMFrame><elements>
        <DOMGroup><matrix><Matrix tx="15" ty="0"/></matrix><members>
            <DOMRectangleObject x="10" y="10" objectWidth="52" objectHeight="60"><fill>
                <SolidColor color="#000000" alpha="0.01"/>
            </fill></DOMRectangleObject>
        </members></DOMGroup>
    </elements></DOMFrame></frames></DOMLayer>
    <DOMLayer name="已遮罩内容" parentLayerIndex="1"><frames><DOMFrame><elements>
        <DOMRectangleObject x="0" y="0" objectWidth="130" objectHeight="80">
            <fill><SolidColor color="#ee1100"/></fill>
        </DOMRectangleObject>
    </elements></DOMFrame></frames></DOMLayer>
    <DOMLayer name="背景"><frames><DOMFrame><elements>
        <DOMRectangleObject x="0" y="0" objectWidth="160" objectHeight="100">
            <fill><SolidColor color="#0011ee"/></fill>
        </DOMRectangleObject>
    </elements></DOMFrame></frames></DOMLayer>
    </layers></DOMTimeline>"""
    with ZipFile(path, "w") as archive:
        archive.writestr("DOMDocument.xml", animate_xml(masked_stage))
    image, details = fla_image(asset(path), 0, 512, None)
    assert details["animate_scenes"] == ["遮罩场景 · 4 层 · 1 帧"]
    with image:
        assert image.getpixel((38, 35))[:3] == (238, 17, 0)
        assert image.getpixel((12, 35))[:3] == (0, 17, 238)
        assert image.getpixel((94, 35))[:3] == (0, 17, 238)
        assert image.getpixel((118, 18))[:3] == (0, 221, 17)


def lossless_payload(mode, width, height, stride, pixels, palette=b""):
    header = pack("<BBHHHiiiiB", 3, mode, stride, width, height, 0, width * 20, 0, height * 20, 1)
    if palette:
        header += pack("<H", len(palette) // 4) + palette
    compressed = zlib.compress(pixels)
    return header + b"\x01" + b"".join(pack("<H", len(part)) + part for part in (compressed[:2], compressed[2:])) + b"\0\0"


@pytest.mark.parametrize("clipped", [False, True])
def test_fla_bitmap_fill_handles_embedded_argb_transparency_and_transform(tmp_path, clipped):
    path = tmp_path / "位图填充.fla"
    bitmap = '<media><DOMBitmapItem name="测试位图" href="未保存的原图.png" bitmapDataHRef="纹理.dat"/></media>'
    fill = f"""<DOMRectangleObject x="5" y="5" objectWidth="60" objectHeight="60"><fill>
      <BitmapFill bitmapPath="测试位图" bitmapIsClipped="{str(clipped).lower()}">
        <matrix><Matrix a="0" b="80" c="-80" d="0" tx="39" ty="9"/></matrix>
      </BitmapFill>
    </fill></DOMRectangleObject>"""
    source = animate_xml(SCENE.format(name="填充", duration=1, elements=fill)).replace("<timelines>", bitmap + "<timelines>")
    # 两行颜色横向排列。第二个颜色为半透明蓝，旋转后落在第一块颜色下方。
    row_bytes = bytes([255, 254, 0, 0] * 2 + [128, 0, 0, 127] * 2)
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("DOMDocument.xml", source)
        archive.writestr("bin/纹理.dat", lossless_payload(5, 4, 4, 16, row_bytes * 4))
    image, _ = fla_image(asset(path), 0, 512, None)
    with image:
        assert image.getpixel((30, 12))[:3] == (255, 0, 0)
        transparent = image.getpixel((30, 21))[:3]
        assert 123 <= transparent[0] <= 130 and transparent[2] > 250
        repeated = image.getpixel((30, 30))[:3]
        if clipped:
            assert repeated == (255, 255, 255)
        else:
            assert repeated[0] >= 250 and max(repeated[1:]) <= 5
        assert image.getpixel((80, 30))[:3] == (255, 255, 255)


def test_animate_indexed_lossless_bitmap_preserves_palette_alpha_and_rejects_invalid_rows():
    palette = bytes([255, 254, 0, 0, 128, 0, 127, 0, 0, 0, 0, 0])
    raw = lossless_payload(3, 3, 1, 4, b"\x00\x01\x02\x00", palette)
    with lossless_image(raw, lambda: None) as image:
        assert [image.getpixel((x, 0)) for x in range(3)] == [(255, 0, 0, 255), (0, 254, 0, 128), (0, 0, 0, 0)]
    with pytest.raises(DesignPreviewUnavailable):
        lossless_image(raw[:-3], lambda: None)
    with pytest.raises(DesignPreviewUnavailable):
        lossless_image(lossless_payload(3, 3, 1, 4, b"\x00\x01\x03\x00", palette), lambda: None)


def test_loose_xfl_indexed_texture_and_symbol_advance_the_preview_cache_revision(tmp_path):
    marker = tmp_path / "位图工程.xfl"
    marker.write_bytes(b"PROXY-CS5")
    library = tmp_path / "LIBRARY"
    library.mkdir()
    picture = library / "纹理.png"
    symbol = library / "图形.xml"
    symbol.write_text('<DOMSymbolItem><timeline>' + SCENE.format(name="符号", duration=1, elements=(
        '<DOMBitmapInstance libraryItemName="纹理.png"><matrix><Matrix tx="10" ty="10"/></matrix></DOMBitmapInstance>')) +
        '</timeline></DOMSymbolItem>', encoding="utf-8")
    xml_path = tmp_path / "DOMDocument.xml"
    xml = animate_xml(SCENE.format(name="场景", duration=1, elements='<DOMSymbolInstance libraryItemName="图形"/>'))
    xml_path.write_text(xml.replace("<timelines>", '<media><DOMBitmapItem name="纹理.png"/></media>'
                                   '<symbols><Include href="图形.xml"/></symbols><timelines>'), encoding="utf-8")
    row = asset(marker)
    support = MediaSupport(tmp_path / "index")
    with sqlite3.connect(":memory:") as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("CREATE TABLE files(path TEXT PRIMARY KEY, size INT, modified REAL, source_identity TEXT, missing INT)")

        def index(path):
            record = asset(path)
            connection.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,0)",
                               tuple(record[key] for key in ("path", "size", "modified", "source_identity")))

        index(xml_path)
        index(symbol)
        Image.new("RGB", (20, 20), "red").save(picture)
        index(picture)
        observed = picture.stat()
        snapshot = XflAssets(tmp_path, {"LIBRARY/纹理.png": (observed.st_mtime - 1, observed.st_size, None)})
        with pytest.raises(ValueError, match="已变化"):
            snapshot.read("LIBRARY/纹理.png", 1024)
        bind_project_previews(connection, (row,))
        assert "xfl_assets" not in row
        prior_revision = row["project_preview_revision"]
        bind_project_previews(connection, (row,), for_render=True)
        assert row["project_preview_revision"] == prior_revision
        first = support.poster(row)
        Image.new("RGB", (24, 20), "blue").save(picture)
        with pytest.raises(ValueError, match="已变化"):
            fla_image(row, 0, 512, None)
        index(picture)
        bind_project_previews(connection, (row,), for_render=True)
        second = support.poster(row)
        assert row["project_preview_revision"] != prior_revision and first != second
        with Image.open(first) as before, Image.open(second) as after:
            assert before.getpixel((18, 18))[0] > 220 and after.getpixel((18, 18))[2] > 220


def test_fla_transparent_symbol_fades_its_overlapping_paths_individually(tmp_path):
    path = tmp_path / "透明符号.fla"
    rack = '<symbols><Include href="图形.xml"/></symbols>'
    instance = '<DOMSymbolInstance libraryItemName="图形"><color><Color alphaMultiplier="0.5"/></color></DOMSymbolInstance>'
    rectangles = """<DOMRectangleObject x="2" y="10" objectWidth="35" objectHeight="30"><fill><SolidColor color="#ff0000"/></fill></DOMRectangleObject>
    <DOMRectangleObject x="22" y="10" objectWidth="35" objectHeight="30"><fill><SolidColor color="#0000ff"/></fill></DOMRectangleObject>"""
    with ZipFile(path, "w") as archive:
        archive.writestr("DOMDocument.xml", animate_xml(SCENE.format(name="透明", duration=1, elements=instance)).replace("<timelines>", rack + "<timelines>"))
        archive.writestr("LIBRARY/图形.xml", '<DOMSymbolItem><timeline>' + SCENE.format(name="符号", duration=1, elements=rectangles) + '</timeline></DOMSymbolItem>')
    image, _ = fla_image(asset(path), 0, 512, None)
    with image:
        red, green, blue = image.getpixel((30, 20))[:3]
        assert 124 <= red <= 131 and 61 <= green <= 66 and 188 <= blue <= 194


def test_animate_keyframes_cache_the_catalogue_and_each_saved_frame(tmp_path):
    path = tmp_path / "多帧工程.fla"
    marker = '<symbols><Include href="循环.xml"/></symbols>'
    red = '<DOMRectangleObject x="15" y="15" objectWidth="24" objectHeight="24"><fill><SolidColor color="#e02010"/></fill></DOMRectangleObject>'
    blue = red.replace("#e02010", "#2030ee")
    green = red.replace("#e02010", "#12aa50").replace('x="15"', 'x="95"')
    graphic = '<DOMSymbolInstance libraryItemName="循环" symbolType="graphic" loop="loop"/>'
    scene = f"""<DOMTimeline name="片头"><layers>
    <DOMLayer name="关键帧测试"><frames><DOMFrame index="0" duration="5"><elements/></DOMFrame>
    <DOMFrame index="5" duration="8"><elements>{green}</elements></DOMFrame>
    <DOMFrame index="13" duration="2"><elements/></DOMFrame></frames></DOMLayer>
    <DOMLayer name="循环符号"><frames><DOMFrame index="0" duration="15"><elements>{graphic}</elements></DOMFrame></frames></DOMLayer>
    </layers></DOMTimeline>"""
    symbol = f"""<DOMSymbolItem><timeline><DOMTimeline><layers><DOMLayer><frames>
    <DOMFrame index="0" duration="3"><elements>{red}</elements></DOMFrame>
    <DOMFrame index="3" duration="3"><elements>{blue}</elements></DOMFrame>
    </frames></DOMLayer></layers></DOMTimeline></timeline></DOMSymbolItem>"""
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr("DOMDocument.xml", animate_xml(scene).replace("<timelines>", marker + "<timelines>"))
        archive.writestr("LIBRARY/循环.xml", symbol)

    row = asset(path)
    support = MediaSupport(tmp_path / "index")
    assert support.animate_frames(row, scene=0, cached_only=True) == {"frames": None}
    assert support.animate_frames(row, scene=0) == {"frames": [0, 5, 13]}
    with pytest.raises(DesignPreviewUnavailable, match="没有保存关键帧"):
        support.poster(row, document_page=0, document_frame=4)
    with pytest.raises(ValueError, match="关键帧编号"):
        support.poster(row, document_frame=5)
    keyframes = [support.poster(row, document_page=0, document_frame=frame) for frame in (0, 5, 13)]
    assert len(set(keyframes)) == 3
    with Image.open(keyframes[0]) as initial, Image.open(keyframes[1]) as changed, Image.open(keyframes[2]) as looped:
        assert initial.getpixel((25, 20))[0] > 200
        assert changed.getpixel((25, 20))[2] > 220 and changed.getpixel((102, 20))[1] > 150
        assert looped.getpixel((25, 20))[0] > 200 and min(looped.getpixel((102, 20))) > 245
    path.unlink()
    assert support.animate_frames(row, scene=0, cached_only=True) == {"frames": [0, 5, 13]}
    assert all(file.is_file() for file in keyframes)
