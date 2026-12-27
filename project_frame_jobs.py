"""管理工程渲染任务和本机帧缓存。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import os
from pathlib import Path
import tempfile
import threading
import uuid

import cache_maintenance
from media_support import check_cancelled


@dataclass
class FrameJob:
    id: str
    path: Path
    cancelled: threading.Event = field(default_factory=threading.Event)
    state: str = "running"
    message: str = ""

    def response(self):
        return {"job": self.id, "state": self.state, "message": self.message,
                "path": str(self.path) if self.state == "ready" else None}


class ProjectFrameRenderer:
    def __init__(self, media):
        self.media = media
        self.lock = threading.Lock()
        self.jobs = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=self.cache_prefix)

    def start(self, row, selection, offset, *, cached_only=False, refresh=False):
        if type(selection) is not int or type(offset) is not int or not 0 <= offset < 2**31:
            raise ValueError(f"无效的{self.selection_label}或预览帧")
        timeline, folder = self.read_timeline(row, selection)
        if timeline is None:
            return {"state": "unavailable", "message": f"请先打开所选{self.selection_label}的时间线"}
        target = folder / f"{self.cache_prefix}-frame-v1-{selection}-{offset}.png"
        return self._submit(row, selection, offset, target, cached_only, refresh, "这一帧")

    def _submit(self, row, selection, offset, target, cached_only, refresh, description):
        if target.is_file() and (not refresh or cached_only):
            cache_maintenance.touch(target.parent)
            return {"state": "ready", "path": str(target), "message": "已载入本机缓存"}
        if cached_only:
            return {"state": "unavailable", "message": f"本机尚未缓存{description}"}
        executable = self.find_renderer()
        if executable is None:
            return {"state": "unavailable", "message": self.missing_renderer}
        with self.lock:
            active = next((job for job in self.jobs.values() if job.state == "running"), None)
            if active is not None:
                if active.path == target and not active.cancelled.is_set():
                    return active.response()
                return {"state": "busy", "message": "本机正在生成工程预览，请稍后再试"}
            if len(self.jobs) >= 32:
                del self.jobs[next(iter(self.jobs))]
            job = FrameJob(uuid.uuid4().hex, target)
            self.jobs[job.id] = job
            self.executor.submit(self._produce, job, row, selection, offset, executable)
            return job.response()

    def _produce(self, job, row, selection, offset, executable):
        target = job.path
        cancelled = job.cancelled.is_set
        try:
            with cache_maintenance.pin(target.parent):
                self.media.check_poster_source(row)
                target.parent.mkdir(exist_ok=True)
                # Adobe 子进程可能暂时占着工作目录，已写好的预览不受清理延迟影响。
                with tempfile.TemporaryDirectory(dir=target.parent, ignore_cleanup_errors=True) as stage:
                    output = Path(stage) / ("preview" + target.suffix)
                    self.render(executable, Path(row["path"]), selection, offset, output, cancelled)
                    self.media.check_poster_source(row)
                    with self.lock:
                        check_cancelled(cancelled)
                        os.replace(output, target)
                        cache_maintenance.touch(target.parent)
                        job.state = "ready"
                        job.message = f"已生成{self.selection_label}预览"
        except Exception as error:
            with self.lock:
                if job.state != "ready":
                    job.state = "cancelled" if cancelled() else "failed"
                    job.message = "已取消生成" if cancelled() else str(error)[:450]

    def status(self, identifier, *, cancel=False):
        with self.lock:
            job = self.jobs.get(identifier) if isinstance(identifier, str) else None
            if job is None:
                return {"state": "unavailable", "message": "预览任务已结束"}
            if cancel and job.state == "running":
                job.cancelled.set()
            return job.response()

    def close(self):
        with self.lock:
            for job in self.jobs.values():
                if job.state == "running":
                    job.cancelled.set()
        self.executor.shutdown(wait=False, cancel_futures=True)
