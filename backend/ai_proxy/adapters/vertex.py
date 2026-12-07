"""Vertex AI Chat Completions authenticated with Google ADC."""

from __future__ import annotations

import asyncio
import os
import re
from copy import deepcopy
from functools import partial
from typing import TYPE_CHECKING, Any, cast

import google.auth
import httpx
from google.auth.credentials import TokenState
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from requests import Session

from ai_proxy.adapters.openai_compat import (
    OpenAICompatAdapter,
    ensure_google_thinking_config,
    extract_google_reasoning_effort,
    get_google_thinking_config,
    google_include_requests_thoughts,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from google.auth.credentials import Credentials
    from google.auth.transport import Response as AuthResponse

    from ai_proxy.adapters.base import ProviderResponse, ProviderStreamResponse
    from ai_proxy.types import JsonObject

_CLOUD_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_GEMINI_REASONING_EFFORTS = {"minimal", "low", "medium", "high"}
_GEMINI_MINIMUM_THINKING_LEVELS = {
    "google/gemini-3-flash-preview": "minimal",
    "google/gemini-3.1-flash-lite": "minimal",
    "google/gemini-3.1-pro-preview": "low",
    "google/gemini-3.5-flash": "minimal",
    "google/gemini-3.5-flash-lite": "minimal",
    "google/gemini-3.6-flash": "minimal",
    "google/gemini-3.7-flash": "low",
    "google/gemini-3.8-flash": "low",
    "google/gemini-4-carbon": "low",
}
_ENDPOINT = re.compile(
    r"https://(?:(?:[a-z0-9-]+-)?aiplatform\.googleapis\.com"
    r"|aiplatform\.(?P<multi_region>eu|us)\.rep\.googleapis\.com)/v1/"
    r"projects/[a-z0-9][a-z0-9-]*/locations/(?P<location>[a-z0-9-]+)/endpoints/openapi"
)


class VertexAdapter(OpenAICompatAdapter):
    def __init__(
        self,
        provider_name: str,
        endpoint_url: str,
        headers: dict[str, str] | None = None,
        timeout: int = 120,
    ) -> None:
        project = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
        super().__init__(provider_name, endpoint_url.replace("{project}", project), None, headers, timeout)
        self._adc: Credentials | None = None
        self._refresh_task: asyncio.Task[str | None] | None = None

    def _refresh_token(self) -> str | None:
        try:
            credentials = self._adc
            if credentials is None:
                credentials, _ = google.auth.default(scopes=[_CLOUD_SCOPE])
                self._adc = credentials
            with Session() as session:
                refresh = cast("Callable[[Callable[..., AuthResponse]], None]", credentials.refresh)
                refresh(partial(Request(session), timeout=10))
        except (GoogleAuthError, OSError):
            return None
        token = credentials.token
        return token if isinstance(token, str) else None

    async def _access_token(self, rejected_token: str | None = None) -> str:
        endpoint = _ENDPOINT.fullmatch(self.endpoint_url)
        if endpoint is None or endpoint["multi_region"] not in (None, endpoint["location"]):
            message = "Invalid Vertex AI endpoint. Check GOOGLE_CLOUD_PROJECT and the provider hostname and location."
            raise httpx.RequestError(message)
        refresh_task = self._refresh_task
        if refresh_task is None or refresh_task.done():
            credentials = self._adc
            if credentials is not None and credentials.token_state is TokenState.FRESH:
                token = credentials.token
                if isinstance(token, str) and token and token != rejected_token:
                    return token
            refresh_task = asyncio.create_task(asyncio.to_thread(self._refresh_token))
            self._refresh_task = refresh_task
        # One disconnected client must not cancel the refresh shared with other callers.
        token = await asyncio.shield(refresh_task)
        if not isinstance(token, str) or not token:
            message = "Vertex AI authentication failed. Check the proxy's Google ADC configuration."
            raise httpx.RequestError(message)
        return token

    def _build_headers(self, headers: dict[str, str], *, override_api_key: str | None = None) -> dict[str, str]:
        # Requests use the proxy's Google identity, so clients cannot set upstream control headers.
        accepted = {key: value for key, value in headers.items() if key.lower() == "accept"}
        prepared = {
            key: value
            for key, value in super()._build_headers(accepted).items()
            if key.lower() != "authorization" and not key.lower().startswith("x-goog-")
        }
        if override_api_key:
            prepared["Authorization"] = f"Bearer {override_api_key}"
        return prepared

    def _prepare_request_body(self, request_body: dict[str, Any]) -> dict[str, Any]:
        prepared = dict(request_body)
        prepared.pop("provider", None)
        reasoning = prepared.pop("reasoning", None)
        model = prepared.get("model")
        thinking = get_google_thinking_config(prepared)
        if model == "google/gemma-4-26b-a4b-it-maas":
            effort = extract_google_reasoning_effort(reasoning, prepared.pop("reasoning_effort", None))
            if effort == "none" or effort in _GEMINI_REASONING_EFFORTS:
                options = prepared.get("chat_template_kwargs")
                options = dict(options) if isinstance(options, dict) else {}
                options.setdefault("enable_thinking", effort != "none")
                prepared["chat_template_kwargs"] = options
        elif isinstance(model, str) and model.startswith("google/gemini-"):
            effort = extract_google_reasoning_effort(reasoning, prepared.get("reasoning_effort"))
            minimum_effort = _GEMINI_MINIMUM_THINKING_LEVELS.get(model) if effort in {"none", "minimal"} else None
            if minimum_effort is not None:
                effort = minimum_effort
            include_thoughts = google_include_requests_thoughts(prepared.pop("include", None))
            use_effort = effort in _GEMINI_REASONING_EFFORTS and (
                thinking is None or not {"thinking_level", "thinking_budget"}.intersection(thinking)
            )
            if include_thoughts or (use_effort and (thinking is not None or minimum_effort is not None)):
                prepared = deepcopy(prepared)
                thinking = ensure_google_thinking_config(prepared)
                if include_thoughts:
                    thinking.setdefault("include_thoughts", True)
                if use_effort and effort is not None:
                    thinking["thinking_level"] = effort.upper()
            elif use_effort or effort == "none":
                prepared["reasoning_effort"] = effort
        if thinking is not None:
            prepared.pop("reasoning_effort", None)
        if prepared.get("stream"):
            options = prepared.get("stream_options")
            options = dict(options) if isinstance(options, dict) else {}
            options.setdefault("include_usage", True)
            prepared["stream_options"] = options
        return prepared

    async def chat_completions(
        self, request_body: dict[str, Any], headers: dict[str, str], *, override_api_key: str | None = None
    ) -> ProviderResponse:
        token = await self._access_token()
        response = await super().chat_completions(request_body, headers, override_api_key=token)
        if response.status_code == 401:
            token = await self._access_token(rejected_token=token)
            response = await super().chat_completions(request_body, headers, override_api_key=token)
        return response

    async def stream_chat_completions(
        self, request_body: dict[str, Any], headers: dict[str, str], *, override_api_key: str | None = None
    ) -> ProviderStreamResponse:
        token = await self._access_token()
        response = await super().stream_chat_completions(request_body, headers, override_api_key=token)
        if response.status_code == 401:
            token = await self._access_token(rejected_token=token)
            response = await super().stream_chat_completions(request_body, headers, override_api_key=token)
        return response

    async def list_models(self) -> list[JsonObject]:
        # Vertex Chat Completions exposes models through explicit proxy mappings.
        return []
