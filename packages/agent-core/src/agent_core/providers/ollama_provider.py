"""Ollama local-model adapter (Phase 1).

Design notes:

- **No SDK, no API key.** Ollama exposes a plain HTTP API, so this adapter
  speaks it with the Python standard library (``urllib``) — zero new
  dependencies. Local Ollama requires no credentials; nothing key-like is
  ever read, stored, logged, or echoed in errors (requirement: local
  integration works with no API key). This module is the single approved
  raw-network client in core source (see ``NETWORK_CLIENT_ALLOWLIST`` in
  ``tests/test_security_boundaries.py``); every other forbidden-module
  control still applies here.
- **Configuration** comes from the environment via the factory:
  ``OLLAMA_BASE_URL`` (default ``http://localhost:11434``) and
  ``OLLAMA_MODEL`` (falling back to the generic ``MODEL_NAME``). There is
  no default model name: a name must be configured, because guessing one
  would only produce a confusing "model not found" at request time.
- **Structured output** maps the neutral ``response_format`` contract to
  Ollama's native ``format: "json"`` (JSON mode). The raw JSON-schema
  object form is intentionally not sent: it requires newer Ollama
  versions and closed schemas; plan reliability comes from prompt schema +
  post-validation in the planner — the same trade-off the OpenAI adapter
  makes for ``json_object`` mode.
- **Streaming** uses ``/api/chat`` with ``stream: true`` and parses the
  NDJSON chunk stream, yielding non-empty content deltas. Like the OpenAI
  adapter, streams are not retried by the gateway (they cannot be
  replayed safely).
- **Tool calling** flows through the architecture's plan-JSON contract
  (planner prompt + ``format: "json"``), not Ollama's native ``tools``
  parameter — the core sends no native tool schemas to any provider, so
  this adapter deliberately does not either.
- **Timeouts** are transport-level (``MODEL_TIMEOUT_S`` → ``timeout_s``)
  and map to :class:`~agent_core.errors.TransientProviderError` so the
  gateway may retry them. Retry policy lives only in the gateway.
- **Error messages are sanitized and bounded**: status codes and short
  detail only. Model output is untrusted data; validation happens in the
  planner.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any, Protocol

from ..errors import ProviderConfigurationError, ProviderError, TransientProviderError
from .base import Capability, ModelProvider, ModelRequest, ModelResponse

DEFAULT_BASE_URL = "http://localhost:11434"

#: Bounded detail from server errors — keeps messages useful but concise.
_DETAIL_LIMIT = 200


def _wants_json(response_format: dict[str, Any] | None) -> bool:
    """True when the neutral structured-output contract asks for JSON."""
    return response_format is not None and response_format.get("type") == "json_object"


class OllamaTransport(Protocol):
    """The HTTP surface the provider needs.

    Production uses :class:`UrllibOllamaTransport` (stdlib only). Tests
    inject a scripted fake so every behavior — including error paths — is
    exercised offline, without a running Ollama server.
    """

    def post(self, path: str, payload: dict[str, Any], *, timeout_s: float) -> bytes:
        """POST a JSON payload and return the raw response body."""

    def stream_lines(
        self, path: str, payload: dict[str, Any], *, timeout_s: float
    ) -> Iterator[bytes]:
        """POST a JSON payload and yield raw NDJSON lines."""


class UrllibOllamaTransport:
    """Stdlib HTTP transport for a local (or LAN) Ollama server."""

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")

    def post(self, path: str, payload: dict[str, Any], *, timeout_s: float) -> bytes:
        response = self._request(path, payload, timeout_s)
        with response:
            body: bytes = response.read()
            return body

    def stream_lines(
        self, path: str, payload: dict[str, Any], *, timeout_s: float
    ) -> Iterator[bytes]:
        response = self._request(path, payload, timeout_s)
        with response:
            for line in response:
                if line.strip():
                    yield line

    def _request(self, path: str, payload: dict[str, Any], timeout_s: float) -> Any:
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self._base_url + path,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # Non-2xx statuses raise urllib.error.HTTPError here; connection
        # failures raise URLError; socket timeouts raise TimeoutError.
        return urllib.request.urlopen(request, timeout=timeout_s)


class OllamaProvider(ModelProvider):
    """Local Ollama ``/api/chat`` adapter (no API key, no SDK)."""

    name = "ollama"
    capabilities = frozenset({Capability.TEXT, Capability.STREAMING, Capability.STRUCTURED_OUTPUT})

    def __init__(
        self,
        *,
        model: str | None,
        base_url: str | None = None,
        timeout_s: float = 60.0,
        transport: OllamaTransport | None = None,
    ) -> None:
        model_name = (model or "").strip()
        if not model_name:
            raise ProviderConfigurationError(
                "Ollama model is not configured; set OLLAMA_MODEL (or MODEL_NAME) to a model "
                "already pulled with `ollama pull <name>` — local Ollama requires no API key"
            )
        if timeout_s <= 0:
            raise ProviderConfigurationError("timeout_s must be > 0")
        self._model = model_name
        self._base_url = self._normalize_base_url(base_url)
        self._timeout_s = timeout_s
        # ``transport`` exists for tests (fake injection); production passes None.
        self._transport: OllamaTransport = (
            transport if transport is not None else UrllibOllamaTransport(self._base_url)
        )

    @staticmethod
    def _normalize_base_url(base_url: str | None) -> str:
        candidate = (base_url or "").strip().rstrip("/") or DEFAULT_BASE_URL
        if not candidate.startswith(("http://", "https://")):
            raise ProviderConfigurationError(
                f"OLLAMA_BASE_URL must be an http(s) URL, got {candidate[:_DETAIL_LIMIT]!r}"
            )
        return candidate

    def complete(self, request: ModelRequest) -> ModelResponse:
        model = request.model or self._model
        try:
            raw = self._transport.post(
                "/api/chat", self._payload(request, stream=False), timeout_s=self._timeout_s
            )
            body = self._decode_object(raw, context="response")
        except ProviderError:
            raise
        except Exception as exc:
            raise self._translate_error(exc, model) from exc
        return self._to_response(body, model)

    def stream(self, request: ModelRequest) -> Iterator[str]:
        """Yield non-empty content deltas from an Ollama NDJSON stream.

        Deliberately not retried: once a caller has consumed part of a
        response, replaying it could duplicate user-visible output.
        """
        model = request.model or self._model
        try:
            lines = self._transport.stream_lines(
                "/api/chat", self._payload(request, stream=True), timeout_s=self._timeout_s
            )
            for raw_line in lines:
                chunk = self._decode_object(raw_line, context="stream line")
                if chunk.get("error") is not None:
                    raise self._error_from_body_value(chunk["error"], model)
                message = chunk.get("message")
                if message is None:
                    continue  # done/heartbeat lines carry no message
                if not isinstance(message, dict):
                    raise ProviderError("Ollama stream line has a malformed 'message' field")
                content = message.get("content")
                if content is None:
                    continue
                if not isinstance(content, str):
                    raise ProviderError("Ollama stream line content is not text")
                if content:
                    yield content
        except ProviderError:
            raise
        except Exception as exc:
            raise self._translate_error(exc, model) from exc

    # ------------------------------------------------------------------
    # payload / response mapping
    # ------------------------------------------------------------------

    def _payload(self, request: ModelRequest, *, stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": request.model or self._model,
            "messages": [
                {"role": message.role, "content": message.content} for message in request.messages
            ],
            "stream": stream,
        }
        options: dict[str, Any] = {}
        if request.temperature is not None:
            options["temperature"] = request.temperature
        if request.max_tokens is not None:
            # Ollama's max-output-tokens option is ``num_predict``.
            options["num_predict"] = request.max_tokens
        if options:
            payload["options"] = options
        if _wants_json(request.response_format):
            payload["format"] = "json"  # native JSON mode; schema stays in the prompt
        return payload

    def _to_response(self, body: dict[str, Any], model: str) -> ModelResponse:
        if body.get("error") is not None:
            raise self._error_from_body_value(body["error"], model)
        message = body.get("message")
        if not isinstance(message, dict):
            raise ProviderError("Ollama response missing 'message' (malformed response)")
        content = message.get("content")
        if not isinstance(content, str):
            raise ProviderError("Ollama response missing message content (malformed response)")
        return ModelResponse(
            content=content,
            model=body.get("model") if isinstance(body.get("model"), str) else None,
            usage=self._usage_from(body),
        )

    @staticmethod
    def _usage_from(body: dict[str, Any]) -> dict[str, int] | None:
        prompt = body.get("prompt_eval_count")
        completion = body.get("eval_count")
        if isinstance(prompt, int) and isinstance(completion, int):
            return {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": prompt + completion,
            }
        return None

    @staticmethod
    def _decode_object(raw: bytes, *, context: str) -> dict[str, Any]:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProviderError(f"Ollama {context} was not valid UTF-8") from exc
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ProviderError(f"Ollama {context} was not valid JSON: {exc.msg}") from exc
        if not isinstance(data, dict):
            raise ProviderError(f"Ollama {context} was not a JSON object")
        return data

    # ------------------------------------------------------------------
    # error translation (bounded, secret-free)
    # ------------------------------------------------------------------

    def _translate_error(self, exc: Exception, model: str) -> ProviderError:
        if isinstance(exc, ProviderError):
            return exc
        if isinstance(exc, urllib.error.HTTPError):
            return self._map_status(exc.code, self._http_error_detail(exc), model)
        if isinstance(exc, urllib.error.URLError):
            reason = exc.reason
            if isinstance(reason, TimeoutError):
                return self._timeout_error()
            detail = str(reason)[:_DETAIL_LIMIT] or type(reason).__name__
            return TransientProviderError(f"Ollama is not reachable at {self._base_url}: {detail}")
        if isinstance(exc, TimeoutError):  # socket timeouts may surface directly
            return self._timeout_error()
        return ProviderError(
            f"unexpected Ollama error: {type(exc).__name__}: {str(exc)[:_DETAIL_LIMIT]}"
        )

    def _timeout_error(self) -> TransientProviderError:
        return TransientProviderError(
            f"Ollama request timed out after {self._timeout_s:g}s ({self._base_url})"
        )

    def _map_status(self, status: int, detail: str, model: str) -> ProviderError:
        lowered = detail.lower()
        if status == 404 and "model" in lowered and "not found" in lowered:
            return self._model_not_found_error(detail, model)
        if status == 404:
            return ProviderConfigurationError(
                f"Ollama endpoint not found (status 404) at {self._base_url}: "
                f"{detail[:_DETAIL_LIMIT]}; check OLLAMA_BASE_URL"
            )
        if status == 429 or status >= 500:
            return TransientProviderError(f"Ollama transient failure (status {status})")
        if status in (401, 403):
            return ProviderConfigurationError(
                f"Ollama rejected the request (status {status}); local Ollama needs no API "
                f"key — check OLLAMA_BASE_URL"
            )
        return ProviderError(
            f"Ollama rejected the request (status {status}): {detail[:_DETAIL_LIMIT]}"
        )

    def _model_not_found_error(self, detail: str, model: str) -> ProviderConfigurationError:
        return ProviderConfigurationError(
            f"Ollama model {model!r} not found at {self._base_url}: {detail[:_DETAIL_LIMIT]}; "
            f"pull it with `ollama pull {model}` or set OLLAMA_MODEL to a pulled model"
        )

    def _error_from_body_value(self, value: Any, model: str) -> ProviderError:
        """Translate an ``error`` field carried inside a JSON body."""
        detail = str(value)
        lowered = detail.lower()
        if "model" in lowered and "not found" in lowered:
            return self._model_not_found_error(detail, model)
        return ProviderError(f"Ollama error: {detail[:_DETAIL_LIMIT]}")

    @staticmethod
    def _http_error_detail(exc: urllib.error.HTTPError) -> str:
        """Bounded, structured detail from an HTTP error body when possible."""
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        if raw:
            try:
                data = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                data = None
            if isinstance(data, dict) and isinstance(data.get("error"), str):
                error_text: str = data["error"]
                return error_text[:_DETAIL_LIMIT]
        reason = str(getattr(exc, "reason", "") or "")
        return reason[:_DETAIL_LIMIT] or f"status {exc.code}"
