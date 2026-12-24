"""publish_cloud_dps_once never sends a command twice."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from petsseries import CommandNotSentError, PetsSeriesClient


def client_that_answers(call: AsyncMock) -> PetsSeriesClient:
    client = PetsSeriesClient(token_file=None, access_token="a", refresh_token="r")
    client.tuya_session = AsyncMock(return_value=SimpleNamespace(client=SimpleNamespace(_call=call)))
    return client


async def test_the_command_is_sent_once() -> None:
    call = AsyncMock(return_value={"result": True, "success": True})
    await client_that_answers(call).publish_cloud_dps_once("device", {"201": 2})
    ((action, payload), options) = call.await_args
    assert action == "thing.m.device.dp.publish"
    assert options == {"version": "1.0"}
    assert (payload["devId"], json.loads(payload["dps"])) == ("device", {"201": 2})
    assert call.await_count == 1


@pytest.mark.parametrize(
    "answer",
    [
        RuntimeError("DEVICE_OFFLINE"),
        aiohttp.ClientConnectorError(MagicMock(), OSError("no route")),
        {"success": False, "errorCode": "X"},
        {"errorCode": "PERMISSION_DENIED", "errorMsg": "no"},
    ],
)
async def test_a_refused_command_is_safe_to_repeat(answer) -> None:
    call = AsyncMock(side_effect=[answer])
    with pytest.raises(CommandNotSentError):
        await client_that_answers(call).publish_cloud_dps_once("device", {"201": 1})
    assert call.await_count == 1


async def test_a_timeout_leaves_the_outcome_open() -> None:
    call = AsyncMock(side_effect=asyncio.TimeoutError)
    with pytest.raises(asyncio.TimeoutError):
        await client_that_answers(call).publish_cloud_dps_once("device", {"201": 1})
    assert call.await_count == 1


async def test_without_a_session_nothing_is_sent() -> None:
    call = AsyncMock()
    client = client_that_answers(call)
    client.tuya_session = AsyncMock(side_effect=ValueError("no id token"))
    with pytest.raises(CommandNotSentError):
        await client.publish_cloud_dps_once("device", {"201": 1})
    assert call.await_count == 0
