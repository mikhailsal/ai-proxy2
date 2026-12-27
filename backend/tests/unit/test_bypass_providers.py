"""Who may use which upstream key: registered clients, clients with their own key (bypass) and everybody else."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
import structlog
from httpx import ASGITransport, AsyncClient

from ai_proxy.adapters import registry as adapter_registry
from ai_proxy.api.proxy import router as proxy_router
from ai_proxy.app import create_app
from ai_proxy.config import loader as config_loader
from ai_proxy.config.settings import AppConfig, BypassConfig, KeyMappingEntry, ProviderConfig, get_settings
from ai_proxy.security.auth import hash_api_key

CLIENT_KEY = "sk-or-v1-clients-own-key"
SHARED_KEYS = {"OPENROUTER_API_KEY": "shared-openrouter", "NVIDIA_API_KEY": "shared-nvidia"}


class Upstream:
    """Records the host and the key of every request that leaves the proxy."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str | None]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((request.url.host, request.headers.get("authorization")))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {}})


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    recorder = Upstream()
    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(recorder.handler))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr("ai_proxy.api.proxy.router.enqueue_log", AsyncMock())
    monkeypatch.setattr(get_settings(), "api_keys", "")
    for name, value in SHARED_KEYS.items():
        monkeypatch.setenv(name, value)
    return recorder


def _use_config(monkeypatch: pytest.MonkeyPatch, bypass: BypassConfig, **extra) -> None:
    config = AppConfig(
        providers={
            "openrouter": ProviderConfig(endpoint="https://openrouter.test/v1", api_key_env="OPENROUTER_API_KEY"),
            "nvidia": ProviderConfig(endpoint="https://nvidia.test/v1", api_key_env="NVIDIA_API_KEY"),
        },
        model_mappings={"or-model": "openrouter:or-model", "nim-model": "nvidia:nim-model"},
        bypass=bypass,
        **extra,
    )
    monkeypatch.setattr(config_loader, "_app_config", config)
    adapter_registry.build_registry(config)


async def _send(model: str, authorization: str | None, *, stream: bool = False) -> httpx.Response:
    headers = {} if authorization is None else {"Authorization": authorization}
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as client:
        body = {"model": model, "stream": stream, "messages": [{"role": "user", "content": "hi"}]}
        return await client.post("/v1/chat/completions", headers=headers, json=body)


@pytest.mark.parametrize("stream", [False, True])
async def test_own_key_reaches_only_listed_providers(monkeypatch, upstream, stream) -> None:
    _use_config(monkeypatch, BypassConfig(enabled=True, providers=["openrouter"]))

    refused = await _send("nim-model", f"Bearer {CLIENT_KEY}", stream=stream)
    assert refused.status_code == 403
    assert "nvidia" in refused.json()["error"]["message"]
    assert CLIENT_KEY not in refused.text
    assert upstream.seen == []

    assert (await _send("or-model", f"Bearer {CLIENT_KEY}", stream=stream)).status_code == 200
    assert upstream.seen == [("openrouter.test", f"Bearer {CLIENT_KEY}")]


async def test_bypass_without_providers_forwards_to_nobody(monkeypatch, upstream) -> None:
    _use_config(monkeypatch, BypassConfig(enabled=True))
    for model in ("or-model", "nim-model"):
        assert (await _send(model, f"Bearer {CLIENT_KEY}")).status_code == 403
    assert upstream.seen == []


@pytest.mark.parametrize("authorization", [None, "Bearer ", "Bearer    ", "Bearer \t"])
@pytest.mark.parametrize("bypass", [True, False])
async def test_empty_key_is_rejected(monkeypatch, upstream, authorization, bypass) -> None:
    _use_config(monkeypatch, BypassConfig(enabled=bypass, providers=["openrouter"]), api_keys=["registered"])
    assert (await _send("or-model", authorization)).status_code == 401
    assert upstream.seen == []


async def test_registered_client_uses_its_mapping_and_shared_keys(monkeypatch, upstream) -> None:
    _use_config(
        monkeypatch,
        BypassConfig(),
        api_keys=["registered"],
        key_mappings={hash_api_key("registered"): KeyMappingEntry(provider_keys={"openrouter": "mapped"})},
    )
    for model in ("or-model", "nim-model"):
        assert (await _send(model, "Bearer registered")).status_code == 200
    assert upstream.seen == [("openrouter.test", "Bearer mapped"), ("nvidia.test", "Bearer shared-nvidia")]


async def test_catalog_lists_only_providers_open_to_own_keys(monkeypatch, upstream) -> None:
    _use_config(monkeypatch, BypassConfig(enabled=True, providers=["openrouter"]), api_keys=["registered"])
    listed = {}
    for key in (CLIENT_KEY, "registered"):
        async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as client:
            response = await client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
        listed[key] = {model["id"] for model in response.json()["data"]}
    assert listed == {CLIENT_KEY: {"or-model"}, "registered": {"or-model", "nim-model"}}


@pytest.mark.parametrize("authorization", [None, "Bearer ", f"Bearer {CLIENT_KEY}"])
async def test_nobody_gets_in_when_no_clients_are_registered(monkeypatch, upstream, authorization) -> None:
    _use_config(monkeypatch, BypassConfig())
    assert (await _send("or-model", authorization)).status_code == 401
    assert upstream.seen == []


async def test_removed_client_cannot_use_its_leftover_mapping(monkeypatch, upstream) -> None:
    mapping = {hash_api_key("removed"): KeyMappingEntry(provider_keys={"openrouter": "mapped", "nvidia": "mapped"})}
    _use_config(
        monkeypatch,
        BypassConfig(enabled=True, providers=["openrouter"]),
        api_keys=["registered"],
        key_mappings=mapping,
    )
    assert (await _send("nim-model", "Bearer removed")).status_code == 403
    assert upstream.seen == []
    assert (await _send("or-model", "Bearer removed")).status_code == 200
    assert upstream.seen == [("openrouter.test", "Bearer removed")]  # its own key, as for any unknown client


async def test_bypass_turned_off_during_a_request_refuses_it(monkeypatch, upstream) -> None:
    _use_config(monkeypatch, BypassConfig(enabled=True, providers=["openrouter"]), api_keys=["registered"])
    resolve_model = proxy_router.resolve_model

    async def resolve_then_reload(*args, **kwargs):
        route = await resolve_model(*args, **kwargs)
        _use_config(monkeypatch, BypassConfig(), api_keys=["registered"])
        return route

    monkeypatch.setattr(proxy_router, "resolve_model", resolve_then_reload)
    assert (await _send("or-model", f"Bearer {CLIENT_KEY}")).status_code == 403
    assert upstream.seen == []


@pytest.mark.parametrize(
    ("bypass", "secrets", "expected"),
    [
        ("{enabled: false}", "{}", ["no_api_keys_configured"]),
        ("{enabled: true}", "{api_keys: [k]}", ["bypass_without_providers"]),
        ("{enabled: true, providers: [openrouter]}", "{api_keys: [k]}", []),
    ],
)
def test_load_warns_when_clients_cannot_get_in(monkeypatch, tmp_path, bypass, secrets, expected) -> None:
    monkeypatch.setattr(get_settings(), "api_keys", "")
    monkeypatch.setattr(config_loader, "_app_config", None)
    (tmp_path / "config.yml").write_text(
        f"providers: {{openrouter: {{endpoint: 'https://x.test'}}}}\nbypass: {bypass}\n"
    )
    (tmp_path / "secrets.yml").write_text(secrets)
    with structlog.testing.capture_logs() as logs:
        config_loader.load_config(str(tmp_path / "config.yml"), secrets_path=str(tmp_path / "secrets.yml"))
    assert [entry["event"] for entry in logs if entry["log_level"] == "warning"] == expected
