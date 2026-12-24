"""构建并准备原生包使用的解码器。"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile

from prepare_ffmpeg import artifact


ROOT = Path(__file__).resolve().parents[1]
TARGETS = {"win-x64": "x86_64-pc-windows-msvc", "mac-arm64": "aarch64-apple-darwin"}
DECODERS = {
    "jpegxl": ("materialcenter-jxl-preview", ROOT / "desktop/jpegxl-preview/Cargo.toml"),
    "affinity": ("materialcenter-affinity-preview", ROOT / "desktop/affinity-preview/Cargo.toml"),
    "meshopt": ("materialcenter_meshopt_preview", ROOT / "desktop/meshopt-preview/Cargo.toml"),
    "basisu": ("materialcenter_basisu_preview", ROOT / "desktop/basisu-preview/Cargo.toml"),
    "fbx": ("materialcenter_fbx_preview", ROOT / "desktop/fbx-preview/Cargo.toml"),
    "mesh-raster": ("materialcenter_mesh_raster", ROOT / "desktop/mesh-raster/Cargo.toml"),
    "fig": ("materialcenter-fig-preview", ROOT / "desktop/fig-preview/Cargo.toml"),
    "idml": ("materialcenter-idml-preview", ROOT / "desktop/idml-preview/Cargo.toml"),
}
BASISU_ARCHIVE = "basisu_c_sys-0.9.1.crate"
BASISU_URL = f"https://static.crates.io/crates/basisu_c_sys/{BASISU_ARCHIVE}"
BASISU_SHA256 = "cd84020bf440612079c6ddb372d4c293a91e7f1cbc055f2cbacc1fc943b88667"
UFBX_BASE_URL = "https://raw.githubusercontent.com/ufbx/ufbx/3578c14f39343fcd132a95451ffb0987f364607a"
UFBX_FILES = {
    "ufbx.h": "cdf616d91a1d3f8840b84f8549dfbea6d7a909cde74f32172d5a23e4aa21e6bd",
    "ufbx.c": "7029250f102e1295e5041aec94a903ac67e5b2e706fe1d96299fb2b74d894d70",
    "LICENSE": "0dd48ebadf52273c736256325c8f078c03c8bb4facee22a4122de0ad3f615391",
}


def filename(target, decoder="jpegxl"):
    if decoder in {"meshopt", "basisu", "fbx", "mesh-raster"}:
        return DECODERS[decoder][0] + ".dll" if target == "win-x64" else "lib" + DECODERS[decoder][0] + ".dylib"
    return DECODERS[decoder][0] + (".exe" if target == "win-x64" else "")


def prepare(target, cargo, decoder="jpegxl"):
    architecture = TARGETS[target]
    manifest = DECODERS[decoder][1]
    root = ROOT / ".build" / f"{decoder}-decoder"
    build = root / "cargo"
    environment = None
    if decoder == "basisu":
        root.mkdir(parents=True, exist_ok=True)
        archive_path = root / BASISU_ARCHIVE
        artifact(BASISU_URL, archive_path, BASISU_SHA256)
        vendor = "basisu_c_sys-0.9.1/vendored/basis_universal/"
        with tarfile.open(archive_path) as archive:
            # 只取链接进解码器的上游 C/C++ 源码和许可。
            archive.extractall(root, (item for item in archive if item.isfile() and item.name.startswith(
                (vendor + "transcoder/", vendor + "zstd/"))), filter="data")
        basisu = root / vendor
        environment = {**os.environ, "MATERIALCENTER_BASISU_SOURCE": str(basisu)}
    if decoder == "fbx":
        ufbx = root / "ufbx-0.23.2"
        ufbx.mkdir(parents=True, exist_ok=True)
        for name, digest in UFBX_FILES.items():
            artifact(f"{UFBX_BASE_URL}/{name}", ufbx / name, digest)
        environment = {**os.environ, "MATERIALCENTER_UFBX_SOURCE": str(ufbx)}
    if decoder == "idml":
        # 发行包使用静态 Little CMS，避免依赖打包机器上安装的共享库。
        environment = {**os.environ, "LCMS2_STATIC": "1"}
    command = [str(cargo), "build", "--locked", "--release", "--manifest-path", str(manifest),
               "--target", architecture, "--target-dir", str(build)]
    subprocess.run(command, cwd=ROOT, check=True, env=environment)
    info = json.loads(subprocess.check_output(
        [str(cargo), "metadata", "--locked", "--format-version=1", "--filter-platform", architecture,
         "--manifest-path", str(manifest)], cwd=ROOT, encoding="utf-8",
    ))
    destination = root / target
    destination.mkdir(parents=True, exist_ok=True)
    binary = destination / filename(target, decoder)
    shutil.copy2(build / architecture / "release" / binary.name, binary)

    licenses = destination / "licenses"
    licenses.mkdir(exist_ok=True)
    dependencies = []
    if decoder == "basisu":
        upstream = licenses / "basis-universal"
        upstream.mkdir(exist_ok=True)
        for source, name in ((manifest.parent / "licenses/LICENSE-Basis-Universal", "LICENSE-Basis-Universal"),
                             (basisu / "zstd/LICENSE", "LICENSE-Zstandard")):
            shutil.copy2(source, upstream / name)
        dependencies.append({"source": BASISU_URL, "sha256": BASISU_SHA256,
                             "files": ["LICENSE-Basis-Universal", "LICENSE-Zstandard"]})
    if decoder == "fbx":
        upstream = licenses / "ufbx-0.23.2"
        upstream.mkdir(exist_ok=True)
        shutil.copy2(ufbx / "LICENSE", upstream)
        dependencies.append({"source": UFBX_BASE_URL, "sha256": UFBX_FILES, "files": ["LICENSE"]})
    for package in sorted(info["packages"], key=lambda value: (value["name"], value["version"])):
        if not package.get("source"):
            continue
        name = f'{package["name"]}-{package["version"]}'
        directory = Path(package["manifest_path"]).parent
        included = []
        candidates = list(directory.iterdir())
        upstream_source = package["source"]
        if package["name"] in {"craft-affinity", "figstudio-fig", "figstudio-render"} or upstream_source.startswith(
            "git+https://github.com/paged-media/core.git"
        ):
            # 此 crate 的许可与声明由上游工作区根目录统一提供。
            candidates.extend(directory.parents[1].iterdir())
        if package["name"] == "meshopt":
            # crate 压缩包省略了 Rust 绑定许可，C++ 许可保留在上游头文件末尾。
            candidates.extend((manifest.parent / "licenses").iterdir())
            header = directory / "vendor/src/meshoptimizer.h"
            output = licenses / name / "meshoptimizer.h"
            output.parent.mkdir(exist_ok=True)
            shutil.copy2(header, output)
            included.append(output.name)
        for path in candidates:
            if path.is_file() and path.name.lower().startswith(("license", "copying", "notice", "unlicense")):
                output = licenses / name / path.name
                output.parent.mkdir(exist_ok=True)
                shutil.copy2(path, output)
                included.append(path.name)
        dependencies.append({"crate": name, "license": package.get("license"), "source": upstream_source,
                             "files": sorted(included)})
    (destination / "build.json").write_text(json.dumps({
        "target": target, "architecture": architecture,
        "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "dependencies": dependencies,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(binary)


def bundle_arguments(target, *, required=False, decoder="jpegxl"):
    directory = ROOT / ".build" / f"{decoder}-decoder" / target
    binary = directory / filename(target, decoder)
    record = directory / "build.json"
    licenses = directory / "licenses"
    if not binary.is_file() and not required:
        return []
    if not binary.is_file() or not record.is_file() or not licenses.is_dir():
        raise SystemExit(f"先运行 python packaging/prepare_jpegxl.py {target} --decoder {decoder} 准备解码器。")
    data = json.loads(record.read_text(encoding="utf-8"))
    if (data.get("architecture") != TARGETS[target] or data.get("target") != target
            or data.get("binary_sha256") != hashlib.sha256(binary.read_bytes()).hexdigest()):
        raise SystemExit(f"{decoder} 解码器与构建记录不匹配，请重新准备。")
    vendor = f"vendor/{target}/{decoder}"
    arguments = ["--add-binary", f"{binary}:{vendor}", "--add-data", f"{record}:{vendor}"]
    if any(licenses.iterdir()):
        arguments += ["--add-data", f"{licenses}:{vendor}/licenses"]
    return arguments


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=TARGETS)
    parser.add_argument("--decoder", choices=DECODERS, default="jpegxl")
    parser.add_argument("--cargo", default="cargo", help="可指定独立 Rust 工具链的 cargo 程序")
    arguments = parser.parse_args()
    prepare(arguments.target, arguments.cargo, arguments.decoder)
