"""有界预览队列：合并相同解码，优先处理用户打开的素材。"""

from concurrent.futures import Future
import itertools
import threading


class PreviewBusy(RuntimeError):
    pass


class PreviewJobs:
    def __init__(self, workers=2, pending=24, *, reserve_interactive=False):
        self.limit = pending
        self.condition = threading.Condition()
        self.pending = {}
        self.jobs = {}
        self.clients = {}
        self.counter = itertools.count()
        for number in range(workers):
            threading.Thread(
                target=self.worker, name=f"preview-worker-{number}", daemon=True
            ).start()
        if reserve_interactive:
            threading.Thread(
                target=self.worker, args=(True,), name="preview-interactive", daemon=True
            ).start()

    def focus(self, client, ids):
        with self.condition:
            self.clients.pop(client, None)
            self.clients[client] = set(ids)
            while len(self.clients) > 64:
                self.clients.pop(next(iter(self.clients)))
            self.condition.notify_all()

    def active_rank(self, job):
        return min(
            (
                rank
                for client, rank in job["owners"].items()
                if client not in self.clients or job["file_id"] in self.clients[client]
            ),
            default=None,
        )

    def wanted(self, key):
        with self.condition:
            job = self.jobs.get(key)
            return job is not None and self.active_rank(job) is not None

    def submit(self, key, file_id, task, client=None, interactive=False, priority=2):
        evicted = None
        # 鼠标划过和自动缩略图不能占用用户明确打开的预览的优先级。
        rank = (not interactive, priority)
        with self.condition:
            if key in self.jobs:
                job = self.jobs[key]
                owners = job["owners"]
                owners[client] = min(owners.get(client, rank), rank)
                self.condition.notify_all()
                return job["future"]
            if len(self.pending) >= self.limit:
                candidates = []
                for queued, job in self.pending.items():
                    queued_rank = self.active_rank(job)
                    obsolete = queued_rank is None
                    if obsolete or (interactive and queued_rank[0]):
                        candidates.append(
                            (
                                obsolete,
                                queued_rank or (True, 0),
                                job["sequence"],
                                queued,
                            )
                        )
                if not candidates:
                    raise PreviewBusy("预览队列繁忙，稍后自动重试")
                *_, victim = max(candidates)
                evicted = self.pending.pop(victim)["future"]
                del self.jobs[victim]
            future = Future()
            job = {
                "future": future,
                "task": task,
                "owners": {client: rank},
                "file_id": file_id,
                "sequence": next(self.counter),
            }
            self.jobs[key] = self.pending[key] = job
            self.condition.notify_all()
        if evicted is not None and evicted.set_running_or_notify_cancel():
            # Future 的回调可能提交其他任务，在队列锁之外通知。
            evicted.set_exception(PreviewBusy("已为新的预览请求让位"))
        return future

    def worker(self, interactive_only=False):
        while True:
            with self.condition:
                while True:
                    candidates = [
                        (key, rank)
                        for key, job in self.pending.items()
                        if ((rank := self.active_rank(job)) is not None and not rank[0])
                        or not interactive_only
                    ]
                    if candidates:
                        break
                    self.condition.wait()
                key, wanted_rank = min(
                    candidates,
                    # 先释放没有客户端等待的请求，再按有效优先级选任务。
                    key=lambda item: (
                        item[1] is not None,
                        item[1] or (False, 0),
                        self.pending[item[0]]["sequence"],
                    ),
                )
                job = self.pending.pop(key)
            future = job["future"]
            if not future.set_running_or_notify_cancel():
                with self.condition:
                    self.jobs.pop(key, None)
                continue
            error = None
            try:
                if wanted_rank is None:
                    raise PreviewBusy("已取消离开可见区域的预览")
                result = job["task"]()
            except Exception as exc:
                error = exc
            finally:
                with self.condition:
                    self.jobs.pop(key, None)
            if error is None:
                future.set_result(result)
            else:
                future.set_exception(error)


PREVIEWS = PreviewJobs(reserve_interactive=True)
