from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sqlite3
import sys
from threading import Thread

from PIL import Image
import pytest

from desktop import ai_credentials
from desktop.winui_service import Bridge


@contextmanager
def endpoint_fixture(payloads=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send_json(self, value):
            data = json.dumps(value).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization"), None))
            self.send_json({"data": [{"id": "文字模型"}, {"id": "视觉模型"}, {"id": "文字模型"}]})

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if payloads is not None:
                payloads.append(payload)
            requests.append((self.path, self.headers.get("Authorization"), payload["model"]))
            if payload.get("tools", [{}])[0].get("function", {}).get("name") == "confirm_connection":
                if payload["model"] == "文字模型":
                    tool = {"id": "probe", "type": "function",
                            "function": {"name": "confirm_connection", "arguments": '{"status":"ok"}'}}
                    if self.path.startswith("/stream/") and payload.get("stream"):
                        frames = [{"choices": [{"index": 0, "delta": {"tool_calls": [dict(tool, index=0)]},
                                                "finish_reason": "tool_calls"}]}]
                        body = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames) + "data: [DONE]\n\n"
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.end_headers()
                        self.wfile.write(body.encode("utf-8"))
                    else:
                        self.send_json({"choices": [{"message": {"tool_calls": [tool]}}]})
                else:
                    self.send_json({"choices": [{"message": {"content": "已连接"}}]})
                return
            if "识别图片的主色" in str(payload["messages"]):
                image = payload["messages"][0]["content"][1]["image_url"]["url"]
                assert image.startswith("data:image/jpeg;base64,")
                self.send_json({"choices": [{"message": {"content": '{"tags":["红色"]}'}}]})
                return
            if payload["model"] == "文字模型":
                message = {"tool_calls": [{"id": "organize", "type": "function", "function": {
                    "name": "propose_change",
                    "arguments": json.dumps({"operation": "recognize_folder", "budget": 1, "finish": True}),
                }}]}
            else:
                message = {"content": json.dumps({"tags": ["场景候选"]})}
            self.send_json({"choices": [{"message": message}]})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            worker.join()


def test_model_settings_probe_and_reuse_role_credentials(tmp_path, monkeypatch):
    credentials = {}

    def save_key(value):
        reference = f"credential-{len(credentials)}".encode()
        credentials[reference] = value
        return reference

    monkeypatch.setattr(ai_credentials, "save_key", save_key)
    monkeypatch.setattr(ai_credentials, "read_key", lambda reference: credentials.get(reference, ""))
    monkeypatch.setattr(ai_credentials, "discard_key", lambda reference: credentials.pop(reference, None))
    bridge = Bridge(tmp_path / "索引")
    try:
        folder = tmp_path / "资料"
        folder.mkdir()
        Image.new("RGB", (64, 48), "red").save(folder / "素材.jpg")
        bridge.service.backend.scan(folder)
        with bridge.service.backend.db() as db:
            root = db.execute("SELECT id FROM roots").fetchone()[0]
            asset = dict(db.execute("SELECT * FROM files").fetchone())
        bridge.service.media.poster(asset, grid=True)
        payloads = []
        with endpoint_fixture(payloads) as (base, requests):
            text_connection = bridge.dispatch("ai-model-save", {"name": "对话", "endpoint": base + "/chat/v1",
                "chat_model": "文字模型", "default_chat": True, "api_key": "text-credential", "reply_mode": "buffered"})
            vision_connection = bridge.dispatch("ai-model-save", {"name": "识别", "endpoint": base + "/vision/v1",
                "vision_model": "视觉模型", "default_vision": True, "api_key": "vision-credential"})
            project_vision = bridge.dispatch("ai-model-save", {"name": "项目视觉", "endpoint": base + "/project/v1",
                "vision_model": "项目识别模型", "api_key": "project-credential"})
            assert text_connection["has_key"] and vision_connection["has_key"]
            assert "text-credential" not in json.dumps(bridge.dispatch("ai-model-list", {}))
            models = bridge.dispatch("ai-model-test", {"endpoint": base + "/chat/v1", "profile": text_connection["id"]})
            assert set(models["models"]) == {"文字模型", "视觉模型"}
            assert requests == [("/chat/v1/models", "Bearer text-credential", None)]
            probe = {"endpoint": base + "/chat/v1", "profile": text_connection["id"], "role": "chat"}
            tested = bridge.dispatch("ai-model-probe", {**probe, "model": "文字模型"})
            assert tested["elapsed_ms"] >= 0 and tested["reply_mode"] == "buffered"
            assert "stream" not in payloads[-1]
            assert requests[-1] == ("/chat/v1/chat/completions", "Bearer text-credential", "文字模型")
            streamed = bridge.dispatch("ai-model-probe", {**probe, "endpoint": base + "/stream/v1",
                "model": "文字模型", "reply_mode": "stream"})
            assert streamed["reply_mode"] == "stream" and payloads[-1]["stream"]
            with pytest.raises(ValueError, match="接口返回了整段回复"):
                bridge.dispatch("ai-model-probe", {**probe, "model": "文字模型", "reply_mode": "stream"})
            with pytest.raises(ValueError, match="有效的工具调用"):
                bridge.dispatch("ai-model-probe", {**probe, "model": "普通聊天模型"})
            assert bridge.dispatch("ai-model-probe", {"endpoint": base + "/vision/v1",
                "profile": vision_connection["id"], "role": "vision", "model": "视觉模型"})["role"] == "vision"
            assert requests[-1] == ("/vision/v1/chat/completions", "Bearer vision-credential", "视觉模型")
            bridge.dispatch("ai-model-probe", {**probe, "endpoint": base + "/another/v1", "model": "文字模型"})
            assert requests[-1] == ("/another/v1/chat/completions", None, "文字模型")
            bridge.dispatch("ai-model-test", {"endpoint": base + "/another/v1", "profile": text_connection["id"]})
            assert requests[-1] == ("/another/v1/models", None, None)
            with pytest.raises(ValueError, match="接口地址已更改"):
                bridge.dispatch("ai-model-save", {"profile": text_connection["id"], "name": "对话",
                    "endpoint": base + "/another/v1", "chat_model": "文字模型"})
            result = bridge.dispatch("assistant-run", {"text": "整理当前目录", "profile": text_connection["id"],
                "context": {"query": {"root": str(root)}, "recognition": {"share": False}}})
            assert requests[-1] == ("/chat/v1/chat/completions", "Bearer text-credential", "文字模型")
            approved = bridge.dispatch("assistant-review", {"plan": result["plans"][0]["id"], "approve": True})
            job = approved["result"]["job"]
            assert bridge.dispatch("ai-job-status", {"job": job})["has_saved_key"]
            bridge.dispatch("ai-job-run", {"job": job, "approved_budget": 1})
            assert requests[-1] == ("/vision/v1/chat/completions", "Bearer vision-credential", "视觉模型")
            bridge.dispatch("ai-model-save", {"profile": vision_connection["id"], "name": "新识别地址",
                "endpoint": base + "/another/v1", "vision_model": "视觉模型", "api_key": "replacement"})
            assert not bridge.dispatch("ai-job-status", {"job": job})["has_saved_key"]
            selected = bridge.dispatch("assistant-run", {"text": "为当前目录建立识别任务", "profile": "default",
                "vision_profile": project_vision["id"], "context": {"query": {"root": str(root)}, "recognition": {"share": False}}})
            assert requests[-1] == ("/chat/v1/chat/completions", "Bearer text-credential", "文字模型")
            assert "stream" not in payloads[-1]
            assert selected["plans"][0]["recognition_model"] == "项目识别模型"
            assert selected["plans"][0]["recognition_name"] == "项目视觉"
            settings = bridge.dispatch("assistant-state", {})["settings"]
            assert settings["chat_choice"] == "default" and settings["vision_choice"] == project_vision["id"]
            revised = bridge.dispatch("ai-model-save", {"profile": project_vision["id"], "name": "项目视觉",
                "endpoint": base + "/project/v1", "vision_model": "更新后的模型"})
            assert revised["has_key"]
            approved = bridge.dispatch("assistant-review", {"plan": selected["plans"][0]["id"], "approve": True})
            pinned = approved["result"]["job"]
            assert bridge.dispatch("ai-job-status", {"job": pinned})["model"] == "项目识别模型"
            bridge.dispatch("ai-job-run", {"job": pinned, "approved_budget": 1})
            assert requests[-1] == ("/project/v1/chat/completions", "Bearer project-credential", "项目识别模型")
            before = len(requests)
            with pytest.raises(ValueError, match="连接地址已变化"):
                bridge.dispatch("assistant-run", {"text": "测试临时密钥", "profile": "default", "api_key": "temporary",
                    "credential_endpoint": base + "/another/v1/chat/completions"})
            assert len(requests) == before
            manual = {"text": "手动连接", "profile": "", "endpoint": base + "/manual/v1",
                      "model": "手动模型", "api_key": "manual-credential"}
            bridge.dispatch("assistant-run", manual)
            assert requests[-1] == ("/manual/v1/chat/completions", "Bearer manual-credential", "手动模型")
            bridge.dispatch("assistant-run", {"text": "换回默认", "profile": "default",
                "context": {"query": {"root": str(root)}}})
            restored = bridge.dispatch("assistant-state", {})["settings"]
            assert restored["chat_choice"] == "default" and restored["manual_model"] == "手动模型"
            assert restored["manual_endpoint"] == base + "/manual/v1/chat/completions"
    finally:
        bridge.close()


def test_saved_profiles_migrate_and_keep_reply_mode_on_old_client_edit(tmp_path):
    with sqlite3.connect(tmp_path / "ai-models.sqlite3") as db:
        db.execute("""CREATE TABLE profiles(id TEXT PRIMARY KEY, name TEXT NOT NULL, endpoint TEXT NOT NULL,
                      chat_model TEXT NOT NULL, vision_model TEXT NOT NULL,
                      default_chat INTEGER NOT NULL, default_vision INTEGER NOT NULL, credential BLOB)""")
        identifier = "a" * 32
        endpoint = "http://localhost:5555/v1/chat/completions"
        db.execute("INSERT INTO profiles VALUES(?,?,?,?,?,?,?,NULL)",
                   (identifier, "旧连接", endpoint, "旧模型", "", True, False))
    bridge = Bridge(tmp_path)
    try:
        existing, = bridge.dispatch("ai-model-list", {})["profiles"]
        assert existing["reply_mode"] == "auto" and existing["default_chat"]
        edit = {"profile": identifier, "name": "改名", "endpoint": endpoint, "chat_model": "旧模型"}
        bridge.dispatch("ai-model-save", {**edit, "reply_mode": "buffered"})
        assert bridge.dispatch("ai-model-save", edit)["reply_mode"] == "buffered"
    finally:
        bridge.close()


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows 系统凭据设施")
def test_windows_saved_key_is_protected_and_readable(tmp_path):
    bridge = Bridge(tmp_path)
    secret = "windows-key-protection-fixture"
    try:
        item = bridge.dispatch("ai-model-save", {"name": "本机", "endpoint": "http://127.0.0.1:43123",
                                                "chat_model": "fixture", "api_key": secret, "default_chat": True})
        assert secret.encode() not in (tmp_path / "ai-models.sqlite3").read_bytes()
        assert bridge.model_profiles.chosen("chat", with_key=True)["api_key"] == secret
        bridge.dispatch("ai-model-delete", {"profile": item["id"]})
        assert bridge.dispatch("ai-model-list", {}) == {"profiles": []}
    finally:
        bridge.close()
