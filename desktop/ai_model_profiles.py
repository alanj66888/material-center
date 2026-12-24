"""本机保存模型连接，为助手和素材识别提供默认模型。"""

from contextlib import closing
from io import BytesIO
import json
import sqlite3
from threading import RLock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener
import uuid

from PIL import Image

from desktop import ai_credentials
from desktop.ai_assistant import complete, tool
from desktop.assistant_transport import AssistantConnection, validate_reply_mode
from desktop.ai_organizer import NoRedirects, Organizer, organizer_model, provider_endpoint, request_tags


class ModelProfiles:
    def __init__(self, directory):
        self.path = directory / "ai-models.sqlite3"
        self.lock = RLock()
        self.schema_ready = False

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        if not self.schema_ready:
            try:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("""CREATE TABLE IF NOT EXISTS profiles(
                        id TEXT PRIMARY KEY, name TEXT NOT NULL, endpoint TEXT NOT NULL,
                        chat_model TEXT NOT NULL, vision_model TEXT NOT NULL,
                        default_chat INTEGER NOT NULL, default_vision INTEGER NOT NULL, credential BLOB,
                        reply_mode TEXT NOT NULL DEFAULT 'auto'
                    )""")
                    if "reply_mode" not in {row["name"] for row in db.execute("PRAGMA table_info(profiles)")}:
                        db.execute("ALTER TABLE profiles ADD COLUMN reply_mode TEXT NOT NULL DEFAULT 'auto'")
            except sqlite3.Error:
                db.close()
                raise
            self.schema_ready = True
        return db

    @staticmethod
    def public(row):
        return {key: row[key] for key in ("id", "name", "endpoint", "chat_model", "vision_model", "reply_mode")} | {
            "default_chat": bool(row["default_chat"]), "default_vision": bool(row["default_vision"]),
            "has_key": bool(row["credential"]),
        }

    def list(self):
        with self.lock, closing(self.connect()) as db:
            return {"profiles": [self.public(row) for row in db.execute("SELECT * FROM profiles ORDER BY name,id")]}

    @staticmethod
    def get(db, profile):
        if not isinstance(profile, str) or len(profile) != 32:
            raise ValueError("请选择有效的模型连接。")
        row = db.execute("SELECT * FROM profiles WHERE id=?", (profile,)).fetchone()
        if row is None:
            raise ValueError("模型连接已移除，请重新选择。")
        return row

    def save(self, name, endpoint, chat_model="", vision_model="", default_chat=False, default_vision=False,
             profile=None, api_key="", clear_key=False, reply_mode=None):
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 80 or not name.strip().isprintable():
            raise ValueError("连接名称须为 1 至 80 字。")
        if not all(type(value) is bool for value in (default_chat, default_vision, clear_key)):
            raise ValueError("模型连接选项无效。")
        endpoint = provider_endpoint(endpoint)
        chat = organizer_model(chat_model) if chat_model else ""
        vision = organizer_model(vision_model) if vision_model else ""
        if not (chat or vision) or (default_chat and not chat) or (default_vision and not vision):
            raise ValueError("请填写至少一个模型 ID，并为勾选的默认用途配置模型。")
        Organizer.validate_key(api_key)
        if api_key and clear_key:
            raise ValueError("请保留新密钥或清除旧密钥。")
        with self.lock, closing(self.connect()) as db:
            old = self.get(db, profile) if profile is not None else None
            mode = validate_reply_mode(reply_mode if reply_mode is not None else old["reply_mode"] if old else "auto")
            key = old["credential"] if old else None
            if key and old["endpoint"] != endpoint and not (api_key or clear_key):
                raise ValueError("接口地址已更改。请输入新地址的密钥，或移除旧密钥。")
            reference = ai_credentials.save_key(api_key) if api_key else None if clear_key else key
            identifier = profile or uuid.uuid4().hex
            try:
                with db:
                    if default_chat:
                        db.execute("UPDATE profiles SET default_chat=0 WHERE default_chat<>0")
                    if default_vision:
                        db.execute("UPDATE profiles SET default_vision=0 WHERE default_vision<>0")
                    db.execute("""INSERT OR REPLACE INTO profiles(id,name,endpoint,chat_model,vision_model,
                                  default_chat,default_vision,credential,reply_mode) VALUES(?,?,?,?,?,?,?,?,?)""",
                               (identifier, name.strip(), endpoint, chat, vision, default_chat, default_vision, reference, mode))
            except sqlite3.Error:
                if reference != key:
                    ai_credentials.discard_key(reference)
                raise
            if reference != key:
                ai_credentials.discard_key(key)
            return self.public(self.get(db, identifier))

    def delete(self, profile):
        with self.lock, closing(self.connect()) as db:
            current = self.get(db, profile)
            ai_credentials.discard_key(current["credential"])
            with db:
                db.execute("DELETE FROM profiles WHERE id=?", (profile,))
        return {"ok": True}

    def chosen(self, role, profile=None, *, with_key=False):
        with self.lock, closing(self.connect()) as db:
            if profile is not None:
                row = self.get(db, profile)
            else:
                flag = "default_chat" if role == "chat" else "default_vision"
                row = db.execute(f"SELECT * FROM profiles WHERE {flag}=1").fetchone()
            if not row:
                return None
            model = row["chat_model"] if role == "chat" else row["vision_model"]
            if not model:
                raise ValueError("这套连接还没有配置该用途的模型。")
            credentials = self.public(row) | {"model": model}
            if with_key:
                credentials["api_key"] = ai_credentials.read_key(row["credential"])
            return credentials

    def job_key(self, profile, endpoint, *, read=False):
        with self.lock, closing(self.connect()) as db:
            row = db.execute("SELECT endpoint,credential FROM profiles WHERE id=?", (profile,)).fetchone()
            if not row or row["endpoint"] != endpoint or not row["credential"]:
                return "" if read else False
            return ai_credentials.read_key(row["credential"]) if read else True

    def probe_key(self, endpoint, api_key, profile, clear_key):
        Organizer.validate_key(api_key)
        if api_key and clear_key:
            raise ValueError("请使用新密钥或移除旧密钥。")
        if not api_key and profile is not None and not clear_key:
            return self.job_key(profile, endpoint, read=True)
        return api_key

    def probe(self, role, endpoint, model, api_key="", profile=None, clear_key=False, reply_mode=None):
        if role not in ("chat", "vision"):
            raise ValueError("请选择助手或素材识别用途。")
        endpoint = provider_endpoint(endpoint)
        model = organizer_model(model)
        api_key = self.probe_key(endpoint, api_key, profile, clear_key)
        started = monotonic()
        details = {}
        if role == "chat":
            # 探针只验证工具调用格式，返回的调用不会执行。
            capability = tool("confirm_connection", "确认模型连接", {
                "status": {"type": "string", "enum": ["ok"]},
            }, ["status"])
            if reply_mode is None and profile is not None:
                with self.lock, closing(self.connect()) as db:
                    reply_mode = self.get(db, profile)["reply_mode"]
            with AssistantConnection(mode=reply_mode or "auto") as connection:
                reply, _ = complete(connection, endpoint, model, api_key, [
                    {"role": "user", "content": "请调用 confirm_connection 工具一次，传入 status=ok。"},
                ], tools=[capability])
                details["reply_mode"] = connection.actual_mode
            try:
                calls = reply["tool_calls"]
                function = calls[0]["function"]
                if (len(calls) != 1 or calls[0]["type"] != "function"
                        or not isinstance(calls[0]["id"], str) or not calls[0]["id"]
                        or function["name"] != "confirm_connection"
                        or json.loads(function["arguments"]) != {"status": "ok"}):
                    raise ValueError()
            except (KeyError, ValueError, TypeError, IndexError):
                raise ValueError("模型已回复，但没有按要求返回有效的工具调用。") from None
        else:
            # 使用内置纯色图片验证像素输入和素材标签回复格式。
            poster = BytesIO()
            Image.new("RGB", (64, 64), (222, 20, 25)).save(poster, format="JPEG")
            tags = request_tags(endpoint, model, api_key, poster.getvalue(),
                                prompt='识别图片的主色。只输出 JSON，例如 {"tags":["蓝色"]}。')
            if not any("红" in tag or tag.casefold() == "red" for tag in tags):
                raise ValueError("模型已回复，但未能识别测试图片的主色。")
        return {"role": role, "elapsed_ms": round((monotonic() - started) * 1000)} | details

    def test(self, endpoint, api_key="", profile=None, clear_key=False):
        endpoint = provider_endpoint(endpoint)
        api_key = self.probe_key(endpoint, api_key, profile, clear_key)
        request = Request(endpoint.removesuffix("/chat/completions") + "/models",
                          headers={"Accept": "application/json"})
        if api_key:
            request.add_header("Authorization", "Bearer " + api_key)
        try:
            with build_opener(NoRedirects()).open(request, timeout=12) as response:
                raw = response.read((2 << 20) + 1)
        except HTTPError as error:
            code = error.code
            error.close()
            if code in (401, 403):
                raise ValueError(f"接口拒绝访问（HTTP {code}），请检查密钥和权限。") from None
            if code in (404, 405):
                raise ValueError("这个地址未提供模型列表，请检查 API 地址，或手动填写模型 ID。") from None
            raise ValueError(f"接口返回 HTTP {code}。") from None
        except (OSError, URLError):
            raise ValueError("无法连接模型接口，请检查地址和网络。") from None
        try:
            records = json.loads(raw)["data"] if len(raw) <= 2 << 20 else None
            if not isinstance(records, list):
                raise ValueError()
        except (TypeError, KeyError, ValueError):
            raise ValueError("接口未返回兼容的模型列表。") from None
        models = sorted({item["id"] for item in records if isinstance(item, dict) and
                         isinstance(item.get("id"), str) and 0 < len(item["id"]) <= 120 and item["id"].isprintable()})
        return {"models": models}
