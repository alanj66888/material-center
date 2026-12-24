"""验证兼容片段可以先播，以及离线和切片时的播放边界。"""

import hashlib
import io
import json
import math
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
import wave

from desktop.native_backend import LocalService, ServiceError, preferred_stream_mode
from desktop.playback_streams import PlaybackStreams, Stream, run_segments
from desktop.preview_encoder import PreviewEncoder
from desktop.windows_ffmpeg import _stage
from desktop.winui_service import Bridge
from media_support import MediaSupport, ffmpeg


class PlaybackStreamTests(unittest.TestCase):
    def test_staged_decoder_verified_and_reused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "ffmpeg.exe"
            source.write_bytes("随包解码器".encode("utf-8"))
            expected = hashlib.sha256(source.read_bytes()).hexdigest()
            source.with_name("build.json").write_text(json.dumps({"binary_sha256": expected}), encoding="utf-8")
            local = root / "本机缓存"
            with patch("desktop.windows_ffmpeg._copy", side_effect=shutil.copyfile) as copy:
                staged = Path(_stage(source, local))
                self.assertEqual(staged.read_bytes(), source.read_bytes())
                self.assertEqual(_stage(source, local), str(staged))
                copy.assert_called_once()
                staged.write_bytes(b"corrupted")
                self.assertEqual(_stage(source, local), str(staged))
                self.assertEqual(staged.read_bytes(), source.read_bytes())
                staged.unlink()
                source.write_bytes(b"unverified")
                self.assertIsNone(_stage(source, local))
                self.assertEqual(list(staged.parent.iterdir()), [])

    def test_segment_spawn_falls_back_when_local_decoder_is_denied(self):
        process = Mock(stdout=io.BytesIO(b""))
        process.poll.return_value = process.wait.return_value = 0
        spawned = Mock()
        with patch("desktop.playback_streams.subprocess.Popen", side_effect=[PermissionError(), process]) as launch:
            self.assertEqual(run_segments(["installed.exe", "-version"], Mock(), lambda: False,
                                          report_duration=Mock(), report_spawn=spawned, staged="local.exe"), 0)
        self.assertEqual([call.args[0] for call in launch.call_args_list],
                         [["local.exe", "-version"], ["installed.exe", "-version"]])
        spawned.assert_called_once_with(False)

    def test_slow_manifest_write_leaves_other_playback_available_and_checks_cancellation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            media = MediaSupport(root)
            streams = PlaybackStreams(media)
            active_row = {"path": str(root / "已缓存.mov"), "modified": 1, "size": 0}
            active_folder = media.folder(active_row)
            identifier = "a" * 32
            streams.record(active_folder, "stream-encode").write_text(f'"{identifier}"', encoding="utf-8")
            (active_folder / f"winui-{identifier}.m3u8").write_text("#EXTM3U\n#EXT-X-ENDLIST\n", encoding="utf-8")
            active = streams.start(active_row, "stream-encode", cached_only=True)
            try:
                for cancel in (False, True):
                    with self.subTest(cancel=cancel):
                        row = {"path": str(root / f"首次播放-{cancel}.266"), "modified": 1, "size": 0}
                        folder = media.cache_path(row)
                        entered = threading.Event()
                        proceed = threading.Event()
                        write_bytes = Path.write_bytes

                        def slow_write(path, content):
                            if path.parent == folder and path.suffix == ".m3u8":
                                entered.set()
                                proceed.wait(5)
                            return write_bytes(path, content)

                        def encode(arguments, publish, _cancelled, **_options):
                            target = Path(arguments[-1].replace("%06d", "000000"))
                            target.write_bytes(b"segment")
                            publish(target.name, 0.5)
                            return 0

                        with (ThreadPoolExecutor(max_workers=2) as pool,
                              patch("desktop.playback_streams.ffmpeg", return_value="ffmpeg"),
                              patch("desktop.playback_streams.run_segments", side_effect=encode),
                              patch.object(Path, "write_bytes", slow_write)):
                            try:
                                response = streams.start(row, "stream-encode")
                                self.assertTrue(entered.wait(2))
                                check = pool.submit(streams.status, active["lease"])
                                self.assertTrue(check.result(timeout=0.5)["complete"])
                                with streams.lock:
                                    stream = streams.leases[response["lease"]]
                                if cancel:
                                    pool.submit(streams.release, response["lease"]).result(timeout=0.5)
                                proceed.set()
                                with streams.lock:
                                    self.assertTrue(streams.lock.wait_for(lambda: stream.done, timeout=2))
                                record = streams.record(folder, "stream-encode")
                                self.assertIs(record.is_file(), not cancel)
                                self.assertIs(stream.ready, not cancel)
                                self.assertEqual(streams.read_cache(folder, "stream-encode"), None if cancel else stream.identifier)
                            finally:
                                proceed.set()
            finally:
                streams.close()

    def test_slow_cached_manifest_check_does_not_block_other_playback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            media = MediaSupport(root)
            streams = PlaybackStreams(media)
            entered = threading.Event()
            finish = threading.Event()
            identifier = "a" * 32
            rows = [{"path": str(root / name), "modified": 1, "size": 0}
                    for name in ("正在播放.mov", "重新打开.mov", "另一个视频.mov")]
            for row in rows:
                folder = media.folder(row)
                streams.record(folder, "stream-encode").write_text(f'"{identifier}"', encoding="utf-8")
                (folder / f"winui-{identifier}.m3u8").write_text("#EXTM3U\n#EXT-X-ENDLIST\n", encoding="utf-8")
            active = streams.start(rows[0], "stream-encode", cached_only=True)
            slow_folder = media.cache_path(rows[1])
            read_cache = streams.read_cache

            def read_with_delay(folder, mode):
                if folder == slow_folder:
                    entered.set()
                    finish.wait(5)
                return read_cache(folder, mode)

            try:
                with ThreadPoolExecutor(max_workers=3) as pool, patch.object(streams, "read_cache", side_effect=read_with_delay):
                    try:
                        pending = pool.submit(streams.start, rows[1], "stream-encode", cached_only=True)
                        self.assertTrue(entered.wait(2))
                        status = pool.submit(streams.status, active["lease"])
                        other = pool.submit(streams.start, rows[2], "stream-encode", cached_only=True)
                        self.assertTrue(status.result(timeout=0.5)["complete"])
                        self.assertTrue(other.result(timeout=0.5)["cached"])
                        finish.set()
                        self.assertTrue(pending.result(timeout=2)["cached"])
                    finally:
                        finish.set()
            finally:
                streams.close()

    def test_cache_invalidated_during_read_is_not_leased_again(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            media = MediaSupport(root)
            streams = PlaybackStreams(media)
            row = {"path": str(root / "缓存视频.mov"), "modified": 1, "size": 0}
            folder = media.folder(row)
            identifier = "a" * 32
            streams.record(folder, "stream-encode").write_text(f'"{identifier}"', encoding="utf-8")
            (folder / f"winui-{identifier}.m3u8").write_text("#EXTM3U\n#EXT-X-ENDLIST\n", encoding="utf-8")
            read_cache = streams.read_cache

            def invalidate_after_read(cache_folder, mode):
                cached = read_cache(cache_folder, mode)
                if cached is not None:
                    with patch.object(streams, "read_cache", side_effect=read_cache):
                        other = streams.start(row, mode, cached_only=True)
                        streams.release(other["lease"], invalid=True)
                return cached

            try:
                with patch.object(streams, "read_cache", side_effect=invalidate_after_read):
                    self.assertIsNone(streams.start(row, "stream-encode", cached_only=True))
            finally:
                streams.close()

    def test_encoder_uses_measured_faster_path_and_caches_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            chooser = PreviewEncoder(Path(temporary), "2")
            binary = Path(temporary) / "ffmpeg.exe"
            binary.touch()
            with patch("sys.getwindowsversion", return_value=SimpleNamespace(build=26100), create=True):
                self.assertIsNone(chooser.load(str(binary)))
            times = iter((0, .50, 1, 1.30, 2, 2.32, 3, 3.55))

            def staged(_arguments, publish, _cancelled, **_options):
                publish("first.ts", 1)
                publish("last.ts", 1)
                return 0

            # 第二段只用于核验输出完整性，首段计入对照。
            readings = (point for first, second in zip(times, times) for point in (first, second, second + .1))
            with patch("desktop.preview_encoder.time.perf_counter", side_effect=lambda: next(readings)):
                chooser.measure("ffmpeg", lambda _binary, mode: [mode], staged, lambda: False)
            self.assertEqual(chooser.choice, "gpu")
            self.assertIn('"choice": "gpu"', chooser.path.read_text(encoding="utf-8"))
            with patch("sys.getwindowsversion", return_value=SimpleNamespace(build=26100), create=True):
                self.assertEqual(PreviewEncoder(Path(temporary), "2").load(str(binary)), "gpu")

    def test_gpu_failure_before_first_segment_retries_cpu(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            streams = PlaybackStreams(MediaSupport(folder))
            try:
                with (
                    patch.object(streams, "bundled_windows_encoder", return_value=True),
                    patch.object(streams, "video_tracks", side_effect=lambda _binary, mode, _extension: [mode]),
                    patch.object(streams.encoder, "load", return_value="gpu"),
                    patch("desktop.playback_streams.ffmpeg", return_value="ffmpeg"),
                    patch("desktop.playback_streams.run_segments", return_value=1) as run,
                ):
                    streams.generate(Stream(folder, "fixture", "stream-encode", nullcontext(), 0),
                                     str(folder / "fixture.mp4"), False)
                self.assertEqual([next(mode for mode in ("cpu", "gpu") if mode in call.args[0])
                                  for call in run.call_args_list], ["gpu", "cpu"])
                self.assertEqual(streams.encoder.choice, "cpu")
            finally:
                streams.close()

    def test_compatible_video_threads_follow_available_processors(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            bundled = folder / "ffmpeg.exe"
            for processors, override, threads in (
                (4, "", "1"), (12, "", "2"), (32, "", "2"), (32, "4", "1"), (32, "unknown", "2"),
            ):
                with (
                    self.subTest(processors=processors, desktop=override),
                    patch("desktop.playback_streams.os.process_cpu_count", return_value=processors, create=True),
                    patch("desktop.playback_streams.os.environ", {"SUCAIYU_DESKTOP_CPU_COUNT": override}),
                    patch("media_support.bundled_ffmpeg", return_value=bundled),
                    patch("desktop.playback_streams.ffmpeg", return_value=str(bundled)) as binary,
                    patch("desktop.playback_streams.run_segments", return_value=1) as run,
                ):
                    streams = PlaybackStreams(None)
                    try:
                        path = str(folder / "视频.mp4")
                        streams.generate(Stream(folder, "bundled", "stream-encode", nullcontext(), 0), path, False)
                        args = run.call_args.args[0]
                        self.assertEqual(args[args.index("-threads:v") + 1], threads)
                        if os.name == "nt":
                            self.assertEqual(args[args.index("-worker_threads") + 1], threads)
                        binary.return_value = "external-ffmpeg"
                        streams.generate(Stream(folder, "external", "stream-encode", nullcontext(), 0), path, False)
                        self.assertNotIn("-worker_threads", run.call_args.args[0])
                        streams.generate(Stream(folder, "remux", "stream-copy", nullcontext(), 0), path, False)
                        self.assertNotIn("-threads:v", run.call_args.args[0])
                    finally:
                        streams.close()

    def test_r3d_stream_retries_full_decode_before_publishing(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            streams = PlaybackStreams(None)
            stream = Stream(folder, "red", "stream-encode", nullcontext(), 0)

            def encode(arguments, publish, _cancelled, **_options):
                if "-lowres" in arguments:
                    return 1
                publish("winui-red-000000.ts", 0.5)
                return 0

            try:
                with (patch("desktop.playback_streams.ffmpeg", return_value="ffmpeg"),
                      patch("desktop.playback_streams.run_segments", side_effect=encode) as run):
                    streams.generate(stream, str(folder / "原片.r3d"), False)
                self.assertEqual(["-lowres" in call.args[0] for call in run.call_args_list], [True, False])
                self.assertTrue(stream.ready)
                self.assertIn(b"#EXT-X-ENDLIST", stream.manifest.read_bytes())
            finally:
                streams.close()

    def test_prores_raw_uses_bounded_slice_decode_only_with_cached_codec(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            path = str(folder / "摄影机原片.mov")
            row = {"path": path, "ext": "mov", "kind": "video", "size": 1, "modified": 1}
            media = MediaSupport(folder / "index")
            for processors, expected in ((4, "1"), (8, "2"), (32, "4")):
                with (self.subTest(processors=processors),
                      patch("desktop.playback_streams.os.process_cpu_count", return_value=processors, create=True),
                      patch.dict(os.environ, {"SUCAIYU_DESKTOP_CPU_COUNT": "0"}),
                      patch("desktop.playback_streams.ffmpeg", return_value="ffmpeg"),
                      patch("desktop.playback_streams.run_segments", return_value=1) as run):
                    streams = PlaybackStreams(media)
                    try:
                        media.save_metadata(media.folder(row), {"codec": "prores_raw"})
                        streams.generate(Stream(folder, "raw", "stream-encode", nullcontext(), 600), path, False, row=row)
                        args = run.call_args.args[0]
                        self.assertEqual(args[args.index("-thread_type:v") + 1], "slice")
                        self.assertEqual(args[args.index("-threads:v") + 1], expected)
                        self.assertEqual(args[args.index("-filter_threads") + 1], "2" if processors >= 12 else "1")
                        self.assertEqual(args[args.index("-ss") + 1], "0.600")
                        media.save_metadata(media.folder(row), {"codec": "prores"})
                        streams.generate(Stream(folder, "ordinary", "stream-encode", nullcontext(), 0), path, False, row=row)
                        self.assertNotIn("-thread_type:v", run.call_args.args[0])
                    finally:
                        streams.close()

    @unittest.skipUnless(os.name == "nt", "高分辨率 HEVC 线程路径在 Windows 上验证")
    def test_large_hevc_uses_bounded_cpu_budget(self):
        cases = [
            (32, 0, "hevc", 3840, 2160, "6"),
            (32, 0, "hevc", 2160, 3840, "6"),
            (32, 16, "hevc", 3840, 2160, "2"),
            (8, 0, "hevc", 3840, 2160, "1"),
            (32, 0, "hevc", 1920, 1080, "2"),
            (32, 0, "h264", 3840, 2160, "2"),
        ]
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            row = {"path": str(folder / "高分辨率视频.mp4"), "ext": "mp4", "kind": "video", "size": 1, "modified": 1}
            media = MediaSupport(folder / "index")
            for available, desktop, codec, width, height, expected in cases:
                with (self.subTest(available=available, desktop=desktop, codec=codec, width=width, height=height),
                      patch("desktop.playback_streams.os.process_cpu_count", return_value=available, create=True),
                      patch.dict(os.environ, {"SUCAIYU_DESKTOP_CPU_COUNT": str(desktop)}),
                      patch("desktop.playback_streams.ffmpeg", return_value="ffmpeg"),
                      patch("desktop.playback_streams.run_segments", return_value=1) as run):
                    streams = PlaybackStreams(media)
                    try:
                        media.save_metadata(media.folder(row), {"codec": codec, "width": width, "height": height})
                        streams.generate(Stream(folder, "hevc", "stream-encode", nullcontext(), 0), row["path"], False, row=row)
                        args = run.call_args.args[0]
                        self.assertEqual(args[args.index("-threads:v") + 1], expected)
                        self.assertNotIn("-thread_type:v", args)
                    finally:
                        streams.close()

    def test_windows_routes_prores_raw_and_leaves_standard_prores_to_original_player(self):
        raw = {"codec": "prores_raw", "container": "mov,mp4,m4a,3gp,3g2,mj2"}
        self.assertEqual(preferred_stream_mode(raw, audio=False, windows=True, extension="mov"), "stream-encode")
        self.assertIsNone(preferred_stream_mode(raw, audio=False, windows=False, extension="mov"))
        self.assertIsNone(preferred_stream_mode({**raw, "codec": "prores"}, audio=False, windows=True, extension="mov"))

    def test_vvc_uses_bounded_parallel_decode_for_raw_and_container(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            media = MediaSupport(folder / "index")
            row = {"path": str(folder / "封装视频.mp4"), "ext": "mp4", "kind": "video", "size": 1, "modified": 1}
            media.save_metadata(media.folder(row), {"codec": "vvc"})
            for processors, desktop_limit, expected in ((4, 0, "1"), (16, 0, "4"), (32, 0, "8"), (48, 8, "2")):
                with (self.subTest(processors=processors, desktop=desktop_limit),
                      patch("desktop.playback_streams.os.process_cpu_count", return_value=processors, create=True),
                      patch.dict(os.environ, {"SUCAIYU_DESKTOP_CPU_COUNT": str(desktop_limit)}),
                      patch("desktop.playback_streams.ffmpeg", return_value="ffmpeg"),
                      patch("desktop.playback_streams.run_segments", return_value=1) as run):
                    streams = PlaybackStreams(media)
                    try:
                        for path, asset in ((str(folder / "裸流.266"), None), (row["path"], row)):
                            streams.generate(Stream(folder, "vvc", "stream-encode", nullcontext(), 0), path, False, row=asset)
                            args = run.call_args.args[0]
                            self.assertEqual(args[args.index("-threads:v") + 1], expected)
                            self.assertNotIn("-thread_type:v", args)
                    finally:
                        streams.close()

    def test_initial_playlist_prefers_usable_buffer_but_wait_is_bounded(self):
        stream = Stream(Path("."), "fixture", "stream-encode", None, 0)
        stream.add_segment("first.ts", 1.0)
        self.assertFalse(stream.initial_window_ready(12, deadline=12))
        stream.add_segment("second.ts", 1.0)
        cutoff = stream.prefill_until
        self.assertFalse(stream.initial_window_ready(cutoff - 0.01))
        self.assertTrue(stream.initial_window_ready(cutoff))
        stream.add_segment("third.ts", 0.9999)
        self.assertTrue(stream.initial_window_ready(cutoff - 0.01))
        self.assertIn(b"#EXT-X-TARGETDURATION:1", stream.playlist())
        stream.duration_ms = 12_000
        self.assertFalse(stream.initial_window_ready(cutoff - 0.01))
        self.assertTrue(stream.initial_window_ready(cutoff))

    def test_initial_playlist_grace_tracks_slow_encoding_with_a_limit(self):
        for platform, offset, cutoff in (("nt", 0, 6.28), ("nt", 20_000, 3.63), ("posix", 0, 3.63)):
            with self.subTest(platform=platform, offset=offset):
                stream = Stream(Path("."), "fixture", "stream-encode", None, offset, duration_ms=90_000)
                with (patch("desktop.playback_streams.os.name", platform),
                      patch("desktop.playback_streams.time.monotonic", side_effect=[3.0, 3.28])):
                    stream.add_segment("first.ts", 1.0)
                    stream.add_segment("second.ts", 1.0)
                self.assertAlmostEqual(stream.prefill_until, cutoff)
                self.assertFalse(stream.initial_window_ready(cutoff - 0.01))
                self.assertTrue(stream.initial_window_ready(cutoff + 0.01))
                self.assertTrue(stream.initial_window_ready(3.52, deadline=3.52))
                stream.add_segment("third.ts", 1.0)
                self.assertTrue(stream.initial_window_ready(cutoff - 0.01))

        slow = Stream(Path("."), "slow", "stream-encode", None, 20_000, duration_ms=90_000)
        with patch("desktop.playback_streams.time.monotonic", side_effect=[4.0, 5.0]):
            slow.add_segment("first.ts", 1.0)
            slow.add_segment("second.ts", 1.0)
        self.assertAlmostEqual(slow.prefill_until, 5.55)

    def test_low_frame_rate_can_widen_target_before_first_playlist(self):
        stream = Stream(Path("."), "fixture", "stream-encode", None, 0)
        stream.add_segment("first.ts", 1.6)
        stream.add_segment("second.ts", 1.6)
        self.assertEqual(stream.available_seconds, 3.2)
        self.assertFalse(stream.cancel.is_set())
        self.assertIn(b"#EXT-X-TARGETDURATION:2", stream.playlist())

    def test_short_remux_can_finish_before_opening_its_playlist(self):
        stream = Stream(Path("."), "fixture", "stream-copy", None, 0)
        stream.duration_ms = 12_000
        stream.add_segment("first.ts", 1.0)
        stream.add_segment("second.ts", 1.0)
        self.assertFalse(stream.initial_window_ready(stream.prefill_until - 0.01))
        self.assertTrue(stream.initial_window_ready(stream.prefill_until))
        stream.duration_ms = 90_000
        self.assertTrue(stream.initial_window_ready(stream.prefill_until - 0.01))

    def test_early_manifest_and_cancel_before_conversion_finishes(self):
        with tempfile.TemporaryDirectory() as temporary:
            cancelled = threading.Event()
            published = threading.Event()
            original = Path(temporary) / "相机素材.mts"
            original.write_bytes(b"source preserved")
            row = {"id": 1, "kind": "video", "path": str(original), "size": 16, "modified": 1}

            def staged(arguments, publish, is_cancelled, *, report_duration, **_options):
                report_duration(10_000)
                for number in range(2):
                    target = Path(arguments[-1].replace("%06d", f"{number:06d}"))
                    target.write_bytes(b"fixture-segment")
                    publish(target.name, 1.0)
                published.set()
                deadline = time.monotonic() + 5
                while not is_cancelled() and time.monotonic() < deadline:
                    time.sleep(0.015)
                if is_cancelled():
                    cancelled.set()
                return 1

            service = LocalService(Path(temporary) / "index", video_streams=True)
            try:
                with (
                    patch("desktop.playback_streams.ffmpeg", return_value="fixture-ffmpeg"),
                    patch("desktop.playback_streams.run_segments", side_effect=staged),
                    patch.object(service, "information", return_value={"codec": "h264", "pixel_format": "yuv422p10le"}),
                ):
                    plan = service.playback_source(row)
                    self.assertEqual(plan["mode"], "stream-encode")
                    self.assertTrue(published.wait(2))
                    lease, manifest = plan["lease"], urlsplit(plan["path"]).path
                    playlist = service.request(manifest, binary=True).decode()
                    self.assertIn("#EXT-X-START:TIME-OFFSET=0", playlist)
                    self.assertEqual(playlist.count("#EXTINF:"), 2)
                    self.assertNotIn("#EXT-X-ENDLIST", playlist)
                    self.assertFalse(service.streams.status(lease)["complete"])
                    self.assertEqual(service.streams.status(lease)["duration_ms"], 10_000)
                    self.assertEqual(service.streams.status(lease)["available_ms"], 2_000)
                    first = next(line for line in playlist.splitlines() if line.endswith(".ts"))
                    self.assertEqual(
                        service.request(manifest.rsplit("/", 1)[0] + "/" + first, binary=True),
                        b"fixture-segment",
                    )
                    shared = service.playback_stream(row, "stream-encode")
                    pending = manifest.removesuffix(".m3u8") + "-000099.ts"
                    waiting = threading.Event()
                    wait = service.streams.lock.wait

                    def wait_for_next_segment(delay):
                        waiting.set()
                        return wait(delay)

                    with patch.object(service.streams.lock, "wait", side_effect=wait_for_next_segment), ThreadPoolExecutor() as reader:
                        abandoned = reader.submit(service.request, pending, binary=True)
                        self.assertTrue(waiting.wait(2))
                        service.streams.release(lease)
                        with self.assertRaises(ServiceError) as expired:
                            abandoned.result(timeout=1)
                        self.assertEqual(expired.exception.status, 404)
                        self.assertTrue(service.streams.status(shared["lease"])["active"])
                        self.assertFalse(cancelled.is_set())
                    service.streams.release(shared["lease"])
                    self.assertTrue(cancelled.wait(2))
                    with self.assertRaises(ServiceError) as error:
                        service.request(manifest)
                    self.assertEqual(error.exception.status, 404)
                    self.assertEqual(original.read_bytes(), b"source preserved")
            finally:
                service.stop()
                service.streams.executor.shutdown(wait=True)
                service.http.shutdown()
                service.http.server_close()

    def test_winui_routes_known_container_from_cached_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            service = LocalService.__new__(LocalService)
            service.streams = object()
            service.media = MediaSupport(Path(temporary))
            service.playback_stream = Mock(side_effect=[None, None, {"lease": "活跃"}])
            service.information = Mock(return_value={
                "container": "nut", "codec": "h264", "pixel_format": "yuv420p", "audio_codec": "aac",
            })
            row = {"path": str(Path(temporary) / "样片.mp4"), "kind": "video", "size": 12, "modified": 1}
            with patch("desktop.native_backend.sys.platform", "win32"):
                self.assertEqual(service.playback_source(row), {"lease": "活跃"})
            service.information.assert_called_once_with(row, readable=False)
            service.playback_stream.assert_called_with(row, "stream-copy", copy_audio=True)

    def test_winui_fallback_uses_segments_and_skips_unnecessary_source_probe(self):
        bridge = Bridge.__new__(Bridge)
        service = bridge.service = Mock()
        bridge.asset = Mock()
        service.information.return_value = {"audio_codec": "aac"}
        service.media.metadata.side_effect = AssertionError("不应为已知的转换方式重新读取原文件")
        service.playback_stream.return_value = {"lease": "活跃"}
        row = {"id": 17, "kind": "video"}
        bridge.asset.return_value = row
        self.assertEqual(bridge.dispatch("playback", {"force_video_encoding": True}), {"lease": "活跃"})
        service.playback_stream.assert_called_once_with(row, "stream-encode", copy_audio=True)
        service.playback_stream.reset_mock()
        bridge.dispatch("playback", {"previous": "stream-copy"})
        service.playback_stream.assert_called_once_with(row, "stream-encode", copy_audio=True)
        service.playback_stream.reset_mock()
        audio = {"id": 19, "kind": "audio"}
        bridge.asset.return_value = audio
        self.assertEqual(bridge.dispatch("playback", {}), {"lease": "活跃"})
        service.playback_stream.assert_called_once_with(audio, "stream-audio")
        service.playback_copy.assert_not_called()
        bridge.dispatch("playback", {"previous": "stream-audio", "quick": True})
        service.playback_copy.assert_called_once_with(audio, service.quick_client)

    def test_neighbor_warmup_uses_original_or_cached_stream_without_starting_transcode(self):
        with tempfile.TemporaryDirectory() as temporary:
            service = LocalService.__new__(LocalService)
            service.streams = object()
            service.media = MediaSupport(Path(temporary))
            service.information = Mock(side_effect=AssertionError("预读不探测格式或创建兼容转码"))
            service.playback_stream = Mock(return_value=None)
            row = {"path": str(Path(temporary) / "待预读.mp4"), "kind": "video", "size": 12, "modified": 1}
            bridge = Bridge.__new__(Bridge)
            bridge.service = service
            bridge.asset = Mock(return_value=row)
            self.assertEqual(bridge.dispatch("source", {"media_only": True, "warm_only": True}), {"path": row["path"]})
            self.assertEqual(len(service.playback_stream.call_args_list), 2)
            self.assertTrue(all(call.kwargs == {"cached_only": True} for call in service.playback_stream.call_args_list))

            service.playback_stream.reset_mock()
            service.playback_stream.return_value = {"lease": "已有转码"}
            self.assertEqual(bridge.dispatch("source", {"media_only": True, "warm_only": True}), {"lease": "已有转码"})
            service.playback_stream.assert_called_once_with(row, "stream-encode", cached_only=True)

    def test_windows_routes_high_resolution_mpeg4_part2_using_existing_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            service = LocalService.__new__(LocalService)
            service.streams = object()
            service.media = MediaSupport(Path(temporary))
            service.playback_stream = Mock(side_effect=[None, None, {"mode": "stream-encode"}])
            service.information = Mock(return_value={
                "container": "mov,mp4,m4a,3gp,3g2,mj2", "codec": "mpeg4",
                "width": 1280, "height": 720, "pixel_format": "yuv420p", "audio_codec": "aac",
            })
            row = {"path": str(Path(temporary) / "样片.mp4"), "kind": "video", "size": 12, "modified": 1}
            with patch("desktop.native_backend.sys.platform", "win32"):
                self.assertEqual(service.playback_source(row), {"mode": "stream-encode"})
                service.playback_stream.assert_called_with(row, "stream-encode", copy_audio=True)
                service.information.assert_called_once_with(row, readable=False)

                bridge = Bridge.__new__(Bridge)
                bridge.service = service
                bridge.asset = Mock(return_value=row)
                self.assertEqual(bridge.dispatch("metadata", {})["preview_mode"], "stream-encode")

                service.playback_stream.side_effect = None
                service.playback_stream.return_value = None
                service.information.return_value.update(width=720, height=576)
                self.assertEqual(service.playback_source(row), {"path": row["path"]})
                self.assertEqual(service.playback_stream.call_args.kwargs, {"cached_only": True})
                self.assertNotIn("preview_mode", bridge.dispatch("metadata", {}))

    def test_winui_playback_and_details_share_a_pending_media_probe(self):
        import cache_maintenance
        from preview_jobs import PreviewJobs

        with tempfile.TemporaryDirectory() as temporary:
            started = threading.Event()
            playback_joined = threading.Event()
            release = threading.Event()
            metadata = {"container": "nut", "codec": "h264", "pixel_format": "yuv420p"}
            row = {"id": 8, "kind": "video", "path": str(Path(temporary) / "样片.mp4"),
                   "size": 100, "modified": 1}
            service = LocalService.__new__(LocalService)
            service.media = MediaSupport(temporary)
            queue = PreviewJobs(workers=1)
            service.backend = SimpleNamespace(PREVIEWS=queue, cache_maintenance=cache_maintenance)
            service.information_client = object()
            service.playback_stream = Mock(return_value={"lease": "活跃"})
            bridge = Bridge.__new__(Bridge)
            bridge.service = service
            bridge.asset = Mock(return_value=row)

            def probe(*args, **kwargs):
                started.set()
                if not release.wait(3):
                    raise TimeoutError("未释放素材探测")
                return metadata

            submit = queue.submit
            submitted = 0

            def observe_submit(*args, **kwargs):
                nonlocal submitted
                submitted += 1
                future = submit(*args, **kwargs)
                if submitted == 2:
                    playback_joined.set()
                return future

            with (patch.object(service.media, "metadata", side_effect=probe) as read,
                  patch.object(queue, "submit", side_effect=observe_submit),
                  ThreadPoolExecutor(max_workers=2) as calls):
                details = calls.submit(service.information, row, interactive=True)
                self.assertTrue(started.wait(2))
                playback = calls.submit(bridge.dispatch, "playback", {"previous": "original"})
                try:
                    self.assertTrue(playback_joined.wait(2))
                finally:
                    release.set()
                self.assertEqual(details.result(timeout=2), metadata)
                self.assertEqual(playback.result(timeout=2), {"lease": "活跃"})
                self.assertEqual(read.call_count, 1)
            service.playback_stream.assert_called_once_with(row, "stream-copy", copy_audio=False)

    def test_cold_previews_can_start_while_other_surfaces_are_still_decoding(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            streams = PlaybackStreams(MediaSupport(root))
            ready = {name: threading.Event() for name in ("长视频.mp4", "另一个视频.mp4", "试听音频.wav")}
            finish = threading.Event()

            def staged(arguments, publish, is_cancelled, *, report_duration, **_options):
                name = Path(arguments[arguments.index("-i") + 1]).name
                report_duration(90_000)
                for number in range(2):
                    target = Path(arguments[-1].replace("%06d", f"{number:06d}"))
                    target.write_bytes(b"fixture-segment")
                    publish(target.name, 1.0)
                ready[name].set()
                finish.wait(5)
                return 1

            def start(name, mode):
                path = root / name
                path.touch()
                return streams.start({"path": str(path), "modified": 1, "size": 0}, mode)["lease"]

            with (
                patch("desktop.playback_streams.ffmpeg", return_value="fixture-ffmpeg"),
                patch("desktop.playback_streams.run_segments", side_effect=staged),
            ):
                try:
                    first = start("长视频.mp4", "stream-encode")
                    self.assertTrue(ready["长视频.mp4"].wait(2))
                    second = start("另一个视频.mp4", "stream-encode")
                    audio = start("试听音频.wav", "stream-audio")
                    for name in ("另一个视频.mp4", "试听音频.wav"):
                        self.assertTrue(ready[name].wait(2), f"{name} 被旧预览堵塞")
                    for lease in (first, second, audio):
                        status = streams.status(lease)
                        self.assertTrue(status["active"])
                        self.assertFalse(status["complete"])
                        self.assertEqual(status["available_ms"], 2_000)
                finally:
                    streams.close()
                    finish.set()
                    with streams.lock:
                        streams.lock.wait_for(lambda: not streams.streams, timeout=2)

    def test_winui_focus_keeps_all_playback_surfaces_in_scope(self):
        bridge = Bridge.__new__(Bridge)
        service = bridge.service = Mock()
        bridge.dispatch("playback-focus", {"ids": [17, 19, "trash-id"]})
        service.playback_focus.assert_called_once_with(service.preview_client, [17, 19, "trash-id"])

    @unittest.skipUnless(ffmpeg(), "FFmpeg is required for real AAC segments")
    def test_real_audio_segments_and_cached_offline_lookup(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "素材.wav"
            with wave.open(str(path), "wb") as sample:
                sample.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                sample.writeframes(b"".join(
                    struct.pack("<h", 0 if index < 32000 else round(1000 * math.sin(index / 8)))
                    for index in range(16000 * 4)
                ))
            row = {
                "id": 1, "kind": "audio", "path": str(path),
                "size": path.stat().st_size, "modified": path.stat().st_mtime,
            }
            service = LocalService(Path(temporary) / "index", video_streams=True)
            try:
                self.assertEqual(service.playback_source(row), {"path": str(path)})

                def completed(plan):
                    status = service.streams.status(plan["lease"])
                    deadline = time.monotonic() + 12
                    while not status["complete"] and not status["failed"] and time.monotonic() < deadline:
                        time.sleep(0.04)
                        status = service.streams.status(plan["lease"])
                    self.assertTrue(status["complete"], status)
                    return status

                suffix = service.playback_stream(row, "stream-audio", offset_ms=2500)
                self.assertEqual(suffix["offset_ms"], 2500)
                status = completed(suffix)
                self.assertEqual(status["duration_ms"], 4000)
                self.assertAlmostEqual(status["available_ms"], 1500, delta=150)
                with self.assertRaises(OSError):
                    service.playback_source(row, readable=False)
                manifest = urlsplit(suffix["path"]).path
                payload = service.request(manifest, binary=True).decode()
                first = next(line for line in payload.splitlines() if line.endswith(".ts"))
                segment = service.request(manifest.rsplit("/", 1)[0] + "/" + first, binary=True)
                process = subprocess.run([
                    ffmpeg(), "-v", "error", "-i", "pipe:0", "-t", "0.4", "-ac", "1",
                    "-ar", "16000", "-f", "s16le", "pipe:1",
                ], input=segment, stdout=subprocess.PIPE, check=True, timeout=10)
                samples = [value for (value,) in struct.iter_unpack("<h", process.stdout)]
                self.assertGreater(sum(abs(value) for value in samples) / len(samples), 200)
                service.streams.release(suffix["lease"])
                self.assertFalse((service.media.cache_path(row) / first).exists())

                plan = service.playback_stream(row, "stream-audio")
                self.assertIsNotNone(plan)
                completed(plan)
                service.streams.release(plan["lease"])
                path.unlink()
                cached = service.playback_source(row, readable=False)
                self.assertTrue(cached["cached"])
                self.assertEqual(cached["mode"], "stream-audio")
                playlist = service.request(urlsplit(cached["path"]).path, binary=True).decode()
                self.assertIn("#EXT-X-ENDLIST", playlist)
                self.assertGreaterEqual(playlist.count("#EXTINF:"), 3)
                service.streams.release(cached["lease"])
            finally:
                service.stop()
                service.streams.executor.shutdown(wait=True)
                service.http.shutdown()
                service.http.server_close()
