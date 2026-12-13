"""Unit tests for SecretStore keyring-first lookup, timeout handling, and env fallback."""

from __future__ import annotations

import threading
import time

import pytest

from champo.security.secrets import SecretStore


async def test_keyring_takes_precedence_over_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    def fake_get(service: str, username: str) -> str | None:
        calls.append((service, username))
        return "gsk_from_keyring" if username == "groq_api_key" else None

    monkeypatch.setenv("CHAMPO_GROQ_API_KEY", "gsk_from_env")
    store = SecretStore(keyring_get=fake_get)

    key = await store.get_key("groq")
    assert key == "gsk_from_keyring"
    assert calls == [("champo", "groq_api_key")]


async def test_env_fallback_when_keyring_returns_none_or_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_get(service: str, username: str) -> str | None:
        return "   " if username == "gemini_api_key" else None

    monkeypatch.setenv("CHAMPO_GROQ_API_KEY", "gsk_env_key")
    monkeypatch.setenv("CHAMPO_GEMINI_API_KEY", "AIza_env_key")
    store = SecretStore(keyring_get=fake_get)

    assert await store.get_key("groq") == "gsk_env_key"
    assert await store.get_key("gemini") == "AIza_env_key"


async def test_env_fallback_when_keyring_raises_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_get(service: str, username: str) -> str | None:
        raise RuntimeError("D-Bus Secret Service unavailable")

    monkeypatch.setenv("CHAMPO_GROQ_API_KEY", "gsk_fallback")
    monkeypatch.delenv("CHAMPO_GEMINI_API_KEY", raising=False)
    store = SecretStore(keyring_get=broken_get)

    assert await store.get_key("groq") == "gsk_fallback"
    assert await store.get_key("gemini") is None


async def test_keyring_timeout_falls_back_without_hanging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()

    def hanging_get(service: str, username: str) -> str | None:
        release.wait(timeout=5.0)
        return "too_late_secret"

    monkeypatch.setenv("CHAMPO_GROQ_API_KEY", "gsk_timeout_fallback")
    store = SecretStore(keyring_get=hanging_get, timeout_sec=0.05)

    start = time.monotonic()
    try:
        key = await store.get_key("groq")
        elapsed = time.monotonic() - start
    finally:
        release.set()

    assert key == "gsk_timeout_fallback"
    assert elapsed < 0.5


async def test_has_key_and_status_map_never_expose_secret_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_get(service: str, username: str) -> str | None:
        return "super_secret_groq_value" if username == "groq_api_key" else None

    monkeypatch.delenv("CHAMPO_GROQ_API_KEY", raising=False)
    monkeypatch.delenv("CHAMPO_GEMINI_API_KEY", raising=False)
    store = SecretStore(keyring_get=fake_get)

    assert await store.has_key("groq") is True
    assert await store.has_key("gemini") is False

    status = await store.status_map(["groq", "gemini"])
    assert status == {"groq": True, "gemini": False}
    for value in status.values():
        assert type(value) is bool


async def test_set_key_delegates_to_injectable_keyring_setter() -> None:
    saved: dict[tuple[str, str], str] = {}

    def fake_get(service: str, username: str) -> str | None:
        return saved.get((service, username))

    def fake_set(service: str, username: str, secret: str) -> None:
        saved[(service, username)] = secret

    store = SecretStore(keyring_get=fake_get, keyring_set=fake_set)
    await store.set_key("gemini", "AIza_saved_key")

    assert saved == {("champo", "gemini_api_key"): "AIza_saved_key"}
    assert await store.get_key("gemini") == "AIza_saved_key"
