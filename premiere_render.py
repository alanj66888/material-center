"""让 Premiere Pro 在本机临时工程中渲染指定序列的一帧。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from media_support import check_cancelled, ffmpeg, run
from premiere import TICKS_PER_SECOND, render_target, stage_render_project
from project_frame_jobs import ProjectFrameRenderer


PRESET_FOLDER = "MediaIO/systempresets/3F3F3F3F_504E4720"
PRESETS = ("PNG Sequence with Alpha (Match Source).epr", "PNG Sequence (Match Source).epr")
VIDEO_PRESET_FOLDER = "MediaIO/systempresets/4E49434B_48323634"
VIDEO_PRESETS = ("Match Source - Adaptive Low Bitrate.epr", "02 - Match Source - Low bitrate.epr")
SCRIPT = """
function record(line) {
    var file = new File(job.status);
    file.encoding = "UTF-8";
    if (file.open("w")) {
        file.writeln(line);
        file.close();
    }
}

function checkpoint() {
    if (!new File(job.active).exists) throw "cancelled";
}

function hasOfflineMedia(chosen, sequences) {
    var byProjectItem = {};
    for (var i = 0; i < sequences.numSequences; i++) {
        var entry = sequences[i];
        if (entry.projectItem) byProjectItem[entry.projectItem.nodeId] = entry;
    }
    var visited = {};
    var pending = [chosen];
    while (pending.length) {
        var sequence = pending.pop();
        if (visited[sequence.sequenceID]) continue;
        visited[sequence.sequenceID] = true;
        var video = sequence.videoTracks;
        var audio = sequence.audioTracks;
        var total = video.numTracks + (job.entire ? audio.numTracks : 0);
        for (var t = 0; t < total; t++) {
            var track = t < video.numTracks ? video[t] : audio[t - video.numTracks];
            if (track.isMuted()) continue;
            for (var c = 0; c < track.clips.numItems; c++) {
                var clip = track.clips[c];
                if (!clip.projectItem || clip.disabled) continue;
                if (!job.entire && sequence === chosen &&
                    (Number(clip.start.ticks) > Number(job.start) || Number(clip.end.ticks) <= Number(job.start))) continue;
                var item = clip.projectItem;
                if (item.isOffline()) return true;
                if (byProjectItem[item.nodeId]) pending.push(byProjectItem[item.nodeId]);
            }
        }
    }
    return false;
}

var scratch = null;
var result = "";
try {
    checkpoint();
    if (app.isDocumentOpen()) throw "open";
    record("importing");
    if (!app.openDocument(job.scratch, true, true, true, true)) throw "scratch";
    scratch = app.project;
    record("imported");
    checkpoint();
    var chosen = null;
    for (var index = 0; index < scratch.sequences.numSequences; index++) {
        var sequence = scratch.sequences[index];
        if (String(sequence.sequenceID).toLowerCase() === job.sequence) {
            chosen = sequence;
            break;
        }
    }
    if (!chosen) throw "sequence";
    record("checking-media");
    if (hasOfflineMedia(chosen, scratch.sequences)) throw "offline";
    if (!job.entire) setFrameRange(chosen);
    checkpoint();
    record("exporting");
    var exported = chosen.exportAsMediaDirect(job.output, job.preset, job.entire ? 0 : 1);
    if (exported === false) throw "export";
    result = "ready";
} catch (error) {
    result = "error:" + error;
} finally {
    if (scratch) scratch.closeDocument(false, false);
    record(result);
    if (!app.isDocumentOpen()) app.quit();
}

function setFrameRange(chosen) {
    if (String(chosen.timebase) !== job.frameTicks) throw "timebase";
    // Premiere 会将标记对齐到音频采样格，留出余量防止入点落进上一视频帧。
    var start = Number(job.start);
    var end = Number(job.end);
    var tolerance = Math.min(Number(job.frameTicks) / 8, 254016000000 / 8000);
    chosen.setInPoint((start + tolerance * 0.75) / 254016000000);
    chosen.setOutPoint((end - tolerance * 0.5) / 254016000000);
    var actualStart = Number(chosen.getInPointAsTime().ticks);
    var actualEnd = Number(chosen.getOutPointAsTime().ticks);
    if (!(actualStart >= start && actualStart <= start + tolerance &&
          actualEnd <= end && actualEnd >= end - tolerance && actualEnd > actualStart)) {
        throw "range:" + actualStart + "," + actualEnd + " expected:" + job.start + "," + job.end;
    }
}
"""


def _windows_installations():
    import winreg

    for key in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as registry:
                for index in range(winreg.QueryInfoKey(registry)[0]):
                    try:
                        name = winreg.EnumKey(registry, index)
                        with winreg.OpenKey(registry, name) as installed:
                            title = winreg.QueryValueEx(installed, "DisplayName")[0]
                            if title.startswith("Adobe Premiere Pro"):
                                location = winreg.QueryValueEx(installed, "InstallLocation")[0]
                                if location:
                                    root = Path(location)
                                    yield root / title
                                    yield root
                    except (OSError, TypeError, AttributeError):
                        continue
        except OSError:
            continue
    for name in ("ProgramW6432", "ProgramFiles"):
        if root := os.environ.get(name):
            yield from (Path(root) / "Adobe").glob("Adobe Premiere Pro*")


def find_premiere():
    if configured := os.environ.get("SUCAIYU_PREMIERE"):
        executable = Path(configured)
        if executable.is_absolute() and executable.is_file():
            return executable
    if os.name == "nt":
        candidates = (app / "Adobe Premiere Pro.exe" for app in _windows_installations())
    elif sys.platform == "darwin":
        apps = Path("/Applications").glob("Adobe Premiere Pro*")
        bundles = [bundle for app in apps for bundle in ([app] if app.suffix == ".app" else app.glob("*.app"))]
        candidates = (bundle / "Contents/MacOS/Adobe Premiere Pro" for bundle in bundles)
    else:
        return None
    return next((path for path in sorted(set(candidates), reverse=True)
                 if path.is_file() and os.access(path, os.X_OK)), None)


def _preset(executable, *, entire=False):
    parent = executable.parent
    folder, names = (VIDEO_PRESET_FOLDER, VIDEO_PRESETS) if entire else (PRESET_FOLDER, PRESETS)
    for base in (parent, parent.parent, parent.parent / "Resources", parent.parent.parent):
        for name in names:
            path = base / folder / name
            if path.is_file():
                return path
    format_name = "H.264" if entire else "PNG 序列"
    raise ValueError(f"当前 Premiere Pro 安装缺少{format_name}预设")


def _premiere_running():
    if os.name == "nt":
        tasklist = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/tasklist.exe"
        result = subprocess.run([str(tasklist), "/FO", "CSV", "/NH", "/FI", "IMAGENAME eq Adobe Premiere Pro.exe"],
                                capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, check=True, timeout=5)
        return b'"adobe premiere pro.exe",' in result.stdout.lower()
    result = subprocess.run(["/bin/ps", "-axo", "comm="], capture_output=True, check=True, timeout=5)
    return any(line.strip().endswith(b"/Adobe Premiere Pro") for line in result.stdout.splitlines())


def _script_path(path):
    # Windows 旧版 ExtendScript 的启动参数在包含非 ASCII 时可能读不到脚本。
    if os.name == "nt" and not str(path).isascii():
        import ctypes

        buffer = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
        if 0 < size < len(buffer):
            return buffer.value
    return str(path)


def _launch(executable, script, active, cancelled, *, timeout=150):
    check_cancelled(cancelled)
    arguments = [str(executable), "--console", "es.processFile", _script_path(script)]
    options = {}
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        options["startupinfo"] = startup
    process = subprocess.Popen(arguments, cwd=executable.parent, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
    try:
        deadline = time.monotonic() + timeout
        while process.poll() is None:
            if cancelled():
                active.unlink(missing_ok=True)
            if time.monotonic() >= deadline:
                raise TimeoutError("Premiere Pro 预览超时。请检查工程版本和素材链接。")
            time.sleep(0.15)
    finally:
        active.unlink(missing_ok=True)
    check_cancelled(cancelled)


def _render(executable, project, selection, offset, output, cancelled):
    check_cancelled(cancelled)
    if _premiere_running():
        raise ValueError("Premiere Pro 正在运行。保存工作并关闭 Premiere Pro 后可生成新预览。")
    identifier, ticks, start, end = render_target(project, selection, offset, lambda: check_cancelled(cancelled))
    entire = offset is None
    preset = _preset(executable, entire=True) if entire else _preset(executable)
    binary = ffmpeg() if entire else None
    if entire and not binary:
        raise ValueError("当前版本缺少验证播放预览的解码器")
    with tempfile.TemporaryDirectory(prefix="mc-premiere-", ignore_cleanup_errors=True) as temporary:
        # Adobe 在工程导入过程中混用原生路径与文件 URL，使用展开后的本机目录。
        folder = Path(temporary).resolve()
        status = folder / "status.txt"
        active = folder / "request.active"
        active.touch()
        scratch = folder / "isolated.prproj"
        stage_render_project(project, scratch, lambda: check_cancelled(cancelled))
        rendered = folder / ("sequence.mp4" if entire else "frame.png")
        parameters = {
            "sequence": identifier, "frameTicks": str(ticks), "start": str(start), "end": str(end),
            "preset": str(preset), "status": str(status), "active": str(active),
            "scratch": str(scratch), "output": str(rendered), "entire": entire,
        }
        script = folder / "render.jsx"
        script.write_text("var job = " + json.dumps(parameters, ensure_ascii=True) + ";\n" + SCRIPT, encoding="utf-8")
        if entire:
            _launch(executable, script, active, cancelled, timeout=max(600, 150 + 6 * end / TICKS_PER_SECOND))
        else:
            _launch(executable, script, active, cancelled)
        message = status.read_text(encoding="utf-8-sig").strip() if status.is_file() else ""
        if message != "ready":
            detail = {
                "error:open": "Premiere Pro 有正在编辑的工程",
                "error:scratch": "Premiere Pro 无法打开本机临时工程，请检查工程版本",
                "error:sequence": "Premiere Pro 无法找到对应的序列",
                "error:offline": "导入的序列还包含离线素材",
                "error:range": "Premiere Pro 无法精确选择这一帧",
                "error:timebase": "导入后的序列帧率与原工程不一致",
                "exporting": "Premiere Pro 在导出时退出",
                "importing": "Premiere Pro 在导入序列时退出",
            }.get(message, "Premiere Pro 未完成预览导出" + (f" · {message[6:206]}" if message.startswith("error:") else ""))
            raise ValueError(detail)
        if entire:
            if not rendered.is_file():
                raise ValueError("Premiere Pro 未生成序列视频")
            decoded = run([binary, "-v", "error", "-nostdin", "-xerror", "-i", str(rendered),
                           "-map", "0:v:0", "-frames:v", "1", "-c:v", "mjpeg", "-f", "null", "-"],
                          timeout=30, cancelled=cancelled)
            if decoded.returncode:
                raise ValueError("无法解码生成的序列预览")
            shutil.move(rendered, output)
        else:
            _save_frame(folder, output)


def _save_frame(folder, output):
    from PIL import Image

    frames = list(folder.glob("frame*.png"))
    if len(frames) != 1:
        raise ValueError("Premiere Pro 未生成恰好一张预览画面")
    with Image.open(frames[0]) as image:
        image.thumbnail((1600, 1600), reducing_gap=2)
        with image.convert("RGBA") as pixels:
            pixels.save(output, "PNG", compress_level=2)


def render_still(executable, project, selection, offset, output, cancelled):
    _render(executable, project, selection, offset, output, cancelled)


class PremiereRenderer(ProjectFrameRenderer):
    cache_prefix = "premiere"
    selection_label = "序列"
    missing_renderer = "本机未找到 Premiere Pro。安装 Premiere Pro 后可生成序列画面。"

    def read_timeline(self, row, selection):
        folder = self.media.premiere_cache_path(row, selection).parent
        return self.media.premiere_preview(row, sequence=selection, cached_only=True)["timeline"], folder

    def find_renderer(self):
        return find_premiere()

    def start_sequence(self, row, selection, *, cached_only=False, refresh=False):
        if type(selection) is not int:
            raise ValueError("无效的 Premiere Pro 序列编号")
        timeline, folder = self.read_timeline(row, selection)
        if timeline is None:
            return {"state": "unavailable", "message": "请先打开所选序列的时间线"}
        if not timeline.get("duration"):
            return {"state": "unavailable", "message": "所选序列没有可播放的内容"}
        target = folder / f"premiere-sequence-v1-{selection}.mp4"
        return self._submit(row, selection, None, target, cached_only, refresh, "这个序列的播放预览")

    def render(self, executable, project, selection, offset, output, cancelled):
        _render(executable, project, selection, offset, output, cancelled)
