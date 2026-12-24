"""在同一轮助手任务中复用连接，并读取兼容接口的流式回复。"""

import asyncio
import json
import ssl

import httpx


JSON_LIMIT = 65536
STREAM_LIMIT = 1 << 20
REPLY_MODES = ("auto", "stream", "buffered")


def validate_reply_mode(mode):
    if mode not in REPLY_MODES:
        raise ValueError("请选择有效的模型回复方式。")
    return mode


class ModelStopped(Exception):
    """用户已停止当前请求。"""


class AssistantConnection:
    def __init__(self, *, stopped=lambda: False, on_text=lambda _: None, mode="auto"):
        self.stopped = stopped
        self.on_text = on_text
        self.mode = validate_reply_mode(mode)
        self.streaming = self.mode != "buffered"
        self.actual_mode = ""

    def __enter__(self):
        self.client = httpx.AsyncClient(verify=ssl.create_default_context(), timeout=25, follow_redirects=False)
        self.runner = asyncio.Runner()
        return self

    def __exit__(self, *_):
        with self.runner:
            self.runner.run(self.client.aclose())

    def complete(self, endpoint, api_key, payload):
        return self.runner.run(self.receive(endpoint, api_key, payload))

    async def receive(self, endpoint, api_key, payload):
        if self.stopped():
            raise ModelStopped()
        task = asyncio.create_task(self.request(endpoint, api_key, payload))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.12)
                if not task.done() and self.stopped():
                    raise ModelStopped()
            return task.result()
        except httpx.HTTPError:
            raise ValueError("助手模型连接失败、中断或超时。") from None
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def request(self, endpoint, api_key, payload):
        if api_key:
            authorization = {"Authorization": "Bearer " + api_key}
        else:
            authorization = {}
        options = endpoint.startswith("https://api.openai.com/") and self.streaming
        while True:
            body = dict(payload)
            accept = "text/event-stream, application/json" if self.streaming else "application/json"
            headers = {"Content-Type": "application/json", "Accept": accept, **authorization}
            if self.streaming:
                body["stream"] = True
            if options:
                body["stream_options"] = {"include_usage": True}
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            async with self.client.stream("POST", endpoint, content=data, headers=headers) as response:
                status = response.status_code
                if not 200 <= status < 300:
                    if self.streaming and status in (400, 415, 422):
                        field = await rejected_stream_field(response)
                        if field == "stream_options" and options:
                            options = False
                            continue
                        if field == "stream" and self.mode == "auto":
                            self.streaming = False
                            options = False
                            continue
                    raise ValueError(f"助手模型返回 HTTP {status}，请检查接口和工具调用支持。")
                event_stream = response.headers.get("content-type", "").split(";", 1)[0].strip().lower() == "text/event-stream"
                if event_stream:
                    if self.mode == "buffered":
                        raise ValueError("接口仍返回流式回复，请调整连接的回复方式。")
                    self.actual_mode = "stream"
                    return await read_stream(response, self.on_text)
                if self.mode == "stream":
                    raise ValueError("接口返回了整段回复，请将连接的回复方式改为自动或整段。")
                self.actual_mode = "buffered"
                return await read_message(response)


async def read_json(response):
    result = bytearray()
    async for chunk in response.aiter_bytes():
        if len(result) + len(chunk) > JSON_LIMIT:
            raise ValueError("助手模型回复超出可读取大小。")
        result.extend(chunk)
    return json.loads(result)


async def read_message(response):
    try:
        result = await read_json(response)
        message = result["choices"][0]["message"]
        if not isinstance(message, dict):
            raise ValueError()
        return message, result.get("usage")
    except (TypeError, IndexError, KeyError, ValueError):
        raise ValueError("模型没有返回可读取的助手回复。") from None


async def rejected_stream_field(response):
    try:
        error = (await read_json(response)).get("error", {})
        field = error.get("param")
        if field in ("stream", "stream_options"):
            return field
        message = error.get("message", "").casefold()
        if any(term in message for term in ("unsupported", "not support", "not allowed", "unknown", "不支持")):
            if "stream_options" in message:
                return "stream_options"
            if "stream" in message:
                return "stream"
    except (TypeError, ValueError, AttributeError):
        pass
    return None


async def stream_events(response):
    buffer = b""
    data = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > STREAM_LIMIT:
            raise ValueError("助手模型流式回复超出可读取大小。")
        lines = (buffer + chunk).split(b"\n")
        buffer = lines.pop()
        for line in lines:
            line = line.removesuffix(b"\r")
            if line.startswith(b"data:"):
                data.append(line[5:].lstrip(b" "))
            elif not line and data:
                yield b"\n".join(data)
                data.clear()
    if buffer.startswith(b"data:"):
        data.append(buffer[5:].lstrip(b" "))
    if data:
        yield b"\n".join(data)


async def read_stream(response, on_text):
    reply, calls, usage, reason = {}, {}, None, None
    done = False
    try:
        async for event in stream_events(response):
            if event == b"[DONE]":
                done = True
                break
            chunk = json.loads(event)
            if chunk.get("error"):
                raise ValueError()
            if chunk.get("usage") is not None:
                usage = chunk["usage"]
            for choice in chunk.get("choices", []):
                if choice.get("index", 0) != 0:
                    continue
                reason = choice.get("finish_reason") or reason
                delta = choice.get("delta") or {}
                for key in ("content", "reasoning_content"):
                    fragment = delta.get(key)
                    if isinstance(fragment, str) and fragment:
                        reply[key] = reply.get(key, "") + fragment
                        if key == "content":
                            on_text(reply[key])
                for item in delta.get("tool_calls") or []:
                    index = item["index"]
                    if type(index) is not int or index < 0:
                        raise ValueError()
                    call = calls.setdefault(index, {"type": "function", "function": {"arguments": ""}})
                    if item.get("id"):
                        call["id"] = item["id"]
                    if item.get("type"):
                        call["type"] = item["type"]
                    function = item.get("function") or {}
                    if function.get("name"):
                        call["function"]["name"] = function["name"]
                    call["function"]["arguments"] += function.get("arguments") or ""
        if calls:
            if reason not in {"stop", "tool_calls", "function_call"}:
                raise ValueError()
            reply["tool_calls"] = [calls[index] for index in sorted(calls)]
        elif not done and reason not in {"stop", "length", "content_filter"}:
            raise ValueError()
    except (AttributeError, TypeError, IndexError, KeyError, ValueError):
        raise ValueError("模型回复中断或未返回完整的流式结果。") from None
    return reply, usage
