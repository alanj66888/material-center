"""读取 Clip Studio Paint 保存的合成图、图层树与像素瓦片。"""

from contextlib import closing, contextmanager
import io
import math
import sqlite3
import struct
import zlib

from design_previews import DesignPreviewUnavailable


MAX_DATABASE = 64 * 1024**2
MAX_PREVIEW = 32 * 1024**2
MAX_PIXELS = 40_000_000
MAX_LAYERS = 32768
TILE = 256
TILE_PIXELS = TILE * TILE
BLOCK_BEGIN = "BlockDataBeginChunk".encode("utf-16-be")
BLOCK_END = "BlockDataEndChunk".encode("utf-16-be")


def _read(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise DesignPreviewUnavailable("CLIP 工程的数据块不完整")
    return data


def _chunk(stream, position, end):
    if not 24 <= position <= end - 16:
        raise DesignPreviewUnavailable("CLIP 工程的数据块位置无效")
    stream.seek(position)
    tag, size = struct.unpack(">8sQ", _read(stream, 16))
    if size > end - stream.tell():
        raise DesignPreviewUnavailable("CLIP 工程的数据块大小无效")
    return tag, size


def _database_section(stream, cancelled):
    stream.seek(0, 2)
    size = stream.tell()
    stream.seek(0)
    magic, declared, start = struct.unpack(">8sQQ", _read(stream, 24))
    if magic != b"CSFCHUNK" or not 24 <= start < declared <= size:
        raise DesignPreviewUnavailable("无法识别 Clip Studio Paint 工程")
    tag, length = _chunk(stream, start, declared)
    if tag == b"CHNKHead" and length >= 16:
        _, hint = struct.unpack(">QQ", _read(stream, 16))
        if start + 16 + length <= hint <= declared - 16:
            stream.seek(hint)
            if _read(stream, 8) == b"CHNKSQLi":
                return hint, declared
    # 旧版本或缺少索引提示时，依据块长度跳过像素数据。
    position = start
    while position < declared:
        if cancelled is not None:
            cancelled()
        tag, length = _chunk(stream, position, declared)
        if tag == b"CHNKSQLi":
            return position, declared
        position += 16 + length
    raise DesignPreviewUnavailable("CLIP 工程未保存画布索引")


@contextmanager
def _database(path, cancelled=None):
    with path.open("rb") as stream:
        offset, end = _database_section(stream, cancelled)
        _, size = _chunk(stream, offset, end)
        if not 100 <= size <= MAX_DATABASE:
            raise DesignPreviewUnavailable("CLIP 工程的画布索引超出预览范围")
        data = bytearray()
        while len(data) < size:
            if cancelled is not None:
                cancelled()
            data.extend(_read(stream, min(1024**2, size - len(data))))
    if not data.startswith(b"SQLite format 3\0"):
        raise DesignPreviewUnavailable("CLIP 工程没有有效的画布索引")
    try:
        with closing(sqlite3.connect(":memory:")) as database:
            database.deserialize(data)
            del data
            database.row_factory = sqlite3.Row
            database.execute("PRAGMA query_only = ON")
            database.execute("PRAGMA trusted_schema = OFF")
            yield database, offset
    except sqlite3.DatabaseError as error:
        raise DesignPreviewUnavailable("此 CLIP 工程的画布索引无法读取") from error


def _canvas(database):
    canvas = database.execute(
        "SELECT MainId,CanvasWidth,CanvasHeight,CanvasResolution,CanvasRootFolder FROM Canvas ORDER BY MainId LIMIT 1"
    ).fetchone()
    if canvas is None:
        raise DesignPreviewUnavailable("CLIP 工程没有可用画布")
    return canvas


def _details(database, canvas):
    details = {}
    for key, value in zip(("width", "height", "resolution_dpi"), canvas[1:4]):
        if isinstance(value, (int, float)) and math.isfinite(value) and 0 < value <= 1_000_000:
            details[key] = round(value) if key != "resolution_dpi" else value
    row = database.execute(
        """SELECT ImageWidth,ImageHeight FROM CanvasPreview WHERE CanvasId=? AND ImageType=1
           AND length(ImageData) BETWEEN 24 AND ? ORDER BY ImageWidth*ImageHeight DESC LIMIT 1""",
        (canvas[0], MAX_PREVIEW),
    ).fetchone()
    if row is not None:
        details.update(preview_width=row[0], preview_height=row[1])
    return details


def clip_details(path):
    with _database(path) as (database, _):
        return _details(database, _canvas(database))


def clip_preview(path, cancelled=None):
    from PIL import Image

    with _database(path, cancelled) as (database, _):
        canvas = _canvas(database)
        details = _details(database, canvas)
        row = database.execute(
            """SELECT ImageData FROM CanvasPreview WHERE CanvasId=? AND ImageType=1
               AND length(ImageData) BETWEEN 24 AND ? ORDER BY ImageWidth*ImageHeight DESC LIMIT 1""",
            (canvas[0], MAX_PREVIEW),
        ).fetchone()
    if row is None:
        raise DesignPreviewUnavailable("CLIP 工程未保存合成图，可在同目录放置工程文件名.preview.png")
    image = Image.open(io.BytesIO(row[0]), formats=["PNG"])
    if image.width * image.height > MAX_PIXELS or image.size != (details["preview_width"], details["preview_height"]):
        image.close()
        raise DesignPreviewUnavailable("CLIP 工程的合成图尺寸无效或超出预览范围")
    return image, details


def _visible_layers(rows, root):
    layers = {row["MainId"]: row for row in rows}
    if len(layers) != len(rows) or root not in layers:
        raise DesignPreviewUnavailable("CLIP 工程的图层目录不完整")
    seen = {root}

    def siblings(first):
        items = []
        while first:
            if first in seen or first not in layers:
                raise DesignPreviewUnavailable("CLIP 工程的图层层级无效")
            seen.add(first)
            item = layers[first]
            items.append(item)
            first = item["LayerNextIndex"]
        return items

    stack = [(item, 0, True) for item in siblings(layers[root]["LayerFirstChildIndex"])]
    while stack:
        item, depth, parent_visible = stack.pop()
        visible = parent_visible and bool(item["LayerVisibility"] & 1)
        yield item, depth, visible
        stack.extend((child, depth + 1, visible) for child in siblings(item["LayerFirstChildIndex"]))


class ClipLayerIndex:
    def __init__(self, path, cancelled=None):
        self.path = path
        with _database(path, cancelled) as (database, end):
            self.end = end
            canvas = _canvas(database)
            rows = database.execute(
                """SELECT MainId,substr(LayerName,1,240) AS LayerName,LayerFolder,LayerVisibility,LayerType,
                          LayerFirstChildIndex,LayerNextIndex,LayerRenderMipmap
                   FROM Layer WHERE CanvasId=? LIMIT ?""",
                (canvas[0], MAX_LAYERS + 1),
            ).fetchall()
            if len(rows) > MAX_LAYERS:
                raise DesignPreviewUnavailable("CLIP 工程的图层数超出预览范围")
            self.layers = list(_visible_layers(rows, canvas[4]))
            self.rasters = {}
            for row in database.execute(
                """SELECT Mipmap.MainId, Offscreen.Attribute, CAST(Offscreen.BlockData AS TEXT), ExternalChunk.Offset
                   FROM Mipmap JOIN MipmapInfo ON Mipmap.BaseMipmapInfo=MipmapInfo.MainId AND Mipmap.CanvasId=MipmapInfo.CanvasId
                   JOIN Offscreen ON MipmapInfo.Offscreen=Offscreen.MainId AND Mipmap.CanvasId=Offscreen.CanvasId
                   JOIN ExternalChunk ON CAST(Offscreen.BlockData AS TEXT)=ExternalChunk.ExternalID
                   WHERE Mipmap.CanvasId=? AND length(Offscreen.Attribute) BETWEEN 160 AND 65536
                   AND length(Offscreen.BlockData)=40 LIMIT ?""",
                (canvas[0], MAX_LAYERS * 2),
            ):
                if cancelled is not None:
                    cancelled()
                raster = _raster_index(*row[1:], self.end)
                if raster is not None:
                    self.rasters[row[0]] = raster

    def catalogue(self):
        return [
            {"id": index, "name": item["LayerName"] or "未命名图层", "depth": depth, "visible": visible,
             "kind": "group" if item["LayerFolder"] or item["LayerFirstChildIndex"] else "layer",
             "previewable": item["LayerType"] != 4098 and item["LayerRenderMipmap"] in self.rasters}
            for index, (item, depth, visible) in enumerate(self.layers)
        ]

    def render(self, index, target, cancelled):
        if type(index) is not int or not 0 <= index < len(self.layers):
            raise ValueError("无效的 CLIP 图层编号")
        item = self.layers[index][0]
        raster = self.rasters.get(item["LayerRenderMipmap"])
        if raster is None or item["LayerType"] == 4098:
            raise DesignPreviewUnavailable("此图层没有可独立查看的像素画面")
        with self.path.open("rb") as source:
            image = _layer_pixels(source, self.end, raster, cancelled)
        with image:
            image.thumbnail((1600, 1600), reducing_gap=2)
            image.save(target, "PNG", compress_level=2)


def _raster_index(attr, identity, position, end):
    if not isinstance(position, int) or not 24 <= position < end or not identity.startswith("extrnlid"):
        return None
    header_size, parameter_size, color_size, block_size = struct.unpack_from(">4I", attr)
    if (header_size, parameter_size) != (16, 102) or len(attr) != 16 + parameter_size + color_size + block_size:
        return None
    if attr[20:38] != "Parameter".encode("utf-16-be"):
        return None
    width, height, cols, rows, *packing = struct.unpack_from(">20I", attr, 38)
    if not width or not height or width * height > MAX_PIXELS:
        return None
    if packing[10:14] != [TILE, TILE, 8, 8] or (cols, rows) != ((width + 255)//256, (height + 255)//256):
        return None
    channels = packing[3]
    if (packing[1], packing[2], channels) not in {(1, 4, 5), (0, 4, 4), (1, 1, 2), (0, 1, 1)}:
        return None
    start = header_size + parameter_size + color_size
    count = rows * cols
    if block_size != 34 + 4 * count or attr[start + 4:start + 22] != "BlockSize".encode("utf-16-be"):
        return None
    if struct.unpack_from(">I", attr, start + 26)[0] != count:
        return None
    lengths = struct.unpack_from(f">{count}I", attr, start + 34)
    if any(n < 104 or n > TILE_PIXELS * channels * 2 + 128 for n in lengths):
        return None
    return width, height, cols, packing[1], channels, lengths, identity, position


def _layer_pixels(stream, end, raster, cancelled):
    from PIL import Image

    width, height, cols, alpha, channels, lengths, identity, offset = raster
    tag, span = _chunk(stream, offset, end)
    if tag != b"CHNKExta" or span < 56:
        raise DesignPreviewUnavailable("CLIP 图层的像素索引无效")
    name_size, name, data_size = struct.unpack(">Q40sQ", _read(stream, 56))
    if name_size != 40 or name != identity.encode("ascii") or span != data_size + 56 or sum(lengths) > data_size:
        raise DesignPreviewUnavailable("CLIP 图层的数据范围无效")
    image = Image.new("RGBA", (width, height))
    try:
        for index, length in enumerate(lengths):
            if cancelled is not None:
                cancelled()
            if length == 104:
                stream.seek(length, 1)
                continue
            block = _read(stream, length)
            record_length, label_size = struct.unpack_from(">II", block)
            tile, _, tile_width, tile_height, valid, packed = struct.unpack_from(">6I", block, 46)
            if (record_length != length or label_size != 19 or block[8:46] != BLOCK_BEGIN or tile != index
                    or (tile_width, tile_height, valid) != (TILE, TILE, 1) or block[-34:] != BLOCK_END
                    or packed != length - 108 or packed != 4 + int.from_bytes(block[70:74], "little")):
                raise DesignPreviewUnavailable("CLIP 图层的像素瓦片无效")
            decoder = zlib.decompressobj()
            pixels = decoder.decompress(block[74:-38], TILE_PIXELS * channels + 1)
            if len(pixels) != TILE_PIXELS * channels or not decoder.eof or decoder.unused_data:
                raise DesignPreviewUnavailable("CLIP 图层的像素瓦片大小不符")
            size = (TILE, TILE)
            colors = pixels[TILE_PIXELS * alpha:]
            tile_image = (Image.frombytes("RGB", size, colors, "raw", "BGRX") if channels - alpha == 4
                          else Image.frombytes("L", size, colors))
            with tile_image, tile_image.convert("RGBA") as rgba:
                if alpha:
                    with Image.frombytes("L", size, pixels[:TILE_PIXELS]) as alpha_plane:
                        rgba.putalpha(alpha_plane)
                image.paste(rgba, (index % cols * TILE, index // cols * TILE))
        return image
    except zlib.error as error:
        image.close()
        raise DesignPreviewUnavailable("CLIP 图层的像素瓦片解压失败") from error
    except BaseException:
        image.close()
        raise
