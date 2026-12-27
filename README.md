# AI Proxy v2

![Python](https://img.shields.io/badge/python-3.10%2B-blue) ![Coverage](https://img.shields.io/badge/coverage-95%25-brightgreen) ![Tests](https://img.shields.io/badge/tests-460-green) ![mypy](https://img.shields.io/badge/mypy-strict-blueviolet) ![pre--commit](https://img.shields.io/badge/pre--commit-enforced-orange) ![License](https://img.shields.io/badge/license-MIT-lightgrey)

**An API gateway and diagnostic proxy for LLM providers.** Exposes an OpenAI-compatible interface to clients while normalizing requests across heterogeneous upstream providers (OpenRouter, Google AI Studio, NVIDIA NIM, Fireworks, and others). Captures full request/response payloads, streaming SSE chunks, token usage, latencies, and costs — surfaced in a React-based inspector UI.

---

## 🌐 Debugging Dashboard

The built-in React UI gives developers instant visibility into model behavior: latencies, token counts (input / output / cached / reasoning), cost, and the **exact raw payloads** — both what the client sent and what was forwarded upstream, with mutations highlighted.

![Dashboard Screenshot](docs/images/dashboard.png)

---

## 🔍 Core Capabilities

### Request Inspection
- **Side-by-side payload diff** — client request vs. upstream-forwarded request, with every mutation the proxy applied visually distinguished
- **SSE stream reconstruction** — assembles chunk-by-chunk streaming responses, preserving reasoning/thought blocks and tool call deltas
- **Full-text search** over request contents and system prompts; filter by status code, model, or provider

### Chat Trajectory Reconstruction
Because the OpenAI API is stateless, individual requests carry no session context. The **Chat Workspace** groups them on the fly by system prompt / first user message to reconstruct multi-turn conversation threads — with one-click export to Markdown or JSON.

![Chat Workspace Screenshot](docs/images/chat_mode.png)

### Model Catalog
Lists all registered model names, wildcard patterns, alias expansions, and resolved upstream endpoints with their active parameter overrides.

---

## ⚡ Routing Engine

Resolves an incoming model name to an upstream provider through a **four-stage priority chain**:

| Priority | Mechanism | Example |
|---|---|---|
| **1** | Model name suffix (`+provider`) | `google/gemini-3.5-flash-lite+vertex` |
| **2** | Body parameters (`provider.order` / `provider.only`) | OpenRouter-style client hints |
| **3** | Exact model mapping in `config.yml` | `"gpt-4o" → openrouter:openai/gpt-4o` |
| **4** | Wildcard / glob fallback | `"claude-*"`, `"*"` catch-all |

Patterns use `fnmatch` glob syntax; matching is **case-insensitive** for provider slugs. Glob-mapped upstream model names are **pass-through** (the original name is preserved), while literal targets replace it exactly.

---

## 🔄 Protocol Normalization

The proxy normalizes OpenAI-compatible requests for each provider:

- **Vertex AI** — uses the proxy's Google ADC, translates Gemini thinking options, and requests token usage on streamed responses by default
- **Google AI Studio** — strips unsupported parameters (`frequency_penalty`, `seed`, `top_k`, …), maps `reasoning_effort` to `thinking_config.thinking_level`, requests token usage on streamed responses by default, and handles the Gemma 4 thinking toggle separately from Gemini
- **Fireworks** — rewrites model names to `accounts/fireworks/models/…` prefix, removes unsupported fields, normalises `reasoning.effort` → `reasoning_effort`
- **Headers** — strips hop-by-hop and proxy headers before forwarding; injects `Accept-Encoding: identity` to prevent compressed responses

---

## 🛡️ Security

- **In-memory SHA-256 hashing** — plaintext proxy keys are hashed immediately on load; **never stored** in the database, logs, or console output
- **Per-tenant key isolation (BYOK)** — routes authenticated with provider API keys can map each proxy key to a separate set of upstream keys in a gitignored `config.secrets.yml`
- **Credential masking in logs** — all stored headers and request bodies are run through a regex masker that redacts any field whose name matches `key|token|secret|password|authorization`
- **Client key bypass mode** (off by default) — accepts client-supplied provider keys and forwards them, without persisting them, only to the providers listed in `bypass.providers`; a model that routes elsewhere gets 403
- **Vertex authorization** — requires a registered proxy key and uses the proxy's Google ADC upstream

---

## 📦 Async Logging Pipeline

Request logging is **fully non-blocking** — it never adds latency to the proxied response:

1. The proxy handler enqueues a `LogEntry` into a **bounded async queue** (cap: 10 000 entries); if full, the entry is dropped with a warning rather than blocking
2. A background `asyncio.Task` drains the queue in **batches of 50** on a 5-second flush cycle
3. On shutdown, a `CancelledError` handler **flushes remaining entries** before the task exits
4. Provider IDs are resolved with a **batch-warm cache** — a single SQL query per flush batch covers all new provider names

---

## 🚦 Rate Limiter

Configured RPM limits (per provider) use a **sliding-window algorithm**. Requests that would exceed the window are **queued and delayed** rather than rejected — clients experience slightly higher latency instead of receiving a 429 for a limit that is the proxy's, not theirs.

---

## 🏗️ Request Flow

```mermaid
flowchart TD
    Client(["Client\n(OpenAI SDK / curl)"])

    subgraph Proxy ["AI Proxy v2 (FastAPI)"]
        Auth["Auth\nSHA-256 key validation"]
        Router["Routing Engine\n+suffix → body params → exact → wildcard"]
        RateLimit["Rate Limiter\nSliding-window queue"]
        Modify["Request Modifier\nParam injection / header rules"]
        Adapter["OpenAI Compat Adapter\nProtocol normalization per provider"]
        VertexAdapter["Vertex Adapter\nGoogle ADC and request normalization"]
        Logger["Async Log Queue\nnon-blocking enqueue"]
    end

    subgraph Providers ["Upstream Providers"]
        OR["OpenRouter"]
        GG["Google AI Studio"]
        VX["Vertex AI"]
        NV["NVIDIA NIM"]
        FW["Fireworks / others"]
    end

    DB[("PostgreSQL\nRequest logs")]
    UI["React Inspector UI"]

    Client -->|"POST /v1/chat/completions"| Auth
    Auth -->|"key valid"| Router
    Router --> RateLimit
    RateLimit --> Modify
    Modify --> Adapter & VertexAdapter
    Adapter -->|"normalized request"| OR & GG & NV & FW
    VertexAdapter -->|"normalized request"| VX
    OR & GG & NV & FW -->|"response / SSE stream"| Adapter
    VX -->|"response / SSE stream"| VertexAdapter
    Adapter & VertexAdapter --> Logger
    Logger -.->|"batch write\nevery 5s"| DB
    DB --> UI
```

---

## 🛠️ Stack

| Layer | Technology |
|---|---|
| Backend | Python 3.10+, FastAPI, Uvicorn |
| HTTP client | httpx (async, streaming) |
| Database | PostgreSQL 16, SQLAlchemy 2 (asyncio), asyncpg, Alembic |
| Structured logging | structlog |
| Frontend | React 18, TypeScript, Vite, Vitest |
| Reverse proxy | Traefik + automatic Let's Encrypt TLS |
| Deployment | Docker Compose, LXD container deploy script |

---

## 🧪 Code Quality

The project enforces a **full quality gate on every commit** via pre-commit hooks:

```
pre-commit → ruff (13 rule sets incl. bandit/security, bugbear, datetimez)
           → mypy --strict (warn_return_any, disallow_untyped_defs)
           → ESLint (frontend)
           → pytest --cov ≥ 95% (backend, 272 tests)
           → vitest --coverage ≥ 95% (frontend, 188 tests)
           → code size bounds check
```

Run the full gate locally:
```bash
make quality-check
```

Individual targets:
```bash
make test-all          # backend tests
make coverage          # backend tests + coverage report
make frontend-test     # frontend tests
make frontend-coverage # frontend tests + coverage report
make lint              # ruff + mypy
```

---

## 🚀 Quick Start

### 1. Configure environment
```bash
cp .env.example .env
```
```env
POSTGRES_PASSWORD=your-secure-password
OPENROUTER_API_KEY=sk-or-v1-...
GOOGLE_CLOUD_PROJECT=your-google-cloud-project
```

### 2. Configure secrets
```bash
cp config.secrets.example.yml config.secrets.yml
```
```yaml
api_keys:
  - "your-proxy-key"

ui_api_key: "your-ui-key"

key_mappings:
  "your-proxy-key":
    provider_keys:
      openrouter: "sk-or-v1-client-specific-key"
```
*`config.secrets.yml` is gitignored.* Only keys listed in `api_keys` (or in the `API_KEYS` environment variable) are accepted: without any, every request gets 401. A `key_mappings` entry works only for a key that is in `api_keys`.

### 3. Configure routing
Edit `config.yml` to map client-facing model names to upstream providers:
```yaml
providers:
  openrouter:
    type: openai_compatible
    endpoint: https://openrouter.ai/api/v1
  vertex:
    type: vertex_ai
    endpoint: "https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/endpoints/openapi"

model_mappings:
  "gpt-4o": "openrouter:openai/gpt-4o"
  "claude-*": "openrouter:anthropic/claude-3.5-sonnet"
  "google/*": "vertex:google/*"
  "*": "openrouter:*"
```

### Let clients bring their own provider key

The preferred way is a registered proxy key with its own upstream key: add it to `api_keys` and `key_mappings` (see above). The provider's key then stays on the proxy, and the client's other providers use the shared keys.

`bypass` accepts keys the proxy does not know and passes them upstream. List every provider that may receive them:
```yaml
bypass:
  enabled: true
  providers: [openrouter]
```
A model that routes to any other provider gets 403, and `/v1/models` lists only the models of these providers. With an empty list no key is forwarded. The proxy cannot tell whose key it is: with two providers listed, a key of one still reaches the other if the client asks for that provider's model, so list one provider to rule that out. **Upgrading:** `enabled: true` alone used to forward a key to any provider; now it needs `providers`.

### Restrict a provider to explicit requests

Set `explicit_only: true` on a provider that should never receive a request by default, for example because it keeps prompts:

```yaml
providers:
  arena:
    type: openai_compatible
    endpoint: https://api.arena.ai/v1
    explicit_only: true

model_mappings:
  "anthropic/claude-opus-5.5+arena": "arena:claude-opus-5-5"
```

Without `api_key_env`, the proxy reads the key from `ARENA_API_KEY`. Clients reach it by sending `anthropic/claude-opus-5.5+arena`, or `anthropic/claude-opus-5.5` with `"provider": {"only": ["arena"]}` (`order` also works). Any other mapping to that provider makes the config invalid: the model name must be `<model>+arena` with no other `+`, and neither side may contain a wildcard. With an invalid config the proxy refuses to start, and a hot reload keeps the previous config. The proxy does not fetch that provider's model list either, so `/v1/models` shows only the mapped names.

Access rules for an API key apply to the configured name, so blocking `*+arena` also blocks a request that selects Arena through `provider`. A request for a `+arena` model whose `provider.only` leaves Arena out gets a 404.

If a model has no Arena mapping, a request that insists on Arena gets a 404 and is not sent to another provider. A request insists on Arena when it uses `+arena`, `"only": ["arena"]`, or `"order": ["arena"]` with `"allow_fallbacks": false`. `"order": ["arena"]` without `allow_fallbacks: false` is a preference, so the model's usual provider serves it.

All these rules follow the `explicit_only` flag, not the name `arena`. To add another such service, describe it under `providers` with `explicit_only: true` and map its models as `<model>+<provider>`.

### Run Gemini on Vertex AI

Enable `aiplatform.googleapis.com` in the Google Cloud project you want to bill. Set `GOOGLE_CLOUD_PROJECT` in the proxy environment. The `vertex` provider uses the project in its global Vertex AI endpoint.

Set up Application Default Credentials (ADC) for the proxy process. For local development, use `gcloud auth application-default login`. On a server, grant the proxy's service account a role that includes `aiplatform.endpoints.predict` in the target project. [ADC setup](https://docs.cloud.google.com/docs/authentication/provide-credentials-adc) · [Vertex AI permissions](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/access-control)

For the certificate-based production setup, see [Set up and rotate Vertex credentials with Workload Identity Federation](docs/vertex-wif.md).

With Docker Compose, set `GOOGLE_CLOUD_PROJECT` and `GOOGLE_APPLICATION_CREDENTIALS=/run/google/adc.json` in the proxy's `.env`. Mount the ADC file from outside the checkout in your Compose override. The backend's container user needs read access to the file.

```yaml
services:
  backend:
    volumes:
      - /absolute/path/to/google-adc.json:/run/google/adc.json:ro
```

Recreate the backend with the Compose override to load the mount and environment. Send `google/gemini-3.5-flash-lite` to `/v1/chat/completions` with a key registered in `api_keys`. In the request inspector, look for provider `vertex` and model `google/gemini-3.5-flash-lite`.

The `google/*` wildcard defaults to Vertex. Older Gemini names map to supported successors in `config.yml`, including requests with legacy `+google-direct` or `+ai-studio` suffixes. `/v1/models` lists the explicit Vertex mappings for clients with registered proxy keys. Other Google names can be requested directly through `google/*`, subject to availability in the project and location. The managed Gemma 4 26B A4B route uses `google/gemma-4-26b-a4b-it-maas`. Its `:free` compatibility alias uses the project's Vertex billing.

`google/gemma-4-31b-it` uses OpenRouter and accepts its provider selectors. The `google/gemma-4-31b-it:free` alias uses OpenRouter's free model ID. Its `+ai-studio` variant and requests with `ai-studio` in `provider.order` use Google AI Studio. Configure `GEMINI_API_KEY` or a `google` provider key mapping for the direct route. AI Studio applies its own quota and billing tier. Older Gemma 2 27B and Gemma 3 4B, 12B, and 27B also use OpenRouter. Explicit NVIDIA aliases use NVIDIA and depend on model availability there.

#### Select a Vertex route

Carbon uses the EU endpoint by default. To select a route explicitly, use one of these model names or send `google/gemini-4-carbon` with `vertex-eu`, `vertex-global`, or `vertex-us` in `provider.order`. Use `provider.only` for a strict location restriction. If the selected Vertex provider or its alias falls outside that list, the proxy returns `404` before sending the request to Google.

| Model name | Vertex location | Provider in the inspector |
|---|---|---|
| `google/gemini-4-carbon` | `eu` | `vertex-eu` |
| `google/gemini-4-carbon+vertex-eu` | `eu` | `vertex-eu` |
| `google/gemini-4-carbon+vertex-global` | `global` | `vertex` |
| `google/gemini-4-carbon+vertex-us` | `us` | `vertex-us` |

The routes target the same Google Cloud project and authenticate with the proxy's ADC. The proxy checks access to the submitted model name and the resolved routing name when they differ. The latter is the configured route alias or the model name without an unconfigured suffix. Configure route aliases for other models in `model_mappings`. For example, `"google/gemini-3.5-flash+vertex-eu": "vertex-eu:google/gemini-3.5-flash"` adds a selectable EU route. [Vertex endpoints](https://docs.cloud.google.com/gemini-enterprise-agent-platform/resources/locations#multi-region-endpoints)

---

## 💻 Running Locally

```bash
# Start backend + DB
POSTGRES_PASSWORD=your-password docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d

# Start frontend dev server
cd frontend && npm install && npm run dev
```

| Endpoint | URL |
|---|---|
| API Gateway | `http://localhost:8000` |
| Web UI (Docker) | `http://localhost:3000` |
| Web UI (Vite dev) | `http://localhost:5173` |

**Hot-reload config** (after an in-place file update; restart `backend` if changes are not picked up):
```bash
make reload-config
# If changes are not picked up (known issue with bind-mounted config):
docker compose restart backend
```
> When updating only `config.yml` on a remote server, copy `config.yml` into `$DEPLOY_APP_DIR` and restart `backend` instead of running `scripts/deploy.sh` (which rebuilds images).

The Compose files bind-mount `config.yml` and `config.secrets.yml` individually.
Keep the existing file inode when updating them. Replacing a file atomically
(for example, an editor's save-by-rename or `mv`) leaves a running container
reading the old file; filesystem polling cannot repair that mount. After such
an update, recreate the backend container with the same Compose files you used
to start it, for example `docker compose up -d --force-recreate backend` in
production. A plain reload is insufficient.

### Production
```bash
DOMAIN=your.domain.com ACME_EMAIL=you@example.com docker compose up -d
```

---

## 📦 Connecting Clients

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://your.domain.com/v1",
    api_key="your-proxy-key",
)
response = client.chat.completions.create(
    model="gpt-4o-mini",
    messages=[{"role": "user", "content": "Hello"}],
)
```

```bash
curl https://your.domain.com/v1/chat/completions \
  -H "Authorization: Bearer your-proxy-key" \
  -H "Content-Type: application/json" \
  -d '{"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "Hello"}]}'
```

---

## 📁 Project Structure

```
backend/ai_proxy/
  adapters/    Upstream provider clients — OpenAI-compat adapter with per-provider normalization
  api/proxy/   FastAPI router — auth, rate limiting, streaming, logging orchestration
  api/ui/      UI backend — request/chat repositories, model catalog endpoints
  core/        Routing engine, rate limiter, key resolution, request modification rules
  config/      YAML loader, settings models, hot-reload watcher, startup validator
  logging/     Async batch logger, credential masker, log entry models
  db/          SQLAlchemy models, async engine, session factory
  services/    Model catalog builder (live upstream + static config merge)

frontend/src/
  app/         Workspace tabs: Requests, Chat, Models
  components/  Dashboard widgets, JSON viewer, diff highlighter
  api/         Typed API client layer

scripts/       deploy.sh (LXD remote sync + migration), check_code_limits.py
```

---

## 🚢 Deployment

```bash
cp deploy.env.example deploy.env   # set target host + credentials
make deploy
```

`scripts/deploy.sh` syncs the repository to a remote LXD container, provisions Docker if needed, applies Alembic migrations, and updates Traefik routes — **without leaking gitignored credentials** to the remote environment.

Deployment uses GNU tar's `--overwrite` to update existing files in place, so
`config.yml` remains visible through the running backend's file bind mount.
If a previous deployment has already left a stale mount, recreate the backend
once as described above. This fix does not add a config-only deployment target;
`make deploy` still runs the normal build and validation steps. In-place updates
are non-atomic: a concurrent reload or watcher may briefly read incomplete
content during transfer. Avoid manual reload while a transfer is in progress;
if a transfer fails, complete it before reloading. Deploy into regular files:
GNU tar's `--overwrite` can follow existing destination symlinks.

The deployment regression tests use local SSH/LXD stubs and exercise the real
tar pipeline followed by the reload API. An additional Linux Docker smoke test
checks visibility through a running container's actual file bind mount (it may
pull `alpine:3.21`):
```bash
cd backend
RUN_DOCKER_TESTS=1 python -m pytest tests/unit/test_deploy_config_reload.py -v
```

---

## 📄 License

MIT — see [LICENSE](LICENSE).

## Continuous integration

Every pull request runs backend lint/type checks and tests with coverage, frontend
lint/tests/build, and an isolated Docker integration stack. See [CI and merge
protection](docs/ci.md) for the required `CI required` check, local commands, and the
repository-owner setup that prevents merging failed or unchecked pull requests.
