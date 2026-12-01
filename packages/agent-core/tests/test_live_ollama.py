"""Opt-in live Ollama test — SKIPPED unless explicitly enabled.

Talks to a local Ollama server that you already run. It NEVER pulls or
downloads models: the model named by ``OLLAMA_MODEL`` must already exist
(``ollama list`` to check). Run explicitly (never in the default offline
suite):

    OLLAMA_LIVE=1 OLLAMA_MODEL=<pulled-model> .venv/bin/python -m pytest -m live

Without ``OLLAMA_LIVE=1`` (or without a model name) the test is skipped, so
the default suite stays offline, deterministic, and CI-safe.
"""

from __future__ import annotations

import os

import pytest
from agent_core import ChatMessage, ModelRequest, Settings, build_gateway

LIVE = pytest.mark.skipif(
    not os.environ.get("OLLAMA_LIVE") or not os.environ.get("OLLAMA_MODEL"),
    reason="OLLAMA_LIVE / OLLAMA_MODEL not set — live Ollama test skipped (offline default)",
)


@LIVE
@pytest.mark.live
def test_live_ollama_completes_a_local_chat() -> None:
    settings = Settings(
        model_provider="ollama",
        model_timeout_s=60.0,
        model_max_retries=1,
    )
    # OLLAMA_BASE_URL / OLLAMA_MODEL are read from the environment by the
    # factory; no API key is involved anywhere.
    gateway = build_gateway(settings)
    response = gateway.complete(
        ModelRequest(
            messages=[ChatMessage(role="user", content="Reply with the single word: pong")],
        )
    )
    assert response.content.strip()
    # The server echoes which model actually answered.
    assert response.model is not None
