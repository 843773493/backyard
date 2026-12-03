"""真实 Gateway／Workspace／通道插件共享装具。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import commentjson
import httpx
import pytest

from app.testing.model_stream import build_cassette, chat_completion_frames
from configs.installer import install_user_configuration
from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.plugin_package import install_plugin_async, native_plugin_target
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)

_PACKAGE_ID = "proof.channel-fixture"
_PACKAGE_VERSION = "1.0.0"
_PLUGIN_ID = "fixture"
_PROVIDER_ID = "fixture.mock"
_ALTERNATE_PACKAGE_ID = "proof.channel-fixture-alt"
_ALTERNATE_PLUGIN_ID = "echo"
_ALTERNATE_PROVIDER_ID = "echo.mock"
_EXPECTED_REPLY = "CHANNEL_GATEWAY_REPLY_OK"
_RAW_REPLY_TAIL = "CHANNEL_RAW_CONTENT_TAIL_7f0c4e"
_TEST_FILE = Path(__file__).resolve()


@dataclass(frozen=True, slots=True)
class ChannelGatewayCase:
    context: TestRunContext
    boxteam_home: Path
    client: httpx.AsyncClient
    gateway_id: str
    workspace_id: str
    replay: ModelStreamReplay
    model_interactions: list[dict[str, object]]
    plugin_port: int
    plugin_token: str = field(repr=False)
    provider_id: str
    expected_reply: str


def _run_bun(
    context: TestRunContext,
    arguments: list[str],
    *,
    cwd: Path,
    timeout_seconds: int,
) -> subprocess.CompletedProcess[str]:
    supervisor = context.project_root / "app/runtime" / (
        "windows_job.py" if os.name == "nt" else "posix_job.py"
    )
    command = [
        sys.executable,
        str(supervisor),
        "--memory-limit-kb",
        "4194304",
        "--timeout-seconds",
        str(timeout_seconds),
        "--",
        "bun",
        *arguments,
    ]
    result = subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout_seconds + 15,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"通道测试插件依赖准备失败: command={command!r}, "
            f"exit_code={result.returncode}\n{result.stdout}\n{result.stderr}"
        )
    return result


@pytest.fixture(scope="session")
def prepared_channel_provider_package() -> Path:
    context = TestRunContext.from_test_file(_TEST_FILE).prepare()
    supplied = os.getenv("BOXTEAM_TEST_PREPARED_CHANNEL_PROVIDER_DIR")
    output = Path(supplied).resolve(strict=True) if supplied else context.run_root / "artifacts/prepared-channel-providers"
    bun = shutil.which("bun")
    node = shutil.which("node")
    if bun is None or node is None:
        raise RuntimeError("通道测试插件打包需要 PATH 中可用的 bun 和 node")
    _run_bun(
        context,
        [
            "tests/fixtures/plugins/package-channel-provider.mjs",
            *(["--verify"] if supplied else []),
            "--out-dir", str(output),
            "--target-json", json.dumps(native_plugin_target("node")),
            "--bun", str(Path(bun).resolve()), "--node", str(Path(node).resolve()),
        ],
        cwd=context.project_root,
        timeout_seconds=420,
    )
    return output / "channel-provider.zip"


def _tool_interaction(name: str, arguments: dict[str, object], call_id: str) -> dict[str, object]:
    asset = build_cassette(asset_id="channel-tool-" + call_id, model="big-pickle",
        url="https://opencode.ai/zen/v1/chat/completions",
        frames=chat_completion_frames(response_id="chatcmpl-" + call_id, model="big-pickle",
            deltas=({"role": "assistant", "tool_calls": [{"index": 0, "id": call_id,
                "type": "function", "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}]},),
            finish_reason="tool_calls"))
    return cast(dict[str, object], asset.raw["interactions"][0])


def _send_interactions(text: str) -> list[dict[str, object]]:
    final = build_cassette(asset_id="channel-final-local-only", model="big-pickle",
        url="https://opencode.ai/zen/v1/chat/completions",
        frames=chat_completion_frames(response_id="chatcmpl-channel-final", model="big-pickle",
            deltas=({"role": "assistant", "content": "WORKBENCH_FINAL_ONLY"},), finish_reason="stop"))
    return [_tool_interaction("invoke_extension_tool", {"tool_name": "send_channel_message",
                "arguments": {"text": text}}, "call-channel-send"),
            cast(dict[str, object], final.raw["interactions"][0])]


def _model_interactions() -> list[dict[str, object]]:
    return _send_interactions(_EXPECTED_REPLY)


def _long_reply_text() -> str:
    text = (
        "```ts\n"
        + 'export const rawContentProof = "channel-gateway";\n' * 1500
        + f'export const tail = "{_RAW_REPLY_TAIL}";\n'
        + "```"
    )
    if len(text) <= 64 * 1024:
        raise AssertionError("长回复测试正文必须超过单 Item 展示预算")
    return text


def _long_model_interactions() -> list[dict[str, object]]:
    return _send_interactions(_long_reply_text())


def _prepare_workspace(context: TestRunContext, gateway_url: str) -> Path:
    workspace = prepare_default_test_workspace(
        workspace_root=context.workspace_root,
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace",
        shared_skill_root=context.project_root / "resources/skills",
    )
    configuration = install_test_workspace_config(
        workspace_root=workspace,
        config_path=context.project_root / "configs/tests/workspace/default.jsonc",
        schema_path=context.project_root / "configs/workspace_schema.jsonc",
    )
    source = commentjson.loads(configuration.read_text(encoding="utf-8"))
    settings = source["settings"]["workspace"]
    settings.setdefault("runtime", {}).setdefault("gateway", {})["connection"] = {
        "url": gateway_url,
        "timeout_seconds": 5,
    }
    for agent in settings["agents"].values():
        custom = agent.get("tools", {}).get("custom")
        if isinstance(custom, list):
            custom.append({"tool_id": "send_channel_message"})
    settings["llm"]["model_plans"]["default"]["fallbacks"] = []
    source["profiles"]["provider.primary"]["settings"]["model_options"]["api_key"] = (
        "${CHANNEL_MODEL_REPLAY_KEY}"
    )
    configuration.write_text(
        json.dumps(source, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return workspace


def _prepare_gateway_home(context: TestRunContext, node_id: str) -> Path:
    home = context.boxteam_home_for_node(node_id)
    install_user_configuration(
        config_root=home / "config",
        profile="default",
        project_root=context.project_root,
    )
    configuration = home / "config/gateway.jsonc"
    source = commentjson.loads(configuration.read_text(encoding="utf-8"))
    plugins = source.setdefault("settings", {}).setdefault("gateway", {}).setdefault(
        "plugins", {}
    )
    plugins["workspace_defaults"] = {"entries": []}
    configuration.write_text(
        json.dumps(source, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return home


async def _set_channel_plugin_enabled(
    client: httpx.AsyncClient,
    gateway_id: str,
    *,
    package_id: str = _PACKAGE_ID,
    plugin_id: str = _PLUGIN_ID,
    enabled: bool,
) -> None:
    path = "/api/gateway/config/sources/gateway_mutable_override"
    response = await client.get(path)
    response.raise_for_status()
    document = response.json()["data"]
    source = commentjson.loads(document["jsonc"])
    plugins = source.setdefault("settings", {}).setdefault("gateway", {}).setdefault(
        "plugins", {}
    )
    runtime = plugins.setdefault("runtime", {})
    entries = runtime.setdefault("entries", [])
    if not isinstance(entries, list):
        raise TypeError("Gateway 插件 runtime.entries 不是数组")
    candidate = {
        "package_id": package_id,
        "package_version": _PACKAGE_VERSION,
        "plugin_id": plugin_id,
        "enabled": enabled,
    }
    runtime["entries"] = [
        candidate if (
            item.get("package_id"), item.get("plugin_id")
        ) == (package_id, plugin_id) else item
        for item in entries
    ]
    if not any(
        (item.get("package_id"), item.get("plugin_id")) == (package_id, plugin_id)
        for item in entries
    ):
        runtime["entries"].append(candidate)
    response = await client.put(path, json={
        "gateway_id": gateway_id,
        "source_key": "gateway_mutable_override",
        "jsonc": json.dumps(source, ensure_ascii=False, indent=2),
        "base_file_digest": document["file_digest"],
        "base_layer_revision": document["layer_revision"],
        "base_layer_digest": document["layer_digest"],
        "expected_active_revision": document["active_revision"],
        "expected_active_digest": document["active_digest"],
        "idempotency_key": (
            f"channel-fixture-{package_id}-{plugin_id}-"
            f"{'enable' if enabled else 'disable'}-{time.monotonic_ns()}"
        ),
    })
    if response.is_error:
        raise AssertionError(f"通道测试插件配置失败: {response.status_code} {response.text}")
    result = response.json()["data"]
    if result["edit"]["state"] != "active":
        raise AssertionError(f"通道测试插件启用未直接提交: {result}")


async def _wait_for_channel_plugin(
    client: httpx.AsyncClient,
    gateway_id: str,
    *,
    package_id: str = _PACKAGE_ID,
    plugin_id: str = _PLUGIN_ID,
    expected_state: str = "ready",
) -> dict[str, object]:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        response = await client.post(
            "/api/gateway/service-plugins/status",
            json={"gateway_id": gateway_id},
        )
        response.raise_for_status()
        plugins = response.json()["data"]["plugins"]
        current = next((item for item in plugins if item["binding"].get("package_id") == package_id
            and item["binding"].get("plugin_id") == plugin_id), None)
        if current is not None and current["state"] == expected_state:
            return cast(dict[str, object], current)
        if expected_state == "ready" and current is not None and current["state"] == "failed":
            raise AssertionError(f"通道测试插件启动失败: {current}")
        await asyncio.sleep(0.05)
    raise TimeoutError("通道测试插件未在 60 秒内 ready")


def _plugin_control_identity(
    home: Path,
    *,
    package_id: str = _PACKAGE_ID,
    plugin_id: str = _PLUGIN_ID,
) -> tuple[int, str]:
    records = []
    for path in (home / "state/gateway/service-plugins").glob("*.json"):
        value = json.loads(path.read_text(encoding="utf-8"))
        binding = value.get("binding", {})
        if (binding.get("package_id"), binding.get("plugin_id")) == (
            package_id,
            plugin_id,
        ):
            records.append(value)
    if len(records) != 1:
        raise RuntimeError(f"通道测试插件缺少唯一运行记录: count={len(records)}")
    address = urlsplit(records[0]["base_url"])
    token = records[0].get("token")
    if address.scheme != "http" or address.hostname != "127.0.0.1" or address.port is None:
        raise ValueError("通道测试插件运行记录不是精确 loopback HTTP 地址")
    if not isinstance(token, str) or not token:
        raise ValueError("通道测试插件运行记录缺少控制 token")
    return address.port, token


@pytest.fixture
async def channel_gateway_case(
    request: pytest.FixtureRequest,
    prepared_channel_provider_package: Path,
) -> AsyncIterator[ChannelGatewayCase]:
    test_file = Path(request.node.path).resolve()
    context = TestRunContext.from_test_file(test_file).prepare()
    ports = integration_ports_for_file(test_file)
    backend_port, gateway_port = ports.port(0), ports.port(20)
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    workspace = _prepare_workspace(context, gateway_url)
    home = _prepare_gateway_home(context, request.node.nodeid)
    runtime_root = context.runtime_root_for_node(request.node.nodeid)
    with model_stream_replay(
        context.artifacts_dir,
        runtime_root=runtime_root,
        business_assertion="gateway-channel-plugin-round-trip",
    ) as replay:
        gateway = start_gateway_process(
            workspace_root=workspace,
            default_backend_url=None,
            port=gateway_port,
            boxteam_home=home,
            artifacts_dir=context.artifacts_dir / "gateway",
            asgi_app="tests.support.e2e_control.gateway_app:app",
            extra_env={
                **replay.environment,
                "BOXTEAM_DEFAULT_BACKEND_PORT": str(backend_port),
                "CHANNEL_MODEL_REPLAY_KEY": "replay-only-not-a-credential",
            },
        )
        try:
            async with httpx.AsyncClient(
                base_url=gateway_url,
                headers=LOCAL_TOKEN_HEADERS,
                timeout=90,
                trust_env=False,
            ) as client:
                health = await client.get("/api/gateway/health")
                health.raise_for_status()
                gateway_id = health.json()["data"]["gateway_id"]
                workspaces = await client.get("/api/gateway/workspaces")
                workspaces.raise_for_status()
                active = workspaces.json()["data"]["active_workspace"]
                if active is None or active["gateway_id"] != gateway_id:
                    raise RuntimeError(f"通道装具缺少本 Gateway 的 active Workspace: {active}")
                workspace_id = active["workspace_id"]
                client.headers.update({
                    "X-BoxTeam-Target-Gateway-Id": gateway_id,
                    "X-BoxTeam-Gateway-Id": gateway_id,
                    "X-BoxTeam-Workspace-Id": workspace_id,
                })
                await install_plugin_async(
                    lambda path, payload: client.post(path, json=payload),
                    gateway_id=gateway_id,
                    path=str(prepared_channel_provider_package),
                )
                await _set_channel_plugin_enabled(client, gateway_id, enabled=True)
                await _wait_for_channel_plugin(client, gateway_id)
                plugin_port, plugin_token = _plugin_control_identity(home)

                snapshot = await client.post(
                    "/api/gateway/channels/snapshot",
                    json={"target": {"gateway_id": gateway_id}},
                )
                snapshot.raise_for_status()
                channel_state = snapshot.json()["data"]
                providers = channel_state["providers"]
                if len(providers) != 1 or providers[0]["identity"]["provider_id"] != _PROVIDER_ID:
                    raise AssertionError(f"通道测试 provider 发布不完整: {providers}")
                if channel_state["accounts"] or channel_state["bindings"]:
                    raise AssertionError("共享通道装具不得预建账号或绑定")

                yield ChannelGatewayCase(
                    context=context,
                    boxteam_home=home,
                    client=client,
                    gateway_id=gateway_id,
                    workspace_id=workspace_id,
                    replay=replay,
                    model_interactions=_model_interactions(),
                    plugin_port=plugin_port,
                    plugin_token=plugin_token,
                    provider_id=_PROVIDER_ID,
                    expected_reply=_EXPECTED_REPLY,
                )
        finally:
            close_gateway_process(gateway)


async def _channel_snapshot(
    client: httpx.AsyncClient,
    gateway_id: str,
) -> dict[str, object]:
    response = await client.post(
        "/api/gateway/channels/snapshot",
        json={"target": {"gateway_id": gateway_id}},
    )
    response.raise_for_status()
    return cast(dict[str, object], response.json()["data"])


def _configuration_mutation(
    snapshot: dict[str, object],
    operation_id: str,
) -> dict[str, str]:
    writable = cast(list[str], snapshot["writable_source_keys"])
    if "gateway_mutable_override" not in writable:
        raise AssertionError(f"通道装具缺少可写 Gateway 来源: {writable}")
    return {
        "source_key": "gateway_mutable_override",
        "expected_configuration_revision": cast(str, snapshot["configuration_revision"]),
        "operation_id": operation_id,
    }


async def _save_fixture_account(
    case: ChannelGatewayCase,
    snapshot: dict[str, object],
    platform_identity: str,
    *,
    provider_id: str = _PROVIDER_ID,
    expected_account_id: str | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    provider = next(
        item for item in cast(list[dict[str, object]], snapshot["providers"])
        if cast(dict[str, object], item["identity"])["provider_id"] == provider_id
    )
    response = await case.client.post(
        "/api/gateway/channels/registration-flows",
        json={
            "target": {"gateway_id": case.gateway_id},
            "action": "begin",
            "provider": provider["identity"],
            "registration_method": "credentials",
            "credentials": {
                "app_id": platform_identity,
                "app_secret": "fixture-secret",
            },
            **({"account_id": expected_account_id} if expected_account_id is not None else {}),
        },
    )
    response.raise_for_status()
    snapshot = cast(dict[str, object], response.json()["data"])
    flow = next(
        item for item in cast(list[dict[str, object]], snapshot["flows"])
        if cast(dict[str, object], item.get("candidate") or {}).get("platform_identity")
        == platform_identity
        and item["status"] == "save_ready"
    )
    if flow["status"] != "save_ready":
        raise AssertionError(f"测试通道注册没有取得保存资格: {flow}")
    response = await case.client.post(
        "/api/gateway/channels/registration-flows",
        json={
            "target": {"gateway_id": case.gateway_id},
            "action": "save",
            "flow_id": flow["flow_id"],
            "config": _configuration_mutation(
                snapshot,
                f"save-{platform_identity}-{time.monotonic_ns()}",
            ),
        },
    )
    response.raise_for_status()
    snapshot = cast(dict[str, object], response.json()["data"])
    account = next(
        item for item in cast(list[dict[str, object]], snapshot["accounts"])
        if item["platform_identity"] == platform_identity
        and cast(dict[str, object], item["provider"])["provider_id"] == provider_id
    )
    return snapshot, account


async def _emit_fixture_message(
    control: httpx.AsyncClient,
    *,
    provider_id: str,
    account_id: str,
    conversation_id: str,
    source_message_id: str,
    text: str,
) -> None:
    occurred_at = "2026-11-26T00:00:00Z"
    response = await control.post("/test/channels/inbound", json={
        "provider_id": provider_id,
        "event": {
            "event_id": f"event-{time.monotonic_ns()}",
            "occurred_at": occurred_at,
            "kind": "message",
            "account_id": account_id,
            "message": {
                "source_message_id": source_message_id,
                "platform_event_type": "fixture.direct",
                "occurred_at": occurred_at,
                "conversation": {
                    "conversation_kind": "direct",
                    "conversation_id": conversation_id,
                    "display_name": f"Fixture {conversation_id}",
                },
                "sender": {
                    "sender_id": "fixture-user",
                    "display_name": "Fixture user",
                    "is_self": False,
                    "is_bot": False,
                },
                "text": text,
                "trigger_kind": "direct_text",
                "mention_verified": False,
                "historical": False,
            },
        },
    })
    response.raise_for_status()


def _backend_log_contains(home: Path, fragment: str) -> bool:
    return any(
        fragment in path.read_text(encoding="utf-8", errors="replace")
        for path in (home / "state/logs/backend").glob("local-backend-*.log")
    )


async def _mutate_fixture_account(
    case: ChannelGatewayCase,
    snapshot: dict[str, object],
    account_id: str,
    action: str,
) -> dict[str, object]:
    account = next(
        item for item in cast(list[dict[str, object]], snapshot["accounts"])
        if item["account_id"] == account_id
    )
    response = await case.client.post(
        "/api/gateway/channels/accounts",
        json={
            "target": {"gateway_id": case.gateway_id},
            "action": action,
            "account_id": account_id,
            "expected_account_revision": account["revision"],
            "config": _configuration_mutation(
                snapshot,
                f"{action}-{account_id}-{time.monotonic_ns()}",
            ),
        },
    )
    response.raise_for_status()
    return cast(dict[str, object], response.json()["data"])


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
        case.boxteam_home,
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
        updated = await case.client.patch(
            f"/api/v1/sessions/{session['session_id']}",
            json={"model": {"provider_id": "primary", "model_id": "default"}},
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

        bound = await case.client.post(
            "/api/gateway/channels/bindings",
            json={
                "target": {"gateway_id": case.gateway_id},
                "action": "bind",
                "chat": alternate_chat["identity"],
                "binding_target": {
                    "gateway_id": case.gateway_id,
                    "workspace_id": case.workspace_id,
                    "session_id": session["session_id"],
                    "thread_id": thread["thread_id"],
                },
                "expected_revision": 0,
            },
        )
        bound.raise_for_status()
        snapshot = cast(dict[str, object], bound.json()["data"])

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

        assert not _backend_log_contains(case.boxteam_home, "/items/inspect")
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


__all__ = ["ChannelGatewayCase", "channel_gateway_case"]
