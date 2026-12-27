import gzip
import json
from pathlib import Path
import shutil
from subprocess import CompletedProcess
import time
from unittest.mock import patch

from PIL import Image
import pytest

from media_support import MediaSupport
from premiere import inspect_project, project_summary, read_project_xml


def project(tmp_path):
    path = tmp_path / "剪辑.prproj"
    xml = """
    <PremiereData Version="3">
      <Sequence ObjectUID="parent"><Name>正片</Name>
        <TrackGroups><TrackGroup><Second ObjectRef="1"/></TrackGroup></TrackGroups>
      </Sequence>
      <Sequence ObjectUID="nested"><Name>片头</Name></Sequence>
      <VideoTrackGroup ObjectID="1">
        <TrackGroup><Tracks><Track Index="0" ObjectURef="video"/></Tracks><FrameRate>10160640000</FrameRate></TrackGroup>
        <FrameRect>0,0,1920,1080</FrameRect>
      </VideoTrackGroup>
      <VideoClipTrack ObjectUID="video"><ClipTrack>
        <Track><IsLocked>true</IsLocked></Track>
        <ClipItems><TrackItems><TrackItem ObjectRef="2"/><TrackItem ObjectRef="7"/></TrackItems></ClipItems>
        <TransitionItems><TrackItems><TrackItem ObjectRef="6"/></TrackItems></TransitionItems>
      </ClipTrack></VideoClipTrack>
      <VideoClipTrackItem ObjectID="2"><ClipTrackItem>
        <TrackItem><End>508032000000</End></TrackItem><SubClip ObjectRef="3"/><IsMuted>true</IsMuted>
      </ClipTrackItem></VideoClipTrackItem>
      <SubClip ObjectID="3"><Name>片头</Name><Clip ObjectRef="4"/></SubClip>
      <VideoClip ObjectID="4"><Clip><Source ObjectRef="5"/><InPoint>254016000000</InPoint>
        <OutPoint>508032000000</OutPoint><PlaybackSpeed>0.5</PlaybackSpeed>
      </Clip></VideoClip>
      <VideoSequenceSource ObjectID="5"><SequenceSource><Sequence ObjectURef="nested"/></SequenceSource></VideoSequenceSource>
      <VideoTransitionTrackItem ObjectID="6"><TransitionTrackItem><DisplayName>交叉叠化</DisplayName>
        <TrackItem><Start>254016000000</Start><End>508032000000</End></TrackItem>
      </TransitionTrackItem></VideoTransitionTrackItem>
      <VideoClipTrackItem ObjectID="7"><ClipTrackItem>
        <TrackItem><Start>508032000000</Start><End>762048000000</End></TrackItem><SubClip ObjectRef="8"/>
      </ClipTrackItem></VideoClipTrackItem>
      <SubClip ObjectID="8"><Name>镜头</Name><Clip ObjectRef="9"/></SubClip>
      <VideoClip ObjectID="9"><Clip><Source ObjectRef="10"/></Clip></VideoClip>
      <VideoMediaSource ObjectID="10"><MediaSource><Media ObjectURef="footage"/></MediaSource></VideoMediaSource>
      <Media ObjectUID="footage"><FilePath>源素材.mov</FilePath></Media>
    </PremiereData>"""
    path.write_bytes(gzip.compress(xml.strip().encode("utf-8")))
    return path


def test_premiere_uses_references_for_nested_clips_transitions_and_source_paths(tmp_path):
    path = project(tmp_path)
    with patch("premiere.read_project_xml", wraps=read_project_xml) as read:
        assert project_summary(path)["project_sources"] == ["源素材.mov"]
        assert inspect_project(path, None, lambda: None) == [{"id": 0, "name": "正片"}, {"id": 1, "name": "片头"}]
        timeline = inspect_project(path, 0, lambda: None)
        assert read.call_count == 1
    assert (timeline["width"], timeline["height"], timeline["frame_rate"], timeline["duration"]) == (1920, 1080, 25, 3)
    track = timeline["tracks"][0]
    nested, transition, footage = track["items"]
    assert track["label"] == "V1" and track["locked"]
    assert (nested["sequence"], nested["muted"], nested["source_in"], nested["source_out"], nested["speed"]) == (
        1, True, 1, 2, 0.5,
    )
    assert (transition["kind"], transition["name"], transition["start"]) == ("transition", "交叉叠化", 1)
    assert (footage["name"], footage["path"], footage["start"]) == ("镜头", "源素材.mov", 2)


def test_only_opened_premiere_sequences_are_available_offline(tmp_path):
    path = project(tmp_path)
    original = path.read_bytes()
    stat = path.stat()
    asset = {"path": str(path), "ext": "prproj", "modified": stat.st_mtime, "size": stat.st_size}
    media = MediaSupport(tmp_path / "index")
    catalogue = media.premiere_preview(asset)
    timeline = media.premiere_preview(asset, sequence=0)
    assert path.read_bytes() == original
    path.rename(path.with_suffix(".offline"))
    assert media.premiere_preview(asset, cached_only=True) == catalogue
    assert media.premiere_preview(asset, sequence=0, cached_only=True) == timeline
    assert media.premiere_preview(asset, sequence=1, cached_only=True) == {"timeline": None}


def test_premiere_render_publishes_only_one_frame_from_the_isolated_project(tmp_path):
    from premiere_render import render_still

    source = tmp_path / "共享工程.prproj"
    source.write_bytes(b"source project")
    output = tmp_path / "本机帧.png"

    def renderer(executable, script, active, cancelled):
        arguments = json.loads(script.read_text(encoding="utf-8").splitlines()[0][10:-1])
        assert Path(arguments["scratch"]).parent == script.parent
        assert Path(arguments["scratch"]).read_bytes() == source.read_bytes()
        assert arguments["sequence"] == "70619666-561d-49b6-8f48-c2369e9f278e"
        assert (arguments["frameTicks"], arguments["start"], arguments["end"]) == ("100", "900", "1000")
        assert active.is_file()
        Image.new("RGBA", (16, 9), (200, 10, 20, 70)).save(arguments["output"])
        Path(arguments["status"]).write_text("ready", encoding="utf-8")

    with (patch("premiere_render._premiere_running", return_value=False),
          patch("premiere_render._preset", return_value=tmp_path / "PNG.epr"),
          patch("premiere_render.render_target", return_value=("70619666-561d-49b6-8f48-c2369e9f278e", 100, 900, 1000)),
          patch("premiere_render.stage_render_project", side_effect=lambda original, copy, check: shutil.copyfile(original, copy)),
          patch("premiere_render._launch", side_effect=renderer)):
        render_still(tmp_path / "Premiere Pro.exe", source, 1, 9, output, lambda: False)
    with Image.open(output) as image:
        assert image.getpixel((5, 4)) == (200, 10, 20, 70)
    assert source.read_bytes() == b"source project"
    with patch("premiere_render._premiere_running", return_value=True):
        with pytest.raises(ValueError, match="Premiere Pro 正在运行"):
            render_still(tmp_path / "Premiere Pro.exe", source, 1, 9, output, lambda: False)


def test_premiere_local_snapshot_retains_the_original_project_relative_media(tmp_path):
    from premiere import stage_render_project

    project_folder = tmp_path / "原始工程"
    project_folder.mkdir()
    footage = tmp_path / "素材" / "片段.mov"
    footage.parent.mkdir()
    footage.write_bytes(b"media")
    source = project_folder / "剪辑.prproj"
    original = """<PremiereData>
    <Media ObjectUID="media"><RelativePath>../素材/片段.mov</RelativePath><FilePath>offline.mov</FilePath>
    <ActualMediaFilePath>offline.mov</ActualMediaFilePath></Media></PremiereData>""".encode("utf-8")
    source.write_bytes(original)
    cached = tmp_path / "临时.prproj"
    stage_render_project(source, cached, lambda: None)
    media = read_project_xml(cached).find("Media")
    assert media.findtext("FilePath") == media.findtext("ActualMediaFilePath") == str(footage.resolve())
    assert source.read_bytes() == original and footage.read_bytes() == b"media"


def test_premiere_sequence_preview_keeps_its_background_job_and_local_cache(tmp_path):
    from premiere_render import PremiereRenderer

    path = project(tmp_path)
    stat = path.stat()
    row = {"path": str(path), "ext": "prproj", "modified": stat.st_mtime, "size": stat.st_size}
    media = MediaSupport(tmp_path / "index")
    media.premiere_preview(row, sequence=0)
    renderer = PremiereRenderer(media)

    def export(executable, script, active, cancelled, *, timeout):
        request = json.loads(script.read_text(encoding="utf-8").splitlines()[0][10:-1])
        assert request["entire"] is True and timeout > 150
        assert Path(request["output"]).suffix == ".mp4"
        Path(request["output"]).write_bytes(b"rendered video")
        Path(request["status"]).write_text("ready", encoding="utf-8")

    try:
        with (patch("premiere_render.find_premiere", return_value=tmp_path / "Premiere.exe"),
              patch("premiere_render._premiere_running", return_value=False),
              patch("premiere_render._preset", return_value=tmp_path / "H264.epr"),
              patch("premiere_render.ffmpeg", return_value="ffmpeg"),
              patch("premiere_render.render_target", return_value=("70619666-561d-49b6-8f48-c2369e9f278e", 100, 0, 300)),
              patch("premiere_render._launch", side_effect=export) as launch,
              patch("premiere_render.run", return_value=CompletedProcess(["ffmpeg"], 0)) as decode):
            result = renderer.start_sequence(row, 0)
            job = result["job"]
            reopened = renderer.start_sequence(row, 0)
            assert reopened.get("job") == job or reopened["state"] == "ready"
            deadline = time.monotonic() + 3
            while result["state"] == "running" and time.monotonic() < deadline:
                result = renderer.status(job)
                time.sleep(0.01)
            assert result["state"] == "ready", result
            assert Path(result["path"]).read_bytes() == b"rendered video"
            assert launch.call_count == decode.call_count == 1
        path.rename(path.with_suffix(".offline"))
        assert renderer.start_sequence(row, 0, cached_only=True)["path"] == result["path"]
    finally:
        renderer.close()
