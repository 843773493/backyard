from __future__ import annotations

import asyncio
import json
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.agents.tools.settings import (
    PluginActionPreview,
    SettingsSession,
    SettingsTarget,
    SettingsToolError,
)
from app.core.execution_admission_context import execution_admission_scope
from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.gateway.plugin_installation import PluginSourceArtifact
from app.services.infrastructure.config.assisted_plugins import PluginAction
from app.services.infrastructure.gateway_plugin_management import PluginOperationUnknown

GATEWAY_ID = "gateway_" + "a" * 32
IDENTITY = "proof/1.0.0/probe"
WORKSPACE_ID = "11111111-1111-4111-8111-111111111111"


class _Resolver:
    def allows_custom_tool(self, name: str, *, enabled: set[str], selection: object) -> bool:
        return name in {"search_settings", "preview_settings", "apply_settings", "read_settings"}


class _Service:
    gateway_plugin_management_client: object

    @contextmanager
    def use_snapshot(self, _snapshot: object):
        yield

    def get_active_snapshot(self) -> object:
        return object()

    def get_tool_policy_resolver(self, _agent_id: str) -> _Resolver:
        return _Resolver()

    def resolve_agent_tool_policy(self, _agent_id: str) -> SimpleNamespace:
        return SimpleNamespace(enabled_extension_names=set())

    def get_source_document(self, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(edit=None)


@pytest.fixture
def action_context():
    service = _Service()
    session = SettingsSession(service, "default", SimpleNamespace(snapshot=lambda _agent: object()))
    admission = ExecutionAdmission("session", "thread", "execution", "job", "admission", "turn", "turn")
    token = set_current_gateway_id(GATEWAY_ID)
    with (
        session_thread_owner_scope(MutationIntentOwner("session", "thread"), langgraph_thread_id="thread"),
        execution_admission_scope(admission, langgraph_thread_id="thread"),
    ):
        try:
            yield service, session, admission
        finally:
            reset_current_gateway_id(token)


def _package(installation_id: str = "install-1") -> SimpleNamespace:
    return SimpleNamespace(
        manifest=SimpleNamespace(package_id="proof", version="1.0.0", plugins=[
            SimpleNamespace(id="probe", instance_scope="workspace", contributes=SimpleNamespace(services=[])),
        ]),
        installation_id=installation_id, bundled_state=None,
    )


@pytest.mark.asyncio
async def test_plugin_action_preview_rejects_replaced_installation(action_context):
    service, session, _ = action_context

    class Management:
        async def inventory(self, _target):
            return SimpleNamespace(packages=[_package("replacement")], sources=SimpleNamespace(entries=[]))

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="uninstall", identity=IDENTITY, installation_id="install-1")
    with pytest.raises(ValueError, match="安装实例已变化"):
        await session._prepare_plugin_action(action, GATEWAY_ID, "operation-1")


@pytest.mark.asyncio
async def test_same_plugin_preview_can_restart_only_once_under_concurrent_apply(action_context):
    service, session, admission = action_context
    entered = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    class Management:
        async def restart(self, request):
            calls.append(request.operation_id)
            entered.set()
            await release.wait()
            return SimpleNamespace(operation_id=request.operation_id, gateway_id=GATEWAY_ID,
                                   binding=SimpleNamespace(package_id="proof", package_version="1.0.0",
                                                           plugin_id="probe", workspace_id=WORKSPACE_ID),
                                   state="ready", revision="revision-2", workspace_instance_id="instance-2",
                                   instance=None, error=None)

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="restart", identity=IDENTITY, workspace_id=WORKSPACE_ID, revision="revision-1",
                          expected_attempt_id="attempt-1")
    session.pending = (GATEWAY_ID, admission, "a" * 32,
                       PluginActionPreview(action, GATEWAY_ID, "operation-1", {"revision": "revision-1"}))

    first = asyncio.create_task(session.run("apply_settings", {"preview_id": "a" * 32}, None))
    await asyncio.wait_for(entered.wait(), timeout=2)
    second = asyncio.create_task(session.run("apply_settings", {"preview_id": "a" * 32}, None))
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)

    assert calls == ["operation-1"]
    assert sum(isinstance(result, dict) and result.get("state") == "ready" for result in results) == 1
    assert sum(isinstance(result, Exception) for result in results) == 1


@pytest.mark.asyncio
async def test_restart_preview_uses_workspace_slot_instance_and_ignores_unrequested_attempt(action_context):
    service, session, _ = action_context
    calls = []
    binding = SimpleNamespace(package_id="proof", package_version="1.0.0", plugin_id="probe", workspace_id=WORKSPACE_ID)
    slot = SimpleNamespace(binding=SimpleNamespace(**binding.__dict__, enabled=True), revision="revision-1",
                           state="ready", declarative=False,
                           instance=SimpleNamespace(instance_id="instance-1"), attempt_id="attempt-1",
                           workspace_instance_id=None, workspace_attempt_id="attempt-workspace")

    class Management:
        async def inventory(self, target):
            calls.append(("inventory", target.gateway_id, target.gateway_connection_id))
            return SimpleNamespace(packages=[_package()], sources=SimpleNamespace(entries=[]))

        async def status(self, target):
            calls.append(("status", target.gateway_id, target.gateway_connection_id))
            return SimpleNamespace(plugins=[slot])

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="restart", identity=IDENTITY, gateway_id="remote-gateway",
                          gateway_connection_id="connection-2", workspace_id=WORKSPACE_ID, revision="revision-1",
                          expected_instance_id="instance-1")
    preview = await session._prepare_plugin_action(action, GATEWAY_ID, "operation-1")

    assert preview.gateway_id == "remote-gateway"
    assert preview.details["state"] == "ready"
    assert preview.details["instance_id"] == "instance-1"
    assert preview.details["attempt_id"] is None
    assert calls == [("inventory", "remote-gateway", "connection-2"), ("status", "remote-gateway", "connection-2")]


@pytest.mark.asyncio
@pytest.mark.parametrize("state,declarative,enabled", [
    ("sleeping", False, True), ("failed", True, True), ("ready", False, False), ("starting", False, True),
])
async def test_restart_preview_rejects_slots_without_restartable_instance(action_context, state, declarative, enabled):
    service, session, _ = action_context
    binding = SimpleNamespace(package_id="proof", package_version="1.0.0", plugin_id="probe",
                              workspace_id=WORKSPACE_ID, enabled=enabled)
    slot = SimpleNamespace(binding=binding, revision="revision-1", state=state, declarative=declarative,
                           instance=SimpleNamespace(instance_id="instance-1"), attempt_id="attempt-1",
                           workspace_instance_id=None, workspace_attempt_id=None)

    class Management:
        async def inventory(self, _target):
            return SimpleNamespace(packages=[_package()], sources=SimpleNamespace(entries=[]))

        async def status(self, _target):
            return SimpleNamespace(plugins=[slot])

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="restart", identity=IDENTITY, workspace_id=WORKSPACE_ID, revision="revision-1",
                          expected_attempt_id="attempt-1")
    with pytest.raises(ValueError, match="不可重启|没有可重启"):
        await session._prepare_plugin_action(action, GATEWAY_ID, "operation-1")


@pytest.mark.asyncio
async def test_restart_unknown_checks_status_once_and_requires_original_operation_receipt(action_context):
    service, session, _ = action_context
    unknown = PluginOperationUnknown("重启", GATEWAY_ID, "operation-restart", OSError("连接中断"))
    calls = []
    binding = SimpleNamespace(package_id="proof", package_version="1.0.0", plugin_id="probe",
                              workspace_id=WORKSPACE_ID)
    receipt = SimpleNamespace(gateway_id=GATEWAY_ID, binding=binding, operation_id="operation-restart",
                              state="ready", revision="revision-2", instance=SimpleNamespace(instance_id="instance-2"),
                              workspace_instance_id=None, error=None)

    class Management:
        async def restart(self, request):
            calls.append(("restart", request.operation_id))
            raise unknown

        async def status(self, target):
            calls.append(("status", target.gateway_id))
            return SimpleNamespace(plugins=[receipt])

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="restart", identity=IDENTITY, workspace_id=WORKSPACE_ID, revision="revision-1",
                          expected_instance_id="instance-1")
    result = await session._apply_plugin_action(PluginActionPreview(action, GATEWAY_ID, "operation-restart", {}))

    assert result["state"] == "ready" and result["instance_id"] == "instance-2"
    assert calls == [("restart", "operation-restart"), ("status", GATEWAY_ID)]


@pytest.mark.asyncio
async def test_restart_unknown_without_matching_status_receipt_stays_unknown(action_context):
    service, session, _ = action_context
    unknown = PluginOperationUnknown("重启", GATEWAY_ID, "operation-restart", OSError("连接中断"))
    calls = []

    class Management:
        async def restart(self, request):
            calls.append(("restart", request.operation_id))
            raise unknown

        async def status(self, _target):
            calls.append(("status",))
            return SimpleNamespace(plugins=[])

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="restart", identity=IDENTITY, workspace_id=WORKSPACE_ID, revision="revision-1",
                          expected_instance_id="instance-1")
    with pytest.raises(PluginOperationUnknown) as raised:
        await session._apply_plugin_action(PluginActionPreview(action, GATEWAY_ID, "operation-restart", {}))

    assert raised.value is unknown
    assert calls == [("restart", "operation-restart"), ("status",)]


@pytest.mark.asyncio
async def test_plugin_install_business_failure_is_not_reported_as_success(action_context):
    service, session, _ = action_context
    calls = []
    artifact = PluginSourceArtifact(package_id="proof", package_version="1.0.0",
                                    digest="sha256:" + "a" * 64, url="https://plugins.example/proof.zip",
                                    filename="proof.zip")

    class Management:
        async def install(self, request):
            calls.append(request.operation_id)
            return SimpleNamespace(operation_id=request.operation_id, status="failed", gateway_id=GATEWAY_ID,
                                   artifact=artifact, error="签名校验失败")

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="install", identity=IDENTITY, runtime_digest="sha256:" + "b" * 64)
    preview = PluginActionPreview(action, GATEWAY_ID, "operation-install", {})
    result = await session._apply_plugin_action(preview)

    assert calls == ["operation-install"]
    assert result["state"] == "failed" and result["error"] == "签名校验失败"


@pytest.mark.asyncio
async def test_plugin_install_disconnect_reconciles_original_operation_without_retry(action_context):
    service, session, _ = action_context
    calls = []
    artifact = PluginSourceArtifact(package_id="proof", package_version="1.0.0",
                                    digest="sha256:" + "a" * 64, url="https://plugins.example/proof.zip",
                                    filename="proof.zip")
    unknown = PluginOperationUnknown("install", GATEWAY_ID, "operation-install", OSError("连接中断"))

    class Management:
        async def install(self, request):
            calls.append(("install", request.operation_id))
            raise unknown

        async def installation(self, request):
            calls.append(("reconcile", request.operation_id))
            return SimpleNamespace(operation_id=request.operation_id, status="succeeded", gateway_id=GATEWAY_ID,
                                   artifact=artifact, error=None)

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="install", identity=IDENTITY, runtime_digest="sha256:" + "b" * 64)
    result = await session._apply_plugin_action(PluginActionPreview(action, GATEWAY_ID, "operation-install", {}))

    assert calls == [("install", "operation-install"), ("reconcile", "operation-install")]
    assert result["state"] == "succeeded"


@pytest.mark.asyncio
async def test_plugin_install_disconnect_with_unavailable_receipt_stays_unknown(action_context):
    service, session, _ = action_context
    calls = []
    unknown = PluginOperationUnknown("install", GATEWAY_ID, "operation-install", OSError("连接中断"))

    class Management:
        async def install(self, request):
            calls.append(("install", request.operation_id))
            raise unknown

        async def installation(self, request):
            calls.append(("reconcile", request.operation_id))
            raise OSError("Gateway 仍断连")

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="install", identity=IDENTITY, runtime_digest="sha256:" + "b" * 64)
    with pytest.raises(PluginOperationUnknown) as raised:
        await session._apply_plugin_action(PluginActionPreview(action, GATEWAY_ID, "operation-install", {}))

    assert raised.value is unknown
    assert calls == [("install", "operation-install"), ("reconcile", "operation-install")]


@pytest.mark.asyncio
async def test_plugin_install_disconnect_with_invalid_receipt_stays_unknown(action_context):
    service, session, _ = action_context
    unknown = PluginOperationUnknown("install", GATEWAY_ID, "operation-install", OSError("连接中断"))
    calls = []

    class Management:
        async def install(self, request):
            calls.append(("install", request.operation_id))
            raise unknown

        async def installation(self, request):
            calls.append(("reconcile", request.operation_id))
            raise ValueError("安装回执不属于原 Gateway 或操作")

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="install", identity=IDENTITY, runtime_digest="sha256:" + "b" * 64)
    with pytest.raises(PluginOperationUnknown) as raised:
        await session._apply_plugin_action(PluginActionPreview(action, GATEWAY_ID, "operation-install", {}))

    assert raised.value is unknown
    assert calls == [("install", "operation-install"), ("reconcile", "operation-install")]


@pytest.mark.asyncio
async def test_plugin_install_disconnect_with_http_error_receipt_stays_unknown(action_context):
    service, session, _ = action_context
    calls = []
    unknown = PluginOperationUnknown("install", GATEWAY_ID, "operation-install", OSError("连接中断"))

    class Management:
        async def install(self, request):
            calls.append(("install", request.operation_id))
            raise unknown

        async def installation(self, request):
            calls.append(("reconcile", request.operation_id))
            request_info = httpx.Request("POST", "http://gateway.test/install-operation")
            response = httpx.Response(404, request=request_info)
            raise httpx.HTTPStatusError("回执不存在", request=request_info, response=response)

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="install", identity=IDENTITY, runtime_digest="sha256:" + "d" * 64)
    with pytest.raises(PluginOperationUnknown) as raised:
        await session._apply_plugin_action(PluginActionPreview(action, GATEWAY_ID, "operation-install", {}))

    assert raised.value is unknown
    assert calls == [("install", "operation-install"), ("reconcile", "operation-install")]


@pytest.mark.asyncio
async def test_uninstall_and_restart_disconnect_return_unknown_without_retry(action_context):
    service, session, _ = action_context
    calls = []
    unknown_uninstall = PluginOperationUnknown("uninstall", GATEWAY_ID, "operation-uninstall", OSError("连接中断"))
    unknown_restart = PluginOperationUnknown("restart", GATEWAY_ID, "operation-restart", OSError("连接中断"))

    class Management:
        async def uninstall(self, request):
            calls.append(("uninstall", request.operation_id))
            raise unknown_uninstall

        async def restart(self, request):
            calls.append(("restart", request.operation_id))
            raise unknown_restart

        async def status(self, _target):
            calls.append(("status",))
            return SimpleNamespace(plugins=[])

    service.gateway_plugin_management_client = Management()
    uninstall = PluginAction(action="uninstall", identity=IDENTITY, installation_id="install-1")
    restart = PluginAction(action="restart", identity=IDENTITY, workspace_id=WORKSPACE_ID,
                           revision="revision-1", expected_attempt_id="attempt-1")

    with pytest.raises(PluginOperationUnknown) as uninstall_result:
        await session._apply_plugin_action(PluginActionPreview(uninstall, GATEWAY_ID, "operation-uninstall", {}))
    with pytest.raises(PluginOperationUnknown) as restart_result:
        await session._apply_plugin_action(PluginActionPreview(restart, GATEWAY_ID, "operation-restart", {}))

    assert uninstall_result.value is unknown_uninstall
    assert restart_result.value is unknown_restart
    assert calls == [("uninstall", "operation-uninstall"), ("restart", "operation-restart"), ("status",)]


def _source_artifact(digest: str) -> PluginSourceArtifact:
    return PluginSourceArtifact(package_id="proof", package_version="1.0.0", digest="sha256:" + digest * 64,
                                url=f"https://plugins.example/{digest}.zip", filename="proof.zip")


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"source_base_url": "https://wrong.example"}, {"source_query": "q"}, {"source_cursor": "p"}])
async def test_bundled_install_preview_refuses_catalog_parameters(action_context, extra):
    service, session, _ = action_context
    digest = "sha256:" + "a" * 64

    class Management:
        async def inventory(self, _target):
            item = SimpleNamespace(digest=digest, manifest=_package().manifest)
            return SimpleNamespace(packages=[], runtime_catalog=SimpleNamespace(items=[item]))

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="install", identity=IDENTITY, runtime_digest=digest, **extra)
    with pytest.raises(ValueError, match="只有来源目录安装"):
        await session._prepare_plugin_action(action, GATEWAY_ID, "mixed-install")


@pytest.mark.asyncio
async def test_plugin_source_artifact_replacement_after_preview_is_rejected(action_context):
    service, session, _ = action_context
    first_artifact = _source_artifact("a")
    replacement_artifact = _source_artifact("b")
    catalog_reads = 0
    install_calls = []
    source = SimpleNamespace(source_id="stable", enabled=True, base_url="https://plugins.example")

    class Management:
        async def inventory(self, _target):
            return SimpleNamespace(gateway_id=GATEWAY_ID, packages=[], sources=SimpleNamespace(entries=[source]))

        async def source_catalog(self, _target, *_args):
            nonlocal catalog_reads
            catalog_reads += 1
            item = first_artifact if catalog_reads == 1 else replacement_artifact
            return SimpleNamespace(catalog_revision="catalog-9", items=[item])

        async def install(self, request):
            install_calls.append(request.operation_id)
            raise AssertionError("已替换 artifact 不得提交")

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="install", identity=IDENTITY, source_id="stable",
        source_base_url="https://plugins.example", source_query="proof", catalog_revision="catalog-9",
        artifact=first_artifact)
    preview = await session._prepare_plugin_action(action, GATEWAY_ID, "operation-install")

    with pytest.raises(ValueError, match="artifact 已变化"):
        await session._apply_plugin_action(preview)
    assert catalog_reads == 2 and install_calls == []


@pytest.mark.asyncio
async def test_remote_plugin_action_cannot_reuse_source_absent_from_target(action_context):
    service, session, _ = action_context
    target_calls = []

    class Management:
        async def inventory(self, target):
            target_calls.append((target.gateway_id, target.gateway_connection_id))
            return SimpleNamespace(gateway_id=target.gateway_id, packages=[], sources=SimpleNamespace(entries=[]))

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="install", identity=IDENTITY, gateway_id="remote-gateway",
        gateway_connection_id="connection-remote", source_id="local-source",
        source_base_url="https://plugins.example", catalog_revision="catalog-1", artifact=_source_artifact("c"))

    with pytest.raises(ValueError, match="来源已禁用或 URL 已变化"):
        await session._prepare_plugin_action(action, GATEWAY_ID, "operation-install")
    assert target_calls == [("remote-gateway", "connection-remote")]


@pytest.mark.asyncio
async def test_plugin_catalog_reports_only_the_selected_workspace_bindings(action_context):
    service, session, _ = action_context
    other_workspace = "22222222-2222-4222-8222-222222222222"
    package = _package()
    package.bundled_state = "independent"
    package.installation_id = "install-1"
    package.manifest.name = "Proof"
    package.manifest.target = None
    package.manifest.plugins[0].name = "Probe"
    package.manifest.plugins[0].services = []
    slots = []
    bindings = []
    for workspace_id, instance_id in ((WORKSPACE_ID, "instance-current"), (other_workspace, "instance-other")):
        binding = SimpleNamespace(package_id="proof", package_version="1.0.0", plugin_id="probe",
                                  workspace_id=workspace_id, enabled=True)
        slots.append(SimpleNamespace(binding=binding, state="ready", declarative=False, revision="revision-1",
                                     instance=SimpleNamespace(instance_id=instance_id), attempt_id=None, workspace_attempt_id=None,
                                     workspace_config_revision="config-revision"))
        bindings.append(binding)

    class Management:
        async def inventory(self, _target):
            return SimpleNamespace(packages=[package], sources=SimpleNamespace(entries=[]), runtime_catalog=SimpleNamespace(items=[]))

        async def status(self, _target):
            return SimpleNamespace(plugins=slots, configured_bindings=bindings)

    service.gateway_plugin_management_client = Management()
    target = SettingsTarget(gateway_id=GATEWAY_ID, gateway_connection_id="connection-remote",
                            workspace_id=WORKSPACE_ID, scope="workspace")
    catalog = await session._plugin_catalog(target, "", None, 0, 10)

    assert catalog["workspace_id"] == WORKSPACE_ID
    assert catalog["items"][0]["bindings"] == [{"workspace_id": WORKSPACE_ID, "enabled": True,
        "status": "ready", "revision": "revision-1", "instance_id": "instance-current", "attempt_id": None,
        "workspace_config_revision": "config-revision", "restart": {"expected_instance_id": "instance-current"}}]


@pytest.mark.asyncio
async def test_plugin_search_resolves_local_workspace_and_rejects_unscoped_remote(action_context):
    service, session, _ = action_context
    targets = []

    class Management:
        async def inventory(self, target):
            targets.append(target)
            return SimpleNamespace(packages=[], sources=SimpleNamespace(entries=[]), runtime_catalog=SimpleNamespace(items=[]))

        async def status(self, _target):
            return SimpleNamespace(plugins=[], configured_bindings=[])

    service.gateway_plugin_management_client = Management()
    service.get_source_document = lambda **_kwargs: SimpleNamespace(workspace_id=WORKSPACE_ID, effective={})
    context = SimpleNamespace()
    result = await session.run("search_settings", {"domain": "plugin", "query": "", "offset": 0, "limit": 10}, context)

    assert result["workspace_id"] == WORKSPACE_ID
    assert targets[0].gateway_id == GATEWAY_ID and targets[0].gateway_connection_id is None
    with pytest.raises(SettingsToolError, match="远端插件查询必须指定 workspace_id"):
        await session.run("search_settings", {"domain": "plugin", "query": "", "offset": 0, "limit": 10,
            "target": {"gateway_id": "remote-gateway", "gateway_connection_id": "connection-remote",
                       "scope": "workspace"}}, context)


@pytest.mark.asyncio
async def test_template_plugin_enable_previews_workspace_defaults_without_runtime_binding(action_context):
    service, session, _ = action_context
    package = _package()
    document = SimpleNamespace(
        jsonc='{"settings":{"gateway":{"plugins":{"workspace_defaults":{"entries":[]}}}}}',
        effective={"plugins": {"workspace_defaults": {"entries": []}}}, source_inherited={},
        status=SimpleNamespace(pending_revision=None, restart_required=False, state="active"),
        file_digest="file-digest", layer_revision=1, layer_digest="layer-digest",
        active_revision=4, active_digest="active-digest", source_key="template-source",
    )
    payloads = []

    class Management:
        async def inventory(self, _target):
            return SimpleNamespace(packages=[package], sources=SimpleNamespace(entries=[]))

    async def read_document(target, source_key=None):
        assert target.scope == "template" and target.workspace_id is None
        assert source_key is None
        return document, "template-source"

    async def preflight(target, path, _call, _model, payload):
        assert target.scope == "template"
        assert path == "/api/gateway/config/sources/template-source/preflight"
        payloads.append(payload)
        return SimpleNamespace(changed_paths=["/plugins/workspace_defaults/entries"], candidate_digest="template-candidate",
                               candidate=json.loads(payload.jsonc)["settings"]["gateway"])

    service.gateway_plugin_management_client = Management()
    session._read_scope_document = read_document
    session._owner_request = preflight
    action = PluginAction(action="enable", identity=IDENTITY, scope="template")

    preview = await session._config_plugin_preview(action, GATEWAY_ID, "template-operation")

    assert preview.scope == "template"
    assert preview.target.scope == "template" and preview.target.workspace_id is None
    assert preview.details["candidate_digest"] == "template-candidate"
    assert len(payloads) == 1
    assert "workspace_defaults" in payloads[0].jsonc
    assert '"runtime"' not in payloads[0].jsonc


@pytest.mark.asyncio
async def test_plugin_action_preview_requires_apply_permission_before_inventory(action_context):
    service, session, _ = action_context
    inventory_calls = []

    class Management:
        async def inventory(self, _target):
            inventory_calls.append(True)
            raise AssertionError("未获 apply_settings 权限时不得读取或预检插件动作")

    class ReadOnlyResolver:
        def allows_custom_tool(self, name, *, enabled, selection):
            return name in {"read_settings", "preview_settings"}

    service.gateway_plugin_management_client = Management()
    service.get_tool_policy_resolver = lambda _agent_id: ReadOnlyResolver()

    with pytest.raises(SettingsToolError) as raised:
        await session.run("preview_settings", {"plugin_action": {
            "action": "enable", "identity": IDENTITY,
        }}, None)

    assert raised.value.reason == "permission_denied"
    assert inventory_calls == []


def _write_workspace_plugin_zip(path: Path, content: bytes) -> None:
    manifest = {
        "manifest_version": 1,
        "package_id": "proof",
        "version": "1.0.0",
        "name": "Proof",
        "plugins": [{
            "id": "probe",
            "name": "Probe",
            "instance_scope": "workspace",
            "requires": [{"extension_point": "skills", "version": 1}],
            "contributes": {"skills": [{"id": "probe-docs", "path": "docs/probe"}]},
        }],
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps(manifest))
        archive.writestr("docs/probe/SKILL.md", b"---\nname: probe-docs\ndescription: Probe guide\n---\n\n" + content)


@pytest.mark.asyncio
async def test_real_plugin_installation_owner_is_idempotent_for_original_operation(tmp_path):
    from app.gateway.control.gateway_state import GatewayStateStore
    from app.gateway.plugins.installation import PluginInstallations
    from app.gateway.plugins.packages import PluginPackageStore
    from app.schemas.gateway.plugin_installation import InstallPluginRequest
    from app.services.infrastructure.config.state import ConfigConflictError

    packages = PluginPackageStore(tmp_path / "packages")
    state = GatewayStateStore(path=tmp_path / "gateway-state.sqlite")
    owner_client = httpx.AsyncClient()
    owner = PluginInstallations(GATEWAY_ID, packages, state, owner_client, dict)
    first_zip = tmp_path / "first.zip"
    second_zip = tmp_path / "replacement.zip"
    _write_workspace_plugin_zip(first_zip, b"VALUE = 1\n")
    _write_workspace_plugin_zip(second_zip, b"VALUE = 2\n")
    install_calls = 0
    original_install = packages.install_zip

    def counted_install(*args, **kwargs):
        nonlocal install_calls
        install_calls += 1
        return original_install(*args, **kwargs)

    packages.install_zip = counted_install
    request = InstallPluginRequest(gateway_id=GATEWAY_ID, operation_id="operation-owner", path=str(first_zip))
    try:
        first = await owner.start(request)
        duplicate = await owner.start(request)
        with pytest.raises(ConfigConflictError, match="已绑定不同输入"):
            await owner.start(request.model_copy(update={"path": str(second_zip)}))
        task = owner._tasks.get(request.operation_id)
        if task is not None:
            await asyncio.wait_for(task, timeout=10)
        final = owner.get(request.operation_id)

        assert first.operation_id == duplicate.operation_id == final.operation_id == request.operation_id
        assert final.status == "succeeded", final.error
        assert install_calls == 1
        assert len(packages.inventory()) == 1
    finally:
        await owner.close()
        await owner_client.aclose()
        state.close()


@pytest.mark.asyncio
async def test_plugin_uninstall_business_failure_is_reported_once(action_context):
    service, session, _ = action_context
    calls = []

    class Management:
        async def uninstall(self, request):
            calls.append((request.operation_id, request.installation_id))
            return SimpleNamespace(operation_id=request.operation_id, gateway_id=GATEWAY_ID,
                                   package_id="proof", package_version="1.0.0", uninstalled=False)

    service.gateway_plugin_management_client = Management()
    action = PluginAction(action="uninstall", identity=IDENTITY, installation_id="install-1")
    result = await session._apply_plugin_action(PluginActionPreview(action, GATEWAY_ID, "operation-uninstall", {}))

    assert calls == [("operation-uninstall", "install-1")]
    assert result["state"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("layer", ["inline", "source", "user", "user_local", "runtime_override"])
async def test_workspace_edit_refuses_shared_and_indirect_sources_before_read(action_context, layer):
    _, session, _ = action_context
    reads = []

    async def sources(_target, path, *_args):
        reads.append(path)
        return SimpleNamespace(sources=[SimpleNamespace(layer=layer, precedence=3, source_key="selected")])

    session._owner_request = sources
    with pytest.raises(ValueError, match="不能写入共享层"):
        await session._read_scope_document(SettingsTarget(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID), "selected")
    assert reads == ["/api/v1/config/sources"]


@pytest.mark.asyncio
async def test_readonly_plugin_source_visible_but_not_an_edit_target(action_context):
    _, session, _ = action_context
    target = SettingsTarget(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID)
    source = SimpleNamespace(layer="workspace", source_key="selected", precedence=1)
    document = SimpleNamespace(layer="workspace", writable=False)

    async def request(_target, path, *_args):
        return SimpleNamespace(sources=[source]) if path.endswith("/sources") else document

    session._owner_request = request
    assert await session._read_scope_document(target, "selected", read_only=True) == (document, "selected")
    with pytest.raises(ValueError, match="没有可写"):
        await session._read_scope_document(target, "selected")


def test_version_change_preserves_following_pinned_and_implicit_bundled_defaults():
    from app.services.infrastructure.config.assisted_plugins import edit_plugin_binding

    following = {"package_id": "stable", "package_version": "@bundled", "plugin_id": "tool", "enabled": True}
    pinned = {"package_id": "other", "package_version": "0.7", "plugin_id": "tool", "enabled": True, "pinned": True}
    original = {"package_id": "proof", "package_version": "1.0.0", "plugin_id": "probe", "enabled": True}
    entries = [following, original, pinned]
    team = {"package_id": "backyard.team", "package_version": "1.5", "plugin_id": "team", "enabled": True}
    effective = [{**following, "package_version": "4.0"}, original, pinned, team]
    action = PluginAction(action="enable", identity="proof/2.0.0/probe")
    changed = edit_plugin_binding(action, entries, effective, "current")
    assert changed == [following, {**original, "package_version": "@bundled"}, pinned]
    assert edit_plugin_binding(action, entries, effective, "historical")[1] == {
        **original, "package_version": "2.0.0", "pinned": True,
    }
    disable = PluginAction(action="disable", identity="backyard.team/1.5/team")
    assert edit_plugin_binding(disable, entries, effective, None) == [
        *entries, {**team, "enabled": False, "package_version": "@bundled"},
    ]
    with pytest.raises(ValueError, match="精确插件绑定"):
        edit_plugin_binding(disable.model_copy(update={"identity": "proof/0.9/probe"}), entries, effective, None)


@pytest.mark.asyncio
async def test_workspace_broken_bundled_disable_does_not_start_or_discover_package(action_context):
    from app.services.infrastructure.config.state import ConfigConflictError

    service, session, _ = action_context
    async def status(selected):
        assert selected.gateway_id == GATEWAY_ID
        return SimpleNamespace(plugins=[])

    service.gateway_plugin_management_client = SimpleNamespace(status=status)
    binding = {"package_id": "proof", "package_version": "@bundled", "plugin_id": "probe", "enabled": True}
    original = {"plugins": {"runtime": {"entries": [binding]}}}
    document = SimpleNamespace(
        jsonc=json.dumps({"settings": {"workspace": original}}), source_inherited={},
        effective={"plugins": {"runtime": {"entries": [{**binding, "package_version": "1.0.0"}]}}},
        file_digest="file", layer_revision=1, layer_digest="layer", active_revision=5, active_digest="active",
        status=SimpleNamespace(state="active", pending_revision=4, restart_required=False),
    )
    calls = []

    async def read(_target, _key=None):
        return document, "workspace_root_mutable_override"

    async def preflight(_target, _path, _call, _model, payload):
        calls.append(payload)
        candidate = json.loads(payload.jsonc)["settings"]["workspace"]
        return SimpleNamespace(changed_paths=["/plugins/runtime/entries"], candidate_digest="digest", candidate=candidate)

    session._read_scope_document = read
    session._owner_request = preflight
    action = PluginAction(action="disable", identity=IDENTITY, workspace_id=WORKSPACE_ID)
    preview = await session._config_plugin_preview(action, GATEWAY_ID, "disable-broken")
    actual = json.loads(preview.request.jsonc)["settings"]["workspace"]["plugins"]["runtime"]["entries"]
    assert actual == [{**binding, "enabled": False}]
    document.status = SimpleNamespace(state="pending_restart", pending_revision=6, restart_required=True)
    with pytest.raises(ConfigConflictError, match="待生效"):
        await session._apply_config_plugin_action(preview)
    assert calls == [preview.request]


@pytest.mark.asyncio
async def test_indirect_runtime_change_is_rejected_by_full_candidate():
    from app.services.infrastructure.config.assisted_settings import _preflight
    from app.services.infrastructure.config.state import ConfigConflictError

    disabled = {"package_id": "backyard.team", "package_version": "@bundled", "plugin_id": "team", "enabled": False}

    def snapshot(entries):
        return SimpleNamespace(read_only={"plugins": {"runtime": {"entries": entries}}})

    async def edited(**_kwargs):
        return snapshot([])

    service = SimpleNamespace(preflight_source_snapshot=edited, get_active_snapshot=lambda: snapshot([disabled]))
    with pytest.raises(ConfigConflictError, match="plugins.runtime.entries"):
        await _preflight(service, SimpleNamespace(), SimpleNamespace(source_key="workspace", gateway_id=GATEWAY_ID))


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", ["read_settings", "preview_settings", "apply_settings", "search_settings"])
async def test_single_grant_cannot_manage_plugin(action_context, granted):
    service, session, _ = action_context
    service.get_tool_policy_resolver = lambda _id: SimpleNamespace(
        allows_custom_tool=lambda name, **_kwargs: name == granted)
    with pytest.raises(SettingsToolError) as rejected:
        await session.run("preview_settings", {"plugin_action": {"action": "enable", "identity": IDENTITY}}, None)
    assert rejected.value.reason == "permission_denied" and session.pending is None


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", ["configuration", "runtime"])
async def test_runtime_and_configuration_admission_are_both_required(action_context, denied):
    service, session, _ = action_context
    calls = []

    async def read(_target, _key):
        calls.append("configuration")
        if denied == "configuration":
            raise PermissionError("配置写入被拒绝")
        return SimpleNamespace(status=SimpleNamespace(state="active", restart_required=False), effective={}), "root"

    async def status(_target):
        calls.append("runtime")
        raise PermissionError("运行管理被拒绝")

    session._read_scope_document = read
    service.gateway_plugin_management_client = SimpleNamespace(status=status)
    with pytest.raises(PermissionError, match="被拒绝"):
        await session.run("preview_settings", {"plugin_action": {
            "action": "disable", "identity": IDENTITY, "workspace_id": WORKSPACE_ID,
        }}, None)
    assert calls == (["configuration"] if denied == "configuration" else ["configuration", "runtime"])
    assert session.pending is None


def test_recovery_evidence_follows_actual_instance_kind():
    from app.services.infrastructure.config.assisted_plugins import restart_evidence

    slot = SimpleNamespace(binding=SimpleNamespace(package_id="backyard.team", plugin_id="team", enabled=True),
        state="ready", declarative=False, workspace_instance_id="current",
        workspace_attempt_id="attempt", workspace_config_revision="5")
    assert restart_evidence(slot) is None
    slot.state = "failed"
    slot.binding.enabled = False
    assert restart_evidence(slot) == {"expected_attempt_id": "attempt", "workspace_config_revision": "5"}
    slot.workspace_config_revision = None
    assert restart_evidence(slot) is None


def test_plugin_parameters_reject_nonfinite_numbers_and_wrong_restart_scope():
    with pytest.raises(ValueError, match="finite"):
        PluginAction(action="set_parameter", identity=IDENTITY, field="quantity", value=float("inf"))
    with pytest.raises(ValueError, match="明确的工作区实例"):
        PluginAction(action="restart", identity=IDENTITY, revision="1", expected_instance_id="old")
