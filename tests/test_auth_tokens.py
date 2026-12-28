"""New tokens reach the owner of the login, and survive a restart."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from petsseries.auth import AuthError, AuthManager

NEW = {"access_token": "new-access", "refresh_token": "new-refresh", "id_token": "new-id"}


def manager(save_callback=None, token_file: Path | None = None) -> AuthManager:
    return AuthManager(
        token_file=str(token_file) if token_file else None,
        access_token="old-access",
        refresh_token="old-refresh",
        save_callback=save_callback,
    )


async def test_an_async_callback_is_awaited() -> None:
    stored = []

    async def save(access: str, refresh: str, id_token: str) -> None:
        stored.append((access, refresh, id_token))

    await manager(save).save_tokens(**NEW)
    assert stored == [("new-access", "new-refresh", "new-id")]


async def test_a_plain_callback_is_called() -> None:
    stored = []
    await manager(lambda *tokens: stored.append(tokens)).save_tokens(**NEW)
    assert stored == [("new-access", "new-refresh", "new-id")]


async def test_an_async_method_is_awaited() -> None:
    """Home Assistant passes a method of its own."""

    class Owner:
        stored: tuple[str, ...] = ()

        async def save(self, *tokens: str) -> None:
            self.stored = tokens

    owner = Owner()
    await manager(owner.save).save_tokens(**NEW)
    assert owner.stored == ("new-access", "new-refresh", "new-id")


@pytest.mark.parametrize("mock", [AsyncMock, MagicMock])
async def test_mocks_work_as_callback(mock) -> None:
    callback = mock()
    await manager(callback).save_tokens(**NEW)
    callback.assert_called_once_with("new-access", "new-refresh", "new-id")
    if mock is AsyncMock:
        callback.assert_awaited_once()


async def test_callbacks_from_before_the_id_token_still_work() -> None:
    stored = []

    async def save_async(access: str, refresh: str) -> None:
        stored.append((access, refresh))

    def save(access: str, refresh: str) -> None:
        stored.append((access, refresh))

    await manager(save_async).save_tokens(**NEW)
    await manager(save).save_tokens(**NEW)
    assert stored == [("new-access", "new-refresh")] * 2


async def test_a_callback_that_fails_is_not_silent() -> None:
    async def save(*_tokens: str) -> None:
        raise OSError("disk is full")

    with pytest.raises(AuthError, match="disk is full"):
        await manager(save).save_tokens(**NEW)


async def test_tokens_survive_a_restart(tmp_path: Path) -> None:
    file = tmp_path / "tokens.json"
    await manager(token_file=file).save_tokens(**NEW)
    assert json.loads(file.read_text(encoding="utf-8")) == NEW

    restarted = AuthManager(token_file=str(file))
    await restarted.load_tokens()
    assert (restarted.access_token, restarted.refresh_token, restarted.id_token) == tuple(NEW.values())
