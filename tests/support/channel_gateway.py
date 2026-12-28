"""真实 Gateway／Workspace 通道插件、模型回放与受控事件。"""


from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import commentjson
import httpx
import pytest
from backyard_process_runtime import bounded_command_args

from app.testing.model_stream import build_cassette, chat_completion_frames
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
HISTORICAL_CHANNEL_PACKAGE = "backyard.gateway-channels"
HISTORICAL_CHANNEL_PLUGIN = "channels"
HISTORICAL_CHANNEL_PROVIDER = "channels.qq"
_ALTERNATE_PACKAGE_ID = "proof.channel-fixture-alt"
_ALTERNATE_PLUGIN_ID = "echo"
_ALTERNATE_PROVIDER_ID = "echo.mock"
_EXPECTED_REPLY = "CHANNEL_GATEWAY_REPLY_OK"
_RAW_REPLY_TAIL = "CHANNEL_RAW_CONTENT_TAIL_7f0c4e"


@dataclass(frozen=True, slots=True)
class ChannelGatewayCase:
    context: TestRunContext
    backyard_home: Path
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
    command = [
        *bounded_command_args(context.project_root),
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


def prepare_channel_provider_package(context: TestRunContext) -> Path:
    supplied = os.getenv("BACKYARD_TEST_PREPARED_CHANNEL_PROVIDER_DIR")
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
    asset = build_cassette(asset_id="channel-tool-" + call_id, model="fixture-chat",
        url="https://provider.invalid/v1/chat/completions",
        frames=chat_completion_frames(response_id="chatcmpl-" + call_id, model="fixture-chat",
            deltas=({"role": "assistant", "tool_calls": [{"index": 0, "id": call_id,
                "type": "function", "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}]},),
            finish_reason="tool_calls"))
    return cast(dict[str, object], asset.raw["interactions"][0])


def _send_interactions(text: str) -> list[dict[str, object]]:
    final = build_cassette(asset_id="channel-final-local-only", model="fixture-chat",
        url="https://provider.invalid/v1/chat/completions",
        frames=chat_completion_frames(response_id="chatcmpl-channel-final", model="fixture-chat",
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


async def _set_channel_plugin_enabled(
    client: httpx.AsyncClient,
    gateway_id: str,
    *,
    package_id: str = _PACKAGE_ID,
    plugin_id: str = _PLUGIN_ID,
    package_version: str = _PACKAGE_VERSION,
    enabled: bool,
    reauthorize_account_id: str | None = None,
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
        "package_version": package_version,
        "plugin_id": plugin_id,
        "enabled": enabled,
    }
    if reauthorize_account_id is not None:
        # 测试账号显式向新包版本授权，绑定和新引用在同一次来源 CAS 中提交。
        values = plugins["configuration"]["values"][package_id][plugin_id]
        credentials = values["channels"]["accounts"]["entries"][reauthorize_account_id]["credentials"]
        account = reauthorize_account_id.replace("~", "~0").replace("/", "~1")
        issued = await client.post("/api/gateway/service-plugins/private-inputs", json={
            "gateway_id": gateway_id, "package_id": package_id, "plugin_id": plugin_id,
            "package_version": package_version, "source_key": "gateway_mutable_override",
            "parameter_pointer": f"/channels/accounts/entries/{account}/credentials/app_secret",
            "value": "fixture-renewed-secret",
        })
        issued.raise_for_status()
        reference = issued.json()["data"]
        assert reference["package_version"] == package_version
        assert reference["version"] != credentials["app_secret"]["version"]
        assert "fixture-renewed-secret" not in issued.text
        credentials["app_secret"] = reference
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
    response.raise_for_status()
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


async def _wait_workspace_status(
    case: ChannelGatewayCase,
    workspace_id: str,
    expected: str,
    *,
    timeout_seconds: float = 60,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = await case.client.get("/api/gateway/workspaces")
        response.raise_for_status()
        items = cast(list[dict[str, object]], response.json()["data"]["items"])
        workspace = next(item for item in items if item["workspace_id"] == workspace_id)
        if workspace["status"] == expected:
            return
        await asyncio.sleep(0.05)
    raise TimeoutError(f"Workspace 未在期限内进入 {expected}")


@pytest.fixture
async def channel_gateway_case(
    request: pytest.FixtureRequest,
    prepared_channel_provider_package: Path,
) -> AsyncIterator[ChannelGatewayCase]:
    historical = getattr(request, "param", None) == "historical"
    package_id, plugin_id, provider_id = (
        (HISTORICAL_CHANNEL_PACKAGE, HISTORICAL_CHANNEL_PLUGIN, HISTORICAL_CHANNEL_PROVIDER)
        if historical else (_PACKAGE_ID, _PLUGIN_ID, _PROVIDER_ID)
    )
    package_path = (prepared_channel_provider_package.with_name("channel-provider-historical.zip")
                    if historical else prepared_channel_provider_package)
    test_file = Path(request.node.path).resolve()
    context = TestRunContext.from_test_file(test_file).prepare()
    ports = integration_ports_for_file(test_file)
    backend_port, gateway_port = ports.port(0), ports.port(20)
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    workspace = _prepare_workspace(context, gateway_url)
    home = context.backyard_home_for_node(request.node.nodeid)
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
            backyard_home=home,
            artifacts_dir=context.artifacts_dir / "gateway",
            asgi_app="tests.support.e2e_control.gateway_app:app",
            extra_env={
                **replay.environment,
                "BACKYARD_DEFAULT_BACKEND_PORT": str(backend_port),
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
                    "X-Backyard-Target-Gateway-Id": gateway_id,
                    "X-Backyard-Gateway-Id": gateway_id,
                    "X-Backyard-Workspace-Id": workspace_id,
                })
                await install_plugin_async(
                    lambda path, payload: client.post(path, json=payload),
                    gateway_id=gateway_id,
                    path=str(package_path),
                )
                await _set_channel_plugin_enabled(client, gateway_id, package_id=package_id, plugin_id=plugin_id, enabled=True)
                await _wait_for_channel_plugin(client, gateway_id, package_id=package_id, plugin_id=plugin_id)
                plugin_port, plugin_token = _plugin_control_identity(home, package_id=package_id, plugin_id=plugin_id)

                snapshot = await client.post(
                    "/api/gateway/channels/snapshot",
                    json={"target": {"gateway_id": gateway_id}},
                )
                snapshot.raise_for_status()
                channel_state = snapshot.json()["data"]
                providers = channel_state["providers"]
                if len(providers) != 1 or providers[0]["identity"]["provider_id"] != provider_id:
                    raise AssertionError(f"通道测试 provider 发布不完整: {providers}")
                if channel_state["accounts"] or channel_state["bindings"]:
                    raise AssertionError("共享通道装具不得预建账号或绑定")

                case = ChannelGatewayCase(
                    context=context,
                    backyard_home=home,
                    client=client,
                    gateway_id=gateway_id,
                    workspace_id=workspace_id,
                    replay=replay,
                    model_interactions=_model_interactions(),
                    plugin_port=plugin_port,
                    plugin_token=plugin_token,
                    provider_id=provider_id,
                    expected_reply=_EXPECTED_REPLY,
                )
                await _wait_workspace_status(case, workspace_id, "ready")
                yield case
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
    receipt = response.json()["data"]
    snapshot = cast(dict[str, object], receipt["snapshot"])
    flow = next(item for item in cast(list[dict[str, object]], snapshot["flows"])
                if item["flow_id"] == receipt["flow_id"])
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
    receipt = response.json()["data"]
    assert receipt["flow_id"] == flow["flow_id"]
    snapshot = cast(dict[str, object], receipt["snapshot"])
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
