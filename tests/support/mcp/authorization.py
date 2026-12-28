"""跟随产品授权入口完成测试 OAuth 握手。"""

from __future__ import annotations

import asyncio
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.support.model_stream.debug_tool_calls import _tool_call


async def authorize(client, secure, operation_id):
    async with asyncio.timeout(12):
        while True:
            status = await client.get(f"/api/v1/mcp/connection-operations/{operation_id}", params={"wait_timeout_ms": 100})
            assert status.status_code == 200, status.text
            if status.json()["data"]["status"] == "waiting_user":
                break
    response = await client.get(f"/api/v1/mcp/connection-operations/{operation_id}/authorization")
    assert response.status_code == 200, response.text
    async with httpx.AsyncClient() as browser:
        redirect = await browser.get(response.json()["data"]["authorization_url"])
    assert redirect.status_code == 303
    callback = {name: values[0] for name, values in parse_qs(urlparse(redirect.headers["location"]).query).items()}
    response = await client.post(f"/api/v1/mcp/connection-operations/{operation_id}/callback", json=callback)
    assert response.status_code == 200, response.text
    duplicate = await client.post(f"/api/v1/mcp/connection-operations/{operation_id}/callback", json=callback)
    assert duplicate.status_code in {400, 409}
    return callback


@pytest.fixture
def wait_mount(product_workspace):
    return product_workspace.mount


@pytest.fixture
def wait_plan():
    def plan(replay, session, thread, continuation, operation_id=None, *, interleaved_user=False, keep_origin=False):
        request = {"operation": "connect", "server_id": "secure", "continuation": continuation} if operation_id is None else {
            "operation": "status", "operation_id": operation_id, "continuation": continuation,
        }
        operations = [
            ("invoke_extension_tool", {"tool_name": "connections.manage", "arguments": {"request": request}}),
            ("search_tools", {"tool_ids": ["mcp__schema__probe"]}) if keep_origin else None,
            ("search_tools", {"tool_ids": ["mcp__secure__probe"]}),
            ("invoke_extension_tool", {"tool_name": "mcp__secure__probe", "arguments": {"proof": "authorized-continuation"}}),
            None,
        ]
        if interleaved_user:
            operations.insert(2, None)
        interactions = []
        for index, operation in enumerate(operations):
            text = "已登记等待，结束本次执行。" if index == 1 else "已从授权后独立执行继续。"
            if interleaved_user and index == 2:
                text = "已处理交错的用户输入。"
            delta = {"content": text}
            if operation is not None:
                delta = {"tool_calls": [_tool_call(call_index=index, name=operation[0], arguments=operation[1])]}
            interaction = build_cassette(
                asset_id=f"connection-wait-{index}", model="control-replay-model",
                url="https://provider.invalid/v1/chat/completions",
                frames=chat_completion_frames(
                    response_id=f"chatcmpl-connection-wait-{index}", model="control-replay-model",
                    deltas=({"role": "assistant", **delta},), finish_reason="tool_calls" if operation else "stop",
                ),
            ).raw["interactions"]
            assert isinstance(interaction, list) and isinstance(interaction[0], dict)
            interactions.append(interaction[0])
        return replay.control.plan_model_calls(session, thread, interactions)
    return plan


async def task_resource(client, session, task_id, status):
    async with asyncio.timeout(30):
        while True:
            response = await client.get(f"/api/v1/sessions/{session}/resources")
            assert response.status_code == 200, response.text
            resources = response.json()["data"]["items"]
            item = next((item for item in resources if item["resource_id"] == task_id), None)
            if item is not None and item["status"] == status:
                if status != "completed":
                    return item
                detail = await client.get(f"/api/v1/sessions/{session}/resources/background_task/{task_id}")
                assert detail.status_code == 200, detail.text
                return detail.json()["data"]
            assert item is None or item["status"] not in {"failed", "cancelled", "deleted"}, item
            await asyncio.sleep(0.05)


@pytest.fixture
def discovery_plan():
    def plan(replay, session, thread, operations, *, key):
        interactions = []
        for index in range(len(operations) + 1):
            delta = {"content": "已核查目录与连接事实。"} if index == len(operations) else {
                "tool_calls": [_tool_call(call_index=index, name=operations[index][0], arguments=operations[index][1])],
            }
            interaction = build_cassette(
                asset_id=f"{key}-{index}", model="control-replay-model",
                url="https://provider.invalid/v1/chat/completions",
                frames=chat_completion_frames(
                    response_id=f"chatcmpl-{key}-{index}", model="control-replay-model",
                    deltas=({"role": "assistant", **delta},), finish_reason="stop" if index == len(operations) else "tool_calls",
                ),
            ).raw["interactions"]
            assert isinstance(interaction, list) and isinstance(interaction[0], dict)
            interactions.append(interaction[0])
        return replay.control.plan_model_calls(session, thread, interactions)
    return plan
