"""在对应系统上生成不依赖 WebView 的桌面应用。"""

import argparse
import hashlib
import importlib.metadata as metadata
import json
import platform
import plistlib
import re
import subprocess
import sys
from pathlib import Path

from prepare_ffmpeg import DAV1D_ARCHIVE, DAV1D_SHA, RAW_PREVIEW_PATCH, RAW_PREVIEW_SOURCE, SOURCE_SHA, VERSION as FFMPEG_VERSION
from prepare_jpegxl import bundle_arguments as bundled_decoder_arguments
from prepare_libredwg import bundle_libredwg


ROOT = Path(__file__).resolve().parents[1]

NAME = "MaterialCenter"
PACKAGES = (
    "wxPython",
    "PyInstaller",
    "numpy",
    "Pillow",
    "imagecodecs",
    "rawpy",
    "pypdfium2",
    "resvg_py",
    "fonttools",
    "brotli",
    "pypinyin",
    "psd-tools",
    "py-aep",
    "attrs",
    "PyYAML",
    "uharfbuzz",
    "trimesh",
    "DracoPy",
    "ezdxf",
    "pyparsing",
    "typing_extensions",
    "usd-core",
    "mapbox-earcut",
    "httpx",
    "httpcore",
    "anyio",
    "certifi",
    "h11",
    "idna",
)


def bundled_ffmpeg_arguments(target, *, required=False):
    media = ROOT / ".build" / "release-media-noncommercial" / target / "ffmpeg"
    binary = media / ("ffmpeg.exe" if target == "win-x64" else "ffmpeg")
    if not binary.is_file() and not required:
        return []
    archive = ROOT / "releases" / f"ffmpeg-{FFMPEG_VERSION}-source.tar.xz"
    notices = [media / name for name in ("COPYING.LGPLv2.1", "FFmpeg-LICENSE.md", "build.json", "dav1d-COPYING", DAV1D_ARCHIVE)]
    if not all(path.is_file() for path in (binary, archive, *notices)):
        raise SystemExit(f"解码器准备不完整，请先运行 packaging/prepare_ffmpeg.py {target}。")
    record = json.loads((media / "build.json").read_text(encoding="utf-8"))
    flags = {"--disable-gpl", "--disable-nonfree", "--disable-version3", "--enable-libdav1d"}
    configure = record.get("configure", [])
    encoders = {
        encoder
        for flag in configure if flag.startswith("--enable-encoder=")
        for encoder in flag.partition("=")[2].split(",")
    }
    if (
        record.get("target") != target
        or record.get("version") != FFMPEG_VERSION
        or record.get("source_sha256") != SOURCE_SHA
        or record.get("dav1d_sha256") != DAV1D_SHA
        or RAW_PREVIEW_PATCH not in record.get("patches", ())
        or not flags.issubset(configure)
        or "targa" not in encoders
        or hashlib.sha256(archive.read_bytes()).hexdigest() != SOURCE_SHA
        or hashlib.sha256((media / DAV1D_ARCHIVE).read_bytes()).hexdigest() != DAV1D_SHA
        or hashlib.sha256(binary.read_bytes()).hexdigest() != record.get("binary_sha256")
    ):
        raise SystemExit(f"解码器和源码的构建记录不匹配，请重新运行 packaging/prepare_ffmpeg.py {target}。")
    destination = f"vendor/{target}/ffmpeg"
    args = ["--add-binary", f"{binary}:{destination}"]
    for path in (*notices, archive, ROOT / "packaging" / "prepare_ffmpeg.py", RAW_PREVIEW_SOURCE):
        args += ["--add-data", f"{path}:{destination}"]
    return args


def build_mac_playback(work):
    directory = work / "playback"
    directory.mkdir(parents=True, exist_ok=True)
    library = directory / "libMaterialPlayback.dylib"
    subprocess.run(
        [
            "xcrun", "--sdk", "macosx", "clang",
            "-O2", "-fobjc-arc", "-dynamiclib", "-arch", "arm64",
            "-mmacosx-version-min=14.0",
            "-Wl,-install_name,@rpath/libMaterialPlayback.dylib",
            "-framework", "AppKit", "-framework", "AVFoundation",
            "-framework", "QuartzCore", "-framework", "CoreMedia",
            str(ROOT / "desktop" / "native_macplay.m"), "-o", str(library),
        ],
        cwd=ROOT,
        check=True,
    )
    return library


def allow_local_playback(artifact):
    info = artifact / "Contents" / "Info.plist"
    data = info.read_bytes()
    settings = plistlib.loads(data)
    domains = settings.setdefault("NSAppTransportSecurity", {}).setdefault("NSExceptionDomains", {})
    # 只允许系统播放器读取本进程提供的回环分段。
    domains.setdefault("127.0.0.1", {})["NSExceptionAllowsInsecureHTTPLoads"] = True
    fmt = plistlib.FMT_BINARY if data.startswith(b"bplist") else plistlib.FMT_XML
    info.write_bytes(plistlib.dumps(settings, fmt=fmt, sort_keys=False))
    subprocess.run(["codesign", "--force", "--sign", "-", artifact], check=True)


def build(output_dir=None, *, require_media=False, legacy_wx=False):
    architecture = platform.machine().lower()
    windows = sys.platform == "win32" and architecture in {"amd64", "x86_64"}
    mac = sys.platform == "darwin" and architecture == "arm64"
    if not (windows or mac):
        raise SystemExit("请用 Windows x64 或 Apple Silicon Mac 的原生 Python 构建。")
    if mac and not legacy_wx:
        from build_macos import build as build_swiftui

        return build_swiftui(output_dir or ROOT / "releases/native/mac-swiftui-arm64", require_media=require_media)
    target = "win-x64" if windows else "mac-arm64"
    media = bundled_ffmpeg_arguments(target, required=require_media)
    media += bundled_decoder_arguments(target, required=require_media)
    media += bundled_decoder_arguments(target, required=require_media, decoder="meshopt")
    media += bundled_decoder_arguments(target, required=require_media, decoder="basisu")
    media += bundled_decoder_arguments(target, required=require_media, decoder="fbx")
    media += bundled_decoder_arguments(target, required=require_media, decoder="mesh-raster")
    media += bundled_decoder_arguments(target, required=require_media, decoder="fig")
    media += bundled_decoder_arguments(target, required=require_media, decoder="idml")
    media += bundle_libredwg(target, required=require_media)
    work = ROOT / ".build" / "native" / target
    destination = (
        output_dir.resolve() if output_dir else ROOT / "releases" / "native" / target
    )
    args = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        NAME,
        "--paths",
        str(ROOT),
        "--specpath",
        str(work),
        "--workpath",
        str(work),
        "--distpath",
        str(destination),
        "--exclude-module",
        "wx.html2",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "imageio_ffmpeg",
        "--collect-data",
        "pypinyin",
        "--collect-data",
        "py_aep",
        "--collect-data",
        "trimesh",
        "--collect-data",
        "ezdxf",
        "--collect-all",
        "pxr",
        "--hidden-import",
        "fontTools.ttLib.woff2",
        "--hidden-import",
        "imagecodecs._shared",
        "--hidden-import",
        "imagecodecs._shared_cython",
        "--icon",
        str(ROOT / "assets" / ("app-icon.ico" if windows else "AppIcon.icns")),
    ]
    for name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"):
        args += ["--add-data", str(ROOT / name) + ":notices"]
    for package in PACKAGES:
        distribution = metadata.distribution(package)
        args += ["--copy-metadata", package]
        # 除 wheel metadata 外，也收录少数 wheel 把许可放在库目录的文件。
        for file in distribution.files or ():
            if file.name.upper().startswith(
                ("LICENSE", "COPYING", "NOTICE")
            ) and not any(part.endswith(".dist-info") for part in file.parts):
                source = Path(distribution.locate_file(file))
                if source.is_file():
                    args += ["--add-data", f"{source}:notices/{package}/{file.parent}"]
    if mac:
        library = build_mac_playback(work)
        args += [
            "--add-binary",
            f"{library}:.",
            "--target-arch",
            "arm64",
            "--osx-bundle-identifier",
            "local.sucaiyu.native",
        ]
    args += media + [str(ROOT / "desktop" / "native_app.py")]
    subprocess.run(args, cwd=ROOT, check=True)
    artifact = destination / (NAME + ".app" if mac else f"{NAME}/{NAME}.exe")
    if mac:
        binary = artifact / "Contents/MacOS" / NAME
        archs = subprocess.check_output(["lipo", "-archs", binary], text=True).strip()
        if archs != "arm64":
            raise SystemExit(f"预期 arm64 主程序，实际为 {archs}")
        # Liquid Glass 的系统外观取决于主程序链接时声明的 SDK。
        build_info = subprocess.check_output(
            ["vtool", "-show-build", binary], text=True
        )
        sdk = re.search(r"^\s*sdk\s+(\d+)(?:\.\S+)?\s*$", build_info, re.MULTILINE)
        if not sdk or int(sdk[1]) < 26:
            raise SystemExit(
                "原生版需要链接 macOS 26 SDK 或更新版本以启用新版系统外观。"
            )
        allow_local_playback(artifact)
        subprocess.run(
            ["codesign", "--verify", "--deep", "--strict", artifact], check=True
        )
    print(f"{target}: {artifact}")
    return artifact


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, help="原生构建的输出目录")
    parser.add_argument("--require-media", action="store_true", help="缺少随包解码器时停止构建")
    parser.add_argument("--legacy-wx", action="store_true", help="在 Mac 上构建旧版兼容测试程序")
    arguments = parser.parse_args()
    build(arguments.output_dir, require_media=arguments.require_media, legacy_wx=arguments.legacy_wx)
