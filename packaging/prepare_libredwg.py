"""准备独立的 DWG 转换程序及其完整对应源码。"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.error import URLError
from urllib.request import urlretrieve
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / ".build/dwg-decoder"
VERSION = "0.14"
RELEASE = f"https://github.com/LibreDWG/libredwg/releases/download/{VERSION}"
SOURCE = f"libredwg-{VERSION}.tar.xz"
SOURCE_SHA = "62ebb73b984f865960f20ed26619ea5f8789d5e3fd088fa40a2598384da81275"
WIN_ARCHIVE = f"libredwg-{VERSION}-win64.zip"
WIN_SHA = "1ad7e15344d20b3426c3435b078d82fb84b35062815946b2cca9c5fc9810fea8"
FILES = {"win-x64": ("dwg2dxf.exe", "libredwg-0.dll"), "mac-arm64": ("dwg2dxf",)}


def sha(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def download(name, expected, urls):
    target = BUILD / "downloads" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and sha(target) == expected:
        return target
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        staged = Path(temporary) / name
        for url in urls:
            try:
                urlretrieve(url, staged)
            except (OSError, URLError):
                continue
            if sha(staged) == expected:
                staged.replace(target)
                return target
    raise SystemExit(f"无法获取通过 SHA256 校验的 LibreDWG 文件 {name}")


def prepare(target):
    if target == "mac-arm64" and (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        raise SystemExit("请在 Apple Silicon 上构建 mac-arm64 的 LibreDWG。")
    source = download(SOURCE, SOURCE_SHA, (f"https://ftp.gnu.org/gnu/libredwg/{SOURCE}", f"{RELEASE}/{SOURCE}"))
    destination = BUILD / target
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=BUILD) as temporary:
        stage = Path(temporary)
        with tarfile.open(source, "r:xz") as archive:
            license_file = archive.extractfile(f"libredwg-{VERSION}/COPYING")
            (stage / "COPYING").write_text(license_file.read().decode("utf-8"), encoding="utf-8")
            if target == "mac-arm64":
                archive.extractall(stage, filter="data")
        if target == "win-x64":
            binary = download(WIN_ARCHIVE, WIN_SHA, (f"{RELEASE}/{WIN_ARCHIVE}",))
            with ZipFile(binary) as archive:
                for name in FILES[target]:
                    (stage / name).write_bytes(archive.read(name))
        else:
            tree = stage / f"libredwg-{VERSION}"
            env = {**os.environ, "MACOSX_DEPLOYMENT_TARGET": "13.0", "PYTHON": sys.executable}
            subprocess.run(["./configure", "--disable-shared", "--enable-static", "--disable-bindings",
                            "--disable-json", "--disable-docs", "--without-libiconv-prefix"],
                           cwd=tree, env=env, check=True)
            jobs = str(min(os.cpu_count() or 1, 4))
            subprocess.run(["make", "-j", jobs, "-C", "src", "libredwg.la"], cwd=tree, env=env, check=True)
            subprocess.run(["make", "-j", jobs, "-C", "programs", "dwg2dxf"], cwd=tree, env=env, check=True)
            shutil.copy2(tree / "programs/dwg2dxf", stage / "dwg2dxf")
            subprocess.run(["lipo", str(stage / "dwg2dxf"), "-verify_arch", "arm64"], check=True)
        if (target == "win-x64" and os.name == "nt") or target == "mac-arm64":
            subprocess.run([str(stage / FILES[target][0]), "--version"], check=True, timeout=15)
        shutil.copy2(source, stage / SOURCE)
        names = (*FILES[target], "COPYING", SOURCE)
        record = {"version": VERSION, "target": target, "source": SOURCE,
                  "files": {name: sha(stage / name) for name in names}}
        (stage / "build.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        for name in (*names, "build.json"):
            (stage / name).replace(destination / name)
    return destination


def bundle_libredwg(target, *, required=False):
    directory = BUILD / target
    record = directory / "build.json"
    if not record.is_file() and not required:
        return []
    hint = f"运行 python packaging/prepare_libredwg.py {target} 准备随包 DWG 转换器。"
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
        files = (*FILES[target], "COPYING", SOURCE)
        if (data["version"], data["target"], data["files"][SOURCE]) != (VERSION, target, SOURCE_SHA):
            raise ValueError(hint)
        if any(sha(directory / name) != data["files"][name] for name in files):
            raise ValueError(hint)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit(hint) from error
    vendor = f"vendor/{target}/libredwg"
    # Windows 的命令行程序和 DLL 必须保留在同一目录，macOS 的 Mach-O 由打包器签名。
    return [value for name in (*files, "build.json") for value in (
        "--add-binary" if target == "mac-arm64" and name == "dwg2dxf" else "--add-data",
        f"{directory / name}:{vendor}",
    )]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=FILES)
    print(prepare(parser.parse_args().target))
