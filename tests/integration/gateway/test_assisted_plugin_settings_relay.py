"""无窗口 Thread 通过设置工具管理另一 Gateway 的插件。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
)
from app.agents.tools.settings import SettingsSession
from app.core.execution_admission_context import execution_admission_scope
from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.config.assisted_settings_receipts import (
    SettingsOperation,
    recover_settings_receipt,
)
from app.services.infrastructure.gateway_client_common import (
    GatewayRequests,
    GatewayTransportConnection,
)
from app.services.infrastructure.gateway_plugin_management import (
    GatewayPluginManagementClient,
    PluginOperationUnknown,
)
from tests.support.plugin_package import install_plugin, native_plugin_target
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    TEST_LOCAL_CONTROL_TOKEN,
)
from tests.support.service_plugin_probe import PYTHON_PLUGIN
from tests.support.target_gateway_network import TargetGatewayNetwork
from tests.support.workspace_plugin_probe import _package

PACKAGE_ID = "agent.settings.probe"
PACKAGE_VERSION = "1.0.0"
PLUGIN_ID = "settings"
IDENTITY = f"{PACKAGE_ID}/{PACKAGE_VERSION}/{PLUGIN_ID}"
SESSION_ID = "ses_019bca51019973818b63e9d44c0e94f5"
THREAD_ID = "thr_00000000400070008000000000000002"


class _Resolver:
    def __init__(self, permissions: set[str]) -> None:
        self.permissions = permissions

    def allows_custom_tool(self, name: str, *, enabled: set[str], selection: object) -> bool:
        return name in self.permissions


class _SettingsService:
    def __init__(self, requests: GatewayRequests) -> None:
        self.gateway_requests = requests
        self.gateway_plugin_management_client = GatewayPluginManagementClient(requests)
        self.permissions = {"search_settings", "read_settings", "preview_settings", "apply_settings"}

    @contextmanager
    def use_snapshot(self, _snapshot: object):
        yield

    def get_active_snapshot(self) -> object:
        return object()

    def get_tool_policy_resolver(self, _agent_id: str) -> _Resolver:
        return _Resolver(self.permissions)

    def resolve_agent_tool_policy(self, _agent_id: str) -> SimpleNamespace:
        return SimpleNamespace(enabled_extension_names=set())

    def get_source_document(self, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(edit=None)


def _write_plugin_archive(path: Path, *, executable: bool = False) -> None:
    manifest = {
        "manifest_version": 1,
        "package_id": PACKAGE_ID,
        "version": PACKAGE_VERSION,
        "name": "Agent settings relay probe",
        "extension_contract_version": 1,
        "plugins": [{
            "id": PLUGIN_ID,
            "name": "Settings relay probe",
            "instance_scope": "gateway",
            "requires": [{"extension_point": "configuration", "version": 1}],
            "contributes": {"configuration": {
                "type": "object", "additionalProperties": False,
                "properties": {"marker": {"type": "string", "x-backyard-agent": "read-write"}},
            }},
        }],
    }
    with zipfile.ZipFile(path, "w") as archive:
        if executable:
            manifest["target"] = native_plugin_target("python")
            plugin, = manifest["plugins"]
            plugin.update(runtime="python", entrypoint=["entry.py"], management_protocol_version=1)
            plugin["requires"].append({"extension_point": "services", "version": 1})
            plugin["contributes"]["services"] = [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]
            archive.writestr("entry.py", PYTHON_PLUGIN)
            archive.writestr("local_module.py", "VALUE = 1\n")
        archive.writestr("plugin.jsonc", json.dumps(manifest))


def test_unwindowed_thread_settings_tool_targets_remote_gateway_and_honors_revocation(
    target_gateway_network: TargetGatewayNetwork,
) -> None:
    network = target_gateway_network
    client_a, client_b = network.clients
    gateway_a, gateway_b = network.gateway_ids
    topology = json.loads((network.context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
    remote = client_a.post("/api/gateway/remote-gateways", json={
        "name": "Agent 设置目标 B", "host": "127.0.0.1", "port": 22,
        "username": "agent-settings-relay", "private_key_path": topology["private_key"],
        "remote_gateway_port": topology["ports"][3],
    }).raise_for_status().json()["data"]
    peer, = [entry for entry in remote["items"] if entry["gateway_id"] == gateway_b]
    connection_id = peer["remote_gateways"][0]["gateway_connection_id"]
    archive_path = network.context.artifacts_dir / "agent-settings-plugin.zip"
    _write_plugin_archive(archive_path)
    def install_request(path: str, body: dict[str, object]) -> httpx.Response:
        response = client_b.post(path, json=body)
        assert response.is_success, response.text
        return response

    installed = install_plugin(install_request, gateway_id=gateway_b, path=str(archive_path))
    assert installed.status == "succeeded", installed

    # 两端故意使用相同工作区 UUID 和同名同版可执行包，验证按来源和连接隔离。
    workspace_package = _package(network.context.artifacts_dir / "workspace-agent.zip", package_id="agent.workspace.probe")
    for client, gateway in zip(network.clients, network.gateway_ids, strict=True):
        result = install_plugin(lambda path, body, client=client: client.post(path, json=body).raise_for_status(),
                                gateway_id=gateway, path=str(workspace_package))
        assert result.status == "succeeded", result
    async_client = httpx.AsyncClient(base_url=client_a.base_url, headers=LOCAL_TOKEN_HEADERS,
                                     timeout=30, trust_env=False)
    requests = GatewayRequests(
        GatewayTransportConnection(gateway_url=str(client_a.base_url), timeout_seconds=30),
        async_client, lambda: TEST_LOCAL_CONTROL_TOKEN,
    )
    service = _SettingsService(requests)
    session = SettingsSession(service, "default", SimpleNamespace(snapshot=lambda _agent: object()))
    context = SimpleNamespace(invocation_context=ToolInvocationContext(
        thread_binding=ThreadRuntimeBinding(SESSION_ID, THREAD_ID)))
    target = {"gateway_id": gateway_b, "gateway_connection_id": connection_id, "scope": "gateway"}
    action = {"action": "enable", "identity": IDENTITY, **target}
    admission = ExecutionAdmission(SESSION_ID, THREAD_ID, "execution", "job", "admission",
                                   "turn", "turn")
    owner = MutationIntentOwner(SESSION_ID, THREAD_ID)
    evidence: list[dict[str, object]] = []

    async def invoke() -> None:
        gateway_token = set_current_gateway_id(gateway_a)
        request_token = set_current_request_id("assisted-plugin-settings-relay")
        try:
            with session_thread_owner_scope(owner, langgraph_thread_id=THREAD_ID), \
                execution_admission_scope(admission, langgraph_thread_id=THREAD_ID):
                found = await session.run("search_settings", {"domain": "plugin", "query": IDENTITY,
                    "target": target, "offset": 0, "limit": 10}, context)
                rows = [item for item in found["items"] if item["id"] == IDENTITY]
                assert len(rows) == 1 and found["gateway_id"] == gateway_b
                before_a = client_a.post("/api/gateway/service-plugins/inventory", json={"gateway_id": gateway_a})\
                    .raise_for_status().json()["data"]
                before_b = client_b.post("/api/gateway/service-plugins/inventory", json={"gateway_id": gateway_b})\
                    .raise_for_status().json()["data"]
                packages_a = [package for package in before_a["packages"] if package["manifest"]["package_id"] == PACKAGE_ID]
                packages_b = [package for package in before_b["packages"] if package["manifest"]["package_id"] == PACKAGE_ID]
                assert not packages_a and len(packages_b) == 1

                preview = await session.run("preview_settings", {"plugin_action": action}, context)
                evidence.append({"phase": "preview", **preview})
                source_path = "/api/gateway/config/sources/" + preview["source_key"]
                current = client_b.get(source_path).raise_for_status().json()["data"]
                assert current["active_revision"] == preview["active_revision"]

                service.permissions.remove("apply_settings")
                with pytest.raises(Exception, match="无权执行该设置工具"):
                    await session.run("apply_settings", {"preview_id": preview["preview_id"]}, context)
                unchanged = client_b.get(source_path).raise_for_status().json()["data"]
                assert unchanged["active_revision"] == current["active_revision"]
                assert client_b.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_b})\
                    .raise_for_status().json()["data"]["configured_bindings"] == []

                service.permissions.add("apply_settings")
                applied = await session.run("apply_settings", {"preview_id": preview["preview_id"]}, context)
                evidence.append({"phase": "apply", **applied})
                assert applied["state"] in {"active", "pending_restart"}, applied
                recovered = await recover_settings_receipt(service, SettingsOperation(
                    **target, source_key=preview["source_key"], identity=IDENTITY,
                    action="source", operation_id=applied["operation_id"],
                ).model_dump_json(), None)
                assert recovered["state"] == applied["state"] and recovered["gateway_id"] == gateway_b, recovered
                evidence.append({"phase": "recover-gateway", **recovered})
                status_b = client_b.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_b})\
                    .raise_for_status().json()["data"]
                status_a = client_a.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_a})\
                    .raise_for_status().json()["data"]
                binding_b = [binding for binding in status_b["configured_bindings"]
                             if (binding["package_id"], binding["package_version"], binding["plugin_id"])
                             == (PACKAGE_ID, PACKAGE_VERSION, PLUGIN_ID)]
                binding_a = [binding for binding in status_a["configured_bindings"]
                             if (binding["package_id"], binding["package_version"], binding["plugin_id"])
                             == (PACKAGE_ID, PACKAGE_VERSION, PLUGIN_ID)]
                assert len(binding_b) == 1 and not binding_a
                assert binding_b[0]["workspace_id"] is None
                assert applied["effective_binding"]["enabled"]
                disable = await session.run("preview_settings", {"plugin_action": {**action, "action": "disable"}}, context)
                stopped = await session.run("apply_settings", {"preview_id": disable["preview_id"]}, context)
                assert not stopped["effective_binding"]["enabled"]
                evidence.append({"phase": "disable", **stopped})
                workspace_target = {**target, "scope": "workspace", "workspace_id": network.workspace_id}
                selection = {"identity": "agent.workspace.probe/1.0.0/probe", **workspace_target}
                async def read_binding():
                    result = await session.run("read_settings", {"domain": "plugin", "identity": selection["identity"],
                        "target": workspace_target, "start": None, "end": None}, context)
                    item, = result["items"]
                    return item

                unbound = await read_binding()
                assert not unbound["bindings"] and "enable" in unbound["actions"]
                service.permissions.remove("apply_settings")
                assert (await read_binding())["actions"] == []
                service.permissions.add("apply_settings")
                for op in ("enable", "disable"):
                    preview = await session.run("preview_settings", {"plugin_action": {"action": op, **selection}}, context)
                    before = await read_binding()
                    assert not before["bindings"] or before["bindings"][0]["status"] == "sleeping"
                    receipt = await session.run("apply_settings", {"preview_id": preview["preview_id"]}, context)
                    evidence.append({"phase": "workspace-" + op, **receipt})
                    assert receipt["workspace_id"] == network.workspace_id and receipt["gateway_id"] == gateway_b
                    assert receipt["effective_binding"]["enabled"] is (op == "enable"), receipt
                    recovered = await recover_settings_receipt(service, SettingsOperation(
                        **selection, action="source", source_key=receipt["source_key"],
                        operation_id=receipt["operation_id"],
                    ).model_dump_json(), None)
                    assert recovered["state"] == receipt["state"] and recovered["workspace_id"] == network.workspace_id, recovered
                    evidence.append({"phase": "recover-" + op, **recovered})
                    item = await read_binding()
                    if op == "enable":
                        assert receipt["runtime_state"] == "sleeping", receipt
                        assert item["bindings"][0]["status"] == "sleeping" and item["bindings"][0]["instance_id"] is None
                        assert "disable" in item["actions"] and "restart" not in item["actions"]
                        with pytest.raises(httpx.HTTPStatusError) as held:
                            await session.run("preview_settings", {"plugin_action": {
                                "action": "uninstall", "identity": selection["identity"], "scope": "gateway",
                                "gateway_id": gateway_b, "gateway_connection_id": connection_id,
                                "installation_id": item["installation_id"],
                            }}, context)
                        assert held.value.response.status_code == 409, held.value.response.text
                        assert "workspace-configuration" in held.value.response.text, held.value.response.text
                        assert (await read_binding())["bindings"] == item["bindings"]
                    local = client_a.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_a})
                    assert not local.raise_for_status().json()["data"]["configured_bindings"]
        finally:
            await async_client.aclose()
            reset_current_request_id(request_token)
            reset_current_gateway_id(gateway_token)
    try:
        asyncio.run(invoke())
    finally:
        (network.context.artifacts_dir / "settings-tool-relay.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def test_settings_tool_counts_plugin_actions_and_reconciles_lost_receipts(plugin_control_gateway) -> None:
    """安装、重启和卸载经真实 Gateway owner 各执行一次，断回执只对账原操作。"""
    client, context, _restart = plugin_control_gateway
    gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    inventory = client.post("/api/gateway/service-plugins/inventory", json={"gateway_id": gateway_id})\
        .raise_for_status().json()["data"]
    assert not any(package["manifest"]["package_id"] == PACKAGE_ID for package in inventory["packages"])
    archive_path = context.artifacts_dir / "settings-action-plugin.zip"
    _write_plugin_archive(archive_path, executable=True)
    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()

    calls: list[tuple[str, str]] = []
    dropped = {"install": False, "restart": False, "uninstall": False}

    async def record_request(request: httpx.Request) -> None:
        action = request.url.path.rsplit("/", 1)[-1]
        if action in dropped:
            calls.append((action, request.method))

    async def lose_one_action_response(response: httpx.Response) -> None:
        action = response.request.url.path.rsplit("/", 1)[-1]
        if action in dropped:
            response.raise_for_status()
        if action in dropped and not dropped[action]:
            dropped[action] = True
            raise httpx.ReadError(f"测试在 {action} 已提交后丢弃响应", request=response.request)

    async def invoke() -> None:
        async_client = httpx.AsyncClient(
            base_url=str(client.base_url), headers=LOCAL_TOKEN_HEADERS, timeout=30, trust_env=False,
            event_hooks={"request": [record_request], "response": [lose_one_action_response]},
        )
        requests = GatewayRequests(
            GatewayTransportConnection(gateway_url=str(client.base_url), timeout_seconds=30),
            async_client, lambda: TEST_LOCAL_CONTROL_TOKEN,
        )
        service = _SettingsService(requests)
        session = SettingsSession(service, "default", SimpleNamespace(snapshot=lambda _agent: object()))
        tool_context = SimpleNamespace(invocation_context=ToolInvocationContext(
            thread_binding=ThreadRuntimeBinding(SESSION_ID, THREAD_ID)))
        admission = ExecutionAdmission(SESSION_ID, THREAD_ID, "execution", "job", "admission", "turn", "turn")
        owner = MutationIntentOwner(SESSION_ID, THREAD_ID)
        gateway_token = set_current_gateway_id(gateway_id)
        request_token = set_current_request_id("settings-tool-action-counts")

        async def action(plugin_action: dict[str, object]) -> dict[str, object]:
            before = list(calls)
            preview = await session.run("preview_settings", {"plugin_action": plugin_action}, tool_context)
            assert calls == before
            applied = await session.run("apply_settings", {"preview_id": preview["preview_id"]}, tool_context)
            if plugin_action["action"] in {"install", "restart"}:
                recovered = await recover_settings_receipt(service, SettingsOperation(
                    gateway_id=gateway_id, scope="gateway", identity=IDENTITY, action=plugin_action["action"],
                    operation_id=applied["operation_id"],
                ).model_dump_json(), None)
                assert recovered["state"] in {"ready", "pending", "running", "succeeded"}, recovered
            return applied

        try:
            with session_thread_owner_scope(owner, langgraph_thread_id=THREAD_ID), \
                execution_admission_scope(admission, langgraph_thread_id=THREAD_ID):
                target = {"gateway_id": gateway_id, "scope": "gateway", "identity": IDENTITY}
                installed = await action({**target, "action": "install", "path": str(archive_path), "expected_digest": digest})
                assert installed["state"] in {"pending", "running", "succeeded"}, installed
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    current = client.post("/api/gateway/service-plugins/inventory", json={"gateway_id": gateway_id})\
                        .raise_for_status().json()["data"]
                    if any(package["manifest"]["package_id"] == PACKAGE_ID for package in current["packages"]):
                        break
                    await asyncio.sleep(0.1)
                else:
                    raise AssertionError("安装回执已对账，但真实 Gateway 库存未出现该包")

                # 启用沿相同设置预览/提交入口，为真实实例重启建立有效运行状态。
                await action({**target, "action": "enable"})
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    runtime = client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id})\
                        .raise_for_status().json()["data"]
                    slot = next((item for item in runtime["plugins"] if item["binding"]["package_id"] == PACKAGE_ID), None)
                    if slot and slot["state"] == "ready":
                        break
                    await asyncio.sleep(0.1)
                assert slot and slot["state"] == "ready", runtime

                ready = await session.run("read_settings", {"domain": "plugin", "identity": IDENTITY,
                    "target": {"gateway_id": gateway_id, "scope": "gateway"}, "start": None, "end": None}, tool_context)
                installed_item, = ready["items"]
                assert "restart" in installed_item["actions"] and "uninstall" not in installed_item["actions"]
                assert installed_item["bindings"][0]["restart"] == {"expected_instance_id": slot["instance"]["instance_id"]}
                restarted = await action({**target, "action": "restart", "revision": slot["revision"],
                    "expected_instance_id": slot["instance"]["instance_id"]})
                assert restarted["state"] == "ready", restarted
                assert restarted["instance_id"] != slot["instance"]["instance_id"]
                disabled = await action({**target, "action": "disable"})
                assert disabled["state"] == "active"
                # 停用仍保留绑定。由原来源编辑入口移除最后一条引用，随后才可卸载。
                import commentjson
                source = "/api/gateway/config/sources/" + disabled["source_key"]
                document = client.get(source).raise_for_status().json()["data"]
                raw = commentjson.loads(document["jsonc"])
                tree = raw["settings"]["gateway"]["plugins"]["runtime"]
                tree["entries"] = [entry for entry in tree["entries"] if entry["package_id"] != PACKAGE_ID]
                client.put(source, json={
                    "gateway_id": gateway_id, "source_key": disabled["source_key"], "jsonc": json.dumps(raw),
                    "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
                    "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
                    "expected_active_digest": document["active_digest"], "idempotency_key": "remove-test-binding",
                }).raise_for_status()

                install_id = next(package["installation_id"] for package in current["packages"]
                                  if package["manifest"]["package_id"] == PACKAGE_ID)
                with pytest.raises(PluginOperationUnknown) as unknown:
                    await action({**target, "action": "uninstall", "installation_id": install_id})
                assert unknown.value.action == "卸载"
                missing = await recover_settings_receipt(service, SettingsOperation(
                    **target, action="uninstall", operation_id=unknown.value.operation_id,
                ).model_dump_json(), None)
                assert missing["state"] == "unknown"
                after = client.post("/api/gateway/service-plugins/inventory", json={"gateway_id": gateway_id})\
                    .raise_for_status().json()["data"]
                assert not any(package["manifest"]["package_id"] == PACKAGE_ID for package in after["packages"])
                assert calls == [("install", "POST"), ("restart", "POST"), ("uninstall", "POST")]
                assert all(dropped.values())
                (context.artifacts_dir / "settings-tool-action-counts.json").write_text(json.dumps({
                    "calls": calls, "dropped_responses": dropped,
                    "install_reconciled": installed, "restart_reconciled": restarted,
                    "uninstall_outcome": "unknown after one committed request; inventory confirms removal",
                }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        finally:
            await async_client.aclose()
            reset_current_request_id(request_token)
            reset_current_gateway_id(gateway_token)

    asyncio.run(invoke())
