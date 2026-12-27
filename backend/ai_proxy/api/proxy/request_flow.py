"""Authentication, routing, and rate-limit helpers for proxy requests."""

import inspect
import sys
from typing import TypeVar, cast

from fastapi import Request
from fastapi.responses import JSONResponse

from ai_proxy.adapters.registry import provider_accepts_key
from ai_proxy.adapters.vertex import VertexAdapter
from ai_proxy.config.loader import get_app_config
from ai_proxy.core.access import check_model_access
from ai_proxy.core.key_resolution import BypassProviderError, resolve_provider_key
from ai_proxy.core.rate_limiter import get_rate_limiter
from ai_proxy.core.routing import RouteResult, resolve_model
from ai_proxy.security.auth import validate_proxy_api_key
from ai_proxy.types import JsonObject

_T = TypeVar("_T")


def _router_override(name: str, default: _T) -> _T:
    router = sys.modules.get("ai_proxy.api.proxy.router")
    return cast("_T", getattr(router, name, default)) if router is not None else default


def extract_api_key(request: Request) -> str | None:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip() or None
    return None


def authenticate_proxy_request(request: Request) -> tuple[str, str, bool] | JSONResponse:
    api_key = extract_api_key(request)
    config = _router_override("get_app_config", get_app_config)()
    validate_key = _router_override("validate_proxy_api_key", validate_proxy_api_key)
    is_valid, key_hash, is_known_key = validate_key(api_key, bypass_enabled=config.bypass.enabled)
    if not is_valid:
        return JSONResponse({"error": {"message": "Invalid API key"}}, status_code=401)
    return api_key or "", key_hash, is_known_key


async def validate_and_route_request(body: JsonObject, key_hash: str) -> tuple[str, RouteResult] | JSONResponse:
    model_requested = body.get("model", "")
    if not model_requested:
        return JSONResponse({"error": {"message": "model field is required"}}, status_code=400)

    check_access = _router_override("check_model_access", check_model_access)
    allowed, reason = check_access(key_hash, model_requested)
    if not allowed:
        return JSONResponse({"error": {"message": reason}}, status_code=403)

    try:
        resolve_route = _router_override("resolve_model", resolve_model)
        resolved = resolve_route(model_requested, body=body)
        route = await resolved if inspect.isawaitable(resolved) else resolved
    except ValueError as error:
        return JSONResponse({"error": {"message": str(error)}}, status_code=404)

    provider = _router_override("get_app_config", get_app_config)().providers.get(route.provider_name)
    is_restricted = isinstance(route.adapter, VertexAdapter) or (provider is not None and provider.explicit_only)
    access_name = route.model_access_name if is_restricted else None
    if access_name and access_name != model_requested:
        allowed, reason = check_access(key_hash, access_name)
        if not allowed:
            return JSONResponse({"error": {"message": reason}}, status_code=403)
    if is_restricted and not _route_matches_provider_only(body, route):
        message = f"No {route.provider_name} route for this model matches provider.only"
        return JSONResponse({"error": {"message": message}}, status_code=404)

    return model_requested, route


def _route_matches_provider_only(body: JsonObject, route: RouteResult) -> bool:
    provider = body.get("provider")
    only = provider.get("only") if isinstance(provider, dict) else None
    if not isinstance(only, list):
        return True

    allowed = {slug.lower() for slug in only if isinstance(slug, str) and slug}
    if not allowed or route.provider_name.lower() in allowed:
        return True

    alias = route.model_access_name
    return bool(route.provider_aware_match and alias and alias.rpartition("+")[2].lower() in allowed)


def resolve_request_provider_key(
    route: RouteResult, client_key: str, *, is_known_key: bool
) -> str | JSONResponse | None:
    if not provider_accepts_key(route.adapter, is_known_key=is_known_key):
        return JSONResponse({"error": {"message": "Vertex AI requires a configured proxy API key"}}, status_code=403)
    if isinstance(route.adapter, VertexAdapter) or not client_key:
        return None
    lookup = _router_override("resolve_provider_key", resolve_provider_key)
    try:
        return lookup(client_key, route.provider_name, is_known_key=is_known_key)
    except BypassProviderError as error:
        return JSONResponse({"error": {"message": str(error)}}, status_code=403)


async def apply_rate_limit(provider_name: str) -> JSONResponse | None:
    limiter = _router_override("get_rate_limiter", get_rate_limiter)(provider_name)
    if limiter is None:
        return None
    if limiter.is_queue_full:
        return JSONResponse(
            {"error": {"message": f"Rate limiter queue full for provider {provider_name}"}},
            status_code=429,
        )
    await limiter.acquire()
    return None
