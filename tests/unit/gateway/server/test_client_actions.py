"""临时窗口不按显示名或 Thread 合并，写入以开始确认划分失联结果。"""

import asyncio
import json
from contextlib import AsyncExitStack, aclosing

import pytest

from app.gateway.server.client_actions import ClientActions
from app.schemas.gateway.client_actions import (
    ClientActionDispatchDTO,
    ClientActionReplyDTO,
    ClientWindowDTO,
)


@pytest.fixture
def window():
    return ClientWindowDTO(host="web", platform="linux", profile="default", browser="Chrome", capabilities=["settings"])


@pytest.fixture
def command():
    return ClientActionDispatchDTO(gateway_id="gateway", workspace_id="workspace", operation_id="first",
                                   kind="settings", payload={"action": "list_clients"})


@pytest.mark.asyncio
async def test_client_refs_are_not_credentials_or_reassigned_on_reconnect(window, command):
    owner = ClientActions()
    async with AsyncExitStack() as stack:
        streams = [await stack.enter_async_context(aclosing(owner.subscribe(window))) for _ in range(10)]
        keys = [json.loads(await anext(stream))["data"]["channel"] for stream in streams]
        directory = await owner.dispatch(command)
        refs = [client["client_ref"] for client in directory["clients"]]
        assert len(set(refs)) == 10 and not set(keys).intersection(refs)
        assert (await owner.dispatch(command.model_copy(update={"kind": "ui"})))["total"] == 0
        command = command.model_copy(update={"payload": {"action": "read"}})
        assert (await owner.dispatch(command))["state"] == "ambiguous"
        command = command.model_copy(update={"client_ref": refs[4]})
        task = asyncio.create_task(owner.dispatch(command))
        action = json.loads(await asyncio.wait_for(anext(streams[4]), 1))["data"]
        assert action["operation_id"] == command.operation_id
        reply = ClientActionReplyDTO(channel=keys[0], action_id=action["action_id"], phase="finish", result={"state": "ok"})
        with pytest.raises(PermissionError):
            owner.reply(reply)
        owner.reply(reply.model_copy(update={"channel": keys[4]}))
        assert await task == {"state": "ok", "client_ref": refs[4]}
        await streams[4].aclose()
        assert (await owner.dispatch(command))["state"] == "unavailable"
    async with aclosing(owner.subscribe(window)) as replacement:
        await anext(replacement)
        assert (await owner.dispatch(command))["state"] == "unavailable"


@pytest.mark.asyncio
async def test_only_window_is_not_issuing_window_and_profile_change_retires_reference(window, command):
    owner = ClientActions()
    async with aclosing(owner.subscribe(window)) as stream:
        await anext(stream)
        current = command.model_copy(update={"payload": {"action": "read", "client_target": "current"}})
        result = await asyncio.wait_for(owner.dispatch(current), 1)
        assert result["state"] == "ambiguous" and result["total"] == 1
        old = result["clients"][0]["client_ref"]
    async with aclosing(owner.subscribe(window.model_copy(update={"profile": "other"}))) as stream:
        await anext(stream)
        apply = command.model_copy(update={"payload": {"action": "apply"}, "client_ref": old})
        assert (await asyncio.wait_for(owner.dispatch(apply), 1))["state"] == "unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("outcome", ["cancel", "offline", "timeout"])
async def test_client_action_interruption(window, command, started, outcome, monkeypatch):
    owner = ClientActions()
    monkeypatch.setattr("app.gateway.server.client_actions.MACHINE_REPLY_TIMEOUT_SECONDS", 0.1)
    async with aclosing(owner.subscribe(window)) as stream:
        key = json.loads(await anext(stream))["data"]["channel"]
        task = asyncio.create_task(owner.dispatch(command.model_copy(update={"payload": {"action": "apply"}})))
        action = json.loads(await asyncio.wait_for(anext(stream), 1))["data"]
        reply = ClientActionReplyDTO(channel=key, action_id=action["action_id"], phase="begin", result={})
        if started:
            owner.reply(reply)
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            if outcome == "offline":
                await stream.aclose()
            assert (await task)["state"] == ("unknown" if started else "unavailable")
        with pytest.raises(PermissionError):
            owner.reply(reply)
