"""An ``explicit_only`` provider receives a request only when the client names it."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from fastapi.responses import JSONResponse

from ai_proxy.adapters.registry import build_registry
from ai_proxy.api.proxy.request_flow import validate_and_route_request
from ai_proxy.config import loader
from ai_proxy.config.loader import ConfigValidationError, load_config
from ai_proxy.config.settings import AccessRule
from ai_proxy.core.routing import resolve_model
from ai_proxy.services.model_catalog import get_proxy_model_catalog

if TYPE_CHECKING:
    from collections.abc import Iterator

    from ai_proxy.types import JsonObject

REPO_CONFIG = Path(__file__).resolve().parents[3] / "config.yml"


@pytest.fixture(autouse=True)
def _reset_config() -> Iterator[None]:
    yield
    loader.reset_config()


def _write_config(path: Path, client_model: str, target: str = "arena:m") -> str:
    path.write_text(
        f"""
providers:
  arena:
    endpoint: https://arena.example/v1
    explicit_only: true
  open:
    endpoint: https://open.example/v1
model_mappings:
  "{client_model}": "{target}"
"""
    )
    return str(path)


@pytest.mark.parametrize(
    ("client_model", "target"),
    [(name, "arena:m") for name in ("m", "*", "vendor/*", "arena/m", "m+open", "m+open,arena", "*+arena")]
    # An access rule for "*+arena" or the name "arena" alone would miss these spellings.
    + [(name, "arena:m") for name in ("m+Arena", "m+arena,", "m+arena ", "m+ arena", "m+regional+arena")]
    # The model catalog lists every upstream id that matches a wildcard target, without the suffix.
    + [("m+arena", "arena:*"), ("m+arena", "arena:vendor/*")],
)
def test_mapping_that_could_route_unnamed_requests_is_rejected(tmp_path: Path, client_model: str, target: str) -> None:
    with pytest.raises(ConfigValidationError, match=r"explicit_only provider 'arena'.*<model>\+arena'.*wildcard"):
        load_config(_write_config(tmp_path / "config.yml", client_model, target))


@pytest.mark.parametrize(("client_model", "target"), [("m+arena", "arena:m"), ("m", "open:m")])
def test_explicit_and_unrelated_mappings_are_accepted(tmp_path: Path, client_model: str, target: str) -> None:
    config = load_config(_write_config(tmp_path / "config.yml", client_model, target))
    assert config.model_mappings == {client_model: target}


def test_rejected_reload_keeps_the_active_config(tmp_path: Path) -> None:
    path = tmp_path / "config.yml"
    active = load_config(_write_config(path, "m+arena"))
    with pytest.raises(ConfigValidationError):
        load_config(_write_config(path, "*"))
    assert loader.get_app_config() is active


@pytest.mark.parametrize(
    "body",
    [
        {"model": "m+arena"},
        {"model": "m", "provider": {"only": ["arena"]}},
        {"model": "m", "provider": {"order": ["arena"]}},
    ],
)
async def test_access_rule_on_the_route_name_covers_every_way_to_name_it(tmp_path: Path, body: JsonObject) -> None:
    config = load_config(_write_config(tmp_path / "config.yml", "m+arena"))
    config.access_rules = {"tenant": AccessRule(block=["*+arena"])}
    build_registry(config)

    blocked = await validate_and_route_request(body, "tenant")
    assert isinstance(blocked, JSONResponse)
    assert blocked.status_code == 403

    allowed = await validate_and_route_request(body, "owner")
    assert not isinstance(allowed, JSONResponse)
    assert allowed[1].provider_name == "arena"


@pytest.mark.parametrize("model", ["m+arena+open", "m+arena+other"])
async def test_last_suffix_decides_which_provider_is_named(tmp_path: Path, model: str) -> None:
    build_registry(load_config(_write_config(tmp_path / "config.yml", "m+arena")))
    with pytest.raises(ValueError, match="No route found"):
        await resolve_model(model)


async def test_provider_only_that_excludes_arena_wins_over_the_suffix(tmp_path: Path) -> None:
    build_registry(load_config(_write_config(tmp_path / "config.yml", "m+arena")))
    refused = await validate_and_route_request({"model": "m+arena", "provider": {"only": ["open"]}}, "owner")
    assert isinstance(refused, JSONResponse)
    assert refused.status_code == 404


@pytest.fixture
def two_restricted_providers(tmp_path: Path) -> None:
    """A second service gets the same protection from its ``explicit_only`` flag alone."""
    path = tmp_path / "config.yml"
    path.write_text(
        """
providers:
  arena: {endpoint: "https://arena.example/v1", explicit_only: true}
  vault: {endpoint: "https://vault.example/v1", explicit_only: true}
  open: {endpoint: "https://open.example/v1"}
model_mappings:
  "m+arena": "arena:m"
  "v+vault": "vault:v"
  "m+open": "open:m"
  "m": "open:m"
  "v": "open:v"
  "plain": "open:plain"
  "any/*": "open:any/*"
"""
    )
    build_registry(load_config(str(path)))


@pytest.mark.usefixtures("two_restricted_providers")
@pytest.mark.parametrize("name", ["arena", "vault", "Arena"])
@pytest.mark.parametrize("model", ["plain", "any/model", "unknown"])
async def test_naming_only_a_restricted_provider_never_falls_back(name: str, model: str) -> None:
    bodies: list[JsonObject] = [
        {"model": f"{model}+{name}"},
        {"model": f"{model}+{name}", "provider": {"order": ["open"]}},
        {"model": model, "provider": {"only": [name]}},
        {"model": model, "provider": {"only": ["arena", "vault"]}},
        {"model": model, "provider": {"order": [name], "allow_fallbacks": False}},
        {"model": f"{model}+open", "provider": {"only": [name]}},
    ]
    for body in bodies:
        refused = await validate_and_route_request(body, "owner")
        assert isinstance(refused, JSONResponse), body
        assert refused.status_code == 404


@pytest.mark.usefixtures("two_restricted_providers")
@pytest.mark.parametrize(
    ("model", "provider", "expected"),
    [
        ("m", {"only": ["vault", "arena"]}, "arena"),
        ("v", {"only": ["vault", "arena"]}, "vault"),
        ("v", {"order": ["vault"], "allow_fallbacks": False}, "vault"),
        # The client accepts another provider in each of these.
        ("plain", {"order": ["arena"]}, "open"),
        ("plain", {"order": ["arena"], "allow_fallbacks": True}, "open"),
        ("plain", {"only": ["arena", "open"]}, "open"),
        ("plain+arena,open", None, "open"),
        # "upstream" is not a provider of this proxy: the default route passes the name on, as before.
        ("plain+upstream", None, "open"),
        ("plain", {"order": ["upstream"], "allow_fallbacks": False}, "open"),
    ],
)
async def test_selection_that_can_be_served_is_routed(model: str, provider: JsonObject | None, expected: str) -> None:
    route = await resolve_model(model, {"provider": provider})
    assert route.provider_name == expected


@pytest.mark.usefixtures("two_restricted_providers")
async def test_suffix_is_not_replaced_by_a_provider_from_the_body() -> None:
    with pytest.raises(ValueError, match="No vault route found for model: m"):
        await resolve_model("m+vault", {"provider": {"order": ["open"]}})


async def test_reload_that_restricts_a_provider_covers_requests_being_routed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(_write_config(tmp_path / "config.yml", "m+arena"))
    unrestricted = config.providers["arena"].model_copy(update={"explicit_only": False})
    before = config.model_copy(
        update={"providers": config.providers | {"arena": unrestricted}, "model_mappings": {"*": "arena:*"}}
    )
    build_registry(before)

    async def reload_while_the_catalog_loads(**_: object) -> dict[str, object]:
        monkeypatch.setattr(loader, "_app_config", config)
        return {}

    monkeypatch.setattr(loader, "_app_config", before)
    monkeypatch.setattr("ai_proxy.core.routing.get_proxy_model_catalog", reload_while_the_catalog_loads)
    with pytest.raises(ValueError, match="No route found"):
        await resolve_model("m")


async def test_repo_config_reaches_arena_only_when_named(monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_config(str(REPO_CONFIG))
    assert config.providers["arena"].explicit_only
    registry = build_registry(config)
    arena_models = {key: target for key, target in config.model_mappings.items() if target.startswith("arena:")}
    assert arena_models
    upstream_ids = [{"id": target.removeprefix("arena:")} for target in arena_models.values()]
    listings = {name: AsyncMock(return_value=upstream_ids if name == "openrouter" else []) for name in registry}
    for name, adapter in registry.items():
        monkeypatch.setattr(adapter, "list_models", listings[name])

    for client_model, target in arena_models.items():
        base = client_model.removesuffix("+arena")
        upstream = target.removeprefix("arena:")
        for model, body in (
            (client_model, None),
            (base, {"provider": {"only": ["arena"]}}),
            (base, {"provider": {"order": ["Arena"]}}),
        ):
            route = await resolve_model(model, body)
            assert (route.provider_name, route.mapped_model) == ("arena", upstream)
        for model, body in (
            (base, None),
            (upstream, None),
            (f"{base}+openai", None),
            (base, {"provider": {"order": ["openai"]}}),
        ):
            assert (await resolve_model(model, body)).provider_name != "arena"

    # A slow or broken Arena must not affect other routes, so its model list is never fetched.
    listings["openrouter"].assert_awaited_once()
    listings["arena"].assert_not_awaited()
    assert arena_models.keys() <= (await get_proxy_model_catalog()).keys()
