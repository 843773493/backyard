"""SessionSubtreeDeleteService 子树删除流测试（OpenSpec 8.1-B，R14）。

覆盖：完整流（mark 整树 deleting → 逐 session fence CAS + 物理隔离 →
finish 全树 tombstone）、单 Session 同协议、幂等（同 key 重入）、恢复
（deleting 未 drain / drain 中途 / finish 前崩溃）、冲突（同 key 异
root、子树含 deleting、mark CAS 漂移）、abort、空 folder root、
.deleting/ 目标冲突 fail closed、fence fail closed、并发同 key 收敛。
只使用 tmp_path，不触碰真实工作区。
"""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.core.session_subtree_delete as deletion
from app.core.session_catalog_store import (
    SessionCatalogNode,
    SessionCatalogStore,
    SourceRetainedByForkError,
    SourceRetentionOperationPendingError,
    SubtreeDeleteRecord,
)
from app.core.session_control_store import SessionControlStore
from app.core.session_lifecycle_gate import SessionLifecycleGate
from app.core.session_subtree_delete import (
    SessionSubtreeDeleteService,
    SubtreeDeleteResult,
)
from app.services.orchestration.session_stop import SessionStopService
from tests.support.canonical_id_at import session_id_at, thread_id_at
from tests.support.graph_binding import TEST_THREAD_GRAPH_BINDING

WORKSPACE_ID = "ws-delete"

_MOMENT = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
_DATE_DIR = "2026/06/01"
_DELETING_DIR_NAME = ".deleting"


def make_node_id() -> str:
    """生成满足 UUIDv7 位 profile 的节点 ID（folder 与 session 同形）。"""
    # id 内嵌时间 MUST 与 sessions/2026/06/01 分桶同日（§4.1）。
    return session_id_at(_MOMENT)


def make_thread_id() -> str:
    return thread_id_at(_MOMENT)


def build_session_directory(
    directory: Path,
    main_thread_id: str,
    created_at: datetime,
) -> None:
    """按 R12/R13 相同形态构造物理 session 目录（session.json + control DB）。"""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "session.json").write_text("{}\n", encoding="utf-8")
    control = SessionControlStore(directory / "session-control.sqlite")
    try:
        control.initialize_main_thread(
            main_thread_id, created_at, TEST_THREAD_GRAPH_BINDING,
            agent_id="default", model_plan_id="default",
        )
        control.initialize_fence("active", 1)
    finally:
        control.close()


def create_physical_session(
    store: SessionCatalogStore,
    sessions_root: Path,
    *,
    parent_node_id: str | None,
    display_name: str = "会话",
) -> SessionCatalogNode:
    """创建 catalog session 节点并放置物理日期桶目录（fence=(active,1)）。"""
    session_id = make_node_id()
    locator = f"sessions/{_DATE_DIR}/{session_id}"
    node = store.create_session_node(
        session_id,
        WORKSPACE_ID,
        parent_node_id,
        display_name,
        _MOMENT,
        locator,
        make_thread_id(),
    )
    build_session_directory(
        sessions_root / _DATE_DIR / session_id,
        node.main_thread_id,
        _MOMENT,
    )
    return node


def date_bucket_dir(sessions_root: Path, locator: str) -> Path:
    return sessions_root / locator[len("sessions/") :]


def manually_drain_session(
    sessions_root: Path,
    store: SessionCatalogStore,
    *,
    key: str,
    session_id: str,
    locator: str,
) -> None:
    """用公开 API 复现单 session drain（模拟上次运行的已持久化进度）。"""
    source = date_bucket_dir(sessions_root, locator)
    control = SessionControlStore(source / "session-control.sqlite")
    try:
        assert control.cas_fence_transition(1, "deleting") is True
    finally:
        control.close()
    target = sessions_root / _DELETING_DIR_NAME / key / session_id
    target.parent.mkdir(parents=True, exist_ok=True)
    os.rename(source, target)
    store.record_drain_progress(key, session_id)


def prepare_and_mark(
    store: SessionCatalogStore,
    *,
    key: str,
    root_node_id: str,
) -> SubtreeDeleteRecord:
    """测试辅助：直接在 store 建 preparing record 并 mark 整树 deleting。"""
    store.create_or_get_subtree_delete_record(
        idempotency_key=key,
        workspace_id=WORKSPACE_ID,
        root_node_id=root_node_id,
    )
    store.mark_subtree_deleting(key)
    return store.get_subtree_delete_record(key)


@dataclass
class DeleteTree:
    """嵌套删除树 + 子树外对照 session：

    root(folder)
    ├── session_s1（session）
    │   └── session_s2（session）
    ├── folder_inner（folder）
    │   └── session_s3（session）
    └── outsider（session，子树外对照）
    """

    root: str
    session_s1: SessionCatalogNode
    session_s2: SessionCatalogNode
    folder_inner: str
    session_s3: SessionCatalogNode
    outsider: SessionCatalogNode

    @property
    def subtree_session_ids(self) -> list[str]:
        return [
            self.session_s1.node_id,
            self.session_s2.node_id,
            self.session_s3.node_id,
        ]

    @property
    def subtree_node_ids(self) -> list[str]:
        return [
            self.root,
            self.folder_inner,
            *self.subtree_session_ids,
        ]


@pytest.fixture
def sessions_root(tmp_path: Path) -> Path:
    return tmp_path / ".boxteam" / "sessions"


@pytest.fixture
def store(tmp_path: Path, sessions_root: Path) -> SessionCatalogStore:
    catalog = SessionCatalogStore(
        tmp_path / ".boxteam" / "navigation" / "session-catalog.sqlite",
        sessions_root,
    )
    yield catalog
    catalog.close()


@pytest.fixture
def service(
    store: SessionCatalogStore, sessions_root: Path
) -> SessionSubtreeDeleteService:
    return SessionSubtreeDeleteService(
        store=store,
        sessions_root=sessions_root,
        workspace_id=WORKSPACE_ID,
    )


@pytest.fixture
def tree(store: SessionCatalogStore, sessions_root: Path) -> DeleteTree:
    root = store.create_folder(make_node_id(), WORKSPACE_ID, None, "删除根")
    session_s1 = create_physical_session(
        store, sessions_root, parent_node_id=root.node_id, display_name="会话1"
    )
    session_s2 = create_physical_session(
        store,
        sessions_root,
        parent_node_id=session_s1.node_id,
        display_name="会话2",
    )
    folder_inner = store.create_folder(
        make_node_id(), WORKSPACE_ID, root.node_id, "内层文件夹"
    )
    session_s3 = create_physical_session(
        store,
        sessions_root,
        parent_node_id=folder_inner.node_id,
        display_name="会话3",
    )
    outsider = create_physical_session(
        store, sessions_root, parent_node_id=None, display_name="子树外"
    )
    return DeleteTree(
        root=root.node_id,
        session_s1=session_s1,
        session_s2=session_s2,
        folder_inner=folder_inner.node_id,
        session_s3=session_s3,
        outsider=outsider,
    )


# ----------------------------------------------------------------------
# 完整流
# ----------------------------------------------------------------------


@pytest.mark.parametrize("source_index", [0, 1, 2])
@pytest.mark.parametrize("claim_state", ["preparing", "active"])
async def test_descendant_pin_blocks_folder_delete_before_any_session_drain(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
    source_index: int,
    claim_state: str,
) -> None:
    """任一深度的后代 pin 都阻断整个 Folder，不能先关闭别的 Session。"""
    source = (tree.session_s1, tree.session_s2, tree.session_s3)[source_index]
    claim_id = "descendant-pin"
    before = {node_id: store.get_node(node_id) for node_id in tree.subtree_node_ids}
    claim = store.create_or_get_fork_retention_claim(
        claim_id=claim_id, workspace_id=WORKSPACE_ID,
        source_session_id=source.node_id, target_session_id=tree.outsider.node_id,
        source_lifecycle_generation=1,
    )
    if claim_state == "active":
        claim = store.activate_fork_retention_claim(claim_id, expected_generation=1)
    drained: list[str] = []

    async def record_drain(session_id: str) -> None:
        drained.append(session_id)

    service.set_session_drain_callback(record_drain)
    error_type = (
        SourceRetainedByForkError if claim_state == "active"
        else SourceRetentionOperationPendingError
    )
    with pytest.raises(error_type) as caught:
        await service.delete(idempotency_key="folder-pin", root_node_id=tree.root)

    assert caught.value.source_session_id == source.node_id
    assert caught.value.claim_id == claim_id
    assert caught.value.target_session_id == tree.outsider.node_id
    assert drained == []
    assert {node_id: store.get_node(node_id) for node_id in before} == before
    record = store.get_subtree_delete_record("folder-pin")
    assert record.state == "aborted"
    assert record.drained_session_ids == ()
    assert {item.node_id: item.revision for item in record.frozen_node_ids} == {
        node_id: node.revision for node_id, node in before.items()
    }
    assert record.frozen_session_locators == {
        node_id: node.storage_relative_locator for node_id, node in before.items()
        if node.kind == "session"
    }
    assert store.get_fork_retention_claim(claim_id) == claim
    for node in (tree.session_s1, tree.session_s2, tree.session_s3, tree.outsider):
        directory = date_bucket_dir(sessions_root, node.storage_relative_locator)
        assert directory.is_dir()
        control = SessionControlStore(directory / "session-control.sqlite", read_only=True)
        try:
            assert control.get_fence() == ("active", 1)
        finally:
            control.close()
    assert not (sessions_root / _DELETING_DIR_NAME / "folder-pin").exists()


async def test_released_descendant_pin_allows_complete_folder_delete(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    tree: DeleteTree,
) -> None:
    """显式释放后才能重试整树删除，树外 fork 目标不受影响。"""
    store.create_or_get_fork_retention_claim(
        claim_id="released-descendant-pin", workspace_id=WORKSPACE_ID,
        source_session_id=tree.session_s3.node_id,
        target_session_id=tree.outsider.node_id, source_lifecycle_generation=1,
    )
    store.activate_fork_retention_claim("released-descendant-pin", expected_generation=1)
    released = store.release_fork_retention_claim("released-descendant-pin", "target-release")
    result = await service.delete(idempotency_key="folder-released-pin", root_node_id=tree.root)
    assert result.record_state == "completed"
    assert set(result.drained_session_ids) == set(tree.subtree_session_ids)
    for node_id in tree.subtree_node_ids:
        with pytest.raises(KeyError):
            store.get_node(node_id)
    assert store.get_node(tree.outsider.node_id) == tree.outsider
    assert store.get_fork_retention_claim("released-descendant-pin") == released


@pytest.mark.parametrize("source_index", [0, 1, 2])
async def test_folder_catalog_delete_rejects_descendant_pin_with_active_local_fences(
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
    source_index: int,
) -> None:
    """catalog 已整树 deleting 即拒绝 claim，不等待各 Session local fence。"""
    source = (tree.session_s1, tree.session_s2, tree.session_s3)[source_index]
    store.create_or_get_subtree_delete_record(
        idempotency_key="folder-delete-first", workspace_id=WORKSPACE_ID,
        root_node_id=tree.root,
    )
    store.mark_subtree_deleting("folder-delete-first")
    before = {node_id: store.get_node(node_id) for node_id in tree.subtree_node_ids}
    record = store.get_subtree_delete_record("folder-delete-first")
    directory = date_bucket_dir(sessions_root, source.storage_relative_locator)
    control = SessionControlStore(directory / "session-control.sqlite", read_only=True)
    try:
        assert control.get_fence() == ("active", 1)
        with pytest.raises(RuntimeError, match="零副作用失败"):
            store.create_or_get_fork_retention_claim(
                claim_id="late-descendant-pin", workspace_id=WORKSPACE_ID,
                source_session_id=source.node_id,
                target_session_id=tree.outsider.node_id, source_lifecycle_generation=1,
            )
        assert control.get_fence() == ("active", 1)
        assert control.list_non_terminal_leases() == ()
    finally:
        control.close()
    with pytest.raises(KeyError):
        store.get_fork_retention_claim("late-descendant-pin")
    assert store.list_pinned_claims_for_source(source.node_id) == []
    assert store.get_subtree_delete_record("folder-delete-first") == record
    assert {node_id: store.get_node(node_id) for node_id in before} == before
    assert all(node.state == "deleting" for node in before.values())


async def test_delete_full_flow_tombstones_and_isolates(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    result = await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    assert result.record_state == "completed"
    assert result.root_node_id == tree.root
    assert result.frozen_node_ids == tuple(sorted(tree.subtree_node_ids))
    # drain 按冻结顺序（node_id 排序）进行
    assert result.drained_session_ids == tuple(sorted(tree.subtree_session_ids))
    # finish：整树 tombstone（行删除）
    for node_id in tree.subtree_node_ids:
        with pytest.raises(KeyError):
            store.get_node(node_id)
    # 逐 session fence CAS：隔离目录内 fence == (deleting, 2)
    for session_node in (
        tree.session_s1,
        tree.session_s2,
        tree.session_s3,
    ):
        session_id = session_node.node_id
        isolated = sessions_root / _DELETING_DIR_NAME / "del-key-1" / session_id
        assert isolated.is_dir()
        # 物理内容随目录整体隔离（session.json 保留）
        assert (isolated / "session.json").is_file()
        # 源日期桶目录已不在
        assert not date_bucket_dir(
            sessions_root, session_node.storage_relative_locator
        ).exists()
        control = SessionControlStore(isolated / "session-control.sqlite")
        try:
            assert control.get_fence() == ("deleting", 2)
        finally:
            control.close()
    record = store.get_subtree_delete_record("del-key-1")
    assert record.state == "completed"
    assert record.abort_reason is None


async def test_drain_phase_precedes_retention_wait_on_existing_session_gate(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧操作持 Session gate 时，排空观察先到达，fence 与隔离仍等待。"""
    node = create_physical_session(store, sessions_root, parent_node_id=None)
    source = date_bucket_dir(sessions_root, node.storage_relative_locator)
    key = "del-key-retention-wait"
    gate = SessionLifecycleGate(sessions_root)
    observed, retention_started = asyncio.Event(), asyncio.Event()

    async def observe(operation_id: str, phase: str, **_details: object) -> None:
        if operation_id == key and phase == f"deletion.drain_waiting/{node.node_id}":
            observed.set()

    async def release_retention(session_id: str) -> None:
        assert session_id == node.node_id
        retention_started.set()
        async with gate.exclusive(session_id):
            assert source.is_dir()

    monkeypatch.setattr("app.core.session_subtree_delete.observe_phase", observe)
    service.set_fork_retention_release_callback(release_retention)
    async with asyncio.TaskGroup() as tasks, gate.exclusive(node.node_id):
        deleting = tasks.create_task(service.delete(
            idempotency_key=key, root_node_id=node.node_id,
        ))
        await asyncio.wait_for(observed.wait(), timeout=2)
        await asyncio.wait_for(retention_started.wait(), timeout=2)
        assert not deleting.done()
        assert store.get_subtree_delete_record(key).state == "deleting"
        assert source.is_dir()
        control = SessionControlStore(source / "session-control.sqlite")
        try:
            assert control.get_fence() == ("active", 1)
        finally:
            control.close()
        assert not (sessions_root / _DELETING_DIR_NAME / key / node.node_id).exists()
    assert deleting.result().record_state == "completed"
    assert not source.exists()


async def test_runtime_drain_failure_blocks_physical_isolation(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    """运行时 owner 未收敛时，删除必须停在 deleting 且保留源目录。"""
    calls: list[str] = []

    async def reject_drain(session_id: str) -> None:
        calls.append(session_id)
        raise RuntimeError("Node 调试实例无法核实终态")

    service.set_session_drain_callback(reject_drain)
    record = store.create_or_get_subtree_delete_record(
        idempotency_key="del-key-runtime-blocked",
        workspace_id=WORKSPACE_ID,
        root_node_id=tree.root,
    )
    first_session = min(record.frozen_session_locators)
    source = date_bucket_dir(
        sessions_root, record.frozen_session_locators[first_session]
    )

    with pytest.raises(RuntimeError, match="无法核实终态"):
        await service.delete(
            idempotency_key="del-key-runtime-blocked",
            root_node_id=tree.root,
        )

    assert calls == [first_session]
    assert source.is_dir()
    assert not (
        sessions_root / _DELETING_DIR_NAME / "del-key-runtime-blocked" / first_session
    ).exists()
    assert store.get_subtree_delete_record("del-key-runtime-blocked").state == (
        "deleting"
    )
    assert (
        store.get_subtree_delete_record("del-key-runtime-blocked").drained_session_ids
        == ()
    )


async def test_composite_drain_retries_only_undrained_session(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    """资源复合回调失败后，重试不重复已完成 session 的资源收敛。"""
    record = prepare_and_mark(store, key="del-key-composite", root_node_id=tree.root)
    ordered = sorted(record.frozen_session_locators)
    first, second = ordered[:2]
    events: list[tuple[str, str]] = []
    fail_session_id = second

    async def composite_drain(session_id: str) -> None:
        events.append(("node_debug", session_id))
        await asyncio.sleep(0)
        events.append(("resources", session_id))
        if session_id == fail_session_id:
            raise RuntimeError(f"资源清理失败: {session_id}")

    service.set_session_drain_callback(composite_drain)

    with pytest.raises(RuntimeError, match="资源清理失败"):
        await asyncio.wait_for(
            service.delete(
                idempotency_key="del-key-composite",
                root_node_id=tree.root,
            ),
            timeout=2,
        )

    assert store.get_subtree_delete_record("del-key-composite").drained_session_ids == (
        first,
    )
    assert events == [
        ("node_debug", first),
        ("resources", first),
        ("node_debug", second),
        ("resources", second),
    ]
    assert (sessions_root / _DELETING_DIR_NAME / "del-key-composite" / first).is_dir()

    fail_session_id = ""
    result = await asyncio.wait_for(
        service.delete(
            idempotency_key="del-key-composite",
            root_node_id=tree.root,
        ),
        timeout=2,
    )

    assert result.record_state == "completed"
    assert events == [
        ("node_debug", first),
        ("resources", first),
        ("node_debug", second),
        ("resources", second),
        ("node_debug", second),
        ("resources", second),
        ("node_debug", ordered[2]),
        ("resources", ordered[2]),
    ]
    assert result.drained_session_ids == tuple(ordered)


async def test_resource_cleanup_reads_deleting_session_before_physical_isolation(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    """资源清理在 catalog deleting 后、fence/rename 前读取仍存在的源目录。"""
    record = prepare_and_mark(
        store,
        key="del-key-resource-order",
        root_node_id=tree.root,
    )
    events: list[tuple[str, str]] = []

    class ObservingSessionService:
        async def get(self, session_id: str) -> object:
            node = store.get_node(session_id)
            assert node.state == "deleting"
            source = date_bucket_dir(
                sessions_root,
                record.frozen_session_locators[session_id],
            )
            assert source.is_dir()
            events.append(("resource_get", session_id))
            return object()

    class ObservingJobService:
        async def stop_session_jobs(self, session_id: str) -> None:
            events.append(("jobs", session_id))

    class ObservingProviderRegistry:
        async def cleanup_session(self, session_id: str, *, policy, thread_id=None) -> dict[str, int]:
            events.append(("providers", session_id))
            return {}

    resource_service = SessionStopService(
        sessions=ObservingSessionService(), jobs=ObservingJobService(),
        resources=ObservingProviderRegistry(), interrupt=None, policy=None,
        debug=SimpleNamespace(drain_session=AsyncMock()),
        drain_collaboration=AsyncMock(), pause_goal=AsyncMock(), close_runtime=AsyncMock(), holders=(), advancement_changed=lambda: None, pause_persistent_tasks=AsyncMock(), resume_execution=AsyncMock(),
    )

    async def composite_drain(session_id: str) -> None:
        events.append(("node_debug", session_id))
        await resource_service.drain_for_deletion(session_id)
        events.append(("resource_done", session_id))

    service.set_session_drain_callback(composite_drain)
    result = await asyncio.wait_for(
        service.delete(
            idempotency_key="del-key-resource-order",
            root_node_id=tree.root,
        ),
        timeout=2,
    )

    ordered = sorted(record.frozen_session_locators)
    assert result.record_state == "completed"
    assert events == [
        event
        for session_id in ordered
        for event in (
            ("node_debug", session_id),
            ("resource_get", session_id),
            ("jobs", session_id),
            ("providers", session_id),
            ("resource_done", session_id),
        )
    ]
    for session_id in ordered:
        source = date_bucket_dir(
            sessions_root,
            record.frozen_session_locators[session_id],
        )
        assert not source.exists()
        assert (
            sessions_root / _DELETING_DIR_NAME / "del-key-resource-order" / session_id
        ).is_dir()


async def test_delete_leaves_outside_subtree_untouched(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    outsider = tree.outsider
    node = store.get_node(outsider.node_id)
    assert node.state == "active"
    assert date_bucket_dir(sessions_root, outsider.storage_relative_locator).is_dir()
    control = SessionControlStore(
        date_bucket_dir(sessions_root, outsider.storage_relative_locator)
        / "session-control.sqlite"
    )
    try:
        assert control.get_fence() == ("active", 1)
    finally:
        control.close()


async def test_delete_single_session_uses_same_protocol(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    result = await service.delete(
        idempotency_key="del-key-1", root_node_id=tree.session_s2.node_id
    )
    assert result.record_state == "completed"
    assert result.frozen_node_ids == (tree.session_s2.node_id,)
    assert result.drained_session_ids == (tree.session_s2.node_id,)
    with pytest.raises(KeyError):
        store.get_node(tree.session_s2.node_id)
    isolated = (
        sessions_root / _DELETING_DIR_NAME / "del-key-1" / tree.session_s2.node_id
    )
    assert isolated.is_dir()
    control = SessionControlStore(isolated / "session-control.sqlite")
    try:
        assert control.get_fence() == ("deleting", 2)
    finally:
        control.close()
    # 父 session 未受影响
    assert store.get_node(tree.session_s1.node_id).state == "active"


async def test_delete_empty_folder_root_completes_without_drain(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
) -> None:
    root_id = store.create_folder(
        make_node_id(), WORKSPACE_ID, None, "空文件夹"
    ).node_id
    result = await service.delete(idempotency_key="del-key-1", root_node_id=root_id)
    assert result.record_state == "completed"
    assert result.frozen_node_ids == (root_id,)
    assert result.drained_session_ids == ()
    with pytest.raises(KeyError):
        store.get_node(root_id)
    # 无 drain 需要：隔离区未创建
    assert not (sessions_root / _DELETING_DIR_NAME / "del-key-1").exists()


# ----------------------------------------------------------------------
# 幂等与冲突
# ----------------------------------------------------------------------


async def test_delete_idempotent_same_key_returns_same_result(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    first = await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    second = await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    assert second == first
    assert second.record_state == "completed"
    rows = store.connection.execute(
        "SELECT COUNT(*) FROM subtree_delete_records"
    ).fetchone()
    assert int(rows[0]) == 1
    # tombstone 不变、隔离目录不被触碰重建
    for node_id in tree.subtree_node_ids:
        with pytest.raises(KeyError):
            store.get_node(node_id)
    assert (
        sessions_root / _DELETING_DIR_NAME / "del-key-1" / tree.session_s1.node_id
    ).is_dir()


async def test_delete_same_key_different_root_rejected(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    tree: DeleteTree,
) -> None:
    await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    with pytest.raises(RuntimeError, match="冲突"):
        await service.delete(
            idempotency_key="del-key-1",
            root_node_id=tree.outsider.node_id,
        )
    # 原 record 与 tombstone 结果不受影响
    assert store.get_subtree_delete_record("del-key-1").state == "completed"


async def test_delete_rejects_subtree_containing_deleting_node(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    tree: DeleteTree,
) -> None:
    store.set_node_state(tree.session_s2.node_id, "deleting")
    with pytest.raises(RuntimeError, match="非 active"):
        await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    with pytest.raises(KeyError):
        store.get_subtree_delete_record("del-key-1")
    # 子树未被 mark
    assert store.get_node(tree.root).state == "active"


async def test_delete_mark_cas_failure_keeps_subtree_active(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    tree: DeleteTree,
) -> None:
    # 冻结后 rename 子树内节点（revision 漂移），再走 service delete
    store.create_or_get_subtree_delete_record(
        idempotency_key="del-key-1",
        workspace_id=WORKSPACE_ID,
        root_node_id=tree.root,
    )
    store.rename_node(tree.session_s1.node_id, "漂移")
    with pytest.raises(RuntimeError, match="漂移"):
        await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    # mark 事务回滚保整树 active；service owner 明确终结已漂移的 journal。
    for node_id in tree.subtree_node_ids:
        assert store.get_node(node_id).state == "active"
    record = store.get_subtree_delete_record("del-key-1")
    assert record.state == "aborted"
    assert record.abort_reason is not None and "revision 已漂移" in record.abort_reason
    with pytest.raises(RuntimeError, match="已中止"):
        await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)


async def test_delete_missing_root_raises_keyerror(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        await service.delete(idempotency_key="del-key-1", root_node_id=make_node_id())
    with pytest.raises(KeyError):
        store.get_subtree_delete_record("del-key-1")


@pytest.mark.parametrize("key", ["", "a/b", "a\\b", "..", ".", "嵌\x00入"])
async def test_delete_unsafe_idempotency_key_rejected(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    tree: DeleteTree,
    key: str,
) -> None:
    with pytest.raises(ValueError, match="idempotency_key"):
        await service.delete(idempotency_key=key, root_node_id=tree.root)
    if key:
        with pytest.raises(KeyError):
            store.get_subtree_delete_record(key)


# ----------------------------------------------------------------------
# mark 后的部分可见性（唯一逻辑可见性关闭点）
# ----------------------------------------------------------------------


async def test_failed_drain_keeps_whole_subtree_deleting(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    # 破坏第一个（冻结序）session 的控制库 → drain fail closed，
    # 但 mark 已提交：整棵子树必须保持 deleting，不出现部分 active
    record = store.create_or_get_subtree_delete_record(
        idempotency_key="del-key-1",
        workspace_id=WORKSPACE_ID,
        root_node_id=tree.root,
    )
    first_session = min(record.frozen_session_locators)
    (
        date_bucket_dir(sessions_root, record.frozen_session_locators[first_session])
        / "session-control.sqlite"
    ).unlink()
    with pytest.raises(RuntimeError, match="缺少") as caught:
        await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    assert first_session in str(caught.value)
    assert "artifact=session-control" in str(caught.value)
    assert str(sessions_root) not in str(caught.value)
    for node_id in tree.subtree_node_ids:
        assert store.get_node(node_id).state == "deleting"
    assert store.get_subtree_delete_record("del-key-1").state == "deleting"


@pytest.mark.parametrize("failure_stage", ["mkdir", "rename", "fsync-target", "fsync-parent", "fsync-source"])
async def test_isolation_io_failure_keeps_safe_diagnostic_and_original_recovery(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    record = store.create_or_get_subtree_delete_record(
        idempotency_key="del-key-1", workspace_id=WORKSPACE_ID, root_node_id=tree.root,
    )
    session_id = min(record.frozen_session_locators)
    source = date_bucket_dir(sessions_root, record.frozen_session_locators[session_id])
    target = sessions_root / _DELETING_DIR_NAME / "del-key-1" / session_id
    original = (source / "session.json").read_bytes()
    injected = PermissionError(errno.EACCES, f"private: {source} -> {target}", str(source))
    native_mkdir = Path.mkdir
    native_rename = os.rename
    native_fsync = deletion._fsync_directory

    def denied_mkdir(path: Path, *args, **kwargs) -> None:
        if path == target.parent:
            raise injected
        native_mkdir(path, *args, **kwargs)

    def denied_rename(old, new, *args, **kwargs) -> None:
        if old == source:
            raise injected
        native_rename(old, new, *args, **kwargs)

    fsync_target = {
        "fsync-target": target.parent,
        "fsync-parent": target.parent.parent,
        "fsync-source": source.parent,
    }.get(failure_stage)

    def denied_fsync(path: Path) -> None:
        if path == fsync_target:
            raise injected
        native_fsync(path)

    recovery_barriers: list[Path] = []

    def observed_fsync(path: Path) -> None:
        recovery_barriers.append(path)
        native_fsync(path)

    with monkeypatch.context() as patch:
        if failure_stage == "mkdir":
            patch.setattr(Path, "mkdir", denied_mkdir)
        elif failure_stage == "rename":
            patch.setattr(os, "rename", denied_rename)
        else:
            patch.setattr(deletion, "_fsync_directory", denied_fsync)
        expected_type = RuntimeError if failure_stage == "rename" else PermissionError
        with pytest.raises(expected_type) as caught:
            await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
        if failure_stage.startswith("fsync"):
            # 持续失败时恢复不得因目标已存在而绕过 barrier、补记进度。
            with pytest.raises(PermissionError):
                await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
            assert store.get_subtree_delete_record("del-key-1").drained_session_ids == ()
    message = str(caught.value)
    assert session_id in message and "operation_id=del-key-1" in message
    assert "artifact=session-directory" in message
    assert "errno=13" in message and "private:" not in message
    assert str(sessions_root) not in message
    assert caught.value.__cause__ is injected
    if isinstance(caught.value, OSError):
        assert caught.value.errno == errno.EACCES
    moved = failure_stage.startswith("fsync")
    assert source.exists() is not moved
    assert target.exists() is moved
    assert ((target if moved else source) / "session.json").read_bytes() == original
    failed = store.get_subtree_delete_record("del-key-1")
    assert failed.state == "deleting" and failed.drained_session_ids == ()
    assert all(store.get_node(node_id).state == "deleting" for node_id in tree.subtree_node_ids)

    with monkeypatch.context() as patch:
        patch.setattr(deletion, "_fsync_directory", observed_fsync)
        result = await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    assert recovery_barriers[:3] == [target.parent, target.parent.parent, source.parent]
    assert result.record_state == "completed"
    assert (target / "session.json").read_bytes() == original
    for node_id in tree.subtree_node_ids:
        with pytest.raises(KeyError):
            store.get_node(node_id)
    assert store.get_node(tree.outsider.node_id).state == "active"


# ----------------------------------------------------------------------
# 恢复：三个崩溃窗口
# ----------------------------------------------------------------------


async def test_recovery_deleting_not_drained_resumes_drain(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    # 崩溃点：mark 已提交、drain 未开始 → 重入从 drain 继续
    prepare_and_mark(store, key="del-key-1", root_node_id=tree.root)
    for node_id in tree.subtree_node_ids:
        assert store.get_node(node_id).state == "deleting"
    result = await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    assert result.record_state == "completed"
    for node_id in tree.subtree_node_ids:
        with pytest.raises(KeyError):
            store.get_node(node_id)


async def test_recovery_partial_drain_resumes_from_progress(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    record = prepare_and_mark(store, key="del-key-1", root_node_id=tree.root)
    ordered = sorted(record.frozen_session_locators)
    first, second = ordered[0], ordered[1]
    # 上次运行已隔离第一个 session 并持久化进度
    manually_drain_session(
        sessions_root,
        store,
        key="del-key-1",
        session_id=first,
        locator=record.frozen_session_locators[first],
    )
    # 第二个 session 的隔离目标被预置垃圾内容 → 本轮 drain fail closed
    junk = sessions_root / _DELETING_DIR_NAME / "del-key-1" / second
    junk.mkdir(parents=True)
    (junk / "junk.txt").write_text("垃圾", encoding="utf-8")
    with pytest.raises(RuntimeError, match="同时存在"):
        await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    assert store.get_subtree_delete_record("del-key-1").drained_session_ids == (first,)
    # 清理垃圾后重入：按 drained_session_ids 定点继续，不重做第一个
    shutil.rmtree(junk)
    result = await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    assert result.record_state == "completed"
    assert result.drained_session_ids == tuple(ordered)
    for node_id in tree.subtree_node_ids:
        with pytest.raises(KeyError):
            store.get_node(node_id)


async def test_recovery_crash_window_skips_drain_callback(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    """真实崩溃窗口（目录已隔离、进度未记）重入时不得重跑资源回调。

    隔离目标存在即证明上次的 drain 回调已成功返回（回调严格前于 fence
    CAS，fence 前于 rename）；此时源目录已消失，若仍重跑回调，回调内的
    目录解析会因缺失 fail closed，从而永久阻断崩溃恢复。
    """
    record = prepare_and_mark(store, key="del-key-1", root_node_id=tree.root)
    ordered = sorted(record.frozen_session_locators)
    isolated = ordered[0]
    # 复现崩溃：第一个 session 已 fence+rename，但进度未记录。
    source = date_bucket_dir(sessions_root, record.frozen_session_locators[isolated])
    control = SessionControlStore(source / "session-control.sqlite")
    try:
        assert control.cas_fence_transition(1, "deleting") is True
    finally:
        control.close()
    target = sessions_root / _DELETING_DIR_NAME / "del-key-1" / isolated
    target.parent.mkdir(parents=True, exist_ok=True)
    os.rename(source, target)
    assert store.get_subtree_delete_record("del-key-1").drained_session_ids == ()

    callback_calls: list[str] = []

    async def composite_drain(session_id: str) -> None:
        callback_calls.append(session_id)
        # 模拟生产回调读取源目录（已隔离则 fail closed）。
        if not date_bucket_dir(
            sessions_root, record.frozen_session_locators[session_id]
        ).is_dir():
            raise RuntimeError(f"会话物理目录缺失: {session_id}")

    service.set_session_drain_callback(composite_drain)
    result = await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)

    assert result.record_state == "completed"
    # 已隔离的 session 未重跑回调；其余未隔离的 session 正常回调。
    assert isolated not in callback_calls
    assert sorted(callback_calls) == ordered[1:]
    for node_id in tree.subtree_node_ids:
        with pytest.raises(KeyError):
            store.get_node(node_id)


async def test_recovery_finish_crash_completes_on_reentry(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    # 崩溃点：全部 session 已 drain、finish 未执行 → 重入直接 finish
    record = prepare_and_mark(store, key="del-key-1", root_node_id=tree.root)
    for session_id, locator in record.frozen_session_locators.items():
        manually_drain_session(
            sessions_root,
            store,
            key="del-key-1",
            session_id=session_id,
            locator=locator,
        )
    result = await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    assert result.record_state == "completed"
    for node_id in tree.subtree_node_ids:
        with pytest.raises(KeyError):
            store.get_node(node_id)


# ----------------------------------------------------------------------
# abort 语义
# ----------------------------------------------------------------------


async def test_mark_cas_rejection_aborts_preparing_record_and_keeps_nodes_active(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    tree: DeleteTree,
) -> None:
    store.create_or_get_subtree_delete_record(
        idempotency_key="del-key-1",
        workspace_id=WORKSPACE_ID,
        root_node_id=tree.root,
    )
    store.rename_node(tree.root, "并发修改后的根")

    with pytest.raises(RuntimeError, match="revision 已漂移"):
        await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)

    record = store.get_subtree_delete_record("del-key-1")
    assert record.state == "aborted"
    assert record.abort_reason is not None
    assert "revision 已漂移" in record.abort_reason
    for node_id in tree.subtree_node_ids:
        assert store.get_node(node_id).state == "active"


async def test_abort_mid_drain_keeps_nodes_and_isolated_dir(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    record = prepare_and_mark(store, key="del-key-1", root_node_id=tree.root)
    ordered = sorted(record.frozen_session_locators)
    manually_drain_session(
        sessions_root,
        store,
        key="del-key-1",
        session_id=ordered[0],
        locator=record.frozen_session_locators[ordered[0]],
    )
    store.abort_subtree_delete("del-key-1", "人工中止")
    # 节点保持 deleting（不回滚 active）、隔离目录保留
    for node_id in tree.subtree_node_ids:
        assert store.get_node(node_id).state == "deleting"
    assert (sessions_root / _DELETING_DIR_NAME / "del-key-1" / ordered[0]).is_dir()
    # 同 key 重入被拒（含 reason）
    with pytest.raises(RuntimeError, match="已中止"):
        await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)


async def test_abort_preparing_then_new_key_delete_succeeds(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    tree: DeleteTree,
) -> None:
    store.create_or_get_subtree_delete_record(
        idempotency_key="del-key-1",
        workspace_id=WORKSPACE_ID,
        root_node_id=tree.root,
    )
    store.abort_subtree_delete("del-key-1", "预检 blocker")
    with pytest.raises(RuntimeError, match="已中止"):
        await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    # 换新 key 重试：子树仍 active，可完整删除
    result = await service.delete(idempotency_key="del-key-2", root_node_id=tree.root)
    assert result.record_state == "completed"
    for node_id in tree.subtree_node_ids:
        with pytest.raises(KeyError):
            store.get_node(node_id)


# ----------------------------------------------------------------------
# .deleting/ 目标冲突与 fence fail closed
# ----------------------------------------------------------------------


async def test_delete_target_conflict_fail_closed(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    record = store.create_or_get_subtree_delete_record(
        idempotency_key="del-key-1",
        workspace_id=WORKSPACE_ID,
        root_node_id=tree.root,
    )
    first_session = min(record.frozen_session_locators)
    junk = sessions_root / _DELETING_DIR_NAME / "del-key-1" / first_session
    junk.mkdir(parents=True)
    (junk / "junk.txt").write_text("垃圾", encoding="utf-8")
    with pytest.raises(RuntimeError, match="同时存在"):
        await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    # fail closed：进度未记、目录未被覆盖
    assert store.get_subtree_delete_record("del-key-1").drained_session_ids == ()
    assert (junk / "junk.txt").is_file()


async def test_delete_fence_generation_mismatch_fail_closed(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    sessions_root: Path,
    tree: DeleteTree,
) -> None:
    record = store.create_or_get_subtree_delete_record(
        idempotency_key="del-key-1",
        workspace_id=WORKSPACE_ID,
        root_node_id=tree.root,
    )
    first_session = min(record.frozen_session_locators)
    locator = record.frozen_session_locators[first_session]
    control_path = date_bucket_dir(sessions_root, locator) / "session-control.sqlite"
    connection = sqlite3.connect(control_path)
    try:
        connection.execute("UPDATE lifecycle_fence SET generation = 5")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(RuntimeError, match="generation 不符"):
        await service.delete(idempotency_key="del-key-1", root_node_id=tree.root)
    # fail closed：源目录仍在原位、进度未记
    assert date_bucket_dir(sessions_root, locator).is_dir()
    assert store.get_subtree_delete_record("del-key-1").drained_session_ids == ()


# ----------------------------------------------------------------------
# 并发同 key 收敛
# ----------------------------------------------------------------------


async def test_concurrent_same_key_serializes_to_same_result(
    service: SessionSubtreeDeleteService,
    store: SessionCatalogStore,
    tree: DeleteTree,
) -> None:
    first, second = await asyncio.gather(
        service.delete(idempotency_key="del-key-1", root_node_id=tree.root),
        service.delete(idempotency_key="del-key-1", root_node_id=tree.root),
    )
    assert first == second
    assert first.record_state == "completed"
    rows = store.connection.execute(
        "SELECT COUNT(*) FROM subtree_delete_records"
    ).fetchone()
    assert int(rows[0]) == 1
    for node_id in tree.subtree_node_ids:
        with pytest.raises(KeyError):
            store.get_node(node_id)


# ----------------------------------------------------------------------
# 服务构造与入参
# ----------------------------------------------------------------------


def test_service_rejects_sessions_root_mismatch(
    store: SessionCatalogStore, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="不一致"):
        SessionSubtreeDeleteService(
            store=store,
            sessions_root=tmp_path / "other" / "sessions",
            workspace_id=WORKSPACE_ID,
        )


def test_service_rejects_empty_workspace(
    store: SessionCatalogStore, sessions_root: Path
) -> None:
    with pytest.raises(ValueError, match="workspace_id"):
        SessionSubtreeDeleteService(
            store=store,
            sessions_root=sessions_root,
            workspace_id="",
        )


def test_service_rejects_non_path_sessions_root(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(TypeError, match="Path"):
        SessionSubtreeDeleteService(
            store=store,
            sessions_root="not-a-path",  # type: ignore[arg-type]
            workspace_id=WORKSPACE_ID,
        )


async def test_service_default_gate_creates_own_gate(
    store: SessionCatalogStore, sessions_root: Path, tree: DeleteTree
) -> None:
    service = SessionSubtreeDeleteService(
        store=store,
        sessions_root=sessions_root,
        workspace_id=WORKSPACE_ID,
    )
    result: SubtreeDeleteResult = await service.delete(
        idempotency_key="del-key-1", root_node_id=tree.root
    )
    assert result.record_state == "completed"


async def test_key_lock_pool_is_bounded_and_stable_per_key(service) -> None:
    """子树删除服务的 per-key 锁必须是固定上界且同 key 恒定命中。"""
    for index in range(5000):
        service._key_lock("del-" + str(index))
    assert len(service._key_locks) <= 64
    assert service._key_lock("del-shared") is service._key_lock("del-shared")


async def test_key_lock_serializes_same_key(service) -> None:
    """同 key 的临界区仍严格互斥（并发峰值恒为 1）。"""
    lock = service._key_lock("del-shared")
    concurrent = 0
    peak = 0

    async def worker() -> None:
        nonlocal concurrent, peak
        async with lock:
            concurrent += 1
            peak = max(peak, concurrent)
            await asyncio.sleep(0.01)
            concurrent -= 1

    await asyncio.gather(*(worker() for _ in range(20)))
    assert peak == 1
