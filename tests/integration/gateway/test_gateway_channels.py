"""真实 Gateway／Workspace／通道插件共享装具。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import cast

import httpx
import pytest

from app.core.identifier import create_prefixed_id
from tests.support.api_helpers import patch_main_thread_selection
from tests.support.channel_gateway import (
    _ALTERNATE_PACKAGE_ID,
    _ALTERNATE_PLUGIN_ID,
    _ALTERNATE_PROVIDER_ID,
    _PROVIDER_ID,
    _RAW_REPLY_TAIL,
    ChannelGatewayCase,
    _backend_log_contains,
    _channel_snapshot,
    _emit_fixture_message,
    _long_model_interactions,
    _long_reply_text,
    _mutate_fixture_account,
    _plugin_control_identity,
    _save_fixture_account,
    _set_channel_plugin_enabled,
    _wait_for_channel_plugin,
)
from tests.support.plugin_package import install_plugin_async
from tests.support.target_gateway_network import (
    TargetGatewayNetwork,
    read_http_observations,
)


def test_channel_snapshot_rejects_deleted_connection(
    target_gateway_network: TargetGatewayNetwork,
) -> None:
    network = target_gateway_network
    entrance, _ = network.clients
    _, remote_id = network.gateway_ids
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
    connections: set[str] = set()
    for username in ("channels-first", "channels-second"):
        registered = entrance.post("/api/gateway/remote-gateways", json={
            "name": username, "host": "127.0.0.1", "port": 22, "username": username,
            "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
        }).raise_for_status().json()["data"]
        peer, = [item for item in registered["items"] if item["gateway_id"] == remote_id]
        connections = {item["gateway_connection_id"] for item in peer["remote_gateways"]}
    removed, remaining = sorted(connections)
    entrance.delete(f"/api/gateway/remote-gateways/{removed}").raise_for_status()

    def snapshot(connection_id: str, request_id: str) -> httpx.Response:
        return entrance.post(
            "/api/gateway/channels/snapshot",
            json={"target": {"gateway_id": remote_id, "gateway_connection_id": connection_id}},
            headers={"X-Request-ID": request_id},
        )

    request_id = "channels-deleted-connection"
    rejected = snapshot(removed, request_id)
    assert rejected.status_code == 409, rejected.text
    assert rejected.headers["X-Request-ID"] == rejected.json()["request_id"] == request_id
    assert "未知远程 Gateway 连接" in rejected.json()["detail"]
    assert not read_http_observations(network.observation_paths["gateway-b"], request_id)
    accepted = snapshot(remaining, "channels-remaining-connection").raise_for_status()
    assert accepted.json()["data"]["gateway_id"] == remote_id


@pytest.mark.asyncio
async def test_multiple_plugins_and_account_lifecycle_share_one_channel_owner(
    channel_gateway_case: ChannelGatewayCase,
    prepared_channel_provider_package: Path,
) -> None:
    case = channel_gateway_case
    alternate = prepared_channel_provider_package.with_name("channel-provider-alt.zip")
    await install_plugin_async(
        lambda path, payload: case.client.post(path, json=payload),
        gateway_id=case.gateway_id,
        path=str(alternate),
    )
    await _set_channel_plugin_enabled(
        case.client,
        case.gateway_id,
        package_id=_ALTERNATE_PACKAGE_ID,
        plugin_id=_ALTERNATE_PLUGIN_ID,
        enabled=True,
    )
    await _wait_for_channel_plugin(
        case.client,
        case.gateway_id,
        package_id=_ALTERNATE_PACKAGE_ID,
        plugin_id=_ALTERNATE_PLUGIN_ID,
    )
    snapshot = await _channel_snapshot(case.client, case.gateway_id)
    providers = cast(list[dict[str, object]], snapshot["providers"])
    assert {
        cast(dict[str, object], item["identity"])["provider_id"] for item in providers
    } == {_PROVIDER_ID, _ALTERNATE_PROVIDER_ID}

    alternate_port, alternate_token = _plugin_control_identity(
        case.backyard_home,
        package_id=_ALTERNATE_PACKAGE_ID,
        plugin_id=_ALTERNATE_PLUGIN_ID,
    )
    async with (
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{case.plugin_port}",
            headers={"X-Local-Token": case.plugin_token},
            timeout=30,
            trust_env=False,
        ) as control,
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{alternate_port}",
            headers={"X-Local-Token": alternate_token},
            timeout=30,
            trust_env=False,
        ) as alternate_control,
    ):
        initial = (await control.get("/test/channels/connections")).json()
        snapshot, first = await _save_fixture_account(case, snapshot, "first-account")
        after_first_save = (await control.get("/test/channels/connections")).json()
        assert after_first_save["instance_id"] == initial["instance_id"]
        snapshot, duplicate = await _save_fixture_account(case, snapshot, "first-account")
        assert duplicate["account_id"] == first["account_id"]
        assert len([
            item for item in cast(list[dict[str, object]], snapshot["accounts"])
            if item["platform_identity"] == "first-account"
        ]) == 1
        snapshot, replacement = await _save_fixture_account(
            case,
            snapshot,
            "first-account",
            expected_account_id=cast(str, first["account_id"]),
        )
        assert replacement["account_id"] == first["account_id"]
        assert (await control.get("/test/channels/connections")).json()["instance_id"] == initial["instance_id"]
        snapshot, second = await _save_fixture_account(case, snapshot, "second-account")
        snapshot, alternate_account = await _save_fixture_account(
            case,
            snapshot,
            "alternate-account",
            provider_id=_ALTERNATE_PROVIDER_ID,
        )
        snapshot = await _mutate_fixture_account(
            case, snapshot, cast(str, first["account_id"]), "start",
        )
        snapshot = await _mutate_fixture_account(
            case, snapshot, cast(str, second["account_id"]), "start",
        )
        snapshot = await _mutate_fixture_account(
            case, snapshot, cast(str, alternate_account["account_id"]), "start",
        )
        connections = (await control.get("/test/channels/connections")).json()
        assert connections["instance_id"] == initial["instance_id"]
        assert connections["active"] == 2
        alternate_connections = (await alternate_control.get("/test/channels/connections")).json()
        assert alternate_connections["active"] == 1
        assert alternate_connections["accounts"] == [alternate_account["account_id"]]

        snapshot = await _mutate_fixture_account(
            case, snapshot, cast(str, first["account_id"]), "delete",
        )
        connections = (await control.get("/test/channels/connections")).json()
        assert connections["active"] == 1
        assert connections["event_stream_active"] == 1
        assert connections["accounts"] == [second["account_id"]]
        assert [
            item["account_id"]
            for item in cast(list[dict[str, object]], snapshot["accounts"])
            if cast(dict[str, object], item["provider"])["provider_id"] == _PROVIDER_ID
        ] == [second["account_id"]]

        await _emit_fixture_message(
            control,
            provider_id=_PROVIDER_ID,
            account_id=cast(str, first["account_id"]),
            conversation_id="deleted-account-late-chat",
            source_message_id=f"deleted-late-{time.monotonic_ns()}",
            text="删除前已进入 SDK 队列的迟到消息",
        )
        await _emit_fixture_message(
            control,
            provider_id=_PROVIDER_ID,
            account_id=cast(str, second["account_id"]),
            conversation_id="survivor-chat",
            source_message_id=f"survivor-source-{time.monotonic_ns()}",
            text="event stream remains active",
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            snapshot = await _channel_snapshot(case.client, case.gateway_id)
            if any(
                cast(dict[str, object], item["identity"])["conversation_id"]
                == "survivor-chat"
                for item in cast(list[dict[str, object]], snapshot["chats"])
            ):
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("删除兄弟账号后 provider 事件流没有继续接收")

        alternate_discovery_source = f"alternate-discovery-{time.monotonic_ns()}"
        await _emit_fixture_message(
            alternate_control,
            provider_id=_ALTERNATE_PROVIDER_ID,
            account_id=cast(str, alternate_account["account_id"]),
            conversation_id="alternate-chat",
            source_message_id=alternate_discovery_source,
            text="alternate provider discovery",
        )
        deadline = time.monotonic() + 10
        alternate_chat: dict[str, object] | None = None
        while time.monotonic() < deadline:
            snapshot = await _channel_snapshot(case.client, case.gateway_id)
            alternate_chat = next((
                item for item in cast(list[dict[str, object]], snapshot["chats"])
                if cast(dict[str, object], item["identity"])["conversation_id"] == "alternate-chat"
                and cast(dict[str, object], cast(dict[str, object], item["identity"])["provider"])[
                    "provider_id"
                ] == _ALTERNATE_PROVIDER_ID
            ), None)
            if alternate_chat is not None:
                break
            await asyncio.sleep(0.05)
        if alternate_chat is None:
            raise AssertionError("alternate provider 没有完成聊天发现")

        created = await case.client.post(
            "/api/v1/sessions",
            json={"title": "Alternate channel raw reply", "agent_id": "default"},
        )
        created.raise_for_status()
        session = created.json()["data"]
        updated = await patch_main_thread_selection(
            case.client, session["session_id"], model_plan_id="default",
        )
        updated.raise_for_status()
        main = await case.client.get(
            f"/api/v1/sessions/{session['session_id']}/main-thread",
        )
        main.raise_for_status()
        thread = main.json()["data"]
        call_ids = case.replay.control.plan_model_calls(
            session["session_id"],
            thread["thread_id"],
            _long_model_interactions(),
        )
        assert len(call_ids) == 2

        other = await case.client.post(
            "/api/v1/sessions",
            json={"title": "Unrelated channel target", "agent_id": "default"},
        )
        other.raise_for_status()
        binding_path = "/api/gateway/channels/bindings"
        target = {
            "gateway_id": case.gateway_id,
            "workspace_id": case.workspace_id,
            "session_id": other.json()["data"]["session_id"],
            "thread_id": thread["thread_id"],
        }
        binding_request = {
            "target": {"gateway_id": case.gateway_id},
            "action": "bind",
            "chat": alternate_chat["identity"],
            "binding_target": target,
            "expected_revision": 0,
        }
        denied = await case.client.post(
            binding_path, json=binding_request, headers={"X-Local-Token": "invalid"},
        )
        assert denied.status_code == 401
        wrong_session = await case.client.post(binding_path, json=binding_request)
        assert wrong_session.status_code == 409
        assert "404" in wrong_session.json()["detail"]

        target["session_id"] = session["session_id"]
        bound = await case.client.post(binding_path, json=binding_request)
        bound.raise_for_status()
        snapshot = cast(dict[str, object], bound.json()["data"])
        binding = next(
            row for row in cast(list[dict[str, object]], snapshot["bindings"])
            if row["chat"] == alternate_chat["identity"]
        )
        assert binding["target"] == target
        thread_path = f"/api/v1/sessions/{session['session_id']}/threads/{thread['thread_id']}"
        assert _backend_log_contains(case.backyard_home, f"HEAD {thread_path}")
        assert not _backend_log_contains(case.backyard_home, f"{thread_path}/history")

        default_request = {
            **binding_request,
            "binding_target": {
                "gateway_id": case.gateway_id,
                "workspace_id": case.workspace_id,
                "session_id": session["session_id"],
                "thread_id": "",
            },
            "expected_revision": binding["revision"],
        }
        rebound = await case.client.post(binding_path, json=default_request)
        rebound.raise_for_status()
        snapshot = cast(dict[str, object], rebound.json()["data"])
        assert any(
            row["chat"] == alternate_chat["identity"] and row["target"] == target
            for row in cast(list[dict[str, object]], snapshot["bindings"])
        )

        execution_source = f"alternate-execution-{time.monotonic_ns()}"
        await _emit_fixture_message(
            alternate_control,
            provider_id=_ALTERNATE_PROVIDER_ID,
            account_id=cast(str, alternate_account["account_id"]),
            conversation_id="alternate-chat",
            source_message_id=execution_source,
            text="return the planned long raw-content reply",
        )
        expected_long_reply = _long_reply_text()
        deadline = time.monotonic() + 90
        matched_receipts: list[dict[str, object]] = []
        while time.monotonic() < deadline:
            sends = (await alternate_control.get("/test/channels/sends")).json()["receipts"]
            matched_receipts = [
                item for item in cast(list[dict[str, object]], sends)
                if item["source_message_id"] == execution_source
            ]
            if _RAW_REPLY_TAIL in "".join(cast(str, item["text"]) for item in matched_receipts):
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("alternate provider 没有收到完整长回复")
        matched_receipts.sort(key=lambda item: cast(int, item["segment_index"]))
        delivered_text = "".join(cast(str, item["text"]) for item in matched_receipts)
        assert delivered_text == expected_long_reply
        assert delivered_text.startswith("```ts\n") and delivered_text.endswith("\n```")
        assert [item["segment_index"] for item in matched_receipts] == list(range(len(matched_receipts)))

        assert not _backend_log_contains(case.backyard_home, "/items/inspect")
        snapshot = await _channel_snapshot(case.client, case.gateway_id)
        delivery = next(
            item for item in cast(list[dict[str, object]], snapshot["deliveries"])
            if item["source_message_id"] == execution_source and item["status"] == "sent"
        )
        assert delivery["status"] == "sent"
        assert delivery["sent_segments"] == len(matched_receipts)

        receipts_before_restart = (await alternate_control.get("/test/channels/sends")).json()[
            "receipts"
        ]
        snapshot = await _mutate_fixture_account(
            case, snapshot, cast(str, alternate_account["account_id"]), "stop",
        )
        assert (await alternate_control.get("/test/channels/connections")).json()["active"] == 0
        snapshot = await _mutate_fixture_account(
            case, snapshot, cast(str, alternate_account["account_id"]), "start",
        )
        assert (await alternate_control.get("/test/channels/connections")).json()["active"] == 1
        await asyncio.sleep(0.1)
        assert (await alternate_control.get("/test/channels/sends")).json()[
            "receipts"
        ] == receipts_before_restart

        snapshot = await _mutate_fixture_account(
            case, snapshot, cast(str, second["account_id"]), "stop",
        )
        assert (await control.get("/test/channels/connections")).json()["active"] == 0

        binding = next(
            row for row in cast(list[dict[str, object]], snapshot["bindings"])
            if row["chat"] == alternate_chat["identity"]
        )
        catalog = await case.client.get("/api/v1/session-catalog/snapshot")
        catalog.raise_for_status()
        operation_id = create_prefixed_id("op")
        deletion = await case.client.post("/api/v1/session-catalog/operations:enqueue", json={
            "intents": [{
                "client_operation_id": operation_id, "client_sequence": 1,
                "kind": "delete_session", "target_node_id": session["session_id"],
                "base_catalog_revision": catalog.json()["data"]["catalog_revision"],
            }],
        })
        assert deletion.status_code == 202, deletion.text
        async with asyncio.timeout(15):
            while (await case.client.head(thread_path)).status_code != 404:
                await asyncio.sleep(0.05)
        unbound = await case.client.post(binding_path, json={
            "target": {"gateway_id": case.gateway_id},
            "action": "unbind", "chat": alternate_chat["identity"],
            "expected_revision": binding["revision"],
        })
        unbound.raise_for_status()
        assert all(
            row["chat"] != alternate_chat["identity"]
            for row in cast(list[dict[str, object]], unbound.json()["data"]["bindings"])
        )

    await _set_channel_plugin_enabled(
        case.client,
        case.gateway_id,
        package_id=_ALTERNATE_PACKAGE_ID,
        plugin_id=_ALTERNATE_PLUGIN_ID,
        enabled=False,
    )
    await _wait_for_channel_plugin(
        case.client,
        case.gateway_id,
        package_id=_ALTERNATE_PACKAGE_ID,
        plugin_id=_ALTERNATE_PLUGIN_ID,
        expected_state="stopped",
    )
    snapshot = await _channel_snapshot(case.client, case.gateway_id)
    primary = next(
        item for item in cast(list[dict[str, object]], snapshot["providers"])
        if cast(dict[str, object], item["identity"])["provider_id"] == _PROVIDER_ID
    )
    assert primary["runtime_state"] == "ready"
