"""Adapter registry — maps provider name to adapter instance."""

import os

import structlog

from ai_proxy.adapters.base import BaseAdapter
from ai_proxy.adapters.openai_compat import OpenAICompatAdapter
from ai_proxy.adapters.vertex import VertexAdapter
from ai_proxy.config.settings import AppConfig

logger = structlog.get_logger()

_registry: dict[str, BaseAdapter] = {}


def build_registry(config: AppConfig) -> dict[str, BaseAdapter]:
    global _registry
    from ai_proxy.services.model_catalog import invalidate_model_catalog

    _registry = {}
    invalidate_model_catalog()
    for name, prov in config.providers.items():
        if prov.type == "vertex_ai":
            _registry[name] = VertexAdapter(name, prov.endpoint, headers=prov.headers, timeout=prov.timeout)
            continue

        api_key = None
        if prov.api_key_env:
            api_key = os.environ.get(prov.api_key_env)
        else:
            env_var = f"{name.upper()}_API_KEY"
            api_key = os.environ.get(env_var)

        if prov.type == "openai_compatible":
            _registry[name] = OpenAICompatAdapter(
                provider_name=name,
                endpoint_url=prov.endpoint,
                api_key=api_key,
                headers=prov.headers,
                timeout=prov.timeout,
            )
        else:
            logger.warning("unknown_provider_type", name=name, type=prov.type)

    logger.info("adapter_registry_built", adapters=list(_registry.keys()))
    return _registry


def get_adapter_registry() -> dict[str, BaseAdapter]:
    return _registry


def provider_accepts_key(adapter: BaseAdapter | None, *, is_known_key: bool) -> bool:
    return is_known_key or not isinstance(adapter, VertexAdapter)
