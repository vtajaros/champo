"""Keyring-first secret lookup with non-blocking timeout and environment fallback."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Iterable, Mapping

import keyring

logger = logging.getLogger(__name__)

KeyringGetter = Callable[[str, str], str | None]
KeyringSetter = Callable[[str, str, str], None]

DEFAULT_KEYRING_SERVICE = "champo"
DEFAULT_KEYRING_TIMEOUT_SEC = 2.0


def _keyring_username(provider_id: str) -> str:
    return f"{provider_id.strip().lower()}_api_key"


def _env_var_name(provider_id: str) -> str:
    return f"CHAMPO_{provider_id.strip().upper()}_API_KEY"


def _normalize_secret(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


class SecretStore:
    """Retrieves provider API keys via Secret Service keyring with safe env fallback."""

    def __init__(
        self,
        *,
        service: str = DEFAULT_KEYRING_SERVICE,
        timeout_sec: float = DEFAULT_KEYRING_TIMEOUT_SEC,
        keyring_get: KeyringGetter | None = None,
        keyring_set: KeyringSetter | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._service = service
        self._timeout_sec = timeout_sec
        self._keyring_get: KeyringGetter = (
            keyring_get if keyring_get is not None else keyring.get_password
        )
        self._keyring_set: KeyringSetter = (
            keyring_set if keyring_set is not None else keyring.set_password
        )
        self._env = env

    async def get_key(self, provider_id: str) -> str | None:
        """Return API key for provider_id from keyring first, falling back to env."""
        username = _keyring_username(provider_id)
        try:
            raw_secret = await asyncio.wait_for(
                asyncio.to_thread(self._keyring_get, self._service, username),
                timeout=self._timeout_sec,
            )
        except TimeoutError:
            logger.warning(
                "Keyring lookup timed out for provider '%s' after %.2fs; using env fallback.",
                provider_id,
                self._timeout_sec,
            )
            raw_secret = None
        except Exception as exc:
            logger.warning(
                "Keyring lookup failed for provider '%s' (%s); using env fallback.",
                provider_id,
                type(exc).__name__,
            )
            raw_secret = None

        secret = _normalize_secret(raw_secret)
        if secret is not None:
            return secret

        env_map: Mapping[str, str] = self._env if self._env is not None else os.environ
        return _normalize_secret(env_map.get(_env_var_name(provider_id)))

    async def set_key(self, provider_id: str, secret: str) -> None:
        """Persist an API key for provider_id into the keyring without blocking the loop."""
        username = _keyring_username(provider_id)
        await asyncio.wait_for(
            asyncio.to_thread(self._keyring_set, self._service, username, secret),
            timeout=self._timeout_sec,
        )

    async def has_key(self, provider_id: str) -> bool:
        """Return True if a non-empty key is available for provider_id."""
        return (await self.get_key(provider_id)) is not None

    async def status_map(self, provider_ids: Iterable[str]) -> dict[str, bool]:
        """Return a boolean availability map per provider without exposing key material."""
        status: dict[str, bool] = {}
        for provider_id in provider_ids:
            status[provider_id] = await self.has_key(provider_id)
        return status
