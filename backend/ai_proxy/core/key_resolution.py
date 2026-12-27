"""Resolve which provider API key to use for a given request.

Priority:
  1. Known key + key_mapping match  -> mapped provider key
  2. Known key without mapping      -> adapter default (None)
  3. Unknown key + bypass enabled   -> forward client key as-is, only to bypass.providers
  4. Otherwise                      -> refused (BypassProviderError)
"""

import structlog

from ai_proxy.config.loader import get_app_config
from ai_proxy.security.auth import hash_api_key

logger = structlog.get_logger()


class BypassProviderError(Exception):
    """The client's own key must not be sent to the provider the model routes to."""


def resolve_provider_key(client_api_key: str, provider_name: str, *, is_known_key: bool) -> str | None:
    config = get_app_config()

    if is_known_key:
        mapping = config.key_mappings.get(hash_api_key(client_api_key))
        return mapping.provider_keys.get(provider_name) if mapping else None

    # An unknown key never falls back to a mapping or to the shared key, even if
    # the config was reloaded after the request had been authenticated.
    if config.bypass.enabled and provider_name in config.bypass.providers:
        return client_api_key

    raise BypassProviderError(
        f"Provider {provider_name} does not accept a client's own key; use a configured proxy API key"
    )
