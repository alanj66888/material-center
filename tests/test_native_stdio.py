import json
from contextlib import contextmanager, suppress
from pathlib import Path
from queue import Queue
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep

import server


@contextmanager
def stdio_service(data, *entry):
    repository = Path(__file__).resolve().parents[1]
    service = subprocess.Popen(
        [sys.executable, "-X", "utf8", *(entry or (str(repository / "desktop/winui_service.py"),)),
         "--data-dir", str(data)],
        cwd=repository, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8",
    )
    messages = Queue()

    def receive():
        for line in service.stdout:
            messages.put(json.loads(line))

    reader = Thread(target=receive, daemon=True)
    reader.start()
    try:
        assert messages.get(timeout=12)["ready"]
        yield service, messages
    finally:
        if service.poll() is None:
            with suppress(OSError):
                service.stdin.write('{"method":"shutdown"}\n')
                service.stdin.flush()
            try:
                service.wait(timeout=4)
            except subprocess.TimeoutExpired:
                service.kill()
                service.wait(timeout=4)
        reader.join(timeout=2)
        service.stdin.close()
        service.stdout.close()


def request(service, serial, method, **parameters):
    service.stdin.write(json.dumps({"id": serial, "method": method, "params": parameters}) + "\n")
    service.stdin.flush()


def index_sample(tmp_path, monkeypatch, name, contents):
    data = tmp_path / "索引"
    source = tmp_path / "素材"
    source.mkdir()
    sample = source / name
    sample.write_bytes(contents)
    monkeypatch.setattr(server, "DATA", data)
    server.initialize()
    server.scan(source)
    with server.db() as connection:
        asset = dict(connection.execute("SELECT id,path,root FROM files WHERE name=?", (name,)).fetchone())
    return data, asset


def test_cold_stdio_service_renders_mesh_without_a_followup_request(tmp_path, monkeypatch):
    data, asset = index_sample(tmp_path, monkeypatch, "三角形.obj", b"v 0 0 0\nv 0 1 0\nv 1 0 0\nf 1 2 3\n")
    with stdio_service(data) as (service, messages):
        request(service, 1, "poster", **asset, interactive=True)
        # 父进程保持输入管道打开，也不发送第二条请求。
        reply = messages.get(timeout=6)
        assert reply["id"] == 1 and Path(reply["result"]["path"]).is_file()


def test_media_source_can_open_while_preview_requests_wait_for_nas(tmp_path, monkeypatch):
    data, asset = index_sample(tmp_path, monkeypatch, "样片.mp4", b"video")
    blocked = tmp_path / "等待中的请求"
    blocked.mkdir()
    entry = '''
import sys
from pathlib import Path
from threading import Event
from desktop import winui_service

blocked = Path(sys.argv.pop(1))
release = Event()
dispatch = winui_service.Bridge.dispatch

def simulate_nas(self, method, parameters):
    if method == "metadata":
        (blocked / str(parameters["fixture_id"])).touch()
        release.wait(8)
        return {}
    if method == "stream-status" and parameters.get("fixture_release"):
        release.set()
        return {}
    return dispatch(self, method, parameters)

winui_service.Bridge.dispatch = simulate_nas
winui_service.main()
'''
    with stdio_service(data, "-c", entry, str(blocked)) as (service, messages):
        try:
            for serial in range(8):
                request(service, serial, "metadata", fixture_id=serial)
            deadline = monotonic() + 3
            while len(list(blocked.iterdir())) != 8 and monotonic() < deadline:
                sleep(0.01)
            assert len(list(blocked.iterdir())) == 8
            request(service, 8, "source", **asset, media_only=True)
            reply = messages.get(timeout=1.5)
            assert reply == {"id": 8, "result": {"path": asset["path"]}}
        finally:
            request(service, 9, "stream-status", fixture_release=True)


def test_switching_video_does_not_wait_for_previous_stream_file_cleanup(tmp_path, monkeypatch):
    data, asset = index_sample(tmp_path, monkeypatch, "下一条.mp4", b"video")
    gate = tmp_path / "允许清理"
    cleaning = tmp_path / "正在清理"
    entry = '''
from contextlib import nullcontext
from pathlib import Path
from time import monotonic, sleep
import sys
from desktop import winui_service
from desktop.playback_streams import Stream

temporary = Path(sys.argv.pop(1))
gate = temporary / "允许清理"
cleaning = temporary / "正在清理"
dispatch = winui_service.Bridge.dispatch
unlink = Path.unlink

def slow_unlink(path, *args, **kwargs):
    if path.name == "winui-retired-fixture-000000.ts":
        cleaning.touch()
        deadline = monotonic() + 8
        while not gate.exists() and monotonic() < deadline:
            sleep(0.01)
    return unlink(path, *args, **kwargs)

def with_retired_stream(self, method, parameters):
    if method == "fixture-retired-stream":
        streams = self.service.streams
        stream = Stream(temporary, "retired-fixture", "stream-encode", nullcontext(), 1000,
                        done=True, ready=True)
        segment = temporary / f"{stream.prefix}-000000.ts"
        segment.touch()
        lease = "retired-lease"
        stream.users.add(lease)
        with streams.lock:
            streams.streams[temporary, stream.mode, stream.offset_ms] = stream
            streams.leases[lease] = stream
        return {"lease": lease, "segment": str(segment)}
    return dispatch(self, method, parameters)

Path.unlink = slow_unlink
winui_service.Bridge.dispatch = with_retired_stream
winui_service.main()
'''
    with stdio_service(data, "-c", entry, str(tmp_path)) as (service, messages):
        request(service, 1, "fixture-retired-stream")
        fixture = messages.get(timeout=2)["result"]
        request(service, 2, "stream-release", lease=fixture["lease"])
        try:
            deadline = monotonic() + 3
            while not cleaning.exists() and monotonic() < deadline:
                sleep(0.01)
            assert cleaning.is_file()
            request(service, 3, "source", **asset, media_only=True)
            request(service, 4, "stream-status", lease=fixture["lease"])
            replies = {}
            for _ in range(2):
                reply = messages.get(timeout=1.5)
                replies[reply["id"]] = reply["result"]
            assert replies[3] == {"path": asset["path"]}
            assert replies[4]["active"] is False
            assert Path(fixture["segment"]).is_file()
        finally:
            gate.touch()
        assert messages.get(timeout=3) == {"id": 2, "result": {"ok": True}}
        assert not Path(fixture["segment"]).exists()
