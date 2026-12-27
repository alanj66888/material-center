"""调用本机 After Effects 渲染器，生成可离线查看的合成预览。"""

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from media_support import MediaSupport, check_cancelled, ffmpeg, run, video_encoder_args
from project_frame_jobs import ProjectFrameRenderer


def find_aerender():
    configured = os.environ.get("SUCAIYU_AERENDER")
    if configured:
        path = Path(configured)
        if path.is_absolute() and path.is_file() and (os.name != "nt" or path.suffix.lower() == ".exe"):
            return path
    if os.name == "nt":
        import winreg

        roots = []
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Adobe\After Effects") as registry:
                for index in range(winreg.QueryInfoKey(registry)[0]):
                    version = winreg.EnumKey(registry, index)
                    try:
                        with winreg.OpenKey(registry, version) as installed:
                            roots.append(Path(winreg.QueryValueEx(installed, "InstallPath")[0]))
                    except OSError:
                        continue
        except OSError:
            pass
        for name in ("ProgramW6432", "ProgramFiles"):
            if base := os.environ.get(name):
                roots.extend((Path(base) / "Adobe").glob("Adobe After Effects*"))
        for app in sorted(set(roots), reverse=True):
            for candidate in (app / "Support Files" / "aerender.exe", app / "aerender.exe"):
                if candidate.is_file():
                    return candidate
    elif sys.platform == "darwin":
        for app in sorted(Path("/Applications").glob("Adobe After Effects*"), reverse=True):
            for candidate in (app / "aerender", app / "Contents/MacOS/aerender",
                              *app.glob("*.app/Contents/MacOS/aerender")):
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return candidate
    return None


def _stop_renderer(process):
    if process.poll() is None:
        if os.name == "nt":
            taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
            try:
                subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                               timeout=5, creationflags=subprocess.CREATE_NO_WINDOW, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.kill()
    process.wait(timeout=5)


def _render_error(log_path):
    try:
        with log_path.open("rb") as log:
            log.seek(max(0, log_path.stat().st_size - 4096))
            data = log.read()
    except OSError:
        return ""
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        text = data.decode("mbcs" if os.name == "nt" else "utf-8", errors="replace")
    return next((line.strip()[:250] for line in reversed(text.splitlines())
                 if line.lstrip().lower().startswith(("aerender error", "error:", "error ("))), "")


def _run_renderer(arguments, folder, cancelled, deadline):
    log_path = folder / "renderer.log"
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
               if os.name == "nt" else {"start_new_session": True})
    # 让 aerender 自己写日志，避免 Adobe 常驻子进程继承本机缓存文件的句柄。
    with subprocess.Popen([*arguments, "-log", str(log_path)], cwd=folder, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options) as process:
        try:
            while process.poll() is None:
                check_cancelled(cancelled)
                if time.monotonic() >= deadline:
                    raise TimeoutError("After Effects 生成预览超时")
                time.sleep(0.1)
        finally:
            _stop_renderer(process)
    if process.returncode:
        detail = _render_error(log_path)
        raise ValueError(f"After Effects 渲染失败（{process.returncode}）" + (f" · {detail}" if detail else ""))


def _decode_rendered_frame(rendered, output, cancelled):
    from PIL import Image, UnidentifiedImageError

    try:
        image = Image.open(rendered)
    except UnidentifiedImageError:
        binary = ffmpeg()
        if not binary:
            raise ValueError("当前版本缺少读取渲染输出的解码器")
        # 轻量版 FFmpeg 的 PNG 编码需要外部 zlib，用 TGA 无损传递颜色和透明度。
        extracted = rendered.parent / "extracted.tga"
        process = run([binary, "-v", "error", "-nostdin", "-y", "-i", str(rendered), "-map", "0:v:0",
                       "-frames:v", "1", "-vf", "scale='min(1600,iw)':'min(1600,ih)':force_original_aspect_ratio=decrease",
                       "-c:v", "targa", "-pix_fmt", "bgra", "-update", "1", str(extracted)],
                      timeout=30, cancelled=cancelled)
        if process.returncode or not extracted.is_file():
            raise ValueError("无法读取 After Effects 渲染画面")
        image = Image.open(extracted)
    with image:
        image.thumbnail((1600, 1600), reducing_gap=2)
        with image.convert("RGBA") as pixels:
            pixels.save(output, "PNG", compress_level=2)


def _wait_for_output(folder, output, cancelled, deadline):
    # aerender 可能先退出，实际渲染进程随后写完画面。等画面稳定并能解码后再发布。
    previous = None
    rejected_at = None
    while time.monotonic() < deadline:
        check_cancelled(cancelled)
        files = sorted(path for path in folder.glob("frame_*") if path.is_file() and not path.is_symlink()
                       and path.suffix.lower() not in {".wav", ".aif", ".aiff", ".mp3"})
        if files:
            rendered = files[0]
            stat = rendered.stat()
            signature = (rendered, stat.st_size, stat.st_mtime_ns)
            if signature != previous:
                previous, rejected_at = signature, None
            elif stat.st_size:
                try:
                    _decode_rendered_frame(rendered, output, cancelled)
                    return
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    check_cancelled(cancelled)
                    now = time.monotonic()
                    if rejected_at is not None and now - rejected_at >= 3:
                        raise
                    rejected_at = now if rejected_at is None else rejected_at
                    time.sleep(0.5)
        if detail := _render_error(folder / "renderer.log"):
            raise ValueError(f"After Effects 渲染失败 · {detail}")
        time.sleep(0.25)
    raise TimeoutError("After Effects 在 3 分钟内未生成可读取的画面")


def render_still(executable, project, composition, offset, output, cancelled):
    from after_effects import render_target

    check_cancelled(cancelled)
    selector, frame = render_target(project, composition, offset)
    with tempfile.TemporaryDirectory(dir=output.parent, ignore_cleanup_errors=True) as directory:
        folder = Path(directory)
        # 让 Adobe 使用对应项目和语言的输出模块，按实际输出内容读取第一帧。
        destination = folder / "frame_[#####].mov"
        deadline = time.monotonic() + 180
        _run_renderer([str(executable), "-project", str(project), *selector,
                       "-s", str(frame), "-e", str(frame), "-output", str(destination),
                       "-close", "DO_NOT_SAVE_CHANGES"], folder, cancelled, deadline)
        _wait_for_output(folder, output, cancelled, deadline)


def _movie_info(binary, path, cancelled):
    process = run([binary, "-hide_banner", "-nostdin", "-i", str(path)], timeout=30, cancelled=cancelled)
    return MediaSupport.video_metadata(process.stderr.decode("utf-8", errors="replace"))


def _complete_movie(info, expected, rate):
    duration = info.get("duration")
    return info.get("codec") and duration is not None and abs(duration - expected) <= max(0.05, 1.1 / rate)


def _wait_for_movie(binary, movie, expected, rate, cancelled, deadline):
    previous = rejected = None
    while time.monotonic() < deadline:
        check_cancelled(cancelled)
        if detail := _render_error(movie.parent / "renderer.log"):
            raise ValueError(f"After Effects 渲染失败 · {detail}")
        if movie.is_file():
            current = movie.stat()
            stamp = (current.st_size, current.st_mtime_ns)
            if stamp == previous and stamp != rejected and stamp[0] > 0:
                info = _movie_info(binary, movie, cancelled)
                if _complete_movie(info, expected, rate):
                    return info
                rejected = stamp
        else:
            stamp = None
        previous = stamp
        time.sleep(0.25)
    raise TimeoutError("After Effects 未生成完整的合成视频，请检查工程素材链接与电影输出设置")


def _playable_movie(binary, movie, output, info, expected, rate, cancelled):
    # 已兼容的视频只换封装。中间电影保留音轨，按本机编码器生成可播放缓存。
    copy_video = (info["codec"] == "h264" and info.get("pixel_format") in {"yuv420p", "yuvj420p"}
                  and max(info["width"], info["height"]) <= 1280)
    video = ["-c:v", "copy"] if copy_video else [
        "-vf", "scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
        *video_encoder_args(), "-pix_fmt", "yuv420p",
    ]
    audio = ["-c:a", "copy"] if info.get("audio_codec") == "aac" else ["-c:a", "aac", "-b:a", "160k"]
    process = run([binary, "-v", "error", "-nostdin", "-xerror", "-y", "-filter_threads", "1", "-threads", "2",
                   "-i", str(movie), "-map", "0:v:0", "-map", "0:a:0?", *video, *audio,
                   "-movflags", "+faststart", "-threads", "2", str(output)],
                  timeout=max(120, 30 + 3 * expected), cancelled=cancelled)
    if process.returncode or not output.is_file():
        detail = process.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise ValueError("无法生成可播放的合成缓存" + (f" · {detail[0][:160]}" if detail else ""))
    result = _movie_info(binary, output, cancelled)
    if not _complete_movie(result, expected, rate) or result["codec"] != "h264" or (
        info.get("audio_codec") and result.get("audio_codec") != "aac"
    ):
        raise ValueError("合成缓存的播放时长或音轨不完整")


def render_composition(executable, project, composition, output, cancelled):
    from after_effects import render_span

    check_cancelled(cancelled)
    binary = ffmpeg()
    if not binary:
        raise ValueError("当前版本缺少生成合成播放预览的解码器")
    selector, first, last, rate = render_span(project, composition)
    expected = (last - first + 1) / rate
    with tempfile.TemporaryDirectory(dir=output.parent, ignore_cleanup_errors=True) as directory:
        folder = Path(directory)
        movie = folder / "composition.mov"
        deadline = time.monotonic() + max(180, 60 + 6 * expected)
        _run_renderer([str(executable), "-project", str(project), *selector, "-s", str(first), "-e", str(last),
                       "-output", str(movie), "-close", "DO_NOT_SAVE_CHANGES"], folder, cancelled, deadline)
        info = _wait_for_movie(binary, movie, expected, rate, cancelled, deadline)
        _playable_movie(binary, movie, output, info, expected, rate, cancelled)


class AfterEffectsRenderer(ProjectFrameRenderer):
    cache_prefix = "after-effects"
    selection_label = "合成"
    missing_renderer = "本机未找到 After Effects 渲染器。安装 After Effects 后可生成合成画面。"

    def read_timeline(self, row, selection):
        folder = self.media.after_effects_cache_path(row, selection).parent
        return self.media.after_effects_preview(row, composition=selection, cached_only=True)["timeline"], folder

    def find_renderer(self):
        return find_aerender()

    def start_composition(self, row, selection, *, cached_only=False, refresh=False):
        if type(selection) is not int:
            raise ValueError("无效的 After Effects 合成编号")
        timeline, folder = self.read_timeline(row, selection)
        if timeline is None:
            return {"state": "unavailable", "message": "请先打开所选合成的时间线"}
        if not timeline.get("duration") or not timeline.get("frame_rate"):
            return {"state": "unavailable", "message": "所选合成没有可播放的内容"}
        target = folder / f"after-effects-composition-v1-{selection}.mp4"
        return self._submit(row, selection, None, target, cached_only, refresh, "这个合成的播放预览")

    def render(self, executable, project, selection, offset, output, cancelled):
        if offset is None:
            render_composition(executable, project, selection, output, cancelled)
        else:
            render_still(executable, project, selection, offset, output, cancelled)
