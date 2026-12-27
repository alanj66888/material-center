from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from scan_jobs import ScanJobs


@pytest.mark.parametrize("failure", [False, True])
def test_scan_status_waits_for_completion_without_blocking_other_readers(monkeypatch, failure):
    scans = ScanJobs()
    finish = Event()
    published = Event()
    waiting = Event()
    original_wait = scans.condition.wait

    def wait(timeout=None):
        waiting.set()
        return original_wait(timeout)

    def scan(path, progress, folder):
        progress(files=3, phase="publishing")
        published.set()
        assert finish.wait(5)
        if failure:
            raise OSError("共享目录断开")
        return 3

    identifier = scans.start("共享目录", scan)["id"]
    assert published.wait(2)
    assert scans.status(identifier, wait=0.01)["running"]
    monkeypatch.setattr(scans.condition, "wait", wait)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(scans.status, identifier, wait=5)
        try:
            assert waiting.wait(2)
            progress = scans.status(identifier)
            assert progress["running"] and progress["files"] == 3
            assert not pending.done()
        finally:
            finish.set()
        result = pending.result(timeout=2)

    assert not result["running"] and result["phase"] == ("failed" if failure else "done")
    assert result["error"] == ("共享目录断开" if failure else "")
    scans.start("另一目录", lambda *args, **kwargs: 0)
    assert scans.status(identifier, wait=0.1) == result
