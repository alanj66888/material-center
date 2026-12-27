"""用隔离素材启动真实 WinUI 窗口，验证浏览、协作数据与原生播放。"""

import argparse
import ctypes
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageGrab
from smoke_native import generate_media


ROOT = Path(__file__).resolve().parents[1]
EXECUTABLE = (
    ROOT
    / "desktop/winui/bin/Release/net10.0-windows10.0.26100.0/win-x64/MaterialCenter.WinUI.exe"
)


def capture_window(hwnd, target):
    from ctypes import wintypes

    user = ctypes.windll.user32
    user.SetProcessDPIAware()
    user.GetForegroundWindow.restype = wintypes.HWND
    user.SetForegroundWindow(wintypes.HWND(hwnd))
    time.sleep(0.15)
    # WinUI 由合成器绘制，PrintWindow 会返回白图；仅截取已在前台的测试窗口客户区。
    if user.GetForegroundWindow() != hwnd:
        raise RuntimeError("测试窗口未获得前台，跳过截图以免截入其他应用")
    area = wintypes.RECT()
    origin = wintypes.POINT(0, 0)
    user.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(area))
    user.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(origin))
    ImageGrab.grab(
        bbox=(origin.x, origin.y, origin.x + area.right, origin.y + area.bottom)
    ).save(target)


def fixtures(source):
    folder = source / "品牌项目/风光"
    folder.mkdir(parents=True)
    palettes = [
        ("晨光山脊", "#adc4d1", "#526c80", "#81999f"),
        ("海岸远景", "#b8d1df", "#557f95", "#82aeb1"),
        ("森林晨雾", "#aec6b9", "#547c71", "#88a89b"),
        ("湖畔秋色", "#bfb2cd", "#696b88", "#969bae"),
        ("原野暮色", "#d0be9e", "#8d7f62", "#b0a58c"),
        ("远山日落", "#dab4a2", "#8e7379", "#ba9998"),
    ]
    for name, sky, mountains, foreground in palettes:
        image = Image.new("RGB", (1920, 1080), sky)
        draw = ImageDraw.Draw(image)
        draw.ellipse((1370, 150, 1530, 310), fill="#ffe7ae")
        draw.polygon(
            [
                (0, 900),
                (600, 280),
                (1020, 800),
                (1460, 500),
                (1920, 940),
                (1920, 1080),
                (0, 1080),
            ],
            fill=mountains,
        )
        draw.polygon(
            [
                (0, 960),
                (630, 690),
                (1260, 990),
                (1630, 790),
                (1920, 930),
                (1920, 1080),
                (0, 1080),
            ],
            fill=foreground,
        )
        image.save(folder / f"{name}.jpg", quality=90)
    texts = source / "品牌项目/项目文档"
    texts.mkdir()
    (source / "品牌项目/空目录").mkdir()
    for index in range(230):
        (texts / f"参考资料-{index:04}.txt").write_text(
            "隔离自动验证素材，不连接真实 NAS。", encoding="utf-8"
        )
    # 让真实图片位于分页边界两侧，其他项只用于填充目录索引。
    quick = source / "快速预览"
    quick.mkdir()
    sample = next(folder.glob("*.jpg"))
    for index in range(162):
        if index in (159, 160, 161):
            shutil.copyfile(sample, quick / f"Asset-{index:04}.jpg")
        else:
            (quick / f"Asset-{index:04}.txt").write_text("分页样例", encoding="utf-8")
    for label, count in [("目录2", 1), ("目录10", 2)]:
        ordered = source / "目录排序" / label
        ordered.mkdir(parents=True)
        for index in range(count):
            (ordered / f"素材-{index}.txt").write_text("排序样例", encoding="utf-8")
    generate_media(source / "播放测试")
    compatible = source / "兼容播放"
    compatible.mkdir()
    broken = source / "损坏播放"
    broken.mkdir()
    (broken / "损坏视频.mp4").write_bytes(b"invalid media")
    ffmpeg = os.environ.get("SUCAIYU_FFMPEG") or shutil.which("ffmpeg")
    for name in ("测试视频.mp4", "测试音频.wav"):
        # NUT 容器能由 FFmpeg 读取，不能由 Windows 媒体播放器直接打开。
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(source / "播放测试" / name),
                "-c",
                "copy",
                "-f",
                "nut",
                str(compatible / name),
            ],
            check=True,
            timeout=20,
        )


def seed_large_index(directory, source):
    sys.path.insert(0, str(ROOT))
    import server

    source.mkdir()
    server.DATA = directory
    server.initialize()
    total = 120_013
    with server.db() as connection:
        triggers = list(
            connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE name IN ('catalog_insert','catalog_folder_totals_insert')"
            )
        )
        for trigger in triggers:
            connection.execute(f'DROP TRIGGER "{trigger["name"]}"')
        root = connection.execute(
            "INSERT INTO roots(path) VALUES(?)", (str(source),)
        ).lastrowid
        connection.execute("INSERT INTO directories(root,folder) VALUES(?, '.')", (root,))
        connection.executemany(
            "INSERT INTO files(root,path,folder,name,ext,kind,size,modified,missing,name_key) VALUES(?,? ,'.',?,'txt','other',32,0,0,?)",
            (
                (root, str(source / (name := f"Asset-{n:06}.txt")), name, name.lower())
                for n in range(1, total + 1)
            ),
        )
        connection.execute(
            "INSERT INTO catalog_folder_totals VALUES(?,'.',?,?,0)",
            (root, total, total * 32),
        )
        connection.execute("INSERT INTO file_search(file_search) VALUES('rebuild')")
        for trigger in triggers:
            connection.execute(trigger["sql"])
    connection.close()


def cover_fixtures(source):
    source.mkdir()
    with io.BytesIO() as buffer:
        Image.new("RGB", (400, 250), "#526c80").save(buffer, format="JPEG")
        sample = buffer.getvalue()
    for index in range(1800):
        (source / f"Asset-{index:04}.jpg").write_bytes(sample)


def grid_cache_fixtures(source):
    with io.BytesIO() as buffer:
        Image.effect_noise((1200, 800), 35).convert("RGB").save(buffer, "JPEG")
        sample = buffer.getvalue()
    for folder in range(8):
        directory = source / f"场景-{folder:02}"
        if folder == 4:
            directory = directory / "分支" / "原片"
        directory.mkdir(parents=True)
        for index in range(48):
            (directory / f"Asset-{index:02}.jpg").write_bytes(sample)


def browser_layout_fixtures(source):
    source.mkdir()
    with io.BytesIO() as buffer:
        Image.new("RGB", (320, 180), "#526c80").save(buffer, "JPEG")
        sample = buffer.getvalue()
    for index in range(30):
        folder = source / f"项目目录 {index + 1:02}"
        folder.mkdir()
        if index % 2 == 0:
            (folder / "封面.jpg").write_bytes(sample)
    for index in range(100):
        (source / f"素材 {index + 1:03}.jpg").write_bytes(sample)


def stream_fixtures(source):
    source.mkdir(exist_ok=True)
    ffmpeg = os.environ.get("SUCAIYU_FFMPEG") or shutil.which("ffmpeg")
    for name, codec, duration, resolution in (
        ("重编码.mp4", "mpeg4", 90, "1280x720"),
        ("换封装.mp4", "libx264", 12, "960x540"),
    ):
        encoder = ["-preset", "ultrafast", "-g", "24"] if codec == "libx264" else []
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=size={resolution}:rate=24:duration={duration}",
                "-c:v",
                codec,
                *encoder,
                "-threads",
                "2",
                "-f",
                "nut",
                str(source / name),
            ],
            check=True,
            timeout=45,
        )
    shutil.copyfile(source / "重编码.mp4", source / "中断播放.mp4")
    shutil.copyfile(source / "重编码.mp4", source / "试听并发.mp4")
    # 两次未生成位置的测试各用独立的长素材，避免命中前一项测试已写完的播放缓存。
    subprocess.run([
        ffmpeg, "-v", "error", "-stream_loop", "1", "-i", str(source / "重编码.mp4"),
        "-c", "copy", "-f", "nut", str(source / "未缓冲定位.mp4"),
    ], check=True, timeout=20)
    shutil.copyfile(source / "未缓冲定位.mp4", source / "快速定位.mp4")
    for name in ("并行首段.mp4", "并行第二段.mp4"):
        shutil.copyfile(source / "重编码.mp4", source / name)
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=45",
        "-c:a", "flac", "-f", "nut", str(source / "分段音频.m4a"),
    ], check=True, timeout=20)
    subprocess.run([
        ffmpeg, "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=5/8:duration=12",
        "-f", "lavfi", "-i", "sine=frequency=510:sample_rate=48000:duration=12",
        "-c:v", "mpeg4", "-c:a", "aac", "-f", "nut", str(source / "低帧率带音轨.mp4"),
    ], check=True, timeout=20)


def verify_bundled_av1(binary, directory):
    """强制关闭硬解，用真实样片验证随包二进制具备 AV1 软件回退。"""
    system = os.environ.get("SUCAIYU_FFMPEG") or shutil.which("ffmpeg")
    clip = directory / "AV1 软件解码.mkv"
    subprocess.run([
        system, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
        "-frames:v", "6", "-c:v", "libaom-av1", "-cpu-used", "8", "-threads", "2", str(clip),
    ], check=True, timeout=20)
    frame = directory / "AV1 首帧.jpg"
    subprocess.run([
        str(binary), "-v", "error", "-xerror", "-hwaccel", "none", "-i", str(clip),
        "-frames:v", "1", "-c:v", "mjpeg", "-f", "image2", str(frame),
    ], check=True, timeout=20)
    with Image.open(frame) as image:
        if image.size != (320, 180):
            raise ValueError("随包 FFmpeg 未输出尺寸正确的 AV1 帧")


def recovery_fixtures(source):
    source.mkdir(exist_ok=True)
    binary = os.environ.get("SUCAIYU_FFMPEG") or shutil.which("ffmpeg")
    for name, format in (
        ("恢复播放.mp4", "yuv420p"),
        ("十位四二二.mp4", "yuv422p10le"),
    ):
        subprocess.run(
            [
                binary,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=640x360:rate=24:duration=16",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                format,
                str(source / name),
            ],
            timeout=30,
            check=True,
        )


@contextmanager
def mapped_unc_source(source):
    drives = ctypes.windll.kernel32.GetLogicalDrives()
    letter = next((code for code in range(ord("Z"), ord("P") - 1, -1)
                   if not drives & (1 << (code - ord("A")))), None)
    if letter is None:
        raise RuntimeError("没有空闲盘符可用于隔离 SMB 测试")
    device = chr(letter) + ":"
    target = source.drive
    subprocess.run(["net", "use", device, target, "/persistent:no"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True, timeout=15)
    try:
        yield Path(device + "\\", *source.parts[1:])
    finally:
        remote = ctypes.create_unicode_buffer(1024)
        length = ctypes.c_uint32(len(remote))
        result = ctypes.windll.mpr.WNetGetConnectionW(device, remote, ctypes.byref(length))
        if result == 0 and remote.value.casefold() == target.casefold():
            subprocess.run(["net", "use", device, "/delete"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, check=True, timeout=15)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--executable", type=Path, default=EXECUTABLE)
    parser.add_argument("--screenshot", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--resume-layout", default="grid", choices=("grid", "list"))
    parser.add_argument("--bundled-media", action="store_true", help="程序仅可使用随包解码器")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--large", action="store_true")
    modes.add_argument("--covers", action="store_true")
    modes.add_argument("--grid-cache", nargs="?", const="local", choices=("local", "unc"))
    modes.add_argument("--layout", action="store_true")
    modes.add_argument("--browser-layout", action="store_true")
    modes.add_argument("--search-assistant", nargs="?", const="local", choices=("local", "unc"),
                       help="验证多关键词搜索、素材库范围和 AI 助手引用")
    modes.add_argument("--stream", nargs="?", const="local", choices=("local", "unc"))
    modes.add_argument("--stream-audio-seek", nargs="?", const="local", choices=("local", "unc"),
                       help="验证分段试听在重建进度条和切换素材时的定位")
    modes.add_argument("--recovery", nargs="?", const="local", choices=("local", "unc"))
    modes.add_argument("--web-parity", action="store_true")
    modes.add_argument("--source-watch", nargs="?", const="local", choices=("local", "unc"))
    modes.add_argument("--share-login", action="store_true", help="用本机 SMB 模拟鉴权、取消和离线重连")
    modes.add_argument("--share-addresses", action="store_true", help="验证映射盘、SMB 链接和 UNC 共用索引")
    modes.add_argument("--source-recovery", nargs="?", const="local", choices=("local", "unc"))
    modes.add_argument("--source-startup", nargs="?", const="local", choices=("local", "unc"))
    modes.add_argument("--resume-view", nargs="?", const="local", choices=("local", "unc"))
    modes.add_argument(
        "--unc",
        action="store_true",
        help="用已有 localhost SMB 管理共享验证 UNC 和双索引同步",
    )
    args = parser.parse_args()
    executable = args.executable.resolve(strict=True)
    app_env = {**os.environ, "PYTHONUTF8": "1"}
    if args.bundled_media:
        binary = executable.parent / "service/_internal/vendor/win-x64/ffmpeg/ffmpeg.exe"
        if not binary.is_file():
            parser.error("安装目录缺少随包 FFmpeg。")
        for key in ("SUCAIYU_FFMPEG", "SUCAIYU_MEDIA_LIBS", "IMAGEIO_FFMPEG_EXE"):
            app_env.pop(key, None)
        windows = Path(os.environ["SystemRoot"])
        app_env["PATH"] = os.pathsep.join(map(str, (windows / "System32", windows)))
    mode = (
        "unc"
        if args.unc
        else "share-login"
        if args.share_login
        else "share-addresses"
        if args.share_addresses
        else "source-watch"
        if args.source_watch
        else "resume-view-save"
        if args.resume_view
        else "source-startup-save"
        if args.source_startup
        else "source-recovery"
        if args.source_recovery
        else "large"
        if args.large
        else "covers"
        if args.covers
        else "grid-cache"
        if args.grid_cache
        else "layout"
        if args.layout
        else "browser-layout"
        if args.browser_layout
        else "search-assistant"
        if args.search_assistant
        else "stream-audio-seek"
        if args.stream_audio_seek
        else "stream"
        if args.stream
        else "recovery"
        if args.recovery
        else "web-parity"
        if args.web_parity
        else "standard"
    )
    with tempfile.TemporaryDirectory(prefix="material-winui-") as temporary, ExitStack() as resources:
        base = Path(temporary)
        if args.bundled_media:
            verify_bundled_av1(binary, base)
        source = base / ("团队 素材#50%" if args.share_addresses else "团队素材库")
        sample_path = source
        if args.unc or args.share_login or args.share_addresses or "unc" in (
            args.source_watch, args.source_recovery, args.source_startup, args.resume_view, args.grid_cache, args.stream,
            args.recovery, args.stream_audio_seek, args.search_assistant,
        ):
            source.mkdir()
            if not (args.grid_cache or args.stream or args.recovery or args.stream_audio_seek):
                (source / "共享样本.txt").write_text("隔离 SMB 样例", encoding="utf-8")
            absolute = source.resolve(strict=True)
            sample_path = Path(
                rf"\\localhost\{absolute.drive[0]}$", *absolute.parts[1:]
            )
            if not sample_path.is_dir():
                raise SystemExit("当前会话无法访问已有 localhost SMB 共享")
        if args.share_login or args.share_addresses:
            project = source / "A"
            project.mkdir()
            (project / "样片.txt").write_text("隔离鉴权样片", encoding="utf-8")
        elif args.source_watch:
            (source / "A").mkdir(parents=True)
            (source / "A" / "基准.txt").write_text("基准素材", encoding="utf-8")
            (source / "B" / "待移入" / "深层").mkdir(parents=True)
            (source / "B" / "旁边.txt").touch()
            (source / "B" / "待移入" / "深层" / "深层样片.txt").touch()
        elif args.source_recovery or args.source_startup:
            (source / "A" / "已知子目录").mkdir(parents=True)
            (source / "A" / "保留.txt").write_text("继续浏览的素材", encoding="utf-8")
            (source / "A" / "待删除.txt").touch()
            (source / "A" / "已知子目录" / "已有素材.txt").touch()
            (source / "B").mkdir()
            (source / "B" / "已有素材.txt").touch()
        elif args.resume_view:
            project = source / "项目"
            project.mkdir(parents=True)
            for number in range(420):
                (project / f"样片-{number:04}.txt").touch()
            (project / "无关记录.txt").touch()
            (project / "样片-无关格式.jpg").touch()
        elif args.unc:
            pass
        elif args.large:
            seed_large_index(base / "index", source)
        elif args.covers:
            cover_fixtures(source)
        elif args.grid_cache:
            grid_cache_fixtures(source)
        elif args.layout:
            generate_media(source)
        elif args.browser_layout:
            browser_layout_fixtures(source)
        elif args.search_assistant:
            for name in (
                "样本甲/项目甲/澄碧湖现场.txt",
                "样本甲/项目甲/子目录/澄碧湖夜间航拍镜头.txt",
                "样本甲/归档/澄碧湖 航拍镜头.txt",
                "样本乙/澄碧湖 航拍镜头访谈.txt",
                "样本乙/其他现场.txt",
            ):
                sample = source / name
                sample.parent.mkdir(parents=True, exist_ok=True)
                sample.write_text("隔离素材搜索样本", encoding="utf-8")
        elif args.stream or args.stream_audio_seek:
            stream_fixtures(source)
        elif args.recovery:
            recovery_fixtures(source)
        elif args.web_parity:
            generate_media(source)
            Image.new("RGB", (80, 60), "#526c80").save(source / "封面.jpg")
            (source / "工程.blend").write_bytes(b"project")
            (source / "打包.zip").write_bytes(b"archive")
            (source / "空目录").mkdir()
        else:
            fixtures(source)
        report = base / "result.json"
        mapped = ["--smoke-mapped", str(resources.enter_context(mapped_unc_source(sample_path)))] if args.share_addresses else []
        process = subprocess.Popen(
            [
                str(executable),
                "--data-dir",
                str((base / "index").resolve()),
                "--smoke-result",
                str(report),
                "--smoke-samples",
                str(sample_path),
                "--smoke-mode",
                mode,
                "--smoke-hold-ms",
                "3000" if args.screenshot else "0",
                "--smoke-layout", args.resume_layout,
                *mapped,
            ],
            env=app_env,
        )
        captured = False
        deadline = time.monotonic() + 120
        result = None
        try:
            while process.poll() is None and time.monotonic() < deadline:
                if report.exists():
                    try:
                        result = json.loads(report.read_text(encoding="utf-8"))
                    except json.JSONDecodeError:
                        time.sleep(0.05)
                        continue
                    if not result.get("ok"):
                        text = json.dumps(result, ensure_ascii=False, indent=2)
                        print(text)
                        if args.report:
                            args.report.write_text(text, encoding="utf-8")
                        raise SystemExit(1)
                    if (
                        args.screenshot
                        and not captured
                        and result.get("ok")
                        and result.get("hwnd")
                    ):
                        args.screenshot.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            capture_window(result["hwnd"], args.screenshot)
                        except (RuntimeError, OSError) as error:
                            print(f"截图失败：{error}", file=sys.stderr)
                        captured = True
                time.sleep(0.08)
            if process.poll() is None:
                raise TimeoutError("WinUI 窗口验证超过 120 秒")
            if report.exists():
                result = json.loads(report.read_text(encoding="utf-8"))
            if result is None:
                result = {
                    "ok": False,
                    "error": f"窗口退出但没有结果，退出码 0x{process.returncode & 0xFFFFFFFF:08X}",
                }
            text = json.dumps(result, ensure_ascii=False, indent=2)
            print(text)
            if args.report:
                args.report.write_text(text, encoding="utf-8")
            if not result["ok"] or process.returncode:
                raise SystemExit(1)
            if args.resume_view:
                for number in range(180):
                    (source / "项目" / f"样片-{number:04}-前置.txt").touch()
                sys.path.insert(0, str(ROOT))
                import server

                server.DATA = base / "index"
                server.initialize()
                server.scan(sample_path)
                reopened_report = base / "resume-view-open.json"
                reopened = subprocess.run(
                    [
                        str(executable),
                        "--data-dir", str(base / "index"),
                        "--smoke-result", str(reopened_report),
                        "--smoke-mode", "resume-view-open",
                        "--smoke-layout", args.resume_layout,
                    ],
                    env=app_env,
                    timeout=35,
                )
                restored = json.loads(reopened_report.read_text(encoding="utf-8")) if reopened_report.exists() else {
                    "ok": False, "error": "重新打开后没有写入测试结果",
                }
                print(json.dumps(restored, ensure_ascii=False, indent=2))
                if reopened.returncode or not restored["ok"]:
                    raise SystemExit(1)
            if args.source_startup:
                active = source / "A"
                (active / "待改名.txt").rename(active / "退出后改名.txt")
                (active / "待删除.txt").unlink()
                (active / "退出后新增.txt").touch()
                (active / "已知子目录" / "深层变化.txt").touch()
                (source / "B" / "未浏览变化.txt").touch()
                (active / "新目录").mkdir()
                (active / "新目录" / "新素材.txt").touch()
                restored_report = base / "startup-restored.json"
                launch = datetime.now(timezone.utc)
                restored_process = subprocess.run(
                    [
                        str(executable),
                        "--data-dir", str(base / "index"),
                        "--smoke-result", str(restored_report),
                        "--smoke-mode", "source-startup-restore",
                        "--trace-startup", "enabled",
                    ],
                    env=app_env,
                    timeout=35,
                )
                restored = json.loads(restored_report.read_text(encoding="utf-8")) if restored_report.exists() else {
                    "ok": False, "error": "重新打开后没有写入测试结果",
                }
                startup_trace = base / "index" / "winui-startup.log"
                if startup_trace.is_file():
                    milestones = {}
                    for line in startup_trace.read_text(encoding="utf-8").splitlines():
                        timestamp, stage = line.split(maxsplit=1)
                        milestones.setdefault(stage, round((datetime.fromisoformat(timestamp) - launch).total_seconds() * 1000, 1))
                    restored["startup_from_launch_ms"] = milestones
                print(json.dumps(restored, ensure_ascii=False, indent=2))
                if restored_process.returncode or not restored["ok"]:
                    raise SystemExit(1)
            if mode == "grid-cache":
                original = source.resolve(strict=True)
                offline = base.resolve(strict=True) / "离线素材"
                if original.parent != offline.parent:
                    raise RuntimeError("测试素材必须在隔离目录内")
                original.rename(offline)
                restoration = base / "grid-restore.json"
                subprocess.run(
                    [
                        str(executable),
                        "--data-dir",
                        str(base / "index"),
                        "--smoke-result",
                        str(restoration),
                        "--smoke-mode",
                        "grid-restore",
                    ],
                    env=app_env,
                    timeout=35,
                    check=True,
                )
                restored = json.loads(restoration.read_text(encoding="utf-8"))
                print(json.dumps(restored, ensure_ascii=False))
                if not restored["ok"]:
                    raise SystemExit(1)
            if mode == "standard":
                restoration = base / "restart.json"
                restored_process = subprocess.run(
                    [
                        str(executable),
                        "--data-dir",
                        str(base / "index"),
                        "--smoke-result",
                        str(restoration),
                        "--smoke-mode",
                        "restore",
                    ],
                    env=app_env,
                    timeout=35,
                )
                restored = (
                    json.loads(restoration.read_text(encoding="utf-8"))
                    if restoration.is_file()
                    else {
                        "ok": False,
                        "error": f"恢复工作区时进程退出码 {restored_process.returncode}",
                    }
                )
                print(json.dumps(restored, ensure_ascii=False))
                if restored_process.returncode or not restored["ok"]:
                    raise SystemExit(1)
                index = base / "index"
                workspace = index / "winui-workspace.json"
                saved = json.loads(workspace.read_text(encoding="utf-8"))
                expected_library = saved["last_library"]
                assert Path(expected_library).resolve(strict=True) == source.resolve(
                    strict=True
                )
                saved["route"].update(
                    Mode="all",
                    Source="",
                    Folder="",
                    Top=0,
                    SelectedPaths=[],
                    ActivePath="",
                )
                workspace.write_text(
                    json.dumps(saved, ensure_ascii=False), encoding="utf-8"
                )
                last_library_report = base / "restore-library.json"
                last_library_process = subprocess.run(
                    [
                        str(executable),
                        "--data-dir",
                        str(index),
                        "--smoke-result",
                        str(last_library_report),
                        "--smoke-mode",
                        "restore-library",
                        "--smoke-samples",
                        expected_library,
                    ],
                    env=app_env,
                    timeout=35,
                )
                restored = (
                    json.loads(last_library_report.read_text(encoding="utf-8"))
                    if last_library_report.is_file()
                    else {
                        "ok": False,
                        "error": f"恢复素材库时进程退出码 {last_library_process.returncode}",
                    }
                )
                print(json.dumps(restored, ensure_ascii=False))
                if last_library_process.returncode or not restored["ok"]:
                    raise SystemExit(1)
                tabs_report = base / "restore-library-tabs.json"
                tabs_process = subprocess.run(
                    [
                        str(executable), "--data-dir", str(index),
                        "--smoke-result", str(tabs_report), "--smoke-mode", "restore-library-tabs",
                        "--smoke-samples", expected_library,
                    ],
                    env=app_env,
                    timeout=35,
                )
                tabs = json.loads(tabs_report.read_text(encoding="utf-8")) if tabs_report.is_file() else {
                    "ok": False, "error": f"恢复素材库标签时进程退出码 {tabs_process.returncode}",
                }
                print(json.dumps(tabs, ensure_ascii=False))
                if tabs_process.returncode or not tabs["ok"]:
                    raise SystemExit(1)
                # 只改写此次隔离运行的工作区，验证来自旧 Windows 原生版的迁移。
                # 旧版工作区保存扫描器解析后的真实根路径，可能与系统临时目录别名不同。
                canonical_source = str(source.resolve(strict=True))
                (index / "winui-workspace.json").rename(
                    index / "winui-workspace.backup.json"
                )
                legacy = {
                    "scope": {
                        "mode": "folder",
                        "source": canonical_source,
                        "folder": "品牌项目/风光",
                    },
                    "grid": False,
                    "thumbnail_size": 232,
                    "panel_widths": {"sidebar": 248, "inspector": 330},
                    "card_information": {"tags": False, "duration": True},
                    "include_children": True,
                    "sort": "size",
                    "folder_sort": "name-desc",
                    "expanded_folders": {
                        canonical_source: ["", "品牌项目", "目录排序"]
                    },
                }
                (index / "desktop-workspace.json").write_text(
                    json.dumps(legacy, ensure_ascii=False), encoding="utf-8"
                )
                legacy_report = base / "legacy.json"
                subprocess.run(
                    [
                        str(executable),
                        "--data-dir",
                        str(index),
                        "--smoke-result",
                        str(legacy_report),
                        "--smoke-mode",
                        "legacy",
                    ],
                    check=True,
                    env=app_env,
                    timeout=35,
                )
                migrated = json.loads(legacy_report.read_text(encoding="utf-8"))
                print(json.dumps(migrated, ensure_ascii=False))
                if not migrated["ok"]:
                    raise SystemExit(1)
        finally:
            if process.poll() is None:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True,
                    check=False,
                )
                process.wait(timeout=10)


if __name__ == "__main__":
    main()
