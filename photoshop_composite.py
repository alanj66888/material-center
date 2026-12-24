"""按行读取 PSD／PSB 的合成区，为巨幅画布生成缩小预览。"""

from copy import copy
from math import sqrt
import zlib

import numpy as np
from psd_tools.compression import decode_prediction, rle_impl
from psd_tools.constants import Compression
from psd_tools.psd.bin_utils import read_exact
from psd_tools.psd.image_data import ImageData


MIB = 1024**2
READ_BUDGET = 96 * MIB
ZIP_INPUT_BUDGET = 128 * MIB
ZIP_OUTPUT_BUDGET = 2 * 1024 * MIB
BAND_BYTES = 2 * MIB


def sample_axes(header, extent, compression, row_bytes, table_bytes):
    # 允许两倍采样再由 Pillow 缩回预览尺寸。超宽或通道很多时收紧读取量。
    scale = min(1.0, (2 * extent) / max(header.width, header.height),
                sqrt(32 * MIB / (row_bytes * header.height * header.channels)))
    if compression in (Compression.RAW, Compression.RLE):
        scale = min(scale, (READ_BUDGET - table_bytes - 8 * MIB) / (row_bytes * header.height * header.channels))

    def axis(length):
        count = max(1, int(length * scale))
        return (np.arange(count, dtype=np.int64) * 2 + 1) * length // (2 * count)

    return axis(header.width), axis(header.height)


def sample_columns(data, columns, depth, row_bytes):
    if depth == 1:
        rows = np.frombuffer(data, np.uint8).reshape(-1, row_bytes)
        bits = (rows[:, columns // 8] >> (7 - columns % 8)) & 1
        return np.packbits(bits, axis=1).tobytes()
    pixels = np.frombuffer(data, dtype=f"V{depth // 8}").reshape(-1, row_bytes // (depth // 8))
    return pixels[:, columns].tobytes()


def indexed_rows(source, header, compression, rows, row_bytes):
    if compression == Compression.RAW:
        first = source.tell()
        if first + row_bytes * header.height * header.channels > source.size:
            raise ValueError("Photoshop 原始合成区不完整")
        return first + rows * row_bytes, np.full(rows.shape, row_bytes)

    dtype = np.dtype(">u2" if header.version == 1 else ">u4")
    table_size = header.height * dtype.itemsize
    pixel_start = source.tell() + table_size * header.channels
    within_channel = rows[:len(rows) // header.channels]
    offsets, sizes = [], []
    for _ in range(header.channels):
        lengths = np.frombuffer(read_exact(source, table_size), dtype=dtype)
        ends = np.cumsum(lengths, dtype=np.int64)
        selected = lengths[within_channel].astype(np.int64)
        if np.any((selected == 0) | (selected > 2 * row_bytes + 32)):
            raise ValueError("Photoshop RLE 合成区行长度无效")
        offsets.append(pixel_start + ends[within_channel] - selected)
        sizes.append(selected)
        pixel_start += int(ends[-1])
    if pixel_start > source.size:
        raise ValueError("Photoshop RLE 合成区不完整")
    return np.concatenate(offsets), np.concatenate(sizes)


def seekable_bands(source, offsets, sizes, row_bytes, compressed):
    start = stop = 0
    spare = READ_BUDGET - int(sizes.sum())
    if spare < 0:
        raise ValueError("Photoshop 合成区抽样超过读取预算")
    while start < len(offsets):
        left = int(offsets[start])
        right = left
        # 将相邻行或间隔极小的行合并请求，减少 NAS 上的往返。
        while stop < len(offsets):
            offset, size = int(offsets[stop]), int(sizes[stop])
            gap = offset - right
            if stop > start and (
                gap > min(spare, max(1024, size // 8))
                or offset + size - left > BAND_BYTES
                or (stop - start + 1) * row_bytes > BAND_BYTES
            ):
                break
            spare -= gap
            right = offset + size
            stop += 1
        source.seek(left)
        band = read_exact(source, right - left)
        if not compressed and len(band) == (stop - start) * row_bytes:
            yield band
        else:
            slices = (band[int(offset) - left:int(offset + size) - left]
                      for offset, size in zip(offsets[start:stop], sizes[start:stop], strict=True))
            yield b"".join(rle_impl.decode(row, row_bytes) for row in slices) if compressed else b"".join(slices)
        start = stop


def zip_bands(source, row_bytes, row_count):
    remaining = source.size - source.tell()
    decoded_remaining = row_bytes * row_count
    if remaining > ZIP_INPUT_BUDGET or decoded_remaining > ZIP_OUTPUT_BUDGET:
        raise ValueError("Photoshop ZIP 合成区超过流式解码预算")
    decoder = zlib.decompressobj()
    pending = b""
    while not decoder.eof:
        block = decoder.unconsumed_tail
        if not block and remaining:
            read_size = min(256 * 1024, remaining)
            block = read_exact(source, read_size)
            remaining -= read_size
        data = decoder.decompress(block, BAND_BYTES)
        if not block and not data:
            break
        decoded_remaining -= len(data)
        if decoded_remaining < 0:
            raise ValueError("Photoshop ZIP 合成区长度与画布不符")
        pending += data
        whole_rows = len(pending) // row_bytes * row_bytes
        if whole_rows:
            yield pending[:whole_rows]
            pending = pending[whole_rows:]
    if not decoder.eof or decoded_remaining or pending:
        raise ValueError("Photoshop ZIP 合成区不完整")


def sample_saved_composite(source, header, compression, extent):
    row_bytes = (header.width * header.depth + 7) // 8
    table_bytes = 0
    if compression == Compression.RLE:
        table_bytes = header.height * header.channels * (2 if header.version == 1 else 4)
    cols, rows = sample_axes(header, extent, compression, row_bytes, table_bytes)
    selected = (np.arange(header.channels, dtype=np.int64)[:, None] * header.height + rows).ravel()
    if compression in (Compression.RAW, Compression.RLE):
        offsets, sizes = indexed_rows(source, header, compression, selected, row_bytes)
        bands = seekable_bands(source, offsets, sizes, row_bytes, compression == Compression.RLE)
        pixels = b"".join(sample_columns(band, cols, header.depth, row_bytes) for band in bands)
    else:
        bands = zip_bands(source, row_bytes, header.height * header.channels)
        first = begin = 0
        parts = []
        for band in bands:
            source.checkpoint()
            end = first + len(band) // row_bytes
            limit = int(selected.searchsorted(end))
            if limit > begin:
                lines = np.frombuffer(band, dtype=f"V{row_bytes}")[selected[begin:limit] - first].tobytes()
                if compression == Compression.ZIP_WITH_PREDICTION:
                    lines = decode_prediction(lines, header.width, limit - begin, header.depth)
                parts.append(sample_columns(lines, cols, header.depth, row_bytes))
                begin = limit
            first = end
        pixels = b"".join(parts)
    sampled = copy(header)
    sampled.width, sampled.height = len(cols), len(rows)
    return sampled, ImageData(Compression.RAW, pixels)
