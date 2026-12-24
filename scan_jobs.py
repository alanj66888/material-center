"""A single background scan; failures leave the published index unchanged."""
import threading
import time
import uuid


class ScanJobs:
    def __init__(self):
        self.condition = threading.Condition()
        self.current = {"running": False}
        self.history = {}

    def status(self, identifier=None, *, wait=0):
        with self.condition:
            if identifier and wait:
                # 扫描一完成就唤醒客户端，超时则返回当前进度。
                self.condition.wait_for(
                    lambda: identifier != self.current.get("id") or not self.current["running"], wait
                )
            return dict(
                self.current
                if not identifier or identifier == self.current.get("id")
                else self.history.get(
                    identifier,
                    {"error": "扫描任务记录已过期", "running": False, "phase": "failed"},
                )
            )

    def start(self, path, scan, *, folder=""):
        with self.condition:
            if self.current.get("running"):
                raise ValueError("已有扫描任务正在运行，请等待完成")
            identifier = uuid.uuid4().hex
            self.current = {
                "id": identifier,
                "running": True,
                "phase": "walking",
                "path": path,
                "files": 0,
                "directories": 0,
                "started": time.time(),
                "error": "",
            }

        def report(**values):
            with self.condition:
                if values.get("phase") == "publishing":
                    self.current.setdefault("publishing_started", time.time())
                self.current.update(values)
                if not self.current["running"]:
                    self.history[identifier] = dict(self.current)
                    while len(self.history) > 16:
                        self.history.pop(next(iter(self.history)))
                    self.condition.notify_all()

        def run():
            try:
                count = scan(path, progress=report, folder=folder)
                report(running=False, phase="done", count=count, finished=time.time())
            except Exception as error:
                report(
                    running=False,
                    phase="failed",
                    error=str(error),
                    finished=time.time(),
                )

        threading.Thread(target=run, name="catalog-scan", daemon=True).start()
        return self.status(identifier)


SCANS = ScanJobs()
