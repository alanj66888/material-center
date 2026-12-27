"""用本机 GIMP 3 查看需要其合成引擎的 XCF 画面。"""

import io
from functools import lru_cache
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

from media_support import MediaCancelled, run
from xcf_previews import XcfNeedsGimp


GIMP_PREVIEWS = threading.Lock()
_canvas = None


def find_gimp():
    if configured := os.environ.get("SUCAIYU_GIMP"):
        binary = Path(configured)
        if binary.is_absolute() and binary.is_file() and (os.name != "nt" or binary.suffix.lower() == ".exe"):
            return str(binary)
    if os.name == "nt":
        roots = [Path(os.environ[name]) for name in ("ProgramW6432", "ProgramFiles") if os.environ.get(name)]
        if base := os.environ.get("LOCALAPPDATA"):
            roots.append(Path(base) / "Programs")
        for root in roots:
            for product in sorted(root.glob("GIMP 3*"), reverse=True):
                for binary in sorted((product / "bin").glob("gimp-console-3*.exe"), reverse=True):
                    if binary.is_file():
                        return str(binary)
    elif sys.platform == "darwin":
        for app in sorted(Path("/Applications").glob("GIMP*.app"), reverse=True):
            for binary in (app / "Contents/MacOS/gimp", *sorted((app / "Contents/MacOS").glob("gimp-3*"))):
                if binary.is_file() and os.access(binary, os.X_OK):
                    return str(binary)
    return next((path for tool in ("gimp-console-3.2", "gimp-console-3.0", "gimp-3.2", "gimp-3.0")
                 if (path := shutil.which(tool))), None)


@lru_cache(maxsize=4)
def _gimp_profile(executable, isolated):
    if not isolated:
        return tempfile.TemporaryDirectory(prefix="material-gimp-profile-")

    binary = Path(executable).resolve()
    install = binary.parent.parent
    libraries = [install / "lib", install / "Resources/lib"]
    libraries.extend((install / "lib").glob("*-linux-gnu"))
    plugins = [library / "gimp/3.0/plug-ins" for library in libraries]
    if override := os.environ.get("GIMP3_PLUGINDIR"):
        plugins.insert(0, Path(override) / "plug-ins")
    for folder in plugins:
        evaluator = folder / "python-eval"
        if (evaluator / "python-eval.py").is_file():
            profile = tempfile.TemporaryDirectory(prefix="material-gimp-preview-")
            try:
                root = Path(profile.name)
                shutil.copytree(evaluator, root / "plug-ins/python-eval")
                # 保留 GIMP 原有的模块、解释器和字体配置，仅缩小插件枚举目录。
                (root / "gimprc").write_text('(plug-in-path "${gimp_dir}/plug-ins")\n', encoding="utf-8")
            except OSError:
                profile.cleanup()
                return None
            return profile
    return None


SCRIPT = r'''
from gi.repository import Gimp, Gio

image = Gimp.file_load(Gimp.RunMode.NONINTERACTIVE, Gio.File.new_for_path(source))
if image is None:
    raise RuntimeError("load")
try:
    drawable = image
    if layer_index is not None:
        pending = list(reversed(image.get_layers()))
        while pending and layer_index >= 0:
            item = pending.pop()
            if layer_index == 0:
                drawable = item
                break
            layer_index -= 1
            if item.is_group():
                pending.extend(reversed(item.get_children()))
        if drawable is image or drawable.get_name()[:240] != layer_name:
            raise RuntimeError("layer")
    limit = min(extent, max(drawable.get_width(), drawable.get_height()))
    pixels = drawable.get_thumbnail(limit, limit, Gimp.PixbufTransparency.KEEP_ALPHA)
    if pixels is None or not pixels.savev(output, "png", [], []):
        raise RuntimeError("preview")
finally:
    image.delete()
'''


def render_gimp(path, extent, checkpoint=None, *, layer=None, file_plugins=False):
    global _canvas
    from PIL import Image

    if checkpoint is not None:
        checkpoint()
    executable = find_gimp()
    if not executable:
        raise XcfNeedsGimp("此 XCF 需要本机 GIMP 3 来合成预览，也可使用同目录的工程文件名.preview.png")
    while not GIMP_PREVIEWS.acquire(timeout=0.1):
        if checkpoint is not None:
            checkpoint()
    try:
        revision = None
        if layer is None:
            info = path.stat()
            revision = (path, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, executable, file_plugins)
            if _canvas is not None and _canvas[0] == revision:
                with Image.open(io.BytesIO(_canvas[1]), formats=["PNG"]) as cached:
                    cached.thumbnail((extent, extent), reducing_gap=2)
                    return cached.copy()
        with tempfile.TemporaryDirectory(prefix="material-xcf-") as stage:
            folder = Path(stage)
            target = folder / "preview.png"
            script = (f"source={ascii(str(path))}\noutput={ascii(str(target))}\n"
                      f"extent={1024 if layer is None else min(extent, 1024)}\nlayer_index={layer.id if layer else None}\n"
                      f"layer_name={ascii(layer.name if layer else '')}\n" + SCRIPT)
            def cancelled():
                try:
                    if checkpoint is not None:
                        checkpoint()
                except MediaCancelled:
                    return True
                return False

            try:
                for isolated in ((False,) if file_plugins else (True, False)):
                    profile = _gimp_profile(executable, isolated)
                    if profile is None:
                        continue
                    process = run([executable, "--no-interface", "--new-instance", "--no-data", "--no-splash",
                                   "--batch-interpreter=python-fu-eval", "--batch", script, "--quit"], timeout=45,
                                  cancelled=cancelled, env={**os.environ, "GIMP3_DIRECTORY": profile.name})
                    if process.returncode == 0 and target.is_file():
                        break
                    target.unlink(missing_ok=True)
                else:
                    raise XcfNeedsGimp("GIMP 无法生成这一画面的预览，请检查工程版本和引用素材")
            except subprocess.TimeoutExpired as error:
                raise XcfNeedsGimp("GIMP 合成预览超时") from error
            # 刚渲染的画布可同时满足网格与详情的尺寸需求，避免再次读取工程。
            if revision is not None and target.stat().st_size <= 5 * 1024**2:
                _canvas = revision, target.read_bytes()
            with Image.open(target, formats=["PNG"]) as image:
                image.thumbnail((extent, extent), reducing_gap=2)
                return image.copy()
    finally:
        GIMP_PREVIEWS.release()
