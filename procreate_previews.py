"""按需读取 Procreate 工程保存的画布、图层和瓦片。"""

from contextlib import contextmanager
import io
import math
import plistlib
import re
import struct
import shutil
from zipfile import BadZipFile, ZipFile

from design_previews import DesignPreviewUnavailable


DOCUMENT = "Document.archive"
THUMBNAIL = "QuickLook/Thumbnail.png"
CANVAS_SIZE = re.compile(r"\{\s*([0-9]{1,6})\s*,\s*([0-9]{1,6})\s*\}")
TILE_NAME = re.compile(r"([A-Fa-f0-9-]{36})/([0-9]{1,6})~([0-9]{1,6})\.(lz4|chunk)")
VIDEO_SEGMENT = re.compile(r"video/segments/segment-([0-9]{1,10})\.mp4")
MAX_ARCHIVE_BYTES = 16 << 20
MAX_THUMBNAIL_BYTES = 16 << 20
MAX_TILE_BYTES = 8 << 20
MAX_LAYER_COUNT = 32_768
MAX_LAYER_TILES = 65_536
# 标准 LZ4 帧头，块之间共享最近 64 KiB 的字典。
LINKED_LZ4_FRAME = bytes.fromhex("04 22 4D 18 40 40 C0")


@contextmanager
def _package(path):
    try:
        with ZipFile(path) as archive:
            if DOCUMENT in archive.NameToInfo:
                yield archive, ""
                return
            documents = [name for name in archive.NameToInfo if name.endswith("/" + DOCUMENT)]
            if len(documents) != 1:
                raise DesignPreviewUnavailable("此文件没有可识别的 Procreate 画布")
            yield archive, documents[0][:-len(DOCUMENT)]
    except (BadZipFile, NotImplementedError) as error:
        raise DesignPreviewUnavailable("无法读取 Procreate 工程档案") from error


def _member(archive, name, limit):
    info = archive.getinfo(name) if isinstance(name, str) else name
    if info.file_size > limit or info.flag_bits & 1:
        raise DesignPreviewUnavailable("Procreate 工程的数据块不可读或超出预览范围")
    return archive.read(info)


def _srgb(image, profile):
    if not profile or image.mode not in {"RGB", "RGBA"}:
        return image
    from PIL import ImageCms

    try:
        original = ImageCms.ImageCmsProfile(io.BytesIO(profile))
        converted = ImageCms.profileToProfile(image, original, ImageCms.createProfile("sRGB"), outputMode=image.mode)
    except (ImageCms.PyCMSError, OSError, ValueError):
        return image
    image.close()
    return converted


def _thumbnail(archive, prefix, extent=None):
    from PIL import Image

    try:
        with Image.open(io.BytesIO(_member(archive, prefix + THUMBNAIL, MAX_THUMBNAIL_BYTES)), formats=["PNG"]) as source:
            if source.width * source.height > 16_000_000:
                raise DesignPreviewUnavailable("Procreate 保存的缩略图尺寸超出预览范围")
            profile = source.info.get("icc_profile")
            image = source.convert("RGBA")
            if extent is not None:
                image.thumbnail((extent, extent), reducing_gap=2)
            return _srgb(image, profile if profile and len(profile) <= 2 << 20 else None)
    except (KeyError, OSError) as error:
        raise DesignPreviewUnavailable("Procreate 工程未保存可读取的缩略图") from error


def _lz4_frame(data, maximum):
    frame = bytearray(LINKED_LZ4_FRAME)
    offset, output_size = 0, 0
    while offset + 4 <= len(data):
        tag = data[offset:offset + 4]
        offset += 4
        if tag == b"bv4$" and offset == len(data) and output_size:
            frame.extend(bytes(4))
            return frame, output_size
        if tag not in {b"bv41", b"bv4-"} or offset + 4 > len(data):
            break
        decoded = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        stored = tag == b"bv4-"
        if not stored and offset + 4 > len(data):
            break
        if stored:
            size = decoded
        else:
            size = struct.unpack_from("<I", data, offset)[0]
            offset += 4
        if not 0 < decoded <= 65_536 or not 0 < size <= 65_536 or offset + size > len(data):
            break
        output_size += decoded
        if output_size > maximum:
            break
        frame.extend(struct.pack("<I", size | (0x80000000 if stored else 0)))
        frame.extend(data[offset:offset + size])
        offset += size
    raise DesignPreviewUnavailable("Procreate 的 LZ4 瓦片结构无效")


def _decode_tile(data, codec, maximum):
    from imagecodecs import lz4f_decode, lzo_decode

    try:
        if codec == "chunk":
            return lzo_decode(data, header=False, out=maximum)
        frame, actual = _lz4_frame(data, maximum)
        decoded = lz4f_decode(frame, out=actual)
        if len(decoded) != actual:
            raise DesignPreviewUnavailable("Procreate 的 LZ4 瓦片长度不符")
        return decoded
    except (ValueError, RuntimeError) as error:
        raise DesignPreviewUnavailable("Procreate 的图层瓦片无法解压") from error


class Document:
    def __init__(self, archive, prefix):
        try:
            data = plistlib.loads(_member(archive, prefix + DOCUMENT, MAX_ARCHIVE_BYTES))
            self.objects = data["$objects"]
            if data["$archiver"] != "NSKeyedArchiver" or not isinstance(self.objects, list):
                raise ValueError
            doc = self.resolve(data["$top"]["root"])
        except (KeyError, ValueError, TypeError, OverflowError, RecursionError, plistlib.InvalidFileException) as error:
            raise DesignPreviewUnavailable("Procreate 画布索引无法读取") from error
        if not isinstance(doc, dict):
            raise DesignPreviewUnavailable("Procreate 画布索引无效")
        size = self.resolve(doc.get("size"))
        match = CANVAS_SIZE.fullmatch(size) if isinstance(size, str) else None
        if match is None:
            raise DesignPreviewUnavailable("Procreate 画布大小无效")
        self.width, self.height = map(int, match.groups())
        self.tile = self.resolve(doc.get("tileSize"))
        if not self.width or not self.height or type(self.tile) is not int or not 16 <= self.tile <= 1024:
            raise DesignPreviewUnavailable("Procreate 画布或瓦片大小无效")
        self.orientation = self.resolve(doc.get("orientation"))
        if self.orientation not in (None, 0, 1, 2, 3, 4):
            raise DesignPreviewUnavailable("此 Procreate 画布方向暂无法读取")
        self.flip_horizontal = self.resolve(doc.get("flippedHorizontally")) is True
        self.flip_vertical = self.resolve(doc.get("flippedVertically")) is True
        width, height = (self.height, self.width) if self.orientation in (3, 4) else (self.width, self.height)
        self.details = {"width": width, "height": height}
        dpi = self.resolve(doc.get("SilicaDocumentArchiveDPIKey"))
        if type(dpi) in (int, float) and math.isfinite(dpi) and 0 < dpi <= 100_000:
            self.details["resolution_dpi"] = dpi
        profile = self.resolve(doc.get("colorProfile"))
        self.profile = None
        if isinstance(profile, dict):
            name = self.resolve(profile.get("SiColorProfileArchiveICCNameKey"))
            icc = self.resolve(profile.get("SiColorProfileArchiveICCDataKey"))
            if isinstance(name, str) and name and name != "ColorspaceDerived":
                self.details["color_mode"] = name[:120]
            if isinstance(icc, bytes) and len(icc) <= 2 << 20:
                self.profile = icc
        self.prefix = prefix
        self.composite = self.resolve(doc.get("composite"))
        self.root_layers = self.array(doc.get("unwrappedLayers", doc.get("layers")))

    def resolve(self, value):
        if not isinstance(value, plistlib.UID):
            return value
        if not value.data:
            return None
        if value.data >= len(self.objects):
            raise DesignPreviewUnavailable("Procreate 工程对象索引无效")
        return self.objects[value.data]

    def array(self, value):
        node = self.resolve(value)
        if isinstance(node, dict):
            node = self.resolve(node.get("NS.objects"))
        return node if isinstance(node, list) else []

    def uuid(self, node):
        value = self.resolve(node.get("UUID")) if isinstance(node, dict) else None
        return value if isinstance(value, str) else None

    def layer_size(self, node):
        width, height = (self.resolve(node.get(key)) for key in ("sizeWidth", "sizeHeight"))
        if type(width) is int and type(height) is int and 0 < width < 1_000_000 and 0 < height < 1_000_000:
            return width, height
        return self.width, self.height

    def tiles(self, archive, uuids):
        indexed = {}
        for file in archive.infolist():
            name = file.filename
            if not name.startswith(self.prefix):
                continue
            item = TILE_NAME.fullmatch(name[len(self.prefix):])
            if item is None or item[1] not in uuids:
                continue
            by_layer = indexed.setdefault(item[1], {})
            position = (int(item[2]), int(item[3]))
            if position in by_layer or len(by_layer) >= MAX_LAYER_TILES:
                raise DesignPreviewUnavailable("Procreate 图层的瓦片索引重复或超出预览范围")
            by_layer[position] = (file, item[4])
        return indexed

    def catalogue(self, archive, cancelled):
        nodes = []
        seen = set()
        stack = [(reference, 0, True, False) for reference in reversed(self.root_layers)]
        while stack:
            if cancelled is not None:
                cancelled()
            reference, depth, parent_visible, is_mask = stack.pop()
            item = self.resolve(reference)
            if not isinstance(item, dict):
                continue
            if id(item) in seen or len(nodes) >= MAX_LAYER_COUNT or depth > 128:
                raise DesignPreviewUnavailable("Procreate 工程图层层级无效或超出预览范围")
            seen.add(id(item))
            group = "children" in item
            visible = parent_visible and not self.resolve(item.get("isHidden" if group else "hidden"))
            is_mask = is_mask or self.resolve(item.get("type")) in (2, 3)
            name = self.resolve(item.get("name"))
            if not isinstance(name, str) or not name:
                name = "蒙版" if is_mask else "图层组" if group else "未命名图层"
            row = {"id": len(nodes), "name": name[:240], "depth": depth,
                   "kind": "group" if group else "layer", "visible": visible}
            nodes.append((row, self.uuid(item), is_mask, self.layer_size(item)))
            mask = item.get("mask")
            if self.resolve(mask) is not None:
                stack.append((mask, depth + 1, visible, True))
            stack.extend((child, depth + 1, visible, False) for child in reversed(self.array(item.get("children"))))

        available = self.tiles(archive, {uuid for _, uuid, _, _ in nodes if uuid})
        for row, uuid, _, _ in nodes:
            row["previewable"] = row["kind"] != "group" and bool(available.get(uuid))
        return nodes

    def render(self, archive, uuid, alpha_mask, extent, cancelled, *, size=None):
        from PIL import Image

        blocks = self.tiles(archive, {uuid}).get(uuid)
        if not blocks:
            raise DesignPreviewUnavailable("此图层没有可读取的存档像素")
        width, height = size or (self.width, self.height)
        ratio = min(1, extent / max(width, height))
        canvas_w, canvas_h = max(1, round(width * ratio)), max(1, round(height * ratio))
        mode, bands = ("L", 1) if alpha_mask else ("RGBa", 4)
        canvas = Image.new(mode, (canvas_w, canvas_h))
        try:
            # 依 ZIP 的实际位置读取，减少在共享文件内来回寻址。
            for (column, row), (member, codec) in sorted(blocks.items(), key=lambda item: item[1][0].header_offset):
                if cancelled is not None:
                    cancelled()
                x, bottom = column * self.tile, row * self.tile
                if x >= width or bottom >= height:
                    raise DesignPreviewUnavailable("Procreate 图层瓦片超出画布范围")
                w, h = min(self.tile, width - x), min(self.tile, height - bottom)
                y = height - bottom - h
                x0, x1 = x * canvas_w // width, (x + w) * canvas_w // width
                y0, y1 = y * canvas_h // height, (y + h) * canvas_h // height
                if x0 == x1 or y0 == y1:
                    continue
                data = _decode_tile(_member(archive, member, MAX_TILE_BYTES), codec, self.tile**2 * bands)
                if len(data) == w * h * bands:
                    size = (w, h)
                elif len(data) == self.tile**2 * bands:
                    size = (self.tile, self.tile)
                else:
                    raise DesignPreviewUnavailable("Procreate 图层瓦片尺寸与画布不一致")
                with Image.frombytes(mode, size, data, "raw", mode, 0, -1) as tile:
                    with tile.crop((0, size[1] - h, w, size[1])) as content:
                        if content.size == (x1 - x0, y1 - y0):
                            canvas.paste(content, (x0, y0))
                        else:
                            with content.resize((x1 - x0, y1 - y0), Image.Resampling.BOX) as resized:
                                canvas.paste(resized, (x0, y0))
            transforms = []
            if self.flip_horizontal:
                transforms.append(Image.Transpose.FLIP_LEFT_RIGHT)
            if self.flip_vertical:
                transforms.append(Image.Transpose.FLIP_TOP_BOTTOM)
            rotation = {2: Image.Transpose.ROTATE_180, 3: Image.Transpose.ROTATE_90, 4: Image.Transpose.ROTATE_270}
            if self.orientation in rotation:
                transforms.append(rotation[self.orientation])
            for transform in transforms:
                current = canvas
                canvas = current.transpose(transform)
                current.close()
            return _srgb(canvas.convert("RGBA"), None if alpha_mask else self.profile)
        finally:
            canvas.close()


def procreate_details(path):
    with _package(path) as (archive, prefix):
        return {**Document(archive, prefix).details, "procreate_timelapse": bool(_video_segments(archive, prefix))}


def _video_segments(archive, prefix):
    segments = {}
    for entry in archive.infolist():
        if not entry.filename.startswith(prefix):
            continue
        match = VIDEO_SEGMENT.fullmatch(entry.filename[len(prefix):])
        if match:
            number = int(match[1])
            if number in segments or entry.file_size == 0 or entry.flag_bits & 1:
                return []
            segments[number] = entry
    return [segments[number] for number in sorted(segments)]


def extract_timelapse(path, folder, checkpoint):
    with _package(path) as (archive, prefix):
        entries = _video_segments(archive, prefix)
        if not entries:
            return []
        required = sum(entry.file_size for entry in entries)
        if shutil.disk_usage(folder).free < required * (2 if len(entries) > 1 else 1):
            raise OSError("本机预览缓存空间不足，无法准备绘制过程")
        clips = []
        for index, entry in enumerate(entries):
            filename = f"part-{index}.mp4"
            with archive.open(entry) as source, (folder / filename).open("wb") as destination:
                while chunk := source.read(1024**2):
                    checkpoint()
                    destination.write(chunk)
            clips.append(filename)
        return clips


def procreate_image(path, extent, cancelled, *, prefer_thumbnail):
    with _package(path) as (archive, prefix):
        if prefer_thumbnail:
            try:
                return _thumbnail(archive, prefix, extent), {}
            except DesignPreviewUnavailable:
                pass
        try:
            document = Document(archive, prefix)
            image = document.render(archive, document.uuid(document.composite), False, extent, cancelled)
            return image, {**document.details, "procreate_timelapse": bool(_video_segments(archive, prefix))}
        except DesignPreviewUnavailable:
            return _thumbnail(archive, prefix, extent), {}


class ProcreateLayerIndex:
    def __init__(self, path, checkpoint):
        self.path = path
        with _package(path) as (archive, prefix):
            self.document = Document(archive, prefix)
            self.layers = self.document.catalogue(archive, checkpoint)

    def catalogue(self):
        return [row for row, _, _, _ in self.layers]

    def render(self, index, target, checkpoint):
        if type(index) is not int or not 0 <= index < len(self.layers):
            raise ValueError("无效的 Procreate 图层编号")
        _, uuid, mask, size = self.layers[index]
        with _package(self.path) as (archive, _):
            with self.document.render(archive, uuid, mask, 1600, checkpoint, size=size) as image:
                image.save(target, "PNG", compress_level=2)
