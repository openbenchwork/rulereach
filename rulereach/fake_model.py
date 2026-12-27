"""Local scripted fake model server and loopback deny proxy.

The fake model speaks the three wire protocols used by the supported agents:

* OpenAI Responses API (Codex CLI) — ``POST /v1/responses``
* OpenAI Chat Completions (OpenCode, Goose) — ``POST /v1/chat/completions``
* Google GenAI generateContent (Gemini CLI) — ``POST /v1beta/models/...``

Every request is captured in memory and optionally appended to a JSONL log.
The deny proxy accepts CONNECT/HTTP requests on loopback and returns 403 so
that agent egress attempts never leave the machine (and are logged).
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any] | str | None = None
    call_id: str | None = None
    namespace: str | None = None


@dataclass
class ModelReply:
    text: str = "OK"
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    finish_reason: str | None = None


@dataclass
class CapturedRequest:
    index: int
    method: str
    path: str
    headers: dict[str, str]
    body: Any
    received_at: float

    @property
    def kind(self) -> str:
        if "/responses" in self.path:
            return "responses"
        if "chat/completions" in self.path:
            return "chat"
        if "countTokens" in self.path:
            return "count_tokens"
        if "generatecontent" in self.path.lower():
            return "gemini"
        return "other"

    def text_blob(self) -> str:
        return json.dumps(self.body, ensure_ascii=False)

    def to_json(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "method": self.method,
            "path": self.path,
            "headers": self.headers,
            "body": self.body,
            "received_at": self.received_at,
        }


def _sanitize_headers(headers: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in dict(headers).items():
        lk = k.lower()
        if lk in {"authorization", "x-api-key", "x-goog-api-key", "cookie", "proxy-authorization"}:
            out[k] = "<redacted>"
        else:
            out[k] = v
    return out


def _usage_valid(usage: dict[str, Any] | None) -> dict[str, int]:
    u = usage or {}
    inp = int(u.get("input_tokens", u.get("prompt_tokens", 10)))
    out = int(u.get("output_tokens", u.get("completion_tokens", 1)))
    total = int(u.get("total_tokens", inp + out))
    return {"input_tokens": inp, "output_tokens": out, "total_tokens": total}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "RuleReachFakeModel/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _write(self, code: int, content_type: str, data: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            body = {
                "object": "list",
                "data": [{"id": "fake-model", "object": "model", "owned_by": "rulereach"}],
            }
            self._write(200, "application/json", json.dumps(body).encode())
            return
        self._write(404, "application/json", b'{"error":"not found"}')

    def do_POST(self) -> None:  # noqa: N802
        server: FakeModelServer = self.server.owner  # type: ignore[attr-defined]
        length = int(self.headers.get("content-length", 0))
        raw = self.rfile.read(length) if length else b""
        try:
            parsed: Any = json.loads(raw) if raw else {}
        except Exception:
            parsed = {"raw": raw.decode("utf-8", "replace")}
        if "countTokens" in self.path:
            # Gemini CLI calls countTokens for context estimates; never add it to
            # captured model requests because it does not carry an inference prompt.
            approx = max(1, len(raw) // 4)
            self._write(200, "application/json", json.dumps({"totalTokens": approx}).encode())
            return
        req = server._record(self.command, self.path, self.headers, parsed)
        reply = server._reply(req)
        if req.kind == "responses":
            self._handle_responses(req, reply)
        elif req.kind == "chat":
            self._handle_chat(req, reply)
        elif req.kind == "gemini":
            self._handle_gemini(req, reply)
        else:
            self._write(404, "application/json", b'{"error":"unsupported path"}')

    # ---- Responses API (Codex) ----
    def _handle_responses(self, req: CapturedRequest, reply: ModelReply) -> None:
        model = req.body.get("model", "fake-model") if isinstance(req.body, dict) else "fake-model"
        now = int(time.time())
        usage = _usage_valid(reply.usage)
        output_items: list[dict[str, Any]] = []
        events: list[tuple[str, dict[str, Any]]] = []
        if reply.tool_calls:
            for i, call in enumerate(reply.tool_calls):
                call_id = call.call_id or f"call_{req.index}_{i}"
                item_id = f"fc_{req.index}_{i}"
                args = call.arguments
                if not isinstance(args, str):
                    args = json.dumps(args or {})
                item: dict[str, Any] = {
                    "type": "function_call",
                    "id": item_id,
                    "call_id": call_id,
                    "name": call.name,
                    "arguments": args,
                }
                if call.namespace:
                    item["namespace"] = call.namespace
                output_items.append(item)
                events.append(
                    (
                        "response.output_item.added",
                        {
                            "type": "response.output_item.added",
                            "output_index": i,
                            "item": {
                                "type": "function_call",
                                "id": item_id,
                                "call_id": call_id,
                                "name": call.name,
                                "arguments": "",
                                **({"namespace": call.namespace} if call.namespace else {}),
                            },
                        },
                    )
                )
                events.append(
                    (
                        "response.function_call_arguments.delta",
                        {
                            "type": "response.function_call_arguments.delta",
                            "item_id": item_id,
                            "output_index": i,
                            "delta": args,
                        },
                    )
                )
                events.append(
                    (
                        "response.function_call_arguments.done",
                        {
                            "type": "response.function_call_arguments.done",
                            "item_id": item_id,
                            "output_index": i,
                            "arguments": args,
                        },
                    )
                )
                events.append(
                    (
                        "response.output_item.done",
                        {"type": "response.output_item.done", "output_index": i, "item": item},
                    )
                )
        else:
            text = reply.text
            msg = {
                "id": f"msg_{req.index}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
            output_items.append(msg)
            events.extend(
                [
                    (
                        "response.output_item.added",
                        {
                            "type": "response.output_item.added",
                            "output_index": 0,
                            "item": {
                                "id": msg["id"],
                                "type": "message",
                                "status": "in_progress",
                                "role": "assistant",
                                "content": [],
                            },
                        },
                    ),
                    (
                        "response.content_part.added",
                        {
                            "type": "response.content_part.added",
                            "item_id": msg["id"],
                            "output_index": 0,
                            "content_index": 0,
                            "part": {"type": "output_text", "text": "", "annotations": []},
                        },
                    ),
                    (
                        "response.output_text.delta",
                        {
                            "type": "response.output_text.delta",
                            "item_id": msg["id"],
                            "output_index": 0,
                            "content_index": 0,
                            "delta": text,
                        },
                    ),
                    (
                        "response.output_text.done",
                        {
                            "type": "response.output_text.done",
                            "item_id": msg["id"],
                            "output_index": 0,
                            "content_index": 0,
                            "text": text,
                        },
                    ),
                    (
                        "response.content_part.done",
                        {
                            "type": "response.content_part.done",
                            "item_id": msg["id"],
                            "output_index": 0,
                            "content_index": 0,
                            "part": {"type": "output_text", "text": text, "annotations": []},
                        },
                    ),
                    (
                        "response.output_item.done",
                        {"type": "response.output_item.done", "output_index": 0, "item": msg},
                    ),
                ]
            )
        resp = {
            "id": f"resp_{req.index}",
            "object": "response",
            "created_at": now,
            "status": "completed",
            "model": model,
            "output": output_items,
            "parallel_tool_calls": False,
            "tool_choice": "auto",
            "tools": [],
            "usage": {
                "input_tokens": usage["input_tokens"],
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens": usage["output_tokens"],
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": usage["total_tokens"],
            },
        }
        prefix = [
            (
                "response.created",
                {
                    "type": "response.created",
                    "response": {**resp, "status": "in_progress", "output": []},
                },
            )
        ]
        suffix = [("response.completed", {"type": "response.completed", "response": resp})]
        all_events = prefix + events + suffix
        if isinstance(req.body, dict) and req.body.get("stream") is False:
            self._write(200, "application/json", json.dumps(resp).encode())
            return
        data = b"".join(
            f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode() for name, payload in all_events
        )
        self._write(200, "text/event-stream", data)

    # ---- Chat Completions API (OpenCode, Goose) ----
    def _handle_chat(self, req: CapturedRequest, reply: ModelReply) -> None:
        model = req.body.get("model", "fake-model") if isinstance(req.body, dict) else "fake-model"
        now = int(time.time())
        usage = _usage_valid(reply.usage)
        stream = not (isinstance(req.body, dict) and req.body.get("stream") is False)
        cid = f"chatcmpl-{req.index}"
        if reply.tool_calls:
            calls = []
            for i, call in enumerate(reply.tool_calls):
                args = call.arguments
                if not isinstance(args, str):
                    args = json.dumps(args or {})
                calls.append(
                    {
                        "id": call.call_id or f"call_{req.index}_{i}",
                        "type": "function",
                        "function": {"name": call.name, "arguments": args},
                    }
                )
            if not stream:
                body = {
                    "id": cid,
                    "object": "chat.completion",
                    "created": now,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": reply.text or None,
                                "tool_calls": calls,
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": usage["input_tokens"],
                        "completion_tokens": usage["output_tokens"],
                        "total_tokens": usage["total_tokens"],
                    },
                }
                self._write(200, "application/json", json.dumps(body).encode())
                return
            chunks: list[dict[str, Any]] = []
            first_delta: dict[str, Any] = {"role": "assistant", "content": None}
            first_delta["tool_calls"] = [
                {
                    "index": i,
                    "id": c["id"],
                    "type": "function",
                    "function": {"name": c["function"]["name"], "arguments": c["function"]["arguments"]},
                }
                for i, c in enumerate(calls)
            ]
            chunks.append(
                {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": now,
                    "model": model,
                    "choices": [{"index": 0, "delta": first_delta, "finish_reason": None}],
                }
            )
            chunks.append(
                {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": now,
                    "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    "usage": {
                        "prompt_tokens": usage["input_tokens"],
                        "completion_tokens": usage["output_tokens"],
                        "total_tokens": usage["total_tokens"],
                    },
                }
            )
        else:
            text = reply.text
            if not stream:
                body = {
                    "id": cid,
                    "object": "chat.completion",
                    "created": now,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": text},
                            "finish_reason": reply.finish_reason or "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": usage["input_tokens"],
                        "completion_tokens": usage["output_tokens"],
                        "total_tokens": usage["total_tokens"],
                    },
                }
                self._write(200, "application/json", json.dumps(body).encode())
                return
            chunks = [
                {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": now,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": text},
                            "finish_reason": None,
                        }
                    ],
                },
                {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": now,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {},
                            "finish_reason": reply.finish_reason or "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": usage["input_tokens"],
                        "completion_tokens": usage["output_tokens"],
                        "total_tokens": usage["total_tokens"],
                    },
                },
            ]
        data = b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks) + b"data: [DONE]\n\n"
        self._write(200, "text/event-stream", data)

    # ---- Gemini generateContent ----
    def _handle_gemini(self, req: CapturedRequest, reply: ModelReply) -> None:
        usage = _usage_valid(reply.usage)
        parts: list[dict[str, Any]] = []
        if reply.tool_calls:
            for call in reply.tool_calls:
                args = call.arguments
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = {"input": args}
                parts.append({"functionCall": {"name": call.name, "args": args or {}}})
        else:
            parts.append({"text": reply.text})
        chunk = {
            "candidates": [
                {
                    "content": {"role": "model", "parts": parts},
                    "finishReason": reply.finish_reason or "STOP",
                    "index": 0,
                }
            ],
            "usageMetadata": {
                "promptTokenCount": usage["input_tokens"],
                "candidatesTokenCount": usage["output_tokens"],
                "totalTokenCount": usage["total_tokens"],
                "cachedContentTokenCount": 0,
            },
            "modelVersion": "fake-model",
            "responseId": f"resp-{req.index}",
        }
        if "streamGenerateContent" in req.path or "alt=sse" in req.path:
            data = f"data: {json.dumps(chunk)}\n\n".encode()
            self._write(200, "text/event-stream", data)
        else:
            self._write(200, "application/json", json.dumps(chunk).encode())


class FakeModelServer:
    """Scripted loopback fake model.

    ``reply_fn(request, state)`` receives the CapturedRequest and a mutable dict
    shared across requests in this server instance. It returns a ModelReply.
    """

    def __init__(
        self,
        reply_fn: Callable[[CapturedRequest, dict[str, Any]], ModelReply] | None = None,
        log_path: str | Path | None = None,
    ) -> None:
        self.reply_fn = reply_fn or (lambda req, state: ModelReply())
        self.state: dict[str, Any] = {}
        self.requests: list[CapturedRequest] = []
        self.log_path = Path(log_path) if log_path else None
        self._lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.owner = self  # type: ignore[attr-defined]
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> FakeModelServer:
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.log_path.write_text("")
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> FakeModelServer:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def _record(self, method: str, path: str, headers: Any, body: Any) -> CapturedRequest:
        with self._lock:
            req = CapturedRequest(
                index=len(self.requests),
                method=method,
                path=path,
                headers=_sanitize_headers(headers),
                body=body,
                received_at=time.time(),
            )
            self.requests.append(req)
            if self.log_path:
                with self.log_path.open("a") as f:
                    f.write(json.dumps(req.to_json(), ensure_ascii=False) + "\n")
            return req

    def _reply(self, req: CapturedRequest) -> ModelReply:
        with self._lock:
            reply = self.reply_fn(req, self.state)
        if not isinstance(reply, ModelReply):
            raise TypeError(f"reply_fn must return ModelReply, got {type(reply)!r}")
        return reply


class DenyProxy:
    """Loopback proxy that rejects every CONNECT/HTTP request with 403.

    Setting HTTP_PROXY/HTTPS_PROXY/ALL_PROXY to this proxy keeps any agent
    egress attempt on loopback; each blocked attempt is logged.
    """

    def __init__(self, log_path: str | Path | None = None) -> None:
        self.log_path = Path(log_path) if log_path else None
        self.blocked: list[str] = []
        self._lock = threading.Lock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self.port = self._sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> DenyProxy:
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.log_path.write_text("")
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=5)

    def __enter__(self) -> DenyProxy:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2)
            data = conn.recv(8192)
            first = data.split(b"\r\n", 1)[0].decode("latin-1", "replace")
            with self._lock:
                self.blocked.append(first)
                if self.log_path:
                    with self.log_path.open("a") as f:
                        f.write(first + "\n")
            conn.sendall(
                b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
