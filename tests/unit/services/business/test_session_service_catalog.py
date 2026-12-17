"""SessionService 在 SQLite catalog authority 下的换源冒烟测试。

8.2-切片3b-1 的 §2.1 换源目标态验证：title/parent_session_id 从 resolver
读、manifest 剥离三键、marker 回读 session_id、逻辑移动签名。工作区从完整只读
fixture 复制到测试文件镜像输出目录。
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from app.core.exceptions import NotFoundError
from app.core.identifier import create_prefixed_id
from app.core.path_utils import (
    get_session_creation_service,
    get_session_path_resolver,
)
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.business.session_navigation.operations_service import (
    local_navigation_scope,
)
from app.services.business.session_navigation.service import SessionCatalogService
from app.services.business.session_service import SessionService
from app.services.infrastructure.session_trace.store import TraceEventStore
from tests.support.session_navigation.catalog_intents import (
    create_catalog_intent,
    submit_catalog_intent,
)
from tests.unit.core.catalog_workspace_helper import build_catalog_workspace
from tests.unit.services.business.session_service_test_support import (
    SessionServiceConfigStub,
    prepare_session_test_workspace,
)

WORKSPACE_ID = "00000000-0000-4000-8000-000000000001"
async def _submit_catalog_intent(
    catalog: SessionCatalogService,
    kind: Literal["rename_node", "move_node", "delete_folder"],
    *,
    target_node_id: str,
    name: str | None = None,
    parent_node_id: str | None = None,
    recursive: bool = False,
):
    intent = create_catalog_intent(
        catalog,
        kind,
        target_node_id=target_node_id,
        name=name,
        parent_node_id=parent_node_id,
        recursive=recursive,
    )
    receipt = await submit_catalog_intent(catalog, intent)
    assert receipt.state == "committed", receipt.error_detail
    return receipt


@pytest.fixture()
def session_config_service() -> SessionServiceConfigStub:
    return SessionServiceConfigStub()


@pytest.fixture()
def catalog_service(
    request: pytest.FixtureRequest,
    session_config_service: SessionServiceConfigStub,
) -> tuple[SessionService, object]:
    """直构新链 + SessionService 注入（不经环境变量开关）。"""
    context, workspace_fixture_root, _ = prepare_session_test_workspace(
        test_file=Path(request.node.path),
        node_id=request.node.nodeid,
        template_items=(),
    )
    workspace = build_catalog_workspace(workspace_fixture_root, workspace_id=WORKSPACE_ID)
    sessions_dir = workspace.sessions_root
    service = SessionService(
        config_service=session_config_service,
        trace_event_store=TraceEventStore(sessions_dir=sessions_dir),
        workspace_id=WORKSPACE_ID,
        path_resolver=workspace.resolver,
        creation_service=workspace.creation_service,

    )
    try:
        yield service, workspace
    finally:
        workspace.close()
        context.close()


@pytest.fixture()
def factory_resolver(
    request: pytest.FixtureRequest,
    session_config_service: SessionServiceConfigStub,
):
    """经 path_utils 唯一 catalog 工厂取得 resolver 的冒烟入口。"""
    context, _, workspace_root = prepare_session_test_workspace(
        test_file=Path(request.node.path),
        node_id=request.node.nodeid,
        template_items=(),
    )
    sessions_root = workspace_root / ".boxteam" / "sessions"
    resolver = get_session_path_resolver(sessions_root)
    assert isinstance(resolver, SessionCatalogPathResolver)
    from app.core.workspace_identity import load_or_create_workspace_id

    workspace_id = load_or_create_workspace_id(workspace_root)
    service = SessionService(
        config_service=session_config_service,
        trace_event_store=TraceEventStore(sessions_dir=sessions_root),
        workspace_id=workspace_id,
        path_resolver=resolver,
        creation_service=get_session_creation_service(sessions_root),

    )
    try:
        yield service, resolver, workspace_id
    finally:
        resolver.catalog_store.close()
        context.close()


@pytest.mark.asyncio
async def test_create_and_get_reads_title_and_parent_from_resolver(
    catalog_service,
) -> None:
    service, workspace = catalog_service

    parent = await service.create(SessionCreateRequest(title="父会话"))
    # R25：child thread 是 owner Session 内的 durable thread；导航子会话
    # 用普通 Session + move 验证 title/parent 换源与 manifest 剥离口径。
    child = await service.create(SessionCreateRequest(title="委派子会话"))
    child_catalog = SessionCatalogService(session_service=service)
    await _submit_catalog_intent(
        child_catalog,
        "move_node",
        target_node_id=child.session_id,
        parent_node_id=parent.session_id,
    )

    # 创建走 marker 回读：真实 session_id 即软件分配 ID（ses_ 前缀）。
    assert parent.session_id.startswith("ses_")
    assert child.session_id.startswith("ses_")
    assert child.session_id != parent.session_id

    # 换源：get 的 title 来自 catalog display_name，parent 由父链派生。
    got_parent = await service.get(parent.session_id)
    got_child = await service.get(child.session_id)
    assert got_parent.title == "父会话"
    assert got_child.parent_session_id == parent.session_id
    assert got_child.kind == "normal"

    # 剥离口径：manifest 不含 title/title_source/parent_session_id。
    manifest = workspace.manifest(child.session_id)
    assert "title" not in manifest
    assert "title_source" not in manifest
    assert "parent_session_id" not in manifest
    assert set(manifest) == {"session_id", "workspace_id", "created_at"}
    assert workspace.node(child.session_id).session_kind == "normal"

    # child thread 列表读 owner control store：普通 Session 无控制库 →
    # 空列表（delegated child Session manifest 不再参与投影）。
    async with service.session_read_admission(parent.session_id):
        threads = await service.list_child_threads(parent.session_id)
    assert threads.total == 0
    assert threads.items == []


@pytest.mark.asyncio
async def test_context_fork_creation_record_facade_is_typed_and_abortable(
    catalog_service,
) -> None:
    service, _ = catalog_service
    source = await service.create(SessionCreateRequest(title="来源会话"))

    record = await service.prepare_context_fork(
        idempotency_key="context-fork-recovery",
        title="准备中的分叉",
        agent_id="default",
        parent_session_id=None,
        context_source_session_id=source.session_id,
    )
    assert record.state == "preparing"
    assert record.display_name == "准备中的分叉"
    assert record.purpose == "context_fork"
    assert service.list_preparing_creation_records(
        purpose="context_fork"
    ) == [record]

    aborted = await service.abort_prepared_context_fork(record, "恢复清理")
    assert aborted.state == "aborted"
    assert service.list_preparing_creation_records(
        purpose="context_fork"
    ) == []


@pytest.mark.asyncio
async def test_rename_updates_catalog_name_and_strips_manifest(
    catalog_service,
) -> None:
    service, workspace = catalog_service
    session = await service.create(SessionCreateRequest(title="原名"))
    sibling = await service.create(SessionCreateRequest(title="新名"))

    catalog = SessionCatalogService(session_service=service)
    await _submit_catalog_intent(
        catalog,
        "rename_node",
        target_node_id=session.session_id,
        name="新名",
    )
    updated = await service.get(session.session_id)

    assert updated.title == "新名"
    assert updated.title_source == "user"
    assert (await service.get(sibling.session_id)).title == updated.title
    # 权威显示名已进 catalog。
    assert workspace.node(session.session_id).name == "新名"
    # manifest 保持剥离形态（不再回写 title）。
    assert "title" not in workspace.manifest(session.session_id)


@pytest.mark.asyncio
async def test_auto_title_command_updates_sqlite_title_source(
    catalog_service,
) -> None:
    service, workspace = catalog_service
    session = await service.create(SessionCreateRequest())
    sibling = await service.create(SessionCreateRequest(title="由首条消息生成"))
    workspace.create_folder("由首条消息生成")
    catalog = SessionCatalogService(session_service=service)

    await catalog.operations.start()
    try:
        operation_id = create_prefixed_id("op")
        await catalog.enqueue_auto_title(
            session.session_id,
            operation_id=operation_id,
            expected_revision=catalog.operations.node_revision(session.session_id),
            expected_title=session.title,
            title="由首条消息生成",
            fork_creation_key=None,
        )
        receipt = await catalog.operations.await_terminal(operation_id, local_navigation_scope(catalog.workspace_id))
    finally:
        await catalog.operations.stop()

    assert receipt.state == "committed"
    result = await service.get(session.session_id)
    assert result.title == "由首条消息生成"
    assert result.title_source == "auto"
    assert (await service.get(sibling.session_id)).title_source == "user"
    assert workspace.node(session.session_id).title_source == "auto"
    manifest = workspace.manifest(session.session_id)
    assert "title_source" not in manifest


@pytest.mark.asyncio
async def test_move_session_uses_logical_relocation(catalog_service) -> None:
    """逻辑移动唯一路径：catalog 父关系变更，物理目录与 manifest 字节不变。"""
    service, workspace = catalog_service
    parent = await service.create(SessionCreateRequest(title="父会话"))
    session = await service.create(SessionCreateRequest(title="待移动"))
    await service.create(SessionCreateRequest(title=session.title, folder_id=parent.session_id))
    manifest_before = workspace.manifest(session.session_id)
    session_dir = workspace.session_dir(session.session_id)
    catalog = SessionCatalogService(session_service=service)

    await _submit_catalog_intent(
        catalog,
        "move_node",
        target_node_id=session.session_id,
        parent_node_id=parent.session_id,
    )

    assert (await service.get(session.session_id)).parent_session_id == (
        parent.session_id
    )
    assert workspace.session_dir(session.session_id) == session_dir
    assert workspace.manifest(session.session_id) == manifest_before

    # 解绑回根：仍走同一逻辑移动路径。旧物理语义（context_fork 降级改
    # manifest）已被 design §9 明确删除，这里显式断言不再降级。
    await _submit_catalog_intent(
        catalog,
        "move_node",
        target_node_id=session.session_id,
        parent_node_id=None,
    )
    assert (await service.get(session.session_id)).parent_session_id is None


@pytest.mark.asyncio
async def test_list_projects_resolver_titles(catalog_service) -> None:
    service, _ = catalog_service
    await service.create(SessionCreateRequest(title="会话甲"))
    await service.create(SessionCreateRequest(title="会话乙"))

    result = await service.list()

    assert {item.title for item in result.items} == {"会话甲", "会话乙"}


@pytest.mark.asyncio
async def test_factory_wired_service_end_to_end(factory_resolver) -> None:
    """经 path_utils 工厂 + 容器同款接线的全链路冒烟。"""
    service, resolver, workspace_id = factory_resolver

    session = await service.create(SessionCreateRequest(title="工厂会话"))
    got = await service.get(session.session_id)

    assert isinstance(resolver, SessionCatalogPathResolver)
    assert got.title == "工厂会话"
    assert got.workspace_id == workspace_id
    assert got.thread_id
    selection = await service.thread_selection(got.session_id, got.thread_id)
    assert selection.model_plan_id


# ----------------------------------------------------------------------
# get() 的 parent 派生：folder 间接场景（R16 审查 M6 补锁定）
#
# 变异敏感点：get() 的 parent_session_id 沿权威索引父链游走到最近
# 「会话」祖先（_nearest_session_ancestor_in_projection），folder 不得
# 成为 parent_session_id，无会话祖先时为 None。若变异为直接返回
# node.parent_node_id（R16 审查 M6），以下用例必须失败。
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_parent_derivation_none_for_session_in_root_folder(
    catalog_service,
) -> None:
    """场景 1：folder 直接挂根 + 会话在 folder 内 → parent_session_id 为 None。

    folder 不是会话，不得成为 parent_session_id（变异直接取
    node.parent_node_id 时本用例得到 folder_id，必须失败）。
    """
    service, workspace = catalog_service

    folder_id = workspace.create_folder("根目录")
    session_id = await workspace.create_session("目录内会话", parent=folder_id)

    got = await service.get(session_id)

    assert got.parent_session_id is None
    assert got.title == "目录内会话"


@pytest.mark.asyncio
async def test_get_parent_derivation_walks_to_session_ancestor_through_folders(
    catalog_service,
) -> None:
    """场景 2：锚点会话 > folderA > folderB > 会话，且 folderA 内另有会话。

    深层会话跨两层 folder 游走到最近会话祖先：parent 是链顶锚点会话，
    而非直接父节点 folderB_id / folderA_id，也非 folderA 内的兄弟会话
    （folderA 内有另一会话是派生不得被带偏的干扰项）。
    """
    service, workspace = catalog_service

    anchor_id = await workspace.create_session("锚点会话")
    folder_a_id = workspace.create_folder("目录A", parent=anchor_id)
    sibling_id = await workspace.create_session("目录A内会话", parent=folder_a_id)
    folder_b_id = workspace.create_folder("目录B", parent=folder_a_id)
    deep_id = await workspace.create_session("深层会话", parent=folder_b_id)

    got_deep = await service.get(deep_id)
    got_sibling = await service.get(sibling_id)
    got_anchor = await service.get(anchor_id)

    # 深层会话：最近会话祖先是锚点会话（而非 folderB_id）。
    assert got_deep.parent_session_id == anchor_id
    assert got_deep.parent_session_id != folder_b_id
    # 一层 folder 内的会话同样派生到锚点会话（而非兄弟会话）。
    assert got_sibling.parent_session_id == anchor_id
    # 锚点会话自身挂根，无会话祖先。
    assert got_anchor.parent_session_id is None


@pytest.mark.asyncio
async def test_get_parent_derivation_none_without_session_ancestor(
    catalog_service,
) -> None:
    """场景 3：folderA > folderB > 会话、folderA 内另有会话、全链无会话祖先。

    父链上没有任何会话祖先时 parent_session_id 为 None：同在 folderA 内
    的兄弟会话不是祖先，不得被派生为 parent（锁定派生只沿父链游走，
    不取索引中「最近」的任何会话）。
    """
    service, workspace = catalog_service

    folder_a_id = workspace.create_folder("目录A")
    sibling_id = await workspace.create_session("目录A内会话", parent=folder_a_id)
    folder_b_id = workspace.create_folder("目录B", parent=folder_a_id)
    deep_id = await workspace.create_session("深层会话", parent=folder_b_id)

    got_deep = await service.get(deep_id)
    got_sibling = await service.get(sibling_id)

    assert got_deep.parent_session_id is None
    assert got_deep.parent_session_id != folder_b_id
    assert got_sibling.parent_session_id is None


@pytest.mark.asyncio
async def test_get_derives_parent_without_full_catalog_bfs(
    catalog_service,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单会话读取的工作量与目录规模无关，不得触发全 catalog BFS。

    §10.3：会话目录 tree 的成功路径退出全量重算。``get()`` 原先经
    ``_authoritative_navigation_projection`` 对每个会话做一次全表
    ``list_nodes()`` BFS，``_snapshot`` 的 N 次 ``get()`` 因此退化成
    N×N 次全表扫描。改后 ``get()`` 只用按 ID 的单节点查询与父链上溯。
    把 ``list_nodes`` 换成致命报错即可锁定该契约：任何退回全量投影的
    实现都会立刻变红。
    """
    service, workspace = catalog_service

    anchor_id = await workspace.create_session("锚点会话")
    folder_a_id = workspace.create_folder("目录A", parent=anchor_id)
    folder_b_id = workspace.create_folder("目录B", parent=folder_a_id)
    deep_id = await workspace.create_session("深层会话", parent=folder_b_id)

    def _forbidden_list_nodes() -> object:
        raise AssertionError(
            "单会话读取不得触发全 catalog BFS（list_nodes）"
        )

    monkeypatch.setattr(
        workspace.resolver, "list_nodes", _forbidden_list_nodes
    )

    got = await service.get(deep_id)

    assert got.session_id == deep_id
    assert got.title == "深层会话"
    assert got.parent_session_id == anchor_id


@pytest.mark.asyncio
async def test_resolve_main_thread_reads_catalog_frozen_pointer(
    catalog_service,
) -> None:
    """普通 Session 入口的 main thread 必须来自 catalog 冻结指针。"""
    service, workspace = catalog_service

    session = await service.create(SessionCreateRequest(title="普通会话"))
    # 独立读 catalog 冻结行，避免与被测方法同源而自证。
    catalog_main_thread_id = workspace.store.get_node(
        session.session_id
    ).main_thread_id

    assert catalog_main_thread_id is not None
    assert catalog_main_thread_id.startswith("thr_")
    assert await service.resolve_main_thread(session.session_id) == (
        catalog_main_thread_id
    )
    # 不得用 session_id 冒充 thread_id。
    assert catalog_main_thread_id != session.session_id
    # get() 的响应投影与解析结果同口径，且不写回 manifest。
    got = await service.get(session.session_id)
    assert got.thread_id == catalog_main_thread_id
    assert "thread_id" not in workspace.manifest(session.session_id)


@pytest.mark.asyncio
async def test_resolve_main_thread_missing_session_is_not_found(
    catalog_service,
) -> None:
    """未知 session 必须显式 404，不返回伪造的 main thread 默认值。"""
    service, _ = catalog_service

    with pytest.raises(NotFoundError):
        await service.resolve_main_thread("ses_00000000000070008000000000000000")
