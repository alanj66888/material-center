import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

from PIL import Image
import pytest

import server
from desktop.ai_organizer import Organizer
from desktop.ai_queue import OrganizerQueue
from desktop.ai_team_cache import SharedSuggestions, TEAM_DIRECTORY
from library_features import LibraryFeatures


@contextmanager
def gateway(*, wait=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers["Authorization"], request))
            if wait:
                started, release = wait
                started.set()
                release.wait(10)
            if request["model"] == "redirect":
                self.send_response(307)
                self.send_header("Location", "/another")
                self.end_headers()
                return
            if request["model"] == "reject":
                self.send_response(401)
                self.end_headers()
                return
            if request["model"] == "uncertain":
                payload = b"missing model response"
            else:
                payload = json.dumps({"choices": [{"message": {"content": json.dumps({"tags": ["风景", "山水"]})}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as receiver:
        thread = Thread(target=receiver.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{receiver.server_port}/v1", requests
        finally:
            receiver.shutdown()
            thread.join()


def test_budget_dedup_and_reviewed_shared_labels(tmp_path, monkeypatch):
    data = tmp_path / "索引"
    monkeypatch.setattr(server, "DATA", data)
    server.initialize()
    source = tmp_path / "素材"
    source.mkdir()
    for name, color in (("主体", "red"), ("重复", "red"), ("另一个", "green"), ("无封面", "blue")):
        Image.new("RGB", (801, 505), color).save(source / f"{name}.png")
    (source / "说明.txt").write_text("仅测试", encoding="utf-8")
    server.scan(source)
    with server.db() as database:
        rows = {row["name"]: dict(row) for row in database.execute("SELECT * FROM files")}
        first = rows["主体.png"]
        features = LibraryFeatures(database)
        features.enable(first["root"])
        features.set_tags([(first["id"], ["人工标签"], None)])
    media = server.MediaSupport(data)
    for name in ("主体.png", "重复.png", "另一个.png"):
        media.poster(rows[name], grid=True)

    def cached(row):
        target = media.poster_path(row, grid=True)
        return target if target.exists() else None

    service = SimpleNamespace(backend=server, cached_poster_path=cached)
    organizer = Organizer(service, data)
    targets = [{"id": rows[name]["id"], "path": rows[name]["path"]}
               for name in ("主体.png", "重复.png", "另一个.png", "无封面.png", "说明.txt")]
    with gateway() as (endpoint, sent):
        estimate = organizer.prepare(endpoint, "fixture", targets, 1)
        assert (estimate["calls"], estimate["distinct_posters"], estimate["deferred_assets"]) == (1, 2, 1)
        assert (estimate["missing"], estimate["unsupported"]) == (1, 1)
        assert not sent
        reply = organizer.run(estimate["plan"], "fixture-token")
        assert reply["attempted"] == len(sent) == 1
        assert [item["name"] for item in reply["suggestions"]] == ["主体.png", "重复.png"]
        path, authorization, body = sent[0]
        assert path == "/v1/chat/completions" and authorization == "Bearer fixture-token"
        assert str(source) not in json.dumps(body, ensure_ascii=False)
        encoded = body["messages"][0]["content"][1]["image_url"]["url"].split(",", 1)[1]
        with Image.open(BytesIO(base64.b64decode(encoded))) as image:
            assert max(image.size) == 320
        with server.db() as database:
            assert database.execute("SELECT tags FROM files WHERE id=?", (first["id"],)).fetchone()[0] == "人工标签"
        with pytest.raises(ValueError, match="已经执行"):
            organizer.run(estimate["plan"], "fixture-token")
        assert organizer.apply(estimate["plan"], {str(first["id"]): ["风景"]}) == {"applied": 1, "errors": []}
        with server.db() as database:
            added = database.execute("SELECT tags FROM files WHERE id=?", (first["id"],)).fetchone()[0]
            assert set(added.split(", ")) == {"风景", "人工标签"}
            assert "山水" not in added
        with monkeypatch.context() as peer:
            peer.setattr(server, "DATA", tmp_path / "同事索引")
            server.initialize()
            server.scan(source)
            with server.db() as database:
                features = LibraryFeatures(database)
                features.synchronize(features.roots()[0])
                tracked = dict(database.execute("SELECT name,tags FROM files"))
                assert set(tracked["主体.png"].split(", ")) == {"风景", "人工标签"}
                assert tracked["重复.png"] == ""

        restarted = Organizer(service, data)
        cached_only = restarted.prepare(endpoint, "fixture", targets, 0)
        assert cached_only["cached_assets"] == 2 and cached_only["calls"] == 0
        assert restarted.run(cached_only["plan"], "")["attempted"] == 0 and len(sent) == 1
        with server.db() as database:
            database.execute("UPDATE files SET modified=modified+1 WHERE id=?", (first["id"],))
        with pytest.raises(ValueError, match="改名或替换"):
            restarted.apply(cached_only["plan"], {str(first["id"]): ["山水"]})

        redirect = restarted.prepare(endpoint, "redirect", targets, 2)
        stopped = restarted.run(redirect["plan"], "fixture-token")
        assert stopped["attempted"] == 1 and len(sent) == 2 and sent[-1][0] == "/v1/chat/completions"
        assert stopped["errors"] == ["模型接口返回 HTTP 307"]
        cancelled = restarted.prepare(endpoint, "cancelled", targets, 2)
        restarted.cancel(cancelled["plan"])
        assert restarted.run(cancelled["plan"], "")["attempted"] == 0 and len(sent) == 2
        assert b"fixture-token" not in Path(data / "ai-suggestions.sqlite3").read_bytes()


def shared_clients(tmp_path, monkeypatch, source=None):
    if source is None:
        source = tmp_path / "共享素材"
        source.mkdir()
    Image.new("RGB", (801, 505), "red").save(source / "测试.png")
    clients = []
    for name in ("甲", "乙"):
        data = tmp_path / name
        with monkeypatch.context() as config:
            config.setattr(server, "DATA", data)
            server.initialize()
            server.scan(source)
        with server.db(data) as database:
            row = dict(database.execute("SELECT * FROM files").fetchone())
            LibraryFeatures(database).enable(row["root"])
        media = server.MediaSupport(data)
        media.poster(row, grid=True)
        backend = SimpleNamespace(db=lambda data=data: server.db(data))
        service = SimpleNamespace(backend=backend, cached_poster_path=lambda row, media=media: media.poster_path(row, grid=True))
        clients.append((Organizer(service, data), [{"id": row["id"], "path": row["path"]}]))
    return source, clients


def test_folder_queue_resumes_budget_and_review_across_restarts(tmp_path, monkeypatch):
    data = tmp_path / "索引"
    monkeypatch.setattr(server, "DATA", data)
    monkeypatch.setattr("desktop.ai_queue.PAGE_SIZE", 2)
    server.initialize()
    source = tmp_path / "素材"
    images = (
        ("目标/重叠.png", "red"), ("目标/子目录/重复.png", "red"),
        ("目标/子目录/备用.png", "green"), ("目标/无封面.png", "blue"),
        ("目标副本/不属于该目录.png", "yellow"),
    )
    for name, color in images:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (500, 260), color).save(path)
    server.scan(source)
    with server.db() as database:
        rows = {row["name"]: dict(row) for row in database.execute("SELECT * FROM files")}
    media = server.MediaSupport(data)
    for name, row in rows.items():
        if name != "无封面.png":
            media.poster(row, grid=True)
    service = SimpleNamespace(backend=server, cached_poster_path=lambda row: media.poster_path(row, grid=True))

    with gateway() as (endpoint, requests):
        queue = OrganizerQueue(service, data)
        job = queue.create(str(source), "目标", endpoint, "fixture", 1, False)
        identifier = job["id"]
        assert job["total"] == 4 and not requests
        report = queue.run(identifier, "fixture-token", approved_budget=1)
        assert report["scan_complete"] and report["scanned"] == 4 and len(requests) == report["spent"] == 1
        assert report["items"]["missing"] == report["items"]["budget"] == 1

        queue = OrganizerQueue(service, data)
        assert queue.list()["jobs"][0]["id"] == identifier
        first_page = queue.review(identifier)["suggestions"]
        with server.db() as database:
            assert not database.execute("SELECT tags FROM files WHERE tags<>''").fetchall()
            database.execute("UPDATE files SET modified=modified+1 WHERE id=?", (first_page[0]["id"],))
        selected = {str(row["id"]): ["风景"] for row in first_page}
        applied = queue.apply(identifier, selected)
        assert applied["changed"] == 1 and applied["applied"] == len(first_page) - 1

        with pytest.raises(ValueError, match="不能低于"):
            queue.set_budget(identifier, 0)
        queue.set_budget(identifier, 3)
        with pytest.raises(ValueError, match="重新确认"):
            queue.run(identifier, "fixture-token", approved_budget=1)
        media.poster(rows["无封面.png"], grid=True)
        report = queue.run(identifier, "fixture-token", retry=True, approved_budget=3)
        assert report["scan_complete"] and len(requests) == report["spent"] == 3
        assert not report["items"].get("missing") and not report["items"].get("budget")
        rest = queue.review(identifier)["suggestions"]
        assert len(rest) >= 2 and all("不属于" not in row["name"] for row in rest)
        assert queue.apply(identifier, {str(row["id"]): [] for row in rest}, discard=True)["skipped"] == len(rest)
        assert not queue.review(identifier)["suggestions"]
        assert b"fixture-token" not in (data / "ai-suggestions.sqlite3").read_bytes()


def test_queue_pause_and_recovery_keep_preflight_budget_reserved(tmp_path, monkeypatch):
    data = tmp_path / "索引"
    monkeypatch.setattr(server, "DATA", data)
    server.initialize()
    source = tmp_path / "剪辑"
    source.mkdir()
    for index, color in enumerate(("red", "green", "blue")):
        Image.new("RGB", (200, 140), color).save(source / f"{index}.png")
    server.scan(source)
    media = server.MediaSupport(data)
    with server.db() as database:
        rows = [dict(row) for row in database.execute("SELECT * FROM files ORDER BY id")]
    for row in rows:
        media.poster(row, grid=True)
    service = SimpleNamespace(backend=server, cached_poster_path=lambda row: media.poster_path(row, grid=True))
    started, release = Event(), Event()
    with gateway(wait=(started, release)) as (endpoint, requests):
        queue = OrganizerQueue(service, data)
        job = queue.create(str(source), "", endpoint, "fixture", 3, False)
        identifier = job["id"]
        with ThreadPoolExecutor(max_workers=1) as worker:
            running = worker.submit(queue.run, identifier, "fixture-token")
            assert started.wait(5)
            assert queue.status(identifier)["spent"] == 1
            peer = OrganizerQueue(service, data)
            with pytest.raises(ValueError, match="已有 AI 任务"):
                peer.run(identifier, "fixture-token")
            queue.pause(identifier)
            release.set()
            report = running.result(timeout=5)
        assert len(requests) == 1 and not report["running"]
        assert report["items"] == {"review": 1, "todo": 2}

        # 模拟已预扣、但进程在结果落盘前退出。恢复时只调用另外一张。
        fingerprint = peer.engine.cache_key(job["endpoint"], job["model"], peer.engine.poster(rows[1]))
        assert peer.reserve(identifier, fingerprint)
        assert not peer.reserve(identifier, fingerprint)
        restarted = OrganizerQueue(service, data)
        report = restarted.run(identifier, "fixture-token", retry=True)
        assert report["spent"] == 3 and len(requests) == 2
        assert report["items"] == {"review": 2, "uncertain": 1}
        cache_only = restarted.create(str(source), "", endpoint, "fixture", 0, False)
        assert restarted.run(cache_only["id"], "")["items"] == {"budget": 1, "review": 2}
        assert len(requests) == 2


def test_shared_models_use_one_paid_request_from_two_confirmed_plans(tmp_path, monkeypatch):
    source, ((first, a), (second, b)) = shared_clients(tmp_path, monkeypatch)
    started, release = Event(), Event()
    with gateway(wait=(started, release)) as (endpoint, sent):
        a_plan = first.prepare(endpoint, "fixture", a, 1, share=True)
        b_plan = second.prepare(endpoint, "fixture", b, 1, share=True)
        assert a_plan["calls"] == b_plan["calls"] == 1 and not sent
        directory = source / ".material-center" / TEAM_DIRECTORY
        assert not directory.exists()
        with ThreadPoolExecutor(max_workers=1) as executor:
            generating = executor.submit(first.run, a_plan["plan"], "test-token")
            try:
                assert started.wait(6)
                competing = second.run(b_plan["plan"], "test-token")
                assert competing["attempted"] == 0 and competing["team_waiting_assets"] == 1
            finally:
                release.set()
            assert generating.result(8)["attempted"] == 1
        new_plan = second.prepare(endpoint, "fixture", b, 0, share=True)
        assert new_plan["calls"] == 0 and new_plan["team_cached_assets"] == 1
        assert second.run(new_plan["plan"], "")["suggestions"][0]["tags"] == ["风景", "山水"]
        assert len(sent) == 1
        files = list(directory.glob("*/*/result.json"))
        assert len(files) == 1 and json.loads(files[0].read_text(encoding="utf-8")) == {
            "schema": 1, "tags": ["风景", "山水"],
        }
        for index in ("甲", "乙"):
            with server.db(tmp_path / index) as database:
                assert database.execute("SELECT tags FROM files").fetchone()[0] == ""


def test_shared_reuse_pauses_on_unconfirmed_billing_and_repairs_known_results(tmp_path, monkeypatch):
    from unittest.mock import patch

    source, ((first, a), (second, b)) = shared_clients(tmp_path, monkeypatch)
    with gateway() as (endpoint, sent):
        rejected = first.prepare(endpoint, "reject", a, 1, share=True)
        assert first.run(rejected["plan"], "bad-token")["errors"] == ["模型接口返回 HTTP 401"]
        assert second.prepare(endpoint, "reject", b, 1, share=True)["calls"] == 1

        uncertain = first.prepare(endpoint, "uncertain", a, 1, share=True)
        assert first.run(uncertain["plan"], "")["attempted"] == 1
        blocked = second.prepare(endpoint, "uncertain", b, 1, share=True)
        assert blocked["calls"] == 0 and blocked["team_waiting_assets"] == 1
        assert second.run(blocked["plan"], "")["attempted"] == 0

        preflight = first.prepare(endpoint, "recover", a, 1, share=True)
        with patch.object(SharedSuggestions, "publish", side_effect=OSError("模拟共享盘写入失败")):
            result = first.run(preflight["plan"], "")
        assert result["attempted"] == 1 and result["errors"] and result["suggestions"]
        assert second.prepare(endpoint, "recover", b, 1, share=True)["team_waiting_assets"] == 1
        repaired = Organizer(first.service, tmp_path / "甲")
        result = repaired.prepare(endpoint, "recover", a, 0, share=True)
        assert result["cached_assets"] == 1
        assert repaired.run(result["plan"], "")["attempted"] == 0
        assert second.prepare(endpoint, "recover", b, 0, share=True)["team_cached_assets"] == 1

        existing = first.prepare(endpoint, "existing", a, 1)
        assert first.run(existing["plan"], "")["attempted"] == 1
        publish = first.prepare(endpoint, "existing", a, 0, share=True)
        assert first.run(publish["plan"], "")["attempted"] == 0
        assert second.prepare(endpoint, "existing", b, 0, share=True)["team_cached_assets"] == 1

        offline = first.prepare(endpoint, "offline", a, 1, share=True)
        source.rename(tmp_path / "临时离线")
        result = first.run(offline["plan"], "")
        assert result["attempted"] == 0 and result["team_waiting_assets"] == 1
        assert len(sent) == 4
