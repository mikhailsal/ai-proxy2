import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from google.auth.credentials import TokenState
from google.auth.exceptions import DefaultCredentialsError
from httpx import AsyncClient

from ai_proxy.adapters.registry import build_registry
from ai_proxy.adapters.vertex import VertexAdapter
from ai_proxy.api.proxy import router as proxy_router
from ai_proxy.api.proxy import streaming as proxy_streaming
from ai_proxy.config.loader import load_config

ALIAS = "google/gemini-3.5-flash-lite+vertex"
UPSTREAM_MODEL = "google/gemini-3.5-flash-lite"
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


# Value: protects=Vertex surfaces a second 401 after one refresh;
# fails_when=Vertex retries again or hides the second 401;
# why_new=existing cases returned 200 after refresh; seam=none;
# no_claim=real Google token acceptance (mocked upstream and ADC)
@pytest.mark.parametrize(("stream", "terminal_unauthorized"), [(False, False), (True, False), (True, True)])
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


async def test_vertex_rejects_bypass_key(client, vertex, monkeypatch):
    acquire = AsyncMock()
    monkeypatch.setattr(vertex, "_access_token", acquire)
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer unregistered-key"},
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


async def test_vertex_without_project_fails_before_adc_discovery(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    adapter = VertexAdapter("vertex", PROJECT_ENDPOINT)
    with pytest.raises(httpx.RequestError, match="Check GOOGLE_CLOUD_PROJECT"):
        await adapter.chat_completions({"model": UPSTREAM_MODEL}, {})
