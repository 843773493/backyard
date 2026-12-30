"""真实 Gateway 卸载通道插件时保留账号、绑定、秘密和 Workspace 历史。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path
from typing import cast
from zipfile import ZipFile

import commentjson
import httpx
import pytest

from tests.support.api_helpers import (
    patch_main_thread_selection,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.channel_gateway import (
    _PACKAGE_VERSION,
    ChannelGatewayCase,
    _channel_snapshot,
    _emit_fixture_message,
    _mutate_fixture_account,
    _save_fixture_account,
    _set_channel_plugin_enabled,
    _wait_for_channel_plugin,
)
from tests.support.channel_gateway import (
    HISTORICAL_CHANNEL_PACKAGE as _PACKAGE_ID,
)
from tests.support.channel_gateway import (
    HISTORICAL_CHANNEL_PLUGIN as _PLUGIN_ID,
)
from tests.support.plugin_package import install_plugin_async, plugin_uninstall_payload

_HISTORICAL_ACCOUNT_ID = "cha_historical_unbound"
_UNRELATED_PACKAGE = "proof.unrelated-settings"


def _private_input_ids(home: Path) -> tuple[str, ...]:
    vault = home / "state/gateway/credentials/secrets/vault.json"
    if not vault.exists():
        return ()
    return tuple(sorted(item["id"] for item in json.loads(vault.read_text())["items"] if item["purpose"] == "plugin"))


async def _remove_runtime_binding(case: ChannelGatewayCase) -> dict[str, object]:
    path = "/api/gateway/config/sources/gateway_mutable_override"
    response = await case.client.get(path)
    response.raise_for_status()
    document = response.json()["data"]
    source = commentjson.loads(document["jsonc"])
    plugins = source["settings"]["gateway"]["plugins"]
    entries = plugins["runtime"]["entries"]
    matching = [
        item
        for item in entries
        if (
            item.get("package_id"),
            item.get("package_version"),
            item.get("plugin_id"),
        )
        == (_PACKAGE_ID, _PACKAGE_VERSION, _PLUGIN_ID)
    ]
    assert len(matching) == 1, entries
    configuration_before = plugins["configuration"]
    configuration_before["values"][_UNRELATED_PACKAGE] = {"settings": {"channels": "stereo"}}
    # 模拟原配置已保存但从未连接、绑定或写入私有文件的账号。
    entry = configuration_before["values"][_PACKAGE_ID][_PLUGIN_ID]["channels"]["accounts"]["entries"]
    entry[_HISTORICAL_ACCOUNT_ID] = {
        "provider_id": case.provider_id,
        "platform_identity": "historical-unbound",
        "display_name": "Historical unbound",
        "registration_method": "credentials",
        "connect_enabled": False,
        "parameters": {},
        "credentials": {},
    }
    plugins["runtime"]["entries"] = [item for item in entries if item not in matching]

    response = await case.client.put(
        path,
        json={
            "gateway_id": case.gateway_id,
            "source_key": "gateway_mutable_override",
            "jsonc": json.dumps(source, ensure_ascii=False, indent=2),
            "base_file_digest": document["file_digest"],
            "base_layer_revision": document["layer_revision"],
            "base_layer_digest": document["layer_digest"],
            "expected_active_revision": document["active_revision"],
            "expected_active_digest": document["active_digest"],
            "idempotency_key": f"channel-removal-unbind-{time.monotonic_ns()}",
        },
    )
    response.raise_for_status()
    result = cast(dict[str, object], response.json()["data"])
    assert cast(dict[str, object], result["edit"])["state"] == "active", result

    retained = await case.client.get(path)
    retained.raise_for_status()
    retained_source = commentjson.loads(retained.json()["data"]["jsonc"])
    retained_plugins = retained_source["settings"]["gateway"]["plugins"]
    assert retained_plugins["configuration"] == configuration_before
    return result


async def _wait_for_runtime_binding_removal(
    case: ChannelGatewayCase,
) -> dict[str, object]:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        response = await case.client.post(
            "/api/gateway/service-plugins/status",
            json={"gateway_id": case.gateway_id},
        )
        response.raise_for_status()
        status = cast(dict[str, object], response.json()["data"])
        configured = cast(list[dict[str, object]], status["configured_bindings"])
        plugins = cast(list[dict[str, object]], status["plugins"])
        configured_match = any(
            (
                item.get("package_id"),
                item.get("package_version"),
                item.get("plugin_id"),
            )
            == (_PACKAGE_ID, _PACKAGE_VERSION, _PLUGIN_ID)
            for item in configured
        )
        runtime_match = any(
            (
                cast(dict[str, object], item["binding"]).get("package_id"),
                cast(dict[str, object], item["binding"]).get("package_version"),
                cast(dict[str, object], item["binding"]).get("plugin_id"),
            )
            == (_PACKAGE_ID, _PACKAGE_VERSION, _PLUGIN_ID)
            for item in plugins
        )
        if not configured_match and not runtime_match:
            return status
        await asyncio.sleep(0.05)
    raise TimeoutError("通道插件 runtime binding 未在 60 秒内移除")


async def _thread_history(
    case: ChannelGatewayCase,
    session_id: str,
    thread_id: str,
) -> dict[str, object]:
    response = await case.client.post(
        f"/api/v1/sessions/{session_id}/threads/{thread_id}/history",
        json={"direction": "tail", "turns": 10},
    )
    response.raise_for_status()
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    return cast(dict[str, object], response.json()["data"])


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_gateway_case", ["historical"], indirect=True)
async def test_channel_plugin_uninstall_preserves_owned_state_until_explicit_cleanup(
    channel_gateway_case: ChannelGatewayCase,
) -> None:
    case = channel_gateway_case
    unrelated = case.context.artifacts_dir / "unrelated-settings.zip"
    with ZipFile(unrelated, "x") as archive:
        archive.writestr("plugin.jsonc", json.dumps({
            "manifest_version": 1, "extension_contract_version": 1,
            "package_id": _UNRELATED_PACKAGE, "version": "1.0.0", "name": "Unrelated settings",
            "plugins": [{
                "id": "settings", "name": "Settings", "instance_scope": "gateway",
                "requires": [{"extension_point": "configuration", "version": 1}],
                "contributes": {"configuration": {
                    "type": "object", "properties": {"channels": {"type": "string"}},
                }},
            }],
        }))
    await install_plugin_async(lambda path, payload: case.client.post(path, json=payload),
        gateway_id=case.gateway_id, path=str(unrelated))
    private_inputs_before = _private_input_ids(case.backyard_home)
    snapshot = await _channel_snapshot(case.client, case.gateway_id)
    snapshot, account = await _save_fixture_account(
        case,
        snapshot,
        "removal-account",
        provider_id=case.provider_id,
    )
    account_id = cast(str, account["account_id"])
    private_inputs_saved = _private_input_ids(case.backyard_home)
    created_private_inputs = set(private_inputs_saved) - set(private_inputs_before)
    assert len(created_private_inputs) == 1

    snapshot = await _mutate_fixture_account(
        case,
        snapshot,
        account_id,
        "start",
    )
    started_account = next(
        item
        for item in cast(list[dict[str, object]], snapshot["accounts"])
        if item["account_id"] == account_id
    )
    assert started_account["connection_state"] == "connected"

    conversation_id = "removal-chat"
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{case.plugin_port}",
        headers={"X-Local-Token": case.plugin_token},
        timeout=30,
        trust_env=False,
    ) as control:
        await _emit_fixture_message(
            control,
            provider_id=case.provider_id,
            account_id=account_id,
            conversation_id=conversation_id,
            source_message_id="removal-discovery",
            text="只用于发现，绑定前不得执行",
        )
        deadline = time.monotonic() + 10
        chat: dict[str, object] | None = None
        while time.monotonic() < deadline:
            snapshot = await _channel_snapshot(case.client, case.gateway_id)
            chat = next(
                (
                    item
                    for item in cast(list[dict[str, object]], snapshot["chats"])
                    if cast(dict[str, object], item["identity"])["conversation_id"]
                    == conversation_id
                ),
                None,
            )
            if chat is not None:
                break
            await asyncio.sleep(0.05)
        if chat is None:
            raise AssertionError("通道测试插件没有完成卸载场景聊天发现")

    created = await case.client.post(
        "/api/v1/sessions",
        json={"title": "Channel removal history", "agent_id": "default"},
    )
    created.raise_for_status()
    session_id = cast(str, created.json()["data"]["session_id"])
    updated = await patch_main_thread_selection(case.client, session_id, model_plan_id="default")
    updated.raise_for_status()
    main = await case.client.get(f"/api/v1/sessions/{session_id}/main-thread")
    main.raise_for_status()
    thread_id = cast(str, main.json()["data"]["thread_id"])
    planned_call_ids = case.replay.control.plan_model_calls(
        session_id,
        thread_id,
        case.model_interactions[-1:],
    )
    assert len(planned_call_ids) == 1
    history_message = "保留这条 Workspace 历史，不受通道插件卸载影响"
    accepted = await case.client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id(
            {
                "message": {"content": history_message},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }
        ),
    )
    accepted.raise_for_status()
    job = await wait_for_job_done(case.client, accepted.json()["data"]["job_id"])
    assert job["status"] in {"completed", "succeeded"}
    history_before = await _thread_history(case, session_id, thread_id)
    history_text = json.dumps(history_before, ensure_ascii=False, sort_keys=True)
    assert history_message in history_text
    assert "WORKBENCH_FINAL_ONLY" in history_text

    bound = await case.client.post(
        "/api/gateway/channels/bindings",
        json={
            "target": {"gateway_id": case.gateway_id},
            "action": "bind",
            "chat": chat["identity"],
            "binding_target": {
                "gateway_id": case.gateway_id,
                "workspace_id": case.workspace_id,
                "session_id": session_id,
                "thread_id": thread_id,
            },
            "expected_revision": 0,
        },
    )
    bound.raise_for_status()
    snapshot = cast(dict[str, object], bound.json()["data"])
    binding = next(
        item
        for item in cast(list[dict[str, object]], snapshot["bindings"])
        if cast(dict[str, object], item["chat"])["account_id"] == account_id
    )
    assert binding["target"] == {
        "gateway_id": case.gateway_id,
        "workspace_id": case.workspace_id,
        "session_id": session_id,
        "thread_id": thread_id,
    }

    inventory = (await case.client.post("/api/gateway/service-plugins/inventory",
        json={"gateway_id": case.gateway_id})).raise_for_status().json()["data"]
    uninstall_payload = plugin_uninstall_payload(
        inventory, package_id=_PACKAGE_ID, package_version=_PACKAGE_VERSION,
    )
    running_rejection = await case.client.post(
        "/api/gateway/service-plugins/uninstall",
        json=uninstall_payload,
    )
    assert running_rejection.status_code == 409, running_rejection.text
    running_detail = cast(str, running_rejection.json()["detail"])
    assert f"runtime:{_PLUGIN_ID}:gateway" in running_detail
    assert f"configuration:{_PLUGIN_ID}" in running_detail

    await _set_channel_plugin_enabled(
        case.client,
        case.gateway_id,
        package_id=_PACKAGE_ID,
        plugin_id=_PLUGIN_ID,
        enabled=False,
    )
    await _wait_for_channel_plugin(
        case.client,
        case.gateway_id,
        package_id=_PACKAGE_ID,
        plugin_id=_PLUGIN_ID,
        expected_state="stopped",
    )
    stopped_rejection = await case.client.post(
        "/api/gateway/service-plugins/uninstall",
        json=plugin_uninstall_payload(inventory, package_id=_PACKAGE_ID, package_version=_PACKAGE_VERSION),
    )
    assert stopped_rejection.status_code == 409, stopped_rejection.text
    stopped_detail = cast(str, stopped_rejection.json()["detail"])
    assert f"runtime:{_PLUGIN_ID}:gateway" not in stopped_detail
    assert f"configuration:{_PLUGIN_ID}" in stopped_detail

    source_edit = await _remove_runtime_binding(case)
    runtime_status = await _wait_for_runtime_binding_removal(case)
    uninstall_payload = plugin_uninstall_payload(
        inventory, package_id=_PACKAGE_ID, package_version=_PACKAGE_VERSION,
    )
    uninstalled = await case.client.post(
        "/api/gateway/service-plugins/uninstall",
        json=uninstall_payload,
    )
    uninstalled.raise_for_status()
    uninstall_result = cast(dict[str, object], uninstalled.json()["data"])
    assert uninstall_result == {
        "gateway_id": case.gateway_id,
        "operation_id": uninstall_payload["operation_id"],
        "package_id": _PACKAGE_ID,
        "package_version": _PACKAGE_VERSION,
        "uninstalled": True,
    }

    snapshot = await _channel_snapshot(case.client, case.gateway_id)
    assert snapshot["providers"] == []
    retained_account = next(
        item
        for item in cast(list[dict[str, object]], snapshot["accounts"])
        if item["account_id"] == account_id
    )
    retained_provider = cast(dict[str, object], retained_account["provider"])
    assert retained_provider == {
        "package_id": _PACKAGE_ID,
        "package_version": "",
        "plugin_id": _PLUGIN_ID,
        "provider_id": case.provider_id,
    }
    assert retained_account["connection_state"] == "unavailable"
    failure = cast(dict[str, object], retained_account["failure"])
    assert failure["code"] == "provider_unavailable"
    assert failure["message"]
    historical = next(
        item for item in cast(list[dict[str, object]], snapshot["accounts"])
        if item["account_id"] == _HISTORICAL_ACCOUNT_ID
    )
    assert historical["connection_state"] == "unavailable"
    assert historical["credentials_configured"] is False
    with pytest.raises(httpx.HTTPStatusError) as unavailable:
        await _mutate_fixture_account(case, snapshot, _HISTORICAL_ACCOUNT_ID, "start")
    assert unavailable.value.response.status_code == 409
    snapshot = await _mutate_fixture_account(case, snapshot, _HISTORICAL_ACCOUNT_ID, "delete")
    assert all(item["account_id"] != _HISTORICAL_ACCOUNT_ID for item in cast(list[dict[str, object]], snapshot["accounts"]))
    retained_binding = next(
        item
        for item in cast(list[dict[str, object]], snapshot["bindings"])
        if cast(dict[str, object], item["chat"])["account_id"] == account_id
    )
    assert retained_binding == binding
    assert _private_input_ids(case.backyard_home) == private_inputs_saved
    history_after_uninstall = await _thread_history(case, session_id, thread_id)
    assert history_after_uninstall == history_before

    unbound = await case.client.post(
        "/api/gateway/channels/bindings",
        json={
            "target": {"gateway_id": case.gateway_id},
            "action": "unbind",
            "chat": retained_binding["chat"],
            "expected_revision": retained_binding["revision"],
        },
    )
    unbound.raise_for_status()
    snapshot = cast(dict[str, object], unbound.json()["data"])
    assert all(
        cast(dict[str, object], item["chat"])["account_id"] != account_id
        for item in cast(list[dict[str, object]], snapshot["bindings"])
    )
    assert any(
        item["account_id"] == account_id
        for item in cast(list[dict[str, object]], snapshot["accounts"])
    )
    assert _private_input_ids(case.backyard_home) == private_inputs_saved
    history_after_unbind = await _thread_history(case, session_id, thread_id)
    assert history_after_unbind == history_before

    snapshot = await _mutate_fixture_account(
        case,
        snapshot,
        account_id,
        "delete",
    )
    assert all(
        item["account_id"] != account_id
        for item in cast(list[dict[str, object]], snapshot["accounts"])
    )
    assert all(
        cast(dict[str, object], item["chat"])["account_id"] != account_id
        for item in cast(list[dict[str, object]], snapshot["bindings"])
    )
    assert _private_input_ids(case.backyard_home) == private_inputs_before
    history_after_delete = await _thread_history(case, session_id, thread_id)
    assert history_after_delete == history_before

    history_digest = hashlib.sha256(
        json.dumps(
            history_before,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    (case.context.artifacts_dir / "channel-removal-evidence.json").write_text(
        json.dumps(
            {
                "running_uninstall_rejection": running_rejection.json(),
                "stopped_uninstall_rejection": stopped_rejection.json(),
                "source_edit": source_edit,
                "runtime_status_after_binding_removal": runtime_status,
                "uninstall_result": uninstall_result,
                "retained_account_after_uninstall": retained_account,
                "retained_binding_after_uninstall": retained_binding,
                "private_inputs": {
                    "before_account": private_inputs_before,
                    "after_save": private_inputs_saved,
                    "after_explicit_delete": _private_input_ids(case.backyard_home),
                },
                "workspace_history": {
                    "session_id": session_id,
                    "thread_id": thread_id,
                    "sha256": history_digest,
                    "projection": history_before,
                },
                "final_counts": {
                    "accounts": len(cast(list[object], snapshot["accounts"])),
                    "bindings": len(cast(list[object], snapshot["bindings"])),
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
