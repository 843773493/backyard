"""SessionCatalogPathResolver 新模型解析器测试（OpenSpec 8.2-切片3a，R15）。

覆盖：读方法（SQLite 直读投影、fail closed）、节点投影（folder path=None、
updated_at==created_at、name==display_name）、导航写（逻辑移动不搬磁盘）以及
删除适配（begin/finish 两阶段、单调用删除）。
只使用 tmp_path，不触碰真实工作区。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.identifier import create_prefixed_id, create_uuid_hex, validate_session_id
from app.core.session_catalog_resolver import (
    SessionCatalogFolderProjection,
    SessionCatalogPathResolver,
    SessionCatalogSessionProjection,
    SessionChildSummary,
)
from app.core.session_catalog_store import (
    SessionCatalogStore,
)
from app.core.session_catalog_store.creation_envelope import (
    compute_session_creation_preimage_hash,
    serialize_session_creation_metadata,
)
from app.core.session_control_store import (
    SessionControlSchemaVersionError,
    SessionControlStore,
)
from app.core.session_creation import SessionCreationService
from app.core.session_lifecycle_gate import NavigationTopologyGate
from app.core.session_subtree_delete import SessionSubtreeDeleteService
from tests.support.canonical_id_at import (
    session_id_for_name_at,
    thread_id_at,
    thread_id_for_name_at,
)
from tests.support.graph_binding import (
    TEST_THREAD_GRAPH_BINDING,
    TEST_THREAD_GRAPH_BINDING_JSON,
)

WORKSPACE_ID = "ws-resolver"

# thread 分桶日期 MUST 与 thread_id 内嵌时间同日（§4.3），固定桶测试共用此时刻。
JUNE_1 = datetime(2026, 6, 1, tzinfo=UTC)


# ----------------------------------------------------------------------
# 测试辅助
# ----------------------------------------------------------------------


def make_metadata(**overrides: object) -> dict[str, object]:
    """构造调用方 session_metadata（剥离 manifest 六字段闭集）。"""
    metadata: dict[str, object] = {
        "kind": "normal",
        "delegation": None,
        "current_agent_id": "default",
        "current_model_plan_id": "default_provider",
        "context_source_session_id": None,
    }
    metadata.update(overrides)
    return metadata


def make_node_id() -> str:
    """生成满足 UUIDv7 位 profile 的节点 ID（folder 与 session 同形）。"""
    return f"ses_{create_uuid_hex()}"


def make_thread_id() -> str:
    """生成满足 UUIDv7 位 profile 的 thread ID。"""
    return f"thr_{create_uuid_hex()}"


def read_manifest(directory: Path) -> dict[str, object]:
    return json.loads(
        (directory / "session.json").read_text(encoding="utf-8")
    )


def publish_child_thread(
    session_dir: Path,
    *,
    thread_id: str,
    created_at: datetime,
) -> Path:
    """用 R20 store API 发布最小 child，再创建其受检物理目录。"""
    control = SessionControlStore(session_dir / "session-control.sqlite")
    key = f"resolver-{thread_id}"
    try:
        control.create_or_get_thread_creation_record(
            idempotency_key=key,
            initial_state="idle",
            preimage_hash="a" * 64,
            graph_binding=TEST_THREAD_GRAPH_BINDING_JSON,
            capability_profile=json.dumps({}),
            created_at=created_at,
            thread_id=thread_id,
        )
        manifest = "{}"
        control.freeze_thread_creation_artifact_manifest(
            key,
            artifact_manifest=manifest,
            artifact_manifest_hash=hashlib.sha256(
                manifest.encode("utf-8")
            ).hexdigest(),
        )
        published = control.publish_thread_creation_record(key, session_id=session_dir.name)
        locator = published.final_relative_locator
    finally:
        control.close()
    thread_dir = session_dir / locator
    thread_dir.mkdir(parents=True)
    return thread_dir


def directory_fingerprint(directory: Path) -> tuple[int, bytes, list[str]]:
    """抓取目录不可动指纹（mtime、session.json 字节、条目名集）。"""
    manifest_bytes = (directory / "session.json").read_bytes()
    entries = sorted(entry.name for entry in directory.iterdir())
    return directory.stat().st_mtime_ns, manifest_bytes, entries


async def allocated_session(
    resolver: SessionCatalogPathResolver,
    *,
    title: str = "测试会话",
    parent_node_id: str | None = None,
    manifest_overrides: dict[str, object] | None = None,
) -> tuple[str, Path]:
    """通过唯一 ``SessionCreationService`` 创建一个测试会话。"""
    metadata = make_metadata(**(manifest_overrides or {}))
    service = SessionCreationService(
        store=resolver.catalog_store,
        sessions_root=resolver.sessions_root,
        workspace_id=WORKSPACE_ID,
        gate=NavigationTopologyGate(resolver.sessions_root),
    )
    record = await service.prepare(
        idempotency_key=f"resolver-test-{uuid.uuid4().hex}",
        title=title,
        purpose="normal",
        parent_node_id=parent_node_id,
        graph_binding=TEST_THREAD_GRAPH_BINDING,
        session_metadata=metadata,
    )
    result = await service.publish_prepared(record)
    return result.session_id, resolver.resolve_session_node(result.session_id)


async def build_catalog_tree(
    resolver: SessionCatalogPathResolver,
) -> dict[str, str]:
    """构造嵌套树：根folder F1{会话 S1{folder F2{会话 S2}}, 会话 S3}。"""
    f1 = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '团队').node_id)
    s1, _ = await allocated_session(
        resolver, title="根会话", parent_node_id=f1.node_id
    )
    f2 = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, s1, '子文件夹').node_id)
    s2, _ = await allocated_session(
        resolver,
        title="子会话",
        parent_node_id=f2.node_id,
    )
    s3, _ = await allocated_session(resolver, title="旁会话")
    return {
        "f1": f1.node_id,
        "s1": s1,
        "f2": f2.node_id,
        "s2": s2,
        "s3": s3,
    }


# ----------------------------------------------------------------------
# fixture
# ----------------------------------------------------------------------


@pytest.fixture
def sessions_root(tmp_path: Path) -> Path:
    # parent 即 .bkyd/ 根：orphaned 隔离区落位 .bkyd/orphaned/。
    return tmp_path / ".bkyd" / "sessions"


@pytest.fixture
def store(tmp_path: Path, sessions_root: Path) -> SessionCatalogStore:
    catalog = SessionCatalogStore(
        tmp_path / ".bkyd" / "navigation" / "session-catalog.sqlite",
        sessions_root,
    )
    yield catalog
    catalog.close()


@pytest.fixture
def delete_service(
    store: SessionCatalogStore, sessions_root: Path
) -> SessionSubtreeDeleteService:
    return SessionSubtreeDeleteService(
        store=store,
        sessions_root=sessions_root,
        workspace_id=WORKSPACE_ID,
        gate=NavigationTopologyGate(sessions_root),
    )


@pytest.fixture
def resolver(
    store: SessionCatalogStore,
    sessions_root: Path,
    delete_service: SessionSubtreeDeleteService,
) -> SessionCatalogPathResolver:
    return SessionCatalogPathResolver(
        store=store,
        sessions_root=sessions_root,
        workspace_id=WORKSPACE_ID,
        delete_service=delete_service,
    )


# ----------------------------------------------------------------------
# 构造与兼容属性
# ----------------------------------------------------------------------


class TestConstructor:
    def test_rejects_non_store(self, sessions_root: Path) -> None:
        with pytest.raises(TypeError, match="store 必须是"):
            SessionCatalogPathResolver(
                store=object(),  # type: ignore[arg-type]
                sessions_root=sessions_root,
                workspace_id=WORKSPACE_ID,
                delete_service=None,  # type: ignore[arg-type]
            )

    def test_rejects_sessions_root_mismatch(
        self,
        store: SessionCatalogStore,
        tmp_path: Path,
        delete_service: SessionSubtreeDeleteService,
    ) -> None:
        with pytest.raises(ValueError, match="sessions_root"):
            SessionCatalogPathResolver(
                store=store,
                sessions_root=tmp_path / "other" / "sessions",
                workspace_id=WORKSPACE_ID,
                delete_service=delete_service,
            )

    def test_rejects_empty_workspace_id(
        self,
        store: SessionCatalogStore,
        sessions_root: Path,
        delete_service: SessionSubtreeDeleteService,
    ) -> None:
        with pytest.raises(ValueError, match="workspace_id"):
            SessionCatalogPathResolver(
                store=store,
                sessions_root=sessions_root,
                workspace_id="",
                delete_service=delete_service,
            )

    def test_catalog_store_is_exposed_for_storage_operations(
        self, resolver: SessionCatalogPathResolver, store: SessionCatalogStore
    ) -> None:
        assert resolver.catalog_store is store
        assert resolver.sessions_root == store.sessions_root


class TestInitializeAndProperties:
    def test_initialize_passes_on_consistent_catalog(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '空目录').node_id)
        resolver.initialize()

    def test_initialize_fail_closed_on_cycle(
        self, resolver: SessionCatalogPathResolver, store: SessionCatalogStore
    ) -> None:
        # 注入父子环（先合法插入再 UPDATE 成环，绕过外键插入顺序）。
        store.connection.execute(
            "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, "
            "state, revision, workspace_id) "
            "VALUES ('ses_a', 'folder', NULL, 'a', 'active', 1, ?)",
            (WORKSPACE_ID,),
        )
        store.connection.execute(
            "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, "
            "state, revision, workspace_id) "
            "VALUES ('ses_b', 'folder', 'ses_a', 'b', 'active', 1, ?)",
            (WORKSPACE_ID,),
        )
        store.connection.execute(
            "UPDATE nodes SET parent_node_id = 'ses_b' WHERE node_id = 'ses_a'"
        )
        with pytest.raises(RuntimeError, match="循环"):
            resolver.initialize()

    def test_revision_tracks_node_changes_but_not_queue_writes(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        folder = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '目录').node_id)
        before = resolver.revision
        assert before == 1
        with resolver.catalog_store.write_transaction():
            pass
        assert resolver.revision == before
        resolver.get_node(resolver.catalog_store.rename_node(folder.node_id, '新名').node_id)
        assert resolver.revision == before + 1

    def test_list_nodes_reads_latest_catalog_projection(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        folder = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '目录').node_id)
        nodes = resolver.list_nodes()
        assert [node.node_id for node in nodes] == [folder.node_id]


# ----------------------------------------------------------------------
# 节点投影
# ----------------------------------------------------------------------


class TestProjection:
    @pytest.mark.asyncio
    async def test_session_projection_fields_complete(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, session_dir = await allocated_session(resolver)
        node = resolver.get_node(session_id)
        assert isinstance(node, SessionCatalogSessionProjection)
        assert node.node_id == session_id
        assert node.kind == "session"
        assert resolver.resolve_session_node(session_id) == session_dir
        assert node.storage_relative_path.endswith(session_id)
        assert node.name == "测试会话"
        assert node.parent_node_id is None
        assert node.created_at == node.updated_at
        assert node.created_at is not None and node.created_at.tzinfo is not None

    def test_folder_projection_path_is_none(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        folder = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '目录').node_id)
        node = resolver.get_node(folder.node_id)
        assert isinstance(node, SessionCatalogFolderProjection)
        assert node.kind == "folder"
        assert not hasattr(node, "path")
        assert not hasattr(node, "created_at")
        assert not hasattr(node, "storage_relative_path")
        assert node.name == "目录"

    @pytest.mark.asyncio
    async def test_list_nodes_sorted(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        ids = await build_catalog_tree(resolver)
        nodes = resolver.list_nodes()
        assert [node.node_id for node in nodes] == sorted(
            ids.values()
        )


# ----------------------------------------------------------------------
# 读方法
# ----------------------------------------------------------------------


class TestReadMethods:
    def test_get_node_missing_raises_key_error(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        with pytest.raises(KeyError):
            resolver.get_node(make_node_id())

    @pytest.mark.asyncio
    async def test_resolve_session_node_returns_bucket_dir(
        self, resolver: SessionCatalogPathResolver, sessions_root: Path
    ) -> None:
        session_id, session_dir = await allocated_session(resolver)
        resolved = resolver.resolve_session_node(session_id)
        assert resolved == session_dir
        assert resolved.is_relative_to(sessions_root)
        assert resolved.name == session_id  # 日期桶叶名 == session_id

    @pytest.mark.asyncio
    async def test_resolve_session_node_missing_dir_fail_closed(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, session_dir = await allocated_session(resolver)
        shutil.rmtree(session_dir)
        with pytest.raises(RuntimeError, match="缺失或不是普通目录"):
            resolver.resolve_session_node(session_id)

    def test_resolve_session_node_rejects_folder(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        folder = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '目录').node_id)
        with pytest.raises(RuntimeError, match="节点不是会话"):
            resolver.resolve_session_node(folder.node_id)

    @pytest.mark.asyncio
    async def test_resolve_session_node_for_runtime_matches_resolve(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, session_dir = await allocated_session(resolver)
        assert (
            resolver.resolve_session_node_for_runtime(session_id) == session_dir
        )

    @pytest.mark.asyncio
    async def test_resolve_thread_node_main_uses_catalog_thread_directory(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, session_dir = await allocated_session(resolver)
        main_thread_id = resolver.get_node(session_id)
        assert main_thread_id.kind == "session"
        catalog_main_thread_id = str(
            store_main_thread_id(resolver, session_id)
        )
        assert (
            resolver.resolve_thread_node(session_id, catalog_main_thread_id)
            == session_dir / "threads" / catalog_main_thread_id
        )
        for alias in ("", "main", session_id):
            with pytest.raises(ValueError):
                resolver.resolve_thread_node(session_id, alias)

    @pytest.mark.asyncio
    async def test_execution_admission_rechecks_archive_on_reused_reader(
        self, resolver: SessionCatalogPathResolver, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        session_id, directory = await allocated_session(resolver)
        child = thread_id_at(JUNE_1)
        publish_child_thread(directory, thread_id=child, created_at=JUNE_1)
        with closing(SessionControlStore(directory / "session-control.sqlite")) as writer:
            async with resolver.execution_reader(session_id):
                resolver.resolve_thread_node(session_id, child)
                with monkeypatch.context() as patch:
                    patch.setattr(SessionControlStore, "_connect", lambda _: pytest.fail("重复建立控制连接"))
                    await asyncio.to_thread(resolver.require_thread_archive_open, session_id, child)
                    writer.begin_thread_archive(
                        session_id, child, identity=("gateway", "actor", "archive"),
                        session_revision=resolver.get_node(session_id).node_revision,
                        thread_revision=writer.get_thread_catalog_revision(), archived=True,
                    )
                    with pytest.raises(SessionArchiveConflictError) as conflict:
                        await asyncio.to_thread(resolver.require_thread_archive_open, session_id, child)
                    assert conflict.value.code == "archive_in_progress"

    @pytest.mark.asyncio
    async def test_execution_reuses_only_idle_control_writer(self, resolver: SessionCatalogPathResolver) -> None:
        session_id, _ = await allocated_session(resolver)
        access = resolver.control_access
        async with resolver.execution_reader(session_id):
            with access.open(session_id) as first, access.open(session_id, read_only=True) as reader:
                assert first is not reader
                handle = first.connection
            with access.open(session_id) as second:
                assert second is first
                second.connection.execute("BEGIN")
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                handle.execute("SELECT 1")
            with access.open(session_id) as third:
                assert third is not first
                handle = third.connection
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            handle.execute("SELECT 1")

    @pytest.mark.asyncio
    async def test_execution_reads_fresh_control_facts_and_releases_handles(
        self, resolver: SessionCatalogPathResolver,
    ) -> None:
        session_id, directory = await allocated_session(resolver)
        main = resolver.main_thread_id(session_id)
        async with resolver.execution_reader(session_id):
            with (
                resolver._open_published_threads(session_id, [main]) as (first, _),
                resolver._open_published_threads(session_id, [main]) as (second, _),
            ):
                assert first is not second
            with (
                resolver._open_published_threads(session_id, [main]) as (reader, _),
                resolver._open_published_threads(session_id, [main]) as (observer, _),
            ):
                assert reader is second
                assert observer is first
                observer_handle = observer.connection
                handle = reader.connection
            child = thread_id_at(JUNE_1)
            expected = publish_child_thread(directory, thread_id=child, created_at=JUNE_1)
            assert await asyncio.to_thread(resolver.resolve_thread_node, session_id, child) == expected
            with closing(sqlite3.connect(directory / "session-control.sqlite")) as writer:
                writer.execute("PRAGMA user_version=123456")
            with pytest.raises(SessionControlSchemaVersionError):
                resolver.resolve_thread_node(session_id, main)
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            observer_handle.execute("SELECT 1")
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            handle.execute("SELECT 1")

    @pytest.mark.asyncio
    @pytest.mark.skipif(os.name == "nt", reason="Windows 不允许替换已打开的 SQLite 文件")
    async def test_execution_does_not_reuse_reader_after_control_file_replacement(
        self, resolver: SessionCatalogPathResolver,
    ) -> None:
        session_id, directory = await allocated_session(resolver)
        main = resolver.main_thread_id(session_id)
        path = directory / "session-control.sqlite"
        replacement = directory / "replacement.sqlite"
        with closing(sqlite3.connect(replacement)) as writer:
            writer.execute("PRAGMA user_version=123456")
        async with resolver.execution_reader(session_id):
            resolver.resolve_thread_node(session_id, main)
            replacement.replace(path)
            with pytest.raises(SessionControlSchemaVersionError):
                resolver.resolve_thread_node(session_id, main)

    @pytest.mark.asyncio
    async def test_thread_selection_uses_one_control_connection(
        self, resolver: SessionCatalogPathResolver, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        session_id, session_dir = await allocated_session(resolver)
        main_thread_id = resolver.main_thread_id(session_id)
        child_thread_id = thread_id_at(JUNE_1)
        publish_child_thread(session_dir, thread_id=child_thread_id, created_at=JUNE_1)
        connect = SessionControlStore._connect
        opened: list[Path] = []

        def track_connect(control: SessionControlStore) -> None:
            opened.append(control.database_path)
            connect(control)

        monkeypatch.setattr(SessionControlStore, "_connect", track_connect)
        for thread_id in (main_thread_id, child_thread_id):
            opened.clear()
            selection = resolver.thread_selection(session_id, thread_id)
            assert (selection.agent_id, selection.model_plan_id, selection.revision) == ("default", "default_provider", 1)
            assert opened == [session_dir / "session-control.sqlite"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing", ["main", "threads"])
    async def test_main_thread_missing_directory_never_uses_session_root(
        self, resolver: SessionCatalogPathResolver, missing: str,
    ) -> None:
        session_id, session_dir = await allocated_session(resolver)
        main = resolver.main_thread_id(session_id)
        (session_dir / "threads" / main).rmdir()
        if missing == "threads":
            (session_dir / "threads").rmdir()
        legacy = session_dir / "rollout"
        legacy.mkdir()
        marker = legacy / "index.sqlite"
        marker.write_bytes("不可误用旧 Session 根目录".encode())
        with pytest.raises(RuntimeError, match="已发布 thread.*冻结 locator 缺失"):
            resolver.resolve_thread_node(session_id, main)
        with pytest.raises(RuntimeError, match="已发布 thread.*冻结 locator 缺失"):
            resolver.thread_selection(session_id, main)
        assert marker.read_bytes() == "不可误用旧 Session 根目录".encode()

    @pytest.mark.asyncio
    async def test_resolve_thread_node_non_main_resolves_threads_subdir(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, session_dir = await allocated_session(resolver)
        thread_id = thread_id_at(JUNE_1)
        thread_dir = publish_child_thread(
            session_dir,
            thread_id=thread_id,
            created_at=JUNE_1,
        )
        assert resolver.resolve_thread_node(session_id, thread_id) == thread_dir
        main_id = resolver.main_thread_id(session_id)
        with resolver.thread_resolution_scope():
            assert resolver.resolve_thread_nodes(session_id, [main_id, thread_id]) == {
                main_id: session_dir / "threads" / main_id,
                thread_id: thread_dir,
            }
            shutil.rmtree(thread_dir)
            assert resolver.resolve_thread_node(session_id, thread_id) == thread_dir
        # 同一同步操作可以复用；后续操作必须再次验证本次读取的目录。
        with pytest.raises(RuntimeError, match="冻结 locator 缺失"):
            resolver.resolve_thread_nodes(session_id, [main_id, thread_id])

    @pytest.mark.asyncio
    async def test_resolve_thread_node_non_main_missing_threads_root_fail_closed(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, _ = await allocated_session(resolver)
        # 没有 thread_catalog child row 时，物理目录是否存在都不影响可见性。
        with pytest.raises(KeyError, match="child thread"):
            resolver.resolve_thread_node(session_id, make_thread_id())

    @pytest.mark.asyncio
    async def test_resolve_thread_node_rejects_non_canonical_thread_id(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, _ = await allocated_session(resolver)
        with pytest.raises(ValueError, match="thread_id"):
            resolver.resolve_thread_node(session_id, "../escape")

    @pytest.mark.asyncio
    async def test_resolve_thread_node_ignores_unregistered_date_bucket_directories(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, session_dir = await allocated_session(resolver)
        thread_id = make_thread_id()
        (session_dir / "threads" / "2026" / "06" / "01" / thread_id).mkdir(
            parents=True
        )
        (session_dir / "threads" / "2026" / "06" / "02" / thread_id).mkdir(
            parents=True
        )
        with pytest.raises(KeyError, match="child thread"):
            resolver.resolve_thread_node(session_id, thread_id)

    @pytest.mark.asyncio
    async def test_resolve_thread_node_published_missing_directory_fails_closed(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, session_dir = await allocated_session(resolver)
        thread_id = thread_id_at(JUNE_1)
        publish_child_thread(
            session_dir,
            thread_id=thread_id,
            created_at=JUNE_1,
        )
        thread_dir = session_dir / "threads" / "2026" / "06" / "01" / thread_id
        shutil.rmtree(thread_dir)
        with pytest.raises(RuntimeError, match="冻结 locator 缺失") as failure:
            resolver.resolve_thread_node(session_id, thread_id)
        assert str(resolver.sessions_root) not in str(failure.value)
        assert session_id in str(failure.value) and thread_id in str(failure.value)

    def test_resolve_folder_dir_always_runtime_error(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        folder = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '目录').node_id)
        with pytest.raises(RuntimeError, match="folder 无物理目录"):
            resolver.resolve_folder_dir(folder.node_id)
        with pytest.raises(KeyError):
            resolver.resolve_folder_dir(make_node_id())

    @pytest.mark.asyncio
    async def test_relative_and_workspace_relative_path(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, _ = await allocated_session(resolver)
        relative = resolver.relative_path(session_id)
        assert relative.startswith("20")  # YYYY/MM/DD/ses_x
        assert relative.endswith(session_id)
        workspace_relative = resolver.workspace_relative_path(session_id)
        assert workspace_relative == f".bkyd/sessions/{relative}"

    def test_relative_path_rejects_folder(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        folder = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '目录').node_id)
        with pytest.raises(RuntimeError, match="folder 无物理目录"):
            resolver.relative_path(folder.node_id)

    @pytest.mark.asyncio
    async def test_child_nodes_sorted_children(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        ids = await build_catalog_tree(resolver)
        root_children = resolver.child_nodes(None)
        # 根级：F1 与 S3（S1 挂在 F1 下，S2 挂在 F2 下）。
        assert [node.node_id for node in root_children] == sorted(
            [ids["f1"], ids["s3"]]
        )
        f1_children = resolver.child_nodes(ids["f1"])
        assert [node.node_id for node in f1_children] == [ids["s1"]]
        f2_children = resolver.child_nodes(ids["f2"])
        assert [node.node_id for node in f2_children] == [ids["s2"]]

    def test_child_nodes_missing_node_raises_key_error(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        with pytest.raises(KeyError):
            resolver.child_nodes(make_node_id())

    @pytest.mark.asyncio
    async def test_child_session_summary_titles_and_pagination(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, _ = await allocated_session(resolver, title="父会话")
        child_titles = ["子一", "子二", "子三"]
        child_ids = []
        for title in child_titles:
            child_id, _ = await allocated_session(
                resolver,
                title=title,
                parent_node_id=session_id,
            )
            child_ids.append(child_id)
        count, summaries, has_more = resolver.child_session_summary(
            session_id, limit=2
        )
        assert count == 3
        assert has_more is True
        assert [item.session_id for item in summaries] == sorted(child_ids)[:2]
        for item in summaries:
            assert isinstance(item, SessionChildSummary)
            assert item.title in child_titles  # title == catalog display_name
            assert item.created_at  # catalog created_at ISO 文本
        count_full, all_summaries, has_more_full = resolver.child_session_summary(
            session_id, limit=10
        )
        assert count_full == 3
        assert has_more_full is False
        assert [item.session_id for item in all_summaries] == sorted(child_ids)

    @pytest.mark.asyncio
    async def test_child_session_summary_includes_sessions_under_child_folder(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        ids = await build_catalog_tree(resolver)
        # S1 的直接逻辑子会话：S2（经 F2 间接挂载）；不含 S1 自身/S3。
        count, summaries, has_more = resolver.child_session_summary(
            ids["s1"], limit=10
        )
        assert (count, has_more) == (1, False)
        assert [item.session_id for item in summaries] == [ids["s2"]]
        assert summaries[0].title == "子会话"

    @pytest.mark.asyncio
    async def test_child_session_summary_rejects_invalid_input(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        folder = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '目录').node_id)
        with pytest.raises(KeyError):
            resolver.child_session_summary(folder.node_id, limit=10)
        with pytest.raises(KeyError):
            resolver.child_session_summary(make_node_id(), limit=10)
        session_id, _ = await allocated_session(resolver)
        with pytest.raises(ValueError, match="limit"):
            resolver.child_session_summary(session_id, limit=0)

    @pytest.mark.asyncio
    async def test_descendant_session_ids_nested_tree(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        ids = await build_catalog_tree(resolver)
        assert resolver.descendant_session_ids(ids["f1"]) == sorted(
            [ids["s1"], ids["s2"]]
        )
        assert resolver.descendant_session_ids(ids["s1"]) == [ids["s2"]]
        assert resolver.descendant_session_ids(
            ids["s1"], include_self=True
        ) == sorted([ids["s1"], ids["s2"]])
        with pytest.raises(KeyError):
            resolver.descendant_session_ids(make_node_id())

    @pytest.mark.asyncio
    async def test_nearest_session_ancestor_old_semantics(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        ids = await build_catalog_tree(resolver)
        # 旧语义包含传入节点本身：session 传入即返回自身。
        assert resolver.nearest_session_ancestor(ids["s1"]) == ids["s1"]
        assert resolver.nearest_session_ancestor(ids["f2"]) == ids["s1"]
        assert resolver.nearest_session_ancestor(ids["f1"]) is None
        assert resolver.nearest_session_ancestor(None) is None
        with pytest.raises(RuntimeError, match="物理会话节点不存在"):
            resolver.nearest_session_ancestor(make_node_id())

    @pytest.mark.asyncio
    async def test_breadcrumb_chain(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        ids = await build_catalog_tree(resolver)
        chain = resolver.breadcrumb(ids["s2"])
        assert [node.node_id for node in chain] == [
            ids["f1"],
            ids["s1"],
            ids["f2"],
            ids["s2"],
        ]


def store_main_thread_id(
    resolver: SessionCatalogPathResolver, session_id: str
) -> str | None:
    """从 catalog 行读取 main_thread_id（测试辅助）。"""
    return resolver._store.get_node(session_id).main_thread_id


# ----------------------------------------------------------------------
# 导航写方法（SQLite-only，不动物理）
# ----------------------------------------------------------------------


class TestNavigationWrites:


    @pytest.mark.asyncio
    async def test_list_nodes_hides_deleting_nodes_with_state(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        """单个 deleting 节点不再拖垮整棵目录读取，且投影保留 state 供前端区分。"""
        ids = await build_catalog_tree(resolver)
        # 建树后全部 active，投影 state 全为 active。
        assert all(node.state == "active" for node in resolver.list_nodes())
        # 只把 f1 子树标 deleting（不隔离物理目录）。
        resolver.catalog_store.create_or_get_subtree_delete_record(idempotency_key=f"fixture-mark-{ids['f1']}", workspace_id=resolver.workspace_id, root_node_id=ids['f1'])
        resolver.catalog_store.mark_subtree_deleting(f"fixture-mark-{ids['f1']}")
        visible = {node.node_id for node in resolver.list_nodes()}
        # 不抛错；deleting 子树被暂时隐藏，子树外节点仍在。
        assert visible == {ids["s3"]}
        assert ids["s1"] not in visible
        assert ids["f1"] not in visible

    @pytest.mark.asyncio
    async def test_child_nodes_hides_deleting_children(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        ids = await build_catalog_tree(resolver)
        folder_child = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, ids['s3'], '子目录').node_id)
        assert {node.node_id for node in resolver.child_nodes(ids["s3"])} == {
            folder_child.node_id
        }
        # 该子 folder 标 deleting 后从 child_nodes 隐藏。
        resolver.catalog_store.create_or_get_subtree_delete_record(idempotency_key=f"fixture-mark-{folder_child.node_id}", workspace_id=resolver.workspace_id, root_node_id=folder_child.node_id)
        resolver.catalog_store.mark_subtree_deleting(f"fixture-mark-{folder_child.node_id}")
        assert resolver.child_nodes(ids["s3"]) == []

    @pytest.mark.asyncio
    async def test_breadcrumb_survives_isolated_deleting_session(
        self,
        resolver: SessionCatalogPathResolver,
        sessions_root: Path,
    ) -> None:
        """deleting 节点的物理目录已隔离时，breadcrumb 仍可解析并带 state。"""
        ids = await build_catalog_tree(resolver)
        s1_dir = resolver.resolve_session_node(ids["s1"])
        resolver.catalog_store.create_or_get_subtree_delete_record(idempotency_key=f"fixture-mark-{ids['f1']}", workspace_id=resolver.workspace_id, root_node_id=ids['f1'])
        resolver.catalog_store.mark_subtree_deleting(f"fixture-mark-{ids['f1']}")
        # 模拟 drain 已把 s1 的日期桶目录隔离到 .deleting/。
        target = sessions_root / ".deleting" / "manual" / ids["s1"]
        target.parent.mkdir(parents=True, exist_ok=True)
        s1_dir.rename(target)
        # 修复前：resolve_session_node 因目录缺失 fail closed，breadcrumb 整体失败。
        chain = resolver.breadcrumb(ids["s2"])
        states = {node.node_id: node.state for node in chain}
        assert states[ids["f1"]] == "deleting"
        assert states[ids["s1"]] == "deleting"
        assert states[ids["s2"]] == "deleting"

    @pytest.mark.asyncio
    async def test_catalog_rename_only_changes_display_name(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        session_id, session_dir = await allocated_session(resolver)
        manifest_before = (session_dir / "session.json").read_bytes()
        revision_before = resolver.revision
        node = resolver.get_node(resolver.catalog_store.rename_node(session_id, '新标题').node_id)
        assert node.name == "新标题"
        assert resolver.get_node(session_id).name == "新标题"
        # 物理目录与 manifest 不动（旧语义 rename 物理目录名，新语义仅 SQLite）。
        assert (session_dir / "session.json").read_bytes() == manifest_before
        assert session_dir.name == session_id
        assert resolver.revision == revision_before + 1

    @pytest.mark.asyncio
    async def test_move_node_changes_parent_without_disk_move(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        target = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '目标').node_id)
        mover = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '被移动夹').node_id)
        child_id, child_dir = await allocated_session(
            resolver, title="子会话", parent_node_id=mover.node_id
        )
        fingerprint = directory_fingerprint(child_dir)
        node = resolver.get_node(resolver.catalog_store.move_node(mover.node_id, target.node_id).node_id)
        assert node.parent_node_id == target.node_id
        # 逻辑移动不搬磁盘：子会话物理目录路径、mtime、字节、条目集不变。
        assert resolver.resolve_session_node(child_id) == child_dir
        assert directory_fingerprint(child_dir) == fingerprint


    def test_move_node_cycle_rejected(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        f1 = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '外层').node_id)
        f2 = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, f1.node_id, '内层').node_id)
        # 自环
        with pytest.raises(RuntimeError, match="自身"):
            resolver.get_node(resolver.catalog_store.move_node(f1.node_id, f1.node_id).node_id)
        with pytest.raises(RuntimeError, match="循环"):
            resolver.get_node(resolver.catalog_store.move_node(f1.node_id, f2.node_id).node_id)

    @pytest.mark.asyncio
    async def test_catalog_move_changes_parent_without_disk_move(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        target_session, _ = await allocated_session(resolver, title="目标会话")
        session_id, session_dir = await allocated_session(resolver)
        fingerprint = directory_fingerprint(session_dir)
        node = resolver.get_node(resolver.catalog_store.move_node(session_id, target_session).node_id)
        assert node.parent_node_id == target_session
        assert resolver.resolve_session_node(session_id) == session_dir
        assert directory_fingerprint(session_dir) == fingerprint
        # manifest 的 parent_session_id 由 catalog 派生，不改写文件。
        assert "parent_session_id" not in read_manifest(session_dir)


    @pytest.mark.asyncio
    async def test_move_folder_tree_moves_root_only(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        """folder 子树移动的唯一路径：move_node 只改根 parent，后代关系

        与物理目录均不变（旧 relocate_folder_tree 语义并入本路径）。
        """
        target, _ = await allocated_session(resolver, title="挂载会话")
        ids = await build_catalog_tree(resolver)
        # S2 在 F1 子树内，抓 S2 目录指纹验证不动磁盘。
        s2_dir = resolver.resolve_session_node(ids["s2"])
        s2_fingerprint = directory_fingerprint(s2_dir)
        moved = resolver.get_node(resolver.catalog_store.move_node(ids['f1'], target).node_id)
        assert moved.parent_node_id == target
        # 根改父，后代父子关系不变；会话物理目录不动。
        assert resolver.get_node(ids["s1"]).parent_node_id == ids["f1"]
        assert resolver.get_node(ids["s2"]).parent_node_id == ids["f2"]
        assert directory_fingerprint(s2_dir) == s2_fingerprint

    @pytest.mark.asyncio
    async def test_delete_folder_empty_ok_and_nonempty_rejected(
        self, resolver: SessionCatalogPathResolver
    ) -> None:
        empty = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '空夹').node_id)
        resolver.catalog_store.delete_empty_folder(empty.node_id)
        with pytest.raises(KeyError):
            resolver.get_node(empty.node_id)
        nonempty = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '非空夹').node_id)
        await allocated_session(resolver, parent_node_id=nonempty.node_id)
        with pytest.raises(RuntimeError, match="非空"):
            resolver.catalog_store.delete_empty_folder(nonempty.node_id)
        with pytest.raises(KeyError):
            resolver.catalog_store.delete_empty_folder(make_node_id())

    def test_create_folder_no_physical_dir_no_manifest(
        self, resolver: SessionCatalogPathResolver, sessions_root: Path
    ) -> None:
        folder = resolver.get_node(resolver.catalog_store.create_folder(create_prefixed_id("ses"), resolver.workspace_id, None, '目录').node_id)
        assert folder.node_id.startswith("ses_")
        assert len(folder.node_id) == 36
        # 无物理目录、无 manifest：sessions 树中不存在同名路径。
        assert not (sessions_root / folder.node_id).exists()
        assert not any(sessions_root.rglob(f"*{folder.node_id}*"))
        assert not hasattr(folder, "path")


# ----------------------------------------------------------------------
# 删除适配（R14 子树删除协议）
# ----------------------------------------------------------------------


class TestSubtreeDelete:
    @pytest.mark.asyncio
    async def test_shared_delete_drains_and_replays(self, resolver: SessionCatalogPathResolver,
                                                   store: SessionCatalogStore) -> None:
        ids = await build_catalog_tree(resolver)
        paths = [resolver.resolve_session_node(ids[key]) for key in ("s1", "s2")]
        result = await resolver.delete_subtree(idempotency_key="resolver-delete", root_node_id=ids["f1"])
        assert result.record_state == "completed"
        assert sorted(result.drained_session_ids) == sorted([ids["s1"], ids["s2"]])
        assert all(not path.exists() for path in paths)
        assert store.get_node(ids["s3"]).state == "active"
        replay = await resolver.delete_subtree(idempotency_key="resolver-delete", root_node_id=ids["f1"])
        assert replay == result

    @pytest.mark.asyncio
    async def test_shared_delete_uses_session_owner(self, resolver: SessionCatalogPathResolver) -> None:
        parent, parent_dir = await allocated_session(resolver, title="父")
        child, child_dir = await allocated_session(resolver, title="子", parent_node_id=parent)
        result = await resolver.delete_subtree(idempotency_key="resolver-session-delete", root_node_id=parent)
        assert sorted(result.drained_session_ids) == sorted([parent, child])
        assert not parent_dir.exists() and not child_dir.exists()


class TestStoreCreationRecordHonorsSessionId:
    def _create_kwargs(self, **overrides: object) -> dict[str, object]:
        created_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        idempotency_key = f"key-{uuid.uuid4().hex}"
        kwargs: dict[str, object] = {
            "idempotency_key": idempotency_key,
            "workspace_id": WORKSPACE_ID,
            "parent_node_id": None,
            "display_name": "指定ID会话",
            "purpose": "normal",
            "session_metadata_json": "{}",
            "graph_binding": TEST_THREAD_GRAPH_BINDING,
            "created_at": created_at,
            "preimage_hash": "preimage-" + uuid.uuid4().hex,
            "session_id": session_id_for_name_at(idempotency_key, created_at),
            "main_thread_id": thread_id_for_name_at(idempotency_key, created_at),
        }
        kwargs.update(overrides)
        return kwargs

    def test_honors_canonical_session_id(
        self, store: SessionCatalogStore
    ) -> None:
        created_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        session_id = session_id_for_name_at("provided", created_at)
        record = store.create_or_get_creation_record(
            **self._create_kwargs(
                created_at=created_at,
                session_id=session_id,
                main_thread_id=thread_id_for_name_at("provided", created_at),
            )
        )
        assert record.session_id == session_id
        # locator 叶名 == 传入 ID（日期桶按 record.created_at 冻结）。
        assert record.storage_relative_locator.endswith(f"/{session_id}")
        assert record.state == "preparing"

    def test_prepared_resolver_uses_record_without_publishing_node(
        self,
        store: SessionCatalogStore,
        resolver: SessionCatalogPathResolver,
        sessions_root: Path,
    ) -> None:
        metadata = make_metadata()
        kwargs = self._create_kwargs(
            session_metadata_json=serialize_session_creation_metadata(metadata),
            preimage_hash=compute_session_creation_preimage_hash(
                workspace_id=WORKSPACE_ID,
                parent_node_id=None,
                title="指定ID会话",
                purpose="normal",
                graph_binding=TEST_THREAD_GRAPH_BINDING,
                session_metadata=metadata,
            ),
        )
        record = store.create_or_get_creation_record(**kwargs)
        staging = sessions_root / ".staging" / record.session_id
        staging.mkdir(parents=True)
        thread_node = staging / "threads" / record.main_thread_id
        thread_node.mkdir(parents=True)

        assert resolver.resolve_prepared_session_node(record) == staging
        assert resolver.resolve_prepared_thread_node(record, record.main_thread_id) == thread_node
        for alias in ("", "main", record.session_id):
            with pytest.raises(ValueError):
                resolver.resolve_prepared_thread_node(record, alias)
        with pytest.raises(KeyError):
            resolver.resolve_session_node(record.session_id)
        with pytest.raises(KeyError, match="尚无目标 child thread"):
            resolver.resolve_prepared_thread_node(record, make_thread_id())

    def test_rejects_non_canonical_session_id(
        self, store: SessionCatalogStore
    ) -> None:
        with pytest.raises(ValueError, match="ses_replay"):
            store.create_or_get_creation_record(
                **self._create_kwargs(session_id="ses_replay")
            )

    def test_idempotent_same_key_same_session_id_returns_existing(
        self, store: SessionCatalogStore
    ) -> None:
        created_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        session_id = session_id_for_name_at("provided", created_at)
        kwargs = self._create_kwargs(
            created_at=created_at,
            session_id=session_id,
            main_thread_id=thread_id_for_name_at("provided", created_at),
        )
        first = store.create_or_get_creation_record(**kwargs)
        second = store.create_or_get_creation_record(**kwargs)
        assert second.session_id == first.session_id == session_id
        assert second.session_creation_idempotency_key == (
            first.session_creation_idempotency_key
        )

    def test_conflicting_session_id_on_same_key_rejected(
        self, store: SessionCatalogStore
    ) -> None:
        created_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        kwargs = self._create_kwargs(
            session_id=session_id_for_name_at("first", created_at)
        )
        store.create_or_get_creation_record(**kwargs)
        with pytest.raises(RuntimeError, match="session_id 冲突"):
            store.create_or_get_creation_record(
                **{
                    **kwargs,
                    "session_id": session_id_for_name_at("second", created_at),
                }
            )

    def test_software_allocation_unchanged_without_session_id(
        self, store: SessionCatalogStore
    ) -> None:
        record = store.create_or_get_creation_record(
            **self._create_kwargs(
                created_at=None, session_id=None, main_thread_id=None
            )
        )
        assert record.session_id.startswith("ses_")
        assert len(record.session_id) == 4 + 32
        validate_session_id(record.session_id)
