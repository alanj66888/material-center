import pytest

from fcpxml import inspect_project, project_summary
from media_support import MediaSupport


DOCUMENT = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.13">
  <resources>
    <format id="format" name="FFVideoFormat1080p2997"/>
    <asset id="source" name="素材">
      <media-rep kind="proxy-media" src="file:///share/proxy.mov"/>
      <media-rep kind="original-media" src="file://NAS/Library/%E5%8E%9F%E7%89%87.mov"/>
    </asset>
    <media id="compound" name="片头">
      <sequence format="format" duration="4s"><spine><asset-clip ref="source" duration="4s"/></spine></sequence>
    </media>
    <media id="angles" name="拍摄">
      <multicam format="format">
        <mc-angle name="A" angleID="a"><asset-clip ref="source" duration="5s"/></mc-angle>
        <mc-angle name="B" angleID="b"><asset-clip ref="source" duration="5s"/></mc-angle>
      </multicam>
    </media>
  </resources>
  <library><event name="素材"><project name="中文项目">
    <sequence format="format" tcStart="3600s" duration="9s">
      <spine>
        <ref-clip ref="compound" offset="3600s" start="1s" duration="3s">
          <marker start="2s" value="校对" completed="0" note="时间线中的待办"/>
          <audio ref="source" lane="-1" offset="2s" duration="2s" role="dialogue"/>
          <title name="标题" lane="1" offset="2s" start="500s" duration="1s">
            <chapter-marker start="7203/2s" value="片头结束"/>
          </title>
        </ref-clip>
        <mc-clip ref="angles" offset="3603s" duration="3s">
          <mc-source angleID="a" srcEnable="audio"/><mc-source angleID="b" srcEnable="video"/>
        </mc-clip>
        <asset-clip ref="source" duration="3s"><timeMap><timept time="0s" value="2s"/></timeMap></asset-clip>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>"""


def test_fcpxml_reads_rational_time_compound_angles_and_local_file_references(tmp_path):
    file = tmp_path / "中文项目.fcpxml"
    file.write_text(DOCUMENT, encoding="utf-8")
    checkpoint = lambda: None
    catalogue = inspect_project(file, None, checkpoint)
    assert [(item["name"], item["category"]) for item in catalogue] == [
        ("中文项目", None), ("片头", "复合片段"), ("拍摄 / A", "机位"), ("拍摄 / B", "机位"),
    ]
    timeline = inspect_project(file, 0, checkpoint)
    assert (timeline["width"], timeline["height"], timeline["frame_rate"]) == (1920, 1080, 29.97003)
    assert timeline["timecode_start"] == 3600 and timeline["duration"] == 9
    lanes = {track["label"]: track["items"] for track in timeline["tracks"]}
    main = lanes["主故事线"]
    assert [item["start"] for item in main] == [0, 3, 6]
    assert (main[0]["sequence"], main[1]["sequence"], main[2]["retimed"]) == (1, 3, True)
    assert lanes["连接 -1"][0]["role"] == "dialogue"
    assert lanes["连接 +1"][0]["type_name"] == "标题"
    assert [(marker["time"], marker["type_name"]) for marker in timeline["markers"]] == [(1, "待办"), (1.5, "章节")]
    assert timeline["markers"][0]["note"] == "时间线中的待办"
    angle = inspect_project(file, main[1]["sequence"], checkpoint)
    assert angle["tracks"][0]["items"][0]["path"] == "//NAS/Library/原片.mov"
    assert project_summary(file)["project_sources"] == ["//NAS/Library/原片.mov"]


def test_fcpxml_bundle_manifest_timeline_is_cached_without_reopening_original(tmp_path):
    bundle = tmp_path / "交接.fcpxmld"
    bundle.mkdir()
    manifest = bundle / "Info.fcpxml"
    manifest.write_text(DOCUMENT, encoding="utf-8")
    stat = manifest.stat()
    row = {"path": str(manifest), "ext": "fcpxml", "size": stat.st_size, "modified": stat.st_mtime}
    media = MediaSupport(tmp_path / "index")
    original = media.fcpxml_preview(row, sequence=0)
    assert original["timeline"] == inspect_project(bundle, 0, lambda: None)
    assert manifest.read_text(encoding="utf-8") == DOCUMENT
    manifest.unlink()
    assert media.fcpxml_preview(row, sequence=0, cached_only=True) == original
    assert media.fcpxml_preview(row, sequence=1, cached_only=True) == {"timeline": None}


@pytest.mark.parametrize("declaration", [
    '<!DOCTYPE fcpxml SYSTEM "http://localhost:1/test">',
    '<!DOCTYPE fcpxml [<!ENTITY label "替换项">]>',
])
def test_fcpxml_does_not_parse_external_dtd_or_entity_declarations(tmp_path, declaration):
    file = tmp_path / "bad.fcpxml"
    file.write_text(DOCUMENT.replace("<!DOCTYPE fcpxml>", declaration), encoding="utf-8")
    with pytest.raises(ValueError, match="实体声明"):
        inspect_project(file, None, lambda: None)
