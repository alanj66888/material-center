"""只读浏览达芬奇导出的 DRP，按需解压所选时间线。"""

from dataclasses import dataclass
from functools import lru_cache
import io
import math
import re
import struct
from xml.etree.ElementTree import TreeBuilder
from xml.parsers import expat
from zipfile import BadZipFile, ZipFile

from design_previews import DesignPreviewUnavailable


UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
SEQUENCE_REF = re.compile("0000000c0053006500710052006500660000000a0000000048([0-9a-f]{144})", re.IGNORECASE)
TRACKS = (("VideoTrackVec", "V", "video"), ("AudioTrackVec", "A", "audio"),
          ("SubtitleTrackVec", "S", "subtitle"))
HEADER_TAGS = frozenset({"ProjectName", "TimelineHandleVec", "Element", "Thumbnails", "BtThumnail", "BtThumbnail",
                         "ImgWidth", "ImgHeight", "Buffer"})
POOL_TAGS = frozenset({"MediaVec", "Element", "TimelineSharedHandle", "Name", "Sm2Timeline", "Sequence",
                       "Sm2Sequence", "FieldsBlob", "MediaExtents", "FrameRate", "Resolution"})
TRACK_TAGS = frozenset({*(vector for vector, _, _ in TRACKS), "Element", "Sm2TiTrack", "Items", "Name",
                        "Start", "Duration", "MediaRef", "MediaFilePath", "UserDefinedName"})
MAX_XML_BYTES = 96 * 1024**2
MAX_POOL_BYTES = 160 * 1024**2
MAX_COVER_PIXELS = 2048 * 2048
THUMBNAIL_FIELD = b"\x00\x00\x00\x12" + "Thumbnail".encode("utf-16-be") + b"\x00\x00\x00\x0c\x00"
BUFFER_FIELD = b"\x00\x00\x00\x0c" + "Buffer".encode("utf-16-be") + b"\x00\x00\x00\x0c\x00"


def _xml(archive, member, tags, checkpoint):
    info = archive.getinfo(member)
    if info.file_size > MAX_XML_BYTES or info.flag_bits & 1:
        raise ValueError("达芬奇工程数据过大或已加密")
    builder = TreeBuilder()
    stack = []

    def start(tag, attributes):
        parent = stack[-1] if stack else None
        keep = not stack or (parent is not None and (
            tag in tags or (tags is POOL_TAGS and tag.startswith("Sm2Mp"))
            or (tags is TRACK_TAGS and parent == "Element" and tag.startswith("Sm2Ti"))
        ))
        stack.append(tag if keep else None)
        if keep:
            builder.start(tag, attributes)

    def end(tag):
        if stack.pop() is not None:
            builder.end(tag)

    def text(value):
        if stack and stack[-1] is not None:
            builder.data(value)

    def refuse_declarations(*_):
        raise ValueError("达芬奇工程包含不支持的 XML 声明")

    # 达芬奇使用带双冒号的内部类型名，由未开启命名空间展开的 XML 解析器读取。
    parser = expat.ParserCreate()
    parser.buffer_text = True
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    parser.StartDoctypeDeclHandler = refuse_declarations
    parser.ExternalEntityRefHandler = refuse_declarations
    try:
        with archive.open(info) as source:
            while chunk := source.read(256 * 1024):
                checkpoint()
                parser.Parse(chunk, False)
        parser.Parse(b"", True)
        return builder.close()
    except (BadZipFile, expat.ExpatError, NotImplementedError) as error:
        raise ValueError("无法读取达芬奇工程数据") from error


def _revision(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _noop():
    pass


def _number(value):
    value = (value or "").strip()
    return int(value) if len(value) < 18 and re.fullmatch(r"-?[0-9]+", value) else 0


def _binary(value, layout, default):
    size = struct.calcsize(layout)
    if len(value or "") == size * 2:
        try:
            return struct.unpack(layout, bytes.fromhex(value))
        except (ValueError, struct.error):
            pass
    return default


def _thumbnail(nodes):
    for node in nodes:
        width, height = (_number(node.findtext(key)) for key in ("ImgWidth", "ImgHeight"))
        pixels = width * height
        raw = node.findtext("Buffer") or ""
        if 0 < width <= 4096 and 0 < height <= 4096 and pixels <= MAX_COVER_PIXELS and len(raw) <= 24 * 1024**2:
            try:
                payload = bytes.fromhex(raw)
            except ValueError:
                continue
            if payload.startswith(b"\xff\xd8\xff") and payload.endswith(b"\xff\xd9"):
                return (width, height, payload, "JPEG")
            if len(payload) == pixels * 3:
                return (width, height, payload, "RGB")
    return None


@lru_cache(maxsize=4)
def _header(path, revision):
    try:
        with ZipFile(path) as archive:
            root = _xml(archive, "project.xml", HEADER_TAGS, _noop)
    except (BadZipFile, KeyError) as error:
        raise ValueError("无法识别达芬奇 DRP 工程") from error
    if root.tag != "SM_Project":
        raise ValueError("无法识别达芬奇 DRP 工程")
    ids = tuple(element.text.strip().lower() for element in root.findall("TimelineHandleVec/Element")
                if UUID.fullmatch((element.text or "").strip()))
    return (root.findtext("ProjectName") or "").strip()[:240], ids, _thumbnail(root.findall("Thumbnails/Element/*"))


def project_summary(path):
    revision = _revision(path)
    _, order, cover = _header(path, revision)
    if cover is None and order:
        cover = _catalogue(path, revision)[1]
    result = {"composition_count": len(order)}
    if cover is not None:
        result.update(preview_width=cover[0], preview_height=cover[1])
    return result


def project_cover(path, cancelled=None):
    from PIL import Image

    if cancelled is not None:
        cancelled()
    revision = _revision(path)
    _, order, cover = _header(path, revision)
    if cover is None and order:
        cover = _catalogue(path, revision)[1]
    if cover is None:
        raise DesignPreviewUnavailable("此达芬奇工程未保存可读取的工程封面，可在同目录放置工程文件名.preview.mov")
    width, height, payload, mode = cover
    if mode == "RGB":
        return Image.frombytes("RGB", (width, height), payload)
    try:
        with Image.open(io.BytesIO(payload), formats=["JPEG"]) as image:
            if image.size == (width, height):
                return image.copy()
    except (OSError, ValueError, Image.DecompressionBombError):
        pass
    raise DesignPreviewUnavailable("此达芬奇工程的封面无法读取")


@dataclass(frozen=True)
class Sequence:
    name: str
    category: str | None
    handle: str
    media_ref: str
    member: str | None
    width: int | None
    height: int | None
    rate: float
    start: float
    duration: float


def _sequence(node, owner, category, media_ref, members):
    encoded = node.findtext("FieldsBlob") or ""
    reference = SEQUENCE_REF.search(encoded)
    container = bytes.fromhex(reference[1]).decode("utf-16-be", errors="replace").lower() if reference else ""
    width, height = _binary(node.findtext("Resolution"), ">QQ", (0, 0))
    rate, _ = _binary(node.findtext("FrameRate"), "<dd", (0.0, 0.0))
    start, duration = _binary(node.findtext("MediaExtents"), "<dd", (0.0, 0.0))
    if not 0 < width <= 65536 or not 0 < height <= 65536:
        width = height = None
    return Sequence((owner.findtext("Name") or "未命名时间线").strip()[:240], category,
                    (owner.get("DbId") or "").lower(), media_ref, members.get(container), width, height,
                    rate if 0.01 <= rate <= 1000 else 0.0,
                    start if math.isfinite(start) and abs(start) < 1e10 else 0.0,
                    duration if 0 <= duration < 1e10 else 0.0)


def _sequence_cover(blob):
    from PIL import Image

    if not blob or len(blob) > 24 * 1024**2:
        return None
    try:
        data = bytes.fromhex(blob)
    except ValueError:
        return None
    # 序列缩略图和图像缓冲区均为带长度的 Qt 字节数组。
    offset = data.find(THUMBNAIL_FIELD)
    if offset < 0:
        return None
    start = offset + len(THUMBNAIL_FIELD)
    length = int.from_bytes(data[start:start + 4], "big")
    thumb = data[start + 4:start + 4 + length]
    if len(thumb) != length or (buffer_offset := thumb.find(BUFFER_FIELD)) < 0:
        return None
    start = buffer_offset + len(BUFFER_FIELD)
    length = int.from_bytes(thumb[start:start + 4], "big")
    payload = thumb[start + 4:start + 4 + length]
    if len(payload) != length or not payload.startswith(b"\xff\xd8\xff") or not payload.endswith(b"\xff\xd9"):
        return None
    try:
        with Image.open(io.BytesIO(payload), formats=["JPEG"]) as image:
            width, height = image.size
            if width * height <= MAX_COVER_PIXELS:
                return width, height, payload, "JPEG"
    except (Image.DecompressionBombError, OSError, ValueError):
        pass
    return None


@lru_cache(maxsize=4)
def _catalogue(path, revision):
    _, order, cover = _header(path, revision)
    first = next(iter(order), None)
    with ZipFile(path) as archive:
        members = {entry.filename[13:-4].lower(): entry.filename for entry in archive.infolist()
                   if entry.filename.startswith("SeqContainer/") and entry.filename.endswith(".xml")
                   and UUID.fullmatch(entry.filename[13:-4])}
        sequences = {}
        nested = {}
        pool_entries = [e for e in archive.infolist()
                        if e.filename.startswith("MediaPool/") and e.filename.endswith("/MpFolder.xml")]
        if len(pool_entries) > 4096 or sum(entry.file_size for entry in pool_entries) > MAX_POOL_BYTES:
            raise ValueError("达芬奇媒体池超过可浏览大小")
        for entry in pool_entries:
            folder = _xml(archive, entry.filename, POOL_TAGS, _noop)
            for owner in folder.findall("./MediaVec/Element/*"):
                timeline = owner.find("TimelineSharedHandle/Sm2Timeline")
                media_ref = (owner.get("DbId") or "").lower()
                if timeline is not None:
                    node = timeline.find("Sequence/Sm2Sequence")
                    if node is not None:
                        item = _sequence(node, timeline, None, media_ref, members)
                        sequences.setdefault(item.handle, item)
                        if cover is None and item.handle == first:
                            cover = _sequence_cover(node.findtext("FieldsBlob"))
                elif (node := owner.find("Sequence/Sm2Sequence")) is not None and media_ref:
                    category = "Fusion 片段" if owner.tag == "Sm2MpFusionClip" else "复合片段"
                    nested.setdefault(media_ref, _sequence(node, owner, category, media_ref, members))
        ordered = [sequences.pop(handle) for handle in order if handle in sequences]
    return tuple([*ordered, *sequences.values(), *nested.values()]), cover


def _timeline(archive, sequences, selected, checkpoint):
    entry = sequences[selected]
    tracks = []
    if entry.member is not None:
        root = _xml(archive, entry.member, TRACK_TAGS, checkpoint)
        if root.tag != "Sm2SequenceContainer" or not entry.rate:
            raise ValueError("达芬奇时间线缺少可读取的轨道或帧率")
        nested = {item.media_ref: index for index, item in enumerate(sequences) if item.media_ref and index != selected}
        for vector, prefix, kind in TRACKS:
            for index, track in enumerate(root.findall(f"{vector}/Element/Sm2TiTrack"), 1):
                checkpoint()
                clips = []
                for clip in track.findall("Items/Element/*"):
                    duration = _number(clip.findtext("Duration"))
                    if duration <= 0:
                        continue
                    start = _number(clip.findtext("Start")) / entry.rate - entry.start
                    target = nested.get((clip.findtext("MediaRef") or "").lower())
                    clip_kind = "transition" if "Transition" in clip.tag else kind
                    clips.append({"name": (clip.findtext("Name") or ("转场" if clip_kind == "transition" else "片段"))[:240],
                                  "kind": clip_kind, "start": round(start, 7), "end": round(start + duration / entry.rate, 7),
                                  "path": (clip.findtext("MediaFilePath") or "")[:2048] or None, "sequence": target})
                title = (track.findtext("UserDefinedName") or "").strip()[:100]
                label = f"{prefix}{index}" + (f" · {title}" if title else "")
                tracks.append({"label": label, "kind": kind, "locked": False, "muted": False,
                               "items": sorted(clips, key=lambda clip: clip["start"])})
    return {"id": selected, "name": entry.name, "width": entry.width, "height": entry.height,
            "frame_rate": entry.rate or None, "duration": round(entry.duration, 7),
            "timecode_start": entry.start, "tracks": tracks}


def inspect_project(path, sequence, checkpoint):
    checkpoint()
    try:
        sequences = _catalogue(path, _revision(path))[0]
        checkpoint()
        if sequence is None:
            return [{"id": index, "name": item.name, "category": item.category}
                    for index, item in enumerate(sequences)]
        if not 0 <= sequence < len(sequences):
            raise ValueError("此达芬奇工程中没有对应的时间线")
        with ZipFile(path) as archive:
            return _timeline(archive, sequences, sequence, checkpoint)
    except (BadZipFile, KeyError) as error:
        raise ValueError("无法读取达芬奇工程的时间线") from error
