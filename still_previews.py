"""专业静态图片的只读解码与显示色彩转换。"""

from contextlib import suppress
import io
from math import prod
import mmap
import os


STILL_CODECS = {
    "exr": "exr", "jxl": "jpegxl", "jls": "jpegls", "jxr": "jpegxr", "wdp": "jpegxr", "hdp": "jpegxr",
}
PREVIEW_DECODE_BYTES = 256 * 1024**2
REVERSED_EXR_CHANNELS = {("A", "Y"), ("B", "G", "R"), ("A", "B", "G", "R")}


def codec_functions(codec):
    if codec == "exr":
        from imagecodecs import _exr

        return _exr.exr_info, _exr.exr_decode
    if codec == "jpegxl":
        from imagecodecs import _jpegxl

        return _jpegxl.jpegxl_info, _jpegxl.jpegxl_decode
    if codec == "jpegls":
        from imagecodecs import _jpegls

        return _jpegls.jpegls_info, _jpegls.jpegls_decode
    from imagecodecs import _jpegxr

    return _jpegxr.jpegxr_info, _jpegxr.jpegxr_decode


def professional_still(path, extension, *, extent=None, cancelled=None):
    codec = STILL_CODECS[extension]
    probe, decode = codec_functions(codec)
    with open(path, "rb") as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
        info = probe(data)
        shape = info["shape"]
        if codec == "jpegxl" and info["frames"] > 1:
            shape = shape[1:]
        height, width = shape[-2:] if info.get("planar") else shape[:2]
        metadata = {"width": width, "height": height, "duration": None, "codec": codec,
                    "bit_depth": info.get("bitspersample", info["dtype"].itemsize * 8)}
        if codec == "jpegxl":
            metadata["animated_image"] = bool(info["animation"] and info["frames"] > 1)
        if extent is None:
            return metadata, None
        if min(shape) < 1 or prod(shape) * info["dtype"].itemsize > PREVIEW_DECODE_BYTES:
            raise ValueError("此图像解码后的数据量超过预览内存上限")
        if cancelled:
            cancelled()
        if codec == "jpegxl":
            # 小图单线程更快。大图按可用核心分线程，为同时进行的预览留出算力。
            cores = getattr(os, "process_cpu_count", os.cpu_count)() or 1
            threads = min(4, max(1, cores // 3)) if width * height >= 2 * 1024**2 else 1
            pixels = decode(data, index=0, numthreads=threads)
        else:
            pixels = decode(data)
    if cancelled:
        cancelled()
    with display_image(pixels, codec, info, extent) as image:
        image.thumbnail((extent, extent), reducing_gap=2)
        return metadata, image.copy()


def exr_color_channels(pixels, channels):
    if channels in REVERSED_EXR_CHANNELS:
        channels = channels[::-1]
    for channel in (name for name in channels if name == "R" or name.endswith(".R")):
        prefix = channel[:-1]
        rgb = tuple(prefix + name for name in "RGB")
        if all(name in channels for name in rgb):
            group = rgb + ((prefix + "A",) if prefix + "A" in channels else ())
            return pixels[:, :, [channels.index(name) for name in group]]
    for channel in (name for name in channels if name == "Y" or name.endswith(".Y")):
        alpha = channel[:-1] + "A"
        if alpha in channels:
            return pixels[:, :, [channels.index(channel), channels.index(alpha)]]
        return pixels[:, :, channels.index(channel)]
    return pixels[:, :, 0]


def display_image(pixels, codec, info, extent):
    import numpy as np
    from PIL import Image, ImageCms

    if info.get("planar"):
        pixels = np.moveaxis(pixels, 0, -1)
        if codec == "jpegxl":
            # 平面 JPEG XL 的第一个通道是亮度，其余通道可能是 alpha 或深度。
            alpha = next((i for i, channel in enumerate(info["extrachannels"], 1)
                          if getattr(channel, "name", None) == "ALPHA"), None)
            pixels = pixels[:, :, [0, alpha]] if alpha is not None else pixels[:, :, 0]
    transfer = getattr(info.get("transfer"), "name", None)
    srgb = (getattr(info.get("primaries"), "name", None) == "SRGB"
            and getattr(info.get("whitepoint"), "name", None) == "D65")
    profile = None if srgb and transfer == "SRGB" else info.get("iccprofile")
    linear = codec == "exr" or (srgb and transfer == "LINEAR")
    storage_bits = 8 * pixels.dtype.itemsize
    bits = min(info.get("bitspersample", storage_bits), storage_bits)
    normalize = pixels.dtype != np.uint8 or bits < 8
    if normalize or linear:
        # 先缩小高位深数据的采样范围，再做浮点颜色转换。
        step = max(1, max(pixels.shape[:2]) // (2 * extent))
        pixels = pixels[::step, ::step]
    if codec == "exr" and pixels.ndim == 3:
        pixels = exr_color_channels(pixels, info["channels"])
    if pixels.ndim == 3 and pixels.shape[-1] not in {2, 3, 4}:
        # 灰度容器可能还携带额外的深度、遮罩等通道。
        pixels = pixels[:, :, 0]

    if normalize or linear:
        floats = pixels.astype(np.float32)
        if pixels.dtype.kind in "ui":
            floats /= (1 << bits) - 1
        np.nan_to_num(floats, copy=False, nan=0.0, posinf=1.0, neginf=0.0)
        if linear:
            if floats.ndim == 3 and floats.shape[-1] in {2, 4}:
                # EXR 的颜色通道按规范已经乘过 alpha。
                alpha = np.clip(floats[:, :, -1:], 0.0, 1.0)
                floats = floats[:, :, :-1] + (1.0 - alpha) if codec == "exr" else (
                    floats[:, :, :-1] * alpha + (1.0 - alpha)
                )
                if floats.shape[-1] == 1:
                    floats = floats[:, :, 0]
            np.clip(floats, 0.0, 1.0, out=floats)
            floats = np.where(floats <= 0.0031308, 12.92 * floats, 1.055 * floats ** (1 / 2.4) - 0.055)
            profile = None
        pixels = np.rint(np.clip(floats, 0.0, 1.0) * 255).astype(np.uint8)
    with Image.fromarray(pixels) as decoded:
        base_mode = "L" if decoded.mode in {"L", "LA"} else "RGB"
        rgb = None
        if profile:
            with suppress(OSError, ValueError, ImageCms.PyCMSError), decoded.convert(base_mode) as color:
                rgb = ImageCms.profileToProfile(color, io.BytesIO(profile), ImageCms.createProfile("sRGB"), outputMode="RGB")
        if rgb is None:
            rgb = decoded.convert("RGB")
        if decoded.mode in {"LA", "RGBA"}:
            with rgb, decoded.getchannel("A") as alpha:
                background = Image.new("RGB", decoded.size, "white")
                background.paste(rgb, mask=alpha)
                return background
        return rgb
