import os
import sys

if os.environ.get("SUCAIYU_MEDIA_LIBS"):
    sys.path.insert(0, os.environ["SUCAIYU_MEDIA_LIBS"])
from pathlib import Path
import tempfile
import time
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import wave

import pytest
from feature_fixtures import make_media
from media_support import MediaSupport, capabilities, run, ffmpeg


@pytest.mark.parametrize(("decoder", "deny_local", "executables"), (
    ("installed.exe", False, ["local.exe"]),
    ("installed.exe", True, ["local.exe", "installed.exe"]),
    ("configured.exe", False, ["configured.exe"]),
))
def test_probe_and_poster_runner_reuses_bundled_windows_decoder(monkeypatch, decoder, deny_local, executables):
    monkeypatch.delenv("SUCAIYU_MEDIA_LIBS", raising=False)
    bundled = Path("installed.exe")
    process = Mock(returncode=0)
    process.communicate.return_value = (b"", b"details")
    launches = [PermissionError(), process] if deny_local else [process]
    with (patch("media_support.os.name", "nt"),
          patch("media_support.bundled_ffmpeg", return_value=bundled),
          patch("media_support.staged_ffmpeg", return_value="local.exe") as stage,
          patch("media_support.subprocess.Popen", side_effect=launches) as launch):
        result = run([decoder, "-i", "样片.mp4"])
    assert [call.args[0] for call in launch.call_args_list] == [
        [path, "-i", "样片.mp4"] for path in executables
    ]
    assert result.args == [decoder, "-i", "样片.mp4"] and result.stderr == b"details"
    if decoder == str(bundled):
        stage.assert_called_once_with(decoder)
    else:
        stage.assert_not_called()


def test_raw_color_scale_requires_a_bundled_decoder_with_the_patch(tmp_path):
    from media_support import video_preview_scale

    bundled = tmp_path / "ffmpeg"
    bundled.with_name("build.json").write_text('{"patches":["prores-raw-sdr-preview-v1"]}', encoding="utf-8")
    with patch("media_support.bundled_ffmpeg", return_value=bundled):
        assert video_preview_scale(str(bundled), "scale=512:-2") == "scale=512:-2:raw_preview=1"
        assert video_preview_scale("external-ffmpeg", "scale=512:-2") == "scale=512:-2"


def test_refresh_raw_colors_preserves_active_new_and_other_preview_files(tmp_path):
    from cache_maintenance import pin, refresh_prores_raw_previews

    media = MediaSupport(tmp_path)
    row = {"path": str(tmp_path / "asset.mov"), "size": 100, "modified": 5.0, "kind": "video",
           "ext": "mov", "preview_identity": "stable-index-poster"}
    raw = media.cache_path(row)
    standard = tmp_path / "preview-cache" / ("b" * 64)
    grid = media.poster_path(row, grid=True).parent
    full = media.poster_path(row).parent
    assert raw.name != grid.name == full.name
    with sqlite3.connect(tmp_path / "library.sqlite3") as database:
        database.execute("CREATE TABLE files(path TEXT, size INTEGER, modified REAL, kind TEXT, ext TEXT, preview_identity TEXT)")
        database.execute("INSERT INTO files VALUES(?, ?, ?, ?, ?, ?)", tuple(row.values()))
    for folder in (raw, standard, grid, full):
        folder.mkdir(parents=True)
    (raw / "metadata.json").write_text('{"codec":"prores_raw"}', encoding="utf-8")
    (standard / "metadata.json").write_text('{"codec":"prores"}', encoding="utf-8")
    old = [raw / "poster.jpg", raw / "compatible.mp4", raw / "winui-stream-encode-v1.json",
           grid / "poster.jpg", full / "poster.jpg"]
    for path in (*old, standard / "poster.jpg"):
        path.touch()
        os.utime(path, (1, 1))
    started_ns = time.time_ns()
    newer = raw / "frame-9.jpg"
    newer.touch()
    os.utime(newer, ns=(started_ns + 1000000000, started_ns + 1000000000))
    assert not refresh_prores_raw_previews(tmp_path, started_ns)
    assert all(path.is_file() for path in old)
    Path(row["path"]).touch()
    with pin(grid):
        assert not refresh_prores_raw_previews(tmp_path, started_ns)
        assert all(path.is_file() for path in old)
    assert refresh_prores_raw_previews(tmp_path, started_ns)
    assert all(not path.exists() for path in old)
    assert all(path.is_file() for path in (standard / "poster.jpg", newer, raw / "metadata.json"))


@pytest.mark.parametrize("suffix,muxer,encoder,codec", [
    ("h264", "h264", "libx264", "h264"),
    ("h265", "hevc", "libx265", "hevc"),
    ("hevc", "hevc", "libx265", "hevc"),
    ("ivf", "ivf", "libvpx-vp9", "vp9"),
    ("obu", "obu", "libaom-av1", "av1"),
    ("m2v", "mpeg2video", "mpeg2video", "mpeg2video"),
])
def test_elementary_video_poster_and_playable_preview(tmp_path, suffix, muxer, encoder, codec):
    from PIL import Image
    from desktop.native_backend import preferred_stream_mode
    from server import file_kind

    binary = ffmpeg()
    if not binary or encoder.encode() not in run([binary, "-hide_banner", "-encoders"]).stdout:
        pytest.skip(f"本机 FFmpeg 缺少样本编码器 {encoder}")
    source = tmp_path / f"剪辑样本.{suffix}"
    extra = ["-x265-params", "pools=1:frame-threads=1"] if encoder == "libx265" else []
    encoded = run([binary, "-v", "error", "-f", "lavfi", "-i", "color=red:size=160x96:rate=24:duration=2",
                   "-c:v", encoder, "-threads", "1", *extra, "-f", muxer, str(source)])
    assert encoded.returncode == 0, encoded.stderr.decode(errors="replace")
    row = {"path": str(source), "ext": suffix, "kind": file_kind(source.suffix)}
    assert row["kind"] == "video"
    media = MediaSupport(tmp_path / "index")
    with Image.open(media.poster(row, grid=True)) as poster:
        assert poster.size == (160, 96) and poster.getpixel((80, 48))[0] > 220
    details = media.metadata(row)
    assert details["codec"] == codec and details["container"] == ("mpegvideo" if suffix == "m2v" else muxer)
    assert all(preferred_stream_mode(details, audio=False, windows=windows) == "stream-encode"
               for windows in (True, False))
    assert preferred_stream_mode({}, audio=False, windows=True, extension=suffix) == "stream-encode"
    compatible = media.proxy(row)
    playback = run([binary, "-v", "error", "-i", str(compatible), "-f", "null", "-"])
    assert playback.returncode == 0, playback.stderr.decode(errors="replace")


@pytest.mark.parametrize("extension", ("iff", "pam", "pfm", "sgi"))
def test_design_interchange_still_has_grid_and_detail_previews(tmp_path, extension):
    import struct
    from PIL import Image
    from server import file_kind

    source = tmp_path / f"合成素材.{extension}"
    width, height = 32, 16
    count = width * height
    if extension == "iff":
        header = struct.pack(">HHhhBBBBHBBhh", width, height, 0, 0, 1, 0, 0, 0, 0, 1, 1, width, height)
        body = (b"ILBMBMHD" + struct.pack(">I", len(header)) + header +
                b"CMAP\x00\x00\x00\x06\x00\x00\x00\xff\x00\x00" +
                b"BODY" + struct.pack(">I", count // 8) + b"\xff" * (count // 8))
        source.write_bytes(b"FORM" + struct.pack(">I", len(body)) + body)
    elif extension == "pam":
        header = f"P7\nWIDTH {width}\nHEIGHT {height}\nDEPTH 3\nMAXVAL 255\nTUPLTYPE RGB\nENDHDR\n"
        source.write_bytes(header.encode("ascii") + b"\xff\x00\x00" * count)
    elif extension == "pfm":
        source.write_bytes(f"PF\n{width} {height}\n-1.0\n".encode("ascii") + struct.pack("<fff", 1, 0, 0) * count)
    else:
        Image.new("RGB", (width, height), "red").save(source)

    if extension != "sgi" and not ffmpeg():
        pytest.skip("本机无可用 FFmpeg 解码器")
    row = {"path": str(source), "ext": extension, "kind": file_kind(source.suffix)}
    assert row["kind"] == "image"
    media = MediaSupport(tmp_path / "index")
    original = source.read_bytes()
    for grid in (True, False):
        with Image.open(media.poster(row, grid=grid)) as poster:
            assert poster.size == (width, height)
            red, green, blue = poster.getpixel((width // 2, height // 2))
            assert red > 220 and max(green, blue) < 40
    details = media.metadata(row)
    assert (details["width"], details["height"], details["duration"]) == (width, height, None)
    assert source.read_bytes() == original


@pytest.mark.parametrize("extension,codec,decode", [("cine", "rawvideo", ()), ("r3d", "jpeg2000", ("-lowres", "2"))])
def test_camera_raw_poster_uses_first_frame_and_preserves_source_dimensions(tmp_path, extension, codec, decode):
    from desktop.native_backend import preferred_stream_mode

    source = tmp_path / f"摄影机原片.{extension}"
    target = tmp_path / "poster.jpg"
    metadata = f"Input #0, {extension}, from 'file':\n  Stream #0:0: Video: {codec}, rgba64le, 2048x1152\n"

    def render(*_args, **_options):
        target.touch()
        return SimpleNamespace(returncode=0, stderr=metadata.encode())

    with patch("media_support.run", side_effect=render) as decode_frame:
        details = MediaSupport(tmp_path / "cache").video_poster("ffmpeg", source, target, True, None)
    arguments = decode_frame.call_args.args[0]
    assert "-ss" not in arguments
    assert tuple(arguments[arguments.index("-threads:v") + 2:arguments.index("-i")]) == decode
    assert (details["codec"], details["width"], details["height"]) == (codec, 2048, 1152)
    for windows in (False, True):
        assert preferred_stream_mode({}, audio=False, windows=windows, extension=extension) == "stream-encode"
        assert preferred_stream_mode(details, audio=False, windows=windows) == "stream-encode"


def test_r3d_poster_retries_at_full_resolution_when_reduction_is_unavailable(tmp_path):
    target = tmp_path / "preview.jpg"

    def render(arguments, **_options):
        if "-lowres" in arguments:
            return SimpleNamespace(returncode=1, stderr=b"reduction_factor too large for this bitstream")
        target.touch()
        return SimpleNamespace(returncode=0, stderr=b"Stream #0:0: Video: jpeg2000, rgba64le, 2048x1152")

    with patch("media_support.run", side_effect=render) as decode_frame:
        details = MediaSupport(tmp_path / "cache").video_poster("ffmpeg", tmp_path / "source.r3d", target, True, None)
    assert ["-lowres" in call.args[0] for call in decode_frame.call_args_list] == [True, False]
    assert details["codec"] == "jpeg2000" and target.is_file()


@pytest.mark.parametrize("suffix,encoder", [("mp2", "mp2"), ("eac3", "eac3"), ("wv", "wavpack"), ("tta", "tta")])
def test_additional_audio_decodes_through_native_compatibility_path(tmp_path, suffix, encoder):
    from server import file_kind

    binary = ffmpeg()
    if not binary or encoder.encode() not in run([binary, "-hide_banner", "-encoders"]).stdout:
        pytest.skip(f"本机 FFmpeg 缺少样本编码器 {encoder}")
    source = tmp_path / f"音轨样本.{suffix}"
    encoded = run([binary, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                   "-c:a", encoder, str(source)])
    assert encoded.returncode == 0, encoded.stderr.decode(errors="replace")
    row = {"path": str(source), "ext": suffix, "kind": file_kind(source.suffix)}
    assert row["kind"] == "audio"
    compatible = MediaSupport(tmp_path / "index").audio_proxy(row)
    with wave.open(str(compatible), "rb") as decoded:
        assert decoded.getframerate() == 48000 and decoded.getnchannels() == 2 and decoded.getnframes() > 45000


@unittest.skipUnless(all(capabilities().values()), "需要隔离测试的 FFmpeg/RAW/Pillow 依赖")
class MediaTest(unittest.TestCase):
    def test_actual_dng_mts_poster_metadata_and_proxy(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            make_media(folder / "素材")
            support = MediaSupport(folder / "data")

            def row(name, kind):
                return {
                    "path": str(folder / "素材" / name),
                    "kind": kind,
                    "ext": name.rsplit(".", 1)[1].lower(),
                }

            raw = row("03_RAW原片.DNG", "image")
            original = Path(raw["path"]).read_bytes()
            metadata = support.metadata(raw)
            self.assertEqual((metadata["width"], metadata["height"]), (128, 96))
            self.assertTrue(support.poster(raw).read_bytes().startswith(b"\xff\xd8"))
            self.assertEqual(Path(raw["path"]).read_bytes(), original)
            video = row("04_相机素材.MTS", "video")
            metadata = support.metadata(video)
            self.assertEqual((metadata["width"], metadata["height"]), (320, 180))
            self.assertGreater(metadata["duration"], 1)
            self.assertTrue(support.poster(video).is_file())
            self.assertTrue(support.frame(video, 40).is_file())
            proxy = support.proxy(video)
            self.assertGreater(proxy.stat().st_size, 0)
            inspection = run(
                [ffmpeg(), "-hide_banner", "-i", str(proxy)]
            ).stderr.decode(errors="replace")
            self.assertIn("h264", inspection)
            self.assertEqual(support.proxy(video), proxy)


@unittest.skipUnless(capabilities()["images"], "需要 Pillow")
class JpegPosterTest(unittest.TestCase):
    def test_large_jpeg_poster_keeps_orientation_and_size(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            path = folder / "旋转.jpg"
            image = Image.new("RGB", (4000, 3000), "red")
            image.paste("blue", (2000, 0, 4000, 3000))
            exif = Image.Exif()
            exif[274] = 6
            image.save(path, exif=exif)
            original = path.read_bytes()
            support = MediaSupport(folder / "data")
            row = {"path": str(path), "kind": "image", "ext": "jpg"}
            poster = support.poster(row)
            metadata = support.cached_metadata(row)
            self.assertEqual((metadata["width"], metadata["height"]), (3000, 4000))
            with Image.open(poster) as result:
                self.assertEqual(result.size, (1200, 1600))
                self.assertGreater(result.getpixel((600, 200))[0], 240)
                self.assertGreater(result.getpixel((600, 1400))[2], 240)
            self.assertEqual(path.read_bytes(), original)


class PosterCancellationTest(unittest.TestCase):
    def test_leaving_folder_interrupts_jpeg_before_reopening_cache(self):
        from PIL import Image
        from media_support import MediaCancelled, PreviewImageReader

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / "高清样片.jpg"
            Image.effect_noise((1800, 1200), 37).convert("RGB").save(source, "JPEG")
            media = MediaSupport(directory / "index")
            row = {"path": str(source), "kind": "image", "ext": "jpg"}
            read = PreviewImageReader.read
            delivered = []

            def cancel_after_decode_read(stream, size=-1):
                data = read(stream, size)
                if len(data) >= 32_768:
                    delivered.append(len(data))
                return data

            with patch.object(PreviewImageReader, "read", cancel_after_decode_read):
                with self.assertRaises(MediaCancelled):
                    media.poster(row, grid=True, cancelled=lambda: bool(delivered))
            self.assertEqual(len(delivered), 1)
            target = media.poster_path(row, grid=True)
            self.assertFalse(target.exists())
            self.assertEqual(list(target.parent.iterdir()), [])
            with Image.open(media.poster(row, grid=True)) as poster:
                self.assertEqual(poster.size, (512, 341))

    def test_changing_viewport_stops_running_frame_process(self):
        from concurrent.futures import ThreadPoolExecutor
        import subprocess
        import threading

        from PIL import Image
        import media_support
        from desktop.native_backend import LocalService, ServiceError
        from preview_jobs import PreviewBusy, PreviewJobs

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            media = MediaSupport(directory / "data")
            old_file = directory / "slow.mp4"
            old_file.write_bytes("模拟 NAS 上正在读取的视频".encode("utf-8"))
            new_file = directory / "new.jpg"
            Image.new("RGB", (48, 32), "green").save(new_file)
            outdated = {"id": 1, "path": str(old_file), "kind": "video", "ext": "mp4"}
            visible = {"id": 2, "path": str(new_file), "kind": "image", "ext": "jpg"}
            service = LocalService.__new__(LocalService)
            service.media, service.gallery_client = media, "gallery"
            queue = PreviewJobs(workers=1)
            service.backend = SimpleNamespace(
                PREVIEWS=queue, PreviewBusy=PreviewBusy, MediaCancelled=media_support.MediaCancelled,
                cache_maintenance=media_support.cache_maintenance,
            )
            spawned = threading.Event()
            processes = []
            popen = subprocess.Popen

            def trace(*arguments, **options):
                process = popen(*arguments, **options)
                processes.append(process)
                spawned.set()
                return process

            def simulate_slow_source(arguments, timeout, cancelled=None):
                return run([sys.executable, "-c", "import time; time.sleep(15)"],
                           timeout=timeout, cancelled=cancelled)

            with (
                patch.object(media_support, "ffmpeg", return_value="ffmpeg"),
                patch.object(media_support, "run", side_effect=simulate_slow_source),
                patch.object(media_support.subprocess, "Popen", side_effect=trace),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                queue.focus("gallery", [1])
                old_work = pool.submit(service.thumbnail, outdated, grid=True)
                try:
                    self.assertTrue(spawned.wait(2))
                    queue.focus("gallery", [2])
                    new_work = pool.submit(service.thumbnail, visible, grid=True)
                    with self.assertRaises(ServiceError) as failure:
                        old_work.result(timeout=1.5)
                    self.assertEqual(failure.exception.status, 429)
                    self.assertTrue(new_work.result(timeout=1.5).startswith(b"\xff\xd8"))
                finally:
                    queue.focus("gallery", [])
            self.assertIsNotNone(processes[0].poll())
            self.assertFalse(media.poster_path(outdated, grid=True).exists())
            self.assertEqual(list(media.poster_path(outdated, grid=True).parent.iterdir()), [])
            self.assertEqual(old_file.read_bytes(), "模拟 NAS 上正在读取的视频".encode("utf-8"))


class MetadataCacheTest(unittest.TestCase):
    def test_video_dimensions_follow_display_rotation_and_ignore_embedded_artwork(self):
        report = """Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '样片.mp4':
Duration: 00:00:12.50
  Stream #0:0: Video: mjpeg, yuvj420p, 1200x1200 (attached pic)
  Stream #0:1: Video: h264, yuv420p, 3840x2160, 24 fps (default)
    Side data:
      displaymatrix: rotation of -90.00 degrees
Stream mapping:
  Stream #0:1 -> #0:0
"""
        metadata = MediaSupport.video_metadata(report)
        self.assertEqual((metadata["width"], metadata["height"]), (2160, 3840))
        self.assertEqual(metadata["pixel_format"], "yuv420p")
        self.assertEqual(metadata["container"], "mov,mp4,m4a,3gp,3g2,mj2")

    def test_busy_cache_keeps_current_probe_result(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            path = folder / "视频.mp4"
            path.touch()
            row = {"path": str(path), "kind": "video", "ext": "mp4"}
            support = MediaSupport(folder / "data")
            probe = SimpleNamespace(stderr=b"Duration: 00:00:12.50\nVideo: h264, yuv420p, 320x180, 24 fps")
            with (
                patch("media_support.ffmpeg", return_value="fixture-ffmpeg"),
                patch("media_support.run", return_value=probe),
                patch("media_support.os.replace", side_effect=PermissionError("缓存正在读取")),
            ):
                metadata = support.metadata(row, require_video_format=True)

            self.assertEqual(metadata["duration"], 12.5)
            self.assertEqual(metadata["pixel_format"], "yuv420p")
            self.assertEqual(list(support.cache_path(row).glob("*.metadata.tmp")), [])


def test_radiance_hdr_still_uses_media_decoder(tmp_path):
    import pytest
    from PIL import Image
    from media_support import MediaSupport, ffmpeg

    if not ffmpeg():
        pytest.skip("未配置 FFmpeg")
    source = tmp_path / "合成.hdr"
    original = b"#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n-Y 3 +X 4\n" + bytes((32, 128, 64, 129)) * 12
    source.write_bytes(original)
    support = MediaSupport(tmp_path / "index")
    row = {"path": str(source), "ext": "hdr", "kind": "image"}
    assert (support.metadata(row)["width"], support.metadata(row)["height"]) == (4, 3)
    with Image.open(support.poster(row, grid=True)) as image:
        assert image.size == (4, 3)
        red, green, blue = image.getpixel((0, 0))
        assert green > blue > red
    assert source.read_bytes() == original


def test_professional_still_codecs_render_cached_pixels(tmp_path):
    import numpy as np
    import pytest
    from PIL import Image
    from server import file_kind

    codecs = pytest.importorskip("imagecodecs")
    rgb = np.empty((30, 64, 3), dtype=np.uint8)
    rgb[:, :32] = (222, 45, 28)
    rgb[:, 32:] = (22, 92, 201)
    support = MediaSupport(tmp_path / "index")
    for extension, codec, pixels in (
        ("exr", "exr", (rgb.astype(np.float32) / 255) ** 2.2),
        ("jxl", "jpegxl", rgb), ("jls", "jpegls", rgb), ("jxr", "jpegxr", rgb),
    ):
        original = getattr(codecs, f"{codec}_encode")(pixels)
        source = tmp_path / f"调色卡.{extension}"
        source.write_bytes(original)
        row = {"path": str(source), "kind": file_kind(source.suffix), "ext": extension}
        assert row["kind"] == "image"
        info = support.metadata(row)
        assert (info["width"], info["height"], info["codec"]) == (64, 30, codec)
        target = support.poster(row, grid=True)
        with Image.open(target) as image:
            assert image.size == (64, 30)
            assert max(abs(value - int(expected)) for value, expected in zip(image.getpixel((9, 12)), rgb[12, 9])) < 15
            assert max(abs(value - int(expected)) for value, expected in zip(image.getpixel((50, 12)), rgb[12, 50])) < 15
        assert support.poster(row, grid=True) == target
        assert source.read_bytes() == original

    source = tmp_path / "低位深.jxl"
    source.write_bytes(codecs.jpegxl_encode(rgb // 17, bitspersample=4))
    row = {"path": str(source), "kind": "image", "ext": "jxl"}
    assert support.metadata(row)["bit_depth"] == 4
    with Image.open(support.poster(row, grid=True)) as image:
        red, green, blue = image.getpixel((9, 12))
        assert red > 200 and 20 < green < 60 and 5 < blue < 40


def test_animated_images_keep_motion_in_a_separate_offline_preview(tmp_path):
    import json
    from PIL import Image

    frames = [Image.new("RGBA", (80, 60), color) for color in ("red", "blue", "green")]
    support = MediaSupport(tmp_path / "index")
    for extension, format_name in (("gif", "GIF"), ("webp", "WEBP"), ("png", "PNG"), ("avif", "AVIF")):
        path = tmp_path / f"动态.{extension}"
        frames[0].save(path, format_name, save_all=True, append_images=frames[1:], duration=[80, 150, 230], loop=0)
        row = {"path": str(path), "ext": extension, "kind": "image"}
        original = path.read_bytes()
        assert support.metadata(row)["animated_image"]
        target = support.animated_preview(row)
        assert target != path and target != support.poster(row, grid=True)
        if extension == "gif":
            assert target.read_bytes() == original
        else:
            sequence = json.loads(target.read_text(encoding="utf-8"))
            assert len(sequence["durations_ms"]) == 3
            if extension != "avif":
                assert sequence["plays"] == 0
            assert 130 <= sequence["durations_ms"][1] <= 170
            with Image.open(target.parent / "frame-1.png") as animated:
                red, green, blue, alpha = animated.getpixel((20, 20))
                assert blue > 220 and red < 40 and green < 40 and alpha == 255
        assert path.read_bytes() == original and support.animated_preview(row) == target


def test_apng_playback_skips_poster_and_keeps_transparent_areas(tmp_path):
    import json
    from PIL import Image, ImageDraw

    cover = Image.new("RGBA", (80, 60), "magenta")
    first = Image.new("RGBA", cover.size)
    second = Image.new("RGBA", cover.size)
    ImageDraw.Draw(first).rectangle((20, 10, 50, 40), fill="red")
    ImageDraw.Draw(second).rectangle((20, 10, 50, 40), fill="blue")
    second.putpixel((2, 2), (84, 129, 203, 103))
    source = tmp_path / "透明序列.apng"
    cover.save(source, "PNG", save_all=True, default_image=True, append_images=[first, second], duration=[150, 250], loop=1)
    row = {"path": str(source), "ext": "apng", "kind": "image"}
    support = MediaSupport(tmp_path / "index")
    target = support.animated_preview(row)
    assert json.loads(target.read_text(encoding="utf-8")) == {"plays": 1, "durations_ms": [150, 250]}
    with Image.open(target.parent / "frame-0.png") as first_frame, Image.open(target.parent / "frame-1.png") as second_frame:
        assert first_frame.getpixel((30, 30)) == (255, 0, 0, 255)
        assert first_frame.getpixel((0, 0))[3] == 0
        assert second_frame.getpixel((30, 30)) == (0, 0, 255, 255)
        assert second_frame.getpixel((2, 2)) == (84, 129, 203, 103)

    path = tmp_path / "快速.apng"
    cover.save(path, "PNG", save_all=True, append_images=[first, second, cover, first, second], duration=17, loop=0)
    row["path"] = str(path)
    sequence = json.loads(support.animated_preview(row).read_text(encoding="utf-8"))
    assert sequence["durations_ms"] == [17] * 6


def test_cancelled_animation_does_not_publish_partial_frames(tmp_path):
    import pytest
    from PIL import Image
    from media_support import MediaCancelled

    path = tmp_path / "取消.apng"
    frames = [Image.new("RGBA", (24, 12), (frame, 100, 120, 103)) for frame in range(20)]
    frames[0].save(path, "PNG", save_all=True, append_images=frames[1:], duration=60, loop=0)
    for frame in frames:
        frame.close()
    row = {"path": str(path), "ext": "apng", "kind": "image"}
    support = MediaSupport(tmp_path / "index")
    checkpoints = iter([False] * 5 + [True])
    with pytest.raises(MediaCancelled):
        support.animated_preview(row, cancelled=lambda: next(checkpoints, True))
    assert not support.animation_path(row).parent.exists()
    assert not list(support.cache.glob("animation-*"))
    target = support.animated_preview(row)
    assert len(support.animation_result(target)["frames"]) == 20


def test_jpegxl_distinguishes_motion_from_static_images(tmp_path):
    import numpy as np
    import pytest

    codecs = pytest.importorskip("imagecodecs")
    support = MediaSupport(tmp_path / "index")
    frame = np.full((20, 30, 3), (45, 120, 200), dtype=np.uint8)
    for name, pixels, animated in (("still", frame, False), ("motion", np.stack((frame, 255 - frame)), True)):
        path = tmp_path / f"{name}.jxl"
        path.write_bytes(codecs.jpegxl_encode(pixels, lossless=True))
        row = {"path": str(path), "kind": "image", "ext": "jxl"}
        assert support.poster(row, grid=True).is_file()
        metadata = support.metadata(row)
        assert metadata["animated_image"] is animated
        assert (metadata["width"], metadata["height"]) == (30, 20)


if __name__ == "__main__":
    unittest.main()
