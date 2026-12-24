"""生成可以交给系统原生动图控件的只读播放缓存。"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from math import isqrt, isfinite
import os


ANIMATED_STILLS = frozenset({"gif", "webp", "png", "apng", "avif", "jxl"})
PIL_ANIMATION_FORMATS = ("GIF", "WEBP", "PNG", "AVIF")
MAX_INPUT_BYTES = 128 * 1024**2
PREVIEW_PIXELS = 24 * 1024**2


def has_animation(image):
    if image.format not in PIL_ANIMATION_FORMATS or not getattr(image, "is_animated", False):
        return False
    # APNG 可以另带一张封面，封面没有动画帧时长。
    return not image.info.get("default_image") or image.n_frames > 2


def save_frame(frame, output, extent, profile):
    with frame:
        frame.thumbnail((extent, extent), reducing_gap=2)
        frame.info.clear()
        frame.save(output, "PNG", compress_level=1, icc_profile=profile)


def write_animation(path, output, cancelled):
    from PIL import Image, ImageOps

    with ExitStack() as opened:
        stream = opened.enter_context(path.open("rb"))
        if os.fstat(stream.fileno()).st_size > MAX_INPUT_BYTES:
            raise ValueError("动图源文件超过播放缓存的大小范围")
        source = opened.enter_context(Image.open(stream, formats=PIL_ANIMATION_FORMATS))
        if not has_animation(source):
            raise ValueError("此图片没有可播放的多个画面")
        if output.suffix == ".gif":
            if source.format != "GIF":
                raise ValueError("该文件的内容与 GIF 扩展名不符")
            # 保留 GIF 原有的调色板、时序和循环设置，避免再次编码。
            stream.seek(0)
            with output.open("wb") as target:
                while chunk := stream.read(1 << 20):
                    cancelled()
                    target.write(chunk)
            return
        start = int(bool(source.info.get("default_image")))
        count = source.n_frames - start
        extent = min(720, isqrt(PREVIEW_PIXELS // count))
        if extent < 1:
            raise ValueError("动图帧数超过预览的范围")
        plays = int(source.info.get("loop", 1))
        processors = getattr(os, "process_cpu_count", os.cpu_count)() or 1
        workers = max(1, min(4, processors // 3)) if count >= 16 else 1
        encoder = opened.enter_context(ThreadPoolExecutor(max_workers=workers)) if workers > 1 else None
        pending = deque()
        durations = []
        for index in range(start, source.n_frames):
            cancelled()
            source.seek(index)
            source.load()
            duration = source.info.get("duration", 100)
            durations.append(duration if isfinite(duration) and duration > 0 else 10)
            with ImageOps.exif_transpose(source) as oriented:
                profile = oriented.info.get("icc_profile") if oriented.mode in {"RGB", "RGBA"} else None
                frame = oriented.convert("RGBA")
            target = output.parent / f"frame-{index - start}.png"
            if encoder is None:
                save_frame(frame, target, extent, profile)
            else:
                # 解码保持顺序，静态 PNG 可并行写入。队列只保留正在处理的少量帧。
                pending.append(encoder.submit(save_frame, frame, target, extent, profile))
                if len(pending) >= workers:
                    pending.popleft().result()
        for job in pending:
            job.result()
        cancelled()
        output.write_text(json.dumps({"plays": plays, "durations_ms": durations}), encoding="utf-8")
