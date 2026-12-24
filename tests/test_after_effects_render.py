from concurrent.futures import ThreadPoolExecutor
import time
from pathlib import Path
from threading import Event
from subprocess import CompletedProcess
from unittest.mock import patch

from PIL import Image

from media_support import MediaSupport, check_cancelled


def test_frame_preview_caches_atomically_and_uses_the_indexed_project(tmp_path):
    from after_effects_render import AfterEffectsRenderer

    file = tmp_path / "片头.aep"
    file.write_text("只读工程", encoding="utf-8")
    stat = file.stat()
    row = {"path": str(file), "ext": "aep", "size": stat.st_size, "modified": stat.st_mtime}
    media = MediaSupport(tmp_path / "index")
    metadata = media.after_effects_cache_path(row, 10)
    metadata.parent.mkdir()
    metadata.write_text('{"id":10,"duration":5.0,"frame_rate":24.0}', encoding="utf-8")
    renderer = AfterEffectsRenderer(media)
    try:
        assert renderer.start(row, 10, 13, cached_only=True)["state"] == "unavailable"
        with patch("after_effects_render.find_aerender", return_value=None):
            missing = renderer.start(row, 10, 13)
            assert missing["state"] == "unavailable" and "未找到 After Effects 渲染器" in missing["message"]
        with patch("after_effects_render.find_aerender", return_value=tmp_path / "aerender.exe"):
            with patch("after_effects_render.render_still") as render:
                render.side_effect = lambda executable, project, comp, offset, output, cancelled: (
                    Image.new("RGBA", (48, 28), (10, 18, 28, 150)).save(output)
                )
                result = renderer.start(row, 10, 13)
                deadline = time.monotonic() + 3
                while result["state"] == "running" and time.monotonic() < deadline:
                    result = renderer.status(result["job"])
                    time.sleep(0.01)
                assert result["state"] == "ready"
                _, project, comp, offset, _, _ = render.call_args.args
                assert (project, comp, offset) == (Path(file), 10, 13)
                with Image.open(result["path"]) as cached:
                    assert cached.getpixel((2, 3)) == (10, 18, 28, 150)
                assert file.read_bytes() == "只读工程".encode()
                file.unlink()
                assert renderer.start(row, 10, 13, cached_only=True)["path"] == result["path"]
                assert render.call_count == 1
    finally:
        renderer.close()


def test_cancelled_refresh_keeps_the_previous_frame(tmp_path):
    from after_effects_render import AfterEffectsRenderer

    file = tmp_path / "片头.aep"
    file.write_text("只读工程", encoding="utf-8")
    stat = file.stat()
    row = {"path": str(file), "ext": "aep", "size": stat.st_size, "modified": stat.st_mtime}
    media = MediaSupport(tmp_path / "index")
    metadata = media.after_effects_cache_path(row, 12)
    metadata.parent.mkdir()
    metadata.write_text('{"id":12,"duration":5.0,"frame_rate":24.0}', encoding="utf-8")
    prior = metadata.parent / "after-effects-frame-v1-12-14.png"
    Image.new("RGBA", (4, 4), "navy").save(prior)
    expected = prior.read_bytes()
    renderer = AfterEffectsRenderer(media)
    started = Event()

    def render_blocked(executable, project, comp, offset, output, cancelled):
        Image.new("RGBA", (12, 12), "red").save(output)
        started.set()
        deadline = time.monotonic() + 3
        while not cancelled() and time.monotonic() < deadline:
            time.sleep(0.01)
        check_cancelled(cancelled)
        raise AssertionError("测试渲染应已取消")

    try:
        with (patch("after_effects_render.find_aerender", return_value=tmp_path / "aerender.exe"),
              patch("after_effects_render.render_still", side_effect=render_blocked)):
            result = renderer.start(row, 12, 14, refresh=True)
            assert started.wait(3)
            result = renderer.status(result["job"], cancel=True)
            deadline = time.monotonic() + 3
            while result["state"] == "running" and time.monotonic() < deadline:
                time.sleep(0.01)
                result = renderer.status(result["job"])
            assert result["state"] == "cancelled"
        assert prior.read_bytes() == expected
    finally:
        renderer.close()


def test_renderer_waits_for_a_frame_written_after_the_launcher_exits(tmp_path):
    from after_effects_render import render_still

    def write_later(path):
        time.sleep(0.3)
        Image.new("RGBA", (24, 15), (10, 90, 70, 142)).save(path, "PNG")

    output = tmp_path / "预览.png"
    with ThreadPoolExecutor(max_workers=1) as host:
        with (patch("after_effects.render_target", return_value=(["-comp", "合成"], 14)),
              patch("after_effects_render._run_renderer", side_effect=lambda args, folder, cancelled, deadline:
                    host.submit(write_later, folder / "frame_00014.png"))):
            render_still(tmp_path / "aerender", tmp_path / "原工程.aepx", 42, 14, output, lambda: False)
    with Image.open(output) as image:
        assert image.getpixel((2, 3)) == (10, 90, 70, 142)


def test_movie_frame_decodes_to_cache_without_a_png_encoder(tmp_path):
    from after_effects_render import _decode_rendered_frame

    movie = tmp_path / "frame_00018.mov"
    movie.write_bytes(b"sample movie")
    cached = tmp_path / "preview.png"

    def decode(arguments, **options):
        assert arguments[arguments.index("-c:v") + 1] == "targa"
        assert arguments[arguments.index("-pix_fmt") + 1] == "bgra"
        Image.new("RGBA", (40, 30), (30, 20, 60, 125)).save(arguments[-1], "TGA")
        return CompletedProcess(arguments, 0)

    with (patch("after_effects_render.ffmpeg", return_value="ffmpeg"),
          patch("after_effects_render.run", side_effect=decode)):
        _decode_rendered_frame(movie, cached, lambda: False)
    with Image.open(cached) as image:
        assert image.format == "PNG"
        assert image.getpixel((3, 6)) == (30, 20, 60, 125)


def test_composition_waits_for_the_complete_video_and_keeps_audio(tmp_path):
    from after_effects_render import render_composition

    output = tmp_path / "播放.mp4"
    observed = Event()
    partial = {"duration": 1.0, "codec": "prores", "width": 320, "height": 180, "audio_codec": "pcm_s16le"}
    complete = {**partial, "duration": 5.0}

    def simulate(arguments, folder, cancelled, deadline):
        assert arguments[arguments.index("-s") + 1] == "90000"
        assert arguments[arguments.index("-e") + 1] == "90124"
        movie = folder / "composition.mov"
        movie.write_bytes(b"partial")
        host.submit(finish, movie)

    def finish(movie):
        assert observed.wait(4)
        movie.write_bytes(b"complete movie")

    def probe(binary, path, cancelled):
        if path == output:
            return {**complete, "codec": "h264", "audio_codec": "aac"}
        if path.read_bytes() == b"complete movie":
            return complete
        observed.set()
        return partial

    def encode(arguments, **options):
        assert "0:a:0?" in arguments
        assert arguments[arguments.index("-c:a") + 1] == "aac"
        output.write_bytes(b"ready")
        return CompletedProcess(arguments, 0, b"", b"")

    with ThreadPoolExecutor(max_workers=1) as host:
        with (patch("after_effects.render_span", return_value=(["-comp", "合成"], 90000, 90124, 25)),
              patch("after_effects_render.ffmpeg", return_value="ffmpeg"),
              patch("after_effects_render._run_renderer", side_effect=simulate),
              patch("after_effects_render._movie_info", side_effect=probe) as probes,
              patch("after_effects_render.run", side_effect=encode)):
            render_composition(tmp_path / "aerender", tmp_path / "工程.aep", 5, output, lambda: False)
            assert probes.call_count >= 3
    assert output.read_bytes() == b"ready"
