"""每个共享目录的后台核对独立运行。"""

from concurrent.futures import Future
from dataclasses import dataclass, field
import threading
import time


@dataclass
class SyncJob:
    action: object
    force: bool
    future: Future = field(default_factory=Future)
    followup: "SyncJob | None" = None
    queued_at: float = field(default_factory=time.monotonic)


class SyncJobs:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}
        self.closed = False

    def submit(self, key, action, *, force=False):
        with self.lock:
            if self.closed:
                raise RuntimeError("素材库服务已关闭")
            job = self.active.get(key)
            if job is not None:
                if not force or job.force:
                    return job
                # 手动核对接在正在进行的普通检查后，同一个目录始终只读一次。
                if job.followup is None:
                    job.followup = SyncJob(action, True)
                return job.followup
            job = self.active[key] = SyncJob(action, force)
            threading.Thread(target=self.run, args=(key, job), daemon=True).start()
            return job

    def run(self, key, job):
        while job is not None:
            with self.lock:
                if self.closed:
                    self.active.pop(key, None)
                    job.future.cancel()
                    return
                job.future.set_running_or_notify_cancel()
            result, failure = None, None
            try:
                result = job.action()
            except Exception as error:
                failure = error
            with self.lock:
                followup = job.followup if not self.closed else None
                if followup is None:
                    self.active.pop(key, None)
                else:
                    self.active[key] = followup
            if failure is None:
                job.future.set_result(result)
            else:
                job.future.set_exception(failure)
            job = followup

    def close(self):
        with self.lock:
            self.closed = True
            for job in self.active.values():
                if job.followup is not None:
                    job.followup.future.cancel()


def recycle_root_key(root):
    return root["path"], root["smb_address"], root["smb_location"]


class RecycleSnapshots:
    def __init__(self):
        self.lock = threading.Lock()
        self.epochs = {}
        self.rows = {}
        self.revision = 0

    def epoch(self, root_id):
        with self.lock:
            return self.epochs.get(root_id, 0)

    def publish(self, root, epoch, items, errors):
        root_id = root["id"]
        with self.lock:
            if epoch != self.epochs.get(root_id, 0):
                return None
            snapshot = (recycle_root_key(root), items, errors)
            changed = self.rows.get(root_id) != snapshot
            if changed:
                self.rows[root_id] = snapshot
                self.revision += 1
            return changed

    def invalidate(self, root_ids):
        with self.lock:
            for root_id in root_ids:
                self.epochs[root_id] = self.epochs.get(root_id, 0) + 1
                self.rows.pop(root_id, None)
            if root_ids:
                self.revision += 1

    def read(self, roots):
        items = []
        errors = []
        pending = []
        with self.lock:
            for root in roots:
                snapshot = self.rows.get(root["id"])
                if snapshot and snapshot[0] == recycle_root_key(root):
                    items.extend(snapshot[1])
                    errors.extend(snapshot[2])
                else:
                    pending.append(root["id"])
            revision = self.revision
        return {
            "items": sorted(items, key=lambda item: (-item["deleted"], item["id"])),
            "errors": errors,
            "pending_roots": pending,
            "trash_revision": revision,
        }

    def status(self, roots):
        count = 0
        loaded = not roots
        with self.lock:
            for root in roots:
                snapshot = self.rows.get(root["id"])
                if snapshot and snapshot[0] == recycle_root_key(root):
                    count += len(snapshot[1])
                    loaded = True
            return {"trash_count": count if loaded else None, "trash_revision": self.revision}
