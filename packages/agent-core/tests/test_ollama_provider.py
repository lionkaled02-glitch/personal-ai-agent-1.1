"""Ollama provider tests: mocked transport, gateway integration, live opt-in.

Offline by default and deterministic:

1. **Scripted fake transport** — every code path (payload building, JSON
   mode, streaming, all error classes) is exercised without any network.
2. **Loopback HTTP server** — the real ``urllib`` transport is exercised
   against an in-process server on ``127.0.0.1`` only (no external hosts,
   no model downloads).
3. **Tool-calling loop** — the architecture's plan-JSON contract is proven
   end-to-end: mocked Ollama HTTP → gateway → planner → registered tool
   executes through the agent.
4. **Live test** lives in ``test_live_ollama.py`` (opt-in via
   ``OLLAMA_LIVE=1``; never pulls models).
"""

from __future__ import annotations

import io
import json
import threading
import urllib.error
from collections.abc import Iterator, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from agent_core import (
    Agent,
    ChatMessage,
    ModelGateway,
    ModelPlanner,
    ModelRequest,
    OllamaProvider,
    PlanningError,
    ProviderConfigurationError,
    ProviderError,
    Settings,
    TransientProviderError,
)
from agent_core.demo_tools import DemoTool
from agent_core.planner import plan_json_schema
from agent_core.providers.base import Capability
from agent_core.providers.ollama_provider import DEFAULT_BASE_URL
from agent_core.tasks import TaskState
from agent_core.tools import ToolRegistry
from conftest import DEMO_PLAN_JSON, FIXED_NOW

REQ = ModelRequest(messages=[ChatMessage(role="user", content="hi")])


def chat_body(content: str, *, model: str = "phi3", usage: bool = True) -> bytes:
    """A well-formed /api/chat response body."""
    body: dict[str, Any] = {
        "model": model,
        "message": {"role": "assistant", "content": content},
        "done": True,
    }
    if usage:
        body["prompt_eval_count"] = 5
        body["eval_count"] = 3
    return json.dumps(body).encode("utf-8")


def plan_body() -> bytes:
    return chat_body(DEMO_PLAN_JSON)


def http_error(status: int, body: bytes) -> urllib.error.HTTPError:
    """A urllib HTTPError as raised by the real transport for non-2xx."""
    hdrs: Any = None  # no response headers in the canned error
    return urllib.error.HTTPError(
        "http://localhost:11434/api/chat", status, "error", hdrs, io.BytesIO(body)
    )


class FakeTransport:
    """Scripted :class:`OllamaTransport` — no network, fully recorded.

    ``post`` items are response bytes or exceptions to raise; ``lines``
    items are per-stream-call lists of the same. The last script entry
    repeats, mirroring :class:`ScriptedProvider` in the gateway tests.
    """

    def __init__(
        self,
        *,
        post: Sequence[bytes | Exception] = (),
        lines: Sequence[Sequence[bytes | Exception]] = (),
    ) -> None:
        assert post or lines, "FakeTransport needs a script"
        self._post = list(post)
        self._lines = [list(script) for script in lines]
        self.post_calls: list[dict[str, Any]] = []
        self.line_calls: list[dict[str, Any]] = []
        self.timeouts: list[float] = []

    def post(self, path: str, payload: dict[str, Any], *, timeout_s: float) -> bytes:
        assert path == "/api/chat"
        self.post_calls.append(payload)
        self.timeouts.append(timeout_s)
        item = self._post.pop(0) if len(self._post) > 1 else self._post[0]
        if isinstance(item, Exception):
            raise item
        return item

    def stream_lines(
        self, path: str, payload: dict[str, Any], *, timeout_s: float
    ) -> Iterator[bytes]:
        assert path == "/api/chat"
        self.line_calls.append(payload)
        self.timeouts.append(timeout_s)
        script = self._lines.pop(0) if len(self._lines) > 1 else self._lines[0]

        def generate() -> Iterator[bytes]:
            for item in script:
                if isinstance(item, Exception):
                    raise item
                yield item

        return generate()


def make_provider(*, model: str = "phi3", **scripted: Any) -> tuple[OllamaProvider, FakeTransport]:
    transport = FakeTransport(**scripted)
    return OllamaProvider(model=model, transport=transport), transport


# ---------------------------------------------------------------------------
# complete(): payload mapping and response parsing
# ---------------------------------------------------------------------------


class TestComplete:
    def test_happy_path_parses_content_model_and_usage(self) -> None:
        provider, transport = make_provider(post=[chat_body("pong")])
        response = provider.complete(REQ)
        assert response.content == "pong"
        assert response.model == "phi3"
        assert response.usage == {
            "prompt_tokens": 5,
            "completion_tokens": 3,
            "total_tokens": 8,
        }
        assert transport.post_calls[0]["model"] == "phi3"
        assert transport.post_calls[0]["stream"] is False

    def test_payload_maps_messages_options_and_json_format(self) -> None:
        request = ModelRequest(
            messages=[
                ChatMessage(role="system", content="sys"),
                ChatMessage(role="user", content="hi"),
            ],
            temperature=0.2,
            max_tokens=64,
            response_format={"type": "json_object", "schema": plan_json_schema()},
        )
        provider, transport = make_provider(post=[chat_body("{}")])
        provider.complete(request)
        payload = transport.post_calls[0]
        assert payload["messages"] == [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
        ]
        # Ollama option names: temperature stays, max tokens is num_predict.
        assert payload["options"] == {"temperature": 0.2, "num_predict": 64}
        assert payload["format"] == "json"
        # Schema is intentionally NOT sent: prompt + post-validation own it.
        assert "schema" not in payload

    def test_options_and_format_omitted_without_contract(self) -> None:
        provider, transport = make_provider(post=[chat_body("plain")])
        provider.complete(REQ)
        payload = transport.post_calls[0]
        assert "options" not in payload
        assert "format" not in payload

    def test_request_model_overrides_configured_model(self) -> None:
        provider, transport = make_provider(post=[chat_body("x", model="mistral")])
        response = provider.complete(ModelRequest(messages=REQ.messages, model="mistral"))
        assert transport.post_calls[0]["model"] == "mistral"
        assert response.model == "mistral"

    def test_missing_usage_counts_yield_no_usage(self) -> None:
        provider, _ = make_provider(post=[chat_body("hi", usage=False)])
        assert provider.complete(REQ).usage is None

    def test_timeout_setting_reaches_transport(self) -> None:
        provider, transport = make_provider(post=[chat_body("hi")])
        provider.complete(REQ)
        assert transport.timeouts == [60.0]


# ---------------------------------------------------------------------------
# Configuration (requirement: no API key for local integration)
# ---------------------------------------------------------------------------


class TestConfiguration:
    def test_missing_model_rejected_naming_env_vars(self) -> None:
        for missing in (None, "", "   "):
            with pytest.raises(ProviderConfigurationError) as excinfo:
                OllamaProvider(model=missing)
            message = str(excinfo.value)
            assert "OLLAMA_MODEL" in message
            assert "MODEL_NAME" in message
            assert "no API key" in message

    def test_default_base_url_is_localhost_ollama(self) -> None:
        provider = OllamaProvider(model="phi3")
        assert provider._base_url == DEFAULT_BASE_URL == "http://localhost:11434"

    def test_custom_base_url_normalizes_trailing_slash(self) -> None:
        provider = OllamaProvider(model="phi3", base_url="http://127.0.0.1:11434/")
        assert provider._base_url == "http://127.0.0.1:11434"

    def test_non_http_base_url_rejected(self) -> None:
        with pytest.raises(ProviderConfigurationError, match="OLLAMA_BASE_URL"):
            OllamaProvider(model="phi3", base_url="ftp://localhost")

    def test_non_positive_timeout_rejected(self) -> None:
        with pytest.raises(ProviderConfigurationError, match="timeout"):
            OllamaProvider(model="phi3", timeout_s=0)

    def test_capabilities_declared(self) -> None:
        provider = OllamaProvider(model="phi3", transport=FakeTransport(post=[b"{}"]))
        assert provider.capabilities == frozenset(
            {Capability.TEXT, Capability.STREAMING, Capability.STRUCTURED_OUTPUT}
        )
        assert Capability.VISION not in provider.capabilities
        assert Capability.EMBEDDINGS not in provider.capabilities

    def test_embeddings_raise_not_implemented(self) -> None:
        provider = OllamaProvider(model="phi3", transport=FakeTransport(post=[b"{}"]))
        with pytest.raises(ProviderError, match="embeddings"):
            provider.embed(["text"])


# ---------------------------------------------------------------------------
# Error handling (requirement: connection, missing model, timeout, malformed)
# ---------------------------------------------------------------------------


class TestErrors:
    def test_connection_refused_is_transient_and_names_base_url(self) -> None:
        error = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        provider, _ = make_provider(post=[error])
        with pytest.raises(TransientProviderError) as excinfo:
            provider.complete(REQ)
        message = str(excinfo.value)
        assert "not reachable" in message
        assert DEFAULT_BASE_URL in message

    def test_direct_timeout_is_transient(self) -> None:
        provider, _ = make_provider(post=[TimeoutError("timed out")])
        with pytest.raises(TransientProviderError, match="timed out after 60s"):
            provider.complete(REQ)

    def test_urlerror_wrapped_timeout_is_transient(self) -> None:
        provider, _ = make_provider(post=[urllib.error.URLError(TimeoutError("slow"))])
        with pytest.raises(TransientProviderError, match="timed out"):
            provider.complete(REQ)

    def test_model_not_found_404_is_configuration_error_with_pull_hint(self) -> None:
        error = http_error(404, b'{"error": "model \'ghost\' not found, try pulling it first"}')
        provider, _ = make_provider(model="ghost", post=[error])
        with pytest.raises(ProviderConfigurationError) as excinfo:
            provider.complete(REQ)
        message = str(excinfo.value)
        assert "ghost" in message
        assert "ollama pull ghost" in message
        assert "OLLAMA_MODEL" in message

    def test_model_not_found_inside_200_body_is_configuration_error(self) -> None:
        provider, _ = make_provider(model="ghost", post=[b'{"error": "model \'ghost\' not found"}'])
        with pytest.raises(ProviderConfigurationError, match="ollama pull ghost"):
            provider.complete(REQ)

    def test_404_on_unknown_endpoint_names_base_url(self) -> None:
        provider, _ = make_provider(post=[http_error(404, b'{"error": "page not found"}')])
        with pytest.raises(ProviderConfigurationError, match="OLLAMA_BASE_URL"):
            provider.complete(REQ)

    def test_server_errors_and_rate_limit_are_transient(self) -> None:
        for status in (500, 503, 429):
            provider, _ = make_provider(post=[http_error(status, b'{"error": "busy"}')])
            with pytest.raises(TransientProviderError, match=f"status {status}"):
                provider.complete(REQ)

    def test_auth_statuses_are_configuration_errors(self) -> None:
        for status in (401, 403):
            provider, _ = make_provider(post=[http_error(status, b'{"error": "nope"}')])
            with pytest.raises(ProviderConfigurationError, match="OLLAMA_BASE_URL"):
                provider.complete(REQ)

    def test_client_error_detail_is_bounded(self) -> None:
        huge = b'{"error": "' + b"x" * 1000 + b'"}'
        provider, _ = make_provider(post=[http_error(400, huge)])
        with pytest.raises(ProviderError) as excinfo:
            provider.complete(REQ)
        message = str(excinfo.value)
        assert "status 400" in message
        assert len(message) < 400

    def test_malformed_json_body_is_controlled_provider_error(self) -> None:
        provider, _ = make_provider(post=[b"<html>not json</html>"])
        with pytest.raises(ProviderError, match="not valid JSON"):
            provider.complete(REQ)

    def test_non_object_json_body_is_controlled(self) -> None:
        provider, _ = make_provider(post=[b"[1, 2, 3]"])
        with pytest.raises(ProviderError, match="not a JSON object"):
            provider.complete(REQ)

    def test_non_utf8_body_is_controlled(self) -> None:
        provider, _ = make_provider(post=[b"\xff\xfe\x00"])
        with pytest.raises(ProviderError, match="UTF-8"):
            provider.complete(REQ)

    def test_missing_message_is_controlled(self) -> None:
        provider, _ = make_provider(post=[b'{"model": "phi3", "done": true}'])
        with pytest.raises(ProviderError, match="malformed response"):
            provider.complete(REQ)

    def test_non_text_content_is_controlled(self) -> None:
        provider, _ = make_provider(post=[b'{"message": {"content": 42}}'])
        with pytest.raises(ProviderError, match="malformed response"):
            provider.complete(REQ)

    def test_unexpected_exception_is_bounded(self) -> None:
        provider, _ = make_provider(post=[ValueError("boom " * 100)])
        with pytest.raises(ProviderError, match="unexpected Ollama error") as excinfo:
            provider.complete(REQ)
        assert len(str(excinfo.value)) < 400


# ---------------------------------------------------------------------------
# Gateway integration (retry policy stays centralized)
# ---------------------------------------------------------------------------


class TestGatewayIntegration:
    def test_transient_error_is_retried_then_succeeds(self) -> None:
        refused = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        transport = FakeTransport(post=[refused, chat_body("second try")])
        sleeps: list[float] = []
        gateway = ModelGateway(
            OllamaProvider(model="phi3", transport=transport),
            max_retries=2,
            sleep=sleeps.append,
        )
        response = gateway.complete(REQ)
        assert response.content == "second try"
        assert len(transport.post_calls) == 2
        assert sleeps and sleeps[0] > 0

    def test_configuration_error_fails_fast_without_retry(self) -> None:
        error = http_error(404, b'{"error": "model \'ghost\' not found"}')
        transport = FakeTransport(post=[error])
        gateway = ModelGateway(
            OllamaProvider(model="ghost", transport=transport), max_retries=3, sleep=lambda _s: None
        )
        with pytest.raises(ProviderConfigurationError, match="ollama pull ghost"):
            gateway.complete(REQ)
        assert len(transport.post_calls) == 1

    def test_stream_is_delegated_without_retry(self) -> None:
        refused = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        transport = FakeTransport(lines=[[refused]])
        gateway = ModelGateway(OllamaProvider(model="phi3", transport=transport), max_retries=3)
        with pytest.raises(TransientProviderError):
            list(gateway.stream(REQ))
        assert len(transport.line_calls) == 1  # exactly one attempt

    def test_gateway_exposes_ollama_identity(self) -> None:
        transport = FakeTransport(post=[chat_body("x")])
        gateway = ModelGateway(OllamaProvider(model="phi3", transport=transport))
        assert gateway.name == "ollama"
        assert Capability.STREAMING in gateway.capabilities


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------


class TestStreaming:
    def test_yields_deltas_skipping_empty_and_done_only_lines(self) -> None:
        script = [
            b'{"message": {"role": "assistant", "content": "he"}}',
            b'{"message": {"role": "assistant", "content": ""}}',
            b'{"done": true, "done_reason": "stop"}',
            b'{"message": {"role": "assistant", "content": "llo"}}',
        ]
        provider, transport = make_provider(lines=[script])
        assert list(provider.stream(REQ)) == ["he", "llo"]
        assert transport.line_calls[0]["stream"] is True

    def test_error_line_mid_stream_is_translated(self) -> None:
        script = [
            b'{"message": {"role": "assistant", "content": "ok"}}',
            b'{"error": "model \'ghost\' not found"}',
        ]
        provider, _ = make_provider(model="ghost", lines=[script])
        chunks: list[str] = []
        with pytest.raises(ProviderConfigurationError, match="ollama pull ghost"):
            for chunk in provider.stream(REQ):
                chunks.append(chunk)
        assert chunks == ["ok"]  # delivered deltas are not retracted

    def test_malformed_stream_line_is_controlled(self) -> None:
        provider, _ = make_provider(lines=[[b"not-json"]])
        with pytest.raises(ProviderError, match="stream line was not valid JSON"):
            list(provider.stream(REQ))

    def test_non_object_stream_line_is_controlled(self) -> None:
        provider, _ = make_provider(lines=[[b'"just a string"']])
        with pytest.raises(ProviderError, match="stream line"):
            list(provider.stream(REQ))

    def test_connection_error_during_stream_is_transient(self) -> None:
        refused = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        provider, _ = make_provider(lines=[[refused]])
        with pytest.raises(TransientProviderError, match="not reachable"):
            list(provider.stream(REQ))


# ---------------------------------------------------------------------------
# Tool calling (plan-JSON contract — the architecture's tool loop)
# ---------------------------------------------------------------------------


class TestToolLoop:
    def test_planner_receives_json_mode_and_produces_plan(self) -> None:
        transport = FakeTransport(post=[plan_body()])
        gateway = ModelGateway(
            OllamaProvider(model="phi3", transport=transport), sleep=lambda _s: None
        )
        registry = ToolRegistry()
        registry.register(DemoTool())
        plan = ModelPlanner(gateway).plan("Run the demo tool.", registry.list_tools())
        assert plan.steps[0].tool_name == "demo_tool"
        # The Ollama payload carried native JSON mode for the plan contract.
        payload = transport.post_calls[0]
        assert payload["format"] == "json"
        assert any("demo_tool" in message["content"] for message in payload["messages"])

    def test_agent_executes_tool_end_to_end_through_ollama(self) -> None:
        """Full loop: Ollama HTTP (mocked) → gateway → planner → tool run."""
        transport = FakeTransport(post=[plan_body()])
        gateway = ModelGateway(
            OllamaProvider(model="phi3", transport=transport),
            sleep=lambda _s: None,
            max_retries=1,
        )
        agent = Agent.create_configured(
            settings=Settings(), gateway=gateway, clock=lambda: FIXED_NOW
        )
        task = agent.run("Run the demo tool.")
        assert task.state is TaskState.COMPLETED
        assert task.result == {"tool": "demo_tool", "message": "hi from test"}
        assert len(transport.post_calls) == 1

    def test_non_json_model_output_is_controlled_planning_error(self) -> None:
        transport = FakeTransport(post=[chat_body("I will not produce JSON")])
        gateway = ModelGateway(
            OllamaProvider(model="phi3", transport=transport), sleep=lambda _s: None
        )
        registry = ToolRegistry()
        registry.register(DemoTool())
        with pytest.raises(PlanningError, match="not valid JSON"):
            ModelPlanner(gateway).plan("Run the demo tool.", registry.list_tools())


# ---------------------------------------------------------------------------
# Real HTTP transport against a loopback server (still offline)
# ---------------------------------------------------------------------------


def _make_handler(
    responses: list[tuple[int, bytes]], received: list[dict[str, Any]]
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # stdlib naming
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            received.append(
                {
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type"),
                    "payload": json.loads(raw),
                }
            )
            status, body = responses.pop(0) if responses else (500, b'{"error": "no script"}')
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return  # keep test output clean

    return Handler


@pytest.fixture
def loopback() -> Iterator[tuple[str, list[tuple[int, bytes]], list[dict[str, Any]]]]:
    """A canned Ollama endpoint on 127.0.0.1 (no external network)."""
    responses: list[tuple[int, bytes]] = []
    received: list[dict[str, Any]] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(responses, received))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base_url, responses, received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class TestLoopbackHttp:
    def test_complete_over_real_http(self, loopback: Any) -> None:
        base_url, responses, received = loopback
        responses.append((200, chat_body("pong")))
        provider = OllamaProvider(model="phi3", base_url=base_url)
        response = provider.complete(REQ)
        assert response.content == "pong"
        assert received[0]["path"] == "/api/chat"
        assert received[0]["content_type"] == "application/json"
        assert received[0]["payload"]["model"] == "phi3"
        assert received[0]["payload"]["stream"] is False

    def test_model_not_found_over_real_http(self, loopback: Any) -> None:
        base_url, responses, _ = loopback
        responses.append((404, b'{"error": "model \'ghost\' not found, try pulling it first"}'))
        provider = OllamaProvider(model="ghost", base_url=base_url)
        with pytest.raises(ProviderConfigurationError, match="ollama pull ghost"):
            provider.complete(REQ)

    def test_stream_over_real_http(self, loopback: Any) -> None:
        base_url, responses, received = loopback
        body = (
            b'{"message": {"role": "assistant", "content": "he"}}\n'
            b'{"message": {"role": "assistant", "content": "llo"}}\n'
            b'{"done": true}\n'
        )
        responses.append((200, body))
        provider = OllamaProvider(model="phi3", base_url=base_url)
        assert list(provider.stream(REQ)) == ["he", "llo"]
        assert received[0]["payload"]["stream"] is True

    def test_connection_refused_over_real_http(self) -> None:
        probe = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler([], []))
        closed_port = probe.server_address[1]
        probe.server_close()  # bound then closed: connecting must be refused
        provider = OllamaProvider(model="phi3", base_url=f"http://127.0.0.1:{closed_port}")
        with pytest.raises(TransientProviderError, match="not reachable"):
            provider.complete(REQ)
