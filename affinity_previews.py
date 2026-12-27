"""按文件头索引读取 Affinity 工程内保存的画面。"""

import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys

from design_previews import DesignPreviewUnavailable


HEADER = struct.Struct("<4sHH4s4sQQ")
THUMBNAILS = struct.Struct("<4s4sII")
RECORD = struct.Struct("<IIIB")
PNG_IHDR = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"
MAX_THUMBNAILS = 32
MAX_THUMBNAIL_BYTES = 16 * 1024**2
MAX_THUMBNAIL_PIXELS = 16_000_000


def _thumbnail_records(stream, start, end, cancelled):
    if not HEADER.size <= start <= end - THUMBNAILS.size:
        return
    stream.seek(start)
    header = stream.read(THUMBNAILS.size)
    if len(header) != THUMBNAILS.size:
        return
    marker, tag, count, length = THUMBNAILS.unpack(header)
    if (marker, tag) != (b"\xff" * 4, b"Thmb") or not 1 <= count <= MAX_THUMBNAILS:
        return
    limit = stream.tell() + length
    if limit > end or length < count * RECORD.size:
        return

    for _ in range(count):
        if cancelled is not None:
            cancelled()
        if limit - stream.tell() < RECORD.size:
            break
        row = stream.read(RECORD.size)
        if len(row) != RECORD.size:
            break
        _, _, size, _ = RECORD.unpack(row)
        offset = stream.tell()
        if not size or offset + size > limit:
            break
        if 24 <= size <= MAX_THUMBNAIL_BYTES:
            prefix = stream.read(24)
            if len(prefix) == 24 and prefix.startswith(PNG_IHDR):
                width, height = struct.unpack_from(">II", prefix, 16)
                if 0 < width <= 4096 and 0 < height <= 4096 and width * height <= MAX_THUMBNAIL_PIXELS:
                    yield width, height, offset, size
        stream.seek(offset + size)


def read_affinity_preview(path, *, pixels=False, cancelled=None):
    with path.open("rb") as stream:
        raw = stream.read(HEADER.size)
        if len(raw) != HEADER.size:
            raise DesignPreviewUnavailable("Affinity 工程文件头不完整")
        magic, version, _, _, tag, _, start = HEADER.unpack(raw)
        if magic != b"\x00\xffKA" or tag != b"#Inf" or not version:
            raise DesignPreviewUnavailable("无法识别 Affinity 工程文件头")
        info = {"affinity_container_version": version}
        if not start:
            return info, None

        stream.seek(0, 2)
        records = _thumbnail_records(stream, start, stream.tell(), cancelled)
        best = max(records, key=lambda record: record[0] * record[1], default=None)
        if best is None:
            return info, None
        width, height, offset, size = best
        info.update(preview_width=width, preview_height=height)
        if not pixels:
            return info, None
        if cancelled is not None:
            cancelled()
        stream.seek(offset)
        png = stream.read(size)
        if len(png) != size:
            raise DesignPreviewUnavailable("Affinity 工程保存的画面不完整")
        return info, png


def affinity_image(path, cancelled=None):
    from PIL import Image

    details, png = read_affinity_preview(path, pixels=True, cancelled=cancelled)
    if png is None:
        raise DesignPreviewUnavailable("Affinity 工程未保存合成预览，可在同目录放置工程文件名.preview.png")
    try:
        with Image.open(io.BytesIO(png), formats=["PNG"]) as image:
            return image.copy(), details
    except OSError as error:
        raise DesignPreviewUnavailable("Affinity 工程保存的画面无法读取") from error


def _layer_decoder():
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    platform = "win-x64" if os.name == "nt" else "mac-arm64"
    name = "materialcenter-affinity-preview" + (".exe" if os.name == "nt" else "")
    for candidate in (base / "vendor" / platform / "affinity" / name,
                      base / ".build/affinity-decoder" / platform / name):
        if candidate.is_file():
            return candidate
    raise DesignPreviewUnavailable("此版本缺少 Affinity 图层解码器")


class AffinityLayerIndex:
    def __init__(self, path, checkpoint):
        self.path = path
        self.binary = _layer_decoder()
        self.layers = json.loads(self._run("layers", checkpoint, ()))

    def _run(self, command, checkpoint, arguments):
        from media_support import MediaCancelled, run

        def cancelled():
            try:
                checkpoint()
            except MediaCancelled:
                return True
            return False

        try:
            result = run([str(self.binary), command, str(self.path), *arguments], timeout=45, cancelled=cancelled)
        except subprocess.TimeoutExpired as error:
            raise DesignPreviewUnavailable("Affinity 图层读取超时") from error
        if result.returncode:
            raise DesignPreviewUnavailable("此 Affinity 工程的图层无法读取或超出预览范围")
        return result.stdout

    def catalogue(self):
        return self.layers

    def render(self, index, target, checkpoint):
        if type(index) is not int or not 0 <= index < len(self.layers):
            raise ValueError("无效的 Affinity 图层编号")
        if not self.layers[index]["previewable"]:
            raise DesignPreviewUnavailable("此图层没有可独立查看的像素画面")
        self._run("layer", checkpoint, (str(index), str(target)))
        if not target.is_file():
            raise DesignPreviewUnavailable("Affinity 图层预览未生成")
