"""Official Python SDK for RocketFlag."""

from .client import (
    DEFAULT_API_URL,
    DEFAULT_MAX_CACHE_ENTRIES,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_VERSION,
    Client,
    ContextValue,
    Flag,
    UserContext,
    create_client,
)
from .errors import APIError, InvalidResponseError, NetworkError, RocketFlagError
from .local import LocalConfig

__all__ = [
    "APIError",
    "Client",
    "ContextValue",
    "DEFAULT_API_URL",
    "DEFAULT_MAX_CACHE_ENTRIES",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_VERSION",
    "Flag",
    "InvalidResponseError",
    "LocalConfig",
    "NetworkError",
    "RocketFlagError",
    "UserContext",
    "create_client",
]

__version__ = "1.0.0"
