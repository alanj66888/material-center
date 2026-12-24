"""Build independent LGPL-only FFmpeg executables; keep matching source for releases."""
from pathlib import Path
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / ".build"
VERSION = "9.1"
SOURCE_SHA = "1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433"
DAV1D_VERSION = "1.5.3"
DAV1D_SHA = "732010aa5ef461fa93355ed2c6c5fedb48ddc4b74e697eaabe8907eaeb943011"
DAV1D_ARCHIVE = f"dav1d-{DAV1D_VERSION}.tar.xz"
LLVM_TAG = "20261104"
LLVM_SHA = "66cbd5178c4a71b0d473e68ede172f8eb7d15d023e67f39201d0a69e21f6bf3c"
WINDOWS_MF_WORKER_PATCH = "mf-software-worker-count-v1"
RAW_PREVIEW_PATCH = "prores-raw-sdr-preview-v1"
RAW_PREVIEW_SOURCE = Path(__file__).with_name("ffmpeg_raw_preview.h")


def artifact(url, path, digest):
    if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        subprocess.run(
            ["curl", "--fail", "--location", "--retry", "3", url, "-o", str(path)],
            check=True,
        )
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError("SHA256 mismatch: " + path.name)


def extract(archive):
    with tarfile.open(archive) as tar:
        base = BUILD.resolve()
        for item in tar.getmembers():
            target = (base / item.name).resolve()
            if not target.is_relative_to(base):
                raise ValueError("Unsafe archive path")
            if item.issym() or item.islnk():
                link = (
                    target.parent / item.linkname
                    if item.issym()
                    else base / item.linkname
                ).resolve()
                if not link.is_relative_to(base):
                    raise ValueError("Unsafe archive link")
        tar.extractall(base)


def patch_media_foundation(source):
    """把软件编码线程限制传给 Windows 编码器，保留原有硬件编码配置。"""
    changes = {
        "mf_utils.h": [(
            "DEFINE_GUID(ff_CODECAPI_AVEncMPVGOPSize,",
            "DEFINE_GUID(ff_CODECAPI_AVEncNumWorkerThreads, 0xb0c8bf60, 0x16f7, 0x4951, 0xa3, 0x0b, 0x1d, 0xb1, 0x60, 0x92, 0x93, 0xd6);\n"
            "DEFINE_GUID(ff_CODECAPI_AVEncMPVGOPSize,",
        )],
        "mfenc.c": [
            ("    int opt_enc_hw;", "    int opt_enc_hw;\n    int opt_worker_threads;"),
            (
                "        if (c->opt_enc_scenario >= 0)",
                "        /* 素材中心，2026-12-04：限制软件编码器的工作线程和帧缓冲。 */\n"
                "        if (!c->opt_enc_hw && c->opt_worker_threads > 0) {\n"
                "            HRESULT result = ICodecAPI_SetValue(c->codec_api, &ff_CODECAPI_AVEncNumWorkerThreads,\n"
                "                                                 FF_VAL_VT_UI4(c->opt_worker_threads));\n"
                "            av_log(avctx, AV_LOG_VERBOSE, \"MFT encoder threads=%d result=%s\\n\",\n"
                "                   c->opt_worker_threads, ff_hr_str(result));\n"
                "        }\n\n"
                "        if (c->opt_enc_scenario >= 0)",
            ),
            (
                '    {"scenario",',
                '    {"worker_threads", "Set software Media Foundation encoder worker threads",'
                ' OFFSET(opt_worker_threads), AV_OPT_TYPE_INT, {.i64 = 2}, 0, 16, VE},\n'
                '    {"scenario",',
            ),
        ],
    }
    for filename, edits in changes.items():
        path = source / "libavcodec" / filename
        original = contents = path.read_text(encoding="utf-8")
        for anchor, replacement in edits:
            if replacement not in contents:
                if contents.count(anchor) != 1:
                    raise ValueError(f"FFmpeg 源码版本与线程补丁不匹配：{filename}")
                contents = contents.replace(anchor, replacement)
        if contents != original:
            path.write_text(contents, encoding="utf-8")


def patch_raw_preview(source):
    path = source / "libavfilter" / "vf_scale.c"
    original = contents = path.read_text(encoding="utf-8")
    changes = (
        ('#include "video.h"', '#include "video.h"\n#include "material_raw_preview.h"'),
        ("    FFFrameSync fs;", "    FFFrameSync fs;\n    int raw_preview;"),
        ("    .p.flags         = AVFILTER_FLAG_DYNAMIC_INPUTS,",
         "    .p.flags         = AVFILTER_FLAG_DYNAMIC_INPUTS | AVFILTER_FLAG_SLICE_THREADS,"),
        ("    int ret, flags_orig, frame_changed;", "    int ret, flags_orig, frame_changed, developed = 0;"),
        ("    if (scale->in_color_matrix != -1)\n", """    if (scale->raw_preview) {
        developed = develop_raw_preview(ctx, &in);
        if (developed < 0) {
            ret = developed;
            av_frame_free(&out);
            goto err;
        }
    }

    if (scale->in_color_matrix != -1)
"""),
        ("    out->colorspace = outlink->colorspace;", """    out->colorspace = outlink->colorspace;
    if (developed && out->colorspace == AVCOL_SPC_UNSPECIFIED)
        out->colorspace = av_pix_fmt_desc_get(out->format)->flags & AV_PIX_FMT_FLAG_RGB
                         ? AVCOL_SPC_RGB : AVCOL_SPC_BT709;"""),
        ("    { NULL }\n};\n\nstatic const AVClass scale_class", """
    { "raw_preview", "Develop camera RAW preview using embedded color parameters",
      OFFSET(raw_preview), AV_OPT_TYPE_BOOL, { .i64 = 0 }, 0, 1, FLAGS },
    { NULL }
};

static const AVClass scale_class"""),
    )
    for anchor, replacement in changes:
        if replacement not in contents:
            if contents.count(anchor) != 1:
                raise ValueError("FFmpeg 源码版本与 RAW 预览补丁不匹配")
            contents = contents.replace(anchor, replacement)
    if contents != original:
        path.write_text(contents, encoding="utf-8")
    header = path.with_name("material_raw_preview.h")
    header_source = RAW_PREVIEW_SOURCE.read_bytes()
    if not header.is_file() or header.read_bytes() != header_source:
        header.write_bytes(header_source)


def build_dav1d(work, destination, env, compiler=None):
    """静态链接 CPU 解码器，让 AV1 在没有可用硬解的设备上也能解码。"""
    archive = BUILD / DAV1D_ARCHIVE
    artifact(f"https://download.videolan.org/pub/videolan/dav1d/{DAV1D_VERSION}/{DAV1D_ARCHIVE}", archive, DAV1D_SHA)
    source = BUILD / f"dav1d-{DAV1D_VERSION}"
    if not source.exists():
        extract(archive)
    prefix = work / "dav1d-install"
    directory = work / "dav1d-build"
    options = [
        "--prefix", str(prefix), "--libdir", "lib", "--buildtype", "release",
        "--default-library", "static", "-Denable_tools=false", "-Denable_tests=false",
    ]
    if compiler:
        cross = work / "dav1d-cross.ini"
        cross.write_text(
            f"[binaries]\nc = {compiler!r}\nar = 'x86_64-w64-mingw32-ar'\n"
            "[host_machine]\nsystem = 'windows'\ncpu_family = 'x86_64'\ncpu = 'x86_64'\nendian = 'little'\n",
            encoding="utf-8",
        )
        options += ["--cross-file", str(cross)]
    else:
        options += ["-Dc_args=-mmacosx-version-min=13.0"]
    if (directory / "build.ninja").is_file():
        options += ["--reconfigure"]
    subprocess.run(["meson", "setup", str(directory), str(source), *options], env=env, check=True)
    subprocess.run(["meson", "compile", "-C", str(directory), "-j", str(min(8, os.cpu_count() or 2))], env=env, check=True)
    subprocess.run(["meson", "install", "-C", str(directory), "--no-rebuild"], env=env, check=True)
    env["PKG_CONFIG_PATH"] = str(prefix / "lib" / "pkgconfig")
    if compiler:
        env["PKG_CONFIG_LIBDIR"] = env["PKG_CONFIG_PATH"]
    shutil.copy2(archive, destination / archive.name)
    shutil.copy2(source / "COPYING", destination / "dav1d-COPYING")


def build(target):
    BUILD.mkdir(exist_ok=True)
    archive = BUILD / f"nc-ffmpeg-{VERSION}.tar.xz"
    artifact(
        f"https://ffmpeg.org/releases/ffmpeg-{VERSION}.tar.xz", archive, SOURCE_SHA
    )
    source = BUILD / f"ffmpeg-{VERSION}"
    if not source.exists():
        extract(archive)
    patch_raw_preview(source)
    if target == "win-x64":
        patch_media_foundation(source)
    work = BUILD / ("ffmpeg-lgpl-" + target)
    work.mkdir(exist_ok=True)
    destination = BUILD / "release-media-noncommercial" / target / "ffmpeg"
    destination.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    nasm = BUILD / "nasm-2.16.03"
    if target == "win-x64" and not (nasm / "nasm").exists() and not shutil.which("nasm"):
        archive_nasm = BUILD / "nasm-2.16.03.tar.xz"
        artifact(
            "https://www.nasm.us/pub/nasm/releasebuilds/2.16.03/nasm-2.16.03.tar.xz",
            archive_nasm,
            "1412a1c760bbd05db026b6c0d1657affd6631cd0a63cddb6f73cc6d4aa616148",
        )
        if not nasm.exists():
            extract(archive_nasm)
        subprocess.run(["./configure"], cwd=nasm, check=True)
        subprocess.run(["make", "-j8"], cwd=nasm, check=True)
    if (nasm / "nasm").exists():
        env["PATH"] = str(nasm) + os.pathsep + env["PATH"]
    flags = [
        "--disable-doc",
        "--disable-debug",
        "--disable-network",
        "--disable-autodetect",
        "--disable-gpl",
        "--disable-nonfree",
        "--disable-version3",
        "--disable-programs",
        "--enable-ffmpeg",
        "--disable-encoders",
        "--enable-encoder=mjpeg,png,targa,mpeg2video,aac,mp2,pcm_s16le",
        "--disable-muxers",
        "--enable-muxer=mp4,mpegts,segment,image2,null,wav,adts",
        "--disable-outdevs",
        "--disable-indevs",
        "--enable-indev=lavfi",
        "--enable-small",
    ]
    dav1d_compiler = None
    if target == "mac-arm64":
        env["MACOSX_DEPLOYMENT_TARGET"] = "13.0"
        flags += [
            "--extra-cflags=-mmacosx-version-min=13.0",
            "--extra-ldflags=-mmacosx-version-min=13.0",
            "--arch=arm64",
            "--cc=/usr/bin/clang",
            "--enable-videotoolbox",
            "--enable-audiotoolbox",
            "--enable-encoder=h264_videotoolbox",
        ]
    else:
        if sys.platform.startswith("linux"):
            if not shutil.which("x86_64-w64-mingw32-gcc"):
                raise SystemExit("请先安装 Windows x64 的 MinGW-w64 交叉编译器。")
            dav1d_compiler = "x86_64-w64-mingw32-gcc"
            compiler = [f"--cc={dav1d_compiler}", "--extra-ldflags=-static"]
        elif sys.platform == "darwin":
            name = f"llvm-mingw-{LLVM_TAG}-ucrt-macos-universal"
            tool = BUILD / name
            if not tool.exists():
                llvm = BUILD / (name + ".tar.xz")
                artifact(
                    f"https://github.com/mstorsjo/llvm-mingw/releases/download/{LLVM_TAG}/{name}.tar.xz",
                    llvm,
                    LLVM_SHA,
                )
                extract(llvm)
            env["PATH"] = str(tool / "bin") + os.pathsep + env["PATH"]
            dav1d_compiler = "x86_64-w64-mingw32-clang"
            compiler = [f"--cc={dav1d_compiler}", "--cxx=x86_64-w64-mingw32-clang++"]
        else:
            raise SystemExit("请在 Linux 或 macOS 上交叉编译 Windows 解码器。")
        flags += [
            "--target-os=mingw32",
            "--arch=x86_64",
            "--enable-cross-compile",
            "--cross-prefix=x86_64-w64-mingw32-",
            *compiler,
            "--enable-mediafoundation",
            "--enable-d3d11va",
            "--enable-encoder=h264_mf",
        ]
        if not shutil.which("nasm", path=env["PATH"]):
            flags += ["--disable-x86asm"]
    build_dav1d(work, destination, env, dav1d_compiler)
    flags += ["--enable-libdav1d", "--pkg-config=pkg-config", "--pkg-config-flags=--static"]
    fingerprint = work / "build-options.json"
    options = json.dumps(flags, sort_keys=True)
    if (work / "Makefile").exists() and (
        not fingerprint.exists() or fingerprint.read_text() != options
    ):
        subprocess.run(["make", "clean"], cwd=work, env=env, check=True)
    configuration = [str(source / "configure"), *flags]
    subprocess.run(configuration, cwd=work, env=env, check=True)
    subprocess.run(
        ["make", "-j", str(min(8, os.cpu_count() or 2))], cwd=work, env=env, check=True
    )
    fingerprint.write_text(options)
    binary = "ffmpeg.exe" if target == "win-x64" else "ffmpeg"
    shutil.copy2(work / binary, destination / binary)
    shutil.copy2(source / "COPYING.LGPLv2.1", destination / "COPYING.LGPLv2.1")
    shutil.copy2(source / "LICENSE.md", destination / "FFmpeg-LICENSE.md")
    (destination / "build.json").write_text(
        json.dumps(
            {
                "version": VERSION,
                "target": target,
                "source_sha256": SOURCE_SHA,
                "binary_sha256": hashlib.sha256((destination / binary).read_bytes()).hexdigest(),
                "configure": flags,
                "patches": [RAW_PREVIEW_PATCH, *([WINDOWS_MF_WORKER_PATCH] if target == "win-x64" else [])],
                "source_asset": f"ffmpeg-{VERSION}-source.tar.xz",
                "dav1d_sha256": DAV1D_SHA,
            },
            indent=2,
        )
    )
    release = ROOT / "releases"
    release.mkdir(exist_ok=True)
    shutil.copy2(archive, release / f"ffmpeg-{VERSION}-source.tar.xz")
    print(destination / binary, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=["mac-arm64", "win-x64"])
    build(parser.parse_args().target)
