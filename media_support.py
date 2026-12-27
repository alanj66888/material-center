"""On-demand metadata, RAW previews and compatible video proxies; originals stay intact."""

import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import sys
import time
from contextlib import contextmanager, suppress
from functools import lru_cache, wraps
from zipfile import ZipFile
import cache_maintenance
from animated_previews import ANIMATED_STILLS, has_animation, write_animation
from cad_previews import CAD_DRAWINGS, convert_dwg
from fbx_previews import FbxAnimation
from mesh_previews import MAX_TRIANGLES, MAX_VERTICES, MESH_FORMATS, MESH_VIEWS, mesh_frame_image, mesh_image, mesh_preview_resources, read_gltf_animation
from usd_previews import USD_FORMATS, UsdPreview

from source_identity import source_identity
from still_previews import STILL_CODECS, professional_still
from design_previews import (
    AFFINITY, AFTER_EFFECTS, ANIMATE, ARCHIVED_ARTBOARDS, ARCHIVED_DESIGNS, COREL_DRAW, DESIGN_METADATA, GENERATED_DOCUMENTS, ILLUSTRATOR, INDESIGN, LAYERED_RASTERS, PHOTOSHOP, DesignPreviewUnavailable,
    design_details, mogrt_motion_member, project_preview_revision, render_design,
)
from document_previews import (
    GRAPHICS,
    PAGED_GRAPHICS,
    FONT_FORMATS,
    font_details,
    graphic_details,
    render_font,
    render_graphic,
)
from desktop.windows_ffmpeg import launch_decoder, staged_ffmpeg

# 两个普通预览名额，另一个留给用户主动打开的预览。
DECODERS = threading.BoundedSemaphore(3)
PHOTOSHOP_LAYERS_LOCK = threading.Lock()
DWG_CONVERSION_LOCKS = tuple(threading.Lock() for _ in range(16))
# 单帧任务限制输入解码和缩放线程，减少并行生成 4K 封面时的帧缓冲。
STILL_FRAME_INPUT_OPTIONS = ("-filter_threads", "1", "-threads:v", "2")
CAMERA_RAW_VIDEOS = {"cine", "r3d"}
R3D_REDUCED_DECODE = ("-lowres", "2")
# 高速摄影机可达到数千帧每秒。保持播放速度，只减少预览需要缩放和编码的帧数。
CINE_PREVIEW_RATE = "fps=fps='min(max(source_fps,8),30)':eof_action=pass"
PROXY_DECODER = threading.BoundedSemaphore(1)
RAW = set(
    "dng raw cr2 cr3 nef nrw arw srf sr2 raf orf rw2 pef srw x3f 3fr erf kdc mrw mos mef dcr iiq rwl k25 bay ptx cap gpr fff arq".split()
)
WEB_IMAGES = set("jpg jpeg png gif webp bmp avif svg ico".split())
WEB_VIDEO = set("mp4 m4v mov webm ogv".split())
FFMPEG_STILLS = frozenset({"dpx", "hdr", "heic", "heif", "hif", "iff", "pam", "pfm"})
VVC_EXTENSIONS = frozenset({"266", "h266", "vvc"})
ELEMENTARY_VIDEOS = VVC_EXTENSIONS | {"h264", "h265", "hevc", "ivf", "obu", "m2v"}
ADDITIONAL_AUDIO = frozenset({"mp2", "eac3", "wv", "tta"})


def bundled_ffmpeg():
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    target = "win-x64" if sys.platform == "win32" else "mac-arm64"
    vendor = Path(os.environ.get("SUCAIYU_MEDIA_LIBS", str(base / "vendor" / target)))
    return vendor / "ffmpeg" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")


def bundled_windows_ffmpeg(binary):
    return os.name == "nt" and not os.environ.get("SUCAIYU_MEDIA_LIBS") and binary == str(bundled_ffmpeg())


def ffmpeg():
    configured = os.environ.get("SUCAIYU_FFMPEG")
    if configured and Path(configured).is_file():
        return configured
    bundled = bundled_ffmpeg()
    if bundled.is_file():
        return str(bundled)
    binary = shutil.which("ffmpeg")
    if binary:
        return binary
    if sys.platform == "darwin":
        # 通过 Finder 启动时，Homebrew 的目录通常不在 PATH 里。
        homebrew = Path("/opt/homebrew/bin/ffmpeg")
        if homebrew.is_file():
            return str(homebrew)
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        return None


@lru_cache(maxsize=4)
def bundled_raw_preview(binary):
    if binary != str(bundled_ffmpeg()):
        return False
    try:
        record = json.loads(Path(binary).with_name("build.json").read_text(encoding="utf-8"))
        return "prores-raw-sdr-preview-v1" in record.get("patches", ())
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def video_preview_scale(binary, scale):
    return f"{scale}:raw_preview=1" if bundled_raw_preview(binary) else scale


def jpegxl_animation_tool():
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    target = "win-x64" if os.name == "nt" else "mac-arm64"
    name = "materialcenter-jxl-preview.exe" if os.name == "nt" else "materialcenter-jxl-preview"
    vendor = Path(os.environ.get("SUCAIYU_MEDIA_LIBS", str(base / "vendor" / target)))
    for binary in (vendor / "jpegxl" / name, base / ".build" / "jpegxl-decoder" / target / name):
        if binary.is_file():
            return binary
    raise ValueError("未安装随包 JPEG XL 动图解码器")


def video_encoder_args():
    if sys.platform == "darwin":
        return ["-c:v", "h264_videotoolbox", "-allow_sw", "1", "-b:v", "3M"]
    if os.name == "nt":
        return ["-c:v", "h264_mf", "-b:v", "3M"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "25"]


def ffmpeg_duration(text):
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if match:
        return int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])


def capabilities():
    import importlib.util

    return {
        "ffmpeg": bool(ffmpeg()),
        "raw": importlib.util.find_spec("rawpy") is not None,
        "images": importlib.util.find_spec("PIL") is not None,
    }


PROCESSES = set()
PROCESS_LOCK = threading.Lock()


def stop_processes():
    with PROCESS_LOCK:
        processes = list(PROCESSES)
    for process in processes:
        try:
            process.kill()
        except OSError:
            pass


class MediaCancelled(ValueError):
    pass


def check_cancelled(cancelled):
    if cancelled and cancelled():
        raise MediaCancelled("预览已取消")


class PreviewImageReader(io.BufferedReader):
    def __init__(self, path, cancelled):
        super().__init__(io.FileIO(path, "r"))
        self.cancelled = cancelled

    def read(self, size=-1):
        check_cancelled(self.cancelled)
        return super().read(size)

    def seek(self, offset, whence=io.SEEK_SET):
        check_cancelled(self.cancelled)
        return super().seek(offset, whence)


def run(arguments, timeout=60, cancelled=None, *, env=None, capture_output=True):
    check_cancelled(cancelled)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    staged = None
    if isinstance(arguments, (list, tuple)) and arguments and bundled_windows_ffmpeg(arguments[0]):
        staged = staged_ffmpeg(arguments[0])
        check_cancelled(cancelled)
    process, _ = launch_decoder(
        arguments,
        staged=staged,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture_output else subprocess.DEVNULL,
        stderr=subprocess.PIPE if capture_output else subprocess.DEVNULL,
        creationflags=creationflags,
        env=env,
    )
    with PROCESS_LOCK:
        PROCESSES.add(process)
    try:
        deadline = time.monotonic() + timeout
        while True:
            if cancelled and cancelled():
                process.kill()
                process.communicate()
                raise MediaCancelled("预览已取消")
            try:
                stdout, stderr = process.communicate(
                    timeout=min(0.05 if cancelled else 0.3, max(0.01, deadline - time.monotonic()))
                )
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    process.kill()
                    process.communicate()
                    raise
        return subprocess.CompletedProcess(
            arguments, process.returncode, stdout, stderr
        )
    finally:
        with PROCESS_LOCK:
            PROCESSES.discard(process)


def protected(method):
    @wraps(method)
    def execute(self, file, *args, **kwargs):
        folder = self.folder(file)
        with cache_maintenance.pin(folder):
            folder.mkdir(exist_ok=True)
            return method(self, file, *args, **kwargs)

    return execute


class MediaSupport:
    def __init__(self, data):
        self.cache = Path(data) / "preview-cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.grid_cache = Path(data) / "grid-preview-cache"
        self._layer_indexes = {}
        self._mesh_animation = None
        self._mesh_animation_lock = threading.Lock()
        self._usd_scene = None
        self._usd_scene_lock = threading.Lock()

    def cache_path(self, file, *, poster=False, legacy_poster=False):
        path = Path(file["path"])
        if "modified" in file.keys() and "size" in file.keys():
            generation = "index-v2:" + repr(file["modified"]) + ":" + str(file["size"])
        else:
            status = path.stat()
            generation = str(status.st_mtime_ns) + ":" + str(status.st_size)
        if not poster and "xfl_document" in file.keys() and file["ext"] == "xfl" and (document := file["xfl_document"]):
            generation += f':xfl:{document["source_identity"]}:{document["modified"]!r}:{document["size"]}'
        # 旧索引继续按原路径命中磁盘缓存；确认改名时会在索引中保留它。
        identity = file["preview_identity"] if poster and "preview_identity" in file.keys() else None
        if "ext" in file.keys() and file["ext"] in FFMPEG_STILLS:
            generation += ":media-still-v1"
        if poster and not legacy_poster and "ext" in file.keys() and file["ext"] in ILLUSTRATOR:
            generation += ":illustrator-preview-v2"
        if "gltf_revision" in file.keys():
            generation += ":gltf-resources:" + file["gltf_revision"]
        if "usd_revision" in file.keys():
            generation += ":usd-resources:" + file["usd_revision"]
        if "ext" in file.keys() and file["ext"] in USD_FORMATS and not legacy_poster:
            generation += ":usd-skeleton-v1"
        if poster and "kind" in file.keys() and file["kind"] == "project":
            generation += ":project-preview:" + project_preview_revision(
                file, include_fbx=not legacy_poster, include_idml=not legacy_poster, include_xfl_assets=not legacy_poster,
            )
            if (not legacy_poster and file["ext"] == "idml"
                    and "idml_references_pending" in file.keys() and file["idml_references_pending"]):
                generation += ":idml-links-pending"
            if file["ext"] == "glb":
                generation += ":base-color-v1"
            if file["ext"] in {"glb", "gltf"} and not legacy_poster:
                generation += ":basis-textures-v1"
            if file["ext"] == "fbx" and not legacy_poster:
                generation += ":fbx-external-textures-v1"
        key = hashlib.sha256(((identity or str(path)) + "\0" + generation).encode()).hexdigest()
        return self.cache / key

    def folder(self, file):
        folder = self.cache_path(file)
        folder.mkdir(exist_ok=True)
        cache_maintenance.touch(folder)
        return folder

    @contextmanager
    def design_input(self, file, cancelled=None):
        if "xfl_document" in file.keys() and (document := file["xfl_document"]):
            self.check_poster_source(document)
            yield file
            self.check_poster_source(document)
            return
        if file["ext"] != "dwg":
            yield file
            return
        folder = self.folder(file)
        target = folder / "converted-drawing-v1.dxf"
        with cache_maintenance.pin(folder):
            if not target.is_file():
                lock = DWG_CONVERSION_LOCKS[int(folder.name[:2], 16) % len(DWG_CONVERSION_LOCKS)]
                while not lock.acquire(timeout=0.05):
                    check_cancelled(cancelled)
                try:
                    if not target.is_file():
                        check_cancelled(cancelled)
                        self.check_poster_source(file)
                        with tempfile.TemporaryDirectory(prefix="dwg-", dir=folder) as temporary:
                            output = Path(temporary) / "layout.dxf"
                            convert_dwg(Path(file["path"]), output, run, cancelled)
                            self.check_poster_source(file)
                            check_cancelled(cancelled)
                            os.replace(output, target)
                finally:
                    lock.release()
            yield {**file, "cad_source": target}

    def _usd_preview_input(self, file, cancelled):
        # 普通缩略图不占用这个缓存，保留最近一次打开的场景供连续旋转。
        if file["ext"] != "usdz" and "usd_versions" not in file.keys():
            return file
        revision = self.cache_path(file)
        with self._usd_scene_lock:
            check_cancelled(cancelled)
            if self._usd_scene is None or self._usd_scene[0] != revision:
                def checkpoint():
                    check_cancelled(cancelled)

                scene = self._open_usd_scene(file, checkpoint)
                self._usd_scene = revision, scene, scene.preview(True, checkpoint)
            parts = self._usd_scene[2]
        return {**file, "_usd_scene": parts}

    @staticmethod
    def _open_usd_scene(file, checkpoint):
        return UsdPreview(file["path"], max_triangles=MAX_TRIANGLES, max_vertices=MAX_VERTICES,
                          library=file.get("usd_root"), versions=file.get("usd_versions"),
                          cancelled=checkpoint, retain=True)

    def generated_document_path(self, file):
        leaf = "illustrator-artboards-v1.pdf" if file["ext"] in ILLUSTRATOR else "indesign-pages-v1.pdf"
        return self.cache_path(file, poster=True) / leaf

    def cached_generated_document(self, file):
        if "ext" in file.keys() and file["ext"] in GENERATED_DOCUMENTS:
            path = self.generated_document_path(file)
            if path.is_file():
                return path
            if "idml_references_pending" in file.keys() and file["idml_references_pending"]:
                previous = self.cache_path(file, poster=True, legacy_poster=True) / path.name
                if previous.is_file():
                    return previous
        return None

    def cached_metadata(self, file, *, require_video_format=False, allow_legacy=False):
        try:
            metadata_path = self.cache_path(file) / "metadata.json"
            if allow_legacy and "ext" in file.keys() and file["ext"] in USD_FORMATS and not metadata_path.is_file():
                metadata_path = self.cache_path(file, legacy_poster=True) / "metadata.json"
            saved = json.loads(metadata_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict) and (
                "ext" not in file.keys() or file["ext"] not in DESIGN_METADATA or (
                    saved.get("design_schema") == 1 and (file["ext"] != "mogrt" or "motion_preview" in saved)
                    and (allow_legacy or file["ext"] != "procreate" or "procreate_timelapse" in saved)
                    and (allow_legacy or file["ext"] not in LAYERED_RASTERS or "raster_document" in saved)
                    and (allow_legacy or file["ext"] != "sketch" or "sketch_artboards" in saved)
                    and (allow_legacy or file["ext"] not in {"xd", "fig"} or "artboard_catalogue" in saved)
                    and (allow_legacy or file["ext"] != "idml" or "idml_layout" in saved or saved.get("document_preview_generated"))
                    and (allow_legacy or file["ext"] != "fbx" or "fbx_clips" in saved)
                    and (allow_legacy or file["ext"] not in USD_FORMATS | {"gltf", "glb"} or "mesh_clips" in saved)
                )
            ) and (
                not require_video_format or saved.get("codec") != "h264" or "pixel_format" in saved
            ) and (
                "ext" not in file.keys() or file["ext"] not in ANIMATED_STILLS or "animated_image" in saved
            ) and (
                allow_legacy or "ext" not in file.keys() or file["ext"] not in INDESIGN
                or "preview_page_count" in saved or saved.get("document_preview_generated")
            ) and (
                allow_legacy or "ext" not in file.keys() or file["ext"] not in ILLUSTRATOR or "illustrator_preview_kind" in saved
            ):
                if "ext" in file.keys() and file["ext"] in GENERATED_DOCUMENTS:
                    cached = self.cached_generated_document(file)
                    generated = saved.get("document_preview_generated") or saved.get("illustrator_preview_kind") == "rendered"
                    if bool(cached) != bool(generated):
                        return None
                return saved
        except (OSError, ValueError):
            pass
        return None

    @staticmethod
    def generated_document_metadata(file, result):
        result["document_preview_generated"] = True
        if file["ext"] in ILLUSTRATOR:
            result["illustrator_preview_kind"] = "rendered"
        else:
            result["design_schema"] = 1

    @staticmethod
    def save_metadata(folder, result):
        temporary = folder / (threading.current_thread().name + ".metadata.tmp")
        try:
            temporary.write_text(json.dumps(result), encoding="utf-8")
            os.replace(temporary, folder / "metadata.json")
        except OSError:
            # Windows 上正在读取的缓存可能短暂占用目标文件。
            with suppress(OSError):
                temporary.unlink(missing_ok=True)

    @staticmethod
    def video_metadata(text):
        text = text.split("Stream mapping:", 1)[0]
        result = {"duration": ffmpeg_duration(text), "width": None, "height": None, "codec": None}
        container = re.search(r"(?m)^Input #0,\s+([a-zA-Z0-9_,]+),\s+from\s", text)
        if container:
            result["container"] = container[1]
        streams = re.split(r"(?m)(?=^\s*Stream #)", text)
        videos = [stream for stream in streams if "Video:" in stream and "(attached pic)" not in stream]
        selected = next((stream for stream in videos if "(default)" in stream), videos[0] if videos else "")
        video = re.search(r"Video:\s*([^,\s]+).*?,\s*([1-9]\d{0,5})x([1-9]\d{0,5})\b", selected)
        if video:
            pixels = re.search(
                r",\s*([a-z][a-z0-9_]*)\s*(?:\([^)]*\))?,\s*\d+x\d+$", video[0],
            )
            width, height = int(video[2]), int(video[3])
            rotation = re.search(r"rotation of\s*(-?[\d.]+)", selected)
            if rotation and round(float(rotation[1])) % 180:
                width, height = height, width
            result.update(codec=video[1], width=width, height=height,
                          pixel_format=pixels[1] if pixels else None)
        audio = re.search(r"Audio:\s*([^,\s]+)", text)
        if audio:
            result["audio_codec"] = audio[1]
        return result

    @staticmethod
    def image_dimensions(image):
        width, height = image.size
        return (height, width) if image.getexif().get(274) in (5, 6, 7, 8) else (width, height)

    @staticmethod
    def raw_dimensions(image):
        width, height = image.sizes.width, image.sizes.height
        return (height, width) if image.sizes.flip in (5, 6) else (width, height)

    @protected
    def metadata(self, file, *, require_video_format=False, verify_source=False):
        folder = self.folder(file)
        available = self.cached_metadata(file, require_video_format=require_video_format)
        if available is not None:
            return available
        result = {"duration": None, "width": None, "height": None, "codec": None}
        with DECODERS:
            available = self.cached_metadata(file, require_video_format=require_video_format)
            if available is not None:
                return available
            try:
                generated = self.cached_generated_document(file)
                if verify_source and generated is None:
                    self.check_poster_source(file)
                if generated is not None:
                    with cache_maintenance.pin(generated.parent):
                        result.update(graphic_details({"path": str(generated), "ext": "pdf"}, folder))
                        self.generated_document_metadata(file, result)
                        cache_maintenance.touch(generated.parent)
                elif file["ext"] in FONT_FORMATS:
                    result.update(font_details(file))
                elif file["ext"] in DESIGN_METADATA:
                    with self.design_input(file) as prepared:
                        result.update(design_details(prepared), design_schema=1)
                elif file["ext"] in GRAPHICS:
                    result.update(graphic_details(file, folder))
                elif file["ext"] in STILL_CODECS:
                    details, _ = professional_still(file["path"], file["ext"])
                    result.update(details)
                elif file["kind"] in {"video", "audio"} or file["ext"] in FFMPEG_STILLS:
                    if binary := ffmpeg():
                        process = run([binary, "-hide_banner", "-i", file["path"]], timeout=30)
                        result.update(self.video_metadata(process.stderr.decode("utf-8", errors="replace")))
                    if file["ext"] in FFMPEG_STILLS:
                        if not result["width"]:
                            raise ValueError("无法读取此图像的格式或尺寸")
                        result["duration"] = None
                elif file["kind"] == "image":
                    if file["ext"] in RAW:
                        import rawpy

                        with rawpy.imread(file["path"]) as image:
                            width, height = self.raw_dimensions(image)
                            result.update(width=width, height=height)
                    else:
                        from PIL import Image

                        with Image.open(file["path"]) as image:
                            width, height = self.image_dimensions(image)
                            result.update(width=width, height=height)
                            if file["ext"] in ANIMATED_STILLS:
                                result["animated_image"] = has_animation(image)
                if verify_source and generated is None:
                    self.check_poster_source(file)
            except (
                ImportError,
                OSError,
                ValueError,
                RuntimeError,
                subprocess.TimeoutExpired,
            ) as error:
                result["error"] = str(error)[:250]
            if result.get("error"):
                return result
            self.save_metadata(folder, result)
        return result

    def poster_path(self, file, *, grid=False, mesh_view=None, document_page=None, document_frame=None, legacy_poster=False):
        folder = self.cache_path(file, poster=True, legacy_poster=legacy_poster)
        if document_frame is not None and (file["ext"] not in ANIMATE or document_page is None or
                                          type(document_frame) is not int or not 0 <= document_frame <= 10000000):
            raise ValueError("无效的 Animate 关键帧编号")
        if document_page is not None:
            paged = file["ext"] in PAGED_GRAPHICS | INDESIGN | COREL_DRAW | ARCHIVED_ARTBOARDS | CAD_DRAWINGS | ANIMATE
            if grid or mesh_view is not None or not paged or type(document_page) is not int or document_page < 0:
                raise ValueError("无效的文档预览页码")
        if not grid and mesh_view is None and self.cached_generated_document(file) is not None:
            prefix = "illustrator-page" if file["ext"] in ILLUSTRATOR else "indesign-page"
            return folder / f"{prefix}-{document_page or 0}.jpg"
        if document_page is not None:
            if file["ext"] in ANIMATE:
                if document_frame is not None:
                    return folder / f"animate-scene-{document_page}-frame-{document_frame}.jpg"
                return folder / f"animate-scene-{document_page}.jpg"
            if file["ext"] in ARCHIVED_ARTBOARDS:
                return folder / f'{file["ext"]}-artboard-{document_page}.jpg'
            if document_page:
                if file["ext"] in ILLUSTRATOR:
                    # 兼容说明只占首页。之前已缓存的后续画板继续复用。
                    folder = self.cache_path(file, poster=True, legacy_poster=True)
                return folder / f"page-{document_page}.jpg"
        if mesh_view is not None:
            if grid or file["ext"] not in MESH_FORMATS or type(mesh_view) is not int or not 0 <= mesh_view < MESH_VIEWS:
                raise ValueError("无效的网格预览视角")
            return folder / f"mesh-{mesh_view}.jpg"
        if grid:
            folder = self.grid_cache / folder.name
        return folder / "poster.jpg"

    def poster_candidates(self, file, *, allow_legacy=False):
        folder = self.cache_path(file, poster=True)
        yield self.grid_cache / folder.name / "poster.jpg"
        yield folder / "poster.jpg"
        if "idml_references_pending" in file.keys() and file["idml_references_pending"]:
            legacy = self.cache_path(file, poster=True, legacy_poster=True)
            yield self.grid_cache / legacy.name / "poster.jpg"
            yield legacy / "poster.jpg"
        elif allow_legacy:
            extension = file["ext"]
            metadata = (self.cached_metadata(file, allow_legacy=True) or {}) if extension in ILLUSTRATOR else {}
            if extension in USD_FORMATS | {"glb", "gltf", "fbx", "xfl"} or (extension in ILLUSTRATOR and
                    metadata.get("illustrator_preview_kind") not in {"embedded", "missing"}):
                legacy = self.cache_path(file, poster=True, legacy_poster=True)
                yield self.grid_cache / legacy.name / "poster.jpg"
                yield legacy / "poster.jpg"

    def photoshop_cache_path(self, file, layer):
        if file["ext"] not in PHOTOSHOP:
            raise ValueError("此素材不是 Photoshop 工程")
        return self._layer_cache_path(file, layer, "photoshop")

    def xcf_cache_path(self, file, layer):
        if file["ext"] != "xcf":
            raise ValueError("此素材不是 GIMP XCF 工程")
        return self._layer_cache_path(file, layer, "xcf")

    def clip_cache_path(self, file, layer):
        if file["ext"] != "clip":
            raise ValueError("此素材不是 Clip Studio Paint 工程")
        return self._layer_cache_path(file, layer, "clip")

    def affinity_cache_path(self, file, layer):
        if file["ext"] not in AFFINITY:
            raise ValueError("此素材不是 Affinity 工程")
        return self._layer_cache_path(file, layer, "affinity")

    def procreate_cache_path(self, file, layer):
        if file["ext"] != "procreate":
            raise ValueError("此素材不是 Procreate 工程")
        return self._layer_cache_path(file, layer, "procreate")

    def _layer_cache_path(self, file, layer, prefix):
        folder = self.cache_path(file, poster=True)
        if layer is None:
            return folder / f"{prefix}-layers-v1.json"
        if type(layer) is not int or not 0 <= layer < 32768:
            raise ValueError("无效的图层编号")
        return folder / f"{prefix}-layer-v1-{layer}.png"

    def raster_layer_cache_path(self, file, layer):
        if file["ext"] not in LAYERED_RASTERS:
            raise ValueError("此素材不是 Krita 或 OpenRaster 工程")
        return self._layer_cache_path(file, layer, file["ext"])

    def after_effects_cache_path(self, file, composition):
        if file["ext"] not in AFTER_EFFECTS:
            raise ValueError("此素材不是 After Effects 工程")
        folder = self.cache_path(file)
        if composition is None:
            return folder / "after-effects-compositions-v1.json"
        if type(composition) is not int or not 0 <= composition < 2**32:
            raise ValueError("无效的 After Effects 合成编号")
        return folder / f"after-effects-timeline-v1-{composition}.json"

    def after_effects_preview(self, file, *, composition=None, cached_only=False, cancelled=None):
        from after_effects import inspect_project

        target = self.after_effects_cache_path(file, composition)
        key = "compositions" if composition is None else "timeline"
        return self._project_document_preview(file, target, key, inspect_project, composition, cached_only, cancelled)

    def premiere_cache_path(self, file, sequence):
        if file["ext"] != "prproj":
            raise ValueError("此素材不是 Premiere Pro 工程")
        folder = self.cache_path(file)
        if sequence is None:
            return folder / "premiere-sequences-v1.json"
        if type(sequence) is not int or not 0 <= sequence < 2**31:
            raise ValueError("无效的 Premiere Pro 序列编号")
        return folder / f"premiere-timeline-v1-{sequence}.json"

    def premiere_preview(self, file, *, sequence=None, cached_only=False, cancelled=None):
        from premiere import inspect_project

        target = self.premiere_cache_path(file, sequence)
        key = "sequences" if sequence is None else "timeline"
        return self._project_document_preview(file, target, key, inspect_project, sequence, cached_only, cancelled)

    def fcpxml_cache_path(self, file, sequence):
        if file["ext"] != "fcpxml":
            raise ValueError("此素材不是 Final Cut Pro XML 工程")
        folder = self.cache_path(file)
        if sequence is None:
            return folder / "fcpxml-sequences-v1.json"
        if type(sequence) is not int or not 0 <= sequence < 2**31:
            raise ValueError("无效的 Final Cut Pro 序列编号")
        return folder / f"fcpxml-timeline-v1-{sequence}.json"

    def fcpxml_preview(self, file, *, sequence=None, cached_only=False, cancelled=None):
        from fcpxml import inspect_project

        target = self.fcpxml_cache_path(file, sequence)
        key = "sequences" if sequence is None else "timeline"
        return self._project_document_preview(file, target, key, inspect_project, sequence, cached_only, cancelled)

    def resolve_cache_path(self, file, sequence):
        if file["ext"] != "drp":
            raise ValueError("此素材不是达芬奇 DRP 工程")
        folder = self.cache_path(file)
        if sequence is None:
            return folder / "resolve-sequences-v1.json"
        if type(sequence) is not int or not 0 <= sequence < 2**31:
            raise ValueError("无效的达芬奇时间线编号")
        return folder / f"resolve-timeline-v1-{sequence}.json"

    def resolve_preview(self, file, *, sequence=None, cached_only=False, cancelled=None):
        from resolve_projects import inspect_project

        target = self.resolve_cache_path(file, sequence)
        key = "sequences" if sequence is None else "timeline"
        return self._project_document_preview(file, target, key, inspect_project, sequence, cached_only, cancelled)

    def animate_frames_path(self, file, scene):
        if file["ext"] not in ANIMATE or type(scene) is not int or not 0 <= scene < 2**31:
            raise ValueError("无效的 Animate 场景编号")
        return self.cache_path(file) / f"animate-keyframes-v1-{scene}.json"

    def animate_frames(self, file, *, scene, cached_only=False, cancelled=None):
        from fla_previews import fla_keyframes

        target = self.animate_frames_path(file, scene)

        def inspect_project(_path, selection, checkpoint):
            with self.design_input(file, cancelled) as prepared:
                return fla_keyframes(prepared, selection, checkpoint)

        return self._project_document_preview(file, target, "frames", inspect_project, scene, cached_only, cancelled)

    def _project_document_preview(self, file, target, key, inspect_project, selection, cached_only, cancelled):
        with cache_maintenance.pin(target.parent):
            if target.is_file():
                cache_maintenance.touch(target.parent)
                return {key: json.loads(target.read_text(encoding="utf-8"))}
            if cached_only:
                return {key: None}
            self.check_poster_source(file)
            result = inspect_project(Path(file["path"]), selection, lambda: check_cancelled(cancelled))
            self.check_poster_source(file)
            check_cancelled(cancelled)
            target.parent.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=target.parent) as staging:
                output = Path(staging) / target.name
                output.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False), encoding="utf-8")
                os.replace(output, target)
            cache_maintenance.touch(target.parent)
            return {key: result}

    def photoshop_preview(self, file, *, layer=None, cached_only=False, cancelled=None):
        target = self.photoshop_cache_path(file, layer)
        return self._layer_preview(file, target, layer, cached_only, cancelled)

    def xcf_preview(self, file, *, layer=None, cached_only=False, cancelled=None):
        target = self.xcf_cache_path(file, layer)
        return self._layer_preview(file, target, layer, cached_only, cancelled)

    def clip_preview(self, file, *, layer=None, cached_only=False, cancelled=None):
        target = self.clip_cache_path(file, layer)
        return self._layer_preview(file, target, layer, cached_only, cancelled)

    def affinity_preview(self, file, *, layer=None, cached_only=False, cancelled=None):
        target = self.affinity_cache_path(file, layer)
        return self._layer_preview(file, target, layer, cached_only, cancelled)

    def procreate_preview(self, file, *, layer=None, cached_only=False, cancelled=None):
        target = self.procreate_cache_path(file, layer)
        return self._layer_preview(file, target, layer, cached_only, cancelled)

    def raster_layer_preview(self, file, *, layer=None, cached_only=False, cancelled=None):
        target = self.raster_layer_cache_path(file, layer)
        return self._layer_preview(file, target, layer, cached_only, cancelled)

    def _layer_preview(self, file, target, layer, cached_only, cancelled):
        key = "layers" if layer is None else "path"
        with cache_maintenance.pin(target.parent):
            if target.is_file():
                cache_maintenance.touch(target.parent)
                return {key: json.loads(target.read_text(encoding="utf-8")) if layer is None else str(target)}
            if cached_only:
                return {key: None}
            with PHOTOSHOP_LAYERS_LOCK:
                def checkpoint():
                    check_cancelled(cancelled)

                checkpoint()
                self.check_poster_source(file)
                path = Path(file["path"])
                generation = (path, target.parent.name)
                ext = file["ext"]
                format_key = ext
                if ext in PHOTOSHOP:
                    format_key = "photoshop"
                elif ext in AFFINITY:
                    format_key = "affinity"
                previous = self._layer_indexes.get(format_key)
                if previous is None or previous[0] != generation:
                    if format_key == "xcf":
                        from xcf_previews import XcfDocument

                        document = XcfDocument(path, checkpoint)
                    elif format_key == "clip":
                        from clip_previews import ClipLayerIndex

                        document = ClipLayerIndex(path, checkpoint)
                    elif format_key == "affinity":
                        from affinity_previews import AffinityLayerIndex

                        document = AffinityLayerIndex(path, checkpoint)
                    elif format_key == "procreate":
                        from procreate_previews import ProcreateLayerIndex

                        document = ProcreateLayerIndex(path, checkpoint)
                    elif format_key in LAYERED_RASTERS:
                        from raster_layers import RasterLayerIndex

                        document = RasterLayerIndex(path, checkpoint)
                    else:
                        from photoshop_layers import PhotoshopLayerIndex

                        size = file["size"] if "size" in file.keys() else path.stat().st_size
                        document = PhotoshopLayerIndex(path, size, checkpoint)
                    self._layer_indexes[format_key] = generation, document
                else:
                    document = previous[1]
                target.parent.mkdir(exist_ok=True)
                with tempfile.TemporaryDirectory(dir=target.parent) as staging:
                    output = Path(staging) / target.name
                    if layer is None:
                        result = document.catalogue()
                        output.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
                    else:
                        document.render(layer, output, checkpoint)
                        result = str(target)
                    self.check_poster_source(file)
                    checkpoint()
                    os.replace(output, target)
                cache_maintenance.touch(target.parent)
                return {key: result}

    def animation_path(self, file):
        if file["kind"] != "image" or file["ext"] not in ANIMATED_STILLS:
            raise ValueError("此素材不是可播放的动图")
        legacy = self.cache_path(file, poster=True)
        if file["ext"] == "gif":
            return legacy / "animation-v1.gif"
        # 单独的缓存桶使所有帧都被计入现有的磁盘配额。
        key = hashlib.sha256((legacy.name + ":rgba-frames-v2").encode()).hexdigest()
        return self.cache / key / "animation.json"

    @staticmethod
    def animation_result(target):
        if target.suffix == ".gif":
            return {"path": str(target)}
        timing = json.loads(target.read_text(encoding="utf-8"))
        return {"path": str(target), "plays": timing["plays"], "frames": [
            {"path": str(target.parent / f"frame-{index}.png"), "duration_ms": duration}
            for index, duration in enumerate(timing["durations_ms"])
        ]}

    def animated_preview(self, file, cancelled=None):
        target = self.animation_path(file)
        with cache_maintenance.pin(target.parent):
            if target.is_file():
                cache_maintenance.touch(target.parent)
                return target
            with DECODERS:
                if target.is_file():
                    return target
                check_cancelled(cancelled)
                self.check_poster_source(file)
                with tempfile.TemporaryDirectory(prefix="animation-", dir=self.cache) as temporary:
                    stage = Path(temporary)
                    output = stage / target.name
                    if file["ext"] == "jxl":
                        process = run([str(jpegxl_animation_tool()), file["path"], str(output)], timeout=60, cancelled=cancelled)
                        if process.returncode or not output.is_file():
                            raise ValueError(process.stderr.decode("utf-8", errors="replace").strip()[-300:] or "无法读取 JPEG XL 动画")
                    else:
                        write_animation(Path(file["path"]), output, lambda: check_cancelled(cancelled))
                    self.check_poster_source(file)
                    check_cancelled(cancelled)
                    if target.suffix == ".gif":
                        target.parent.mkdir(exist_ok=True)
                        os.replace(output, target)
                    else:
                        try:
                            # 跨进程读取者只会看到完整的帧目录。
                            stage.rename(target.parent)
                        except OSError:
                            if not target.is_file():
                                raise
                cache_maintenance.touch(target.parent)
                return target

    def poster(self, file, *, grid=False, mesh_view=None, document_page=None, document_frame=None, cancelled=None,
               local_document_only=False):
        check_cancelled(cancelled)
        target = self.poster_path(file, grid=grid, mesh_view=mesh_view, document_page=document_page, document_frame=document_frame)
        with cache_maintenance.pin(target.parent):
            target.parent.mkdir(parents=True, exist_ok=True)
            cache_maintenance.touch(target.parent)
            return self._write_poster(file, target, grid, cancelled, mesh_view, document_page, local_document_only,
                                      document_frame=document_frame)

    def mesh_frame_path(self, file, clip, offset_ms, view):
        return self.cache_path(file, poster=True) / f"{file['ext']}-frame-v1-{clip}-{offset_ms}-{view}.jpg"

    def mesh_frame(self, file, clip, offset_ms, view, cancelled=None):
        target = self.mesh_frame_path(file, clip, offset_ms, view)

        def checkpoint():
            check_cancelled(cancelled)

        with cache_maintenance.pin(target.parent):
            if not target.is_file():
                with self._mesh_animation_lock:
                    checkpoint()
                    if not target.is_file():
                        self.check_poster_source(file)
                        if self._mesh_animation is None or self._mesh_animation[0] != target.parent:
                            self._mesh_animation = None
                            if file["ext"] == "fbx":
                                scene = FbxAnimation(file["path"], file.get("fbx_root"), file.get("fbx_versions"), checkpoint)
                            elif file["ext"] in USD_FORMATS:
                                revision = self.cache_path(file)
                                with self._usd_scene_lock:
                                    cached = self._usd_scene
                                    scene = cached[1] if cached is not None and cached[0] == revision else None
                                if scene is None:
                                    scene = self._open_usd_scene(file, checkpoint)
                            else:
                                scene = read_gltf_animation(file["path"], file["ext"], cancelled=checkpoint,
                                                            **mesh_preview_resources(file))
                            self._mesh_animation = (target.parent, scene)
                        scene = self._mesh_animation[1]
                        target.parent.mkdir(exist_ok=True)
                        with tempfile.TemporaryDirectory(dir=target.parent) as staging:
                            image_file = Path(staging) / target.name
                            with mesh_frame_image(scene, clip, offset_ms, view, checkpoint) as image:
                                image.save(image_file, "JPEG", quality=86)
                            self.check_poster_source(file)
                            checkpoint()
                            os.replace(image_file, target)
            cache_maintenance.touch(target.parent)
        return target

    @staticmethod
    def check_poster_source(file, observed=None):
        if "source_identity" in file.keys() and file["source_identity"]:
            identity = source_identity(observed) if observed is not None else None
            if identity is None:
                observed = Path(file["path"]).lstat()
                identity = source_identity(observed)
            if identity != file["source_identity"] or (
                observed.st_size != file["size"] or observed.st_mtime != file["modified"]
            ):
                raise ValueError("原素材已变化，请刷新目录后重试")

    def procreate_timelapse_path(self, file):
        identity = file["source_identity"] if "source_identity" in file.keys() else ""
        revision = f"{self.cache_path(file).name}:{identity}:procreate-timelapse-v1"
        return self.cache / hashlib.sha256(revision.encode()).hexdigest() / "timelapse.mp4"

    def _prepare_procreate_timelapse(self, file, target, cancelled):
        from procreate_previews import extract_timelapse

        check_cancelled(cancelled)
        self.check_poster_source(file)
        with tempfile.TemporaryDirectory(prefix="timelapse-", dir=self.cache) as temporary:
            stage = Path(temporary)
            clips = extract_timelapse(file["path"], stage, lambda: check_cancelled(cancelled))
            if not clips:
                return False
            output = stage / clips[0]
            if len(clips) > 1:
                if not (binary := ffmpeg()):
                    raise ValueError("需要 FFmpeg 才能拼接绘制过程")
                manifest = stage / "segments.txt"
                manifest.write_text("".join(f"file '{clip}'\n" for clip in clips), encoding="utf-8")
                output = stage / "joined.mp4"
                result = run([binary, "-nostdin", "-hide_banner", "-loglevel", "error",
                              "-f", "concat", "-safe", "1", "-i", str(manifest), "-map", "0:v:0",
                              "-c:v", "copy", "-movflags", "+faststart", str(output)],
                             timeout=60, cancelled=cancelled)
                if result.returncode or not output.is_file():
                    raise DesignPreviewUnavailable("无法拼接 Procreate 绘制过程")
            self.check_poster_source(file)
            check_cancelled(cancelled)
            if not target.is_file():
                target.parent.mkdir(exist_ok=True)
                try:
                    os.replace(output, target)
                except PermissionError:
                    if not target.is_file():
                        raise
        return True

    def project_video(self, file, *, readable=True, cancelled=None, allow_timelapse=True):
        sidecar = file["project_preview_video"] if "project_preview_video" in file.keys() else None
        if readable and sidecar:
            preview = sidecar
            self.check_poster_source(preview)
        elif file["ext"] == "procreate" and allow_timelapse:
            target = self.procreate_timelapse_path(file)
            with cache_maintenance.pin(target.parent):
                if not target.is_file() and (
                    not readable or not self._prepare_procreate_timelapse(file, target, cancelled)
                ):
                    return None
                cache_maintenance.touch(target.parent)
                status = target.stat()
            preview = {"path": str(target), "size": status.st_size, "modified": status.st_mtime,
                       "source_identity": source_identity(status)}
        elif file["ext"] == "mogrt":
            target = self.cache_path(file) / "design-preview.mp4"
            with cache_maintenance.pin(target.parent):
                if not target.is_file():
                    if not readable:
                        return None
                    self.check_poster_source(file)
                    with ZipFile(file["path"]) as archive:
                        member = mogrt_motion_member(archive)
                        if member is None:
                            return None
                        target.parent.mkdir(exist_ok=True)
                        temporary = None
                        try:
                            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
                                temporary = Path(output.name)
                                with archive.open(member) as source:
                                    while chunk := source.read(1024**2):
                                        check_cancelled(cancelled)
                                        output.write(chunk)
                            self.check_poster_source(file)
                            if not target.is_file():
                                try:
                                    os.replace(temporary, target)
                                except PermissionError:
                                    if not target.is_file():
                                        raise
                        finally:
                            if temporary:
                                temporary.unlink(missing_ok=True)
                cache_maintenance.touch(target.parent)
                status = target.stat()
            preview = {"path": str(target), "size": status.st_size, "modified": status.st_mtime,
                       "source_identity": source_identity(status)}
        else:
            return None
        return {**file, **preview, "kind": "video", "ext": Path(preview["path"]).suffix.lower()[1:],
                "preview_identity": preview["path"]}

    def video_poster(self, binary, source, temporary, grid, cancelled, *, still_extent=None):
        extent = still_extent or 512
        extension = Path(source).suffix.lower()[1:]
        scale = (f"scale='min({extent},iw)':'min({extent},ih)':force_original_aspect_ratio=decrease"
                 if grid or still_extent else "scale='min(960,iw)':-2")
        scale = video_preview_scale(binary, scale)
        decode = ()
        if extension == "r3d":
            # 旧版 REDCODE 的 JPEG 2000 可以在小分辨率直接解码，减少首帧和网格的 CPU 开销。
            decode = R3D_REDUCED_DECODE if (grid or still_extent) and extent <= 512 else ("-lowres", "1")

        def grab_frame(seek, decode):
            arguments = [
                binary,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "info",
                "-y",
                *STILL_FRAME_INPUT_OPTIONS,
                *decode,
                *seek,
                "-i",
                str(source),
                "-frames:v",
                "1",
                "-vf",
                scale,
                "-pix_fmt",
                "yuvj420p",
                "-threads",
                "1",
                "-q:v",
                "3",
                str(temporary),
            ]
            return run(arguments, timeout=60, cancelled=cancelled)

        # 先快速定位；某些短 TS/MTS 跳转后没有可解码的关键帧。
        # 摄影机原片的片段可能不足 0.1 秒，或者没有可用的跳转索引。
        seek = [] if still_extent or extension in ELEMENTARY_VIDEOS | CAMERA_RAW_VIDEOS else ["-ss", "0.1"]
        process = grab_frame(seek, decode)
        if seek and not process.returncode and not temporary.is_file():
            process = grab_frame([], decode)
        if decode and (process.returncode or not temporary.is_file()):
            # 有些 JPEG 2000 的分解层数不足，或带有降采样解码器不接受的画幅偏移。
            temporary.unlink(missing_ok=True)
            process = grab_frame([], ())
        if process.returncode:
            raise ValueError(process.stderr.decode(errors="replace")[-500:])
        return self.video_metadata(process.stderr.decode("utf-8", errors="replace"))

    def _write_poster(self, file, target, grid, cancelled, mesh_view=None, document_page=None,
                      local_document_only=False, *, document_frame=None):
        if target.is_file():
            return target
        with DECODERS:
            check_cancelled(cancelled)
            if target.is_file():
                return target
            folder = target.parent
            temporary = folder / f"{os.getpid()}-{threading.current_thread().name}.jpg"
            extent, quality = (512, 76) if grid else (1600, 88)
            metadata = None
            try:
                generated_page = target.name.startswith(("illustrator-page-", "indesign-page-"))
                generated = self.cached_generated_document(file) if generated_page else None
                if (generated_page or local_document_only) and generated is None:
                    raise DesignPreviewUnavailable("本机尚无可读取的已生成预览")
                full = self.poster_path(file) if grid else None
                local_copy = full is not None and full.is_file()
                design = file["kind"] == "project" or (file["ext"] in PHOTOSHOP or file["ext"] in ARCHIVED_DESIGNS or file["ext"] in COREL_DRAW)
                pillow_image = (file["kind"] == "image" and not design
                                and file["ext"] not in STILL_CODECS
                                and file["ext"] not in RAW | GRAPHICS | FONT_FORMATS | FFMPEG_STILLS)
                if not local_copy and not pillow_image and generated is None:
                    self.check_poster_source(file)
                if local_copy:
                    from PIL import Image

                    with Image.open(full) as source:
                        source.thumbnail((extent, extent), reducing_gap=2)
                        source.convert("RGB").save(temporary, "JPEG", quality=quality)
                elif file["ext"] in FONT_FORMATS:
                    render_font(file, temporary)
                elif generated or file["ext"] in GRAPHICS:
                    graphic = {"path": str(generated), "ext": "pdf"} if generated else file
                    metadata = render_graphic(graphic, temporary, page_index=document_page or 0,
                                              extent=extent, quality=quality if grid else 90,
                                              cancelled=lambda: check_cancelled(cancelled))
                    if generated and metadata is not None:
                        self.generated_document_metadata(file, metadata)
                elif mesh_view is not None:
                    if file["ext"] in USD_FORMATS:
                        file = self._usd_preview_input(file, cancelled)
                    image, details = mesh_image(file["path"], file["ext"], extent, mesh_view,
                                                cancelled=lambda: check_cancelled(cancelled),
                                                **mesh_preview_resources(file))
                    with image:
                        image.save(temporary, "JPEG", quality=quality)
                    metadata = {**details, "design_schema": 1}
                elif design:
                    cover = not document_page and (file["ext"] not in ANIMATE or document_page is None)
                    sidecar = file["project_preview_png"] if cover and "project_preview_png" in file.keys() else None
                    if sidecar:
                        self.check_poster_source(sidecar)
                    try:
                        if not grid and not sidecar and file["ext"] in USD_FORMATS:
                            file = self._usd_preview_input(file, cancelled)
                        with self.design_input(file, cancelled) as prepared:
                            metadata = render_design(prepared, temporary, extent, quality, page_index=document_page,
                                                     frame_index=document_frame,
                                                     prefer_thumbnail=grid, cancelled=lambda: check_cancelled(cancelled))
                    except DesignPreviewUnavailable:
                        if document_page is not None and file["ext"] in ANIMATE:
                            raise
                        preview = self.project_video(file, cancelled=cancelled, allow_timelapse=False)
                        if preview is None or not (binary := ffmpeg()):
                            raise
                        self.video_poster(binary, preview["path"], temporary, grid, cancelled)
                        self.check_poster_source(preview)
                    if sidecar:
                        self.check_poster_source(sidecar)
                elif file["ext"] in STILL_CODECS:
                    metadata, image = professional_still(file["path"], file["ext"], extent=extent,
                                                         cancelled=lambda: check_cancelled(cancelled))
                    with image:
                        image.save(temporary, "JPEG", quality=quality)
                elif file["ext"] in FFMPEG_STILLS:
                    if not (binary := ffmpeg()):
                        raise ValueError("此图像格式需要本机 FFmpeg 解码器")
                    metadata = self.video_poster(binary, file["path"], temporary, grid, cancelled, still_extent=extent)
                    metadata["duration"] = None
                elif file["kind"] == "image":
                    from PIL import Image, ImageOps

                    animation = {}
                    if file["ext"] in RAW:
                        import rawpy

                        with rawpy.imread(file["path"]) as raw:
                            width, height = self.raw_dimensions(raw)
                            try:
                                thumb = raw.extract_thumb()
                                if thumb.format == rawpy.ThumbFormat.JPEG:
                                    image = Image.open(io.BytesIO(thumb.data))
                                else:
                                    image = Image.fromarray(thumb.data)
                            except (
                                rawpy.LibRawNoThumbnailError,
                                rawpy.LibRawUnsupportedThumbnailError,
                            ):
                                image = Image.fromarray(
                                    raw.postprocess(
                                        half_size=True, use_camera_wb=True, output_bps=8
                                    )
                                )
                            image = ImageOps.exif_transpose(image).convert("RGB")
                            image.thumbnail((extent, extent))
                            image.save(temporary, "JPEG", quality=quality)
                    else:
                        # 读到的是已核对的文件版本。滚到另一屏时，旧图片在下次读取前即可退出。
                        with PreviewImageReader(file["path"], cancelled) as stream:
                            if "source_identity" in file.keys() and file["source_identity"]:
                                self.check_poster_source(file, os.fstat(stream.fileno()))
                            with Image.open(stream) as source:
                                width, height = self.image_dimensions(source)
                                if file["ext"] in ANIMATED_STILLS:
                                    animation["animated_image"] = has_animation(source)
                                if source.format == "JPEG" and source.mode in {"RGB", "L"}:
                                    # 让 JPEG 解码器直接缩小，留够最终缩放所需像素。
                                    longest = max(source.size)
                                    if longest > extent:
                                        target_size = tuple((side * extent + longest - 1) // longest for side in source.size)
                                        source.draft(source.mode, target_size)
                                ImageOps.exif_transpose(source, in_place=True)
                                check_cancelled(cancelled)
                                # 调色板和二值图转为 RGB 后才能平滑缩放。
                                image = source.convert("RGB") if source.mode in {"1", "P"} else source
                                image.thumbnail((extent, extent), reducing_gap=2)
                                if image.mode != "RGB":
                                    image = image.convert("RGB")
                                image.save(temporary, "JPEG", quality=quality)
                    metadata = {"width": width, "height": height, "duration": None, "codec": None, **animation}
                elif file["kind"] == "video" and (binary := ffmpeg()):
                    metadata = self.video_poster(binary, file["path"], temporary, grid, cancelled)
                else:
                    raise ValueError("此格式暂无可用的预览解码器")
                if not temporary.is_file() or not temporary.stat().st_size:
                    raise ValueError("未能生成预览图")
                if grid and file["ext"] in FONT_FORMATS:
                    from PIL import Image

                    with Image.open(temporary) as source:
                        source.thumbnail((extent, extent), reducing_gap=2)
                        resized = source.convert("RGB")
                    resized.save(temporary, "JPEG", quality=quality)
                if not local_copy and generated is None:
                    self.check_poster_source(file)
                check_cancelled(cancelled)
                os.replace(temporary, target)
                if metadata and file["ext"] != "fbx" and (metadata.get("width") or "mesh_triangles" in metadata or "page_count" in metadata
                                 or "illustrator_preview_kind" in metadata) and self.cached_metadata(file) is None:
                    with suppress(OSError):
                        self.save_metadata(self.folder(file), metadata)
            finally:
                temporary.unlink(missing_ok=True)
        return target

    @protected
    def frame(self, file, position, cancelled=None):
        binary = ffmpeg()
        if not binary:
            raise ValueError("没有可用的视频解码器")
        position = max(0, min(80, int(position)))
        folder = self.folder(file)
        target = folder / f"frame-{position}.jpg"
        if target.is_file():
            return target
        if cancelled and cancelled():
            raise ValueError("预览已取消")
        information = self.metadata(file)
        seconds = max(0, (information.get("duration") or 0) - 0.06) * position / 80
        decode = ("-lowres", "1") if file["ext"] == "r3d" else ()
        scale = video_preview_scale(binary, "scale='min(960,iw)':-2")
        with DECODERS:
            if target.is_file():
                return target
            if cancelled and cancelled():
                raise ValueError("预览已取消")
            temporary = folder / (threading.current_thread().name + ".frame.jpg")
            try:
                process = run(
                    [
                        binary,
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        *STILL_FRAME_INPUT_OPTIONS,
                        *decode,
                        *(["-ss", str(seconds)] if seconds else []),
                        "-i",
                        file["path"],
                        "-frames:v",
                        "1",
                        "-vf",
                        scale,
                        "-pix_fmt",
                        "yuvj420p",
                        "-threads",
                        "1",
                        "-q:v",
                        "3",
                        str(temporary),
                    ],
                    timeout=45,
                    cancelled=cancelled,
                )
                if process.returncode or not temporary.is_file():
                    process = run(
                        [
                            binary,
                            "-nostdin",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-y",
                            *STILL_FRAME_INPUT_OPTIONS,
                            "-i",
                            file["path"],
                            "-ss",
                            str(seconds),
                            "-frames:v",
                            "1",
                            "-vf",
                            scale,
                            "-pix_fmt",
                            "yuvj420p",
                            "-threads",
                            "1",
                            "-q:v",
                            "3",
                            str(temporary),
                        ],
                        timeout=45,
                        cancelled=cancelled,
                    )
                if process.returncode or not temporary.is_file():
                    raise ValueError("未能读取该视频画面")
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        return target

    @protected
    def proxy(self, file, cancelled=None):
        binary = ffmpeg()
        if not binary:
            raise ValueError("当前运行环境没有 FFmpeg，无法生成兼容预览")
        folder = self.folder(file)
        target = folder / "compatible.mp4"
        scale = video_preview_scale(binary, "scale='min(1280,iw)':-2")
        if file["ext"] == "cine":
            scale = f"{CINE_PREVIEW_RATE},{scale}"
        if target.is_file():
            return target
        with PROXY_DECODER:
            if target.is_file():
                return target
            temporary = folder / (threading.current_thread().name + ".mp4")
            try:
                process = run(
                    [
                        binary,
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-i",
                        file["path"],
                        "-map",
                        "0:v:0",
                        "-map",
                        "0:a:0?",
                        "-vf",
                        scale,
                        *video_encoder_args(),
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-ac",
                        "2",
                        "-b:a",
                        "128k",
                        "-movflags",
                        "+faststart",
                        "-threads",
                        "2",
                        str(temporary),
                    ],
                    timeout=600,
                    cancelled=cancelled,
                )
                if process.returncode:
                    raise ValueError(
                        "兼容预览生成失败："
                        + process.stderr.decode(errors="replace")[-400:]
                    )
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        return target

    @protected
    def audio_proxy(self, file, cancelled=None):
        folder = self.folder(file)
        target = folder / "compatible.wav"
        if target.is_file():
            return target
        binary = ffmpeg()
        if not binary:
            raise ValueError("当前运行环境没有 FFmpeg，无法生成兼容音频")
        with PROXY_DECODER:
            if target.is_file():
                return target
            temporary = folder / (threading.current_thread().name + ".wav")
            try:
                result = run(
                    [
                        binary,
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-i",
                        file["path"],
                        "-map",
                        "0:a:0",
                        "-vn",
                        "-c:a",
                        "pcm_s16le",
                        "-ar",
                        "48000",
                        "-ac",
                        "2",
                        str(temporary),
                    ],
                    timeout=600,
                    cancelled=cancelled,
                )
                if result.returncode or not temporary.is_file():
                    raise ValueError("无法生成可播放的兼容音频")
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        return target
