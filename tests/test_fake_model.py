from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

from rulereach.fake_model import (
    DenyProxy,
    FakeModelServer,
    ModelReply,
    ToolCall,
)
from rulereach.markers import text_of


def _post(url: str, payload: dict) -> tuple[int, str, str]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.headers.get("Content-Type", ""), response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read().decode()


def test_fake_model_captures_and_redacts_headers() -> None:
    with FakeModelServer() as server:
        req = urllib.request.Request(
            f"{server.base_url}/v1/responses",
            data=json.dumps({"model": "fake-model", "input": [{"type": "message", "content": "MARKER-1"}]}).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer secret-token"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            body = response.read().decode()
        assert "response.completed" in body
        assert len(server.requests) == 1
        captured = server.requests[0]
        assert captured.kind == "responses"
        assert captured.headers["Authorization"] == "<redacted>"
        assert "MARKER-1" in captured.text_blob()


def test_responses_api_tool_call_and_namespace() -> None:
    def reply(req, state):
        return ModelReply(
            tool_calls=[
                ToolCall(
                    name="spawn_agent",
                    namespace="multi_agent_v1",
                    arguments={"message": "child"},
                    call_id="call_1",
                )
            ],
            usage={"input_tokens": 12, "output_tokens": 3, "total_tokens": 15},
        )

    with FakeModelServer(reply) as server:
        status, content_type, body = _post(
            f"{server.base_url}/v1/responses",
            {"model": "fake-model", "input": [], "stream": True},
        )
        assert status == 200
        assert "text/event-stream" in content_type
        assert '"namespace": "multi_agent_v1"' in body
        assert "response.function_call_arguments.done" in body
        assert '"input_tokens": 12' in body


def test_chat_completions_text_and_tool_calls_and_models() -> None:
    def reply(req, state):
        if req.index == 0:
            return ModelReply(text="HELLO", usage={"input_tokens": 20, "output_tokens": 2, "total_tokens": 22})
        return ModelReply(
            tool_calls=[ToolCall(name="shell", arguments={"command": "cat docs/deep-rules.md"}, call_id="c1")]
        )

    with FakeModelServer(reply) as server:
        status, _, body = _post(
            f"{server.base_url}/v1/chat/completions",
            {"model": "fake-model", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        assert status == 200
        assert '"content": "HELLO"' in body
        assert '"prompt_tokens": 20' in body
        assert body.rstrip().endswith("data: [DONE]")
        status, _, body2 = _post(
            f"{server.base_url}/v1/chat/completions",
            {"model": "fake-model", "messages": [], "stream": False},
        )
        assert status == 200
        parsed = json.loads(body2)
        assert parsed["choices"][0]["finish_reason"] == "tool_calls"
        assert parsed["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "shell"
        with urllib.request.urlopen(f"{server.base_url}/v1/models", timeout=5) as response:
            assert json.loads(response.read())["data"][0]["id"] == "fake-model"


def test_gemini_generate_content_and_count_tokens() -> None:
    def reply(req, state):
        return ModelReply(tool_calls=[ToolCall(name="run_shell_command", arguments={"command": "true"})])

    with FakeModelServer(reply) as server:
        status, _, body = _post(
            f"{server.base_url}/v1beta/models/fake-model:streamGenerateContent?alt=sse",
            {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
        )
        assert status == 200
        assert "functionCall" in body
        assert "run_shell_command" in body
        # countTokens must not be recorded as an inference request
        status, _, body = _post(
            f"{server.base_url}/v1beta/models/fake-model:countTokens",
            {"contents": [{"role": "user", "parts": [{"text": "x" * 100}]}]},
        )
        assert status == 200
        assert json.loads(body)["totalTokens"] > 0
        assert len(server.requests) == 1


def test_deny_proxy_blocks_and_logs(tmp_path) -> None:
    log = tmp_path / "blocked.log"
    with DenyProxy(log) as proxy:
        sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
        sock.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        response = sock.recv(200)
        sock.close()
        assert b"403 Forbidden" in response
        assert "CONNECT example.com:443" in log.read_text()
        assert proxy.blocked


def test_fake_model_text_blob_is_json() -> None:
    with FakeModelServer() as server:
        _post(f"{server.base_url}/v1/chat/completions", {"model": "m", "messages": [{"role": "user", "content": "UNIQUE"}]})
        blob = text_of(server.requests[0].body)
        assert "UNIQUE" in blob
