import base64
import gzip
import io
import sqlite3
import struct
from pathlib import Path
from zipfile import ZipFile

from PIL import Image
from psd_tools import PSDImage
import pytest

from blend_previews import blend_preview_image, read_blend_preview
from design_previews import DesignPreviewUnavailable, bind_project_previews, design_details, ps_preview
from glb_materials import BaseColor
from media_support import MediaSupport
from mesh_previews import load_mesh, mesh_image
from mesh_raster import render_materials
from server import file_kind
from source_identity import source_identity


def asset(path):
    return {"path": str(path), "ext": path.suffix[1:], "kind": file_kind(path.suffix)}


@pytest.mark.parametrize("extension,member", [("xd", "preview.png"), ("fig", "thumbnail.png")])
def test_design_archive_displays_its_saved_preview(tmp_path, extension, member):
    path = tmp_path / f"界面.{extension}"
    png = io.BytesIO()
    Image.new("RGB", (123, 72), "purple").save(png, "PNG")
    with ZipFile(path, "w") as archive:
        archive.writestr(member, png.getvalue())
    row = asset(path)
    support = MediaSupport(tmp_path / "index")
    with Image.open(support.poster(row, grid=True)) as preview:
        assert preview.size == (123, 72)
    assert support.metadata(row)["preview_width"] == 123


def test_cinema4d_cover_uses_only_the_header_preview_record(tmp_path):
    path = tmp_path / "立体场景.c4d"
    jpeg = io.BytesIO()
    Image.new("RGB", (130, 80), "darkorange").save(jpeg, "JPEG")
    payload = jpeg.getvalue()
    header = b"QC4DC4D6" + bytes.fromhex("00005a4600010001adeb00000000010001adc8000000020f00005a461500150181")
    path.write_bytes(header + struct.pack(">I", len(payload)) + payload + "场景".encode("utf-8"))
    row = asset(path)
    support = MediaSupport(tmp_path / "index")
    with Image.open(support.poster(row)) as preview:
        assert preview.size == (130, 80)
        assert preview.getpixel((65, 40))[0] > 220
    assert support.metadata(row)["preview_width"] == 130

    missing = tmp_path / "损坏封面.c4d"
    missing.write_bytes(header[:-1] + b"\x00" + struct.pack(">I", len(payload)) + payload)
    assert design_details(asset(missing)) == {}
    with pytest.raises(DesignPreviewUnavailable, match="没有可读取的内嵌封面"):
        support.poster(asset(missing))


def indesign_fixture(path, xml):
    master = bytearray(4096)
    master[:16] = bytes.fromhex("0606edf5d81d46e5bd31efe7fe74b71d")
    master[280:284] = (2).to_bytes(4, "little")
    marker = bytes.fromhex("de39397951884b6c8e63eef8aee0dd38")
    footer = bytes.fromhex("fdcedb70f7864b4fa4d3c728b3417106")
    header_tail = struct.pack("<4I", 1, 0, len(xml) + 4, 0)
    original = master * 2 + marker + header_tail + struct.pack("<I", len(xml)) + xml + footer + header_tail
    path.write_bytes(original)
    return original


@pytest.mark.parametrize("extension", ["indd", "indt"])
def test_indesign_uses_its_active_document_preview(tmp_path, extension):
    path = tmp_path / f"宣传册.{extension}"
    jpeg = io.BytesIO()
    Image.new("RGB", (80, 100), "purple").save(jpeg, "JPEG")
    picture = base64.b64encode(jpeg.getvalue())
    xml = (b'<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/" '
           b'xmlns:g="http://ns.adobe.com/xap/1.0/g/img/">'
           b'<g:image>' + picture + b'</g:image></x:xmpmeta><?xpacket end="w"?>')
    original = indesign_fixture(path, xml)
    support = MediaSupport(tmp_path / "index")
    with Image.open(support.poster(asset(path))) as preview:
        assert preview.size == (80, 100)
    assert support.metadata(asset(path))["preview_height"] == 100
    assert path.read_bytes() == original


def test_idml_links_resolve_against_the_index_and_version_the_poster(tmp_path):
    import json
    from idml_links import bind_idml_previews, idml_resource_uris

    document = tmp_path / "印刷品" / "册.idml"
    document.parent.mkdir()
    author = "file:/Volumes/Studio/Links/首图%201.png"
    relative = "../公共素材/图%202.png"
    unsupported = "https://example.com/远程图.png"
    with ZipFile(document, "w") as archive:
        archive.writestr("Spreads/Spread_1.xml", f'<Spread><Image><Link LinkResourceURI="{author}"/></Image>'
                         f'<Image LinkResourceURI="{relative}"/><Image href="{unsupported}"/>'
                         '<Image><Link StoredState="Embedded" LinkResourceURI="file:embedded.png"/></Image></Spread>')
    refs = idml_resource_uris(document)
    assert refs == sorted([author, relative])
    primary = str(document.parent / "Links" / "首图 1.png")
    fallback = str(document.parent / "首图 1.png")
    shared = str(tmp_path / "公共素材" / "图 2.png")
    media = MediaSupport(tmp_path / "index")
    row = {"path": str(document), "ext": "idml", "kind": "project", "modified": 100.0, "size": document.stat().st_size}
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE roots(id INTEGER, path TEXT);
            CREATE TABLE files(id INTEGER, root INTEGER, path TEXT, modified REAL, size INTEGER, source_identity TEXT, missing INTEGER);
            CREATE TABLE idml_dependencies(asset INTEGER, modified REAL, size INTEGER, identity TEXT, uris TEXT);
        """)
        db.execute("INSERT INTO roots VALUES(1,?)", (str(tmp_path),))
        db.executemany("INSERT INTO files VALUES (?,?,?,?,?,?,0)", [
            (1, 1, str(document), 100.0, row["size"], "idml"),
            (2, 1, fallback, 100.0, 10, "cover"),
            (3, 2, shared, 100.0, 20, "second"),
        ])
        bind_idml_previews(db, [row])
        assert row["idml_references_pending"]
        assert media.poster_path(row) != media.poster_path(row, legacy_poster=True)
        db.execute("INSERT INTO idml_dependencies VALUES(1,100.0,?,'idml',?)", (row["size"], json.dumps(refs)))
        bind_idml_previews(db, [row], for_render=True)
        assert row["idml_linked_assets"]["files"] == {author: (fallback, 100.0, 10, "cover")}
        assert row["idml_resource_watch"]["印刷品/Links/首图 1.png"] is None
        first = media.poster_path(row, document_page=1)
        db.execute("INSERT INTO files VALUES(4,1,?,100.0,10,'packaged',0)", (primary,))
        bind_idml_previews(db, [row], for_render=True)
        assert row["idml_linked_assets"]["files"][author][0] == primary
        second = media.poster_path(row, document_page=1)
        adobe_second = media.generated_document_path(row)
        assert first != second
        db.execute("UPDATE files SET modified=110.0,source_identity='replaced' WHERE id=4")
        bind_idml_previews(db, [row], for_render=True)
        assert media.poster_path(row, document_page=1) != second
        assert media.generated_document_path(row) != adobe_second
        db.execute("UPDATE files SET modified=110.0 WHERE id=1")
        bind_idml_previews(db, [row])
        assert row["idml_references_pending"] and "idml_revision" not in row


def test_indesign_paginates_saved_page_images_and_upgrades_cached_metadata(tmp_path):
    path = tmp_path / "印刷稿.indd"
    entries = []
    for number, color in ((2, "blue"), (1, "red")):
        with io.BytesIO() as png:
            Image.new("RGB", (90, 60), color).save(png, "PNG")
            payload = base64.b64encode(png.getvalue())
        entries.append(f'<r:li><p:PageNumber>{number}</p:PageNumber><g:image>'.encode() + payload + b'</g:image></r:li>')
    header = (b'<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/" '
              b'xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmlns:p="http://ns.adobe.com/xap/1.0/t/pg/" '
              b'xmlns:g="http://ns.adobe.com/xap/1.0/g/img/" xmlns:r="http://www.w3.org/1999/02/22-rdf-syntax-ns#">')
    xml = header + b'<xmp:PageInfo><r:Seq>' + b"".join(entries) + b'</r:Seq></xmp:PageInfo></x:xmpmeta><?xpacket end="w"?>'
    original = indesign_fixture(path, xml)
    support = MediaSupport(tmp_path / "index")
    stat = path.stat()
    row = {**asset(path), "size": stat.st_size, "modified": stat.st_mtime}
    existing = {"design_schema": 1, "preview_width": 90, "preview_height": 60}
    support.save_metadata(support.folder(row), existing)
    assert support.cached_metadata(row, allow_legacy=True) == existing
    assert support.metadata(row)["preview_page_count"] == 2
    for index, channel in ((0, 0), (1, 2)):
        preview = support.poster(row, document_page=index)
        assert preview.name == ("poster.jpg" if index == 0 else "page-1.jpg")
        with Image.open(preview) as image:
            assert image.size == (90, 60) and image.getpixel((10, 10))[channel] > 245
    with pytest.raises(ValueError, match="页码"):
        support.poster(row, document_page=2)
    assert path.read_bytes() == original
    path.unlink()
    assert support.cached_metadata(row)["preview_page_count"] == 2
    assert support.poster_path(row, document_page=1).is_file()


def test_after_effects_binds_prores_mov_and_prefers_explicit_mp4(tmp_path):
    project = tmp_path / "片头.aep"
    project.write_bytes(b"AE project")
    paths = [tmp_path / (project.name + ".preview." + ext) for ext in ("MXF", "MOV", "mp4")]
    support = MediaSupport(tmp_path / "index")
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE files(path TEXT PRIMARY KEY, size INT, modified REAL, source_identity TEXT, missing INT)")
        revisions = []
        for path in paths:
            path.write_bytes(b"movie")
            status = path.stat()
            db.execute("INSERT INTO files VALUES (?,?,?,?,0)", (str(path), status.st_size, status.st_mtime, source_identity(status)))
            row = asset(project)
            bind_project_previews(db, (row,))
            playback = support.project_video(row)
            assert playback and playback["ext"] == path.suffix.lower()[1:] and playback["path"] == str(path)
            revisions.append(row["project_preview_revision"])
        assert len(set(revisions)) == len(paths)


@pytest.mark.parametrize("extension", ("obj", "stl", "ply", "glb"))
def test_mesh_posters_cache_metadata_and_separate_views(tmp_path, extension):
    from trimesh.creation import box

    specimen = box(extents=(3, 2, 1))
    path = tmp_path / f"网格.{extension}"
    specimen.export(path)
    original = path.read_bytes()
    row = asset(path)
    support = MediaSupport(tmp_path / "index")
    assert row["kind"] == "project"
    cover = support.poster(row, grid=True)
    assert cover.is_file()
    assert support.cached_metadata(row)["mesh_triangles"] == 12
    rotated = support.poster(row, mesh_view=1)
    assert rotated != cover and rotated.read_bytes() != cover.read_bytes()
    with pytest.raises(ValueError, match="视角"):
        support.poster(row, mesh_view=-1)
    assert path.read_bytes() == original


def test_ply_rejects_oversized_element_declaration(tmp_path):
    model = tmp_path / "过大.ply"
    model.write_bytes(b"ply\nformat ascii 1.0\nelement vertex 500000000\nend_header\n")
    with pytest.raises(ValueError, match="PLY 几何"):
        load_mesh(model, "ply")


def test_glb_preserves_embedded_base_color_in_cover_and_rotated_view(tmp_path):
    import numpy as np
    from trimesh import Trimesh
    from trimesh.visual.material import PBRMaterial
    from trimesh.visual.texture import TextureVisuals

    texture = np.zeros((8, 8, 4), dtype=np.uint8)
    texture[:, :4] = (255, 0, 0, 255)
    texture[:, 4:] = (0, 0, 255, 255)
    visual = TextureVisuals(uv=[[0, 0], [1, 0], [1, 1], [0, 1]], material=PBRMaterial(
        baseColorTexture=Image.fromarray(texture), doubleSided=True,
    ))
    mesh = Trimesh(vertices=[[-1, -1, 0], [1, -1, 0], [1, 1, 0], [-1, 1, 0]],
                   faces=[[0, 1, 2], [0, 2, 3]], visual=visual, process=False)
    path = tmp_path / "双色.glb"
    original = mesh.export(file_type="glb")
    path.write_bytes(original)
    frames = []
    for angle in (0, 1):
        image, _ = mesh_image(path, "glb", 144, angle)
        with image:
            pixels = np.array(image, dtype=np.int16)
            assert np.count_nonzero(pixels[:, :, 0] > pixels[:, :, 2] + 100) > 100
            assert np.count_nonzero(pixels[:, :, 2] > pixels[:, :, 0] + 100) > 100
            frames.append(image.tobytes())
    assert frames[0] != frames[1] and path.read_bytes() == original


def test_glb_texture_mask_exposes_the_surface_behind():
    import numpy as np

    vertices = np.array([[-12, -12, 0], [12, -12, 0], [0, 12, 0]])
    face = np.array([[0, 1, 2]])
    uv = np.array([[0, 0.5], [1, 0.5], [0.5, 0.5]])
    front = BaseColor(texture=np.array([[[0, 255, 0, 0], [0, 255, 0, 255]]], dtype=np.uint8),
                      cutoff=0.5, unlit=True)
    back = BaseColor(factor=(1, 0, 0, 1), unlit=True)
    with render_materials([(vertices + [0, 0, 1], face, front, uv, None),
                           (vertices, face, back, None, None)], 64, 1) as image:
        assert image.getpixel((29, 32)) == (255, 0, 0)
        assert image.getpixel((35, 32)) == (0, 255, 0)


def test_photoshop_composite_and_oversized_psb_embedded_preview(tmp_path):
    psd = PSDImage.new("RGB", (360, 200), color=(120, 60, 39))
    support = MediaSupport(tmp_path / "index")
    for extension, version in (("psd", 1), ("psb", 2), ("pdd", 1)):
        path = tmp_path / f"稿件.{extension}"
        psd._record.header.version = version
        psd.save(path)
        before = path.read_bytes()
        row = asset(path)
        details = support.metadata(row)
        assert (details["width"], details["height"], details["bit_depth"]) == (360, 200, 8)
        with Image.open(support.poster(row)) as image:
            assert image.size == (360, 200) and image.getpixel((10, 10))[0] > 100
        assert path.read_bytes() == before

    jpeg = io.BytesIO()
    Image.new("RGB", (30, 18), (42, 96, 131)).save(jpeg, "JPEG")
    thumb = struct.pack(">IIIIIIHH", 1, 30, 18, 92, 1656, len(jpeg.getvalue()), 24, 1) + jpeg.getvalue()
    resources = b"8BIM\x04\x0c\0\0" + len(thumb).to_bytes(4, "big") + thumb + b"\0" * (len(thumb) % 2)
    large = tmp_path / "含内嵌预览.psb"
    large.write_bytes(struct.pack(">4sH6xHIIHH", b"8BPS", 2, 3, 20_000, 35_000, 8, 3)
                      + bytes(4) + len(resources).to_bytes(4, "big") + resources)
    with ps_preview(large, 512) as image:
        assert image.size == (30, 18)


@pytest.mark.parametrize("resource,compression", [(1033, 0), (1033, 1), (1036, 0)])
def test_photoshop_legacy_preview_preserves_channels_and_padded_rows(tmp_path, resource, compression):
    color = (20, 65, 220) if resource == 1033 else (220, 65, 20)
    if compression:
        encoded = io.BytesIO()
        Image.new("RGB", (3, 2), color).save(encoded, "JPEG", quality=100)
        pixels = encoded.getvalue()
    else:
        pixels = (bytes(color) * 3 + bytes(3)) * 2
    payload = struct.pack(">IIIIIIHH", compression, 3, 2, 12, 24, len(pixels), 24, 1) + pixels
    resources = struct.pack(">4sH2xI", b"8BIM", resource, len(payload)) + payload + bytes(len(payload) % 2)
    path = tmp_path / "遗留封面.psb"
    path.write_bytes(struct.pack(">4sH6xHIIHHII", b"8BPS", 2, 3, 20_000, 35_000, 8, 3, 0, len(resources)) + resources)
    for extent in (512, 1600):
        with ps_preview(path, extent) as image:
            assert image.size == (3, 2)
            assert image.getpixel((2, 1)) == pytest.approx((220, 65, 20), abs=3)


@pytest.mark.parametrize("version,depth,compression", [(1, 8, 0), (2, 16, 1), (2, 32, 2), (1, 16, 3)])
def test_photoshop_saved_composite_skips_layer_payload(tmp_path, monkeypatch, version, depth, compression):
    from psd_tools.constants import Compression, Tag
    from psd_tools.psd.layer_and_mask import LayerRecords
    from psd_tools.psd.tagged_blocks import TaggedBlock

    import design_previews

    path = tmp_path / ("透明设计稿.psd" if version == 1 else "透明设计稿.psb")
    document = PSDImage.new("RGBA", (160, 128), depth=depth, color=(0, 0, 0, 0))
    document._record.header.version = version
    document.create_pixel_layer(Image.new("RGBA", (70, 48), (55, 95, 120, 177)), top=8, left=9)
    document.save(io.BytesIO())
    record = document._record
    section = record.layer_and_mask_information
    if depth == 32:
        tag = Tag.SAVING_MERGED_TRANSPARENCY32
        section.tagged_blocks[tag] = TaggedBlock(b"8BIM", tag)
    else:
        section.layer_info.layer_count = -abs(section.layer_info.layer_count)
    pack = {8: "B", 16: ">H", 32: ">f"}[depth]
    max_sample = {8: 255, 16: 65535, 32: 1.0}[depth]
    planes = [struct.pack(pack, max_sample) * (160 * 128) for _ in range(3)]
    planes.append((bytes(depth // 8) * 40 + struct.pack(pack, max_sample) * 120) * 128)
    record.image_data.compression = Compression(compression)
    record.image_data.set_data(planes, record.header)
    with path.open("wb") as stream:
        record.write(stream)
    reference = PSDImage.open(path).topil()
    assert reference is not None and reference.mode == "RGBA" and reference.getpixel((0, 0))[3] == 0

    def reject_layers(*args, **kwargs):
        pytest.fail("读取已保存的合成图不应解析图层记录")

    monkeypatch.setattr(LayerRecords, "read", reject_layers)
    monkeypatch.setattr(design_previews, "PSD_COMPOSITE_BYTES", 1)
    with reference, ps_preview(path, 1600) as actual:
        assert actual.mode == reference.mode and actual.tobytes() == reference.tobytes()


@pytest.mark.parametrize("version,depth,compression", [(1, 1, 0), (1, 1, 1), (2, 16, 1), (2, 32, 2),
                                                     (1, 8, 3), (2, 16, 3), (2, 32, 3)])
def test_photoshop_large_canvas_samples_all_compressions(tmp_path, monkeypatch, version, depth, compression):
    import numpy as np
    from psd_tools.constants import Compression

    import photoshop_layers

    width, height = 283, 139
    mode = "1" if depth == 1 else "RGB"
    document = PSDImage.new(mode, (width, height), depth=depth)
    record = document._record
    record.header.version = version
    y, x = np.indices((height, width))
    channels = [(x * (n + 1) + y * (n + 3)) % 256 for n in range(record.header.channels)]
    if depth == 1:
        planes = [np.packbits(plane > 127, axis=1).tobytes() for plane in channels]
    elif depth == 32:
        planes = [(plane / 256).astype(">f4").tobytes() for plane in channels]
    else:
        scale = 257 if depth == 16 else 1
        planes = [(plane * scale).astype(f">u{depth // 8}").tobytes() for plane in channels]
    record.image_data.compression = Compression(compression)
    record.image_data.set_data(planes, record.header)
    path = tmp_path / ("大画布.psd" if version == 1 else "大画布.psb")
    with path.open("wb") as output:
        record.write(output)

    monkeypatch.setattr(photoshop_layers, "PSD_COMPOSITE_PIXELS", 1)
    with document.topil() as reference, ps_preview(path, 24) as preview:
        assert preview.size == (48, 23)
        cols = (np.arange(48) * 2 + 1) * width // 96
        rows = (np.arange(23) * 2 + 1) * height // 46
        assert np.array_equal(np.asarray(reference)[np.ix_(rows, cols)], np.asarray(preview))


@pytest.mark.parametrize("compression", [0, 1, 2, 3])
def test_photoshop_large_canvas_rejects_truncated_composite(tmp_path, monkeypatch, compression):
    from psd_tools.constants import Compression

    import design_previews
    import photoshop_layers

    document = PSDImage.new("RGB", (200, 90), color=(180, 48, 16))
    record = document._record
    planes = record.image_data.get_data(record.header)
    record.image_data.compression = Compression(compression)
    record.image_data.set_data(planes, record.header)
    file = io.BytesIO()
    record.write(file)
    path = tmp_path / "缺数据的画布.psd"
    path.write_bytes(file.getvalue()[:-10])
    monkeypatch.setattr(photoshop_layers, "PSD_COMPOSITE_PIXELS", 1)
    monkeypatch.setattr(design_previews, "PSD_COMPOSITE_BYTES", 1)
    with pytest.raises(DesignPreviewUnavailable):
        ps_preview(path, 24)


@pytest.mark.parametrize("extension,version", [("psd", 1), ("psb", 2), ("pdd", 1), ("psdt", 1)])
def test_photoshop_layers_keep_stack_order_and_cache_transparent_pixels(tmp_path, monkeypatch, extension, version):
    from psd_tools.psd.layer_and_mask import ChannelDataList
    from psd_tools.psd.image_data import ImageData

    psd = PSDImage.new("RGB", (100, 64), color=(120, 60, 39))
    psd._record.header.version = version
    background = psd.create_pixel_layer(Image.new("RGB", (100, 64), "navy"))
    background.name = "底板"
    group = psd.create_group()
    group.name = "角标"
    hidden = group.create_pixel_layer(Image.new("RGBA", (32, 20), (50, 10, 190, 140)))
    hidden.name = "半透明标记"
    hidden.visible = False
    path = tmp_path / f"设计稿.{extension}"
    psd.save(path)
    stat = path.stat()
    row = {**asset(path), "modified": stat.st_mtime, "size": stat.st_size, "source_identity": source_identity(stat)}
    original = path.read_bytes()
    support = MediaSupport(tmp_path / "index")

    def reject_composite(*args, **kwargs):
        pytest.fail("读取图层时不应加载合成像素")

    monkeypatch.setattr(ImageData, "read", reject_composite)
    opened_channels = []
    read_channels = ChannelDataList.read

    def observe_channels(source, channels):
        opened_channels.append([channel.length for channel in channels])
        return read_channels(source, channels)

    monkeypatch.setattr(ChannelDataList, "read", observe_channels)
    assert support.photoshop_preview(row, cached_only=True) == {"layers": None}
    layers = support.photoshop_preview(row)["layers"]
    assert not opened_channels
    assert [(x["name"], x["depth"], x["visible"]) for x in layers] == [
        ("角标", 0, True), ("半透明标记", 1, False), ("底板", 0, True),
    ]
    assert layers[0]["kind"] == "group" and layers[1]["kind"] == "pixel"
    selection = support.photoshop_preview(row, layer=1)
    assert len(opened_channels) == 1
    with Image.open(selection["path"]) as image:
        assert image.mode == "RGBA" and image.size == (32, 20)
        assert image.getpixel((12, 10)) == (50, 10, 190, 140)
    with pytest.raises(ValueError):
        support.photoshop_preview(row, layer=999)
    assert path.read_bytes() == original
    path.unlink()
    assert support.photoshop_preview(row, cached_only=True)["layers"] == layers
    assert support.photoshop_preview(row, layer=1, cached_only=True) == selection
    assert support.photoshop_preview(row, layer=2, cached_only=True) == {"path": None}


@pytest.mark.parametrize("depth", [16, 32])
def test_photoshop_layers_read_high_depth_tagged_records(tmp_path, depth):
    from psd_tools.constants import Tag
    from psd_tools.psd.layer_and_mask import LayerInfo, LayerInfoBlock

    document = PSDImage.new("RGB", (40, 32), depth=depth)
    document._record.header.version = 2
    document.create_pixel_layer(Image.new("RGBA", (12, 8), (63, 93, 135, 171))).name = "高位深图层"
    document.save(io.BytesIO())
    sections = document._record.layer_and_mask_information
    info = sections.layer_info
    sections.layer_info = LayerInfo()
    tag = Tag.LAYER_16 if depth == 16 else Tag.LAYER_32
    sections.tagged_blocks.set_data(tag, info.layer_count, info.layer_records, info.channel_image_data)
    assert isinstance(sections.tagged_blocks.get_data(tag), LayerInfoBlock)
    path = tmp_path / f"高位深{depth}.psb"
    with path.open("wb") as file:
        document._record.write(file)
    support = MediaSupport(tmp_path / "index")
    row = asset(path)
    assert support.photoshop_preview(row)["layers"][0]["name"] == "高位深图层"
    with Image.open(support.photoshop_preview(row, layer=0)["path"]) as rendered:
        assert rendered.size == (12, 8)
        assert all(abs(value - expected) <= 1 for value, expected in zip(rendered.getpixel((5, 4)), (63, 93, 135, 171)))


def test_embedded_design_previews_and_project_companion(tmp_path):
    image = io.BytesIO()
    Image.new("RGBA", (150, 80), (20, 90, 156, 255)).save(image, "PNG")
    support = MediaSupport(tmp_path / "index")
    for extension, member in (("kra", "mergedimage.png"), ("ora", "mergedimage.png"),
                              ("sketch", "previews/preview.png"), ("mogrt", "thumb.png")):
        path = tmp_path / f"设计.{extension}"
        with ZipFile(path, "w") as package:
            package.writestr(member, image.getvalue())
        row = asset(path)
        assert support.metadata(row)["preview_width"] == 150
        with Image.open(support.poster(row, grid=True)) as picture:
            assert picture.size == (150, 80)
    project = tmp_path / "可视.aep"
    project.write_bytes(b"fixture")
    Path(str(project) + ".preview.png").write_bytes(image.getvalue())
    with Image.open(support.poster(asset(project))) as picture:
        assert picture.size == (150, 80) and picture.getpixel((0, 0))[2] > 130


def test_aepx_and_compressed_premiere_project_structure(tmp_path):
    after_effects = tmp_path / "合成.aepx"
    after_effects.write_text(
        '<AfterEffectsProject><Item><string>主合成</string><cdta bdata="00"/></Item>'
        '<fileReference fullpath="D:/素材/标题.png"/></AfterEffectsProject>',
        encoding="utf-8",
    )
    assert design_details(asset(after_effects)) == {
        "composition_count": 1, "composition_names": ["主合成"], "source_count": 1,
        "project_sources": ["D:/素材/标题.png"],
    }
    premiere = tmp_path / "剪辑.prproj"
    premiere.write_bytes(gzip.compress(
        "<PremiereData><Sequence><Name>主序列</Name></Sequence><FilePath>素材.mov</FilePath></PremiereData>".encode("utf-8")
    ))
    result = design_details(asset(premiere))
    assert result["composition_names"] == ["主序列"] and result["project_sources"] == ["素材.mov"]


def test_after_effects_composition_browser_caches_only_opened_timelines(tmp_path):
    import py_aep

    project = py_aep.new().project
    main = project.root_folder.add_comp("主合成", 1920, 1080, 1, 12, 24)
    nested = project.root_folder.add_comp("嵌套合成", 720, 480, 1, 5, 30)
    nested.add_text("子合成文字")
    layer = main.add(nested)
    layer.in_point = 1.5
    layer.out_point = 4.5
    layer.enabled = False
    path = tmp_path / "片头.aep"
    project.save(path)
    initial = path.read_bytes()
    status = path.stat()
    row = {**asset(path), "modified": status.st_mtime, "size": status.st_size, "source_identity": source_identity(status)}
    support = MediaSupport(tmp_path / "index")
    catalog = support.after_effects_preview(row)["compositions"]
    assert {item["name"] for item in catalog} == {"主合成", "嵌套合成"}
    main_entry = next(item for item in catalog if item["name"] == "主合成")
    nested_entry = next(item for item in catalog if item["name"] == "嵌套合成")
    assert (main_entry["width"], main_entry["height"], main_entry["frame_rate"], main_entry["duration"]) == (1920, 1080, 24, 12)
    timeline = support.after_effects_preview(row, composition=main_entry["id"])["timeline"]
    entry, = timeline["layers"]
    assert (entry["in_point"], entry["out_point"], entry["enabled"]) == (1.5, 4.5, False)
    assert entry["source_composition"] == nested_entry["id"]
    assert path.read_bytes() == initial
    path.unlink()
    assert support.after_effects_preview(row, cached_only=True)["compositions"] == catalog
    assert support.after_effects_preview(row, composition=main_entry["id"], cached_only=True)["timeline"] == timeline
    assert support.after_effects_preview(row, composition=nested_entry["id"], cached_only=True) == {"timeline": None}


def test_project_poster_changes_with_indexed_sidecar_without_modifying_project(tmp_path):
    project = tmp_path / "动画.aep"
    project.write_bytes(b"aep-fixture")
    sidecar = tmp_path / "动画.aep.preview.png"
    support = MediaSupport(tmp_path / "index")
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE files(path TEXT PRIMARY KEY, size INT, modified REAL, source_identity TEXT, missing INT)")

        def current_row():
            row = asset(project)
            bind_project_previews(db, (row,))
            return row

        def replace_cover(width):
            Image.new("RGB", (width, 60), "purple").save(sidecar)
            status = sidecar.stat()
            db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,0)",
                       (str(sidecar), status.st_size, status.st_mtime, source_identity(status)))

        replace_cover(120)
        old = current_row()
        old_poster = support.poster(old)
        replace_cover(180)
        updated = current_row()
        assert updated["project_preview_revision"] != old["project_preview_revision"]
        new_poster = support.poster(updated)
        assert new_poster != old_poster
        with Image.open(new_poster) as image:
            assert image.width == 180

        db.execute("UPDATE files SET missing=1")
        deleted = current_row()
        assert deleted["project_preview_revision"] == ""
        with pytest.raises(DesignPreviewUnavailable):
            support.poster(deleted)
        assert project.read_bytes() == b"aep-fixture"


def test_mogrt_without_still_preview_extracts_only_its_motion_member(tmp_path):
    path = tmp_path / "动态.mogrt"
    with ZipFile(path, "w") as archive:
        archive.writestr("thumb.mp4", b"preview-fixture")
        archive.writestr("asset.aep", b"project-fixture")
    row = asset(path)
    support = MediaSupport(tmp_path / "index")
    assert design_details(row) == {"motion_preview": True}
    assert support.project_video(row, readable=False) is None
    playable = support.project_video(row)
    assert playable["kind"] == "video" and playable["ext"] == "mp4"
    assert Path(playable["path"]).read_bytes() == b"preview-fixture"
    assert support.project_video(row, readable=False) == playable
    assert not Path(playable["path"]).with_name("asset.aep").exists()


def test_blender_preview_uses_stored_rgba_orientation_and_records_project_format(tmp_path):
    pixel_rows = bytes((0, 0, 255, 255, 255, 0, 0, 255))
    support = MediaSupport(tmp_path / "index")
    for header, block, endian, version in (
        (b"BLENDER_V282", ">4si12x", ">", "2.82"),
        (b"BLENDER-v405", "<4si16x", "<", "4.5"),
        (b"BLENDER17-01v0503", "<4s12xq8x", "<", "5.3"),
    ):
        data = struct.pack(endian + "ii", 1, 2) + pixel_rows
        contents = header + struct.pack(block, b"REND", 2) + b"ok" + struct.pack(block, b"TEST", len(data)) + data
        path = tmp_path / f"场景-{version}.blend"
        path.write_bytes(contents if version != "2.82" else gzip.compress(contents))
        with blend_preview_image(path) as image:
            assert image.getpixel((0, 0)) == (255, 0, 0, 255)
            assert image.getpixel((0, 1)) == (0, 0, 255, 255)
        row = asset(path)
        detail = support.metadata(row)
        assert detail["blender_version"] == version and detail["preview_height"] == 2
        assert detail["project_compression"] == ("gzip" if version == "2.82" else "无")
        assert support.poster(row, grid=True).is_file()


def test_blender_oversized_scene_block_stops_before_reading_project_body(tmp_path):
    path = tmp_path / "异常场景.blend"
    path.write_bytes(b"BLENDER17-01v0503" + struct.pack("<4s12xq8x", b"REND", 1 << 42))
    with pytest.raises(ValueError, match="场景数据长度无效"):
        read_blend_preview(path, pixels=True)
