"""真实 Launcher 换代保留通道实例，并交接已接收 Turn 的一次回复。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import cast
from zipfile import ZipFile

import commentjson
import httpx
import psutil
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.support.channel_gateway import (
    ChannelGatewayCase,
    _channel_snapshot,
    _configuration_mutation,
    _emit_fixture_message,
    _model_interactions,
    _mutate_fixture_account,
    _plugin_control_identity,
    _prepare_workspace,
    _save_fixture_account,
    _set_channel_plugin_enabled,
    _wait_for_channel_plugin,
)
from tests.support.gateway_config import (
    prepare_test_home,
    write_source_launcher_manifest,
)
from tests.support.model_stream.config import model_stream_replay
from tests.support.plugin_package import install_plugin_async
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS, wait_for_gateway_json
from tests.support.processes.workspace import (
    close_backend_process,
    resolve_workspace_python_executable,
    start_backend_process,
    terminate_process,
)


async def _wait_json(
    client: httpx.AsyncClient,
    path: str,
    predicate: Callable[[dict], bool],
    *,
    timeout: float = 60,
) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = await client.get(path)
        response.raise_for_status()
        payload = response.json()
        if predicate(payload):
            return payload
        await asyncio.sleep(0.05)
    raise TimeoutError(f"换代状态未在期限内达成: path={path}, last={payload}")


@pytest.fixture
async def launcher_channel_case(
    request: pytest.FixtureRequest,
    prepared_channel_provider_package: Path,
) -> AsyncIterator[ChannelGatewayCase]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    gateway_url = f"http://127.0.0.1:{ports.port(20)}"
    workspace = _prepare_workspace(context, gateway_url)
    home = context.backyard_home_for_node(request.node.nodeid)
    prepare_test_home(home)
    credential = home / "state/gateway/credentials/local-token"
    credential.parent.mkdir(parents=True, exist_ok=True)
    credential.write_text(LOCAL_TOKEN_HEADERS["X-Local-Token"] + "\n", encoding="utf-8")
    credential.chmod(0o600)
    node, bun = shutil.which("node"), shutil.which("bun")
    if node is None or bun is None:
        raise RuntimeError("真实 Launcher 换代需要 Node 和 Bun")
    python = resolve_workspace_python_executable(context.project_root)
    # 此场景只安装被测通道包，不依赖开发实例的旧 manifest 或内置插件。
    manifest = write_source_launcher_manifest(
        context.runtime_root_for_node(request.node.nodeid) / "runtime-manifest.json",
        python_executable=python,
    )
    with model_stream_replay(
        context.artifacts_dir,
        runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="channel-gateway-generation-handoff",
    ) as replay:
        environment = {
            **os.environ,
            **replay.environment,
            "BACKYARD_HOME": str(home),
            "BACKYARD_PROJECT_ROOT": str(context.project_root),
            "BACKYARD_RUNTIME_MANIFEST": str(manifest),
            "BACKYARD_PYTHON_BIN": str(python),
            "BACKYARD_NODE_BIN": node,
            "BACKYARD_GATEWAY_PORT": str(ports.port(20)),
            "BACKYARD_DEFAULT_USER_WORKSPACE_ROOT": str(workspace),
            "BACKYARD_DEFAULT_BACKEND_URL": f"http://127.0.0.1:{ports.port(0)}",
            "WORKSPACE_ROOT": str(workspace),
            "CHANNEL_MODEL_REPLAY_KEY": "replay-only-not-a-credential",
            "BACKYARD_DEVELOPMENT_RESTART_RUNNER": bun,
            "BACKYARD_DEVELOPMENT_RESTART_SCRIPT": str(
                context.project_root / "scripts/launch/dev.mjs"
            ),
            "BACKYARD_DEVELOPMENT_RESTART_CWD": str(context.project_root),
        }
        backend = start_backend_process(
            workspace_root=str(workspace),
            port=ports.port(0),
            log_name="channel-handoff",
            asgi_app="tests.support.e2e_control.backend_app:app",
            env_overrides=environment,
            backyard_home=home,
            refresh_user_configuration=False,
            artifacts_dir=context.artifacts_dir / "backend",
        )
        try:
            with (context.artifacts_dir / "launcher.log").open(
                "w", encoding="utf-8"
            ) as log:
                launcher = await asyncio.to_thread(
                    subprocess.Popen,
                    [node, "packages/launcher/bin/bkyd.mjs", "start", "--no-open"],
                    cwd=context.project_root,
                    env=environment,
                    stdout=log,
                    stderr=log,
                    text=True,
                )
                try:
                    async with httpx.AsyncClient(
                        base_url=gateway_url,
                        headers=LOCAL_TOKEN_HEADERS,
                        timeout=90,
                        trust_env=False,
                    ) as client:
                        # Launcher 的公共监听先就绪；503 表示候选 Gateway 尚未完成启动。
                        await asyncio.to_thread(
                            wait_for_gateway_json,
                            gateway_url + "/api/gateway/health",
                            LOCAL_TOKEN_HEADERS["X-Local-Token"],
                            launcher,
                            lambda value: value.get("code") == 0,
                        )
                        health = (await client.get("/api/gateway/health")).json()[
                            "data"
                        ]
                        gateway_id = health["gateway_id"]
                        active = (await client.get("/api/gateway/workspaces")).json()[
                            "data"
                        ]["active_workspace"]
                        assert active["workspace_id"] == backend.workspace_id
                        client.headers.update(
                            {
                                "X-Backyard-Target-Gateway-Id": gateway_id,
                                "X-Backyard-Gateway-Id": gateway_id,
                                "X-Backyard-Workspace-Id": backend.workspace_id,
                            }
                        )
                        await install_plugin_async(
                            lambda path, payload: client.post(path, json=payload),
                            gateway_id=gateway_id,
                            path=str(prepared_channel_provider_package),
                        )
                        await _set_channel_plugin_enabled(
                            client, gateway_id, enabled=True
                        )
                        await _wait_for_channel_plugin(client, gateway_id)
                        plugin_port, plugin_token = _plugin_control_identity(home)
                        yield ChannelGatewayCase(
                            context=context,
                            backyard_home=home,
                            client=client,
                            gateway_id=gateway_id,
                            workspace_id=backend.workspace_id,
                            replay=replay,
                            model_interactions=_model_interactions(),
                            plugin_port=plugin_port,
                            plugin_token=plugin_token,
                            provider_id="fixture.mock",
                            expected_reply="CHANNEL_GATEWAY_REPLY_OK",
                        )
                finally:
                    terminate_process(launcher, timeout_seconds=30)
        finally:
            close_backend_process(backend)


@pytest.mark.asyncio
async def test_gateway_generation_handoff_keeps_connection_and_tool_send(
    launcher_channel_case: ChannelGatewayCase,
    prepared_channel_provider_package: Path,
) -> None:
    case = launcher_channel_case
    snapshot = await _channel_snapshot(case.client, case.gateway_id)
    snapshot, account = await _save_fixture_account(case, snapshot, "handoff-account")
    account_id = cast(str, account["account_id"])
    assert account["connect_enabled"] is True
    snapshot, paused = await _save_fixture_account(case, snapshot, "handoff-stopped")
    stopped_id = cast(str, paused["account_id"])
    await _mutate_fixture_account(case, snapshot, stopped_id, "stop")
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
            conversation_id="handoff-chat",
            source_message_id="discover",
            text="只发现聊天",
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            snapshot = await _channel_snapshot(case.client, case.gateway_id)
            if snapshot["chats"]:
                break
            await asyncio.sleep(0.05)
        chat = cast(list[dict], snapshot["chats"])[0]
        created = await case.client.post(
            "/api/v1/sessions", json={"title": "Channel handoff", "agent_id": "default"}
        )
        created.raise_for_status()
        selection = created.json()["data"]["initial_thread_selection"]
        session_id = selection["session_id"]
        thread_id = selection["thread_id"]
        assert selection["agent_id"] == "default"
        assert selection["model_plan_id"] == "default"
        (call_id, _final_call_id) = case.replay.control.plan_model_calls(
            session_id, thread_id, case.model_interactions
        )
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
        before = (await control.get("/test/channels/connections")).json()
        old_pid = (await case.client.get("/api/gateway/health")).json()["data"][
            "process_id"
        ]
        case.replay.control.arm(call_id, "model.response_ready")
        try:
            await _emit_fixture_message(
                control,
                provider_id=case.provider_id,
                account_id=account_id,
                conversation_id="handoff-chat",
                source_message_id="pending-across-generation",
                text="换代后仍只回复一次",
            )
            await asyncio.to_thread(
                case.replay.control.acknowledged, call_id, "model.response_ready"
            )
            source_path = "/api/gateway/config/sources/gateway_mutable_override"
            source = (await case.client.get(source_path)).json()["data"]
            document = commentjson.loads(source["jsonc"])
            interval = source["effective"]["runtime"]["gateway"]["process"][
                "health"
            ]["poll_interval_seconds"]
            document["settings"].setdefault("gateway", {}).setdefault(
                "runtime", {}
            ).setdefault("gateway", {}).setdefault("process", {}).setdefault(
                "health", {}
            )["poll_interval_seconds"] = float(interval) + 0.25
            changed = await case.client.put(
                source_path,
                json={
                    "gateway_id": case.gateway_id,
                    "source_key": "gateway_mutable_override",
                    "jsonc": json.dumps(document),
                    **{
                        f"base_{key}": source[key]
                        for key in ("file_digest", "layer_revision", "layer_digest")
                    },
                    "expected_active_revision": source["active_revision"],
                    "expected_active_digest": source["active_digest"],
                    "idempotency_key": "channel-handoff-restart",
                },
            )
            changed.raise_for_status()
            await _wait_json(
                case.client,
                "/api/gateway/config/reload-status",
                lambda value: value["data"]["state"] == "pending_restart",
            )
            restarted = await case.client.post(
                "/api/gateway/runtime/restart-development"
            )
            restarted.raise_for_status()
            health = await _wait_json(
                case.client,
                "/api/gateway/health",
                lambda value: value["data"]["process_id"] != old_pid,
            )
            await _wait_json(
                case.client,
                "/api/gateway/config/reload-status",
                lambda value: value["data"]["state"] == "active",
            )
            deadline = time.monotonic() + 10
            while psutil.pid_exists(old_pid) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert not psutil.pid_exists(old_pid), "必须等原 Gateway 排空退出后再核交接"
            snapshot = await _channel_snapshot(case.client, case.gateway_id)
            assert (
                next(
                    item
                    for item in cast(list[dict], snapshot["accounts"])
                    if item["account_id"] == account_id
                )["connection_state"]
                == "connected"
            )
            stopped = next(item for item in cast(list[dict], snapshot["accounts"]) if item["account_id"] == stopped_id)
            assert stopped["connect_enabled"] is False and stopped["connection_state"] != "connected"
            after = (await control.get("/test/channels/connections")).json()
            assert after["instance_id"] == before["instance_id"]
            assert (
                after["active"],
                after["starts"],
                after["stops"],
                after["event_stream_active"],
            ) == (1, 2, 1, 1)
        finally:
            case.replay.control.release(call_id, "model.response_ready")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            snapshot = await _channel_snapshot(case.client, case.gateway_id)
            delivery = next(
                (
                    item
                    for item in cast(list[dict], snapshot["deliveries"])
                    if item["source_message_id"] == "pending-across-generation" and item["status"] == "sent"
                ),
                None,
            )
            if delivery is not None and delivery["status"] == "sent":
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError(f"换代后的待回复 Turn 未投递: {snapshot}")
        receipts = (await control.get("/test/channels/sends")).json()["receipts"]
        assert len(receipts) == 1
        assert receipts[0]["text"] == case.expected_reply
        assert receipts[0]["source_message_id"] == "pending-across-generation"

        # 后续切版只授权主账号，先通过正式入口移除已验证停用的第二个测试账号。
        snapshot = await _mutate_fixture_account(case, snapshot, stopped_id, "delete")
        provider = next(item for item in cast(list[dict], snapshot["providers"])
                        if item["identity"]["provider_id"] == case.provider_id)
        candidate = await case.client.post("/api/gateway/channels/registration-flows", json={
            "target": {"gateway_id": case.gateway_id}, "action": "begin",
            "provider": provider["identity"], "registration_method": "credentials",
            "credentials": {"app_id": "old-candidate", "app_secret": "fixture-secret"},
        })
        candidate.raise_for_status()
        receipt = candidate.json()["data"]
        flow_id = receipt["flow_id"]
        assert any(flow["flow_id"] == flow_id and flow["status"] == "save_ready"
                   for flow in receipt["snapshot"]["flows"])

        replacement_path = case.context.artifacts_dir / "channel-provider-replacement.zip"
        with ZipFile(prepared_channel_provider_package) as source, ZipFile(replacement_path, "x") as target:
            for member in source.infolist():
                content = source.read(member)
                if member.filename == "plugin.jsonc":
                    manifest = json.loads(content)
                    manifest["version"] = "1.0.1"
                    content = json.dumps(manifest).encode()
                target.writestr(member, content)
        await install_plugin_async(lambda path, payload: case.client.post(path, json=payload),
            gateway_id=case.gateway_id, path=str(replacement_path))
        with pytest.raises(httpx.HTTPStatusError) as rejected:
            await _set_channel_plugin_enabled(case.client, case.gateway_id, package_version="1.0.1", enabled=True)
        assert rejected.value.response.status_code == 422
        assert "插件私有引用不属于当前目标、插件或参数位置" in rejected.value.response.json()["detail"]
        await _set_channel_plugin_enabled(case.client, case.gateway_id, package_version="1.0.1", enabled=True,
                                          reauthorize_account_id=account_id)
        await _wait_for_channel_plugin(case.client, case.gateway_id)
        snapshot = await _channel_snapshot(case.client, case.gateway_id)
        replacement = next(item for item in cast(list[dict], snapshot["providers"])
                           if item["identity"]["provider_id"] == case.provider_id)
        assert replacement["identity"]["package_version"] == "1.0.1"
        assert replacement["instance_id"] != provider["instance_id"]
        stale = next(flow for flow in cast(list[dict], snapshot["flows"]) if flow["flow_id"] == flow_id)
        assert stale["status"] == "failed" and stale["provider"] == provider["identity"]
        save = await case.client.post("/api/gateway/channels/registration-flows", json={
            "target": {"gateway_id": case.gateway_id}, "action": "save", "flow_id": flow_id,
            "config": _configuration_mutation(snapshot, "save-old-candidate"),
        })
        assert save.status_code == 409 and "已结清" in save.json()["detail"]
        assert all(item["platform_identity"] != "old-candidate" for item in
                   cast(list[dict], (await _channel_snapshot(case.client, case.gateway_id))["accounts"]))
        (case.context.artifacts_dir / "handoff-evidence.json").write_text(
            json.dumps(
                {
                    "old_gateway_pid": old_pid,
                    "new_gateway_pid": health["data"]["process_id"],
                    "connections_before": before,
                    "connections_after": after,
                    "delivery": delivery,
                    "receipts": receipts,
                    "replaced_registration": {"before": provider, "after": replacement, "old_flow": stale},
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
