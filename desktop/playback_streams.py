"""为系统播放器在本机按需发布兼容音视频分段。"""

import csv
import io
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from desktop.preview_encoder import PreviewEncoder
from desktop.windows_ffmpeg import launch_decoder, staged_ffmpeg
from media_support import (
    CINE_PREVIEW_RATE,
    PROCESSES,
    PROCESS_LOCK,
    R3D_REDUCED_DECODE,
    VVC_EXTENSIONS,
    bundled_windows_ffmpeg,
    cache_maintenance,
    ffmpeg,
    ffmpeg_duration,
    video_encoder_args,
    video_preview_scale,
)

INITIAL_WINDOW_GRACE = 0.18
WINDOWS_INITIAL_VIDEO_GRACE = 3.0
MAX_INITIAL_WINDOW_GRACE = 0.55


def run_segments(arguments, publish, cancelled, *, report_duration, low_priority=False, report_spawn=None, staged=None):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | (getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) if low_priority else 0)
    process, local_decoder = launch_decoder(arguments, staged=staged, stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
    if report_spawn is not None:
        report_spawn(local_decoder)
    with PROCESS_LOCK:
        PROCESSES.add(process)

    def read_segments():
        with io.TextIOWrapper(process.stdout, encoding="utf-8", errors="replace") as output:
            for line in output:
                if line.lstrip().startswith("Duration:"):
                    seconds = ffmpeg_duration(line)
                    if seconds is not None and math.isfinite(seconds):
                        report_duration(round(seconds * 1000))
                    continue
                entry = next(csv.reader([line]), [])
                if len(entry) == 3:
                    try:
                        duration = float(entry[2]) - float(entry[1])
                    except ValueError:
                        continue
                    if math.isfinite(duration) and duration > 0:
                        publish(entry[0], duration)

    reader = threading.Thread(target=read_segments, daemon=True)
    reader.start()
    try:
        deadline = time.monotonic() + (8 if low_priority else 600)
        while process.poll() is None:
            if cancelled() or time.monotonic() >= deadline:
                process.kill()
                break
            try:
                process.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
        code = process.wait()
        reader.join()
        return code
    finally:
        with PROCESS_LOCK:
            PROCESSES.discard(process)


@dataclass
class Stream:
    folder: Path
    identifier: str
    mode: str
    pin: object
    offset_ms: int
    users: set[str] = field(default_factory=set)
    cancel: threading.Event = field(default_factory=threading.Event)
    done: bool = False
    ready: bool = False
    segments: dict[str, float] = field(default_factory=dict)
    available_seconds: float = 0.0
    duration_ms: int = 0
    queued_at: float = field(default_factory=time.monotonic)
    worker_at: float | None = None
    launching_at: float | None = None
    spawned_at: float | None = None
    input_opened_at: float | None = None
    local_decoder: bool = False
    first_segment_at: float | None = None
    prefill_until: float | None = None
    target_duration: int = field(init=False)
    manifest_started_at: float | None = None

    def __post_init__(self):
        # 复制流只能在原片关键帧处切开。
        self.target_duration = 5 if self.mode == "stream-copy" else 1

    @property
    def prefix(self):
        return f"winui-{self.identifier}"

    @property
    def manifest(self):
        return self.folder / f"{self.prefix}.m3u8"

    def add_segment(self, name, duration):
        if self.cancel.is_set() or name in self.segments:
            return
        if duration >= self.target_duration + 0.5:
            # 低帧率的片段可能更长。发布首份列表前可放宽，发布后保持目标时长不变。
            if self.manifest_started_at is None and self.target_duration == 1 and duration < 2.5:
                self.target_duration = 2
            else:
                self.cancel.set()
                return
        self.segments[name] = duration
        self.available_seconds += duration
        if len(self.segments) == 1:
            self.first_segment_at = time.monotonic()
        elif len(self.segments) == 2:
            now = time.monotonic()
            grace = INITIAL_WINDOW_GRACE
            if self.mode == "stream-encode" and self.duration_ms - self.offset_ms > 15000:
                if os.name == "nt" and not self.offset_ms:
                    # WinUI 首次接收过短列表容易重新缓冲，等足首批画面或达到上限后再交给播放器。
                    grace = WINDOWS_INITIAL_VIDEO_GRACE
                else:
                    interval = now - self.first_segment_at
                    grace = min(MAX_INITIAL_WINDOW_GRACE, max(grace, interval * 1.25))
            self.prefill_until = now + grace

    def initial_window_ready(self, now, *, deadline=None):
        if len(self.segments) < 2:
            return False
        remaining_ms = self.duration_ms - self.offset_ms
        short = 0 < remaining_ms <= 15000
        return (
            # 短片换封装通常能在同一预取窗口内结尾。优先给系统一份可定位的完整列表。
            (self.mode == "stream-copy" and not short)
            or (self.prefill_until is not None and now >= self.prefill_until)
            or (deadline is not None and now >= deadline)
            # 用整数毫秒比较，避免三个片段的时间戳舍入导致多等一段。
            or (not short and round(self.available_seconds * 1000) >= 3000 * self.target_duration)
        )

    def playlist(self, *, complete=False):
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:6",
            f"#EXT-X-TARGETDURATION:{self.target_duration}",
            "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-PLAYLIST-TYPE:EVENT",
            "#EXT-X-START:TIME-OFFSET=0,PRECISE=YES",
        ]
        for name, duration in self.segments.items():
            lines.extend((f"#EXTINF:{duration:.6f},", name))
        if complete:
            lines.append("#EXT-X-ENDLIST")
        return ("\n".join(lines) + "\n").encode("ascii")


class PlaybackStreams:
    def __init__(self, media):
        self.media = media
        self.stopping = False
        self.lock = threading.Condition()
        processors = getattr(os, "process_cpu_count", os.cpu_count)() or 2
        try:
            desktop_processors = int(os.environ.get("SUCAIYU_DESKTOP_CPU_COUNT", "0"))
        except ValueError:
            desktop_processors = 0
        if desktop_processors > 0:
            processors = min(processors, desktop_processors)
        # 多路普通播放和定位可以重叠，普通预览优先控制帧缓冲的线程开销。
        self.video_threads = "2" if processors >= 12 else "1"
        # 高分辨率 HEVC 可用更大的帧并行预算，给其他播放、定位和滤镜保留核心。
        self.large_hevc_threads = "6" if os.name == "nt" and processors >= 32 else self.video_threads
        self.prores_raw_threads = str(max(1, min(4, processors // 4)))
        self.prores_raw_filter_threads = "2" if processors >= 12 else "1"
        # VVC 解码器使用自己的并行队列，为同时播放和定位预留其余核心。
        self.vvc_threads = str(max(1, min(8, processors // 4)))
        self.encoder = PreviewEncoder(media.cache.parent if media is not None else None, self.video_threads)
        self.executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="playback-video"
        )
        self.audio_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="playback-audio"
        )
        self.seek_executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="playback-seek"
        )
        self.streams = {}
        self.leases = {}
        self.cache_revision = 0

    @staticmethod
    def record(folder, mode):
        return folder / f"winui-{mode}-v1.json"

    def start(self, row, mode, *, cached_only=False, copy_audio=False, offset_ms=0):
        if type(offset_ms) is not int or not 0 <= offset_ms < 2**63 or (offset_ms and mode == "stream-copy"):
            raise ValueError("分段播放的定位时间无效")
        folder = self.media.cache_path(row)
        key = (folder, mode, offset_ms)
        checked_revision = None
        identifier = None
        while True:
            with self.lock:
                if self.stopping:
                    return None
                stream = self.streams.get(key)
                if stream is None or stream.cancel.is_set():
                    if offset_ms or checked_revision == self.cache_revision:
                        if identifier is None and (cached_only or not ffmpeg()):
                            return None
                        folder = self.media.folder(row)
                        pin = cache_maintenance.pin(folder)
                        pin.__enter__()
                        stream = Stream(folder, identifier or uuid.uuid4().hex, mode, pin, offset_ms)
                        stream.done = stream.ready = identifier is not None
                        self.streams[key] = stream
                        if not stream.done:
                            executor = self.audio_executor if mode == "stream-audio" else self.executor
                            if offset_ms:
                                executor = self.seek_executor
                            executor.submit(self.generate, stream, row["path"], copy_audio and not offset_ms, row=row)
                    else:
                        stream = None
                if stream is not None:
                    if cached_only and not stream.ready:
                        return None
                    lease = uuid.uuid4().hex
                    stream.users.add(lease)
                    self.leases[lease] = stream
                    return {
                        "mode": mode,
                        "lease": lease,
                        "path": f"/desktop-playback/{lease}/{stream.manifest.name}",
                        "cached": stream.done and stream.ready,
                        "offset_ms": offset_ms,
                    }
                checked_revision = self.cache_revision
            # 校验本机列表可能被慢磁盘或实时扫描拖住。释放播放锁后读盘，回锁时重核缓存版本。
            identifier = self.read_cache(folder, mode)

    def read_cache(self, folder, mode):
        try:
            identifier = json.loads(
                self.record(folder, mode).read_text(encoding="utf-8")
            )
            if not isinstance(identifier, str) or not re.fullmatch(
                "[0-9a-f]{32}", identifier
            ):
                return None
            manifest = folder / f"winui-{identifier}.m3u8"
            if "#EXT-X-ENDLIST" in manifest.read_text(encoding="utf-8"):
                return identifier
        except (OSError, ValueError):
            pass
        return None

    @staticmethod
    def bundled_windows_encoder(binary):
        return bundled_windows_ffmpeg(binary)

    def video_tracks(self, binary, mode, extension=None):
        filters = video_preview_scale(binary, "scale='min(1280,iw)':-2")
        encoder = video_encoder_args()
        if os.name == "nt":
            encoder += ["-scenario", "live_streaming"]
            if mode == "gpu":
                encoder += ["-hw_encoding", "1"]
            elif self.bundled_windows_encoder(binary):
                encoder += ["-worker_threads", self.video_threads]
        if extension == "cine":
            filters = f"{CINE_PREVIEW_RATE},{filters}"
        elif os.name == "nt":
            # 为低帧率视频补帧，避免 Windows 分段播放器只识别音轨。
            filters += ",fps=fps='max(source_fps,8)'"
        return ["-map", "0:v:0", "-map", "0:a:0?", "-vf", filters, *encoder,
                "-pix_fmt", "nv12" if mode == "gpu" else "yuv420p",
                "-force_key_frames", "expr:gte(t,n_forced)"]

    def calibrate_encoder(self):
        def busy():
            with self.lock:
                return self.stopping or bool(self.leases)

        try:
            with self.lock:
                if self.lock.wait_for(lambda: self.stopping or bool(self.leases), timeout=1.5):
                    return
            binary = ffmpeg()
            if self.bundled_windows_encoder(binary) and self.encoder.load(binary) is None:
                # 编码器校准使用与实际兼容播放相同的启动路径。
                run = partial(run_segments, staged=staged_ffmpeg(binary))
                self.encoder.measure(binary, self.video_tracks, run, busy)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            with self.lock:
                self.encoder.measuring = False

    def generate(self, stream, path, copy_audio, *, row=None):
        stream.worker_at = time.monotonic()
        binary = ffmpeg()

        def publish(name, duration):
            if re.fullmatch(re.escape(stream.prefix) + r"-\d{6,}\.ts", name):
                with self.lock:
                    stream.add_segment(name, duration)
                    self.lock.notify_all()

        def report_duration(duration_ms):
            with self.lock:
                stream.duration_ms = duration_ms
                if stream.input_opened_at is None:
                    stream.input_opened_at = time.monotonic()

        def report_spawn(local):
            stream.local_decoder = local
            if stream.spawned_at is None:
                stream.spawned_at = time.monotonic()

        try:
            if not binary or stream.cancel.is_set():
                return
            input_threads = []
            decode = ()
            mode = "cpu"
            extension = Path(path).suffix.lower()[1:]
            if stream.mode == "stream-audio":
                tracks = ["-map", "0:a:0", "-vn"]
            elif stream.mode == "stream-copy":
                tracks = ["-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy"]
            else:
                # 解码和滤镜各自默认按核心数开线程，多路预览会成倍积累帧缓冲。
                input_threads = ["-filter_threads", "1", "-threads:v", self.video_threads]
                if extension in VVC_EXTENSIONS:
                    input_threads = ["-filter_threads", "1", "-threads:v", self.vvc_threads]
                elif row is not None and extension in {"mov", "mp4", "m4v", "mkv"}:
                    # 只查本机已缓存的编码信息，避免为解码线程数探测 NAS。
                    metadata = self.media.cached_metadata(row, allow_legacy=True) or {}
                    if metadata.get("codec") == "prores_raw":
                        input_threads = ["-filter_threads", self.prores_raw_filter_threads, "-threads:v", self.prores_raw_threads,
                                         "-thread_type:v", "slice"]
                    elif metadata.get("codec") == "vvc":
                        input_threads = ["-filter_threads", "1", "-threads:v", self.vvc_threads]
                    elif metadata.get("codec") == "hevc":
                        width, height = metadata.get("width"), metadata.get("height")
                        if type(width) is int and type(height) is int and width > 0 and height > 0 and width * height >= 3840 * 2160:
                            input_threads = ["-filter_threads", "1", "-threads:v", self.large_hevc_threads]
                if extension == "r3d":
                    decode = R3D_REDUCED_DECODE
                if self.encoder.path is not None and self.bundled_windows_encoder(binary):
                    mode = self.encoder.load(binary) or "cpu"
                tracks = self.video_tracks(binary, mode, extension)
            audio = (
                ["-c:a", "copy"]
                if copy_audio
                else ["-c:a", "aac", "-ac", "2", "-b:a", "128k"]
            )
            seek = ["-ss", f"{stream.offset_ms // 1000}.{stream.offset_ms % 1000:03d}"] if stream.offset_ms else []
            staged = staged_ffmpeg(binary) if self.bundled_windows_encoder(binary) else None
            if stream.cancel.is_set():
                return
            # 快速预览和侧栏可以同时启动，音频试听和整片转换各有自己的队列。
            def run(video_tracks, decode):
                if stream.launching_at is None:
                    stream.launching_at = time.monotonic()
                return run_segments([
                    binary,
                    "-nostdin",
                    "-hide_banner",
                    "-y",
                    "-loglevel",
                    "info",
                    "-nostats",
                    *input_threads,
                    *decode,
                    *seek,
                    "-i",
                    path,
                    *video_tracks,
                    *audio,
                    "-threads",
                    "2",
                    "-f",
                    "segment",
                    "-segment_time",
                    "1",
                    "-segment_format",
                    "mpegts",
                    "-segment_list",
                    "pipe:1",
                    "-segment_list_type",
                    "csv",
                    str(stream.folder / f"{stream.prefix}-%06d.ts"),
                ], publish, stream.cancel.is_set, report_duration=report_duration, report_spawn=report_spawn, staged=staged)

            code = run(tracks, decode)
            if decode and not stream.cancel.is_set() and not stream.segments:
                # JPEG 2000 的部分码流只能按全分辨率解码。分段尚未发布时可以重试。
                decode = ()
                code = run(tracks, decode)
            if mode == "gpu" and not stream.cancel.is_set() and (code != 0 or not stream.segments):
                self.encoder.save("cpu", {})
                # 还没有向播放器发布片段时，可以安全地用 CPU 重试本次请求。
                if not stream.segments:
                    code = run(self.video_tracks(binary, "cpu", extension), decode)
            if code == 0 and stream.segments and not stream.cancel.is_set():
                # 分段读取已结束。先在锁外写入本流专有的文件，避免慢写拖住其他播放。
                stream.manifest.write_bytes(stream.playlist(complete=True))
                temporary = None
                # 从中途开始的片段仅用于当前播放，不能作为整片离线缓存。
                if not stream.offset_ms:
                    record = self.record(stream.folder, stream.mode)
                    temporary = stream.folder / f"{stream.prefix}.json.tmp"
                    temporary.write_text(json.dumps(stream.identifier), encoding="utf-8")
                with self.lock:
                    # 写入期间可能已关闭预览。仍有有效会话时才原子发布缓存记录。
                    if stream.cancel.is_set():
                        return
                    if temporary is not None:
                        os.replace(temporary, record)
                        self.cache_revision += 1
                    stream.ready = True
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            with self.lock:
                stream.done = True
                retired = not stream.users
                if retired:
                    self.detach(stream)
                self.lock.notify_all()
            if retired:
                self.cleanup(stream)

    def release(self, lease, *, invalid=False):
        with self.lock:
            stream = self.leases.pop(lease, None)
            if stream is None:
                return
            if invalid:
                stream.ready = False
                if not stream.offset_ms and self.read_cache(stream.folder, stream.mode) == stream.identifier:
                    try:
                        self.record(stream.folder, stream.mode).unlink(missing_ok=True)
                        self.cache_revision += 1
                    except OSError:
                        pass
            stream.users.discard(lease)
            retired = not stream.users and stream.done
            if not stream.users:
                if retired:
                    self.detach(stream)
                else:
                    stream.cancel.set()
            self.lock.notify_all()
            if (stream.mode == "stream-encode" and not self.leases and not self.stopping and os.name == "nt"
                    and self.encoder.path is not None and self.encoder.choice is None and not self.encoder.measuring):
                self.encoder.measuring = True
                threading.Thread(target=self.calibrate_encoder, name="preview-encoder", daemon=True).start()
        if retired:
            self.cleanup(stream)

    def detach(self, stream):
        key = (stream.folder, stream.mode, stream.offset_ms)
        if self.streams.get(key) is stream:
            del self.streams[key]

    @staticmethod
    def cleanup(stream):
        # 缓存清理可能等待磁盘。保留本流的目录保护，释放播放锁后只清理本流的文件。
        try:
            if not stream.ready or stream.offset_ms:
                for path in stream.folder.glob(f"{stream.prefix}*"):
                    try:
                        path.unlink()
                    except OSError:
                        pass
        finally:
            stream.pin.__exit__(None, None, None)

    def status(self, lease):
        with self.lock:
            stream = self.leases.get(lease or "")
            return {
                "active": stream is not None,
                "complete": stream is not None and stream.ready,
                "failed": stream is None or (stream.done and not stream.ready),
                "available_ms": round(stream.available_seconds * 1000) if stream else 0,
                "duration_ms": stream.duration_ms if stream else 0,
                "local_decoder": stream.local_decoder if stream else False,
                "startup_ms": {
                    key: round((stamp - stream.queued_at) * 1000, 1)
                    for key, stamp in (("worker", stream.worker_at), ("launching", stream.launching_at),
                                       ("spawned", stream.spawned_at), ("input_opened", stream.input_opened_at),
                                       ("first_segment", stream.first_segment_at),
                                       ("manifest", stream.manifest_started_at)) if stamp is not None
                } if stream else {},
            }

    def serve(self, handler, path):
        match = re.fullmatch(r"/desktop-playback/([a-f0-9]{32})/([a-z0-9.-]+)", path)
        if not match:
            return handler.reply({"error": "预览地址无效"}, 404)
        lease, name = match.groups()
        with self.lock:
            stream = self.leases.get(lease)
        if stream is None or not re.fullmatch(
            re.escape(stream.prefix) + r"(\.m3u8|-\d{6,}\.ts)", name
        ):
            return handler.reply({"error": "预览已关闭"}, 404)
        target = stream.folder / name
        manifest = target.suffix == ".m3u8"
        deadline = time.monotonic() + 12
        while True:
            with self.lock:
                if self.leases.get(lease) is not stream or stream.cancel.is_set():
                    break
                done, complete = stream.done, stream.ready
                if done and not complete:
                    break
                now = time.monotonic()
                playlist = None
                if manifest and not complete and stream.initial_window_ready(now, deadline=deadline):
                    if stream.manifest_started_at is None:
                        stream.manifest_started_at = now
                    playlist = stream.playlist()
                if not complete and playlist is None and (manifest or name not in stream.segments):
                    remaining = deadline - now
                    if remaining <= 0:
                        break
                    if manifest and stream.prefill_until is not None and stream.prefill_until > now:
                        remaining = min(remaining, stream.prefill_until - now)
                    self.lock.wait(remaining)
                    continue
            try:
                if manifest:
                    if complete:
                        playlist = target.read_bytes()
                    self.send_headers(handler, "application/vnd.apple.mpegurl", len(playlist))
                    handler.wfile.write(playlist)
                else:
                    with target.open("rb") as source:
                        self.send_headers(handler, "video/mp2t", os.fstat(source.fileno()).st_size)
                        shutil.copyfileobj(source, handler.wfile)
                return
            except (FileNotFoundError, PermissionError):
                if done or time.monotonic() >= deadline:
                    break
                time.sleep(0.04)
        return handler.reply({"error": "兼容视频流暂不可用"}, 404)

    @staticmethod
    def send_headers(handler, content_type, length):
        handler.send_response(200)
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(length))
        handler.end_headers()

    def close(self):
        with self.lock:
            self.stopping = True
            leases = tuple(self.leases)
        for lease in leases:
            self.release(lease)
        self.executor.shutdown(wait=False)
        self.audio_executor.shutdown(wait=False)
        self.seek_executor.shutdown(wait=False)
