from io import BytesIO
from zipfile import ZipFile

from PIL import Image
import numpy as np
import pytest
import server

from media_support import MediaSupport
from mesh_previews import load_mesh, mesh_details, mesh_image
from three_mf_previews import ThreeMFPreviewLimit, read_3mf


NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
MATERIAL = "http://schemas.microsoft.com/3dmanufacturing/material/2015/02"
PRODUCTION = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
BOX = """
<vertices>
  <vertex x="0" y="0" z="0" /><vertex x="1" y="0" z="0" />
  <vertex x="1" y="1" z="0" /><vertex x="0" y="1" z="1" />
</vertices>"""


def model(resources, build="", unit="millimeter"):
    return f"""<model xmlns="{NS}" xmlns:m="{MATERIAL}" xmlns:p="{PRODUCTION}" unit="{unit}">
  <resources>{resources}</resources><build>{build}</build>
</model>"""


def package(path, model_xml, other=(), thumbnail=False):
    with ZipFile(path, "w") as archive:
        cover = ""
        if thumbnail:
            cover = """<Relationship Id="cover" Target="/preview.png"
                Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail" />"""
            data = BytesIO()
            Image.new("RGBA", (60, 36), (20, 200, 70, 180)).save(data, "PNG")
            archive.writestr("preview.png", data.getvalue())
        archive.writestr("_rels/.rels", f"""
            <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
              {cover}
              <Relationship Id="root" Target="/3D/Assembly%20A.model"
                  Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel" />
            </Relationships>""")
        archive.writestr("3D/Assembly A.model", model_xml)
        for name, payload in other:
            archive.writestr(name, payload)


def test_threemf_loads_build_instances_and_materials_across_package_parts(tmp_path):
    mesh = f'<object id="9" pid="1" pindex="0"><mesh>{BOX}<triangles><triangle v1="0" v2="1" v3="2"/>\n' \
           '<triangle v1="0" v2="2" v3="3" pid="2" p1="0" p2="1" p3="2"/></triangles></mesh></object>'
    part = model('''<basematerials id="1"><base displaycolor="#FB3B29" name="橙红"/></basematerials>
      <m:colorgroup id="2"><m:color color="#0088FF"/><m:color color="#00BBFF"/><m:color color="#12FA55"/></m:colorgroup>'''
                 + mesh, unit="inch")
    assembly = '''<object id="3"><components><component objectid="9" p:path="/3D/Parts/Body.model"
        transform="-1 0 0 0 1 0 0 0 1 45 0 0"/></components></object>'''
    builds = '<item objectid="3"/><item objectid="3" transform="1 0 0 0 1 0 0 0 1 40 0 0"/>'
    path = tmp_path / "生产模板.3mf"
    package(path, model(assembly, builds), [("3D/Parts/Body.model", part)], thumbnail=True)
    original = path.read_bytes()
    vertices, faces = load_mesh(path, "3mf")
    assert faces.tolist() == [[0, 2, 1], [0, 3, 2], [4, 6, 5], [4, 7, 6]]
    assert np.isclose(vertices[1, 0], 19.6)
    assert np.allclose(vertices[4] - vertices[0], (40, 0, 0))
    assert mesh_details(path, "3mf") == {"mesh_vertices": 8, "mesh_triangles": 4}
    support = MediaSupport(tmp_path / "index")
    source = path.stat()
    row = {"path": str(path), "kind": "project", "ext": "3mf", "size": source.st_size, "modified": source.st_mtime}
    with Image.open(support.poster(row, grid=True)) as cover:
        assert cover.size == (60, 36)
    home = support.poster(row).read_bytes()
    angled = support.poster(row, mesh_view=1).read_bytes()
    assert home != angled and path.read_bytes() == original
    path.rename(tmp_path / "离线.3mf")
    assert support.poster(row, mesh_view=1).read_bytes() == angled


def test_threemf_reads_embedded_png_coordinates_and_bounds_mesh(tmp_path):
    pattern = BytesIO()
    Image.new("RGB", (2, 2), (214, 52, 80)).save(pattern, "PNG")
    resources = f"""<m:texture2d id="1" path="/3D/textures/Cloth.png" contenttype="image/png" tilestylev="clamp"/>
    <m:texture2dgroup id="2" texid="1"><m:tex2coord u="0" v="0"/><m:tex2coord u="0.25" v="0.75"/>
        <m:tex2coord u="1" v="0.5"/></m:texture2dgroup>
    <object id="3"><mesh>{BOX}<triangles><triangle v1="0" v2="1" v3="2" pid="2" p1="0" p2="1" p3="2"/>
        </triangles></mesh></object>"""
    path = tmp_path / "贴图.3mf"
    package(path, model(resources, '<item objectid="3"/>'), [("3D/textures/Cloth.png", pattern.getvalue())])
    parts, metadata = read_3mf(path, max_triangles=1, max_vertices=4)
    assert metadata["mesh_triangles"] == 1
    _, _, style, uv, _ = parts[0]
    assert style.wrap == (10497, 33071)
    assert style.texture[0, 0].tolist() == [214, 52, 80, 255]
    assert np.allclose(uv, [[0, 1], [0.25, 0.25], [1, 0.5]])
    with pytest.raises(ThreeMFPreviewLimit):
        read_3mf(path, max_triangles=1, max_vertices=3)
    image, _ = mesh_image(path, "3mf", 200)
    with image:
        pixels = np.asarray(image)
        assert ((pixels[:, :, 0] > 120) & (pixels[:, :, 1] < 90)).sum() > 500


@pytest.mark.parametrize("reference", ["../outside.model", "https://example.net/model"])
def test_threemf_rejects_components_outside_the_package(tmp_path, reference):
    path = tmp_path / "错误路径.3mf"
    resources = f'<object id="1"><components><component objectid="1" p:path="{reference}"/></components></object>'
    package(path, model(resources, '<item objectid="1"/>'))
    with pytest.raises(ValueError, match="包内路径"):
        read_3mf(path, max_triangles=100, max_vertices=100)


def test_existing_3mf_is_reclassified_without_rescanning(tmp_path, monkeypatch):
    path = tmp_path / "旧素材"
    path.mkdir()
    (path / "打印模具.3mf").touch()
    monkeypatch.setattr(server, "DATA", tmp_path / "index")
    server.initialize()
    assert server.scan(path) == 1
    with server.db() as db:
        db.execute("UPDATE files SET kind='other', tags='常用', favorite=1 WHERE ext='3mf'")
        before = tuple(db.execute("SELECT id,path,tags,favorite FROM files WHERE ext='3mf'").fetchone())
        db.execute("DELETE FROM catalog_schema WHERE version=17")
    server.initialize()
    with server.db() as db:
        after = db.execute("SELECT id,path,tags,favorite FROM files WHERE ext='3mf' AND kind='project'").fetchone()
    assert tuple(after) == before


@pytest.mark.parametrize("base", [True, False])
def test_threemf_composites_texture_layers_on_solid_color(tmp_path, base):
    def texture(color):
        output = BytesIO()
        Image.new("RGBA", (2, 2), color).save(output, "PNG")
        return output.getvalue()

    color = ('<basematerials id="1"><base name="蓝" displaycolor="#0000FF"/></basematerials>' if base else
             '<m:colorgroup id="1"><m:color color="#0000FF"/></m:colorgroup>')
    uv = '<m:tex2coord u="0" v="0"/><m:tex2coord u="1" v="0"/><m:tex2coord u="0" v="1"/>'
    resources = color + f"""
    <m:texture2d id="2" path="/a.png"/><m:texture2d id="3" path="/b.png"/>
    <m:texture2dgroup id="4" texid="2">{uv}</m:texture2dgroup>
    <m:texture2dgroup id="5" texid="3">{uv}</m:texture2dgroup>
    <m:multiproperties id="6" pids="1 4 5">
        <m:multi pindices="0 0 0"/><m:multi pindices="0 1 1"/><m:multi pindices="0 2 2"/>
    </m:multiproperties>
    <object id="7"><mesh>{BOX}<triangles>
        <triangle v1="0" v2="1" v3="2" pid="6" p1="0" p2="1" p3="2"/>
    </triangles></mesh></object>"""
    path = tmp_path / "叠加贴图.3mf"
    package(path, model(resources, '<item objectid="7"/>'),
            [("a.png", texture((255, 0, 0, 128))), ("b.png", texture((0, 255, 0, 0)))])
    parts, _ = read_3mf(path, max_triangles=10, max_vertices=10)
    _, _, style, coords, _ = parts[0]
    assert style.texture[0, 0].tolist() == [188, 0, 187, 255]
    assert np.array_equal(coords, [[0, 1], [1, 1], [0, 0]])
