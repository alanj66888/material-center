from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import select
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic, sleep

from PIL import Image
import pytest

from desktop.ai_assistant import Assistant, SCHEMA
from desktop import assistant_subtitles, duplicate_assets
from desktop.winui_service import Bridge
from library_features import LibraryFeatures


def call(name, **arguments):
    return {"tool_calls": [{
        "id": "call_" + name, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }]}


def sse(delta=None, reason=None, usage=None):
    choices = [] if usage else [{"index": 0, "delta": delta or {}, "finish_reason": reason}]
    event = {"choices": choices, "usage": usage}
    return ("data: " + json.dumps(event, ensure_ascii=False) + "\r\n\r\n").encode("utf-8")


class StreamFixture:
    def __init__(self, *frames, detached=None):
        self.frames = frames
        self.detached = detached

    def send(self, handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.end_headers()
        try:
            for frame in self.frames:
                if callable(frame):
                    frame()
                else:
                    handler.wfile.write(frame)
                    handler.wfile.flush()
            if self.detached is not None:
                ready, _, _ = select.select([handler.connection], [], [], 5)
                if ready and not handler.connection.recv(1):
                    self.detached.set()
        except (OSError, ConnectionError):
            pass


@contextmanager
def model(responses, sizes=None, *, model_ids=None, lookups=None, authorizations=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if model_ids is None:
                self.send_error(404)
                return
            if lookups is not None:
                lookups.append((self.path, self.headers.get("Authorization")))
            self.write_body({"data": [{"id": identifier} for identifier in model_ids]})

        def do_POST(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            if sizes is not None:
                sizes.append(len(payload))
            requests.append(json.loads(payload))
            if authorizations is not None:
                authorizations.append(self.headers.get("Authorization"))
            index = len(requests) - 1
            message = responses[index] if index < len(responses) else {"content": "已完成查询。"}
            if callable(message):
                message = message()
            if isinstance(message, StreamFixture):
                message.send(self)
                return
            message = dict(message)
            usage = message.pop("_usage", None)
            if status := message.pop("_http", None):
                self.write_body(message, status=status)
            else:
                self.write_body({"choices": [{"message": message}], "usage": usage})

        def write_body(self, value, status=200):
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests
        finally:
            server.shutdown()
            thread.join()


def library(bridge, source, names):
    source.mkdir()
    for name in names:
        Image.new("RGB", (40, 30), "blue").save(source / (name + ".png"))
    service = bridge.service
    service.backend.scan(source)
    with service.backend.db() as db:
        return db.execute("SELECT id FROM roots WHERE path=?", (str(source),)).fetchone()[0]


def test_history_search_migrates_legacy_turns_supports_literal_text_and_exact_jump(tmp_path):
    data = tmp_path / "索引"
    data.mkdir()
    path = data / "ai-assistant.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        db.execute("UPDATE conversations SET title=? WHERE id='default'", ("最早的策划对话",))
        db.execute("ALTER TABLE turns ADD COLUMN conversation TEXT NOT NULL DEFAULT 'default'")
        db.execute("INSERT INTO conversations(id,title,draft) VALUES(?,?,?)", ("project", "另一个项目", "保留我的草稿"))
        plan = {"operation": "append_tags", "value": ['初审 "入围"'], "count": 1, "scope": "原素材",
                "sample": [{"name": "相机 C4080.MP4"}]}
        db.execute("INSERT INTO plans VALUES('plan','ready',?,NULL)", (json.dumps(plan, ensure_ascii=False),))
        first = db.execute("""INSERT INTO turns(user,reply,calls,results,plans)
            VALUES(?,?,0,?,?)""", ("第一次处理的素材", "这一段的镜头在 45 秒后",
                json.dumps([{"scope": "match1", "sample": [{"name": "澄碧湖的夜景.mov"}]}], ensure_ascii=False),
                '["plan"]')).lastrowid
        db.executemany("INSERT INTO turns(user,reply,calls,results,plans) VALUES(?,'',0,'[]','[]')",
                       ((f"通用记录 {i}",) for i in range(73)))
        db.execute("INSERT INTO turns(user,reply,calls,results,plans,conversation) VALUES(?,?,0,'[]','[]','project')",
                   ("另一段夜景素材", "当前项目的回复"))
    bridge = Bridge(data)
    try:
        def search(query, **kwargs):
            return bridge.dispatch("assistant-history-search", {"query": query, **kwargs})

        assert search("策划对话")["results"][0]["turn"] is None
        for term, source in (("45 秒", "助手回复"), ('"入围"', "整理方案"), ("c4080.mp4", "素材结果"),
                             ("澄碧湖", "素材结果"), ("第一次", "你的消息")):
            hit, = search(term)["results"]
            assert hit["turn"] == first and hit["source"] == source
            assert hit["match"].casefold() == term.casefold()
        assert [item["conversation"] for item in search("夜景")["results"]] == ["project", "default"]
        assert search("夜景", conversation="project")["results"][0]["conversation"] == "project"
        assert search("不存在 \" AND \"")["results"] == []

        pages = []
        offset = 0
        while offset is not None:
            found = search("通用记录", offset=offset)
            pages.extend(hit["turn"] for hit in found["results"])
            offset = found["next"]
        assert len(pages) == len(set(pages)) == 73 and pages == sorted(pages, reverse=True)

        bridge.dispatch("assistant-conversation", {"action": "select", "conversation": "project"})
        history = bridge.dispatch("assistant-state", {"anchor": first, "conversation": "default"})
        assert history["turns"][0]["id"] == first and history["newer"] and not history["older"]
        assert history["turns"][0]["plans"][0]["value"] == ['初审 "入围"']
        next_page = bridge.dispatch("assistant-state", {"after": history["turns"][-1]["id"], "conversation": "default"})
        assert len(next_page["turns"]) == 32 and next_page["turns"][0]["id"] > history["turns"][-1]["id"]
        assert bridge.dispatch("assistant-state", {})["conversation"]["draft"] == "保留我的草稿"
        with pytest.raises(ValueError, match="找不到这条历史消息"):
            bridge.dispatch("assistant-state", {"anchor": first, "conversation": "project"})
        bridge.dispatch("assistant-conversation", {"action": "rename", "conversation": "project", "text": "新标题"})
        assert search("另一个项目")["results"] == [] and search("新标题")["results"][0]["turn"] is None

        # 正在生成的回复在完成之前不会进入历史检索。
        with bridge.assistant.worker() as acquired:
            assert acquired
            with bridge.assistant.connect() as db:
                running = db.execute("""INSERT INTO turns(user,reply,calls,results,plans,status)
                    VALUES('问进度','流式临时文字',1,'[]','[]','running')""").lastrowid
            assert search("流式临时文字")["results"] == []
            with bridge.assistant.connect() as db:
                db.execute("UPDATE turns SET status='complete' WHERE id=?", (running,))
            assert search("流式临时文字")["results"][0]["turn"] == running
    finally:
        bridge.close()


def wait_for_partial(bridge, text):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        active = bridge.dispatch("assistant-progress", {})
        if active.get("partial_reply") == text:
            return active
        sleep(0.025)
    pytest.fail("没有在模型结束响应前看到预期回复")


def test_streamed_tool_arguments_and_live_answer_preserve_usage(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    release = Event()
    try:
        root = library(bridge, tmp_path / "素材", ("澄碧湖", "其他"))
        tools = StreamFixture(
            sse({"tool_calls": [{"index": 0, "id": "search", "type": "function",
                                 "function": {"name": "search_assets", "arguments": '{"keyword":"澄'}}]}),
            sse({"tool_calls": [{"index": 0, "function": {"arguments": '碧湖"}'}}]}),
            sse(reason="tool_calls"), sse(usage={"prompt_tokens": 30, "completion_tokens": 11}), b"data: [DONE]\n\n",
        )
        first = sse({"content": "找到了澄碧湖"})
        split = first.index("找".encode("utf-8")) + 1
        output = StreamFixture(first[:split], first[split:], lambda: release.wait(6),
                               sse({"content": "的一件素材。"}, reason="stop"),
                               sse(usage={"prompt_tokens": 45, "completion_tokens": 9,
                                          "prompt_tokens_details": {"cached_tokens": 32}}), b"data: [DONE]\n\n")
        with model([tools, output]) as (endpoint, requests), ThreadPoolExecutor() as executor:
            queued = executor.submit(bridge.dispatch, "assistant-run", {"text": "找澄碧湖",
                "endpoint": endpoint, "model": "fixture", "context": {"query": {"root": str(root), "recursive": "1"}}})
            try:
                active = wait_for_partial(bridge, "找到了澄碧湖")
                assert active["results"] == [{"scope": "match1", "count": 1}]
                assert not queued.done()
            finally:
                release.set()
            final = queued.result(timeout=5)
            assert final["reply"] == "找到了澄碧湖的一件素材。"
            assert final["usage"] == {"input_tokens": 75, "output_tokens": 20, "cached_input_tokens": 32, "reported_calls": 2}
            assert [request["stream"] for request in requests] == [True, True]
            assert requests[-1]["messages"][-1]["tool_call_id"] == "search"
    finally:
        release.set()
        bridge.close()


def test_stop_disconnects_silent_stream_and_preserves_visible_text(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    disconnected = Event()
    try:
        stream = StreamFixture(sse({"content": "这是已经显示的部分。"}), detached=disconnected)
        with model([stream]) as (endpoint, requests), ThreadPoolExecutor() as executor:
            queued = executor.submit(bridge.dispatch, "assistant-run", {
                "text": "写整理建议", "endpoint": endpoint, "model": "fixture"})
            active = wait_for_partial(bridge, "这是已经显示的部分。")
            bridge.dispatch("assistant-cancel", {"turn_id": active["id"]})
            result = queued.result(timeout=2)
            assert result["status"] == "stopped" and result["reply"].startswith("这是已经显示的部分。")
            assert disconnected.wait(2)
            assert len(requests) == 1
            assert bridge.dispatch("assistant-state", {})["turns"][-1]["reply"] == result["reply"]
    finally:
        bridge.close()


def test_rejected_stream_switches_to_buffered_and_truncated_tools_do_not_run(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    try:
        rejection = {"_http": 422, "error": {"message": "stream is unsupported", "param": "stream"}}
        with model([rejection, {"content": "整段回复"}]) as (endpoint, requests):
            result = bridge.dispatch("assistant-run", {"text": "回复问题", "endpoint": endpoint, "model": "fixture"})
            assert result["reply"] == "整段回复" and result["calls"] == 1
            assert requests[0]["stream"] and "stream" not in requests[1]
        cut = StreamFixture(sse({"tool_calls": [{"index": 0, "id": "incomplete",
            "function": {"name": "inventory", "arguments": "{}"}}]}))
        with model([cut]) as (endpoint, requests):
            stopped = bridge.dispatch("assistant-run", {"text": "统计", "endpoint": endpoint, "model": "fixture"})
            assert stopped["status"] == "failed" and stopped["steps"] == []
            assert len(requests) == 1
    finally:
        bridge.close()


def test_subtitle_search_indexes_only_matching_scope_and_reuses_unchanged_index(tmp_path, monkeypatch):
    source = tmp_path / "台词素材"
    source.mkdir()
    (source / "访谈.wav").write_bytes(b"wave fixture")
    (source / "访谈.srt").write_text(
        "1\n00:00:01,500 --> 00:00:02,900\n<b>澄碧湖</b>的夜景\n", encoding="utf-8-sig")
    translated = source / "访谈.wav.zh-CN.vtt"
    translated.write_text("WEBVTT\n\n00:04.100 --> 00:05.300 align:start\n再看澄碧湖的夜景\n", encoding="utf-8")
    (source / "其他.mp4").write_bytes(b"video fixture")
    (source / "其他.srt").write_text(
        "1\n00:00:02,000 --> 00:00:02,900\n澄碧湖的夜景\n", encoding="utf-8")
    bridge = Bridge(tmp_path / "索引")
    try:
        backend = bridge.service.backend
        backend.scan(source)
        with backend.db() as db:
            selection = dict(db.execute("SELECT * FROM files WHERE name='访谈.wav'").fetchone())
        context = {"query": {"root": str(selection["root"])}, "selection": [selection], "scope_mode": "selection"}
        turn = bridge.dispatch("assistant-run", {"text": "/台词 夜景", "context": context})
        assert turn["calls"] == 0
        match, = turn["results"]
        assert (match["scope"], match["count"], match["clips"]) == ("match1", 1, 2)
        parameters = {"turn": turn["id"], "scope": "match1"}
        page = bridge.dispatch("assistant-clips", parameters)
        assert [(row["name"], row["start_ms"], row["caption"]) for row in page["sample"]] == [
            ("访谈.wav", 1500, "澄碧湖的夜景"), ("访谈.wav", 4100, "再看澄碧湖的夜景"),
        ]
        assert bridge.dispatch("assistant-clip-asset", page["sample"][0])["id"] == selection["id"]
        assert bridge.dispatch("assistant-results", parameters)["total"] == 1
        with monkeypatch.context() as check:
            def no_fetch(_):
                pytest.fail("未变化的字幕应使用索引")

            check.setattr(assistant_subtitles, "read_subtitle", no_fetch)
            with model([call("find_transcript", keyword="澄碧湖"), {"content": "有两段匹配。"}]) as (endpoint, requests):
                repeat = bridge.dispatch("assistant-run",
                    {"text": "找澄碧湖的台词", "endpoint": endpoint, "model": "fixture", "context": context})
                assert repeat["results"][0]["clips"] == 2
                assert "澄碧湖的夜景" in json.dumps(requests[-1], ensure_ascii=False)
                assert str(source) not in json.dumps(requests, ensure_ascii=False)
        translated.write_text("WEBVTT\n\n00:06.000 --> 00:07.000\n白天改在湖边集合\n", encoding="utf-8")
        backend.scan(source)
        assert bridge.dispatch("assistant-clips", parameters)["total"] == 1
        updated = bridge.dispatch("assistant-run", {"text": "/台词 湖边集合", "context": context})
        assert updated["results"][0]["clips"] == 1
    finally:
        bridge.close()


@pytest.mark.parametrize("operation,requested", [
    ("append_tags", {"tags": ["候选"]}),
    ("remove_tags", {"tags": ["原标签"]}),
    ("rating", {"rating": 4}),
    ("favorite", {"favorite": True}),
])
def test_assistant_reverts_actual_changes_and_preserves_concurrent_edits(tmp_path, operation, requested):
    bridge = Bridge(tmp_path / "本机")
    coworker = Bridge(tmp_path / "同事")
    source = tmp_path / "素材库"
    try:
        root = library(bridge, source, ("不变", "有同事修改", "可撤销", "先排除"))
        backend = bridge.service.backend
        with backend.db() as db:
            rows = {row["name"]: dict(row) for row in db.execute("SELECT * FROM files")}
            ids = {name: row["id"] for name, row in rows.items()}
            fixed = ids["不变.png"]
            features = LibraryFeatures(db)
            features.enable(root)
            features.set_tags([(key, ["原标签"], None) for key in ids.values()])
            db.commit()
            features.set_rating(list(ids.values()), 2)
            if operation == "append_tags":
                features.set_tags([(fixed, ["候选"], None)], append=True)
            elif operation == "remove_tags":
                features.set_tags([(fixed, ["原标签"], None)], remove=True)
            elif operation == "rating":
                features.set_rating([fixed], 4)
            else:
                db.execute("UPDATE files SET favorite=1 WHERE id=?", (fixed,))
        coworker.service.backend.scan(source)
        selection = list(rows.values())
        with model([call("propose_change", operation=operation, target="selection", finish=True, **requested)]) as (endpoint, requests):
            plan = bridge.dispatch("assistant-run", {"text": "整理选择", "endpoint": endpoint, "model": "fixture",
                "context": {"selection": selection, "scope_mode": "selection"}})["plans"][0]
        assert len(requests) == 1
        applied = bridge.dispatch("assistant-review", {"plan": plan["id"], "approve": True})
        assert applied["undo_remaining"] == 3
        page = bridge.dispatch("assistant-plan-items", {"plan": plan["id"], "undo": True})
        assert page["total"] == 3 and fixed not in {entry["id"] for entry in page["sample"]}
        assert all(entry["change"]["before"] != entry["change"]["after"] for entry in page["sample"])

        # 用另一套索引写入共享事件，保留助手看到的本地旧数据。
        with coworker.service.backend.db() as db:
            remote = db.execute("SELECT id FROM files WHERE name='有同事修改.png'").fetchone()[0]
            if operation == "rating":
                LibraryFeatures(db).set_rating([remote], 5)
            elif operation != "favorite":
                LibraryFeatures(db).set_tags([(remote, ["同事补充"], None)], append=True)
            else:
                # 收藏只存本机。原素材被覆盖时也不能应用旧收藏状态。
                (source / "有同事修改.png").write_bytes(b"new version")
        result = bridge.dispatch("assistant-undo", {"plan": plan["id"], "excluded": [ids["先排除.png"]]})
        assert result == {"restored": 1, "remaining": 2, "conflicts": 1, "errors": []}
        after = bridge.dispatch("assistant-state", {})["turns"][-1]["plans"][0]
        assert (after["undo_remaining"], after["undone"]) == (2, 1)
        repeat = bridge.dispatch("assistant-undo", {"plan": plan["id"]})
        assert repeat == {"restored": 1, "remaining": 1, "conflicts": 1, "errors": []}
        assert bridge.dispatch("assistant-undo", {"plan": plan["id"]})["restored"] == 0
        with backend.db() as db:
            LibraryFeatures(db).synchronize(LibraryFeatures(db).root(root))
            current = {row["name"]: row for row in db.execute("SELECT * FROM files")}
            undone = current["可撤销.png"]
            assert (undone["tags"], undone["rating"], undone["favorite"]) == ("原标签", 2, 0)
            teammate = current["有同事修改.png"]
            if operation == "rating":
                assert teammate["rating"] == 5
            elif operation != "favorite":
                assert "同事补充" in teammate["tags"]
                assert ("候选" in teammate["tags"]) == (operation == "append_tags")
                assert ("原标签" in teammate["tags"]) == (operation == "append_tags")
            else:
                assert teammate["favorite"] == 1
    finally:
        coworker.close()
        bridge.close()


def test_assistant_reads_proposes_and_executes_only_after_review(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    source = tmp_path / "项目库"
    try:
        root = library(bridge, source, ("澄碧湖 航拍", "澄碧湖 夜景", "政务大厅"))
        scope = {"query": {"root": str(root), "recursive": "1"}}
        steps = [call("search_assets", keyword="澄碧湖", kind="image"),
                 call("propose_change", target="match1", operation="append_tags", tags=["航拍候选"], finish=True)]
        steps[0]["_usage"] = {"prompt_tokens": 600, "completion_tokens": 40}
        steps[1]["_usage"] = {"prompt_tokens": 800, "completion_tokens": 50,
                              "prompt_tokens_details": {"cached_tokens": 640}}
        with model(steps) as (endpoint, requests):
            response = bridge.dispatch("assistant-run", {
                "text": "找澄碧湖素材，加上航拍候选标签", "endpoint": endpoint, "model": "fixture",
                "api_key": "test-secret", "context": scope,
            })
            assert response["calls"] == len(requests) == 2
            assert response["usage"] == {"input_tokens": 1400, "output_tokens": 90,
                                         "cached_input_tokens": 640, "reported_calls": 2}
            assert response["results"][0]["count"] == 2
            assert str(source) not in json.dumps(requests, ensure_ascii=False)
            assert "image_url" not in json.dumps(requests)
            plan = response["plans"][0]
            assert plan["value"] == ["航拍候选"]
            assets = bridge.dispatch("assistant-plan-items", {"plan": plan["id"]})
            assert assets["total"] == 2
            with bridge.service.backend.db() as db:
                assert db.execute("SELECT COUNT(*) FROM files WHERE tags<>''").fetchone()[0] == 0
            page = bridge.dispatch("assistant-results", {"turn": response["id"], "scope": "match1"})
            assert page["total"] == 2 and len(page["sample"]) == 2
            approved = bridge.dispatch("assistant-review", {"plan": plan["id"], "approve": True})
            assert approved["status"] == "applied" and approved["result"]["count"] == 2
            assert bridge.dispatch("assistant-review", {"plan": plan["id"], "approve": True}) == approved
            assert len(requests) == 2
            with bridge.service.backend.db() as db:
                assert {row["name"] for row in db.execute("SELECT name FROM files WHERE tags='航拍候选'")} == {
                    "澄碧湖 航拍.png", "澄碧湖 夜景.png"}

        cached = bridge.dispatch("assistant-run", {"text": "澄碧湖", "local_only": True, "context": scope})
        assert cached["calls"] == 0 and cached["results"][0]["count"] == 2
        bridge.dispatch("assistant-cancel", {"request_id": "queued-a"})
        stopped = bridge.dispatch("assistant-run", {"text": "立即停止的请求", "budget": 3, "request_id": "queued-a", "context": scope})
        assert stopped["calls"] == 0 and stopped["reply"] == "已停止本轮。"
        assert b"test-secret" not in (tmp_path / "索引/ai-assistant.sqlite3").read_bytes()
        stored = bridge.dispatch("assistant-state", {})["turns"][0]
        assert stored["plans"][0]["status"] == "applied" and stored["usage"] == response["usage"]
    finally:
        bridge.close()


def test_assistant_limits_scope_and_checks_stale_mutations(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    try:
        root = library(bridge, tmp_path / "一号库", ("片头",))
        library(bridge, tmp_path / "二号库", ("片头",))
        context = {"query": {"root": str(root), "recursive": "1"}, "scope_mode": "view"}
        steps = [call("search_assets", keyword="片头", scope="all"),
                 call("search_assets", keyword="片头"),
                 call("propose_change", target="match1", operation="rating", rating=4, finish=True)]
        with model(steps) as (endpoint, requests):
            reply = bridge.dispatch("assistant-run", {
                "text": "给目前库的片头打四星", "endpoint": endpoint, "model": "fixture", "budget": 1, "context": context})
            assert "本轮未授权" in requests[1]["messages"][-1]["content"]
            assert len(requests) == reply["calls"] == 3
            assert reply["results"][0]["count"] == 1
            plan = reply["plans"][0]
            with bridge.service.backend.db() as db:
                db.execute("UPDATE files SET modified=modified+1 WHERE root=?", (root,))
            resolved = bridge.dispatch("assistant-review", {"plan": plan["id"], "approve": True})
            assert resolved["status"] == "failed" and "更改" in resolved["result"]["error"]
    finally:
        bridge.close()


def test_assistant_can_create_a_queue_without_starting_model_inference(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    try:
        root = library(bridge, tmp_path / "视频项目", ("素材",))
        with model([call("propose_change", operation="recognize_folder", budget=0, finish=True)]) as (endpoint, requests):
            result = bridge.dispatch("assistant-run", {
                "text": "帮我为当前目录建一个识别任务，零预算复查团队建议", "endpoint": endpoint,
                "model": "text-model", "budget": 1, "context": {"query": {"root": str(root), "recursive": "1"},
                    "recognition": {"endpoint": endpoint, "model": "vision-model"}},
            })
            assert bridge.dispatch("ai-jobs", {})["jobs"] == []
            result = bridge.dispatch("assistant-review", {"plan": result["plans"][0]["id"], "approve": True})
            task = bridge.dispatch("ai-job-status", {"job": result["result"]["job"]})
            assert task["model"] == "vision-model" and task["budget"] == task["spent"] == 0
            assert len(requests) == 1
    finally:
        bridge.close()


@pytest.mark.parametrize("target", ["view", "selection", "search"])
def test_recognition_snapshots_only_approved_assets_and_skips_replaced_files(tmp_path, monkeypatch, target):
    data = tmp_path / "索引"
    source = tmp_path / "项目"
    bridge = Bridge(data)
    monkeypatch.setattr("desktop.ai_queue.PAGE_SIZE", 1)
    try:
        root = library(bridge, source, ("夜景甲", "夜景乙", "白天"))
        Image.new("RGB", (86, 44), "orange").save(source / "夜景乙.png")
        library(bridge, tmp_path / "另一个素材库", ("别库夜景",))
        (source / "子目录").mkdir()
        Image.new("RGB", (45, 33), "cyan").save(source / "子目录" / "夜景丙.png")
        backend = bridge.service.backend
        backend.scan(source)
        query = {"root": str(root), "folder": ".", "recursive": "0"}
        context = {"query": query, "scope_mode": "view", "recognition": {"share": False}}
        expected_names = {"夜景甲.png", "夜景乙.png"}
        steps = []
        choice = {}
        if target == "view":
            query["search"] = "夜景"
        elif target == "selection":
            context["scope_mode"] = "selection"
            with backend.db() as db:
                context["selection"] = [dict(row) for row in db.execute("SELECT * FROM files WHERE name IN (?,?)",
                    ("夜景甲.png", "别库夜景.png"))]
            expected_names = {"夜景甲.png", "别库夜景.png"}
        else:
            steps.append(call("search_assets", keyword="夜景", samples=0))
            choice["target"] = "match1"
        steps.append(call("propose_change", operation="recognize_folder", budget=3, finish=True, **choice))
        steps.append({"content": '{"tags":["待选标签"]}'})
        with model(steps) as (endpoint, requests):
            response = bridge.dispatch("assistant-run", {"text": "识别范围内的素材", "endpoint": endpoint,
                "model": "fixture", "context": context})
            plan, = response["plans"]
            assert plan["has_recognition_targets"] and plan["count"] == 2
            assert bridge.dispatch("ai-jobs", {}) == {"jobs": []}
            targets = bridge.dispatch("assistant-plan-items", {"plan": plan["id"]})["sample"]
            assert {row["name"] for row in targets} == expected_names
            invalid, valid = targets
            Image.new("RGB", (89, 47), "purple").save(invalid["path"])
            Image.new("RGB", (22, 25), "green").save(source / "夜景新增.png")
            if target != "selection":
                backend.scan(source)
            with backend.db() as db:
                held = dict(db.execute("SELECT * FROM files WHERE id=?", (valid["id"],)).fetchone())
            assert bridge.service.cached_poster_path(held) is None
            approved = bridge.dispatch("assistant-review", {"plan": plan["id"], "approve": True})
            job = approved["result"]["job"]
            assert approved["result"]["count"] == 2
            bridge.close()
            bridge = Bridge(data)
            state = bridge.dispatch("ai-job-run", {"job": job, "approved_budget": 3})
            assert state["scan_complete"] and state["scanned"] == 2 and state["items"] == {"changed": 1, "review": 1}
            assert state["spent"] == 1 and len(requests) == len(steps)
            if target == "selection":
                assert state["root"] == 0 and state["source"] == ""
            items = bridge.dispatch("ai-job-review", {"job": job})["suggestions"]
            assert [item["name"] for item in items] == [valid["name"]]
            assert items[0]["tags"] == ["待选标签"]
    finally:
        bridge.close()


def test_assistant_result_query_opens_and_refines_the_same_catalog_scope(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    try:
        root = library(bridge, tmp_path / "项目", ("西湖 航拍 白天", "西湖 航拍 夜景", "西湖 夜景", "南湖 航拍 夜景"))
        library(bridge, tmp_path / "其他库", ("西湖 航拍 夜景",))
        view = {"root": str(root), "search": "西湖", "recursive": "1", "sort": "name"}
        first = bridge.dispatch("assistant-run", {"text": "航拍", "local_only": True, "context": {"query": view}})
        assert first["results"][0]["count"] == 2
        saved = bridge.dispatch("assistant-result-query", {"turn": first["id"], "scope": first["results"][0]["scope"]})["query"]
        page = bridge.dispatch("items", {**saved, "limit": "1", "offset": "1"})
        assert page["total"] == 2 and page["files"][0]["name"].startswith("西湖 航拍")
        limits = json.loads(saved["refine"]) + [{"search": "夜景", "kind": "image"}]
        narrower = {**saved, "refine": json.dumps(limits)}
        result = bridge.dispatch("items", narrower)
        assert [item["name"] for item in result["files"]] == ["西湖 航拍 夜景.png"]
        item = result["files"][0]
        chosen = bridge.dispatch("selection", {"query": {**narrower, "revision": result["revision"]}, "ids": [item["id"]]})
        assert list(chosen) == [item["id"]]
        followup = bridge.dispatch("assistant-run", {"text": "白天", "local_only": True, "context": {"query": narrower}})
        assert followup["results"][0]["count"] == 0
    finally:
        bridge.close()


def test_duplicate_search_confirms_content_and_reuses_local_fingerprints(tmp_path, monkeypatch):
    bridge = Bridge(tmp_path / "索引")
    source = tmp_path / "素材"
    source.mkdir()
    content = b"a" * (512 * 1024)
    (source / "母片.mp4").write_bytes(content)
    (source / "副本.mov").write_bytes(content)
    (source / "同大小同采样.mp4").write_bytes(content[:102400] + b"b" + content[102401:])
    (source / "独有.mov").write_bytes(content + b"a")
    try:
        bridge.service.backend.scan(source)
        original = bridge.dispatch("assistant-run", {"text": "/查重", "context": {"query": {"recursive": "1"}}})
        assert original["calls"] == 0 and original["results"][0]["groups"] == 1
        lookup = {"turn": original["id"], "scope": original["results"][0]["scope"]}
        query = bridge.dispatch("assistant-result-query", lookup)["query"]
        page = bridge.dispatch("items", query)
        assert {row["name"] for row in page["files"]} == {"母片.mp4", "副本.mov"}
        assert {row["duplicate_group"] for row in page["files"]} == {1}
        with bridge.service.backend.db() as db:
            assert db.execute("SELECT COUNT(*) FROM duplicate_fingerprints").fetchone()[0] == 3

        def no_repeat_reads(*_, **__):
            raise AssertionError("指纹缓存命中时不应再次读取原文件")

        with monkeypatch.context() as patch:
            patch.setattr("desktop.duplicate_assets.read_fingerprint", no_repeat_reads)
            repeat = bridge.dispatch("assistant-run", {"text": "/查重", "context": {"query": {"recursive": "1"}}})
        assert repeat["results"][0]["count"] == 2
        with model([call("find_duplicates", finish=True)]) as (endpoint, requests):
            tool_result = bridge.dispatch("assistant-run", {"text": "检查有没有重复素材", "endpoint": endpoint,
                "model": "fixture", "context": {"query": {"recursive": "1"}}})
            assert tool_result["calls"] == len(requests) == 1 and tool_result["results"][0]["groups"] == 1

        (source / "副本.mov").unlink()
        bridge.service.backend.scan(source)
        assert bridge.dispatch("items", query)["total"] == 0
        again = bridge.dispatch("assistant-run", {"text": "/查重", "context": {"query": {"recursive": "1"}}})
        assert again["results"][0]["groups"] == 0 and again["results"][0]["count"] == 0
        assert (source / "母片.mp4").read_bytes() == content
    finally:
        bridge.close()


def test_duplicate_search_cancels_concurrent_reads_without_saving_partial_fingerprints(tmp_path, monkeypatch):
    bridge = Bridge(tmp_path / "索引")
    source = tmp_path / "素材"
    source.mkdir()
    for index in range(12):
        (source / f"样片-{index:02}.txt").write_text("相同内容", encoding="utf-8")
    reached = set()
    lock = Lock()
    requested = Event()

    def blocking_read(asset, stamp, is_cancelled, *, sample):
        with lock:
            reached.add(asset["id"])
            if len(reached) >= 2:
                requested.set()
        deadline = monotonic() + 5
        while not is_cancelled() and monotonic() < deadline:
            sleep(0.01)
        assert is_cancelled(), "停止请求应传递到在途读取"
        raise InterruptedError()

    try:
        bridge.service.backend.scan(source)
        monkeypatch.setattr(duplicate_assets, "read_fingerprint", blocking_read)
        result = duplicate_assets.scan_duplicates(bridge.service.backend, {"recursive": 1}, requested.is_set, lambda _: None)
        assert requested.is_set() and result["full_reads"] == result["count"] == 0
        with bridge.service.backend.db() as db:
            assert db.execute("SELECT COUNT(*) FROM duplicate_fingerprints").fetchone()[0] == 0
    finally:
        bridge.close()


def test_assistant_selection_limits_search_inventory_and_followup(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    try:
        root = library(bridge, tmp_path / "第一库", ("航拍精选", "航拍备用"))
        other = library(bridge, tmp_path / "第二库", ("航拍外库",))
        with bridge.service.backend.db() as db:
            asset = dict(db.execute("SELECT id,path FROM files WHERE name='航拍精选.png'").fetchone())
        context = {"query": {"root": str(root), "recursive": "1"}, "selection": [asset], "scope_mode": "selection"}

        with pytest.raises(ValueError, match="先在素材库选中"):
            bridge.dispatch("assistant-run", {"text": "找航拍", "local_only": True, "context": {**context, "selection": []}})
        local = bridge.dispatch("assistant-run", {"text": "找航拍", "local_only": True, "context": context})
        assert local["scope_summary"] == "所选素材 · 1 项"
        assert local["results"][0]["count"] == 1
        saved = bridge.dispatch("assistant-result-query", {"turn": local["id"], "scope": local["results"][0]["scope"]})["query"]
        assert "asset_ids" in saved
        assert [row["id"] for row in bridge.dispatch("items", saved)["files"]] == [asset["id"]]

        steps = [call("search_assets", scope="all"), call("inventory"),
                 call("propose_change", target="recent", operation="rating", rating=4, finish=True)]
        with model(steps) as (endpoint, requests):
            turn = bridge.dispatch("assistant-run", {"text": "给这些素材设为四星", "endpoint": endpoint,
                                                     "model": "fixture", "context": context})
            assert "找航拍" in requests[0]["messages"][1]["content"]
            assert "未授权" in requests[1]["messages"][-1]["content"]
            inventory = json.loads(requests[2]["messages"][-1]["content"])
            assert inventory["view_count"] == 1 and inventory["selection"]["count"] == 1
            assert turn["plans"][0]["count"] == 1

        steps = [call("propose_change", target="recent", operation="rating", rating=5),
                 {"content": "请先查找第二个库里的素材。"}]
        with model(steps) as (endpoint, requests):
            turn = bridge.dispatch("assistant-run", {"text": "再改为五星", "endpoint": endpoint,
                                                     "model": "fixture", "context": {"query": {"root": str(other)}}})
            assert not turn["plans"] and "请先搜索" in requests[1]["messages"][-1]["content"]
            assert '"previous"' not in requests[0]["messages"][1]["content"]
            assert turn["scope_summary"] == "当前视图 · 第二库"
    finally:
        bridge.close()


def test_running_assistant_progress_can_be_reopened_and_stopped(tmp_path):
    data = tmp_path / "索引"
    bridge = Bridge(data)
    arrived, resume = Event(), Event()

    def pause_model():
        arrived.set()
        assert resume.wait(10)
        return call("propose_change", target="recent", operation="rating", rating=4)

    try:
        root = library(bridge, tmp_path / "库", ("夜景航拍",))
        with model([call("search_assets", keyword="夜景"), pause_model]) as (endpoint, requests), ThreadPoolExecutor() as executor:
            pending = executor.submit(bridge.dispatch, "assistant-run", {"text": "找夜景并评分", "endpoint": endpoint,
                                      "model": "fixture", "context": {"query": {"root": str(root), "recursive": "1"}}})
            try:
                assert arrived.wait(10)
                viewer = Assistant(bridge.service, bridge.ai_queue, data)
                state = viewer.state()
                active = state["active"]
                assert state["running"] and state["turns"] == []
                assert active["user"] == "找夜景并评分" and active["steps"][0]["detail"] == "找到 1 项"
                assert active["calls"] == 2 and active["results"] == [{"scope": "match1", "count": 1}]
                assert viewer.read_results(active["id"], "match1")["total"] == 1
                viewer.cancel(turn_id=active["id"])
                assert viewer.status()["stage"] == "正在停止"
            finally:
                resume.set()
            done = pending.result(timeout=10)
            assert done["status"] == "stopped" and done["plans"] == [] and len(requests) == 2
            assert not viewer.state()["running"] and viewer.state()["turns"][0]["steps"] == active["steps"]
    finally:
        bridge.close()


def test_interrupted_assistant_recovers_existing_results_and_review(tmp_path, monkeypatch):
    data = tmp_path / "索引"
    bridge = Bridge(data)
    try:
        root = library(bridge, tmp_path / "库", ("夜景航拍",))
        replies = iter([call("search_assets", keyword="夜景"),
                        call("propose_change", target="recent", operation="rating", rating=4)])

        def simulate_exit(*_):
            response = next(replies, None)
            if response is None:
                raise SystemExit()
            return response, {"prompt_tokens": 24, "completion_tokens": 10}

        monkeypatch.setattr("desktop.ai_assistant.complete", simulate_exit)
        with pytest.raises(SystemExit):
            bridge.dispatch("assistant-run", {"text": "找夜景并评分", "endpoint": "http://127.0.0.1:12000",
                            "model": "fixture", "context": {"query": {"root": str(root), "recursive": "1"}}})
        viewer = Assistant(bridge.service, bridge.ai_queue, data)
        state = viewer.state()
        turn = state["turns"][0]
        assert not state["running"] and turn["status"] == "interrupted"
        assert turn["results"][0]["count"] == 1 and len(turn["steps"]) == 2
        assert turn["usage"]["reported_calls"] == 2 and turn["plans"][0]["status"] == "ready"
        with bridge.service.backend.db() as db:
            assert db.execute("SELECT rating FROM files").fetchone()[0] == 0
        review = viewer.resolve(turn["plans"][0]["id"], True)
        assert review["status"] == "applied"
    finally:
        bridge.close()


def test_local_edit_uses_filtered_view_without_calling_models(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    try:
        root = library(bridge, tmp_path / "项目库", ("航拍甲", "航拍乙", "航拍原样", "其他场景"))
        with bridge.service.backend.db() as db:
            db.execute("UPDATE files SET tags='已审核' WHERE name='航拍原样.png'")
            rows = {row["name"]: dict(row) for row in db.execute("SELECT id,path,name FROM files")}
        unrelated = rows["其他场景.png"]
        context = {
            "scope_mode": "view", "query": {"root": str(root), "recursive": "1", "search": "航拍"},
            "selection": [{"id": unrelated["id"], "path": unrelated["path"]}],
        }
        with model([]) as (endpoint, requests):
            turn = bridge.dispatch("assistant-run", {"text": "/加标签 已审核", "endpoint": endpoint,
                                                      "model": "fixture", "profile": "不存在的连接", "context": context})
            assert turn["calls"] == 0 and turn["local_only"] and not requests
        plan = turn["plans"][0]
        assert plan["status"] == "ready" and plan["count"] == 2
        assert "航拍" in plan["scope"]
        names = {item["name"] for item in bridge.dispatch("assistant-plan-items", {"plan": plan["id"]})["sample"]}
        assert names == {"航拍甲.png", "航拍乙.png"}
        with bridge.service.backend.db() as db:
            expected = {"航拍甲.png": "", "航拍乙.png": "", "航拍原样.png": "已审核", "其他场景.png": ""}
            assert dict(db.execute("SELECT name,tags FROM files")) == expected
            db.execute("UPDATE files SET tags='同事标签' WHERE name='航拍甲.png'")
        excluded = rows["航拍乙.png"]["id"]
        approved = bridge.dispatch("assistant-review", {"plan": plan["id"], "approve": True, "excluded": [excluded]})
        assert approved["status"] == "applied" and approved["result"]["count"] == 1
        with bridge.service.backend.db() as db:
            expected["航拍甲.png"] = "同事标签, 已审核"
            assert dict(db.execute("SELECT name,tags FROM files")) == expected
        bridge.dispatch("assistant-undo", {"plan": plan["id"]})
        with bridge.service.backend.db() as db:
            expected["航拍甲.png"] = "同事标签"
            assert dict(db.execute("SELECT name,tags FROM files")) == expected
    finally:
        bridge.close()


def test_local_edit_selection_validation_and_empty_view(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    try:
        root = library(bridge, tmp_path / "项目库", ("航拍甲", "其他场景"))
        with bridge.service.backend.db() as db:
            db.execute("UPDATE files SET tags='待审核' WHERE name='航拍甲.png'")
            asset = dict(db.execute("SELECT id,path FROM files WHERE name='航拍甲.png'").fetchone())
        context = {"scope_mode": "selection", "query": {"root": str(root), "recursive": "1"}, "selection": [asset]}

        for command, operation, column, value in (
            ("/评分 4", "rating", "rating", 4),
            ("/收藏", "favorite", "favorite", 1),
            ("/移除标签 待审核", "remove_tags", "tags", ""),
            ("/取消收藏", "favorite", "favorite", 0),
        ):
            turn = bridge.dispatch("assistant-run", {"text": command, "context": context, "endpoint": "不可用"})
            assert turn["calls"] == 0
            plan = turn["plans"][0]
            assert plan["operation"] == operation and plan["count"] == 1 and plan["status"] == "ready"
            approved = bridge.dispatch("assistant-review", {"plan": plan["id"], "approve": True})
            assert approved["status"] == "applied"
            with bridge.service.backend.db() as db:
                assert db.execute(f"SELECT {column} FROM files WHERE id=?", (asset["id"],)).fetchone()[0] == value
                assert db.execute("SELECT rating,favorite,tags FROM files WHERE name='其他场景.png'").fetchone()[:] == (0, 0, "")
        repeat = bridge.dispatch("assistant-run", {"text": "/评分 4", "context": context})
        assert repeat["calls"] == 0 and not repeat["plans"]
        empty = bridge.dispatch("assistant-run", {"text": "/加标签 测试", "context": {"query": {"recursive": "0"}}})
        assert empty["calls"] == 0 and not empty["plans"]
        with pytest.raises(ValueError, match="0 至 5 星"):
            bridge.dispatch("assistant-run", {"text": "/评分 6", "context": context, "endpoint": "不可用"})
    finally:
        bridge.close()


def test_assistant_reviews_individual_assets_and_keeps_concurrent_edits(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    try:
        root = library(bridge, tmp_path / "项目库", ("航拍A", "航拍B", "航拍C", "航拍D"))
        with bridge.service.backend.db() as db:
            assets = {row["name"]: dict(row) for row in db.execute("SELECT * FROM files")}
            db.execute("UPDATE files SET rating=2 WHERE name='航拍A.png'")
        context = {"query": {"root": str(root), "recursive": "1"},
                   "selection": [{"id": row["id"], "path": row["path"]} for row in assets.values()]}
        with model([call("propose_change", target="selection", operation="rating", rating=4, finish=True)]) as (endpoint, requests):
            turn = bridge.dispatch("assistant-run", {"text": "将这些素材设为四星", "endpoint": endpoint,
                                                       "model": "fixture", "context": context})
        identifier = turn["plans"][0]["id"]
        peek = bridge.dispatch("assistant-plan-items", {"plan": identifier})
        assert next(item["change"] for item in peek["sample"] if item["name"] == "航拍A.png") == {"before": "2 星", "after": "4 星"}

        excluded = assets["航拍B.png"]["id"]
        with bridge.service.backend.db() as db:
            db.execute("UPDATE files SET rating=5 WHERE name='航拍C.png'")
            db.execute("UPDATE files SET modified=modified+1 WHERE name='航拍D.png'")
        review = bridge.dispatch("assistant-review", {"plan": identifier, "approve": True, "excluded": [excluded]})
        assert review["status"] == "partial" and review["result"]["count"] == 1
        assert review["result"]["excluded"] == [excluded]
        assert set(review["result"]["conflicts"]) == {assets[name]["id"] for name in ("航拍C.png", "航拍D.png")}
        after = bridge.dispatch("assistant-plan-items", {"plan": identifier})
        assert next(item["review_note"] for item in after["sample"] if item["id"] == excluded) == "已排除"
        with bridge.service.backend.db() as db:
            assert dict(db.execute("SELECT name,rating FROM files")) == {
                "航拍A.png": 4, "航拍B.png": 0, "航拍C.png": 5, "航拍D.png": 0}
        assert len(requests) == 1
    finally:
        bridge.close()


def test_assistant_compacts_context_without_cutting_off_long_tasks(tmp_path):
    bridge = Bridge(tmp_path / "索引")
    try:
        root = library(bridge, tmp_path / "素材库", tuple(f"镜头{i} 雨景" for i in range(8)))
        context = {"query": {"root": str(root), "recursive": "1"}}
        bridge.dispatch("assistant-run", {"text": "保密前一轮", "local_only": True, "context": context})
        steps = [call("search_assets", keyword="雨景"),
                 *[call("search_assets", keyword=f"镜头{i}", samples=0) for i in range(7)],
                 {"content": "已完成逐项核对。"}]
        with model(steps) as (endpoint, requests):
            result = bridge.dispatch("assistant-run", {"text": "逐项核对雨景", "endpoint": endpoint,
                                                       "model": "fixture", "context": context})
        assert result["calls"] == len(requests) == 9
        assert len(result["results"][0]["sample"]) == 8
        assert len(json.loads(requests[1]["messages"][-1]["content"])["sample"]) == 3
        assert json.loads(requests[2]["messages"][-1]["content"])["sample"] == []
        assert all(len([message for message in request["messages"] if message["role"] == "tool"]) <= 3
                   for request in requests)
        assert "保密前一轮" not in json.dumps(requests, ensure_ascii=False)
        assert "较早的工具状态" in requests[-1]["messages"][2]["content"]
    finally:
        bridge.close()


def test_assistant_stops_repeating_tools_and_reads_old_history(tmp_path):
    data = tmp_path / "索引"
    data.mkdir()
    with sqlite3.connect(data / "ai-assistant.sqlite3") as db:
        db.executescript("""CREATE TABLE turns(id INTEGER PRIMARY KEY, user TEXT, reply TEXT, calls INTEGER,
                           results TEXT, plans TEXT);
                           INSERT INTO turns VALUES(1,'旧任务','旧结果',2,'[]','[]');""")
    bridge = Bridge(data)
    try:
        assert bridge.dispatch("assistant-state", {})["turns"][0]["usage"] == {}
        root = library(bridge, tmp_path / "素材库", ("雨景",))
        steps = [call("search_assets", keyword="雨景")] * 3
        with model(steps) as (endpoint, requests):
            result = bridge.dispatch("assistant-run", {"text": "继续找雨景", "endpoint": endpoint,
                "model": "fixture", "context": {"query": {"root": str(root), "recursive": "1"}}})
        assert len(requests) == result["calls"] == 2
        assert len(result["results"]) == 1 and "重复" in result["reply"]
        assert "旧任务" not in requests[0]["messages"][1]["content"]
    finally:
        bridge.close()


def test_assistant_persists_chats_and_keeps_their_context_separate(tmp_path):
    directory = tmp_path / "索引"
    bridge = Bridge(directory)
    try:
        root = library(bridge, tmp_path / "素材库", ("雨景", "雪景"))
        context = {"query": {"root": str(root), "recursive": "1"}}
        old = bridge.dispatch("assistant-state", {})["conversation"]["id"]
        bridge.dispatch("assistant-conversation", {"action": "draft", "conversation": old, "text": "雨景"})
        bridge.dispatch("assistant-run", {"text": "雨景", "local_only": True, "context": context,
                                          "conversation": old, "consume_draft": True})
        assert bridge.dispatch("assistant-state", {})["conversation"]["draft"] == ""
        bridge.dispatch("assistant-conversation", {"action": "draft", "conversation": old, "text": "继续核对雨景"})
        new = bridge.dispatch("assistant-conversation", {"action": "create"})["selected"]
        assert bridge.dispatch("assistant-state", {})["turns"] == []
        with model([{"content": ""}, {"content": "等待进一步核对。"}]) as (endpoint, requests):
            options = {"text": "继续", "endpoint": endpoint, "model": "fixture", "context": context, "conversation": new}
            failed = bridge.dispatch("assistant-run", options)
            retried = bridge.dispatch("assistant-run", options)
            assert failed["status"] == "failed" and retried["status"] == "complete"
            assert all("雨景" not in request["messages"][1]["content"] for request in requests)
            for request in requests:
                payload = json.loads(request["messages"][1]["content"].split("浏览上下文：")[1])
                assert "recent" not in payload and "previous" not in payload
        bridge.dispatch("assistant-conversation", {"action": "rename", "conversation": new, "text": "雪景素材"})
        bridge.dispatch("assistant-conversation", {"action": "draft", "conversation": new, "text": "找雪景"})
        assert [row["status"] for row in bridge.dispatch("assistant-state", {})["turns"]] == ["failed", "complete"]
    finally:
        bridge.close()

    with sqlite3.connect(directory / "ai-assistant.sqlite3") as db:
        db.executemany("""INSERT INTO turns(user,reply,calls,results,plans,conversation)
                          VALUES(?,'记录',0,'[]','[]',?)""", [(f"旧任务{i}", old) for i in range(33)])
    reopened = Bridge(directory)
    try:
        state = reopened.dispatch("assistant-state", {})
        assert state["conversation"] == {"id": new, "title": "雪景素材", "draft": "找雪景"}
        reopened.dispatch("assistant-conversation", {"action": "select", "conversation": old})
        state = reopened.dispatch("assistant-state", {})
        assert state["conversation"]["draft"] == "继续核对雨景"
        assert len(state["turns"]) == 32 and state["older"]
        previous = reopened.dispatch("assistant-state", {"before": state["turns"][0]["id"]})
        assert [turn["user"] for turn in previous["turns"]] == ["雨景", "旧任务0"]
        assert previous["turns"][0]["local_only"] and not previous["older"]
    finally:
        reopened.close()


def test_assistant_templates_are_reusable_after_reopen(tmp_path):
    directory = tmp_path / "索引"
    bridge = Bridge(directory)
    try:
        template = bridge.dispatch("assistant-template-save", {
            "name": "夜景巡检", "instruction": "夜景", "scope": "library", "local_only": True})
        identifier = template["id"]
        with pytest.raises(ValueError, match="同名"):
            bridge.dispatch("assistant-template-save", {"name": "夜景巡检", "instruction": "/查重"})
        bridge.dispatch("assistant-template-save", {"template": identifier, "name": "每周夜景",
            "instruction": "夜景", "scope": "selection", "local_only": True})
        active = bridge.dispatch("assistant-state", {})["conversation"]["id"]
        bridge.dispatch("assistant-conversation", {"action": "draft", "conversation": active,
            "text": "/查找 夜景", "scope_mode": "selection"})
    finally:
        bridge.close()
    reopened = Bridge(directory)
    try:
        saved = reopened.dispatch("assistant-templates", {})["templates"]
        assert saved == [{"id": identifier, "name": "每周夜景", "instruction": "夜景", "scope": "selection", "local_only": True}]
        state = reopened.dispatch("assistant-state", {})
        assert state["conversation"]["draft"] == "/查找 夜景" and state["conversation"]["draft_scope"] == "selection"
        with pytest.raises(ValueError, match="素材范围"):
            reopened.dispatch("assistant-template-save", {"name": "错误范围", "instruction": "关键词", "scope": "other"})
        reopened.dispatch("assistant-template-delete", {"template": identifier})
        assert reopened.dispatch("assistant-templates", {}) == {"templates": []}
        assert reopened.dispatch("assistant-state", {})["conversation"]["draft"] == "/查找 夜景"
    finally:
        reopened.close()
