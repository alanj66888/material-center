"""生成自带 .NET、WinUI 与 Python 素材服务的 Windows x64 程序目录。"""

import argparse
import importlib.metadata as metadata
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from build_native import PACKAGES, ROOT, bundled_ffmpeg_arguments
from prepare_jpegxl import bundle_arguments as bundled_decoder_arguments
from prepare_libredwg import bundle_libredwg


def build(output, *, require_media=False):
    if sys.platform != "win32":
        raise SystemExit("请在 Windows x64 上构建 WinUI 程序。")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "dotnet",
            "publish",
            str(ROOT / "desktop/winui/MaterialCenter.WinUI.csproj"),
            "-c",
            "Release",
            "-p:RestoreLockedMode=true",
            "-o",
            str(output),
            "-v",
            "minimal",
        ],
        cwd=ROOT,
        check=True,
    )
    for name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"):
        shutil.copy2(ROOT / name, output / name)
    build_service(output / "service", "win-x64", require_media=require_media)
    print(output / "MaterialCenter.WinUI.exe")


def build_portable_zip(output, destination):
    output = output.resolve()
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    # 完整压缩应用目录，先写临时包，成功后再更新交付文件。
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        staged = Path(shutil.make_archive(
            str(Path(temporary) / "MaterialCenter"), "zip",
            root_dir=output.parent, base_dir=output.name,
        ))
        staged.replace(destination)
    print(destination)


def build_service(output, target, *, require_media=False):
    media = bundled_ffmpeg_arguments(target, required=require_media)
    media += bundled_decoder_arguments(target, required=require_media)
    media += bundled_decoder_arguments(target, required=require_media, decoder="affinity")
    media += bundled_decoder_arguments(target, required=require_media, decoder="meshopt")
    media += bundled_decoder_arguments(target, required=require_media, decoder="basisu")
    media += bundled_decoder_arguments(target, required=require_media, decoder="fbx")
    media += bundled_decoder_arguments(target, required=require_media, decoder="mesh-raster")
    media += bundled_decoder_arguments(target, required=require_media, decoder="fig")
    media += bundled_decoder_arguments(target, required=require_media, decoder="idml")
    media += bundle_libredwg(target, required=require_media)
    mac = target == "mac-arm64"
    work = ROOT / ".build" / ("macos-service" if mac else "winui-service")
    work.mkdir(parents=True, exist_ok=True)
    arguments = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed" if mac else "--console",
        "--name",
        "MaterialCenter.Service",
        "--paths",
        str(ROOT),
        "--specpath",
        str(work),
        "--workpath",
        str(work / "work"),
        "--distpath",
        str(work / "dist"),
        "--exclude-module",
        "wx",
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
        "--hidden-import",
        "imagecodecs._lz4",
        "--hidden-import",
        "imagecodecs._lzo",
        "--hidden-import",
        "imagecodecs._lzf",
        "--hidden-import",
        "anyio._backends._asyncio",
    ]
    for name in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"):
        arguments += ["--add-data", f"{ROOT / name}:notices"]
    for package in PACKAGES:
        if package == "wxPython":
            continue
        distribution = metadata.distribution(package)
        arguments += ["--copy-metadata", package]
        for file in distribution.files or ():
            if file.name.upper().startswith(
                ("LICENSE", "COPYING", "NOTICE")
            ) and not any(part.endswith(".dist-info") for part in file.parts):
                path = Path(distribution.locate_file(file))
                if path.is_file():
                    arguments += [
                        "--add-data",
                        f"{path}:notices/{package}/{file.parent}",
                    ]
    if mac:
        arguments += ["--target-arch", "arm64", "--osx-bundle-identifier", "local.sucaiyu.swiftui.service"]
    arguments += media + [str(ROOT / "desktop/winui_service.py")]
    subprocess.run(arguments, cwd=ROOT, check=True)
    shutil.copytree(
        work / "dist" / ("MaterialCenter.Service.app" if mac else "MaterialCenter.Service"),
        output, dirs_exist_ok=True, symlinks=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "releases/native/winui-x64/MaterialCenter",
    )
    parser.add_argument("--require-media", action="store_true", help="缺少随包解码器时停止构建")
    parser.add_argument("--portable-zip", type=Path, help="构建后将完整应用写入指定的便携 ZIP")
    arguments = parser.parse_args()
    if arguments.portable_zip is not None:
        if (arguments.portable_zip.suffix.lower() != ".zip" or
                arguments.portable_zip.resolve().is_relative_to(arguments.output_dir.resolve())):
            parser.error("--portable-zip 必须是应用目录外的 .zip 文件")
    build(arguments.output_dir, require_media=arguments.require_media)
    if arguments.portable_zip is not None:
        build_portable_zip(arguments.output_dir, arguments.portable_zip)
