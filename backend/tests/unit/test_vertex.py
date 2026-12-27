import asyncio
import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from google.auth.credentials import TokenState
from google.auth.exceptions import DefaultCredentialsError
from httpx import AsyncClient

from ai_proxy.adapters.registry import build_registry, get_adapter_registry
from ai_proxy.adapters.vertex import VertexAdapter
from ai_proxy.api.proxy import router as proxy_router
from ai_proxy.api.proxy import streaming as proxy_streaming
from ai_proxy.config.loader import get_app_config, load_config
from ai_proxy.config.settings import AccessRule, BypassConfig
from ai_proxy.core.routing import resolve_model
from ai_proxy.security.auth import hash_api_key
from ai_proxy.services.model_catalog import get_proxy_model_catalog

ALIAS = "google/gemini-3.5-flash-lite+vertex"
UPSTREAM_MODEL = "google/gemini-3.5-flash-lite"
CARBON_MODEL = "google/gemini-4-carbon"
GEMMA_31B = "google/gemma-4-31b-it"
PROJECT_ENDPOINT = "https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/endpoints/openapi"


class FakeCredentials:
    def __init__(self) -> None:
        self.token = ""
        self.token_state = TokenState.INVALID
        self.refreshes = 0

    def refresh(self, _request) -> None:
        self.refreshes += 1
        self.token = f"test-google-token-{self.refreshes}"
        self.token_state = TokenState.FRESH


@pytest.fixture
def vertex(monkeypatch: pytest.MonkeyPatch) -> VertexAdapter:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "sample-project")
    config = load_config(str(Path(__file__).resolve().parents[3] / "config.yml"))
    config.api_keys = ["demo"]
    config.providers["vertex"].headers["X-Operator-Header"] = "configured"
    adapter = build_registry(config)["vertex"]
    assert isinstance(adapter, VertexAdapter)
    return adapter


async def test_config_uses_vertex_even_if_openrouter_lists_a_google_model(monkeypatch):
    config = load_config(str(Path(__file__).resolve().parents[3] / "config.yml"))
    registry = build_registry(config)
    monkeypatch.setattr("ai_proxy.core.routing.get_app_config", lambda: config)
    monkeypatch.setattr(
        registry["openrouter"],
        "list_models",
        AsyncMock(return_value=[{"id": "google/gemini-unmapped"}, {"id": "other/example"}]),
    )
    for name in ("fireworks", "nvidia", "kilocode", "google"):
        monkeypatch.setattr(registry[name], "list_models", AsyncMock(return_value=[]))

    catalog = await get_proxy_model_catalog(config=config, registry=registry)
    assert "google/gemini-unmapped" not in catalog
    assert catalog["other/example"].provider_name == "openrouter"

    for requested, upstream in (
        ("google/gemini-unmapped", "google/gemini-unmapped"),
        ("google/gemini-2.5-flash-lite+google-direct", UPSTREAM_MODEL),
        ("kilocode/google/gemini-2.5-flash-lite", UPSTREAM_MODEL),
        ("google/gemma-4-26b-a4b-it:free+ai-studio", "google/gemma-4-26b-a4b-it-maas"),
    ):
        route = await resolve_model(requested, {"provider": {"order": ["openrouter"]}})
        assert route.provider_name == "vertex"
        assert route.mapped_model == upstream


@pytest.mark.usefixtures("vertex")
@pytest.mark.parametrize(
    ("requested_model", "provider", "provider_name", "upstream_model"),
    [
        (GEMMA_31B, {"only": ["Crusoe"], "allow_fallbacks": False}, "openrouter", GEMMA_31B),
        (GEMMA_31B, {"order": ["parasail"], "allow_fallbacks": False}, "openrouter", GEMMA_31B),
        (f"{GEMMA_31B}:free", {}, "openrouter", f"{GEMMA_31B}:free"),
        (f"{GEMMA_31B}:free", {"order": ["ai-studio"]}, "google", "gemma-4-31b-it"),
        (f"{GEMMA_31B}:free+ai-studio", {}, "google", "gemma-4-31b-it"),
        (f"{GEMMA_31B}+nim", {}, "nvidia", GEMMA_31B),
        (f"nvidia/{GEMMA_31B}", {}, "nvidia", GEMMA_31B),
    ],
)
async def test_gemma_31b_routes_keep_provider_selection(
    client, monkeypatch, requested_model, provider, provider_name, upstream_model
):
    monkeypatch.setattr(proxy_router, "enqueue_log", AsyncMock())
    hosts = {
        "openrouter": "openrouter.ai",
        "google": "generativelanguage.googleapis.com",
        "nvidia": "integrate.api.nvidia.com",
    }

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == hosts[provider_name]
        body = json.loads(request.content)
        assert body["model"] == upstream_model
        if provider_name == "google":
            assert "provider" not in body
            assert body["extra_body"]["google"]["thinking_config"]["thinking_level"] == "high"
        else:
            assert body["provider"] == provider
            assert body["reasoning"] == {"effort": "low"}
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: AsyncClient(transport=transport, **kwargs))
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer demo"},
        json={"model": requested_model, "provider": provider, "reasoning": {"effort": "low"}},
    )

    assert response.status_code == 200
    assert response.json()["ai_proxy_route"] == f"{provider_name}:{upstream_model}"


@pytest.mark.usefixtures("vertex")
@pytest.mark.parametrize("use_native_thinking", [False, True])
async def test_legacy_google_direct_preserves_the_request_thinking_settings(use_native_thinking):
    route = await resolve_model("google/gemini-2.5-flash-lite+google-direct")
    assert isinstance(route.adapter, VertexAdapter)
    payload = {"model": route.mapped_model, "reasoning": {"effort": "none" if use_native_thinking else "low"}}
    if use_native_thinking:
        payload["extra_body"] = {"google": {"thinking_config": {"thinking_level": "high"}}}
        payload["reasoning_effort"] = "medium"

    prepared = route.adapter._prepare_request_body(payload)
    assert "reasoning" not in prepared
    if use_native_thinking:
        assert "reasoning_effort" not in prepared
        assert prepared["extra_body"] == payload["extra_body"]
    else:
        assert prepared["reasoning_effort"] == "low"


@pytest.mark.usefixtures("vertex")
@pytest.mark.parametrize(
    ("settings", "thinking_options"),
    [
        ({"reasoning": {"effort": "none"}}, {}),
        ({"reasoning_effort": "none"}, {}),
        ({"reasoning_effort": "minimal", "include": ["reasoning.encrypted_content"]}, {"include_thoughts": True}),
    ],
)
@pytest.mark.parametrize(
    ("model", "mapped_model", "level"),
    [
        ("google/gemini-2.5-flash+google-direct", "google/gemini-3.5-flash", "MINIMAL"),
        ("google/gemini-3.7-flash", "google/gemini-3.7-flash", "LOW"),
        ("google/gemini-3.8-flash", "google/gemini-3.8-flash", "LOW"),
    ],
)
async def test_gemini_uses_supported_minimum_thinking(settings, thinking_options, model, mapped_model, level):
    route = await resolve_model(model)
    prepared = route.adapter._prepare_request_body({"model": route.mapped_model, **settings})

    assert prepared == {
        "model": mapped_model,
        "extra_body": {"google": {"thinking_config": {**thinking_options, "thinking_level": level}}},
    }


def test_vertex_forwards_none_for_unlisted_gemini_model(vertex):
    model = "google/gemini-example"
    prepared = vertex._prepare_request_body({"model": model, "reasoning": {"effort": "none"}})
    assert prepared == {"model": model, "reasoning_effort": "none"}


@pytest.mark.usefixtures("vertex")
@pytest.mark.parametrize(
    ("settings", "native", "expected"),
    [
        ({"reasoning": {"effort": "high"}}, None, True),
        ({"reasoning": {"effort": "none"}}, None, False),
        ({"reasoning": {"effort": "high"}}, False, False),
        ({"reasoning_effort": "high"}, None, True),
    ],
)
async def test_managed_gemma_uses_native_thinking_toggle(settings, native, expected):
    route = await resolve_model("google/gemma-4-26b-a4b-it")
    assert route.mapped_model == "google/gemma-4-26b-a4b-it-maas"
    template_options = {"custom_option": "retained"}
    if native is not None:
        template_options["enable_thinking"] = native
    original_options = dict(template_options)
    payload = {
        "model": route.mapped_model,
        **settings,
        "chat_template_kwargs": template_options,
    }

    prepared = route.adapter._prepare_request_body(payload)

    assert prepared == {
        "model": route.mapped_model,
        "chat_template_kwargs": {"custom_option": "retained", "enable_thinking": expected},
    }
    assert template_options == original_options


@pytest.mark.usefixtures("vertex")
@pytest.mark.parametrize("native_include", [False, True])
async def test_legacy_google_direct_include_uses_native_thinking_settings(native_include):
    route = await resolve_model("google/gemini-3.1-flash-lite+google-direct")
    assert isinstance(route.adapter, VertexAdapter)
    google_options = {"other_option": "retained"}
    payload = {
        "model": route.mapped_model,
        "reasoning": {"effort": "low"},
        "extra_body": {"google": google_options},
    }
    if native_include:
        google_options["thinking_config"] = {"include_thoughts": True}
    else:
        payload["include"] = ["reasoning.encrypted_content"]
    original_options = deepcopy(google_options)

    prepared = route.adapter._prepare_request_body(payload)

    assert "include" not in prepared
    assert "reasoning_effort" not in prepared
    assert prepared["extra_body"] == {
        "google": {"other_option": "retained", "thinking_config": {"include_thoughts": True, "thinking_level": "LOW"}},
    }
    assert payload["extra_body"] == {"google": original_options}


@pytest.mark.usefixtures("vertex")
@pytest.mark.parametrize(
    ("suffix", "provider", "provider_name", "location", "hostname"),
    [
        ("", {}, "vertex-eu", "eu", "aiplatform.eu.rep.googleapis.com"),
        ("+vertex-eu", {"order": ["vertex-us"]}, "vertex-eu", "eu", "aiplatform.eu.rep.googleapis.com"),
        ("+vertex-us", {}, "vertex-us", "us", "aiplatform.us.rep.googleapis.com"),
        ("+vertex-global", {}, "vertex", "global", "aiplatform.googleapis.com"),
        ("", {"order": ["vertex-global"]}, "vertex", "global", "aiplatform.googleapis.com"),
        ("", {"only": ["vertex-global"]}, "vertex", "global", "aiplatform.googleapis.com"),
        ("", {"only": ["vertex-eu"]}, "vertex-eu", "eu", "aiplatform.eu.rep.googleapis.com"),
    ],
)
async def test_carbon_vertex_endpoint(client, monkeypatch, suffix, provider, provider_name, location, hostname):
    credentials = FakeCredentials()
    monkeypatch.setattr("ai_proxy.adapters.vertex.google.auth.default", lambda **_: (credentials, None))
    monkeypatch.setattr(proxy_router, "enqueue_log", AsyncMock())

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == hostname
        expected_path = f"/v1/projects/sample-project/locations/{location}/endpoints/openapi/chat/completions"
        assert request.url.path == expected_path
        assert request.headers["authorization"] == "Bearer test-google-token-1"
        body = json.loads(request.content)
        assert body["model"] == CARBON_MODEL
        assert "provider" not in body
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: AsyncClient(transport=transport, **kwargs))
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer demo"},
        json={"model": CARBON_MODEL + suffix, "provider": provider},
    )

    assert response.status_code == 200
    assert response.json()["ai_proxy_route"] == f"{provider_name}:{CARBON_MODEL}"


@pytest.mark.usefixtures("vertex")
@pytest.mark.parametrize(
    ("model", "only"),
    [
        ("google/gemini-3.5-flash", ["vertex-eu"]),
        (f"{CARBON_MODEL}+vertex-global", ["vertex-eu"]),
    ],
)
async def test_vertex_rejects_a_route_outside_provider_only(client, monkeypatch, model, only):
    acquire = AsyncMock(side_effect=AssertionError("Resolved Vertex route must be rejected before ADC"))
    monkeypatch.setattr(VertexAdapter, "_access_token", acquire)

    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer demo"},
        json={"model": model, "provider": {"only": only}},
    )

    assert response.status_code == 404
    assert "provider.only" in response.json()["error"]["message"]
    acquire.assert_not_called()


@pytest.mark.parametrize(("region", "location"), [("eu", "us"), ("us", "global"), ("ca", "ca")])
async def test_vertex_rejects_invalid_multiregion_before_discovering_adc(monkeypatch, region, location):
    discover = AsyncMock()
    monkeypatch.setattr("ai_proxy.adapters.vertex.google.auth.default", discover)
    endpoint = f"https://aiplatform.{region}.rep.googleapis.com/v1/projects/sample-project/locations/{location}/endpoints/openapi"
    adapter = VertexAdapter("vertex", endpoint)

    with pytest.raises(httpx.RequestError, match="Invalid Vertex AI endpoint"):
        await adapter.chat_completions({"model": CARBON_MODEL}, {})

    discover.assert_not_called()


@pytest.mark.usefixtures("vertex")
@pytest.mark.parametrize(
    ("model", "provider", "blocked_model"),
    [
        (CARBON_MODEL, {"order": ["vertex-us"]}, f"{CARBON_MODEL}+vertex-us"),
        (CARBON_MODEL, {"only": ["vertex-us"]}, f"{CARBON_MODEL}+vertex-us"),
        ("google/gemini-2.5-flash-lite+google-direct", {}, "google/gemini-2.5-flash-lite"),
        ("google/gemini-unmapped+google-direct", {}, "google/gemini-unmapped"),
    ],
)
async def test_vertex_routed_model_respects_model_access(client, monkeypatch, model, provider, blocked_model):
    get_app_config().access_rules = {hash_api_key("demo"): AccessRule(block=[blocked_model])}
    monkeypatch.setattr("ai_proxy.core.routing.get_proxy_model_catalog", AsyncMock(return_value={}))
    discover = AsyncMock()
    monkeypatch.setattr("ai_proxy.adapters.vertex.google.auth.default", discover)

    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer demo"},
        json={"model": model, "provider": provider},
    )

    assert response.status_code == 403
    assert response.json()["error"]["message"] == f"Model {blocked_model} is blocked for this API key"
    discover.assert_not_called()


# Value: protects=Vertex surfaces a second 401 after one refresh;
# fails_when=Vertex retries again or hides the second 401;
# why_new=existing cases returned 200 after refresh; seam=none;
# no_claim=real Google token acceptance (mocked upstream and ADC)
@pytest.mark.parametrize(
    ("stream", "terminal_unauthorized"), [(False, False), (False, True), (True, False), (True, True)]
)
async def test_vertex_routes_and_retries_with_its_own_token(client, vertex, monkeypatch, stream, terminal_unauthorized):
    credentials = FakeCredentials()
    monkeypatch.setattr("ai_proxy.adapters.vertex.google.auth.default", lambda **_: (credentials, None))
    enqueue_log = AsyncMock()
    monkeypatch.setattr(proxy_router, "enqueue_log", enqueue_log)
    monkeypatch.setattr(proxy_streaming, "enqueue_log", enqueue_log)
    tokens = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == vertex.endpoint_url + "/chat/completions"
        assert request.url.path.startswith("/v1/projects/sample-project/")
        assert "x-goog-user-project" not in request.headers
        assert "x-client-header" not in request.headers
        assert request.headers["x-operator-header"] == "configured"
        assert request.headers["accept"] == "application/json"
        sent_body = json.loads(request.content)
        assert sent_body["model"] == UPSTREAM_MODEL
        assert "provider" not in sent_body
        tokens.append(request.headers["authorization"])
        if len(tokens) == 1 or terminal_unauthorized:
            return httpx.Response(401, json={"error": {"message": "Expired"}})
        if stream:
            assert sent_body["stream_options"] == {"include_usage": True}
            event = {"choices": [{"delta": {"content": "трамвай"}, "finish_reason": "stop"}]}
            usage = {"choices": [], "usage": {"prompt_tokens": 21, "completion_tokens": 3, "total_tokens": 24}}
            body = f"data: {json.dumps(event)}\n\ndata: {json.dumps(usage)}\n\ndata: [DONE]\n\n"
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "трамвай"}}]})

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: AsyncClient(transport=transport, **kwargs))
    response = await client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer demo",
            "Accept": "application/json",
            "X-Client-Header": "untrusted",
            "X-Goog-User-Project": "other-project",
        },
        json={"model": ALIAS, "stream": stream, "provider": {"order": ["openrouter"]}},
    )

    assert tokens == ["Bearer test-google-token-1", "Bearer test-google-token-2"]
    assert enqueue_log.call_args.args[0].provider_name == "vertex"
    assert enqueue_log.call_args.args[0].model_requested == ALIAS
    if terminal_unauthorized:
        assert response.status_code == 401
        assert response.json()["error"]["message"] == "Expired"
        return
    assert response.status_code == 200
    if stream:
        assert response.text.endswith("data: [DONE]\n\n")
        assert enqueue_log.call_args.args[0].total_tokens == 24
    else:
        assert response.json()["ai_proxy_route"] == f"vertex:{UPSTREAM_MODEL}"


async def test_vertex_catalog_and_completion_require_configured_key(client, vertex, monkeypatch):
    acquire = AsyncMock()
    monkeypatch.setattr(vertex, "_access_token", acquire)
    for adapter in get_adapter_registry().values():
        monkeypatch.setattr(adapter, "list_models", AsyncMock(return_value=[]))

    monkeypatch.setattr(get_app_config(), "bypass", BypassConfig(enabled=True, providers=["openrouter"]))
    bypass_headers = {"Authorization": "Bearer unregistered-key"}
    bypass_catalog = await client.get("/v1/models", headers=bypass_headers)
    known_catalog = await client.get("/v1/models", headers={"Authorization": "Bearer demo"})
    assert bypass_catalog.status_code == known_catalog.status_code == 200
    bypass_models = {model["id"] for model in bypass_catalog.json()["data"]}
    known_models = {model["id"] for model in known_catalog.json()["data"]}
    vertex_models = {ALIAS, CARBON_MODEL, f"{CARBON_MODEL}+vertex-us"}
    assert vertex_models.isdisjoint(bypass_models)
    assert vertex_models <= known_models
    assert GEMMA_31B in bypass_models

    response = await client.post(
        "/v1/chat/completions",
        headers=bypass_headers,
        json={"model": ALIAS},
    )
    assert response.status_code == 403
    acquire.assert_not_called()


# Value: protects=concurrent calls share one token refresh worker;
# fails_when=each call submits its own auth worker;
# why_new=identical tokens alone can still occupy multiple workers; seam=none;
# no_claim=remote Google authentication behavior (mocked ADC)
async def test_vertex_reuses_valid_token_and_coalesces_refreshes(vertex, monkeypatch):
    credentials = FakeCredentials()
    offload = AsyncMock(wraps=asyncio.to_thread)
    monkeypatch.setattr(asyncio, "to_thread", offload)
    monkeypatch.setattr("ai_proxy.adapters.vertex.google.auth.default", lambda **_: (credentials, None))
    tokens = await asyncio.gather(*(vertex._access_token() for _ in range(6)))
    assert tokens == ["test-google-token-1"] * 6
    assert offload.await_count == 1
    credentials.token_state = TokenState.STALE
    tokens = await asyncio.gather(*(vertex._access_token() for _ in range(6)))
    assert tokens == ["test-google-token-2"] * 6
    assert offload.await_count == 2
    tokens = await asyncio.gather(*(vertex._access_token(rejected_token=tokens[0]) for _ in range(6)))
    assert tokens == ["test-google-token-3"] * 6
    assert offload.await_count == 3


# Value: protects=an unreadable ADC file yields a sanitized 502;
# fails_when=a credential path appears in an unhandled filesystem exception;
# why_new=existing case covered only GoogleAuthError; seam=none;
# no_claim=volume permissions in a deployed container (mocked ADC)
@pytest.mark.parametrize("error_type", [DefaultCredentialsError, PermissionError])
async def test_vertex_auth_failure_has_no_google_credential_details(client, vertex, monkeypatch, error_type):
    def missing_credentials(**_):
        raise error_type("private ADC path")

    monkeypatch.setattr("ai_proxy.adapters.vertex.google.auth.default", missing_credentials)
    enqueue_log = AsyncMock()
    monkeypatch.setattr(proxy_router, "enqueue_log", enqueue_log)
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer demo"},
        json={"model": ALIAS},
    )
    assert response.status_code == 502
    assert "Check the proxy's Google ADC configuration" in response.text
    assert "private ADC path" not in enqueue_log.call_args.args[0].error_message


async def test_vertex_empty_adc_token_fails_authentication(vertex, monkeypatch):
    monkeypatch.setattr(vertex, "_refresh_token", lambda: "")

    with pytest.raises(httpx.RequestError, match="authentication failed"):
        await vertex._access_token()


async def test_vertex_without_project_fails_before_adc_discovery(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    adapter = VertexAdapter("vertex", PROJECT_ENDPOINT)
    with pytest.raises(httpx.RequestError, match="Check GOOGLE_CLOUD_PROJECT"):
        await adapter.chat_completions({"model": UPSTREAM_MODEL}, {})
