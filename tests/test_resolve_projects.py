import struct
from zipfile import ZipFile

from PIL import Image
import pytest

from media_support import MediaSupport
from resolve_projects import inspect_project
from source_identity import source_identity


def resolve_fixture(path):
    timeline = "43d7e80f-a2c3-4330-acb8-10bbda8f87a6"
    member = "bbd7e80f-a2c3-4330-acb8-10bbda8f87a6"
    reference = bytes.fromhex("0000000c0053006500710052006500660000000a0000000048") + member.encode("utf-16-be")
    with ZipFile(path, "w") as archive:
        archive.writestr("project.xml", f"""<SM_Project><ProjectName>演示</ProjectName>
          <TimelineHandleVec><Element>{timeline}</Element></TimelineHandleVec>
          <Thumbnails><Element><BtThumnail><ImgWidth>2</ImgWidth><ImgHeight>1</ImgHeight>
          <Buffer>ff0000ff0000</Buffer></BtThumnail></Element></Thumbnails>
          <ListMgt::LmVersionTable /></SM_Project>""")
        archive.writestr("MediaPool/Master/MpFolder.xml", f"""<Sm2MpFolder><MediaVec><Element>
          <Sm2MpTimelineClip><TimelineSharedHandle><Sm2Timeline DbId="{timeline}">
          <Name>带时码的序列</Name><Sequence><Sm2Sequence><FieldsBlob>{reference.hex()}</FieldsBlob>
          <FrameRate>{struct.pack('<dd', 25, 0).hex()}</FrameRate>
          <Resolution>{struct.pack('>QQ', 1920, 1080).hex()}</Resolution>
          <MediaExtents>{struct.pack('<dd', 3600, 2).hex()}</MediaExtents>
          </Sm2Sequence></Sequence></Sm2Timeline></TimelineSharedHandle></Sm2MpTimelineClip>
          </Element></MediaVec></Sm2MpFolder>""")
        archive.writestr(f"SeqContainer/{member}.xml", """<Sm2SequenceContainer><VideoTrackVec><Element>
          <Sm2TiTrack><Items><Element><Sm2TiVideoClip><Name>片头</Name><Start>90025</Start><Duration>25</Duration>
          <MediaFilePath>/素材库/片头.mov</MediaFilePath><ListMgt::LmVersionTable />
          </Sm2TiVideoClip></Element></Items></Sm2TiTrack></Element></VideoTrackVec></Sm2SequenceContainer>""")


def test_resolve_reads_its_saved_cover_and_timeline_from_local_cache(tmp_path):
    source = tmp_path / "项目.drp"
    resolve_fixture(source)
    service = MediaSupport(tmp_path / "数据")
    stat = source.stat()
    row = {"path": str(source), "ext": "drp", "kind": "project", "size": stat.st_size,
           "modified": stat.st_mtime, "source_identity": source_identity(stat)}
    assert service.metadata(row)["composition_count"] == 1
    with Image.open(service.poster(row, grid=True)) as cover:
        assert cover.size == (2, 1)
        assert cover.getpixel((0, 0))[0] > 245
    catalogue = service.resolve_preview(row)
    assert catalogue == {"sequences": [{"id": 0, "name": "带时码的序列", "category": None}]}
    result = service.resolve_preview(row, sequence=0)
    timeline = result["timeline"]
    assert (timeline["width"], timeline["height"], timeline["frame_rate"], timeline["timecode_start"]) == (1920, 1080, 25, 3600)
    assert timeline["tracks"][0]["items"] == [{"name": "片头", "kind": "video", "start": 1, "end": 2,
                                              "path": "/素材库/片头.mov", "sequence": None}]
    source.rename(source.with_suffix(".offline"))
    assert service.resolve_preview(row, cached_only=True) == catalogue
    assert service.resolve_preview(row, sequence=0, cached_only=True) == result
    assert service.resolve_preview(row, sequence=1, cached_only=True) == {"timeline": None}


def test_resolve_rejects_document_type_declarations(tmp_path):
    source = tmp_path / "外部声明.drp"
    with ZipFile(source, "w") as archive:
        archive.writestr("project.xml", "<!DOCTYPE SM_Project SYSTEM 'external.xml'><SM_Project/>")
    with pytest.raises(ValueError, match="不支持的 XML 声明"):
        inspect_project(source, None, lambda: None)
