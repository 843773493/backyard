"""真实 Gateway／Workspace 通道交接的终态与不重放边界。"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import cast

import httpx
import psutil
import pytest

from app.core.resource_uri import thread_resource_uri
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_uri,
)
from app.testing.model_stream import (
    StreamFrame,
    build_cassette,
    chat_completion_frames,
    done_frame,
)
from tests.support.api_helpers import patch_main_thread_selection
from tests.support.channel_gateway import (
    ChannelGatewayCase,
    _channel_snapshot,
    _emit_fixture_message,
    _mutate_fixture_account,
    _save_fixture_account,
    _send_interactions,
    _tool_interaction,
    _wait_workspace_status,
)
from tests.support.goal_control import goal_control_payload
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)

_MODEL = "fixture-chat"
_MODEL_URL = "https://provider.invalid/v1/chat/completions"
_TERMINAL_DELIVERY_STATES = frozenset({
    "not_received", "sent", "partial", "failed", "cancelled", "unknown",
})


@dataclass(frozen=True, slots=True)
class _BoundChat:
    workspace_id: str
    session_id: str
    thread_id: str


def _text_interaction(asset_id: str, text: str, *, usage: dict[str, int] | None = None) -> dict[str, object]:
    cassette = build_cassette(
        asset_id=asset_id,
        model=_MODEL,
        url=_MODEL_URL,
        frames=chat_completion_frames(
            response_id=f"chatcmpl-{asset_id}",
            model=_MODEL,
            deltas=({"role": "assistant", "content": text},),
            finish_reason="stop", usage=usage,
        ),
    )
    return cast(dict[str, object], cassette.raw["interactions"][0])


def _failure_interaction() -> dict[str, object]:
    cassette = build_cassette(
        asset_id="gateway-channel-provider-failure",
        model=_MODEL,
        url=_MODEL_URL,
        frames=(
            StreamFrame(
                kind="data",
                encoding="json",
                payload={
                    "error": {
                        "type": "permission_error",
                        "message": "通道终态验收的受控 Provider 拒绝",
                    },
                },
            ),
            done_frame(),
        ),
    )
    return cast(dict[str, object], cassette.raw["interactions"][0])


async def _wait_chat(
    case: ChannelGatewayCase,
    conversation_id: str,
    *,
    timeout_seconds: float = 15,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        snapshot = await _channel_snapshot(case.client, case.gateway_id)
        chat = next((
            item
            for item in cast(list[dict[str, object]], snapshot["chats"])
            if cast(dict[str, object], item["identity"])["conversation_id"]
            == conversation_id
        ), None)
        if chat is not None:
            return chat
        await asyncio.sleep(0.05)
    raise TimeoutError(f"通道聊天未在期限内被发现: {conversation_id}")


async def _create_bound_chat(
    case: ChannelGatewayCase,
    control: httpx.AsyncClient,
    *,
    account_id: str,
    conversation_id: str,
    title: str,
    workspace_id: str | None = None,
) -> _BoundChat:
    target_workspace_id = workspace_id or case.workspace_id
    workspace_headers = {"X-Backyard-Workspace-Id": target_workspace_id}
    await _emit_fixture_message(
        control,
        provider_id=case.provider_id,
        account_id=account_id,
        conversation_id=conversation_id,
        source_message_id=f"discover-{conversation_id}",
        text=f"发现并绑定 {conversation_id}",
    )
    chat = await _wait_chat(case, conversation_id)

    response = await case.client.post(
        "/api/v1/sessions",
        json={"title": title, "agent_id": "default"},
        headers=workspace_headers,
    )
    response.raise_for_status()
    session = cast(dict[str, object], response.json()["data"])
    session_id = cast(str, session["session_id"])
    response = await patch_main_thread_selection(case.client, session_id, model_plan_id="default", headers=workspace_headers)
    response.raise_for_status()
    response = await case.client.get(
        f"/api/v1/sessions/{session_id}/main-thread",
        headers=workspace_headers,
    )
    response.raise_for_status()
    thread_id = cast(str, response.json()["data"]["thread_id"])

    response = await case.client.post(
        "/api/gateway/channels/bindings",
        json={
            "target": {"gateway_id": case.gateway_id},
            "action": "bind",
            "chat": chat["identity"],
            "binding_target": {
                "gateway_id": case.gateway_id,
                "workspace_id": target_workspace_id,
                "session_id": session_id,
                "thread_id": thread_id,
            },
            "expected_revision": 0,
        },
    )
    response.raise_for_status()
    return _BoundChat(
        workspace_id=target_workspace_id,
        session_id=session_id,
        thread_id=thread_id,
    )


async def _wait_delivery(
    case: ChannelGatewayCase,
    source_message_id: str,
    expected_status: str,
    *,
    timeout_seconds: float = 90,
) -> tuple[dict[str, object], dict[str, object]]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        snapshot = await _channel_snapshot(case.client, case.gateway_id)
        delivery = next((
            item
            for item in cast(list[dict[str, object]], snapshot["deliveries"])
            if item.get("source_message_id") == source_message_id and (item["status"] == "accepted" if expected_status == "accepted" else item["status"] != "accepted")
        ), None)
        if delivery is not None and delivery["status"] == expected_status:
            return snapshot, delivery
        if delivery is not None and delivery["status"] in _TERMINAL_DELIVERY_STATES:
            raise AssertionError(
                f"通道交接以非预期终态结清: expected={expected_status} actual={delivery}"
            )
        await asyncio.sleep(0.05)
    raise TimeoutError(
        f"通道交接未在期限内结清: source={source_message_id} expected={expected_status}"
    )


async def _turn_detail(
    case: ChannelGatewayCase,
    bound: _BoundChat,
    delivery: dict[str, object],
) -> dict[str, object]:
    turn_id = delivery.get("turn_id")
    if turn_id is None:
        operation = delivery["operation_id"]
        path = f"/api/v1/sessions/{bound.session_id}/threads/{bound.thread_id}/message-submissions/{operation}"
        async with asyncio.timeout(30):
            while turn_id is None:
                receipt = (await case.client.get(path)).raise_for_status().json()["data"]
                assert receipt["thread_id"] == bound.thread_id and receipt["operation_id"] == operation
                turn_id = receipt["accepted"]["turn_id"]
                if turn_id is None:
                    await asyncio.sleep(0.05)
    response = await case.client.post(
        f"/api/v1/sessions/{bound.session_id}/threads/{bound.thread_id}/history",
        json={"turn_ids": [turn_id], "include": ["final_response"]},
        headers={"X-Backyard-Workspace-Id": bound.workspace_id},
    )
    response.raise_for_status()
    items = cast(list[dict[str, object]], response.json()["data"]["items"])
    if len(items) != 1 or items[0]["turn_id"] != turn_id:
        raise AssertionError(f"通道 Turn 终态读取不唯一: {items}")
    return items[0]


async def _send_state(control: httpx.AsyncClient) -> dict[str, object]:
    response = await control.get("/test/channels/sends")
    response.raise_for_status()
    return cast(dict[str, object], response.json())


def _for_source(state: dict[str, object], field: str, source: str) -> list[dict[str, object]]:
    return [
        item
        for item in cast(list[dict[str, object]], state[field])
        if item["source_message_id"] == source
    ]


async def _create_nondefault_workspace(case: ChannelGatewayCase) -> tuple[str, str]:
    root = case.context.workspace_root / "channel-offline-managed"
    prepare_default_test_workspace(
        workspace_root=root,
        template_root=case.context.project_root
        / "tests/fixtures/workspaces/default_test_workspace",
        shared_skill_root=case.context.project_root / "resources/skills",
        fresh_identity=True,
    )
    install_test_workspace_config(
        workspace_root=root,
        config_path=case.context.workspace_root / ".bkyd/workspace.jsonc",
        schema_path=case.context.workspace_root / ".bkyd/workspace_schema.jsonc",
    )
    response = await case.client.post(
        "/api/gateway/workspaces/local",
        json={"root_path": str(root), "name": "Channel offline managed"},
    )
    assert response.status_code == 200, response.text
    items = cast(list[dict[str, object]], response.json()["data"]["items"])
    workspace = next(item for item in items if item["name"] == "Channel offline managed")
    assert workspace["status"] == "ready" and workspace["system_default"] is False
    return cast(str, workspace["workspace_id"]), str(root)


async def _started_account(
    case: ChannelGatewayCase,
    platform_identity: str,
) -> dict[str, object]:
    snapshot = await _channel_snapshot(case.client, case.gateway_id)
    snapshot, account = await _save_fixture_account(
        case,
        snapshot,
        platform_identity,
    )
    snapshot = await _mutate_fixture_account(
        case,
        snapshot,
        cast(str, account["account_id"]),
        "start",
    )
    account = next(
        item
        for item in cast(list[dict[str, object]], snapshot["accounts"])
        if item["account_id"] == account["account_id"]
    )
    assert account["connection_state"] == "connected"
    return account


async def _wait_turn(case, bound, delivery, expected="completed"):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        detail = await _turn_detail(case, bound, delivery)
        if detail["status"] == expected:
            return detail
        await asyncio.sleep(0.05)
    raise AssertionError(f"Turn 未完成: {detail}")


def _request(case, call):
    return json.loads((case.replay.artifacts / f"{call}.json").read_text(encoding="utf-8"))["request"]


def _send_result(request, call_id, *, expected="sent"):
    # 历史可重复使用裸 tool_call_id；只核最近一次发出此调用的模型消息之后的配对结果。
    messages = request["messages"]
    start = max(index for index, message in enumerate(messages) if message.get("role") == "assistant"
        and any(call.get("id") == call_id for call in message.get("tool_calls", [])))
    messages = [message for message in messages[start + 1:] if message.get("role") == "tool" and message.get("tool_call_id") == call_id]
    assert len(messages) == 1, messages
    result = json.loads(messages[0]["content"])["result"]
    assert result["delivery"]["status"] == expected, result
    assert result["delivery"]["platform_message_ids"]
    return result


@pytest.mark.asyncio
async def test_model_tool_progress_and_proactive_send_reach_next_request(channel_gateway_case, fork_deadlines):
    case = channel_gateway_case
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{case.plugin_port}",
        headers={"X-Local-Token": case.plugin_token}, timeout=30, trust_env=False) as control:
        account = await _started_account(case, "model-tools")
        bound = await _create_bound_chat(case, control, account_id=account["account_id"],
            conversation_id="model-tools", title="通道工具闭环")
        conclusion = _send_interactions("工具结论")
        interactions = [
            _tool_interaction("skill_load", {"name": "channel-provider-communication"}, "call-skill"),
            _tool_interaction("search_tools", {"tool_ids": ["send_channel_message"]}, "call-discover"),
            _tool_interaction("invoke_extension_tool", {"tool_name": "send_channel_message", "arguments": {"text": "开始处理"}}, "call-progress"),
            _tool_interaction("read_file", {"path": "README.md"}, "call-work"),
            *conclusion,
        ]
        calls = case.replay.control.plan_model_calls(bound.session_id, bound.thread_id, interactions)
        # 阻塞工作工具之后的请求，证明进展在执行结束前已到平台且回到下一次模型输入。
        case.replay.control.arm(calls[3], "model.response_ready")
        try:
            await _emit_fixture_message(control, provider_id=case.provider_id, account_id=account["account_id"],
                conversation_id="model-tools", source_message_id="tools-input", text="请处理并及时报告进展")
            await asyncio.to_thread(case.replay.control.acknowledged, calls[3], "model.response_ready", 60)
            progress = _send_result(_request(case, calls[3]), "call-progress")
            _, inbound = await _wait_delivery(case, "tools-input", "accepted")
            assert (await _turn_detail(case, bound, inbound))["status"] != "completed"
            assert [r["text"] for r in (await _send_state(control))["receipts"]] == ["开始处理"]
            first_wire = "\n".join(str(message.get("content")) for message in _request(case, calls[0])["messages"])
            assert first_wire.count('<channel_source chat="ch') == 1, first_wire[-2400:]
            assert "binding_revision" not in first_wire and "普通 assistant/final 不会自动外发" in first_wire
            assert 'sender="Fixture user"/>' in first_wire and "source_sender" not in first_wire
            assert "chat" not in progress["delivery"] and progress["target"].startswith("ch")
        finally:
            case.replay.control.release(calls[3], "model.response_ready")
        detail = await _wait_turn(case, bound, inbound)
        assert detail["final_response"] == "WORKBENCH_FINAL_ONLY"
        conclusion_result = _send_result(_request(case, calls[-1]), "call-channel-send")
        receipts = (await _send_state(control))["receipts"]
        assert [r["text"] for r in receipts] == ["开始处理", "工具结论"]
        assert progress["delivery"]["operation_id"] != conclusion_result["delivery"]["operation_id"]
        assert all(r["source_message_id"] == "tools-input" for r in receipts)

        # 同一 Thread，由真实工作台消息入口启动；复用裸 call ID，仍产生新的稳定操作身份。
        active_calls = case.replay.control.plan_model_calls(bound.session_id, bound.thread_id, _send_interactions("主动通知"))
        response = await case.client.post(f"/api/v1/sessions/{bound.session_id}/threads/{bound.thread_id}/messages",
            json={"operation_id": f"workbench-{time.monotonic_ns()}", "message": {"content": "主动通知已绑定用户"}, "run": {}})
        response.raise_for_status()
        accepted = response.json()["data"]
        await _wait_turn(case, bound, accepted)
        active_wire = str(_request(case, active_calls[0])["messages"])
        assert active_wire.count("普通 assistant/final 不会自动外发") == 1
        assert active_wire.count("<channel_source ") == 1
        proactive = _send_result(_request(case, active_calls[-1]), "call-channel-send")
        assert proactive["delivery"].get("source_message_id") is None
        assert proactive["delivery"]["operation_id"] != conclusion_result["delivery"]["operation_id"]
        assert [r["text"] for r in (await _send_state(control))["receipts"]] == ["开始处理", "工具结论", "主动通知"]

        # 当前 Thread 增加第二聊天后，无来源执行必须先取得失败及当前绑定，再明确选择。
        await _emit_fixture_message(control, provider_id=case.provider_id, account_id=account["account_id"],
            conversation_id="second-target", source_message_id="second-discovery", text="发现第二聊天")
        second = await _wait_chat(case, "second-target")
        response = await case.client.post("/api/gateway/channels/bindings", json={
            "target": {"gateway_id": case.gateway_id}, "action": "bind", "chat": second["identity"],
            "binding_target": {"gateway_id": case.gateway_id, "workspace_id": bound.workspace_id,
                "session_id": bound.session_id, "thread_id": bound.thread_id}, "expected_revision": 0})
        response.raise_for_status()
        selected = next(binding for binding in response.json()["data"]["bindings"]
            if binding["chat"]["conversation_id"] == "second-target")
        from app.schemas.gateway.channels import ChannelBindingDTO
        target = ChannelBindingDTO.model_validate(selected).reference
        interactions = [_tool_interaction("invoke_extension_tool", {"tool_name": "send_channel_message",
            "arguments": {"text": "不得隐式广播"}}, "ambiguous-send"),
            _tool_interaction("invoke_extension_tool", {"tool_name": "send_channel_message",
            "arguments": {"text": "明确通知第二聊天", "target": target}}, "selected-send"), _send_interactions("")[-1]]
        selected_calls = case.replay.control.plan_model_calls(bound.session_id, bound.thread_id, interactions)
        response = await case.client.post(f"/api/v1/sessions/{bound.session_id}/threads/{bound.thread_id}/messages",
            json={"operation_id": f"workbench-multiple-{time.monotonic_ns()}",
                "message": {"content": "通知第二聊天"}, "run": {}})
        response.raise_for_status()
        detail = await _wait_turn(case, bound, response.json()["data"])
        rejected = next(message for message in _request(case, selected_calls[1])["messages"]
            if message.get("role") == "tool" and message.get("tool_call_id") == "ambiguous-send")
        rejected = json.loads(rejected["content"])["result"]
        assert rejected["status"] == "failed" and len(rejected["bindings"]) == 2
        selected_result = _send_result(_request(case, selected_calls[2]), "selected-send")
        assert selected_result["target"] == target
        assert [r["text"] for r in (await _send_state(control))["receipts"]] == [
            "开始处理", "工具结论", "主动通知", "明确通知第二聊天"]

        # 真实 fork 保留历史，却不继承父 Thread 的发送范围；显式抄父 target 同样拒绝。
        # 本场景不复制运行资源；使用历史已冻结的 view，不依赖 Terminal／Browser 插件。
        source_uri = thread_resource_uri(bound.workspace_id, bound.session_id, bound.thread_id)
        container_uri = session_resource_uri(bound.workspace_id, bound.session_id)
        operation = f"channel-fork-{time.monotonic_ns()}"
        deadline = fork_deadlines.for_operation(target=container_uri, operation_key=operation)
        response = await deadline.wait(case.client.post(f"/api/v1/sessions/{bound.session_id}/fork-context", json={
            "idempotency_key": operation, "source_uri": source_uri,
            "source_view_id": detail["source_view_id"], "source_view_revision": detail["source_view_revision"],
            "mode": "last_completed_turn_fork", "creation_kind": "new_child_thread",
            "target_container_uri": container_uri}), "channel-fork")
        assert response.status_code == 200, response.text
        forked = response.json()["data"]
        fork_deadlines.complete(deadline)
        child = _BoundChat(bound.workspace_id, forked["session"]["session_id"], forked["thread_id"])
        interactions = [_tool_interaction("invoke_extension_tool", {"tool_name": "send_channel_message",
            "arguments": {"text": "无绑定不可发送"}}, "fork-no-binding"),
            _tool_interaction("invoke_extension_tool", {"tool_name": "send_channel_message",
            "arguments": {"text": "不得借用父绑定", "target": target}}, "fork-parent-target"), _send_interactions("")[-1]]
        fork_calls = case.replay.control.plan_model_calls(child.session_id, child.thread_id, interactions)
        response = await case.client.post(f"/api/v1/sessions/{child.session_id}/threads/{child.thread_id}/messages",
            json={"operation_id": f"workbench-fork-{time.monotonic_ns()}",
                "message": {"content": "验证新 Thread 的通道范围"}, "run": {}})
        response.raise_for_status()
        await _wait_turn(case, child, response.json()["data"])
        for call_id in ("fork-no-binding", "fork-parent-target"):
            result = next(message for message in _request(case, fork_calls[-1])["messages"]
                if message.get("role") == "tool" and message.get("tool_call_id") == call_id)
            result = json.loads(result["content"])["result"]
            assert result["status"] == "failed" and not result.get("bindings")
        assert len((await _send_state(control))["receipts"]) == 4
        (case.context.artifacts_dir / "channel-tool-evidence.json").write_text(json.dumps({
            "calls": calls, "active_calls": active_calls, "selected_calls": selected_calls, "progress": progress,
            "conclusion": conclusion_result, "proactive": proactive,
            "ambiguous": rejected, "selected": selected_result, "fork": forked}, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.asyncio
async def test_send_receipt_survives_exact_backend_recovery_without_resending(channel_gateway_case):
    case = channel_gateway_case
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{case.plugin_port}",
        headers={"X-Local-Token": case.plugin_token}, timeout=30, trust_env=False) as control:
        account = await _started_account(case, "exact-recovery")
        bound = await _create_bound_chat(case, control, account_id=account["account_id"],
            conversation_id="exact-recovery", title="发送回执精确恢复")
        calls = case.replay.control.plan_model_calls(bound.session_id, bound.thread_id, _send_interactions("恢复前已发送"))
        original_call = calls[0] + ":tool-call:call-channel-send"
        phase = "canonical.tool_result.before_commit"
        case.replay.control.arm(original_call, phase)
        try:
            await _emit_fixture_message(control, provider_id=case.provider_id, account_id=account["account_id"],
                conversation_id="exact-recovery", source_message_id="exact-input", text="恢复时不要重复发送")
            await asyncio.to_thread(case.replay.control.acknowledged, original_call, phase, 60)
            _, inbound = await _wait_delivery(case, "exact-input", "accepted")
            before = await _send_state(control)
            assert [receipt["text"] for receipt in before["receipts"]] == ["恢复前已发送"]
            event = next(event for event in case.replay.control.events
                if event["operation_id"] == original_call and event["phase"] == phase)
            # 冻结原 Backend 持有的完整进程树，硬退出后不能遗留同组 worker。
            process = psutil.Process(event["pid"])
            owned = [process, *process.children(recursive=True)]
            for member in reversed(owned):
                member.kill()
            # POSIX 进程由 Gateway 持有并回收；非父进程的 wait 会把 zombie 误作仍在运行。
            exit_deadline = time.monotonic() + 10
            for member in owned:
                while True:
                    try:
                        if member.status() == psutil.STATUS_ZOMBIE:
                            break
                    except psutil.NoSuchProcess:
                        break
                    if time.monotonic() >= exit_deadline:
                        raise TimeoutError(f"原 Backend 成员尚未退出: pid={member.pid}")
                    await asyncio.sleep(0.02)
            case.replay.control.release(original_call, phase)
            await _wait_workspace_status(case, bound.workspace_id, "offline")
            response = await case.client.post(f"/api/gateway/workspaces/{bound.workspace_id}/runtime/start")
            assert response.status_code == 200, response.text
            assert response.json()["data"]["status"] == "started"
            detail = await _wait_turn(case, bound, inbound)
            assert detail["final_response"] == "WORKBENCH_FINAL_ONLY"
            result = _send_result(_request(case, calls[-1]), "call-channel-send")
            assert await _send_state(control) == before
            assert result["delivery"]["platform_message_ids"] == [before["receipts"][0]["platform_message_id"]]
            assert sum(event["operation_id"] == calls[0] and event["phase"] == "model.response_ready"
                for event in case.replay.control.events) == 1
            (case.context.artifacts_dir / "channel-exact-recovery.json").write_text(json.dumps({
                "calls": calls, "inbound": inbound, "crash": event, "receipt": result,
                "platform": before, "turn": detail}, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            case.replay.control.release(original_call, phase)


@pytest.mark.asyncio
async def test_failure_empty_and_cancel_do_not_auto_send(channel_gateway_case):
    case = channel_gateway_case
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{case.plugin_port}",
        headers={"X-Local-Token": case.plugin_token}, timeout=30, trust_env=False) as control:
        account = await _started_account(case, "terminals")
        for label, responses in [("failed", [_failure_interaction()]),
                ("empty", [_text_interaction("empty", "")] * 3)]:
            bound = await _create_bound_chat(case, control, account_id=account["account_id"],
                conversation_id=label, title=label)
            case.replay.control.plan_model_calls(bound.session_id, bound.thread_id, responses)
            await _emit_fixture_message(control, provider_id=case.provider_id, account_id=account["account_id"],
                conversation_id=label, source_message_id=label, text="执行异常也不自动回送")
            _, inbound = await _wait_delivery(case, label, "accepted")
            await _wait_turn(case, bound, inbound, "failed")
            assert (await _send_state(control))["receipts"] == []
        bound = await _create_bound_chat(case, control, account_id=account["account_id"],
            conversation_id="cancelled", title="cancelled")
        call, = case.replay.control.plan_model_calls(bound.session_id, bound.thread_id, [_text_interaction("cancelled", "不应外发")])
        case.replay.control.arm(call, "model.response_ready")
        try:
            await _emit_fixture_message(control, provider_id=case.provider_id, account_id=account["account_id"],
                conversation_id="cancelled", source_message_id="cancelled", text="取消也不自动回送")
            await asyncio.to_thread(case.replay.control.acknowledged, call, "model.response_ready", 30)
            response = await case.client.post(f"/api/v1/sessions/{bound.session_id}/interrupt", params={"thread_id": bound.thread_id})
            response.raise_for_status()
        finally:
            case.replay.control.release(call, "model.response_ready")
        _, inbound = await _wait_delivery(case, "cancelled", "accepted")
        await _wait_turn(case, bound, inbound, "cancelled")
        assert (await _send_state(control))["receipts"] == []


@pytest.mark.asyncio
async def test_offline_workspace_and_unknown_send_are_never_replayed(
    channel_gateway_case: ChannelGatewayCase,
) -> None:
    case = channel_gateway_case
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{case.plugin_port}",
        headers={"X-Local-Token": case.plugin_token},
        timeout=30,
        trust_env=False,
    ) as control:
        account = await _started_account(case, "recovery-account")
        account_id = cast(str, account["account_id"])
        offline_workspace_id, offline_root = await _create_nondefault_workspace(case)
        await _create_bound_chat(
            case,
            control,
            account_id=account_id,
            conversation_id="workspace-offline",
            title="Channel workspace offline",
            workspace_id=offline_workspace_id,
        )
        calls_before = {path.name for path in case.replay.artifacts.glob("*.json")}
        sends_before = await _send_state(control)
        offline_workspace_headers = {
            "X-Backyard-Workspace-Id": offline_workspace_id,
        }

        response = await case.client.post(
            f"/api/gateway/workspaces/{offline_workspace_id}/runtime/stop",
            headers=offline_workspace_headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["status"] == "stopped"
        await _wait_workspace_status(case, offline_workspace_id, "offline")
        offline_source = "source-workspace-offline"
        await _emit_fixture_message(
            control,
            provider_id=case.provider_id,
            account_id=account_id,
            conversation_id="workspace-offline",
            source_message_id=offline_source,
            text="Workspace 离线时不得积压或补跑",
        )
        _snapshot, offline_delivery = await _wait_delivery(
            case,
            offline_source,
            "not_received",
        )
        assert offline_delivery["turn_id"] is None
        assert cast(dict[str, object], offline_delivery["failure"])["code"] == "workspace_not_received"
        assert await _send_state(control) == sends_before
        assert {path.name for path in case.replay.artifacts.glob("*.json")} == calls_before

        response = await case.client.post(
            f"/api/gateway/workspaces/{offline_workspace_id}/runtime/start",
            headers=offline_workspace_headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["status"] == "started"
        await _wait_workspace_status(case, offline_workspace_id, "ready")
        await asyncio.sleep(0.2)
        restored = await _channel_snapshot(case.client, case.gateway_id)
        restored_offline = next(
            item
            for item in cast(list[dict[str, object]], restored["deliveries"])
            if item["source_message_id"] == offline_source
        )
        assert restored_offline == offline_delivery
        assert await _send_state(control) == sends_before
        assert {path.name for path in case.replay.artifacts.glob("*.json")} == calls_before

        unknown = await _create_bound_chat(
            case,
            control,
            account_id=account_id,
            conversation_id="unknown-send",
            title="Channel unknown send",
        )
        unknown_call, _unknown_final_call = case.replay.control.plan_model_calls(
            unknown.session_id,
            unknown.thread_id,
            case.model_interactions,
        )
        response = await control.post(
            "/test/channels/send-outcome",
            json={"outcome": "unknown"},
        )
        response.raise_for_status()
        unknown_source = "source-platform-send-unknown"
        await _emit_fixture_message(
            control,
            provider_id=case.provider_id,
            account_id=account_id,
            conversation_id="unknown-send",
            source_message_id=unknown_source,
            text="平台发送开始后丢失终态",
        )
        snapshot, unknown_delivery = await _wait_delivery(case, unknown_source, "unknown")
        assert cast(dict[str, object], unknown_delivery["failure"])["code"] == "platform_send_unknown"
        unknown_state = await _send_state(control)
        unknown_attempts = _for_source(unknown_state, "attempts", unknown_source)
        assert len(unknown_attempts) == 1 and unknown_attempts[0]["outcome"] == "unknown"
        assert _for_source(unknown_state, "receipts", unknown_source) == []
        assert (case.replay.artifacts / f"{unknown_call}.json").is_file()

        snapshot = await _mutate_fixture_account(case, snapshot, account_id, "stop")
        snapshot = await _mutate_fixture_account(case, snapshot, account_id, "start")
        await asyncio.sleep(0.1)
        replay_state = await _send_state(control)
        assert _for_source(replay_state, "attempts", unknown_source) == unknown_attempts
        assert _for_source(replay_state, "receipts", unknown_source) == []
        after_reconnect = await _channel_snapshot(case.client, case.gateway_id)
        replay_delivery = next(
            item
            for item in cast(list[dict[str, object]], after_reconnect["deliveries"])
            if item["source_message_id"] == unknown_source
        )
        assert replay_delivery == unknown_delivery

        (case.context.artifacts_dir / "channel-recovery-outcomes.json").write_text(
            json.dumps(
                {
                    "workspace_offline": {
                        "workspace_id": offline_workspace_id,
                        "workspace_root": offline_root,
                        "delivery": offline_delivery,
                        "restored_delivery": restored_offline,
                        "model_artifacts": sorted(calls_before),
                    },
                    "unknown_send": {
                        "call_id": unknown_call,
                        "delivery": unknown_delivery,
                        "attempts_before_reconnect": unknown_attempts,
                        "attempts_after_reconnect": _for_source(
                            replay_state,
                            "attempts",
                            unknown_source,
                        ),
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )


@pytest.mark.asyncio
async def test_channel_inputs_share_thread_queue_and_original_receipts(channel_gateway_case: ChannelGatewayCase):
    case = channel_gateway_case
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{case.plugin_port}",
        headers={"X-Local-Token": case.plugin_token}, timeout=30, trust_env=False) as control:
        account = await _started_account(case, "queue")
        account_id = account["account_id"]
        bound = await _create_bound_chat(case, control, account_id=account_id, conversation_id="A", title="混合队列")
        root = f"/api/v1/sessions/{bound.session_id}"
        thread = f"{root}/threads/{bound.thread_id}"
        controls = f"/api/v1/jobs/control?session_id={bound.session_id}&thread_id={bound.thread_id}"
        queue = f"{root}/pending-requests?thread_id={bound.thread_id}"

        async def post(path, body):
            return (await case.client.post(path, json=body)).raise_for_status().json()["data"]

        async def emit(chat, source):
            await _emit_fixture_message(control, provider_id=case.provider_id, account_id=account_id,
                conversation_id=chat, source_message_id=source, text=source)

        async def receipt(operation):
            result = (await case.client.get(f"{thread}/message-submissions/{operation}")).raise_for_status().json()["data"]
            assert result["operation_id"] == operation and result["thread_id"] == bound.thread_id
            return result["accepted"]

        async def dispatched_receipt(operation):
            # 受控上游已收包时，原派发登记可能仍在写队列中。只等待同一操作的首个回执。
            async with asyncio.timeout(10):
                while (current := await receipt(operation))["model_call_id"] is None:
                    await asyncio.sleep(0.05)
                return current

        await emit("B", "discover-B")
        second = await _wait_chat(case, "B")
        target = {"gateway_id": case.gateway_id, "workspace_id": bound.workspace_id,
                  "session_id": bound.session_id, "thread_id": bound.thread_id}
        await post("/api/gateway/channels/bindings", {
            "target": {"gateway_id": case.gateway_id}, "action": "bind", "chat": second["identity"],
            "binding_target": target, "expected_revision": 0,
        })
        paused = await post(controls, {"action": "pause", "operation_id": "a" * 32})
        await emit("A", "incoming-A")
        _, first = await _wait_delivery(case, "incoming-A", "accepted")
        local = await post(f"{thread}/messages", {"operation_id": "workbench-mixed", "run": {},
                                                 "message": {"content": "local-workbench"}})
        await emit("B", "incoming-B")
        _, last = await _wait_delivery(case, "incoming-B", "accepted")
        await emit("B", "incoming-B")
        for delivery in (first, last):
            assert delivery["direction"] == "inbound" and delivery["target"] == target
            assert delivery["turn_id"] is None and delivery["binding_revision"] > 0
            initial = await receipt(delivery["operation_id"])
            assert initial["disposition"] == "queued" and initial["execution_id"] is initial["assembly_id"] is None
        entries = (await case.client.get(queue)).raise_for_status().json()["data"]["requests"]
        assert [entry["operation_id"] for entry in entries] == [item["operation_id"] for item in (first, local, last)]
        assert all(entry["queue_dispatch_policy"] == "after_execution" and entry["withdrawable"]
                   and entry["reorderable"] and not entry["steerable"] for entry in entries)
        await post(f"{thread}/pending-requests/withdraw", {"message_ids": [entries[0]["message_id"]]})
        assert (await receipt(first["operation_id"]))["disposition"] == "withdrawn"
        calls = case.replay.control.plan_model_calls(bound.session_id, bound.thread_id, [
            _text_interaction("queue-local", "工作台结论"), *_send_interactions("只发给 B"),
        ])
        await post(controls, {"action": "resume", "expected_execution_id": None, "expected_pause_id": paused["pause_id"]})
        _, sent = await _wait_delivery(case, "incoming-B", "sent", timeout_seconds=45)
        assert sent["direction"] == "outbound" and sent["chat"]["conversation_id"] == "B"
        adopted = await receipt(last["operation_id"])
        await _wait_turn(case, bound, adopted)
        settled = await receipt(last["operation_id"])
        assert settled["execution_outcome"] == "completed" and settled["model_dispatch_state"] == "completed"
        assert settled["assembly_id"] and settled["model_call_id"] == calls[1]
        assert settled["turn_id"] != (await receipt(local["operation_id"]))["turn_id"]
        wire = json.dumps(_request(case, calls[1])["messages"], ensure_ascii=False)
        assert "incoming-A" not in wire and "incoming-B" in wire and "local-workbench" in wire
        assert [item["text"] for item in (await _send_state(control))["receipts"]] == ["只发给 B"]
        assert not (await case.client.get(queue)).raise_for_status().json()["data"]["requests"]

        # 转引导先取得原输入，打断之后再由队首领取下一条；过期的转引导不能改写已领取结果。
        replay = case.replay.control
        phase = "model.response_ready"
        running, steered, successor = replay.plan_model_calls(bound.session_id, bound.thread_id, [
            _text_interaction("queue-inflight", "原流不再采用"), _text_interaction("queue-steered", "引导后的新流"),
            _text_interaction("queue-next", "下一轮结束"),
        ])
        for call in (running, steered, successor):
            replay.arm(call, phase)
        try:
            await emit("A", "channel-running")
            _, active = await _wait_delivery(case, "channel-running", "accepted")
            await asyncio.to_thread(replay.acknowledged, running, phase, 45)
            await emit("B", "channel-next")
            _, next_input = await _wait_delivery(case, "channel-next", "accepted")
            await emit("A", "channel-steer")
            _, steering = await _wait_delivery(case, "channel-steer", "accepted")
            pending = (await case.client.get(queue)).raise_for_status().json()["data"]
            head, tail = pending["requests"]
            assert tail["steerable"] and tail["operation_id"] == steering["operation_id"]
            converted = await post(f"{thread}/pending-requests/{tail['message_id']}/steer", {
                "operation_id": "convert-tail", "expected_thread_revision": pending["thread_revision"],
            })
            assert converted["operation_id"] == steering["operation_id"]
            await asyncio.to_thread(replay.acknowledged, steered, phase, 45)
            applied = await dispatched_receipt(steering["operation_id"])
            assert applied["disposition"] == "applied" and applied["model_call_id"] == steered
            assert applied["turn_id"] == (await receipt(active["operation_id"]))["turn_id"]
            assert "channel-steer" in str(_request(case, steered)) and "channel-next" not in str(_request(case, steered))
            before_claim = (await case.client.get(queue)).raise_for_status().json()["data"]
            interrupted = await post(controls, {"action": "interrupt", "operation_id": "b" * 32})
            assert interrupted["interrupt_receipt"]["execution_id"] == applied["execution_id"]
            await asyncio.to_thread(replay.acknowledged, successor, phase, 45)
            claimed = await dispatched_receipt(next_input["operation_id"])
            assert claimed["model_call_id"] == successor and claimed["turn_id"] != applied["turn_id"]
            stale = await case.client.post(f"{thread}/pending-requests/{head['message_id']}/steer", json={
                "operation_id": "convert-claimed", "expected_thread_revision": before_claim["thread_revision"],
            })
            assert stale.status_code == 409, stale.text
            replacement = await post("/api/v1/sessions", {"title": "新目标", "agent_id": "default"})
            snapshot = await post("/api/gateway/channels/bindings", {
                "target": {"gateway_id": case.gateway_id}, "action": "bind", "chat": second["identity"],
                "binding_target": {**target, "session_id": replacement["session_id"], "thread_id": ""},
                "expected_revision": next_input["binding_revision"],
            })
            original = next(item for item in snapshot["deliveries"] if item["operation_id"] == next_input["operation_id"])
            assert original["target"] == target and original["binding_revision"] == next_input["binding_revision"]
        finally:
            for call in (running, steered, successor):
                replay.release(call, phase)
        await _wait_turn(case, bound, claimed)
        assert (await receipt(steering["operation_id"]))["execution_outcome"] == "cancelled"
        assert (await receipt(next_input["operation_id"]))["execution_outcome"] == "completed"
        assert [item["text"] for item in (await _send_state(control))["receipts"]] == ["只发给 B"]


@pytest.mark.asyncio
async def test_paused_thread_arbitrates_channel_task_and_goal(channel_gateway_case: ChannelGatewayCase):
    case = channel_gateway_case
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{case.plugin_port}",
                                headers={"X-Local-Token": case.plugin_token}, timeout=30, trust_env=False) as control:
        account = await _started_account(case, "competition")
        bound = await _create_bound_chat(case, control, account_id=account["account_id"],
                                        conversation_id="competition", title="通道与任务共用准入")
        root = f"/api/v1/sessions/{bound.session_id}"
        controls = f"/api/v1/jobs/control?session_id={bound.session_id}&thread_id={bound.thread_id}"
        tasks = "/api/v1/persistent-tasks"

        async def post(path, payload):
            response = await case.client.post(path, json=payload)
            assert response.status_code == 200, response.text
            return response.json()["data"]

        async def get(path):
            return (await case.client.get(path)).raise_for_status().json()["data"]

        paused = await post(controls, {"action": "pause", "operation_id": "c" * 32})
        task = await post(tasks, {"idempotency_key": "create-competition", "enabled": True, "configuration": {
            "name": "通道竞争", "trigger": {"type_id": "builtin.interval", "version": "1", "interval_seconds": 3600,
                "expression": None, "timezone": "UTC", "source_uri": None},
            "condition": {"type_id": "builtin.always", "version": "1", "script": None, "rule": None, "model": None},
            "context": {"type_id": "builtin.literal", "version": "1", "mode": "event", "content": "scheduled-input"},
            "action": {"type_id": "builtin.runtime_source", "version": "1", "delivery_mode": "queue",
                       "target_uri": thread_resource_uri(bound.workspace_id, bound.session_id, bound.thread_id)},
            "policies": {"completion": "continuous", "misfire": "skip", "match_mode": "each_match"}, "token_budget": None,
        }})
        goal = await goal_control_payload(case.client, bound.session_id, {"objective": "competition-goal", "token_budget": 10})

        async def emit():
            await _emit_fixture_message(control, provider_id=case.provider_id, account_id=account["account_id"],
                conversation_id="competition", source_message_id="competition-input", text="competition-input")

        goal_response, run, _ = await asyncio.gather(
            case.client.put(f"{root}/goal", json=goal),
            post(f"{tasks}/{task['task_id']}/checks", {"expected_revision": task["revision"],
                 "idempotency_key": "check-competition", "check_only": False}), emit())
        assert goal_response.status_code == 200, goal_response.text
        await emit()
        _, inbound = await _wait_delivery(case, "competition-input", "accepted", timeout_seconds=20)
        run_path = f"{tasks}/{task['task_id']}/runs/{run['run_id']}"
        async with asyncio.timeout(20):
            while not (task_input := (await get(run_path))["input_receipt"]):
                await asyncio.sleep(0.05)
        queue_path = f"{root}/pending-requests?thread_id={bound.thread_id}"
        queue = (await get(queue_path))["requests"]
        first, second = queue
        assert first["operation_id"] == inbound["operation_id"] and second["message_id"] == task_input["message_id"], queue
        assert all(item["job_id"] is None for item in queue)
        assert not (await _send_state(control))["receipts"]
        replay = case.replay.control
        calls = replay.plan_model_calls(bound.session_id, bound.thread_id, [
            *_send_interactions("competition-reply"),
            _text_interaction("scheduled-input", "scheduled-result"),
            _text_interaction("competition-goal", "goal-result",
                              usage={"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}),
        ])
        await post(controls, {"action": "resume", "expected_execution_id": None, "expected_pause_id": paused["pause_id"]})
        await _wait_delivery(case, "competition-input", "sent", timeout_seconds=45)
        async with asyncio.timeout(45):
            while (goal_state := (await get(f"{root}/goal"))["goal"])["status"] != "budget_limited":
                await asyncio.sleep(0.1)
        assert goal_state["tokens_used"] == 11, goal_state
        task_result = await get(run_path)
        assert task_result["input_receipt"]["model_call_id"] == calls[2] and task_result["execution_outcome"] == "completed", task_result
        accepted = (await get(
            f"{root}/threads/{bound.thread_id}/message-submissions/{inbound['operation_id']}"
        ))["accepted"]
        assert accepted["model_call_id"] == calls[0]
        assert accepted["execution_id"] != task_result["input_receipt"]["execution_id"]
        await _wait_turn(case, bound, accepted)
        task_messages = _request(case, calls[2])["messages"]
        assert any("scheduled-input" in str(m["content"]) and "<channel_source " not in str(m["content"]) for m in task_messages)
        assert str(task_messages).count("<channel_source ") == 1
        goal_messages = _request(case, calls[3])["messages"]
        assert any(goal_state["goal_id"] in str(m["content"]) for m in goal_messages)
        assert str(goal_messages).count("<channel_source ") == 1
        assert not (await get(queue_path))["requests"]
        sends = await _send_state(control)
        assert len(sends["attempts"]) == len(sends["receipts"]) == 1
        assert sends["receipts"][0]["source_message_id"] == "competition-input"
        assert sends["receipts"][0]["text"] == "competition-reply"
        result = _send_result(_request(case, calls[1]), "call-channel-send")
        assert result["delivery"]["platform_message_ids"] == [sends["receipts"][0]["platform_message_id"]]
        assert [event["operation_id"] for event in replay.events if event["phase"] == "model.response_ready"] == list(calls)
        log = (case.context.artifacts_dir / "gateway/gateway.stderr.log").read_text(encoding="utf-8")
        # 入站核验一次，通道、定时任务和 Goal 分别沿队列中的 Gateway 身份读取一次，工具续跑不再读取。
        assert log.count("POST /api/gateway/internal/channels/context HTTP/1.1") == 4
        assert log.count("POST /api/gateway/internal/channels/release-source HTTP/1.1") == 1
        (case.context.artifacts_dir / "channel-competition.json").write_text(json.dumps({
            "queue": queue, "inbound": accepted, "task": task_result, "goal": goal_state, "model_calls": calls,
            "platform": sends}, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("rebind", [False, True], ids=["platform-rejected", "binding-changed"])
async def test_partial_send_preserves_only_platform_confirmed_segments(channel_gateway_case, rebind):
    case = channel_gateway_case
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{case.plugin_port}",
            headers={"X-Local-Token": case.plugin_token}, timeout=30, trust_env=False) as control:
        account = await _started_account(case, "partial")
        bound = await _create_bound_chat(case, control, account_id=account["account_id"],
            conversation_id="partial", title="分段实收")
        text = "首" * 128 + "次" * 128 + "末"
        calls = case.replay.control.plan_model_calls(bound.session_id, bound.thread_id, _send_interactions(text))
        outcome = "/test/channels/send-outcome"
        if rebind:
            replacement = (await case.client.post("/api/v1/sessions", json={
                "title": "改绑目标", "agent_id": "default",
            })).raise_for_status().json()["data"]
        (await control.post(outcome, json={"outcome": "hold" if rebind else "failed",
                                           "segment_index": 0 if rebind else 1})).raise_for_status()
        await _emit_fixture_message(control, provider_id=case.provider_id, account_id=account["account_id"],
            conversation_id="partial", source_message_id="partial-input", text="验证分段发送")
        _, inbound = await _wait_delivery(case, "partial-input", "accepted")
        if rebind:
            async with asyncio.timeout(45):
                while not (await _send_state(control))["receipts"]:
                    await asyncio.sleep(0.05)
            try:
                (await case.client.post("/api/gateway/channels/bindings", json={
                    "target": {"gateway_id": case.gateway_id}, "action": "bind", "chat": inbound["chat"],
                    "binding_target": {**inbound["target"], "session_id": replacement["session_id"], "thread_id": ""},
                    "expected_revision": inbound["binding_revision"],
                })).raise_for_status()
            finally:
                (await control.post(outcome, json={"outcome": "release"})).raise_for_status()
        _, delivery = await _wait_delivery(case, "partial-input", "partial")
        await _wait_turn(case, bound, inbound)
        assert delivery["target"] == inbound["target"] and delivery["binding_revision"] == inbound["binding_revision"]
        assert (delivery["sent_segments"], delivery["total_segments"]) == (1, 3)
        assert delivery["failure"]["code"] == ("binding_changed" if rebind else "platform_rejected")
        state = await _send_state(control)
        expected = [(0, "sent")] if rebind else [(0, "sent"), (1, "failed")]
        assert [(item["segment_index"], item["outcome"]) for item in state["attempts"]] == expected
        receipt, = state["receipts"]
        assert receipt["text"] == text[:128] and receipt["delivery_id"] == delivery["operation_id"]
        result = _send_result(_request(case, calls[1]), "call-channel-send", expected="partial")
        assert result["delivery"]["platform_message_ids"] == delivery["platform_message_ids"] == [receipt["platform_message_id"]]
        (case.context.artifacts_dir / "partial-send.json").write_text(json.dumps({
            "platform": state, "delivery": delivery, "result": result}, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.asyncio
async def test_binding_change_between_tool_requests_is_adopted_once(channel_gateway_case):
    from app.schemas.gateway.channels import ChannelBindingDTO

    case = channel_gateway_case
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{case.plugin_port}",
        headers={"X-Local-Token": case.plugin_token}, timeout=30, trust_env=False) as control:
        account = await _started_account(case, "mid-turn")
        bound = await _create_bound_chat(case, control, account_id=account["account_id"],
            conversation_id="original", title="执行中新增绑定")
        await _emit_fixture_message(control, provider_id=case.provider_id, account_id=account["account_id"],
            conversation_id="additional", source_message_id="discover-additional", text="发现第二聊天")
        chat = await _wait_chat(case, "additional")
        replay = case.replay.control
        first, second, final = replay.plan_model_calls(bound.session_id, bound.thread_id, [
            _tool_interaction("invoke_extension_tool", {"tool_name": "send_channel_message",
                "arguments": {"text": "不能改投"}}, "stale-default"),
            _tool_interaction("search_tools", {"tool_ids": ["send_channel_message"]}, "lookup"),
            _text_interaction("finish", "已刷新"),
        ])
        replay.arm(first, "model.response_ready")
        try:
            response = await case.client.post(f"/api/v1/sessions/{bound.session_id}/threads/{bound.thread_id}/messages",
                json={"operation_id": f"mid-turn-{time.monotonic_ns()}", "message": {"content": "检查绑定"}, "run": {}})
            accepted = response.raise_for_status().json()["data"]
            await asyncio.to_thread(replay.acknowledged, first, "model.response_ready", 45)
            updated = await case.client.post("/api/gateway/channels/bindings", json={
                "target": {"gateway_id": case.gateway_id}, "action": "bind", "chat": chat["identity"],
                "binding_target": {"gateway_id": case.gateway_id, "workspace_id": bound.workspace_id,
                    "session_id": bound.session_id, "thread_id": bound.thread_id}, "expected_revision": 0})
            bindings = updated.raise_for_status().json()["data"]["bindings"]
            ref = next(ChannelBindingDTO.model_validate(b).reference for b in bindings if b["chat"] == chat["identity"])
        finally:
            replay.release(first, "model.response_ready")
        await _wait_turn(case, bound, accepted)
        for call, count in ((first, 0), (second, 1), (final, 1)):
            wire = str([m["content"] for m in _request(case, call)["messages"] if m["role"] in {"user", "system"}])
            assert wire.count(ref) == count, wire[-1800:]
            assert wire.count("普通 assistant/final 不会自动外发") == 1
        assert (await _send_state(control))["receipts"] == []
