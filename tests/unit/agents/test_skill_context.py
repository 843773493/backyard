"""WorkspaceSkillsMiddleware 的目录展示与事件驱动上下文来源消费测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage

from app.agents.skill_catalog import (
    build_workspace_skill_catalog,
)
from app.agents.skill_context import (
    WorkspaceSkillsMiddleware,
)
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import sha256_jcs
from app.services.infrastructure.resource_platform.registry.context_source_reactor import (
    ContextSourceReactor,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)
from tests.unit.services.infrastructure.rollout_context.conftest import source_seal_case

__all__ = ["source_seal_case"]

SKILL_NAME = "demo"


def _write_skill(workspace: Path, body: str) -> Path:
    skill_path = workspace / ".bkyd" / "skills" / SKILL_NAME / "SKILL.md"
    skill_path.parent.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(
        "---\n"
        f"name: {SKILL_NAME}\n"
        "description: 事件驱动测试 Skill\n"
        "---\n"
        f"{body}",
        encoding="utf-8",
    )
    return skill_path


class _CountingRegistry(WorkspaceFileResourceRegistry):
    """统计权威快照读取次数，用来证明请求路径不再遍历轮询。"""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.snapshot_reads = 0

    def snapshot(self, uri: str):
        self.snapshot_reads += 1
        return super().snapshot(uri)


def _build_middleware(tmp_path: Path, source_seal_case):
    workspace = tmp_path / "workspace"
    _write_skill(workspace, "demo v1\n")
    watch_service = WorkspaceFileWatchService(workspace_root=workspace)
    registry = _CountingRegistry(
        workspace_root=workspace,
        watch_service=watch_service,
        project_root=tmp_path,
    )
    manager = source_seal_case.manager()
    lifetime_scope = LifetimeScope("test-agent")
    reactor = ContextSourceReactor(
        sources=registry,
        context_sources=manager,
        lifetime_scope=lifetime_scope,
        reactor_id="test-middleware",
    )
    # D1:metadata 只来自 ResourceRegistry 发布的 immutable SkillCatalog
    # revision;middleware 不再持有 backend 或任何 skill 挂载。
    catalog = build_workspace_skill_catalog(
        workspace,
        registry=ResourceRegistry(),
        file_registry=registry,
        project_root=tmp_path,
    )
    middleware = WorkspaceSkillsMiddleware(
        catalog=catalog,
        context_source_manager=manager,
        source_registry=registry,
        context_source_reactor=reactor,
    )
    skill_uri = catalog.entries[0].display_uri
    return middleware, registry, manager, reactor, lifetime_scope, watch_service, skill_uri


@pytest.mark.asyncio
async def test_model_request_consumes_event_driven_observation_only(
    tmp_path: Path, source_seal_case,
) -> None:
    middleware, registry, manager, _reactor, lifetime_scope, watch_service, skill_uri = (
        _build_middleware(tmp_path, source_seal_case)
    )
    initialization_reads = registry.snapshot_reads
    reply = AIMessage(content="完成")
    request = ModelRequest(model=FakeMessagesListChatModel(responses=[reply]), messages=[])
    response = ModelResponse(result=[reply])

    def handle(actual):
        assert actual is request
        assert manager.pending_observation_count() == 0
        return response

    async def async_handle(actual):
        return handle(actual)

    assert type(middleware).before_model is AgentMiddleware.before_model
    assert type(middleware).abefore_model is AgentMiddleware.abefore_model
    try:
        # before_agent 消费已发布 metadata、注册来源并
        # 标记首次观察；该阶段是会话初始化边界，不属于请求路径轮询。
        assert middleware.before_agent({}, None, {}) is not None
        assert manager.pending_observation_count() == 1
        # middleware 仅登记 Skill；AGENTS 交给真实 activation/Saver 边界消费。
        assert all(descriptor.source_kind != "workspace_agents" for descriptor in manager.descriptors())
        assert registry.snapshot_reads == initialization_reads

        # 模型调用 skill_load：从冻结 SkillCatalog binding 激活正文并进入
        # tracked 模式；工具路径零 registry/磁盘读取。
        receipt = manager.load_skill(SKILL_NAME, mode="tracked")
        assert receipt.tracked is True
        assert receipt.display_uri == skill_uri
        reads_after_load = registry.snapshot_reads

        assert middleware.wrap_model_call(request, handle) is response
        first = manager.prepare_pending()
        assert first is not None
        first_delta = next(delta for delta in first.deltas if delta.source_id == "skill:demo")
        assert "demo v1" in first_delta.content and first_delta.source_kind == "skill"
        # 每个来源只读一次内存快照，保证 revision 与正文一致；
        # skill_load 本身零读取（正文来自冻结 binding）。
        assert reads_after_load == initialization_reads
        assert registry.snapshot_reads == reads_after_load + 1
        selected = ToolSetSnapshot(
            selection_revision=sha256_jcs({"skill_load": True}),
            tools=({"name": "skill_load", "parameters": {"type": "object"}},),
            policy_keys=("skill_catalog",),
        )
        receipt, binding = source_seal_case.seal(manager, tool_set=selected)
        assert receipt.deltas == first.deltas
        (ref, block), = [(ref, block) for frame in binding.prefix.state.frames
                        if frame.role == "user" and frame.source_protocol is not None
                        for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
                        if ref.source_identity == "skill:demo"]
        assert block.body == first_delta.content
        assert ref.source_revision == first_delta.revision
        assert manager.prepare_pending() is None
        reads_after_first = registry.snapshot_reads

        # 没有来源事件时不再读取任何来源快照。
        assert await middleware.awrap_model_call(request, async_handle) is response
        assert registry.snapshot_reads == reads_after_first

        # 来源变化：watcher 侧定点刷新发布轻量事件，下一次请求才消费。
        _write_skill(tmp_path / "workspace", "demo v2\n")
        registry.refresh(skill_uri)
        assert registry.snapshot_reads == reads_after_first
        assert await middleware.awrap_model_call(request, async_handle) is response
        second = manager.prepare_pending()
        assert second is not None
        second_delta = next(delta for delta in second.deltas if delta.source_id == "skill:demo")
        assert "demo v2" in second_delta.content and "-demo v1" in second_delta.content
        assert registry.snapshot_reads == reads_after_first + 1
        receipt, second_binding = source_seal_case.seal(manager, tool_set=selected)
        assert receipt.deltas == second.deltas
        block, = [block for frame in second_binding.prefix.state.frames
                  if frame.role == "user" and frame.source_protocol is not None
                  for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
                  if ref.source_identity == "skill:demo" and ref.source_revision == second_delta.revision]
        assert block.body == second_delta.content
        assert manager.prepare_pending() is None
        reads_after_second = registry.snapshot_reads

        # 事件已经消费完毕，后续请求保持零快照读取。
        assert middleware.wrap_model_call(request, handle) is response
        assert registry.snapshot_reads == reads_after_second

        await lifetime_scope.close()
        assert registry.observation_channel.subscriber_ids == ()
    finally:
        await watch_service.shutdown()


@pytest.mark.asyncio
async def test_async_observation_failure_leaves_later_sources_queued(
    tmp_path: Path, source_seal_case, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = tmp_path / "workspace" / ".bkyd" / "skills" / "other" / "SKILL.md"
    other.parent.mkdir(parents=True)
    other.write_text("---\nname: other\ndescription: 第二个来源\n---\nother\n", encoding="utf-8")
    middleware, registry, manager, reactor, scope, watcher, _uri = _build_middleware(tmp_path, source_seal_case)
    try:
        middleware.before_agent({}, None, {})
        for name in (SKILL_NAME, "other"):
            assert manager.load_skill(name, mode="tracked").tracked
        reactor.sync_sources()
        assert manager.pending_observation_count() == 2
        before = registry.snapshot_reads
        attempted = []

        def reject(source_id, content, *, revision):
            attempted.append(source_id)
            raise RuntimeError("首条观察失败")

        async def unexpected_handler(request):
            pytest.fail("来源观察失败后不应派发模型请求")

        request = ModelRequest(model=FakeMessagesListChatModel(responses=[]), messages=[])
        with monkeypatch.context() as patch:
            patch.setattr(manager, "observe", reject)
            with pytest.raises(RuntimeError, match="首条观察失败"):
                await middleware.awrap_model_call(request, unexpected_handler)
        assert len(attempted) == 1
        assert registry.snapshot_reads == before + 1
        assert manager.pending_observation_count() == 1
        remaining = manager.next_pending_observation()
        assert remaining is not None
        assert {remaining.source_id, attempted[0]} == {"skill:demo", "skill:other"}
    finally:
        await scope.close()
        await watcher.shutdown()


@pytest.mark.asyncio
async def test_unregistered_source_is_rejected_before_body_consumption(
    tmp_path: Path, source_seal_case,
) -> None:
    """未登记来源必须显式失败；来源种类由 typed descriptor 声明。"""
    middleware, _registry, manager, _reactor, scope, watch_service, _uri = (
        _build_middleware(tmp_path, source_seal_case)
    )
    try:
        middleware.before_agent({}, None, {})
        before = manager.prepare_pending()
        with pytest.raises(RuntimeError, match="观察来源缺少 descriptor: source_id=mystery:1"):
            middleware._source_body("mystery:1", "正文")
        assert manager.prepare_pending() == before
        assert middleware._source_body("skill:demo", "---\nname: demo\ndescription: 已知技能\n---\n已知正文") == "已知正文"
        descriptors = {descriptor.source_id: descriptor for descriptor in manager.descriptors()}
        assert descriptors["skill:demo"].source_kind == "skill"
        await scope.close()
    finally:
        await watch_service.shutdown()


def test_workspace_skills_prompt_keeps_custom_tools_out_of_skill_list(
    tmp_path,
    monkeypatch,
    source_seal_case,
):
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "backyard-home"))
    skill_dir = tmp_path / ".bkyd" / "skills" / "test-tool-2"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: test-tool-2\n"
        "description: Test skill for custom validation.\n"
        "allowed-tools: test_tool_2\n"
        "---\n"
        "# Test\n"
        "调用 `test_tool_2`。\n",
        encoding="utf-8",
    )
    catalog = build_workspace_skill_catalog(
        tmp_path,
        registry=ResourceRegistry(),
        file_registry=WorkspaceFileResourceRegistry(
            workspace_root=tmp_path,
            watch_service=WorkspaceFileWatchService(workspace_root=tmp_path),
        ),
    )
    manager = source_seal_case.manager()
    middleware = WorkspaceSkillsMiddleware(catalog=catalog, context_source_manager=manager)
    middleware.before_agent({}, None, {})
    source, = [
        item for item in manager.prepare_sources().sources
        if item.descriptor.source_id == "instruction:skill-catalog"
    ]
    assert "- **test-tool-2**: Test skill for custom validation." in source.content
    assert "/.bkyd/skills/test-tool-2/SKILL.md" not in source.content
    assert "匹配后调用" not in source.content
    assert "test_tool_2" not in source.content
    # allowed_tools 已按 4.2 从 Skill context contract 移除。
    assert all(
        "allowed_tools" not in view
        for view in [entry.metadata_view() for entry in catalog.entries]
    )
