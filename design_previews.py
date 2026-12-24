"""设计稿的合成图、文件内预览和只读工程详情。"""

import base64
from contextlib import suppress
from functools import lru_cache
import gzip
import io
from pathlib import Path
import struct
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from blend_previews import blend_preview_image, read_blend_preview
from cad_previews import CAD_DRAWINGS
from gltf_resources import bind_linked_previews
from idml_links import bind_idml_previews
from mesh_previews import MESH_FORMATS, mesh_details, mesh_image, mesh_preview_resources
from xfl_assets import bind_xfl_assets


PHOTOSHOP = frozenset({"psd", "psb", "pdd", "psdt"})
ILLUSTRATOR = frozenset({"ai", "ait"})
AFFINITY = frozenset({"af", "afdesign", "afphoto", "afpub"})
LAYERED_RASTERS = frozenset({"kra", "ora"})
ARCHIVED_ARTBOARDS = frozenset({"sketch", "xd", "fig"})
INDESIGN_BINARY = frozenset({"indd", "indt"})
INDESIGN = INDESIGN_BINARY | {"idml"}
COREL_DRAW = frozenset({"cdr", "cdt"})
GENERATED_DOCUMENTS = INDESIGN | ILLUSTRATOR
AFTER_EFFECTS = frozenset({"aep", "aepx", "aet"})
ANIMATE = frozenset({"fla", "xfl"})
EDITING_PROJECTS = AFTER_EFFECTS | {"prproj", "fcpxml", "drp"}
MOTION_PROJECTS = EDITING_PROJECTS | ANIMATE | {"c4d"}
MOTION_COMPANIONS = ("mp4", "mov", "m4v", "mkv", "webm", "mxf", "avi", "mpg", "mpeg")
ARCHIVED_DESIGNS = {
    "kra": ("mergedimage.png", "preview.png"),
    "ora": ("mergedimage.png", "Thumbnails/thumbnail.png"),
    "sketch": ("previews/preview.png", "previews/preview.jpg"),
    "mogrt": ("thumb.png",),
    "xd": ("preview.png", "thumbnail.png"),
    "fig": ("thumbnail.png",),
}
LOCAL_PROJECT_PREVIEWS = ARCHIVED_DESIGNS.keys() | AFFINITY | ANIMATE | {"blend", "c4d", "clip", "drp", "procreate", "xcf"} | MESH_FORMATS | CAD_DRAWINGS | COREL_DRAW | INDESIGN
DESIGN_METADATA = PHOTOSHOP | EDITING_PROJECTS | LOCAL_PROJECT_PREVIEWS | INDESIGN
PREVIEW_BYTES = 32 * 1024**2
MOTION_BYTES = 128 * 1024**2
PSD_COMPOSITE_BYTES = 128 * 1024**2
PSD_COMPOSITE_PIXELS = 24_000_000


class DesignPreviewUnavailable(ValueError):
    """工程未保存可供素材中心读取的预览画面。"""


def project_companion_filter(alias):
    """用同一套后缀规则筛选预热和文件夹封面候选。"""
    def candidates(extensions):
        return ", ".join(f"{alias}.path || '.preview.{suffix}'"
                         for ext in extensions for suffix in (ext, ext.upper()))

    motion_projects = ", ".join(f"'{extension}'" for extension in sorted(MOTION_PROJECTS))
    return (f"({alias}.kind='project' AND EXISTS (SELECT 1 FROM files AS preview "
            f"WHERE preview.missing=0 AND (preview.path IN ({candidates(('png', 'mp4'))}) "
            f"OR ({alias}.ext IN ({motion_projects}) AND preview.path IN ({candidates(MOTION_COMPANIONS[1:])})))))")


def bind_project_previews(connection, rows, *, for_render=False):
    """在当前索引快照查找工程相邻预览，滚动时无需探测原目录。"""
    candidates = {}
    parents = []
    for row in rows:
        if row["kind"] != "project" or row["ext"] in ARCHIVED_DESIGNS:
            continue
        parents.append(row)
        row["project_preview_png"] = row["project_preview_video"] = None
        motion = MOTION_COMPANIONS if row["ext"] in MOTION_PROJECTS else ("mp4",)
        for extension in ("png", *motion):
            field = "project_preview_png" if extension == "png" else "project_preview_video"
            for suffix in (extension, extension.upper()):
                path = f'{row["path"]}.preview.{suffix}'
                candidates.setdefault(path, []).append((row, field))
        if row["ext"] == "xfl":
            row["xfl_document"] = None
            path = str(Path(row["path"]).with_name("DOMDocument.xml"))
            candidates.setdefault(path, []).append((row, "xfl_document"))
    paths = tuple(candidates)
    matches = {}
    for start in range(0, len(paths), 400):
        batch = paths[start:start + 400]
        slots = ",".join("?" for _ in batch)
        for preview in connection.execute(
            f"SELECT path,size,modified,source_identity FROM files WHERE missing=0 AND path IN ({slots})", batch
        ):
            matches[preview["path"]] = dict(preview)
    # 按约定的顺序挑选容器，不能让不同 SQL 批次的返回顺序影响结果。
    for path, bindings in candidates.items():
        if preview := matches.get(path):
            for parent, field in bindings:
                if parent[field] is None:
                    parent[field] = preview
    bind_linked_previews(connection, parents)
    bind_idml_previews(connection, parents, for_render=for_render)
    bind_xfl_assets(connection, parents, for_render=for_render)
    for row in parents:
        row["project_preview_revision"] = project_preview_revision(row)


def project_preview_revision(file, *, include_fbx=True, include_idml=True, include_xfl_assets=True):
    fields = []
    for key in ("project_preview_png", "project_preview_video"):
        if key in file.keys() and (sidecar := file[key]):
            extension = sidecar["path"].rsplit(".", 1)[-1].lower()
            fields.append(f'{extension}:{sidecar["source_identity"]}:{sidecar["modified"]!r}:{sidecar["size"]}')
    if "gltf_revision" in file.keys():
        fields.append("resources:" + file["gltf_revision"])
    if "usd_revision" in file.keys():
        fields.append("usd-layers:" + file["usd_revision"])
    if include_fbx and "fbx_revision" in file.keys():
        fields.append("fbx-textures:" + file["fbx_revision"])
    if include_idml and "idml_revision" in file.keys():
        fields.append("idml-links:" + file["idml_revision"])
    if "xfl_document" in file.keys() and (document := file["xfl_document"]):
        fields.append(f'xfl:{document["source_identity"]}:{document["modified"]!r}:{document["size"]}')
    if include_xfl_assets and "xfl_assets_revision" in file.keys():
        fields.append("xfl-assets:" + file["xfl_assets_revision"])
    return "|".join(fields)


def mogrt_motion_member(archive):
    with suppress(KeyError):
        member = archive.getinfo("thumb.mp4")
        if 0 < member.file_size <= MOTION_BYTES and not member.flag_bits & 1:
            return member
    return None


def ps_header(source):
    body = source.read(26)
    if len(body) != 26:
        raise ValueError("Photoshop 文件头不完整")
    magic, version, channels, height, width, depth, mode = struct.unpack(">4sH6xHIIHH", body)
    if magic != b"8BPS" or version not in (1, 2) or not 1 <= channels <= 56 or min(width, height) < 1:
        raise ValueError("无效的 Photoshop 文档")
    return {
        "width": width, "height": height, "bit_depth": depth, "channels": channels,
        "design_format": "PSD" if version == 1 else "PSB",
        "color_mode": {0: "位图", 1: "灰度", 2: "索引色", 3: "RGB", 4: "CMYK", 9: "Lab"}.get(mode),
    }


def ps_thumbnail(source, total_size):
    """跳过图层和合成像素，从资源区提取 Photoshop 存放的缩略图。"""
    from PIL import Image

    def uint32():
        data = source.read(4)
        if len(data) != 4:
            raise ValueError("Photoshop 资源区不完整")
        return int.from_bytes(data, "big")

    color_size = uint32()
    source.seek(color_size, 1)
    resources_size = uint32()
    end = source.tell() + resources_size
    if end > total_size:
        raise ValueError("Photoshop 资源长度无效")
    for _ in range(4_096):
        if source.tell() + 12 > end:
            break
        prefix = source.read(7)
        if len(prefix) != 7 or prefix[:4] != b"8BIM":
            break
        name_length = prefix[-1]
        source.seek(name_length + (name_length + 1) % 2, 1)
        size = uint32()
        next_resource = source.tell() + size + size % 2
        if next_resource > end:
            break
        resource = int.from_bytes(prefix[4:6], "big")
        if resource in (1033, 1036) and 28 < size <= PREVIEW_BYTES:
            header = source.read(28)
            if len(header) == 28:
                fmt, width, height, stride, _, _, depth, planes = struct.unpack(">IIIIIIHH", header)
                if 0 < width * height <= 4_000_000 and min(width, height) > 0 and depth == 24 and planes == 1:
                    with suppress(OSError, ValueError):
                        order = "BGR" if resource == 1033 else "RGB"
                        if fmt == 1:
                            with Image.open(io.BytesIO(source.read(size - 28)), formats=["JPEG"]) as decoded:
                                if decoded.size == (width, height):
                                    image = decoded.convert("RGB")
                                    if order == "BGR":
                                        with image:
                                            return Image.merge("RGB", image.split()[::-1])
                                    return image
                        elif fmt == 0 and 3 * width <= stride and stride * height <= size - 28:
                            return Image.frombytes("RGB", (width, height), source.read(stride * height), "raw", order, stride, 1)
        source.seek(next_resource)
    return None


def ps_preview(path, extent, cancelled=None):
    from photoshop_layers import read_saved_composite

    size = path.stat().st_size
    with path.open("rb") as source:
        details = ps_header(source)
        if extent <= 512:
            # 资源区损坏时仍可尝试读取兼容性合成图。
            with suppress(OSError, ValueError):
                thumbnail = ps_thumbnail(source, size)
                if thumbnail is not None:
                    return thumbnail
    pixels = details["width"] * details["height"]

    def checkpoint():
        if cancelled is not None:
            cancelled()

    error = None
    try:
        image = read_saved_composite(path, size, checkpoint, extent=extent)
        if image is not None:
            return image
    except (EOFError, IndexError, NotImplementedError, OSError, ValueError, struct.error, ZlibError) as failure:
        checkpoint()
        error = failure
    if pixels <= PSD_COMPOSITE_PIXELS and size <= PSD_COMPOSITE_BYTES:
        from psd_tools import PSDImage

        try:
            image = PSDImage.open(path, max_alloc_bytes=256 * 1024**2).composite()
            if image is not None:
                return image
        except (EOFError, ImportError, IndexError, NotImplementedError, OSError, ValueError, struct.error, ZlibError) as failure:
            error = failure
    if extent > 512:
        checkpoint()
        with suppress(OSError, ValueError), path.open("rb") as source:
            ps_header(source)
            thumbnail = ps_thumbnail(source, size)
            if thumbnail is not None:
                return thumbnail
    raise DesignPreviewUnavailable("合成预览不可用，请在 Photoshop 中保存兼容性合成图或缩略图") from error


def archived_preview(path, extension, *, prefer_thumbnail=False):
    from PIL import Image

    names = ARCHIVED_DESIGNS[extension]
    if prefer_thumbnail and extension in LAYERED_RASTERS:
        names = names[::-1]
    try:
        with ZipFile(path) as source:
            for name in names:
                with suppress(KeyError):
                    info = source.getinfo(name)
                    if 0 < info.file_size <= PREVIEW_BYTES and not info.flag_bits & 1:
                        return Image.open(io.BytesIO(source.read(info)), formats=["PNG", "JPEG"])
    except BadZipFile as error:
        raise ValueError("设计稿文件结构无效") from error
    raise DesignPreviewUnavailable("设计稿内暂无合成预览")


@lru_cache(maxsize=2)
def _indesign_saved_pages(path, source_revision):
    """只读活动文档的 XMP。小型缓存供缩略图、详情和翻页复用。"""
    page_size = 4096
    master_id = bytes.fromhex("0606edf5d81d46e5bd31efe7fe74b71d")
    header_id = bytes.fromhex("de39397951884b6c8e63eef8aee0dd38")
    footer_id = bytes.fromhex("fdcedb70f7864b4fa4d3c728b3417106")
    with path.open("rb") as stream:
        masters = [stream.read(page_size), stream.read(page_size)]
        if any(len(page) != page_size or not page.startswith(master_id) for page in masters):
            raise DesignPreviewUnavailable("无法识别此 InDesign 文档的预览结构")
        master = max(masters, key=lambda page: int.from_bytes(page[264:272], "little"))
        offset = int.from_bytes(master[280:284], "little") * page_size
        end = stream.seek(0, 2)
        if end != source_revision[0]:
            raise OSError("InDesign 文档大小已变化，请重新打开预览")
        if offset < 2 * page_size:
            raise DesignPreviewUnavailable("InDesign 文档的预览偏移无效")
        for _ in range(256):
            if offset + 64 > end:
                break
            stream.seek(offset)
            header = stream.read(32)
            if not header.startswith(header_id):
                break
            size = int.from_bytes(header[24:28], "little")
            offset += size + 64
            if offset > end:
                break
            if not 32 <= size <= PREVIEW_BYTES:
                continue
            prefix = stream.read(20)
            if not prefix[4:].startswith(b"<?xpacket begin=") or not any(
                int.from_bytes(prefix[:4], order) == size - 4 for order in ("little", "big")
            ):
                continue
            packet = prefix[4:] + stream.read(size - len(prefix))
            footer = stream.read(32)
            if not footer.startswith(footer_id) or footer[16:28] != header[16:28]:
                break
            try:
                document = parse_project_xml(packet)
            except ValueError:
                break
            return indesign_page_entries(document)
    return ()


def indesign_page_entries(document):
    namespaces = {
        "xmp": "http://ns.adobe.com/xap/1.0/",
        "page": "http://ns.adobe.com/xap/1.0/t/pg/",
        "image": "http://ns.adobe.com/xap/1.0/g/img/",
        "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    }
    pages = document.findall(".//xmp:PageInfo/rdf:Seq/rdf:li", namespaces)
    if pages:
        indexed = {}
        for index, item in enumerate(pages, 1):
            number = item.findtext("page:PageNumber", namespaces=namespaces) or str(index)
            payload = item.findtext("image:image", namespaces=namespaces)
            if payload and len(payload) <= 8 * 1024**2 and number.isascii() and number.isdecimal() and len(number) <= 9:
                indexed.setdefault(int(number), payload)
        return tuple(payload for _, payload in sorted(indexed.items()))
    # 早期文件可能只提供一张文档缩略图。
    legacy = document.findall(".//image:image", namespaces)
    return tuple(item.text for item in legacy if item.text and len(item.text) <= 8 * 1024**2)[:1]


def indesign_saved_pages(path):
    info = path.stat()
    return _indesign_saved_pages(path, (info.st_size, info.st_mtime_ns))


def indesign_page_image(payload):
    from PIL import Image

    try:
        encoded = b"".join(payload.encode("ascii").split())
        with Image.open(io.BytesIO(base64.b64decode(encoded, validate=True)), formats=["JPEG", "PNG"]) as image:
            if 0 < image.width * image.height <= 4096**2:
                return image.copy()
    except (ValueError, OSError, Image.DecompressionBombError):
        pass
    raise DesignPreviewUnavailable("这张 InDesign 页面预览无法读取")


def indesign_preview(path, cancelled=None, page_index=0):
    if cancelled:
        cancelled()
    pages = indesign_saved_pages(path)
    if cancelled:
        cancelled()
    if not pages:
        raise DesignPreviewUnavailable("InDesign 文档没有保存页面预览")
    if not 0 <= page_index < len(pages):
        raise ValueError("无效的 InDesign 预览页码")
    return indesign_page_image(pages[page_index])


def aep_details(path):
    from after_effects import project_summary

    return project_summary(path)


def cinema4d_preview(path, *, load_pixels=False):
    """读取已验证的 C4D 文件头预览块，跳过场景、贴图和插件数据。"""
    from PIL import Image

    message = "此 Cinema 4D 工程没有可读取的内嵌封面，可在同目录放置工程文件名.preview.png 或 .preview.mov"
    with path.open("rb") as source:
        header = source.read(45)
        if (len(header) != 45 or header[:8] != b"QC4DC4D6"
                or header[12:22] != bytes.fromhex("00010001adeb00000000")
                or header[22:32] != bytes.fromhex("010001adc8000000020f")
                or header[8:12] != header[32:36] or header[36:41] != b"\x15\x00\x15\x01\x81"):
            raise DesignPreviewUnavailable(message)
        count = int.from_bytes(header[41:45], "big")
        if not 4 <= count <= 4 * 1024**2:
            raise DesignPreviewUnavailable(message)
        payload = source.read(count)
    if len(payload) != count or not payload.startswith(b"\xff\xd8\xff") or not payload.endswith(b"\xff\xd9"):
        raise DesignPreviewUnavailable(message)
    image = None
    try:
        image = Image.open(io.BytesIO(payload), formats=["JPEG"])
        if max(image.size) > 4096:
            raise ValueError("内嵌封面尺寸超出预览上限")
        if load_pixels:
            image.load()
    except (Image.DecompressionBombError, OSError, ValueError) as error:
        if image is not None:
            image.close()
        raise DesignPreviewUnavailable(message) from error
    return image


def parse_project_xml(payload):
    # 去掉 UTF-16/32 的空字节做同一轮声明检查，XML 解析本身保留原始编码。
    declarations = payload.replace(b"\0", b"").upper()
    if len(payload) > PREVIEW_BYTES or b"<!DOCTYPE" in declarations or b"<!ENTITY" in declarations:
        raise ValueError("工程 XML 过大或包含不支持的实体声明")
    try:
        return ET.fromstring(payload)
    except ET.ParseError as error:
        raise ValueError("无法读取工程 XML") from error


def read_project_xml(path):
    with path.open("rb") as source:
        signature = source.read(2)
        source.seek(0)
        if signature == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=source) as compressed:
                payload = compressed.read(PREVIEW_BYTES + 1)
        else:
            payload = source.read(PREVIEW_BYTES + 1)
    return parse_project_xml(payload)


def aepx_details(path):
    root = read_project_xml(path)

    def tag(node):
        return node.tag.rsplit("}", 1)[-1].lower()

    names, sources = [], []
    for node in root.iter():
        if tag(node) == "item" and any(tag(child) == "cdta" for child in node):
            name = next((child.text for child in node if tag(child) == "string" and child.text), None)
            if name:
                names.append(name)
        elif tag(node) == "filereference":
            attributes = {key.lower(): value for key, value in node.attrib.items()}
            value = attributes.get("path") or attributes.get("fullpath") or attributes.get("full_path") or attributes.get("target")
            if value:
                sources.append(value)
    names = list(dict.fromkeys(value[:160] for value in names if value))
    sources = list(dict.fromkeys(value[:1024] for value in sources if value))
    return {"composition_count": len(names), "composition_names": names[:24],
            "source_count": len(sources), "project_sources": sources[:24]}


def design_details(file):
    path, extension = Path(file["path"]), file["ext"]
    if extension in ANIMATE:
        from fla_previews import fla_details

        return fla_details(file)
    if extension in CAD_DRAWINGS:
        from cad_previews import dxf_details

        return dxf_details(file["cad_source"] if extension == "dwg" else path)
    if extension in AFFINITY:
        from affinity_previews import read_affinity_preview

        return read_affinity_preview(path)[0]
    if extension in MESH_FORMATS:
        resources = mesh_preview_resources(file)
        return mesh_details(path, extension, library=resources["library"], versions=resources["versions"])
    if extension == "blend":
        return read_blend_preview(path)[0]
    if extension == "xcf":
        from xcf_previews import xcf_details

        return xcf_details(path)
    if extension == "clip":
        from clip_previews import clip_details

        return clip_details(path)
    if extension == "procreate":
        from procreate_previews import procreate_details

        return procreate_details(path)
    if extension == "sketch":
        from sketch_previews import sketch_details

        try:
            return sketch_details(path)
        except DesignPreviewUnavailable:
            return {"sketch_artboards": [], "preview_page_count": 0}
    if extension == "xd":
        from xd_previews import xd_details

        try:
            return xd_details(path)
        except DesignPreviewUnavailable:
            return {"artboard_catalogue": [], "preview_page_count": 0}
    if extension == "fig":
        from fig_previews import fig_details

        return fig_details(path)
    if extension in LAYERED_RASTERS:
        from raster_layers import raster_details

        try:
            return raster_details(path, extension)
        except (DesignPreviewUnavailable, ValueError):
            try:
                with archived_preview(path, extension, prefer_thumbnail=True) as image:
                    return {"preview_width": image.width, "preview_height": image.height, "raster_document": False}
            except DesignPreviewUnavailable:
                return {"raster_document": False}
    if extension == "c4d":
        try:
            with cinema4d_preview(path) as image:
                return {"preview_width": image.width, "preview_height": image.height}
        except DesignPreviewUnavailable:
            return {}
    if extension in PHOTOSHOP:
        with path.open("rb") as source:
            return ps_header(source)
    if extension in COREL_DRAW:
        from corel_previews import read_corel

        result = {"preview_page_count": 0}
        try:
            image, result["preview_page_count"] = read_corel(path)
            if image is not None:
                with image:
                    result.update(preview_width=image.width, preview_height=image.height)
        except DesignPreviewUnavailable:
            pass
        return result
    if extension == "idml":
        from idml_previews import idml_details

        return idml_details(path)
    if extension in INDESIGN_BINARY:
        result = {"preview_page_count": 0}
        try:
            pages = indesign_saved_pages(path)
            result["preview_page_count"] = len(pages)
            if pages:
                with indesign_page_image(pages[0]) as image:
                    result.update(preview_width=image.width, preview_height=image.height)
        except DesignPreviewUnavailable:
            pass
        return result
    if extension in ARCHIVED_DESIGNS:
        result = {}
        try:
            with archived_preview(path, extension) as image:
                result.update(preview_width=image.width, preview_height=image.height)
        except DesignPreviewUnavailable:
            pass
        if extension == "mogrt":
            with ZipFile(path) as archive:
                result["motion_preview"] = mogrt_motion_member(archive) is not None
        return result
    if extension == "prproj":
        from premiere import project_summary

        return project_summary(path)
    if extension == "fcpxml":
        from fcpxml import project_summary

        return project_summary(path)
    if extension == "drp":
        from resolve_projects import project_summary

        return project_summary(path)
    return aepx_details(path) if extension == "aepx" else aep_details(path)


def companion_image(file):
    if "project_preview_png" in file.keys():
        sidecar = file["project_preview_png"]
        return Path(sidecar["path"]) if sidecar else None
    return Path(f'{file["path"]}.preview.png')


def render_design(file, output, extent, quality, *, cancelled=None, page_index=None, frame_index=None, prefer_thumbnail=False):
    from PIL import Image

    path, extension = Path(file["path"]), file["ext"]
    metadata = None
    if extension in PHOTOSHOP:
        image = ps_preview(path, extent, cancelled)
    elif extension in CAD_DRAWINGS:
        from cad_previews import dxf_image

        image, details = dxf_image(file["cad_source"] if extension == "dwg" else path,
                                   page_index or 0, extent, cancelled)
        metadata = {**details, "design_schema": 1}
    elif extension == "sketch" and page_index is not None:
        from sketch_previews import sketch_board_image

        image = sketch_board_image(path, page_index, extent, cancelled)
    elif extension == "xd" and page_index is not None:
        from xd_previews import xd_board_image

        image = xd_board_image(path, page_index, extent, cancelled)
    elif extension == "fig":
        from fig_previews import fig_image

        image = fig_image(path, page_index, extent, cancelled)
    elif extension in ARCHIVED_DESIGNS:
        image = archived_preview(path, extension, prefer_thumbnail=prefer_thumbnail)
    elif extension in COREL_DRAW:
        from corel_previews import read_corel

        image, _ = read_corel(path, page_index=page_index, prefer_thumbnail=prefer_thumbnail, cancelled=cancelled)
        if image is None:
            companion = companion_image(file) if page_index is None else None
            if companion is None or not companion.is_file() or companion.stat().st_size > PREVIEW_BYTES:
                raise DesignPreviewUnavailable("此 CorelDRAW 文档没有保存可读取的页面预览")
            image = Image.open(companion, formats=["PNG"])
    else:
        companion = companion_image(file)
        if not page_index and (extension not in ANIMATE or page_index is None) and companion is not None and companion.is_file() and companion.stat().st_size <= PREVIEW_BYTES:
            image = Image.open(companion, formats=["PNG"])
        elif extension in ANIMATE:
            from fla_previews import fla_image

            image, details = fla_image(file, page_index or 0, extent, cancelled, frame_index=frame_index)
            metadata = {**details, "design_schema": 1}
        elif extension in INDESIGN_BINARY:
            image = indesign_preview(path, cancelled, page_index or 0)
        elif extension == "idml":
            from idml_previews import idml_image

            image = idml_image(path, page_index or 0, extent, cancelled, linked_assets=file.get("idml_linked_assets"))
        elif extension in MESH_FORMATS:
            image, details = mesh_image(path, extension, extent, cancelled=cancelled, prefer_thumbnail=prefer_thumbnail,
                                        **mesh_preview_resources(file))
            with image:
                if extension == "3mf":
                    image.thumbnail((extent, extent), reducing_gap=2)
                image.save(output, "JPEG", quality=quality)
            return {**details, "design_schema": 1}
        elif extension == "blend":
            image = blend_preview_image(path)
            if image is None:
                raise DesignPreviewUnavailable("此 Blender 工程没有保存内嵌预览")
        elif extension == "c4d":
            image = cinema4d_preview(path, load_pixels=True)
        elif extension in AFFINITY:
            from affinity_previews import affinity_image

            image, details = affinity_image(path, cancelled)
            metadata = {**details, "design_schema": 1}
        elif extension == "clip":
            from clip_previews import clip_preview

            image, details = clip_preview(path, cancelled)
            metadata = {**details, "design_schema": 1}
        elif extension == "procreate":
            from procreate_previews import procreate_image

            image, details = procreate_image(path, extent, cancelled, prefer_thumbnail=prefer_thumbnail)
            if details:
                metadata = {**details, "design_schema": 1}
        elif extension == "xcf":
            from xcf_previews import XcfDocument, XcfNeedsGimp

            document = XcfDocument(path, cancelled)
            try:
                image = document.render_canvas(extent, cancelled)
            except XcfNeedsGimp:
                from gimp_preview import render_gimp

                image = render_gimp(path, extent, cancelled, file_plugins=document.uses_external_layers)
        elif extension == "drp":
            from resolve_projects import project_cover

            try:
                image = project_cover(path, cancelled)
            except DesignPreviewUnavailable:
                raise
            except ValueError as error:
                raise DesignPreviewUnavailable(str(error)) from error
        else:
            raise DesignPreviewUnavailable("可用同目录的工程文件名.preview.png 或 .preview.mp4 查看工程画面")
    with image:
        image.thumbnail((extent, extent), reducing_gap=2)
        if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
            layer = image.convert("RGBA")
            background = Image.new("RGB", layer.size, "white")
            background.paste(layer, mask=layer.getchannel("A"))
        else:
            background = image.convert("RGB")
        with background:
            background.save(output, "JPEG", quality=quality)
    return metadata
