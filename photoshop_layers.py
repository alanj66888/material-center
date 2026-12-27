"""按 Photoshop 图层记录定位像素，预览时按需从源文件读取。"""

from contextlib import contextmanager
from pathlib import Path

from psd_tools import PSDImage
from psd_tools.api.pil_io import _image_data_peak_bytes
from psd_tools.api.utils import EXPECTED_CHANNELS, dimension_limit
from psd_tools.constants import Compression, Resource, Tag
from psd_tools.psd import PSD
from psd_tools.psd.bin_utils import bounded_reader, is_readable, read_fmt
from psd_tools.psd.color_mode_data import ColorModeData
from psd_tools.psd.header import FileHeader
from psd_tools.psd.image_data import ImageData
from psd_tools.psd.image_resources import ImageResources
from psd_tools.psd.layer_and_mask import (
    ChannelDataList, ChannelImageData, GlobalLayerMaskInfo, LayerAndMaskInformation, LayerInfo, LayerRecords,
)
from psd_tools.psd.parse_limits import ParseLimits, parse_context
from psd_tools.psd.tagged_blocks import TaggedBlock, TaggedBlocks

from design_previews import DesignPreviewUnavailable, PSD_COMPOSITE_BYTES, PSD_COMPOSITE_PIXELS
from photoshop_composite import sample_saved_composite


MIB = 1024**2
INDEX_LIMITS = ParseLimits(max_read_bytes=128 * MIB, max_total_bytes=256 * MIB)
CHANNEL_LIMITS = ParseLimits(max_read_bytes=128 * MIB, max_total_bytes=128 * MIB)
COMPOSITE_LIMITS = ParseLimits(max_read_bytes=128 * MIB, max_total_bytes=160 * MIB)
COMPOSITE_MEMORY = 256 * MIB
LAYER_BLOCKS = (Tag.LAYER, Tag.LAYER_16, Tag.LAYER_32)
LINKED_OBJECT_BLOCKS = (Tag.LINKED_LAYER1, Tag.LINKED_LAYER2, Tag.LINKED_LAYER3, Tag.LINKED_LAYER_EXTERNAL)
TAG_SIGNATURES = (b"8BIM", b"8B64")
MERGED_ALPHA_TAGS = (Tag.SAVING_MERGED_TRANSPARENCY, Tag.SAVING_MERGED_TRANSPARENCY16,
                     Tag.SAVING_MERGED_TRANSPARENCY32)


class PreviewFile:
    def __init__(self, stream, size, checkpoint):
        self.stream = stream
        self.size = size
        self.position = 0
        self.checkpoint = checkpoint

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        # psd-tools 会反复探测分区剩余长度。虚拟定位使这些探测不丢弃 NAS 的读取缓冲。
        if whence == 1:
            offset += self.position
        elif whence == 2:
            offset += self.size
        if not 0 <= offset <= self.size:
            raise OSError("Photoshop 数据位置超出文件范围")
        self.position = offset
        return offset

    def read(self, size=-1):
        self.checkpoint()
        if self.stream.tell() != self.position:
            self.stream.seek(self.position)
        payload = self.stream.read(size)
        self.position += len(payload)
        return payload


def merged_alpha_info(source, header):
    """只读取影响合成透明度的标记，跳过图层记录、像素和智能对象。"""
    length_format = "I" if header.version == 1 else "Q"
    size = read_fmt(length_format, source)[0]
    if not size or header.channels <= EXPECTED_CHANNELS[header.color_mode]:
        source.seek(size, 1)
        return LayerAndMaskInformation()
    count = 0
    transparency = TaggedBlocks()
    with bounded_reader(source, size) as body:
        layer_size = read_fmt(length_format, body)[0]
        with bounded_reader(body, layer_size) as layers:
            if is_readable(layers, 2):
                count = read_fmt("h", layers)[0]
        if count >= 0 and is_readable(body, 4):
            prefix = body.read(4)
            if prefix in TAG_SIGNATURES:
                body.seek(-4, 1)
            else:
                body.seek(int.from_bytes(prefix, "big"), 1)
            while is_readable(body, 8):
                signature, key = read_fmt("4s4s", body)
                if signature not in TAG_SIGNATURES:
                    break
                length = read_fmt(TaggedBlock._length_format(key, header.version), body)[0]
                with bounded_reader(body, length) as block:
                    if key in MERGED_ALPHA_TAGS:
                        transparency[key] = TaggedBlock(signature, key)
                    elif not count and key in LAYER_BLOCKS and is_readable(block, 2):
                        count = read_fmt("h", block)[0]
                if count < 0 or transparency:
                    break
                body.seek((-length) % 4, 1)
    return LayerAndMaskInformation(LayerInfo(layer_count=count), tagged_blocks=transparency)


def read_saved_composite(path, size, checkpoint, *, extent=None):
    with path.open("rb", buffering=256 * 1024) as stream, parse_context(COMPOSITE_LIMITS):
        source = PreviewFile(stream, size, checkpoint)
        header = FileHeader.read(source)
        palette = ColorModeData.read(source)
        resources = ImageResources.read(source)
        version = resources.get_data(Resource.VERSION_INFO)
        if version is not None and not version.has_composite:
            return None
        alpha = merged_alpha_info(source, header)
        compression = Compression(read_fmt("H", source)[0])
        record = PSD(header, palette, resources, alpha, ImageData(compression))
        document = PSDImage(record)
        document.max_alloc_bytes = COMPOSITE_MEMORY
        if max(header.width, header.height) > dimension_limit(header.version):
            raise ValueError("Photoshop 画布尺寸超出格式范围")
        if extent is not None and (
            header.width * header.height > PSD_COMPOSITE_PIXELS
            or size - source.tell() > PSD_COMPOSITE_BYTES
            or _image_data_peak_bytes(document, None, True) > COMPOSITE_MEMORY
        ):
            if compression == Compression.RAW:
                # RAW 抽样会跳过大量像素行，绕过缓冲器的预读才能减少实际读入量。
                source.stream = stream.raw
            record.header, record.image_data = sample_saved_composite(source, header, compression, extent)
        else:
            source.seek(-2, 1)
            record.image_data = ImageData.read(source)
    checkpoint()
    return document.topil()


class PixelSource:
    def __init__(self, path, size):
        self.path = path
        self.size = size
        self.reader = None
        self.loaded = {}

    @contextmanager
    def render_session(self, checkpoint):
        with self.path.open("rb", buffering=256 * 1024) as stream, parse_context(CHANNEL_LIMITS):
            self.reader = PreviewFile(stream, self.size, checkpoint)
            try:
                yield
            finally:
                self.loaded.clear()
                self.reader = None

    def channels(self, layer):
        if layer not in self.loaded:
            self.reader.seek(layer.offset)
            with bounded_reader(self.reader, layer.length) as source:
                self.loaded[layer] = ChannelDataList.read(source, layer.info)
        return self.loaded[layer]


class IndexedChannels:
    """psd-tools 构建图层树时保留通道表，实际合成时才迭代通道。"""

    def __init__(self, pixels, offset, length, info):
        self.pixels = pixels
        self.offset = offset
        self.length = length
        self.info = info

    def __len__(self):
        return len(self.info)

    def __iter__(self):
        return iter(self.pixels.channels(self))

    def __getitem__(self, index):
        return self.pixels.channels(self)[index]


def read_layer_info(source, version, pixels):
    if not is_readable(source, 2):
        return LayerInfo()
    count = read_fmt("h", source)[0]
    records = LayerRecords.read(source, count, version=version)
    channels = ChannelImageData()
    offset = source.tell()
    for record in records:
        length = sum(info.length for info in record.channel_info)
        channels.append(IndexedChannels(pixels, offset, length, record.channel_info))
        offset += length
    # 校验所有通道范围，整段像素留在文件中。
    source.seek(offset)
    return LayerInfo(count, records, channels)


def read_layer_and_mask(source, version, pixels):
    size_format = "I" if version == 1 else "Q"
    size = read_fmt(size_format, source)[0]
    if not size:
        return LayerAndMaskInformation()
    with bounded_reader(source, size) as body:
        layer_size = read_fmt(size_format, body)[0]
        with bounded_reader(body, layer_size) as layer_body:
            layers = read_layer_info(layer_body, version, pixels)
        mask = None
        if is_readable(body, 4):
            signature = read_fmt("4s", body)[0]
            body.seek(-4, 1)
            if signature not in TAG_SIGNATURES:
                mask = GlobalLayerMaskInfo.read(body)
        extra = TaggedBlocks()
        while is_readable(body, 8):
            start = body.tell()
            signature, key = read_fmt("4s4s", body)
            if signature not in TAG_SIGNATURES:
                break
            if key in LAYER_BLOCKS or key in LINKED_OBJECT_BLOCKS:
                # 复用解析器对 PSB 扩展标记的长度规则，保留 16/32 位图层记录。
                fmt = TaggedBlock._length_format(key, version)
                length = read_fmt(fmt, body)[0]
                with bounded_reader(body, length) as tag_body:
                    if key in LAYER_BLOCKS:
                        extra[key] = TaggedBlock(signature, key, read_layer_info(tag_body, version, pixels))
                body.seek((-length) % 4, 1)
            else:
                body.seek(start)
                block = TaggedBlock.read(body, version=version, padding=4)
                extra[block.key] = block
        if not layers.layer_count and Tag.LAYER in extra:
            layers = extra[Tag.LAYER].data
        return LayerAndMaskInformation(layers, mask, extra)


class PhotoshopLayerIndex:
    def __init__(self, path, size, checkpoint):
        self.pixels = PixelSource(Path(path), size)
        with self.pixels.path.open("rb", buffering=256 * 1024) as stream, parse_context(INDEX_LIMITS):
            source = PreviewFile(stream, size, checkpoint)
            header = FileHeader.read(source)
            document = PSDImage(PSD(header, ColorModeData.read(source), ImageResources.read(source),
                                    read_layer_and_mask(source, header.version, self.pixels)))
            document.max_alloc_bytes = 256 * MIB
        self.entries = []
        pending = [(layer, 0) for layer in document]
        while pending:
            layer, depth = pending.pop()
            self.entries.append(({
                "id": len(self.entries), "name": layer.name, "kind": layer.kind,
                "visible": layer.is_visible(), "depth": depth,
            }, layer))
            if layer.is_group():
                pending.extend((child, depth + 1) for child in layer)

    def catalogue(self):
        return [details for details, _ in self.entries]

    def render(self, index, output, checkpoint):
        if index >= len(self.entries):
            raise ValueError("无效的 Photoshop 图层编号")
        layer = self.entries[index][1]
        # 允许单独查看隐藏图层，组内的隐藏子图层保持原可见状态。
        with self.pixels.render_session(checkpoint):
            image = layer.composite(layer_filter=lambda item: item is layer or item.visible)
        if image is None:
            raise DesignPreviewUnavailable("这一图层没有可独立显示的画面")
        with image, image.convert("RGBA") as pixels:
            if pixels.getbbox() is None:
                raise DesignPreviewUnavailable("这一图层没有可独立显示的画面")
            pixels.thumbnail((1600, 1600), reducing_gap=2)
            pixels.save(output, "PNG", compress_level=2)
