# PHASE 1 — Native Ollama Integration

**Status:** IMPLEMENTED · Branch `arena/479d1605-personal-ai-agent-1-1` ·
Supersedes nothing; Phase 0 report remains in `PHASE0_BASELINE.md`.

Phase 1 makes Ollama a first-class local model provider on the existing
vendor-neutral `ModelProvider` abstraction — no gateway replacement, no
agent-core rewrite, no new paid or downloaded dependencies, no model
downloads at any point.

---

## 1. Requirements coverage

| # | Requirement | Status |
| --- | --- | --- |
| 1 | Native Ollama `ModelProvider` implementation | ✅ `providers/ollama_provider.py` |
| 2 | `OLLAMA_BASE_URL`, default `http://localhost:11434` | ✅ constant + factory wiring + tests |
| 3 | `OLLAMA_MODEL` selection (falls back to generic `MODEL_NAME`; no guessed default) | ✅ factory precedence + tests |
| 4 | Wired into model gateway + provider factory | ✅ `SUPPORTED_PROVIDERS`, `create_provider`, `build_gateway` unchanged |
| 5 | All existing providers/behavior preserved | ✅ mock/openai untouched; full suite green |
| 6 | Tool calling when the model supports it | ✅ via the architecture's plan-JSON contract + native `format: "json"`; end-to-end tool-loop test (see §4) |
| 7 | Streaming if the architecture supports it | ✅ NDJSON `/api/chat` streaming behind the existing `ModelProvider.stream` |
| 8 | Clear handling of connection errors / missing models / timeouts / malformed responses | ✅ full taxonomy, §5 |
| 9 | Local integration requires no API key | ✅ constructor takes no credential; factory reads only `OLLAMA_*` non-secret vars |
| 10 | `.env.example` docs + setup instructions | ✅ `.env.example`, `README.md`, this report §7 |

Testing requirements: mock-based unit tests ✅ · factory/gateway
integration tests ✅ · tool-calling tests ✅ · streaming tests ✅ ·
error-handling tests ✅ · full existing suite preserved ✅ · live test
optional and never downloads models ✅.

## 2. Files changed

**New**

| File | Purpose |
| --- | --- |
| `packages/agent-core/src/agent_core/providers/ollama_provider.py` | `OllamaProvider` + `UrllibOllamaTransport` + `OllamaTransport` protocol (~340 lines, stdlib only) |
| `packages/agent-core/tests/test_ollama_provider.py` | 44 tests: fake-transport units, gateway integration, tool loop, loopback HTTP |
| `packages/agent-core/tests/test_live_ollama.py` | 1 opt-in live test (`OLLAMA_LIVE=1`, never pulls models) |
| `PHASE1_OLLAMA.md` | This report |

**Modified**

| File | Change |
| --- | --- |
| `providers/factory.py` | `"ollama"` in `SUPPORTED_PROVIDERS`; construction branch (`OLLAMA_MODEL` → `MODEL_NAME` → controlled error) |
| `providers/__init__.py`, `agent_core/__init__.py` | `OllamaProvider` export (+ `__all__`, package docstring) |
| `tests/test_provider_factory.py` | +9 factory/gateway integration tests (`TestOllamaSelection`) |
| `tests/test_security_boundaries.py` | `NETWORK_CLIENT_ALLOWLIST`: `urllib.request` approved for `providers/ollama_provider.py` **only** (user-approved, §4) |
| `.env.example` | Ollama block: setup steps, `OLLAMA_BASE_URL`, `OLLAMA_MODEL` |
| `README.md`, `ARCHITECTURE.md`, `SECURITY.md`, `BUILD_STATUS.md` | feature/status/docs rows |

No changes to: gateway, planner, executor, agent core, task manager, UI,
`Settings`, `requirements-dev.txt`, `pyproject.toml`, `data/`.

## 3. Architecture

```
planner / agent  ──►  ModelGateway (unchanged: normalize + retry)  ──►  ModelProvider
                                                                        ├─ MockModelProvider      (unchanged)
                                                                        ├─ OpenAIProvider         (unchanged)
                                                                        └─ OllamaProvider         (NEW)
                                                                             └─ OllamaTransport (Protocol)
                                                                                  ├─ UrllibOllamaTransport (production, stdlib)
                                                                                  └─ FakeTransport (tests, scripted)
```

Design decisions:

- **Transport protocol, not a vendor client.** `OllamaTransport`
  (`post` / `stream_lines` → raw bytes / line iterator) is the injectable
  seam — every unit test runs against a scripted fake; the production
  transport is ~40 lines of `urllib.request`. The provider owns all JSON
  decoding and error translation, so malformed data is handled identically
  regardless of transport.
- **Zero new dependencies.** stdlib `json` + `urllib` only. This is why
  the security-boundary allowlist exists (§4) instead of an SDK extra.
- **Retry policy stays centralized.** Timeouts and connection failures map
  to `TransientProviderError` (gateway retries with backoff);
  configuration problems map to `ProviderConfigurationError` (fail fast,
  never retried); everything else is a bounded `ProviderError`. The
  adapter itself never retries; `stream` is delegated without retry, same
  as OpenAI.
- **Secret-free by construction.** No credential parameter exists; error
  messages carry base URL, HTTP status, and ≤200 chars of server detail —
  never model output, never headers.

## 4. Two reported decisions (approved before implementation)

1. **Tool calling = plan-JSON contract** (user-approved): the core sends
   no native tool schemas to any provider (`ModelRequest` has no `tools`
   field); tool use flows through the planner's strict-JSON plan. The
   Ollama adapter honors that contract with native `format: "json"` and
   proves it end-to-end: mocked Ollama HTTP → gateway → planner →
   registered `demo_tool` executes (`test_agent_executes_tool_end_to_end_through_ollama`).
   Ollama's native `tools` API parameter is deliberately unused — it would
   be dead code until a later phase changes the shared contract.
2. **Security-control amendment** (user-approved): the Phase-0 static
   control forbids `urllib.request` in core source (network was meant to
   live only behind approved provider SDKs). Resolution: a file-scoped
   `NETWORK_CLIENT_ALLOWLIST` entry for `providers/ollama_provider.py`
   with an explanatory comment — the control stays active for every other
   file and every other forbidden module (the allowlisted file is still
   checked against `subprocess`, `socket`, `eval`, shell, …). Alternative
   (official `ollama` SDK extra + transitive `httpx`) was rejected to keep
   the integration dependency-free.

## 5. Supported API features & limitations

**Used from Ollama's `/api/chat`:**

| Feature | Mapping |
| --- | --- |
| chat completions | `messages` (`system`/`user`/`assistant` roles pass through) |
| model selection | `request.model` → `OLLAMA_MODEL`/`MODEL_NAME` |
| streaming | `stream: true` + NDJSON chunk parsing → content deltas |
| JSON mode (structured output / plan contract) | `format: "json"` |
| temperature | `options.temperature` |
| max tokens | `options.num_predict` (Ollama's name) |
| usage | `prompt_eval_count` / `eval_count` → `ModelResponse.usage` |
| server-echoed model | `ModelResponse.model` |
| errors | status/body → `Transient` / `ProviderConfiguration` / `Provider` (table §6) |

**Declared capabilities:** `text`, `streaming`, `structured_output`.
**Not declared (and why):**

- `vision` — `ModelRequest` carries no image input yet.
- `embeddings` — not implemented (base class raises a controlled error);
  RAG here is lexical. Possible follow-up: `/api/embed`.
- Native `tools` parameter — see decision §4.1.
- `format` schema objects — only plain `"json"` is sent (older-Ollama
  compatibility; same trade-off as OpenAI's `json_object` mode; schema
  lives in the prompt and is post-validated by the planner).
- Non-chat endpoints (`/api/generate`, `/api/embeddings`, `/api/show`,
  model listing/pulling) — out of scope; NOVA never pulls models.

## 6. Error-handling matrix (all unit-tested)

| Condition | Result | Gateway behavior |
| --- | --- | --- |
| Connection refused / DNS / unreachable base URL | `TransientProviderError("Ollama is not reachable at …")` | retried, then fails |
| Timeout (socket or wrapped) | `TransientProviderError("… timed out after Ns …")` | retried, then fails |
| HTTP 429 / 5xx | `TransientProviderError("… status N")` | retried, then fails |
| HTTP 404 model-not-found (status or 200-body) | `ProviderConfigurationError` + `ollama pull <model>` + `OLLAMA_MODEL` hint | fail fast, no retry |
| HTTP 404 other (bad endpoint) | `ProviderConfigurationError` + check `OLLAMA_BASE_URL` | fail fast |
| HTTP 401/403 | `ProviderConfigurationError` (no key needed locally — check URL) | fail fast |
| HTTP 400/other 4xx | `ProviderError("… status N: <≤200 chars>")` | fail fast |
| Malformed JSON / non-object / non-UTF-8 body | `ProviderError` ("malformed response …") | fail fast |
| Missing `message`/non-text `content` | `ProviderError` ("malformed response") | fail fast |
| Malformed stream line / mid-stream `error` field | `ProviderError` / translated (already-yielded deltas are not retracted) | stream not retried (by design) |
| Unexpected exception | `ProviderError` bounded to 200 chars | gateway normalizes |
| Missing model configuration | `ProviderConfigurationError` naming `OLLAMA_MODEL`/`MODEL_NAME`, "no API key" | fail fast at construction |

## 7. Example configuration & working setup

`.env` (see `.env.example` for the full commented block):

```text
MODEL_PROVIDER=ollama
OLLAMA_MODEL=llama3.2
# OLLAMA_BASE_URL=http://localhost:11434   # default, shown for clarity
# MODEL_TIMEOUT_S=60        # reused as the Ollama HTTP timeout
# MODEL_MAX_RETRIES=2       # gateway retries for transient failures
```

Working local setup (NOVA never downloads models — you pull once yourself):

```bash
# 1. Install Ollama (https://ollama.com) and make sure it is running:
ollama serve            # or the Ollama desktop app

# 2. Pull a model ONCE (outside NOVA — CI never does this):
ollama pull llama3.2

# 3. Configure NOVA and start it:
#    .env → MODEL_PROVIDER=ollama, OLLAMA_MODEL=llama3.2
uvicorn apps.backend.src.api:app --host 127.0.0.1 --port 8000

# 4. Optional live check (explicit opt-in, still no downloads):
OLLAMA_LIVE=1 OLLAMA_MODEL=llama3.2 .venv/bin/python -m pytest -m live -k ollama
```

Programmatic use (no server, no key):

```python
from agent_core import ChatMessage, ModelRequest, Settings, build_gateway

gateway = build_gateway(Settings(model_provider="ollama"), env={"OLLAMA_MODEL": "llama3.2"})
response = gateway.complete(ModelRequest(messages=[ChatMessage(role="user", content="hi")]))
print(response.content, response.usage)
```

## 8. Test results (offline default suite)

| Check | Command | Result |
| --- | --- | --- |
| Test suite (all four suites) | `.venv/bin/python -m pytest` | **1009 passed, 5 skipped** (Phase 0: 956/4 → +53 new, +1 opt-in skip) |
| New Ollama unit/integration | `pytest packages/agent-core/tests/test_ollama_provider.py` | **44 passed** |
| Factory/gateway wiring | `pytest packages/agent-core/tests/test_provider_factory.py` | **17 passed, 2 skipped** (pre-existing `openai`-extra skips) |
| Live Ollama (opt-in) | `pytest -m live -k ollama` without env | **1 skipped** (by design) |
| Type check (strict) | `.venv/bin/mypy` | **Success: no issues in 203 files** |
| Lint / format | `ruff check .` / `ruff format --check .` | **PASS / 226 files formatted** |
| Byte-compile | `compileall` | **PASS** |

New-test breakdown (all offline): payload mapping (JSON mode, `num_predict`,
roles, precedence) · configuration (missing model, base-URL default/
normalization/scheme, timeout, capabilities) · error taxonomy (17 cases) ·
gateway integration (retry-then-success, fail-fast config error, stream
no-retry) · streaming (deltas, empty/done lines, mid-stream error,
malformed lines) · plan-JSON tool loop (planner + full agent execution) ·
loopback HTTP (real `urllib` transport against `127.0.0.1` canned server:
complete, 404, stream, connection-refused).

Skips (5, all pre-existing pattern): 3 need the optional `openai` extra,
1 needs `OPENAI_API_KEY`, 1 (new) needs `OLLAMA_LIVE=1` + `OLLAMA_MODEL`.

## 9. Remaining compatibility issues / known limitations

1. **Plan quality is model-dependent.** Small local models sometimes emit
   invalid plan JSON → controlled `PlanningError` (task fails cleanly with
   "planning failed"); it never reaches the executor. Retry by increasing
   `MODEL_MAX_RETRIES` only helps transient transport errors, not bad JSON.
2. **No `OLLAMA_MODEL` default by design** — setting
   `MODEL_PROVIDER=ollama` without a model fails fast with an actionable
   message instead of guessing a model name.
3. **`/api/chat` only.** No embeddings (`Capability.EMBEDDINGS` remains
   unimplemented), no `/api/generate`, no model management endpoints.
4. **Plain `format: "json"`** (not schema-constrained decoding): schemas
   in `response_format["schema"]` are advisory and enforced by the
   planner's post-validation, matching the OpenAI adapter's `json_object`
   behavior.
5. **Single-request-per-call sync transport.** No connection pooling; fine
   for a local agent workload. Async support would require an async
   `ModelProvider` contract (future phase).
6. **`ollama pull` is out of scope** — NOVA reports the exact pull command
   in the missing-model error but never executes it (no subprocess in core).
7. **Native Ollama `tools` parameter unused** until the shared
   `ModelRequest` contract gains tools (decision §4.1, forward-compatible
   seam intentionally not shipped as dead code).

## 10. Phase 2 readiness

Phase 1 complete and reported; **stopping here before Phase 2** as
instructed. Suggested Phase 2 entry point: the multi-agent design review
(architecture decision to be reported before implementation).
