"""读取 CorelDRAW 保存的预览位图，跳过矢量对象和素材流。"""

import io
import re
import struct
from zipfile import BadZipFile, ZipFile

from PIL import Image

from design_previews import DesignPreviewUnavailable


MAX_PREVIEW_BYTES = 16 * 1024**2
MAX_PREVIEW_PIXELS = 16_000_000
PAGE_NAME = re.compile(r"(?:previews/|metadata/thumbnails/)page([1-9][0-9]{0,4})\.(?:png|bmp)", re.I)
COVER_NAMES = (
    "previews/thumbnail.png", "metadata/thumbnails/thumbnail.png", "metadata/thumbnails/thumbnail.bmp",
)
DRAWING_MEMBERS = {"content/riffdata.cdr", "content/root.dat"}
DRAWING_MIMETYPE = b"application/x-vnd.corel.zcf.draw.document+zip"


def preview_image(payload, formats):
    if len(payload) > MAX_PREVIEW_BYTES:
        raise ValueError("CorelDRAW 预览超过读取预算")
    with Image.open(io.BytesIO(payload), formats=formats) as image:
        if image.width * image.height > MAX_PREVIEW_PIXELS:
            raise ValueError("CorelDRAW 预览尺寸过大")
        image.load()
        return image.copy()


def read_zip_preview(source, page_index, prefer_thumbnail, checkpoint):
    with ZipFile(source) as archive:
        members = {member.filename.lower(): member for member in archive.infolist()}
        if not DRAWING_MEMBERS.intersection(members):
            mimetype = members.get("mimetype")
            if (mimetype is None or mimetype.file_size > 128 or
                    archive.read(mimetype).strip() != DRAWING_MIMETYPE):
                raise ValueError("无法识别 CorelDRAW 文档包")
        pages = {}
        for name, member in members.items():
            match = PAGE_NAME.fullmatch(name)
            if match and 0 < member.file_size <= MAX_PREVIEW_BYTES and not member.flag_bits & 1:
                number = int(match[1])
                if number not in pages or name.endswith(".png"):
                    pages[number] = member
        ordered = [pages[number] for number in sorted(pages)]
        covers = [members[name] for name in COVER_NAMES if name in members]
        if page_index is not None:
            page_count = len(ordered) or int(bool(covers))
            if not 0 <= page_index < page_count:
                raise DesignPreviewUnavailable("此页没有保存的 CorelDRAW 预览")
            candidates = ordered[page_index:page_index + 1] if ordered else covers
        elif prefer_thumbnail:
            candidates = covers + ordered[:1]
        else:
            candidates = ordered[:1] + covers
        for member in candidates:
            checkpoint()
            if 0 < member.file_size <= MAX_PREVIEW_BYTES and not member.flag_bits & 1:
                try:
                    return preview_image(archive.read(member), ["PNG", "BMP", "DIB"]), len(ordered) or 1
                except (BadZipFile, EOFError, Image.DecompressionBombError, NotImplementedError, OSError,
                        RuntimeError, ValueError):
                    continue
    return None, len(ordered)


def read_riff_preview(source, header, checkpoint):
    extent, signature = struct.unpack("<I4s", header[4:])
    source.seek(0, 2)
    if signature[:3].lower() != b"cdr" or not 12 <= extent + 8 <= source.tell():
        raise ValueError("CorelDRAW RIFF 文档头无效")
    end = extent + 8
    offset = 12
    for _ in range(4096):
        if offset + 8 > end:
            break
        checkpoint()
        source.seek(offset)
        kind, size = struct.unpack("<4sI", source.read(8))
        offset += 8 + size + size % 2
        if offset > end:
            break
        if kind == b"DISP" and 4 < size <= MAX_PREVIEW_BYTES and source.read(4) == b"\x08\0\0\0":
            return preview_image(source.read(size - 4), ["DIB"])
    return None


def read_corel(path, *, page_index=None, prefer_thumbnail=False, cancelled=None):
    def checkpoint():
        if cancelled is not None:
            cancelled()

    try:
        with path.open("rb") as source:
            header = source.read(12)
            if header.startswith(b"PK\x03\x04"):
                return read_zip_preview(source, page_index, prefer_thumbnail, checkpoint)
            if len(header) == 12 and header.startswith(b"RIFF") and page_index in {None, 0}:
                image = read_riff_preview(source, header, checkpoint)
                return image, int(image is not None)
    except DesignPreviewUnavailable:
        raise
    except (BadZipFile, EOFError, Image.DecompressionBombError, NotImplementedError, OSError,
            RuntimeError, ValueError, struct.error) as error:
        checkpoint()
        raise DesignPreviewUnavailable("无法读取 CorelDRAW 文档中保存的预览") from error
    return None, 0
