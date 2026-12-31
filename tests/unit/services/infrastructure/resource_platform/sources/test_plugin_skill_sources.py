"""插件贡献复用原 Skill owner 的隔离、冲突和真实文件读取引用。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from threading import Event

import httpx
import pytest
from pydantic import JsonValue

from app.core.filesystem import atomic_write_private
from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.runtime.service_plugins.runtime import (
    GatewayPluginRuntime,
    PluginSlot,
    _ProcessRecord,
)
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.secrets.vault import SecretVault
from app.schemas.gateway.service_plugin import (
    PluginBinding,
    PluginInstanceStatus,
    RestartPluginRequest,
)
from app.schemas.gateway.skill_sources import GatewaySkillPublicationRequest
from app.schemas.internal_v2.resource_navigation import ResourceNavigationRequest
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    ResourceNavigation,
)
from app.services.infrastructure.resource_platform.sources.skill_source_config import (
    SkillSourceConfig,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from tests.support.plugin_package import native_plugin_target

GATEWAY = "gateway_" + "a" * 32
WORKSPACE_A = "11111111-1111-4111-8111-111111111111"
WORKSPACE_B = "22222222-2222-4222-8222-222222222222"


@dataclass
class SkillCase:
    owner: GatewaySkillSourceOwner
    runtime: GatewayPluginRuntime
    packages: PluginPackageStore
    root: Path

    def install(self, package: str, *, code: bool = False) -> PluginBinding:
        source = self.root / package
        (source / "guide").mkdir(parents=True)
        (source / "plugin.jsonc").write_text(json.dumps({
            "package_id": package, "version": "1.0.0", "name": package,
            **({"target": native_plugin_target("python")} if code else {}),
            "plugins": [{"id": "guide", "name": "Guide", "instance_scope": "workspace",
                **({"runtime": "python", "entrypoint": ["main.py"], "management_protocol_version": 1} if code else {}),
                "requires": [{"extension_point": "skills", "version": 1}],
                "contributes": {"skills": [{"id": "guide", "path": "guide"}]}}],
        }))
        (source / "guide/SKILL.md").write_text("---\nname: demo\ndescription: Demo guide\n---\nBODY\n")
        if code:
            (source / "main.py").write_text("# 测试仅替换进程边界，不执行此入口。\n")
        self.packages.install_directory(source)
        return PluginBinding(package_id=package, package_version="1.0.0", plugin_id="guide",
                             enabled=True, workspace_id=WORKSPACE_A)


@pytest.fixture
async def skill_case(tmp_path: Path):
    owner = GatewaySkillSourceOwner(gateway_id=GATEWAY, skills_root=tmp_path / "home/skills")
    await owner.start()
    packages = PluginPackageStore(tmp_path / "packages")
    runtime = GatewayPluginRuntime(secret_vault=SecretVault(tmp_path / "secrets", gateway_id=GATEWAY), home=tmp_path / "home", gateway_id=GATEWAY,
        packages=packages, workspace_root=lambda _: tmp_path, settings=dict, skill_sources=owner)
    try:
        yield SkillCase(owner, runtime, packages, tmp_path)
    finally:
        await runtime.close()
        await owner.close()


async def test_conflict_rejects_candidate_without_replacing_publication_and_unchanged_binding_does_no_io(
    skill_case: SkillCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = skill_case
    first = case.install("proof.first")
    await case.runtime.apply_scope([first], revision="first", workspace_id=WORKSPACE_A)
    accepted = case.owner.snapshot(workspace_id=WORKSPACE_A)
    entry, = accepted.entries
    [plugin] = accepted.plugins
    assert plugin.package_id == first.package_id and plugin.scope == "workspace"
    assert case.owner.snapshot(workspace_id=WORKSPACE_B).plugins == ()
    second = case.install("proof.second")
    with pytest.raises(ValueError, match="名称冲突"):
        case.runtime.validate_bindings([first, second], workspace_id=WORKSPACE_A)
    assert case.owner.snapshot(workspace_id=WORKSPACE_A) == accepted
    assert case.owner.snapshot(workspace_id=WORKSPACE_B).entries == ()
    sibling = second.model_copy(update={"workspace_id": WORKSPACE_B})
    await case.runtime.apply_scope([sibling], revision="sibling", workspace_id=WORKSPACE_B)
    assert case.owner.snapshot(workspace_id=WORKSPACE_B).entries[0].display_uri != entry.display_uri

    def unexpected_read(*_args, **_kwargs):
        raise AssertionError("无关配置或暖读取不得重读、重算 Skill 正文")

    monkeypatch.setattr(case.owner, "_plugin_candidate", unexpected_read)
    await case.runtime.apply_scope([first], revision="unrelated-config", workspace_id=WORKSPACE_A)
    assert case.owner.snapshot(workspace_id=WORKSPACE_A) == accepted


async def test_code_restart_preserves_static_skill_publication(
    skill_case: SkillCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = skill_case
    binding = case.install("proof.restart", code=True)

    async def started(_key, slot, *, parameters):
        assert parameters == {}
        slot.state = "ready"
        slot.receipt = PluginInstanceStatus(gateway_id=GATEWAY, **binding.model_dump(exclude={"enabled"}),
            instance_scope="workspace", instance_id=slot.attempt_id, process_id=1, status="ready",
            management_protocol_version=1, extension_contract_version=1, services=[])

    case.runtime.set_workspace_active(WORKSPACE_A, True)
    monkeypatch.setattr(case.runtime, "_start", started)
    await case.runtime.apply_scope([binding], revision="first", workspace_id=WORKSPACE_A)
    accepted = case.owner.snapshot(workspace_id=WORKSPACE_A)
    uri = accepted.entries[0].display_uri

    async def stopped(_key, slot, _window):
        # 旧进程停止期间说明仍可读取；显式重启不能使静态来源短暂失效。
        assert case.owner.snapshot(workspace_id=WORKSPACE_A) == accepted
        result = await case.owner.navigate(ResourceNavigationRequest(uri=uri, operation="read"),
                                           workspace_id=WORKSPACE_A)
        assert result.content is not None and "BODY" in result.content
        slot.state = "stopped"

    monkeypatch.setattr(case.runtime, "_stop", stopped)
    request = RestartPluginRequest(
        gateway_id=GATEWAY, workspace_id=WORKSPACE_A, package_id=binding.package_id,
        package_version=binding.package_version, plugin_id=binding.plugin_id, revision="first",
        expected_instance_id=case.runtime.slots[case.runtime.key(binding)].receipt.instance_id, operation_id="restart",
    )
    status = await case.runtime.apply_binding(binding, revision="first", restart=request, parameters={})
    assert status["state"] == "ready"
    assert case.owner.snapshot(workspace_id=WORKSPACE_A) == accepted


async def test_adopted_parameters_are_rehydrated_from_owner_without_restarting(
    skill_case: SkillCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = skill_case
    binding = case.install("proof.adopt", code=True)
    from app.core.config_sources import config_revision

    values: dict[str, JsonValue] = {"label": "owner-only-value"}
    record = _ProcessRecord(binding=binding, revision="before-handoff",
        parameters_revision=config_revision({"parameters": values}), process_id=1,
        created_at=1.0, instance_id="same-instance", base_url="http://127.0.0.1:12345", token="private")
    path = case.runtime._record(case.runtime.key(binding))
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_private(path, record.model_dump_json(), sync_file=False, sync_directory=False)
    assert "owner-only-value" not in path.read_text()

    async def adopted(original: _ProcessRecord) -> PluginSlot:
        slot = PluginSlot(original.binding, original.revision, case.runtime.declaration(original.binding),
                          case.runtime.gateway_id, package_digest=None, state="ready")
        slot.parameters_revision = original.parameters_revision
        return slot

    async def unexpected_start(*_args):
        pytest.fail("同参数的原 owner 交付不应重启已接管实例")

    monkeypatch.setattr(case.runtime, "_adopt", adopted)
    monkeypatch.setattr(case.runtime, "_start", unexpected_start)
    await case.runtime.adopt()
    original = case.runtime.slots[case.runtime.key(binding)]
    assert original.parameters == {}
    # 本例只验证接管表示与交付比较；schema 候选已由真实产品参数用例覆盖。
    await case.runtime.apply_binding(binding, revision="after-handoff", parameters=values)
    assert case.runtime.slots[case.runtime.key(binding)] is original
    assert original.parameters == values and original.revision == "after-handoff"


async def test_cancelled_read_holds_package_until_real_io_finishes_and_disable_revokes_result(
    skill_case: SkillCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = skill_case
    binding = case.install("proof.read")
    await case.runtime.apply_scope([binding], revision="first", workspace_id=WORKSPACE_A)
    uri = case.owner.snapshot(workspace_id=WORKSPACE_A).entries[0].display_uri
    entered, release = Event(), Event()
    original = ResourceNavigation.navigate_sync

    def blocked_read(self, *args, **kwargs):
        entered.set()
        if not release.wait(3):
            raise TimeoutError("测试没有释放实际文件读取")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ResourceNavigation, "navigate_sync", blocked_read)
    task = asyncio.create_task(case.owner.navigate(ResourceNavigationRequest(uri=uri, operation="read"),
                                                   workspace_id=WORKSPACE_A))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert case.owner.read_references("proof.read", "1.0.0")
        task.cancel()
        await case.runtime.apply_scope([binding.model_copy(update={"enabled": False})],
                                       revision="disabled", workspace_id=WORKSPACE_A)
        assert case.owner.snapshot(workspace_id=WORKSPACE_A).entries == ()
        assert case.owner.snapshot(workspace_id=WORKSPACE_A).plugins == ()
        assert case.owner.read_references("proof.read", "1.0.0")
        with pytest.raises(ResourceUriResolveError, match="未开启"):
            await case.owner.navigate(ResourceNavigationRequest(uri=uri, operation="read"), workspace_id=WORKSPACE_A)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert case.owner.read_references("proof.read", "1.0.0") == []
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_remote_user_files_are_independent_of_source_selection_plugins_and_network(skill_case: SkillCase):
    case = skill_case
    remote = "gateway_" + "b" * 32
    root = case.root / "remote/skills"
    path = root / "remote-guide/SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nname: remote-guide\ndescription: Remote\n---\nremote body\n")
    local_binding = case.install("proof.local")
    remote_binding = case.install("proof.remote")
    await case.runtime.apply_scope([local_binding], revision="local", workspace_id=WORKSPACE_A)
    downloaded: list[str] = []

    def fetch(request: httpx.Request) -> httpx.Response:
        downloaded.append(str(request.url))
        return httpx.Response(200, text="---\nname: network\ndescription: Network\n---\nnetwork body\n")

    config = SkillSourceConfig.model_validate({
        "id": "network", "name": "network", "updates": {"mode": "manual"},
        "fetch": {"protocol": "http", "url": "https://example.invalid/skill"},
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(fetch)) as client:
        owner = GatewaySkillSourceOwner(gateway_id=remote, skills_root=root, sources=(config,), external_http_client=client)
        async with owner.lifespan():
            first = await owner.wait_for_user_publication(GatewaySkillPublicationRequest())
            owner.publish_plugin_bindings([remote_binding], case.packages, workspace_id=remote_binding.workspace_id)
            owner.bind_user_skills(gateway_id="gateway_" + "c" * 32, generation="to-c")
            own = owner.user_snapshot()
            assert [entry.name for entry in own.entries] == ["remote-guide"]
            assert "workspace_id" not in own.model_dump()
            unchanged = await owner.wait_for_user_publication(GatewaySkillPublicationRequest(
                after_cursor=first.cursor, wait_ms=1,
            ))
            assert not unchanged.changed and unchanged.revision == own.revision
            case.owner.bind_user_skills(gateway_id=remote, generation="to-b")
            assert case.owner.accept_user_skills(own, generation="to-b")
            first_workspace = case.owner.snapshot(workspace_id=WORKSPACE_A)
            second_workspace = case.owner.snapshot(workspace_id=WORKSPACE_B)
            assert first_workspace.entries[0] == second_workspace.entries[0] == own.entries[0]
            assert first_workspace.entries[1].plugin.package_id == local_binding.package_id
            assert first_workspace.plugins[0].package_id == local_binding.package_id
            assert len(first_workspace.entries) == 2 and not second_workspace.plugins
            assert second_workspace.entries == own.entries
            retained = owner.snapshot(workspace_id=WORKSPACE_A).entries
            assert [entry.name for entry in retained] == ["network", "demo"]
            for foreign in retained:
                forged = own.model_copy(update={"entries": (foreign,)})
                with pytest.raises(ValueError, match="插件或网络来源"):
                    case.owner.accept_user_skills(forged, generation="to-b")
            assert case.owner.snapshot(workspace_id=WORKSPACE_A) == first_workspace
            # 互选只交换自有文件；原网络来源与该工作区插件在接收及停用后不变。
            local_file = case.root / "home/skills/local-guide/SKILL.md"
            local_file.parent.mkdir(parents=True)
            local_file.write_text("---\nname: local-guide\ndescription: Local\n---\nlocal body\n")
            await case.owner.refresh()
            owner.bind_user_skills(gateway_id=GATEWAY, generation="to-a")
            assert owner.accept_user_skills(case.owner.user_snapshot(), generation="to-a")
            local_entry, = case.owner.user_snapshot().entries
            assert local_entry.name == "local-guide"
            assert owner.snapshot(workspace_id=WORKSPACE_A).entries == (local_entry, *retained)
            assert owner.snapshot(workspace_id=WORKSPACE_B).entries == (local_entry, retained[0])
            owner.bind_user_skills(gateway_id=None, generation="off")
            assert owner.snapshot(workspace_id=WORKSPACE_A).entries == retained
            assert downloaded == ["https://example.invalid/skill"]
