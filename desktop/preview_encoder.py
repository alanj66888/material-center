"""按兼容预览的首段耗时选择本机编码器。"""

from contextlib import suppress
import json
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
import time


class PreviewEncoder:
    def __init__(self, directory, threads):
        self.path = directory / "preview-encoder-v1.json" if directory else None
        self.threads = threads
        self.signature = None
        self.choice = None
        self.measuring = False

    def load(self, binary):
        if self.signature is not None:
            return self.choice
        try:
            stat = Path(binary).stat()
            self.signature = [str(binary), stat.st_mtime_ns, stat.st_size, self.threads, sys.getwindowsversion().build]
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if value["signature"] == self.signature and 0 <= time.time() - value["measured"] < 7 * 86400:
                self.choice = value["choice"] if value["choice"] in {"cpu", "gpu"} else None
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return self.choice

    def save(self, choice, samples):
        self.choice = choice
        if self.signature is None:
            return
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as file:
                temp = Path(file.name)
                json.dump({"signature": self.signature, "measured": time.time(),
                           "choice": choice, "first_segment_ms": samples}, file)
            os.replace(temp, self.path)
        except OSError:
            pass
        finally:
            if temp is not None:
                with suppress(OSError):
                    temp.unlink(missing_ok=True)

    def measure(self, binary, tracks, run, cancelled):
        # 本机样片只测编码和首段封装，空闲时校准，无需额外读 NAS 文件。
        samples = {"cpu": [], "gpu": []}
        with tempfile.TemporaryDirectory(prefix="preview-encoder-", dir=self.path.parent) as temporary:
            for n, mode in enumerate(("cpu", "gpu", "gpu", "cpu")):
                if cancelled():
                    return
                started = time.perf_counter()
                segments = []

                def publish(_name, _duration):
                    segments.append((time.perf_counter() - started) * 1000)

                result = run(
                    [binary, "-nostdin", "-hide_banner", "-loglevel", "info", "-filter_threads", "1",
                     "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=2.2",
                     *tracks(binary, mode), "-an", "-threads", "2",
                     "-f", "segment", "-segment_time", "1", "-segment_format", "mpegts",
                     "-segment_list", "pipe:1", "-segment_list_type", "csv",
                     str(Path(temporary) / f"{n}-%06d.ts")],
                    publish, cancelled, report_duration=lambda _: None, low_priority=True,
                )
                if cancelled():
                    return
                if result != 0 or len(segments) < 2:
                    self.save("cpu", samples)
                    return
                samples[mode].append(round(segments[0], 1))
        # 两次测量均完成，并留出少量波动余地才切换路径。
        self.save("gpu" if median(samples["gpu"]) <= 0.9 * median(samples["cpu"]) else "cpu", samples)
