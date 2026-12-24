"""启动实际原生窗口，用隔离数据跑通从扫描到共享标签的操作。"""

import argparse
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import wave
from datetime import date, datetime, time as day_time, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def generate_media(directory, duration=4):
    ffmpeg = os.environ.get("SUCAIYU_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("播放验证需要 FFmpeg 来生成测试视频。")
    directory.mkdir()
    with wave.open(str(directory / "测试音频.wav"), "wb") as tone:
        tone.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        samples = (
            round(700 * math.sin(n * 2 * math.pi * 320 / 16000))
            for n in range(16000 * duration)
        )
        tone.writeframes(b"".join(struct.pack("<h", sample) for sample in samples))
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=320x180:rate=24:duration={duration}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(directory / "测试视频.mp4"),
        ],
        check=True,
        timeout=20,
    )


def loopback_source(source):
    absolute = source.resolve(strict=True)
    if sys.platform != "win32":
        raise SystemExit("UNC 模拟需要已有的 Windows 本机 SMB 共享")
    shared = Path(rf"\\localhost\{absolute.drive[0]}$", *absolute.parts[1:])
    if not shared.is_dir():
        raise SystemExit("当前会话无法访问本机 SMB 共享")
    return shared


def run_system_drag_drop(command, base, result, env):
    from ctypes import wintypes
    from smoke_winui_input import Inputs, read_state

    incoming = base / "跨应用素材"
    incoming.mkdir()
    originals = set()
    for name in ("拍摄素材.txt", "声音素材.txt"):
        path = incoming / name
        path.write_text("跨应用拖放原文件", encoding="utf-8")
        originals.add(path.resolve())
    env["SUCAIYU_SMOKE_SYSTEM_DROP"] = "1"
    status = base / "drag-status.json"
    receipt = base / "drag-receipt.json"
    paths = base / "drag-receipt.json.files"
    app = subprocess.Popen(
        [*command, "--data-dir", str(base / "index"), "--smoke-result", str(result)],
        env=env,
    )
    helper = None
    helper_hwnd = None

    def wait(predicate, description):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            if app.poll() is not None:
                raise RuntimeError(f"{description}失败：{read_state(result)}")
            time.sleep(0.075)
        raise TimeoutError(f"{description}超时：{read_state(status)} / {read_state(result)}")

    def stage(expected):
        return wait(
            lambda: state if (state := read_state(status)) and state["stage"] == expected else None,
            expected,
        )

    def delivered():
        try:
            return paths.read_text(encoding="utf-8").splitlines() or None
        except OSError:
            return None

    def stop_process(process):
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=5)

    try:
        state = stage("empty")
        inputs = Inputs(state["hwnd"])
        inputs.activate(state["target"])
        left, top = state["partner"]
        helper = subprocess.Popen(
            [
                "powershell.exe", "-NoProfile", "-STA", "-File",
                str(Path(__file__).with_name("smoke_winui_drop.ps1")),
                "-Directory", str(incoming), "-Report", str(receipt),
                "-Left", str(left), "-Top", str(top),
            ],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        target = wait(lambda: read_state(receipt), "独立拖放窗口")
        helper_hwnd = target["hwnd"]
        allowed = (state["hwnd"], helper_hwnd, None)
        source_point = target["target"]
        with inputs.drag(source_point, helper_hwnd, foreground=allowed):
            inputs.move((source_point[0] + 25, source_point[1] + 12), owner=helper_hwnd, foreground=allowed)
            time.sleep(0.25)
            inputs.move(state["target"], foreground=allowed)
            time.sleep(0.35)

        for view in ("grid", "list"):
            state = stage(view)
            paths.unlink(missing_ok=True)
            x, y = state["target"]
            with inputs.drag((x, y), foreground=allowed):
                inputs.move((x + 27, y + 4), foreground=allowed)
                time.sleep(0.25)
                inputs.move(source_point, owner=helper_hwnd, foreground=allowed)
                time.sleep(0.35)
            received = [Path(path).resolve() for path in wait(delivered, f"{view} 原文件拖出")]
            if len(received) != 2 or set(received) != originals:
                raise AssertionError(f"{view} 的独立应用收到错误的原文件：{received}")
            if view == "grid":
                (base / "drag-step").touch()

        (base / "drag-finished").touch()
        if app.wait(timeout=8):
            raise RuntimeError(f"素材中心窗口退出失败：{read_state(result)}")
        report = read_state(result)
        if not report or not report["ok"]:
            raise RuntimeError(f"系统拖放验证失败：{report}")
        report["checked"] = [
            "独立应用通过系统拖放送入文件夹",
            "网格和列表都将多选素材的原文件路径交给独立应用",
            "原文件仍位于素材库",
        ]
        for path in originals:
            if path.read_text(encoding="utf-8") != "跨应用拖放原文件":
                raise AssertionError(f"原文件变化：{path}")
        return report
    finally:
        if helper_hwnd:
            inputs.api.PostMessageW(wintypes.HWND(helper_hwnd), 0x0010, 0, 0)
        if helper and helper.poll() is None:
            try:
                helper.wait(timeout=3)
            except subprocess.TimeoutExpired:
                stop_process(helper)
        stop_process(app)


def main():
    parser = argparse.ArgumentParser()
    build = parser.add_mutually_exclusive_group()
    build.add_argument("--packaged", action="store_true")
    build.add_argument("--executable", type=Path, help="使用指定的原生程序进行验证")
    parser.add_argument("--bundled-media", action="store_true", help="验证打包程序选用随包解码器")
    parser.add_argument("--playback", action="store_true")
    parser.add_argument(
        "--progressive-playback", nargs="?", const="local", choices=("local", "unc"),
        help="验证分段首帧、跳转续播和切片时释放旧尝试",
    )
    parser.add_argument(
        "--navigation", nargs="?", const="local", choices=("local", "unc"),
        help="验证文件夹查找、历史导航和分类数量，可给第二个库使用本机 SMB",
    )
    parser.add_argument(
        "--editing", action="store_true", help="验证内联标签、草稿与协作合并"
    )
    parser.add_argument(
        "--information", action="store_true", help="验证详情、卡片信息和元数据缓存"
    )
    parser.add_argument(
        "--continuous", action="store_true", help="验证 12 万项的连续滚动与缩放"
    )
    parser.add_argument(
        "--workspace", nargs="?", const="local", choices=("local", "unc"),
        help="验证重启和目录离线恢复，可使用本机 SMB 共享",
    )
    parser.add_argument(
        "--resume-view", nargs="?", const="local", choices=("local", "unc"),
        help="验证深处的滚动位置和多选在重新打开时恢复",
    )
    parser.add_argument(
        "--advanced-filters", nargs="?", const="local", choices=("local", "unc"),
        help="验证原生高级筛选、历史导航和重启恢复",
    )
    parser.add_argument(
        "--smart-folders", nargs="?", const="local", choices=("local", "unc"),
        help="验证保存筛选、共享标签更新及原目录改名后的恢复",
    )
    parser.add_argument(
        "--source-watch", nargs="?", const="local", choices=("local", "unc"),
        help="验证打开的目录能自动发现文件变化，可使用本机 SMB 共享",
    )
    parser.add_argument(
        "--smb-connect", nargs="?", const="local", choices=("local", "unc"),
        help="用模拟的 macOS 挂载结果验证地址连接及重启重连",
    )
    parser.add_argument("--drag-drop", action="store_true", help="验证原生文件夹拖入及原文件拖出")
    parser.add_argument(
        "--system-drag-drop", action="store_true", help="在 Windows 使用真实鼠标跨进程验证拖放"
    )
    parser.add_argument(
        "--thumbnail-cache", nargs="?", const="local", choices=("local", "unc"),
        help="验证未浏览目录的缩略图预热、跳转和离线重启",
    )
    args = parser.parse_args()
    if args.bundled_media and (not (args.packaged or args.executable) or not args.progressive_playback):
        parser.error("--bundled-media 需要打包程序和 --progressive-playback")
    if args.executable:
        command = [str(args.executable.resolve(strict=True))]
    elif not args.packaged:
        command = [sys.executable, "-X", "utf8", str(ROOT / "desktop/native_app.py")]
    elif sys.platform == "win32":
        command = [
            str(ROOT / "releases/native/win-x64/MaterialCenter/MaterialCenter.exe")
        ]
    else:
        command = [
            str(
                ROOT
                / "releases/native/mac-arm64/MaterialCenter.app/Contents/MacOS/MaterialCenter"
            )
        ]
    with tempfile.TemporaryDirectory(prefix="material-center-native-") as tmp:
        base = Path(tmp)
        result = base / "result.json"
        env = os.environ.copy()
        if args.bundled_media:
            for key in ("SUCAIYU_FFMPEG", "SUCAIYU_MEDIA_LIBS", "IMAGEIO_FFMPEG_EXE"):
                env.pop(key, None)
            env["SUCAIYU_SMOKE_BUNDLED_MEDIA"] = "1"
        if args.system_drag_drop:
            if sys.platform != "win32":
                raise SystemExit("系统拖放验证需要可交互的 Windows 桌面")
            print(json.dumps(run_system_drag_drop(command, base, result, env), ensure_ascii=False, indent=2))
            return
        if args.drag_drop:
            env["SUCAIYU_SMOKE_DRAG_DROP"] = "1"
        if args.navigation:
            parent = loopback_source(base) if args.navigation == "unc" else base.resolve()
            env["SUCAIYU_SMOKE_NAVIGATION"] = str(parent)
        if args.editing:
            env["SUCAIYU_SMOKE_EDITING"] = "1"
        if args.continuous:
            env["SUCAIYU_SMOKE_CONTINUOUS"] = "1"
        if args.thumbnail_cache:
            from PIL import Image

            source = base / "缓存素材库"
            sample = base / "封面样本.jpg"
            Image.new("RGB", (720, 440), "#7097ad").save(sample)
            for name in ("先打开的目录", "未打开的目录"):
                folder = source / name
                folder.mkdir(parents=True)
                for index in range(220):
                    shutil.copyfile(sample, folder / f"素材-{index:03}.jpg")
            opened = loopback_source(source) if args.thumbnail_cache == "unc" else source
            env["SUCAIYU_SMOKE_CACHE_SOURCE"] = str(opened)
            reports = []
            for mode in ("warm", "offline"):
                if mode == "offline":
                    source.rename(base / "缓存素材库已离线")
                env["SUCAIYU_SMOKE_THUMBNAIL_CACHE"] = mode
                reports.append(run_window(command, base, base / f"cache-{mode}.json", env))
                if not reports[-1]["ok"]:
                    break
            print(json.dumps(reports, ensure_ascii=False, indent=2))
            if len(reports) != 2 or not all(report["ok"] for report in reports):
                raise SystemExit(1)
            return
        if args.smb_connect:
            source = base / "默认挂载"
            (source / "交付").mkdir(parents=True)
            (source / "交付" / "原文件.txt").write_text("原文件", encoding="utf-8")
            remote = loopback_source(base) if args.smb_connect == "unc" else base
            env["SUCAIYU_SMOKE_SMB_PARENT"] = str(remote)
            reports = []
            for mode in ("save", "restore", "auto"):
                if mode == "restore":
                    source.rename(base / "备用挂载")
                    source.mkdir()
                    (source / "其他卷.txt").write_text("不同共享", encoding="utf-8")
                elif mode == "auto":
                    (base / "备用挂载").rename(base / "静默挂载")
                env["SUCAIYU_SMOKE_SMB_CONNECT"] = mode
                reports.append(run_window(command, base, base / f"smb-{mode}.json", env))
                if not reports[-1]["ok"]:
                    break
            print(json.dumps(reports, ensure_ascii=False, indent=2))
            if len(reports) != 3 or not all(report["ok"] for report in reports):
                raise SystemExit(1)
            return
        if args.source_watch:
            source = base / "监视素材库"
            source.mkdir()
            opened = loopback_source(source) if args.source_watch == "unc" else source
            env["SUCAIYU_SMOKE_SOURCE_WATCH"] = str(opened)
        if args.smart_folders:
            source = base / "智能素材库"
            for relative in ("项目/场景/第一段.txt", "项目/场景/第二段.txt", "项目/场景/已审核.csv", "参考/第二段.txt"):
                file = source / relative
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("测试素材", encoding="utf-8")
            (source / "项目" / "场景" / "已审核子目录").mkdir()
            opened = loopback_source(source) if args.smart_folders == "unc" else source
            env["SUCAIYU_SMOKE_SMART_SOURCE"] = str(opened)
            offline = source.with_name("模拟断开的智能素材库")
            modes = ("save", "offline", "verify")
            checks = []
            for mode in modes:
                if mode == "offline":
                    source.rename(offline)
                elif mode == "verify":
                    offline.rename(source)
                    sys.path.insert(0, str(ROOT))
                    import server

                    server.DATA = base / "peer"
                    server.initialize()
                    server.scan(opened)
                    with server.db() as connection:
                        identifier = connection.execute(
                            "SELECT id FROM files WHERE folder='项目/场景' AND name='第二段.txt'"
                        ).fetchone()[0]
                        server.LibraryFeatures(connection).set_tags([(identifier, ["已审核"], None)], append=True)
                env["SUCAIYU_SMOKE_SMART_FOLDERS"] = mode
                checks.append(run_window(command, base, base / f"smart-{mode}.json", env))
                if not checks[-1]["ok"]:
                    break
            print(json.dumps(checks, ensure_ascii=False, indent=2))
            if len(checks) != len(modes) or not all(check["ok"] for check in checks):
                raise SystemExit(1)
            return
        if args.advanced_filters:
            source = base / "筛选素材库"
            source.mkdir()
            day = date.today() - timedelta(days=5)
            for name, size, delta, hour in (
                ("筛中甲.txt", 1024**2, 0, 0),
                ("筛中乙.json", 2 * 1024**2, 0, 23),
                ("截止后.txt", 2 * 1024**2, 1, 0),
                ("早一天.txt", 2 * 1024**2, -1, 23),
                ("低于下界.txt", 1024**2 - 1, 0, 12),
                ("高于上界.txt", 2 * 1024**2 + 1, 0, 12),
                ("其他格式.csv", 2 * 1024**2, 0, 12),
            ):
                path = source / name
                with path.open("wb") as stream:
                    stream.truncate(size)
                timestamp = datetime.combine(day + timedelta(days=delta), day_time(hour)).timestamp()
                os.utime(path, (timestamp, timestamp))
            opened = loopback_source(source) if args.advanced_filters == "unc" else source
            env["SUCAIYU_SMOKE_FILTER_SOURCE"] = str(opened)
            env["SUCAIYU_SMOKE_FILTER_DAY"] = day.isoformat()
            checks = []
            offline = base / "模拟断开的筛选素材库"
            modes = ("save", "offline", "restore")
            for mode in modes:
                if mode == "offline":
                    source.rename(offline)
                elif mode == "restore":
                    offline.rename(source)
                env["SUCAIYU_SMOKE_FILTERS"] = mode
                checks.append(run_window(command, base, base / f"filters-{mode}.json", env))
                if not checks[-1]["ok"]:
                    break
            print(json.dumps(checks, ensure_ascii=False, indent=2))
            if len(checks) != len(modes) or not all(check["ok"] for check in checks):
                raise SystemExit(1)
            return
        if args.resume_view:
            sys.path.insert(0, str(ROOT))
            import server

            for layout in ("grid", "list"):
                session = base / layout
                source = session / "恢复浏览"
                branch = source / "样片"
                branch.mkdir(parents=True)
                for number in range(420):
                    (branch / f"样片-{number:04}.txt").touch()
                opened = loopback_source(source) if args.resume_view == "unc" else source
                env["SUCAIYU_SMOKE_RESUME_LAYOUT"] = layout
                env["SUCAIYU_SMOKE_RESUME_SOURCE"] = str(opened)
                env["SUCAIYU_SMOKE_RESUME_VIEW"] = "save"
                saved = run_window(command, session, session / "resume-save.json", env)
                print(json.dumps(saved, ensure_ascii=False, indent=2))
                if not saved["ok"]:
                    raise SystemExit(1)
                # 在应用退出期间更新索引，保证保存的序号已跨过原来的分页边界。
                for number in range(180):
                    (branch / f"样片-{number:04}-前置.txt").touch()
                server.DATA = session / "index"
                server.initialize()
                server.scan(opened)
                env["SUCAIYU_SMOKE_RESUME_VIEW"] = "restore"
                restored = run_window(command, session, session / "resume-restored.json", env)
                print(json.dumps(restored, ensure_ascii=False, indent=2))
                if not restored["ok"]:
                    raise SystemExit(1)
            return
        if args.workspace:
            source = base / "项目素材"
            for name in (
                "总说明.txt",
                "交付/清单.txt",
                "交付/归档/备份.txt",
                "2活动/图一.txt",
                "A共享/收起的分支/图二.txt",
                "目录2/图三.txt",
                "目录10/图四.txt",
                "目录10/图五.txt",
                "目录10/子素材/图六.txt",
            ):
                sample = source / name
                sample.parent.mkdir(parents=True, exist_ok=True)
                sample.write_text("素材", encoding="utf-8")
            if args.workspace == "unc":
                env["SUCAIYU_SMOKE_WORKSPACE_SOURCE"] = str(loopback_source(source))
            checks = []
            modes = ("save", "remember", "restore")
            for mode in modes:
                result = base / f"{mode}.json"
                if mode == "remember":
                    delivery = source / "交付"
                    if args.workspace == "unc":
                        sys.path.insert(0, str(ROOT))
                        import server

                        server.DATA = base / "peer"
                        server.initialize()
                        server.scan(loopback_source(source))
                        with server.db() as connection:
                            identifier = connection.execute("SELECT id FROM files WHERE name='清单.txt'").fetchone()[0]
                            server.LibraryFeatures(connection).set_tags([(identifier, ["同事更新"], None)], append=True)
                    (delivery / "清单.txt").rename(delivery / "清单重启.txt")
                    (delivery / "重启补查.txt").write_text("退出期间新增", encoding="utf-8")
                    (source / "目录10" / "退出期间变更.txt").write_text("旁支改动", encoding="utf-8")
                elif mode == "restore":
                    source.rename(base / "模拟断开的项目素材")
                env["SUCAIYU_SMOKE_WORKSPACE"] = mode
                checks.append(run_window(command, base, result, env))
                if not checks[-1]["ok"]:
                    break
            print(json.dumps(checks, ensure_ascii=False, indent=2))
            if len(checks) != len(modes) or not all(check["ok"] for check in checks):
                raise SystemExit(1)
            return
        if args.playback or args.information or args.progressive_playback:
            samples = base / "samples"
            generate_media(samples, duration=12 if args.progressive_playback else 4)
            env["SUCAIYU_SMOKE_PLAYBACK"] = str(
                loopback_source(samples) if args.progressive_playback == "unc" else samples
            )
        if args.progressive_playback:
            env["SUCAIYU_SMOKE_PROGRESSIVE"] = "1"
            env["SUCAIYU_SMOKE_PLAYBACK_LOCAL"] = str(samples)
        if args.information:
            env["SUCAIYU_SMOKE_INFORMATION"] = "1"
        report = run_window(command, base, result, env)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if not report["ok"]:
            raise SystemExit(1)


def run_window(command, base, result, env):
    before = time.perf_counter()
    process = subprocess.run(
        [*command, "--data-dir", str(base / "index"), "--smoke-result", str(result)],
        timeout=90,
        env=env,
    )
    if process.returncode:
        detail = (
            result.read_text(encoding="utf-8") if result.exists() else "窗口未写入结果"
        )
        raise SystemExit(
            f"原生程序异常退出（0x{process.returncode & 0xFFFFFFFF:08X}）：{detail}"
        )
    if not result.exists():
        raise SystemExit("窗口未完成初始化或未写入冒烟测试结果。")
    report = json.loads(result.read_text(encoding="utf-8"))
    report["elapsed_ms"] = round((time.perf_counter() - before) * 1000, 1)
    return report


if __name__ == "__main__":
    main()
