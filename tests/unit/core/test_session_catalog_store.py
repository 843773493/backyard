"""session-catalog.sqlite 基础设施测试。

对应 OpenSpec add-itemized-rollout-context 任务 8.1 第一片：只验证
基础设施（nodes 表、验证器、gate/fence 原语、CTE 查询），不切换权威。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.identifier import create_uuid_hex, validate_session_id, validate_thread_id
from app.core.session_catalog_store import (
    CatalogBackupManifest,
    CatalogMaintenanceRequiredError,
    ForkRetentionClaim,
    SessionCatalogNode,
    SessionCatalogStore,
    SessionCreationPurpose,
    SessionCreationRecord,
    SessionLifecycleFence,
    SourceRetainedByForkError,
    SourceRetentionOperationPendingError,
    SubtreeDeleteRecord,
    validate_path_budget,
    validate_storage_relative_locator,
)
from app.core.session_catalog_store.creation_envelope import (
    compute_session_creation_preimage_hash,
    serialize_session_creation_metadata,
)
from app.core.session_lifecycle_gate import NavigationTopologyGate, SessionLifecycleGate
from app.core.sqlite_state import sqlite_file_uri
from tests.support.canonical_id_at import (
    session_id_at,
    session_id_for_name_at,
    thread_id_for_name_at,
)
from tests.support.graph_binding import TEST_THREAD_GRAPH_BINDING

WORKSPACE_ID = "ws-primary"
OTHER_WORKSPACE_ID = "ws-other"

# 固定日期桶测试统一时刻：canonical id 的内嵌 48 bit 毫秒 MUST 与分桶同日
# （§4.1 一致性断言），故按该时刻生成 id。
JUNE_1 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def make_session_id() -> str:
    """生成满足 UUIDv7 位 profile 的 canonical session_id。"""
    return f"ses_{create_uuid_hex()}"


def make_session_id_at(moment: datetime) -> str:
    """按给定时刻生成 canonical session_id（内嵌时间与该时刻同日）。"""
    return session_id_at(moment)


def make_thread_id() -> str:
    """生成满足 UUIDv7 位 profile 的 canonical thread_id。"""
    return f"thr_{create_uuid_hex()}"


def make_locator(session_id: str, moment: datetime) -> str:
    """按 created_at 的 UTC 日期生成 locator。"""
    utc_date = moment.astimezone(UTC).date()
    return f"sessions/{utc_date:%Y/%m/%d}/{session_id}"


def create_session(
    store: SessionCatalogStore,
    *,
    workspace_id: str = WORKSPACE_ID,
    parent_node_id: str | None = None,
    display_name: str = "会话",
    created_at: datetime | None = None,
) -> SessionCatalogNode:
    """测试辅助：创建一个合法 session 节点并返回投影。"""
    moment = created_at or JUNE_1
    session_id = make_session_id_at(moment)
    return store.create_session_node(
        session_id,
        workspace_id,
        parent_node_id,
        display_name,
        moment,
        make_locator(session_id, moment),
        make_thread_id(),
    )


def _hex_payload_with(index: int, char: str) -> str:
    """把合法 UUIDv7 payload 的指定 hex 位替换成给定字符。"""
    payload = list(create_uuid_hex())
    payload[index] = char
    return "".join(payload)


@pytest.fixture
def sessions_root(tmp_path: Path) -> Path:
    """sessions 根目录路径；本切片不创建物理目录。"""
    return tmp_path / "sessions"


@pytest.fixture
def store(tmp_path: Path, sessions_root: Path):
    catalog = SessionCatalogStore(
        tmp_path / "navigation" / "session-catalog.sqlite",
        sessions_root,
    )
    yield catalog
    catalog.close()


@pytest.fixture()
def external_catalog_connection() -> Callable[[Path], sqlite3.Connection]:
    """外部数据库改写也必须注册同一 catalog 派生索引函数。"""
    from app.core.session_catalog_store.queries import _register_session_list_functions

    def connect(database_path: Path) -> sqlite3.Connection:
        connection = sqlite3.connect(database_path)
        _register_session_list_functions(connection)
        return connection

    return connect


@dataclass
class CatalogTree:
    """多层嵌套测试树：

    root
    ├── folder_a（folder）
    │   ├── session_s1（session）
    │   │   ├── folder_b（folder）
    │   │   │   └── session_s3（session）
    │   │   └── session_s2（session）
    │   └── session_s4（session）
    └── session_s5（session）
    """

    folder_a: str
    session_s1: str
    folder_b: str
    session_s2: str
    session_s3: str
    session_s4: str
    session_s5: str


@pytest.fixture
def tree(store: SessionCatalogStore) -> CatalogTree:
    folder_a = store.create_folder(
        make_session_id(), WORKSPACE_ID, None, "文件夹A"
    ).node_id
    session_s1 = create_session(
        store, parent_node_id=folder_a, display_name="会话1"
    ).node_id
    folder_b = store.create_folder(
        make_session_id(), WORKSPACE_ID, session_s1, "文件夹B"
    ).node_id
    session_s3 = create_session(
        store, parent_node_id=folder_b, display_name="会话3"
    ).node_id
    session_s2 = create_session(
        store, parent_node_id=session_s1, display_name="会话2"
    ).node_id
    session_s4 = create_session(
        store, parent_node_id=folder_a, display_name="会话4"
    ).node_id
    session_s5 = create_session(store, parent_node_id=None, display_name="会话5").node_id
    return CatalogTree(
        folder_a=folder_a,
        session_s1=session_s1,
        folder_b=folder_b,
        session_s2=session_s2,
        session_s3=session_s3,
        session_s4=session_s4,
        session_s5=session_s5,
    )


# ----------------------------------------------------------------------
# 验证器：session_id / thread_id
# ----------------------------------------------------------------------


def test_node_kind_filter_preserves_snapshot_and_reachability(
    store: SessionCatalogStore, tree: CatalogTree,
) -> None:
    store.set_node_state(tree.folder_b, "deleting")
    revision, all_nodes = store.read_nodes_snapshot()
    for kind, expected in (
        ("session", [tree.session_s1, tree.session_s2, tree.session_s3, tree.session_s4, tree.session_s5]),
        ("folder", [tree.folder_a, tree.folder_b]),
    ):
        filtered_revision, nodes = store.read_nodes_snapshot(kind=kind)
        assert filtered_revision == revision
        assert nodes == [node for node in all_nodes if node.node_id in expected]
        assert [node.node_id for node in nodes] == sorted(expected)
        assert store.read_reachable_nodes(include_deleting=True, kind=kind) == nodes
        hidden_id = tree.session_s3 if kind == "session" else tree.folder_b
        assert [node.node_id for node in store.read_reachable_nodes(include_deleting=False, kind=kind)] == sorted(
            node_id for node_id in expected if node_id != hidden_id
        )


def test_validate_session_id_accepts_uuid_v7_profile() -> None:
    validate_session_id(make_session_id())


def test_validate_thread_id_accepts_uuid_v7_profile() -> None:
    validate_thread_id(make_thread_id())


@pytest.mark.parametrize(
    "value",
    [
        "thr_" + create_uuid_hex(),  # 错误前缀
        "job_" + create_uuid_hex(),  # 错误前缀
        create_uuid_hex(),  # 缺前缀
        "ses_" + "0" * 31,  # 长度 31
        "ses_" + "0" * 33,  # 长度 33
        "SES_" + create_uuid_hex(),  # 大写前缀
        "ses_" + create_uuid_hex().upper(),  # 大写 hex
        "ses_" + "g" + create_uuid_hex()[1:],  # 非 hex
        "ses_" + _hex_payload_with(12, "4"),  # 坏 version 位（v4）
        "ses_" + _hex_payload_with(12, "6"),  # 坏 version 位（v6）
        "ses_" + _hex_payload_with(16, "c"),  # 坏 variant 位
        "ses_" + _hex_payload_with(16, "7"),  # 坏 variant 位
        "ses_/" + create_uuid_hex()[:31],  # 斜杠
        "ses_\\",  # 反斜杠
        "ses_..",
        "ses_.",
        "ses_" + "测" * 32,  # Unicode
        "ses_" + create_uuid_hex() + "/",  # 尾部斜杠
        " ses_" + create_uuid_hex(),  # 前导空白
        "",
    ],
)
def test_validate_session_id_rejects_invalid(value: str) -> None:
    with pytest.raises(ValueError):
        validate_session_id(value)


@pytest.mark.parametrize("value", [None, 123])
def test_validate_session_id_rejects_non_string(value: object) -> None:
    with pytest.raises(TypeError):
        validate_session_id(value)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value",
    [
        "ses_" + create_uuid_hex(),  # 错误前缀
        "thr_" + "0" * 31,  # 长度 31
        "THR_" + create_uuid_hex(),  # 大写前缀
        "thr_" + _hex_payload_with(12, "4"),  # 坏 version 位（v4）
        "thr_" + _hex_payload_with(16, "c"),  # 坏 variant 位
        "thr_..",
    ],
)
def test_validate_thread_id_rejects_invalid(value: str) -> None:
    with pytest.raises(ValueError):
        validate_thread_id(value)


def test_validate_thread_id_rejects_non_string() -> None:
    with pytest.raises(TypeError):
        validate_thread_id(None)  # type: ignore[arg-type]


# ----------------------------------------------------------------------
# 验证器：storage locator
# ----------------------------------------------------------------------


def test_validate_storage_relative_locator_accepts_valid() -> None:
    validate_storage_relative_locator(f"sessions/2026/06/01/{make_session_id_at(JUNE_1)}")


def test_validate_storage_relative_locator_accepts_leap_day() -> None:
    # 2024 是闰年，2 月 29 日合法
    leap_day = datetime(2024, 2, 29, 12, 0, tzinfo=UTC)
    validate_storage_relative_locator(
        f"sessions/2024/02/29/{make_session_id_at(leap_day)}"
    )


def _invalid_locators() -> list[str]:
    """构造逐类非法 locator；session_id 部分用真实合法 ID，确保失败归因于被测形态。"""
    # sid 内嵌时间与 2026/06/01 同日，避免被 §4.1 日期一致性断言先行拦下，
    # 从而确保失败归因于本函数构造的具体形态错误。
    sid = make_session_id_at(JUNE_1)
    return [
        f"session/2026/06/01/{sid}",  # 坏前缀
        f"2026/06/01/{sid}",  # 缺前缀
        f"sessions/26/06/01/{sid}",  # 年非 4 位
        f"sessions/2026/6/01/{sid}",  # 月非两位
        f"sessions/2026/06/1/{sid}",  # 日非两位
        f"sessions/2026/13/01/{sid}",  # 月 13
        f"sessions/2026/00/01/{sid}",  # 月 00
        f"sessions/2026/06/00/{sid}",  # 日 00
        f"sessions/2026/06/32/{sid}",  # 日 32
        f"sessions/2026/02/30/{sid}",  # 2 月 30 日
        f"sessions/2026/02/29/{sid}",  # 2026 非闰年
        f"sessions/2026/04/31/{sid}",  # 4 月 31 日
        f"sessions/2026/06/01/{sid}/",  # 尾部斜杠
        f"sessions/2026/06/01/{sid}/extra",  # 多余组件
        f"sessions/2026/06/01/thr_{create_uuid_hex()}",  # 叶名是 thread 前缀
        f"sessions/2026/06/01/ses_{_hex_payload_with(12, '4')}",  # session_id 非法（v4）
        f"sessions/2026/06/01/ses_{_hex_payload_with(16, 'c')}",  # session_id 非法
        f"sessions/2026/06/01/ses_{'0' * 31}",  # session_id 长度非法
        f"sessions\\2026\\06\\01\\{sid}",  # 反斜杠
        f"sessions/2026/../01/{sid}",  # ..
        "sessions/2026/06/01/..",  # ..
        f"Sessions/2026/06/01/{sid}",  # 大写前缀
        "",
    ]


@pytest.mark.parametrize("locator", _invalid_locators())
def test_validate_storage_relative_locator_rejects_invalid(locator: str) -> None:
    with pytest.raises(ValueError):
        validate_storage_relative_locator(locator)


def test_validate_storage_relative_locator_rejects_non_string() -> None:
    with pytest.raises(TypeError):
        validate_storage_relative_locator(None)  # type: ignore[arg-type]


def test_validate_storage_relative_locator_rejects_bucket_id_drift() -> None:
    """§4.2 负向：分桶日期与 id 内嵌 48 bit 毫秒 UTC 日期漂移 MUST
    fail-closed；断言只凭 locator 字符串自足判定，不依赖另存 created_at。"""
    sid = make_session_id_at(JUNE_1)
    # 同日桶通过（基线）。
    validate_storage_relative_locator(f"sessions/2026/06/01/{sid}")
    # 漂移到相邻日、异年同日、以及跨月，一律 fail-closed。
    with pytest.raises(ValueError, match="分桶与 id 漂移"):
        validate_storage_relative_locator(f"sessions/2026/06/02/{sid}")
    with pytest.raises(ValueError, match="分桶与 id 漂移"):
        validate_storage_relative_locator(f"sessions/2026/05/01/{sid}")
    with pytest.raises(ValueError, match="分桶与 id 漂移"):
        validate_storage_relative_locator(f"sessions/2025/06/01/{sid}")


# ----------------------------------------------------------------------
# 验证器：路径预算
# ----------------------------------------------------------------------


def test_validate_path_budget_accepts_normal_path(tmp_path: Path) -> None:
    validate_path_budget(tmp_path / "sessions", "2026/06/01/" + make_session_id())


def test_validate_path_budget_rejects_long_component(tmp_path: Path) -> None:
    base = tmp_path / ("a" * 300)
    with pytest.raises(ValueError, match="组件"):
        validate_path_budget(base, "2026/06/01/" + make_session_id())


def test_validate_path_budget_rejects_long_total(tmp_path: Path) -> None:
    # 18 个 250 字符组件：每个组件 ≤255 bytes，但总长超过 4096 bytes
    base = tmp_path.joinpath(*(["b" * 250] * 18))
    with pytest.raises(ValueError, match="总长"):
        validate_path_budget(base, "2026/06/01/" + make_session_id())


# ----------------------------------------------------------------------
# store 基础：schema / 连接约定 / user_version
# ----------------------------------------------------------------------


def test_store_initializes_wal_and_pragmas(store: SessionCatalogStore) -> None:
    assert (
        str(store.connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        == "wal"
    )
    assert int(store.connection.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
    assert int(store.connection.execute("PRAGMA busy_timeout").fetchone()[0]) == 5000
    assert int(store.connection.execute("PRAGMA user_version").fetchone()[0]) == 18


def test_store_does_not_create_sessions_root(
    store: SessionCatalogStore, sessions_root: Path
) -> None:
    assert not sessions_root.exists()


def test_store_rejects_unknown_user_version(
    tmp_path: Path, sessions_root: Path,
    external_catalog_connection: Callable[[Path], sqlite3.Connection],
) -> None:
    database_path = tmp_path / "navigation" / "session-catalog.sqlite"
    first = SessionCatalogStore(database_path, sessions_root)
    first.close()
    connection = external_catalog_connection(database_path)
    try:
        connection.execute("PRAGMA user_version = 99")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(RuntimeError, match="user_version"):
        SessionCatalogStore(database_path, sessions_root)


def test_store_reopens_existing_database(
    tmp_path: Path, sessions_root: Path
) -> None:
    database_path = tmp_path / "navigation" / "session-catalog.sqlite"
    first = SessionCatalogStore(database_path, sessions_root)
    folder_id = make_session_id()
    first.create_folder(folder_id, WORKSPACE_ID, None, "持久文件夹")
    first.close()
    second = SessionCatalogStore(database_path, sessions_root)
    try:
        assert second.get_node(folder_id).display_name == "持久文件夹"
        assert int(second.connection.execute("PRAGMA user_version").fetchone()[0]) == 18
    finally:
        second.close()


def test_closed_store_rejects_operations(store: SessionCatalogStore) -> None:
    store.close()
    with pytest.raises(RuntimeError, match="已关闭"):
        store.get_node(make_session_id())


# ----------------------------------------------------------------------
# CRUD 全路径
# ----------------------------------------------------------------------


def test_create_folder_roundtrip(store: SessionCatalogStore) -> None:
    folder_id = make_session_id()
    node = store.create_folder(folder_id, WORKSPACE_ID, None, "根文件夹")
    assert node.node_id == folder_id
    assert node.kind == "folder"
    assert node.parent_node_id is None
    assert node.display_name == "根文件夹"
    assert node.state == "active"
    assert node.revision == 1
    assert node.workspace_id == WORKSPACE_ID
    assert node.created_at is None
    assert node.storage_relative_locator is None
    assert node.main_thread_id is None
    assert store.get_node(folder_id) == node


def test_create_session_node_roundtrip(store: SessionCatalogStore) -> None:
    node = create_session(store, display_name="子会话")
    assert node.kind == "session"
    assert node.state == "active"
    assert node.revision == 1
    assert node.created_at == "2026-06-01T12:00:00+00:00"
    assert node.storage_relative_locator == f"sessions/2026/06/01/{node.node_id}"
    assert node.main_thread_id.startswith("thr_")
    assert len(node.main_thread_id) == 36
    assert store.get_node(node.node_id) == node


def test_node_projection_follows_commits_on_both_connections(store: SessionCatalogStore) -> None:
    node = create_session(store)
    assert store.get_node(node.node_id) == node
    with closing(SessionCatalogStore(store.database_path, store.sessions_root)) as other:
        renamed = other.rename_node(node.node_id, "另一连接已提交")
        assert store.get_node(node.node_id) == renamed
        local = store.rename_node(node.node_id, "本连接已提交")
        assert store.get_node(node.node_id) == local
        with pytest.raises(RuntimeError, match="取消改名"), store.write_transaction() as connection:
            connection.execute("UPDATE nodes SET display_name='未提交' WHERE node_id=?", (node.node_id,))
            assert store.get_node(node.node_id, connection=connection).display_name == "未提交"
            raise RuntimeError("取消改名")
        assert store.get_node(node.node_id) == local


def test_rename_node_bumps_revision(store: SessionCatalogStore) -> None:
    folder = store.create_folder(make_session_id(), WORKSPACE_ID, None, "旧名")
    renamed = store.rename_node(folder.node_id, "新名")
    assert renamed.display_name == "新名"
    assert renamed.revision == 2
    assert store.get_node(folder.node_id).revision == 2


def test_rename_node_rejects_empty_name(store: SessionCatalogStore) -> None:
    folder = store.create_folder(make_session_id(), WORKSPACE_ID, None, "名字")
    with pytest.raises(ValueError, match="显示名"):
        store.rename_node(folder.node_id, "")


def test_rename_node_missing_node_raises_keyerror(store: SessionCatalogStore) -> None:
    with pytest.raises(KeyError):
        store.rename_node(make_session_id(), "新名")


def test_move_node_bumps_revision(store: SessionCatalogStore, tree: CatalogTree) -> None:
    moved = store.move_node(tree.session_s2, tree.folder_a)
    assert moved.parent_node_id == tree.folder_a
    assert moved.revision == 2
    assert tree.session_s2 in store.descendant_session_ids(tree.folder_a)


def test_move_node_to_root(store: SessionCatalogStore, tree: CatalogTree) -> None:
    moved = store.move_node(tree.session_s2, None)
    assert moved.parent_node_id is None
    assert moved.revision == 2
    assert store.descendant_session_ids(tree.session_s1) == [tree.session_s3]


def test_set_node_state_active_to_deleting(store: SessionCatalogStore) -> None:
    folder = store.create_folder(make_session_id(), WORKSPACE_ID, None, "待删除")
    updated = store.set_node_state(folder.node_id, "deleting")
    assert updated.state == "deleting"
    assert updated.revision == 2


def test_set_node_state_rejects_revival(store: SessionCatalogStore) -> None:
    folder = store.create_folder(make_session_id(), WORKSPACE_ID, None, "已删除")
    store.set_node_state(folder.node_id, "deleting")
    with pytest.raises(RuntimeError, match="不可复活"):
        store.set_node_state(folder.node_id, "active")


def test_set_node_state_rejects_same_state(store: SessionCatalogStore) -> None:
    folder = store.create_folder(make_session_id(), WORKSPACE_ID, None, "活跃")
    with pytest.raises(RuntimeError, match="无变化"):
        store.set_node_state(folder.node_id, "active")


def test_set_node_state_rejects_unknown_state(store: SessionCatalogStore) -> None:
    folder = store.create_folder(make_session_id(), WORKSPACE_ID, None, "任意")
    with pytest.raises(ValueError, match="状态"):
        store.set_node_state(folder.node_id, "paused")


def test_count_children(store: SessionCatalogStore, tree: CatalogTree) -> None:
    assert store.count_children(tree.folder_a) == 2
    assert store.count_children(tree.session_s1) == 2
    assert store.count_children(tree.folder_b) == 1
    assert store.count_children(tree.session_s5) == 0


def test_count_children_missing_node_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.count_children(make_session_id())


def test_get_node_missing_raises_keyerror(store: SessionCatalogStore) -> None:
    with pytest.raises(KeyError, match="不存在"):
        store.get_node(make_session_id())


# ----------------------------------------------------------------------
# 约束：CHECK / UNIQUE（直接 SQL 注入验证 DDL 约束）
# ----------------------------------------------------------------------


def test_folder_with_locator_rejected_by_check(store: SessionCatalogStore) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, state, "
            "revision, workspace_id, storage_relative_locator) "
            "VALUES (?, 'folder', NULL, 'f', 'active', 1, ?, ?)",
            (make_session_id(), WORKSPACE_ID, "sessions/2026/06/01/x"),
        )


def test_folder_with_main_thread_rejected_by_check(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, state, "
            "revision, workspace_id, main_thread_id) "
            "VALUES (?, 'folder', NULL, 'f', 'active', 1, ?, ?)",
            (make_session_id(), WORKSPACE_ID, make_thread_id()),
        )


def test_session_missing_created_at_rejected_by_check(
    store: SessionCatalogStore,
) -> None:
    session_id = make_session_id()
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, state, revision, workspace_id, storage_relative_locator, main_thread_id, session_kind, updated_at) VALUES (?, 'session', NULL, 's', 'active', 1, ?, ?, ?, 'normal', '2026-06-01T12:00:00+00:00')",
            (
                session_id,
                WORKSPACE_ID,
                f"sessions/2026/06/01/{session_id}",
                make_thread_id(),
            ),
        )


def test_session_missing_locator_rejected_by_check(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, state, revision, workspace_id, created_at, main_thread_id, session_kind, updated_at) VALUES (?, 'session', NULL, 's', 'active', 1, ?, ?, ?, 'normal', '2026-06-01T12:00:00+00:00')",
            (
                make_session_id(),
                WORKSPACE_ID,
                "2026-06-01T12:00:00+00:00",
                make_thread_id(),
            ),
        )


def test_session_missing_main_thread_rejected_by_check(
    store: SessionCatalogStore,
) -> None:
    session_id = make_session_id()
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, state, revision, workspace_id, created_at, storage_relative_locator, session_kind, updated_at) VALUES (?, 'session', NULL, 's', 'active', 1, ?, ?, ?, 'normal', '2026-06-01T12:00:00+00:00')",
            (
                session_id,
                WORKSPACE_ID,
                "2026-06-01T12:00:00+00:00",
                f"sessions/2026/06/01/{session_id}",
            ),
        )


def test_invalid_kind_rejected_by_check(store: SessionCatalogStore) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, state, "
            "revision, workspace_id) VALUES (?, 'workspace', NULL, 'w', 'active', 1, ?)",
            (make_session_id(), WORKSPACE_ID),
        )


def test_invalid_state_rejected_by_check(store: SessionCatalogStore) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, state, "
            "revision, workspace_id) VALUES (?, 'folder', NULL, 'f', 'paused', 1, ?)",
            (make_session_id(), WORKSPACE_ID),
        )


def test_duplicate_node_id_rejected(store: SessionCatalogStore) -> None:
    folder_id = make_session_id_at(JUNE_1)
    store.create_folder(folder_id, WORKSPACE_ID, None, "第一个")
    with pytest.raises(RuntimeError, match="已存在"):
        store.create_folder(folder_id, WORKSPACE_ID, None, "第二个")
    # 同一 node_id 换 kind 也拒绝
    with pytest.raises(RuntimeError, match="已存在"):
        store.create_session_node(
            folder_id,
            WORKSPACE_ID,
            None,
            "同名 session",
            datetime(2026, 6, 1, tzinfo=UTC),
            f"sessions/2026/06/01/{folder_id}",
            make_thread_id(),
        )


def test_duplicate_main_thread_rejected(store: SessionCatalogStore) -> None:
    thread_id = make_thread_id()
    first_id = make_session_id_at(JUNE_1)
    store.create_session_node(
        first_id,
        WORKSPACE_ID,
        None,
        "第一个",
        datetime(2026, 6, 1, tzinfo=UTC),
        f"sessions/2026/06/01/{first_id}",
        thread_id,
    )
    second_id = make_session_id_at(JUNE_1)
    with pytest.raises(RuntimeError, match="main_thread_id"):
        store.create_session_node(
            second_id,
            WORKSPACE_ID,
            None,
            "第二个",
            datetime(2026, 6, 1, tzinfo=UTC),
            f"sessions/2026/06/01/{second_id}",
            thread_id,
        )


def test_same_main_thread_across_workspaces_allowed(
    store: SessionCatalogStore,
) -> None:
    thread_id = make_thread_id()
    first_id = make_session_id_at(JUNE_1)
    store.create_session_node(
        first_id,
        WORKSPACE_ID,
        None,
        "ws1 会话",
        datetime(2026, 6, 1, tzinfo=UTC),
        f"sessions/2026/06/01/{first_id}",
        thread_id,
    )
    second_id = make_session_id_at(JUNE_1)
    node = store.create_session_node(
        second_id,
        OTHER_WORKSPACE_ID,
        None,
        "ws2 会话",
        datetime(2026, 6, 1, tzinfo=UTC),
        f"sessions/2026/06/01/{second_id}",
        thread_id,
    )
    assert node.workspace_id == OTHER_WORKSPACE_ID


def test_duplicate_locator_rejected_by_unique_constraint(
    store: SessionCatalogStore,
) -> None:
    # store 层 locator 叶名必须等于 node_id，因此同 locator 重复只能通过
    # 直接 SQL 注入触发 UNIQUE (workspace_id, storage_relative_locator)。
    session_id = make_session_id()
    locator = f"sessions/2026/06/01/{session_id}"
    store.connection.execute(
        "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, title_source, state, revision, workspace_id, created_at, storage_relative_locator, main_thread_id, session_kind, updated_at) VALUES (?, 'session', NULL, 'a', 'user', 'active', 1, ?, ?, ?, ?, 'normal', '2026-06-01T12:00:00+00:00')",
        (
            session_id,
            WORKSPACE_ID,
            "2026-06-01T12:00:00+00:00",
            locator,
            make_thread_id(),
        ),
    )
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, title_source, state, revision, workspace_id, created_at, storage_relative_locator, main_thread_id, session_kind, updated_at) VALUES (?, 'session', NULL, 'b', 'user', 'active', 1, ?, ?, ?, ?, 'normal', '2026-06-01T12:00:00+00:00')",
            (
                make_session_id(),
                WORKSPACE_ID,
                "2026-06-01T12:00:00+00:00",
                locator,
                make_thread_id(),
            ),
        )


# ----------------------------------------------------------------------
# CTE：descendant_session_ids / breadcrumb / nearest_session_ancestor
# ----------------------------------------------------------------------


def test_descendant_session_ids_nested_tree(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    assert store.descendant_session_ids(tree.folder_a) == sorted(
        [
            tree.session_s1,
            tree.session_s2,
            tree.session_s3,
            tree.session_s4,
        ]
    )
    assert store.descendant_session_ids(tree.session_s1) == sorted(
        [tree.session_s2, tree.session_s3]
    )
    assert store.descendant_session_ids(tree.folder_b) == [tree.session_s3]
    assert store.descendant_session_ids(tree.session_s5) == []


def test_descendant_session_ids_excludes_self(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    # 自身是 session 也不包含自身（include_self=False 语义）
    assert tree.session_s1 not in store.descendant_session_ids(tree.session_s1)
    assert tree.folder_a not in store.descendant_session_ids(tree.folder_a)


def test_descendant_session_ids_missing_node_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.descendant_session_ids(make_session_id())


def test_breadcrumb(store: SessionCatalogStore, tree: CatalogTree) -> None:
    chain = store.breadcrumb(tree.session_s3)
    assert [node.node_id for node in chain] == [
        tree.folder_a,
        tree.session_s1,
        tree.folder_b,
        tree.session_s3,
    ]


def test_breadcrumb_root_level_node(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    assert [node.node_id for node in store.breadcrumb(tree.folder_a)] == [tree.folder_a]
    assert [node.node_id for node in store.breadcrumb(tree.session_s5)] == [
        tree.session_s5
    ]


def test_breadcrumb_missing_node_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.breadcrumb(make_session_id())


def test_nearest_session_ancestor(store: SessionCatalogStore, tree: CatalogTree) -> None:
    # s3 的父是 folder_b，folder_b 的父是 s1（session）
    assert store.nearest_session_ancestor(tree.session_s3) == tree.session_s1
    assert store.nearest_session_ancestor(tree.folder_b) == tree.session_s1
    assert store.nearest_session_ancestor(tree.session_s2) == tree.session_s1


def test_nearest_session_ancestor_none_for_root_chain(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    # s1 的父是 folder_a（folder），folder_a 的父是 None → 无 session 祖先
    assert store.nearest_session_ancestor(tree.session_s1) is None
    assert store.nearest_session_ancestor(tree.session_s4) is None
    assert store.nearest_session_ancestor(tree.folder_a) is None
    assert store.nearest_session_ancestor(tree.session_s5) is None


def test_nearest_session_ancestor_excludes_self(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    # s1 自身是 session，但结果不含自身（传 parent 语义）
    assert store.nearest_session_ancestor(tree.session_s1) is None


def test_nearest_session_ancestor_missing_node_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.nearest_session_ancestor(make_session_id())


def test_get_session_by_main_thread(store: SessionCatalogStore) -> None:
    session_id = make_session_id_at(JUNE_1)
    thread_id = make_thread_id()
    store.create_session_node(
        session_id,
        WORKSPACE_ID,
        None,
        "主线程会话",
        datetime(2026, 6, 1, tzinfo=UTC),
        f"sessions/2026/06/01/{session_id}",
        thread_id,
    )
    node = store.get_session_by_main_thread(WORKSPACE_ID, thread_id)
    assert node.node_id == session_id
    assert node.main_thread_id == thread_id


def test_get_session_by_main_thread_missing_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.get_session_by_main_thread(WORKSPACE_ID, make_thread_id())


# ----------------------------------------------------------------------
# 环拒绝
# ----------------------------------------------------------------------


def test_move_node_to_self_rejected(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    with pytest.raises(RuntimeError, match="自身"):
        store.move_node(tree.session_s1, tree.session_s1)


def test_move_node_to_child_rejected(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    with pytest.raises(RuntimeError, match="循环"):
        store.move_node(tree.session_s1, tree.session_s2)


def test_move_node_to_deep_descendant_rejected(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    with pytest.raises(RuntimeError, match="循环"):
        store.move_node(tree.folder_a, tree.session_s3)


def test_move_node_to_descendant_folder_rejected(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    with pytest.raises(RuntimeError, match="循环"):
        store.move_node(tree.session_s1, tree.folder_b)


# ----------------------------------------------------------------------
# 跨 workspace
# ----------------------------------------------------------------------


def test_move_node_across_workspace_rejected(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    other_root = store.create_folder(
        make_session_id(), OTHER_WORKSPACE_ID, None, "其他工作区根"
    )
    with pytest.raises(RuntimeError, match="其他 workspace"):
        store.move_node(tree.session_s1, other_root.node_id)


def test_create_folder_under_cross_workspace_parent_rejected(
    store: SessionCatalogStore,
) -> None:
    other_root = store.create_folder(
        make_session_id(), OTHER_WORKSPACE_ID, None, "其他工作区根"
    )
    with pytest.raises(RuntimeError, match="其他 workspace"):
        store.create_folder(
            make_session_id(), WORKSPACE_ID, other_root.node_id, "跨工作区子节点"
        )


def test_create_session_under_cross_workspace_parent_rejected(
    store: SessionCatalogStore,
) -> None:
    other_root = store.create_folder(
        make_session_id(), OTHER_WORKSPACE_ID, None, "其他工作区根"
    )
    with pytest.raises(RuntimeError, match="其他 workspace"):
        create_session(store, parent_node_id=other_root.node_id)


def test_verify_consistency_detects_cross_workspace(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    # 直接 SQL 注入：把 s2 的 workspace 改成独立值，违反父子同 workspace
    store.connection.execute(
        "UPDATE nodes SET workspace_id = 'ws-injected' WHERE node_id = ?",
        (tree.session_s2,),
    )
    with pytest.raises(RuntimeError, match="workspace 不一致"):
        store.verify_workspace_consistency(workspace_id=WORKSPACE_ID)


def test_verify_consistency_detects_cycle(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    # 直接 SQL 注入：把根 folder_a 的父指回其深层后代，制造环
    store.connection.execute(
        "UPDATE nodes SET parent_node_id = ? WHERE node_id = ?",
        (tree.session_s3, tree.folder_a),
    )
    with pytest.raises(RuntimeError, match="循环"):
        store.verify_workspace_consistency(workspace_id=WORKSPACE_ID)


def test_verify_consistency_detects_missing_parent(
    store: SessionCatalogStore,
    external_catalog_connection: Callable[[Path], sqlite3.Connection],
) -> None:
    # 关闭外键的直连写入孤儿节点（模拟绕过软件的写入）
    connection = external_catalog_connection(store.database_path)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, state, "
            "revision, workspace_id) VALUES (?, 'folder', ?, '孤儿', 'active', 1, ?)",
            (make_session_id(), make_session_id(), WORKSPACE_ID),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(RuntimeError, match="父节点缺失"):
        store.verify_workspace_consistency(workspace_id=WORKSPACE_ID)


def test_verify_consistency_passes_healthy_tree(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    store.verify_workspace_consistency(workspace_id=WORKSPACE_ID)


# ----------------------------------------------------------------------
# gate / fence 原语
# ----------------------------------------------------------------------


async def test_navigation_topology_gate_mutual_exclusion(tmp_path: Path) -> None:
    gate = NavigationTopologyGate(tmp_path / "sessions")
    events: list[str] = []

    async def worker(name: str) -> None:
        async with gate.exclusive():
            events.append(f"{name}:enter")
            await asyncio.sleep(0.01)
            events.append(f"{name}:exit")

    await asyncio.gather(worker("a"), worker("b"))
    # 互斥：先进入者必须先退出，另一协程的 enter 只能排在其后
    assert [event.split(":")[1] for event in events] == [
        "enter",
        "exit",
        "enter",
        "exit",
    ]
    assert events[0].split(":")[0] == events[1].split(":")[0]
    assert events[2].split(":")[0] == events[3].split(":")[0]
    assert events[0].split(":")[0] != events[2].split(":")[0]


def test_session_lifecycle_gate_validates_and_paths(tmp_path: Path) -> None:
    gate = SessionLifecycleGate(tmp_path / "sessions")
    assert gate.gates_root == tmp_path / "navigation" / "session-lifecycle-gates"
    with pytest.raises(ValueError):
        gate.exclusive("非法ID")
    with pytest.raises(ValueError):
        gate.shared("非法ID")


def test_fence_cas_success_advances_generation() -> None:
    fence = SessionLifecycleFence()
    assert fence.state == "active"
    assert fence.generation == 0
    assert fence.cas_transition(0, "deleting") is True
    assert fence.state == "deleting"
    assert fence.generation == 1


def test_fence_cas_wrong_generation_rejected() -> None:
    fence = SessionLifecycleFence()
    assert fence.cas_transition(1, "deleting") is False
    assert fence.state == "active"
    assert fence.generation == 0


def test_fence_rejects_revival() -> None:
    fence = SessionLifecycleFence()
    assert fence.cas_transition(0, "deleting") is True
    assert fence.cas_transition(1, "active") is False
    assert fence.state == "deleting"
    assert fence.generation == 1


def test_fence_rejects_same_state_transition() -> None:
    fence = SessionLifecycleFence()
    assert fence.cas_transition(0, "active") is False
    assert fence.state == "active"
    assert fence.generation == 0


def test_fence_rejects_unknown_state() -> None:
    fence = SessionLifecycleFence()
    with pytest.raises(ValueError, match="状态"):
        fence.cas_transition(0, "paused")


def test_fence_rejects_invalid_initial_state() -> None:
    with pytest.raises(ValueError, match="状态"):
        SessionLifecycleFence(state="paused")


# ----------------------------------------------------------------------
# 分页：list_children
# ----------------------------------------------------------------------


def test_list_children_pagination(store: SessionCatalogStore) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "分页父")
    child_ids = sorted(make_session_id() for _ in range(5))
    for index, child_id in enumerate(child_ids):
        store.create_folder(child_id, WORKSPACE_ID, parent.node_id, f"子节点 {index}")

    page1, cursor1, has_more1 = store.list_children(parent.node_id, limit=2)
    assert [node.node_id for node in page1] == child_ids[:2]
    assert has_more1 is True
    assert cursor1 == child_ids[1]

    page2, cursor2, has_more2 = store.list_children(
        parent.node_id, limit=2, cursor=cursor1
    )
    assert [node.node_id for node in page2] == child_ids[2:4]
    assert has_more2 is True
    assert cursor2 == child_ids[3]

    page3, cursor3, has_more3 = store.list_children(
        parent.node_id, limit=2, cursor=cursor2
    )
    assert [node.node_id for node in page3] == child_ids[4:]
    assert has_more3 is False
    assert cursor3 is None


def test_list_children_cursor_stable_across_pages(
    store: SessionCatalogStore,
) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "分页父")
    child_ids = sorted(make_session_id() for _ in range(7))
    for index, child_id in enumerate(child_ids):
        store.create_folder(child_id, WORKSPACE_ID, parent.node_id, f"子节点 {index}")

    collected: list[str] = []
    cursor: str | None = None
    for _ in range(10):
        items, next_cursor, has_more = store.list_children(
            parent.node_id, limit=3, cursor=cursor
        )
        collected.extend(node.node_id for node in items)
        cursor = next_cursor
        if not has_more:
            break
    assert collected == child_ids


def test_list_children_exact_page_has_more_false(
    store: SessionCatalogStore,
) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "分页父")
    for index in range(3):
        store.create_folder(
            make_session_id(), WORKSPACE_ID, parent.node_id, f"子节点 {index}"
        )
    items, cursor, has_more = store.list_children(parent.node_id, limit=3)
    assert len(items) == 3
    assert has_more is False
    assert cursor is None


def test_list_children_root_level(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    items, cursor, has_more = store.list_children(None, limit=10)
    assert [node.node_id for node in items] == sorted(
        [tree.folder_a, tree.session_s5]
    )
    assert has_more is False
    assert cursor is None


def test_list_children_rejects_invalid_limit(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    with pytest.raises(ValueError, match="limit"):
        store.list_children(tree.folder_a, limit=0)
    with pytest.raises(ValueError, match="limit"):
        store.list_children(tree.folder_a, limit=-1)


def test_list_children_missing_parent_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.list_children(make_session_id(), limit=5)


# ----------------------------------------------------------------------
# parent 校验
# ----------------------------------------------------------------------


def test_create_folder_missing_parent_rejected(store: SessionCatalogStore) -> None:
    with pytest.raises(KeyError):
        store.create_folder(
            make_session_id(), WORKSPACE_ID, make_session_id(), "孤儿"
        )


def test_create_folder_deleting_parent_rejected(store: SessionCatalogStore) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "将删除")
    store.set_node_state(parent.node_id, "deleting")
    with pytest.raises(RuntimeError, match="正在删除"):
        store.create_folder(make_session_id(), WORKSPACE_ID, parent.node_id, "子")


def test_create_session_missing_parent_rejected(store: SessionCatalogStore) -> None:
    with pytest.raises(KeyError):
        create_session(store, parent_node_id=make_session_id())


def test_create_session_deleting_parent_rejected(store: SessionCatalogStore) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "将删除")
    store.set_node_state(parent.node_id, "deleting")
    with pytest.raises(RuntimeError, match="正在删除"):
        create_session(store, parent_node_id=parent.node_id)


def test_move_node_to_deleting_parent_rejected(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    target = store.create_folder(make_session_id(), WORKSPACE_ID, None, "将删除")
    store.set_node_state(target.node_id, "deleting")
    with pytest.raises(RuntimeError, match="正在删除"):
        store.move_node(tree.session_s2, target.node_id)


def test_move_node_rejects_deleting_node_out_of_subtree(
    store: SessionCatalogStore,
) -> None:
    """deleting 子树内的 node 不得被移出到正常拓扑（否则随后 finish 仍
    tombstone，形成「搬进去又自己消失」的伪成功）。"""
    ids = build_delete_tree(store)
    keep = store.create_folder(make_session_id(), WORKSPACE_ID, None, "正常父")
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    # 被移动节点自身 deleting：即使新父正常也拒绝。
    with pytest.raises(RuntimeError, match="被移动节点正在删除"):
        store.move_node(ids["s2"], keep.node_id)
    # 未发生任何写入：s2 父关系保持冻结前的值。
    assert store.get_node(ids["s2"]).parent_node_id == ids["s1"]
    # 对照 1：新父 deleting 时同样拒绝（父校验既有行为不回归）。
    with pytest.raises(RuntimeError, match="正在删除"):
        store.move_node(keep.node_id, ids["root"])
    # 对照 2：子树外的正常节点移动到另一正常父节点仍被接受。
    other = store.create_folder(make_session_id(), WORKSPACE_ID, None, "另一正常父")
    moved = store.move_node(keep.node_id, other.node_id)
    assert moved.parent_node_id == other.node_id


def test_list_pending_subtree_delete_records_filters_terminal_states(
    store: SessionCatalogStore,
) -> None:
    """列出恢复入口只返回未终结（preparing/deleting/draining）的 record。"""
    first = build_delete_tree(store)
    second = build_delete_tree(store, root_name="另一删除根")
    create_subtree_record(store, key="del-preparing", root_node_id=first["root"])
    create_subtree_record(store, key="del-draining", root_node_id=second["root"])
    store.mark_subtree_deleting("del-preparing")
    store.mark_subtree_deleting("del-draining")
    for session_id in (second["s1"], second["s2"], second["s3"]):
        store.record_drain_progress("del-draining", session_id)
    pending = store.list_pending_subtree_delete_records(WORKSPACE_ID)
    assert {
        (record.subtree_delete_idempotency_key, record.state) for record in pending
    } == {
        ("del-preparing", "deleting"),
        ("del-draining", "draining"),
    }
    # completed 与 aborted 不进入恢复面。
    store.finish_subtree_delete("del-draining")
    store.abort_subtree_delete("del-preparing", "人工中止")
    assert store.list_pending_subtree_delete_records(WORKSPACE_ID) == []


def test_list_pending_subtree_delete_records_scoped_to_workspace(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, key="del-key-1", root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    assert [
        record.subtree_delete_idempotency_key
        for record in store.list_pending_subtree_delete_records(WORKSPACE_ID)
    ] == ["del-key-1"]
    assert (
        store.list_pending_subtree_delete_records(OTHER_WORKSPACE_ID) == []
    )


# ----------------------------------------------------------------------
# locator 日期 / created_at 一致性与路径预算
# ----------------------------------------------------------------------


def test_create_session_locator_date_mismatch_rejected(
    store: SessionCatalogStore,
) -> None:
    session_id = make_session_id()
    with pytest.raises(ValueError, match="UTC 日期"):
        store.create_session_node(
            session_id,
            WORKSPACE_ID,
            None,
            "日期不一致",
            datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            f"sessions/2026/06/02/{session_id}",
            make_thread_id(),
        )


def test_create_session_locator_utc_date_semantics(
    store: SessionCatalogStore,
) -> None:
    # +08:00 时区的 20:00 是 UTC 12:00，locator 必须用 UTC 日期
    plus8 = timezone(timedelta(hours=8))
    moment = datetime(2026, 6, 1, 20, 0, tzinfo=plus8)
    session_id = make_session_id_at(moment)
    node = store.create_session_node(
        session_id,
        WORKSPACE_ID,
        None,
        "时区会话",
        moment,
        f"sessions/2026/06/01/{session_id}",
        make_thread_id(),
    )
    assert node.storage_relative_locator == f"sessions/2026/06/01/{session_id}"
    # UTC 日期是 06-01，用 06-02 的 locator 被拒
    other_id = make_session_id_at(moment)
    with pytest.raises(ValueError, match="UTC 日期"):
        store.create_session_node(
            other_id,
            WORKSPACE_ID,
            None,
            "时区会话2",
            moment,
            f"sessions/2026/06/02/{other_id}",
            make_thread_id(),
        )


def test_create_session_naive_created_at_rejected(
    store: SessionCatalogStore,
) -> None:
    session_id = make_session_id_at(JUNE_1)
    with pytest.raises(ValueError, match="时区"):
        store.create_session_node(
            session_id,
            WORKSPACE_ID,
            None,
            "无时区会话",
            datetime(2026, 6, 1, 12, 0),  # type: ignore[arg-type]  # noqa: DTZ001 - 故意构造 naive datetime 验证拒绝
            f"sessions/2026/06/01/{session_id}",
            make_thread_id(),
        )


def test_create_session_non_datetime_created_at_rejected(
    store: SessionCatalogStore,
) -> None:
    session_id = make_session_id_at(JUNE_1)
    with pytest.raises(TypeError, match="created_at"):
        store.create_session_node(
            session_id,
            WORKSPACE_ID,
            None,
            "非时间会话",
            "2026-06-01",  # type: ignore[arg-type]
            f"sessions/2026/06/01/{session_id}",
            make_thread_id(),
        )


def test_create_session_none_created_at_rejected(
    store: SessionCatalogStore,
) -> None:
    session_id = make_session_id_at(JUNE_1)
    with pytest.raises(TypeError, match="created_at"):
        store.create_session_node(
            session_id,
            WORKSPACE_ID,
            None,
            "空时间会话",
            None,  # type: ignore[arg-type]
            f"sessions/2026/06/01/{session_id}",
            make_thread_id(),
        )


def test_create_session_none_main_thread_rejected(
    store: SessionCatalogStore,
) -> None:
    session_id = make_session_id()
    with pytest.raises(TypeError):
        store.create_session_node(
            session_id,
            WORKSPACE_ID,
            None,
            "空主线程会话",
            datetime(2026, 6, 1, tzinfo=UTC),
            f"sessions/2026/06/01/{session_id}",
            None,  # type: ignore[arg-type]
        )


def test_create_session_none_locator_rejected(store: SessionCatalogStore) -> None:
    session_id = make_session_id()
    with pytest.raises(TypeError):
        store.create_session_node(
            session_id,
            WORKSPACE_ID,
            None,
            "空定位会话",
            datetime(2026, 6, 1, tzinfo=UTC),
            None,  # type: ignore[arg-type]
            make_thread_id(),
        )


def test_create_session_locator_leaf_mismatch_rejected(
    store: SessionCatalogStore,
) -> None:
    session_id = make_session_id_at(JUNE_1)
    with pytest.raises(ValueError, match="叶名"):
        store.create_session_node(
            session_id,
            WORKSPACE_ID,
            None,
            "叶名不一致会话",
            datetime(2026, 6, 1, tzinfo=UTC),
            f"sessions/2026/06/01/{make_session_id_at(JUNE_1)}",
            make_thread_id(),
        )


def test_create_session_path_budget_component_rejected(
    tmp_path: Path,
) -> None:
    # 用超长 sessions_root 前缀构造组件超限
    sessions_root = tmp_path / ("a" * 300)
    catalog = SessionCatalogStore(
        tmp_path / "navigation" / "session-catalog.sqlite",
        sessions_root,
    )
    try:
        session_id = make_session_id_at(JUNE_1)
        with pytest.raises(ValueError, match="组件"):
            catalog.create_session_node(
                session_id,
                WORKSPACE_ID,
                None,
                "超预算会话",
                datetime(2026, 6, 1, tzinfo=UTC),
                f"sessions/2026/06/01/{session_id}",
                make_thread_id(),
            )
    finally:
        catalog.close()


def test_create_session_path_budget_total_rejected(tmp_path: Path) -> None:
    # 用超长 sessions_root 前缀构造总长超限（每个组件 ≤255 bytes）
    sessions_root = tmp_path.joinpath(*(["b" * 250] * 18))
    catalog = SessionCatalogStore(
        tmp_path / "navigation" / "session-catalog.sqlite",
        sessions_root,
    )
    try:
        session_id = make_session_id_at(JUNE_1)
        with pytest.raises(ValueError, match="总长"):
            catalog.create_session_node(
                session_id,
                WORKSPACE_ID,
                None,
                "超预算会话",
                datetime(2026, 6, 1, tzinfo=UTC),
                f"sessions/2026/06/01/{session_id}",
                make_thread_id(),
            )
    finally:
        catalog.close()


def test_resolve_session_locator(store: SessionCatalogStore) -> None:
    session_id = make_session_id_at(JUNE_1)
    locator = f"sessions/2026/06/01/{session_id}"
    resolved = store.resolve_session_locator(locator)
    assert resolved == store.sessions_root / "2026" / "06" / "01" / session_id
    # 只做路径解析，不创建物理目录
    assert not resolved.exists()
    with pytest.raises(ValueError):
        store.resolve_session_locator(f"sessions/2026/13/01/{session_id}")


# ----------------------------------------------------------------------
# SessionCreationRecord journal（8.1-A，R13）
# ----------------------------------------------------------------------


def make_preimage(seed: str) -> str:
    """生成确定性的 preimage_hash 测试值。"""
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def create_record(
    store: SessionCatalogStore,
    *,
    key: str = "key-1",
    workspace_id: str = WORKSPACE_ID,
    parent_node_id: str | None = None,
    display_name: str = "记录会话",
    created_at: datetime | None = None,
    preimage_hash: str = "preimage-A",
    purpose: SessionCreationPurpose = "normal",
    session_metadata_json: str = '{"context_source_session_id":null,"current_agent_id":"default","current_model_plan_id":"default","delegation":null,"kind":"normal"}',
    request_intent_json: str | None = None,
) -> SessionCreationRecord:
    """测试辅助：create-or-get 一个 creation record。"""
    moment = created_at or datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    return store.create_or_get_creation_record(
        idempotency_key=key,
        workspace_id=workspace_id,
        parent_node_id=parent_node_id,
        display_name=display_name,
        purpose=purpose,
        graph_binding=TEST_THREAD_GRAPH_BINDING,
        session_metadata_json=session_metadata_json,
        request_intent_json=request_intent_json,
        preimage_hash=preimage_hash,
        created_at=moment,
        session_id=session_id_for_name_at(key, moment),
        main_thread_id=thread_id_for_name_at(key, moment),
    )


def test_create_or_get_creates_preparing_record(
    store: SessionCatalogStore,
) -> None:
    record = create_record(store, key="key-1")
    assert record.state == "preparing"
    assert record.abort_reason is None
    assert record.session_creation_idempotency_key == "key-1"
    assert record.workspace_id == WORKSPACE_ID
    assert record.display_name == "记录会话"
    assert record.created_at == "2026-06-01T12:00:00+00:00"
    assert record.preimage_hash == "preimage-A"
    assert record.parent_node_id is None
    assert record.parent_revision is None
    validate_session_id(record.session_id)
    validate_thread_id(record.main_thread_id)
    assert record.storage_relative_locator == (
        f"sessions/2026/06/01/{record.session_id}"
    )
    assert record.record_created_at
    assert record.record_updated_at == record.record_created_at
    # record 不发布可见 node
    with pytest.raises(KeyError):
        store.get_node(record.session_id)


def test_creation_record_freezes_purpose_and_metadata(
    store: SessionCatalogStore,
) -> None:
    record = create_record(
        store,
        key="fork-key",
        display_name="分叉会话",
        purpose="context_fork",
        session_metadata_json='{"kind":"context_fork"}',
    )
    assert record.purpose == "context_fork"
    assert record.session_metadata_json == '{"kind":"context_fork"}'
    assert store.list_preparing_creation_records(
        workspace_id=WORKSPACE_ID, purpose="context_fork"
    ) == [record]
    assert store.list_preparing_creation_records(
        workspace_id=WORKSPACE_ID, purpose="normal"
    ) == []


def test_find_context_fork_creation_keeps_aborted_intent_but_hides_deleted_session(
    store: SessionCatalogStore,
) -> None:
    preparing = create_record(store, key="fork-aborted", purpose="context_fork")
    store.abort_creation_record("fork-aborted", "准备失败")
    aborted = store.find_context_fork_creation(preparing.session_id, preparing.main_thread_id)
    assert aborted is not None and aborted.state == "aborted"

    published = create_record(store, key="fork-published", purpose="context_fork")
    store.publish_creation_record("fork-published", expected_purpose="context_fork")
    assert store.find_context_fork_creation(published.session_id, published.main_thread_id) is not None
    store.set_node_state(published.session_id, "deleting")
    assert store.find_context_fork_creation(published.session_id, published.main_thread_id) is None


def test_creation_record_publish_requires_matching_purpose(
    store: SessionCatalogStore,
) -> None:
    create_record(store, key="fork-key", purpose="context_fork")
    with pytest.raises(RuntimeError, match="purpose 与 durable record 不一致"):
        store.publish_creation_record("fork-key", expected_purpose="normal")
    assert store.get_creation_record("fork-key").state == "preparing"


def test_create_or_get_idempotent_same_key_same_preimage(
    store: SessionCatalogStore,
) -> None:
    first = create_record(store, key="key-1", preimage_hash=make_preimage("a"))
    second = create_record(store, key="key-1", preimage_hash=make_preimage("a"))
    assert second == first
    rows = store.connection.execute(
        "SELECT COUNT(*) FROM session_creation_records"
    ).fetchone()
    assert int(rows[0]) == 1


def test_create_or_get_conflicting_preimage_rejected(
    store: SessionCatalogStore,
) -> None:
    create_record(store, key="key-1", preimage_hash=make_preimage("a"))
    with pytest.raises(RuntimeError, match="冲突"):
        create_record(store, key="key-1", preimage_hash=make_preimage("b"))


def test_create_or_get_rejects_purpose_rebind(
    store: SessionCatalogStore,
) -> None:
    create_record(store, key="key-1", purpose="normal")
    with pytest.raises(RuntimeError, match="purpose 冲突"):
        create_record(store, key="key-1", purpose="context_fork")


def test_create_or_get_rejects_metadata_rebind(
    store: SessionCatalogStore,
) -> None:
    create_record(store, key="key-1", session_metadata_json="{}")
    with pytest.raises(RuntimeError, match="metadata 冲突"):
        create_record(
            store,
            key="key-1",
            session_metadata_json='{"kind":"context_fork"}',
        )


def test_create_or_get_freezes_parent_revision(
    store: SessionCatalogStore,
) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "父")
    record = create_record(store, key="key-1", parent_node_id=parent.node_id)
    assert record.parent_node_id == parent.node_id
    assert record.parent_revision == 1
    # 父节点 revision 漂移后，既有 record 冻结值不变（幂等重入不刷新）
    store.rename_node(parent.node_id, "改名")
    again = create_record(store, key="key-1", preimage_hash="preimage-A")
    assert again.parent_revision == 1


def test_create_or_get_rejects_deleting_parent(
    store: SessionCatalogStore,
) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "将删除")
    store.set_node_state(parent.node_id, "deleting")
    with pytest.raises(RuntimeError, match="正在删除"):
        create_record(store, key="key-1", parent_node_id=parent.node_id)


def test_create_or_get_rejects_missing_parent(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        create_record(store, key="key-1", parent_node_id=make_session_id())


def test_create_or_get_rejects_cross_workspace_parent(
    store: SessionCatalogStore,
) -> None:
    other_root = store.create_folder(
        make_session_id(), OTHER_WORKSPACE_ID, None, "其他工作区根"
    )
    with pytest.raises(RuntimeError, match="其他 workspace"):
        create_record(store, key="key-1", parent_node_id=other_root.node_id)


def test_create_or_get_rejects_invalid_created_at(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(TypeError, match="created_at"):
        store.create_or_get_creation_record(
            idempotency_key="key-1",
            workspace_id=WORKSPACE_ID,
            parent_node_id=None,
            display_name="会话",
            purpose="normal",
            graph_binding=TEST_THREAD_GRAPH_BINDING,
            session_metadata_json="{}",
            created_at="2026-06-01",  # type: ignore[arg-type]
            preimage_hash="preimage-A",
        )
    with pytest.raises(ValueError, match="时区"):
        store.create_or_get_creation_record(
            idempotency_key="key-1",
            workspace_id=WORKSPACE_ID,
            parent_node_id=None,
            display_name="会话",
            purpose="normal",
            graph_binding=TEST_THREAD_GRAPH_BINDING,
            session_metadata_json="{}",
            created_at=datetime(2026, 6, 1, 12, 0),  # type: ignore[arg-type]  # noqa: DTZ001 - 故意构造 naive datetime 验证拒绝
            preimage_hash="preimage-A",
        )


def test_get_creation_record_missing_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError, match="不存在"):
        store.get_creation_record("missing-key")


def test_creation_record_session_id_unique_rejected_by_constraint(
    store: SessionCatalogStore,
) -> None:
    record = create_record(store, key="key-1")
    with pytest.raises(sqlite3.IntegrityError, match=r"session_creation_records\.session_id"):
        store.connection.execute(
            "INSERT INTO session_creation_records ("
            "session_creation_idempotency_key, session_id, model_cache_affinity_id, main_thread_id, "
            "workspace_id, parent_node_id, display_name, title_source, purpose, "
            "graph_id, graph_revision, graph_schema_hash, capability_profile_hash, "
            "session_metadata_json, created_at, "
            "storage_relative_locator, preimage_hash, parent_revision, "
            "state, abort_reason, record_created_at, record_updated_at) "
            "VALUES ('key-2', ?, ?, 'thr_" + "0" * 32 + "', ?, NULL, 'x', "
            "'user', 'normal', ?, ?, ?, ?, '{}', ?, ?, 'p', NULL, 'preparing', NULL, ?, ?)",
            (
                record.session_id,
                record.session_id,
                WORKSPACE_ID,
                *TEST_THREAD_GRAPH_BINDING.as_tuple(),
                record.created_at,
                f"sessions/2026/06/01/{make_session_id()}",
                record.record_created_at,
                record.record_created_at,
            ),
        )


def test_creation_record_locator_unique_rejected_by_constraint(
    store: SessionCatalogStore,
) -> None:
    record = create_record(store, key="key-1")
    other_session_id = make_session_id()
    with pytest.raises(sqlite3.IntegrityError, match=r"session_creation_records\.storage_relative_locator"):
        store.connection.execute(
            "INSERT INTO session_creation_records ("
            "session_creation_idempotency_key, session_id, model_cache_affinity_id, main_thread_id, "
            "workspace_id, parent_node_id, display_name, title_source, purpose, "
            "graph_id, graph_revision, graph_schema_hash, capability_profile_hash, "
            "session_metadata_json, created_at, "
            "storage_relative_locator, preimage_hash, parent_revision, "
            "state, abort_reason, record_created_at, record_updated_at) "
            "VALUES ('key-2', ?, ?, ?, ?, NULL, 'x', 'user', 'normal', ?, ?, ?, ?, '{}', ?, ?, "
            "'p', NULL, 'preparing', NULL, ?, ?)",
            (
                other_session_id,
                other_session_id,
                record.main_thread_id,
                WORKSPACE_ID,
                *TEST_THREAD_GRAPH_BINDING.as_tuple(),
                record.created_at,
                record.storage_relative_locator,
                record.record_created_at,
                record.record_created_at,
            ),
        )


def test_creation_record_state_check_rejected_by_constraint(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="state IN"):
        store.connection.execute(
            "INSERT INTO session_creation_records ("
            "session_creation_idempotency_key, session_id, model_cache_affinity_id, main_thread_id, "
            "workspace_id, parent_node_id, display_name, title_source, purpose, "
            "graph_id, graph_revision, graph_schema_hash, capability_profile_hash, "
            "session_metadata_json, created_at, "
            "storage_relative_locator, preimage_hash, parent_revision, "
            "state, abort_reason, record_created_at, record_updated_at) "
            "VALUES ('key-x', ?, ?, ?, ?, NULL, 'x', 'user', 'normal', ?, ?, ?, ?, '{}', ?, ?, 'p', NULL, "
            "'paused', NULL, ?, ?)",
            (
                make_session_id(),
                make_session_id(),
                make_thread_id(),
                WORKSPACE_ID,
                *TEST_THREAD_GRAPH_BINDING.as_tuple(),
                "2026-06-01T12:00:00+00:00",
                f"sessions/2026/06/01/{make_session_id()}",
                "2026-06-01T00:00:00+00:00",
                "2026-06-01T00:00:00+00:00",
            ),
        )


def test_publish_creation_record_publishes_node_and_record(
    store: SessionCatalogStore,
) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "父")
    record = create_record(
        store,
        key="key-1",
        parent_node_id=parent.node_id,
        display_name="发布会话",
    )
    node = store.publish_creation_record("key-1", expected_purpose="normal")
    assert node.node_id == record.session_id
    assert node.kind == "session"
    assert node.state == "active"
    assert node.revision == 1
    assert node.parent_node_id == parent.node_id
    assert node.display_name == "发布会话"
    assert node.workspace_id == WORKSPACE_ID
    assert node.created_at == record.created_at
    assert node.storage_relative_locator == record.storage_relative_locator
    assert node.main_thread_id == record.main_thread_id
    assert store.get_node(record.session_id) == node
    published = store.get_creation_record("key-1")
    assert published.state == "published"
    assert published.abort_reason is None


def test_model_cache_affinity_is_frozen_through_forks_and_source_deletion(store: SessionCatalogStore) -> None:
    origin = create_record(store, key="origin")
    store.publish_creation_record("origin", expected_purpose="normal")

    def fork(key: str, source: str, capture_owner: str, *, workspace_id: str = WORKSPACE_ID) -> str:
        metadata = json.loads(origin.session_metadata_json)
        metadata.update(kind="context_fork", context_source_session_id=source)
        intent = {"source_session_id": source, "capture_decision": {"capture_owner": capture_owner}}
        record = create_record(
            store, key=key, workspace_id=workspace_id, purpose="context_fork", display_name=key,
            session_metadata_json=serialize_session_creation_metadata(metadata),
            request_intent_json=json.dumps(intent, sort_keys=True, separators=(",", ":")),
            preimage_hash=compute_session_creation_preimage_hash(
                workspace_id=workspace_id, parent_node_id=None, title=key, purpose="context_fork",
                graph_binding=TEST_THREAD_GRAPH_BINDING, session_metadata=metadata, request_intent=intent,
            ),
        )
        store.publish_creation_record(key, expected_purpose="context_fork")
        return record.session_id

    child = fork("child", origin.session_id, "local")
    nested = fork("nested", child, "local")
    imported = fork("imported", nested, "source_export", workspace_id=OTHER_WORKSPACE_ID)
    imported_child = fork("imported-child", imported, "local", workspace_id=OTHER_WORKSPACE_ID)
    assert store.get_model_cache_affinity_id(origin.session_id, workspace_id=WORKSPACE_ID) == origin.session_id
    assert store.get_model_cache_affinity_id(imported_child, workspace_id=OTHER_WORKSPACE_ID) == imported
    with pytest.raises(ValueError, match="缺少已发布的模型缓存路由 ID"):
        store.get_model_cache_affinity_id(imported, workspace_id=WORKSPACE_ID)

    create_subtree_record(store, root_node_id=origin.session_id)
    store.mark_subtree_deleting("del-key-1")
    store.record_drain_progress("del-key-1", origin.session_id)
    store.finish_subtree_delete("del-key-1")
    descendant = fork("after-delete", nested, "local")
    assert store.get_model_cache_affinity_id(nested, workspace_id=WORKSPACE_ID) == origin.session_id
    assert store.get_model_cache_affinity_id(descendant, workspace_id=WORKSPACE_ID) == origin.session_id


def test_publish_creation_record_parent_revision_drift_rejected(
    store: SessionCatalogStore,
) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "父")
    create_record(store, key="key-1", parent_node_id=parent.node_id)
    store.rename_node(parent.node_id, "漂移")
    with pytest.raises(RuntimeError, match="漂移"):
        store.publish_creation_record("key-1", expected_purpose="normal")
    # 失败回滚：node 未发布、record 仍 preparing
    record = store.get_creation_record("key-1")
    assert record.state == "preparing"
    with pytest.raises(KeyError):
        store.get_node(record.session_id)


def test_publish_creation_record_parent_missing_rejected(
    store: SessionCatalogStore,
    external_catalog_connection: Callable[[Path], sqlite3.Connection],
) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "父")
    create_record(store, key="key-1", parent_node_id=parent.node_id)
    # 直连 SQL 删除父节点行（模拟绕过软件的外部改动）
    connection = external_catalog_connection(store.database_path)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            "DELETE FROM nodes WHERE node_id = ?", (parent.node_id,)
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(RuntimeError, match="父节点已不存在"):
        store.publish_creation_record("key-1", expected_purpose="normal")
    assert store.get_creation_record("key-1").state == "preparing"


def test_publish_creation_record_deleting_parent_rejected(
    store: SessionCatalogStore,
) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "父")
    create_record(store, key="key-1", parent_node_id=parent.node_id)
    store.set_node_state(parent.node_id, "deleting")
    with pytest.raises(RuntimeError, match="非 active"):
        store.publish_creation_record("key-1", expected_purpose="normal")
    assert store.get_creation_record("key-1").state == "preparing"


def test_publish_creation_record_locator_occupied_rejected(
    store: SessionCatalogStore,
) -> None:
    record = create_record(store, key="key-1")
    # 直连 SQL 注入同 locator 的既有 node（store 层叶名约束绕过，
    # 触发 UNIQUE (workspace_id, storage_relative_locator) 场景）
    injected_node_id = make_session_id()
    store.connection.execute(
        "INSERT INTO nodes (node_id, kind, parent_node_id, display_name, title_source, state, revision, workspace_id, created_at, storage_relative_locator, main_thread_id, session_kind, updated_at) VALUES (?, 'session', NULL, '占位', 'user', 'active', 1, ?, ?, ?, ?, 'normal', '2026-06-01T12:00:00+00:00')",
        (
            injected_node_id,
            WORKSPACE_ID,
            record.created_at,
            record.storage_relative_locator,
            make_thread_id(),
        ),
    )
    with pytest.raises(RuntimeError, match="storage_relative_locator"):
        store.publish_creation_record("key-1", expected_purpose="normal")
    # 失败回滚：record 仍 preparing；record 的 session node 未发布；
    # 注入的占位 node 未受影响
    assert store.get_creation_record("key-1").state == "preparing"
    assert (
        store.get_node(injected_node_id).storage_relative_locator
        == record.storage_relative_locator
    )
    with pytest.raises(KeyError):
        store.get_node(record.session_id)


def test_publish_creation_record_missing_record_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.publish_creation_record("missing-key", expected_purpose="normal")


def test_publish_creation_record_twice_rejected(
    store: SessionCatalogStore,
) -> None:
    create_record(store, key="key-1")
    store.publish_creation_record("key-1", expected_purpose="normal")
    with pytest.raises(RuntimeError, match="已发布"):
        store.publish_creation_record("key-1", expected_purpose="normal")


def test_publish_creation_record_aborted_rejected(
    store: SessionCatalogStore,
) -> None:
    create_record(store, key="key-1")
    store.abort_creation_record("key-1", "外部原因")
    with pytest.raises(RuntimeError, match="已中止"):
        store.publish_creation_record("key-1", expected_purpose="normal")


def test_abort_creation_record_records_reason(
    store: SessionCatalogStore,
) -> None:
    create_record(store, key="key-1")
    aborted = store.abort_creation_record("key-1", "定点回收")
    assert aborted.state == "aborted"
    assert aborted.abort_reason == "定点回收"
    fetched = store.get_creation_record("key-1")
    assert fetched.state == "aborted"
    assert fetched.abort_reason == "定点回收"


def test_abort_creation_record_idempotent_for_aborted(
    store: SessionCatalogStore,
) -> None:
    create_record(store, key="key-1")
    first = store.abort_creation_record("key-1", "第一次")
    second = store.abort_creation_record("key-1", "第二次")
    assert second.state == "aborted"
    # 幂等：不覆盖原 abort_reason
    assert second.abort_reason == first.abort_reason == "第一次"


def test_abort_creation_record_published_rejected(
    store: SessionCatalogStore,
) -> None:
    create_record(store, key="key-1")
    store.publish_creation_record("key-1", expected_purpose="normal")
    with pytest.raises(RuntimeError, match="不可撤销"):
        store.abort_creation_record("key-1", "迟到的回收")


def test_abort_creation_record_missing_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.abort_creation_record("missing-key", "原因")


@pytest.mark.parametrize("legacy_version", [1, 2, 3, 4, 6, 7])
def test_store_rejects_legacy_schema_without_modifying_it(
    tmp_path: Path,
    sessions_root: Path,
    legacy_version: int,
    external_catalog_connection: Callable[[Path], sqlite3.Connection],
) -> None:
    """旧 schema 不经隐式迁移；拒绝时原行与 user_version 保持原样。"""
    database_path = tmp_path / "navigation" / "session-catalog.sqlite"
    first = SessionCatalogStore(database_path, sessions_root)
    folder_id = make_session_id()
    first.create_folder(folder_id, WORKSPACE_ID, None, "旧版保留")
    first.close()

    connection = external_catalog_connection(database_path)
    try:
        connection.execute(f"PRAGMA user_version = {legacy_version}")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(CatalogMaintenanceRequiredError, match="旧版不受支持"):
        SessionCatalogStore(database_path, sessions_root)

    connection = external_catalog_connection(database_path)
    try:
        assert int(connection.execute("PRAGMA user_version").fetchone()[0]) == legacy_version
        row = connection.execute(
            "SELECT display_name FROM nodes WHERE node_id = ?", (folder_id,)
        ).fetchone()
        assert row is not None and row[0] == "旧版保留"
    finally:
        connection.close()


def test_store_rejects_v5_schema_version_without_modifying_it(
    tmp_path: Path, sessions_root: Path,
    external_catalog_connection: Callable[[Path], sqlite3.Connection],
) -> None:
    database_path = tmp_path / "navigation" / "session-catalog.sqlite"
    first = SessionCatalogStore(database_path, sessions_root)
    folder_id = make_session_id()
    first.create_folder(folder_id, WORKSPACE_ID, None, "v5 保留")
    first.close()

    connection = external_catalog_connection(database_path)
    try:
        connection.execute("PRAGMA user_version = 5")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(CatalogMaintenanceRequiredError, match="旧版不受支持"):
        SessionCatalogStore(database_path, sessions_root)

    connection = external_catalog_connection(database_path)
    try:
        assert int(connection.execute("PRAGMA user_version").fetchone()[0]) == 5
        row = connection.execute(
            "SELECT display_name FROM nodes WHERE node_id = ?", (folder_id,)
        ).fetchone()
        assert row is not None and row[0] == "v5 保留"
    finally:
        connection.close()


def test_schema_v0_fresh_creates_current_schema(tmp_path: Path, sessions_root: Path) -> None:
    store = SessionCatalogStore(
        tmp_path / "navigation" / "session-catalog.sqlite", sessions_root
    )
    try:
        assert (
            int(store.connection.execute("PRAGMA user_version").fetchone()[0])
            == SessionCatalogStore.SCHEMA_VERSION
        )
        tables = {
            str(row[0])
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "session_creation_records" in tables
        assert "subtree_delete_records" in tables
        assert "fork_retention_claims" in tables
        assert "catalog_metadata" in tables
        assert store.current_generation() == 0
        assert store.current_navigation_revision() == 0
        trigger_names = {
            str(row[0])
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            ).fetchall()
        }
        assert trigger_names >= {
            "nodes_navigation_revision_insert",
            "nodes_navigation_revision_update",
            "nodes_navigation_revision_delete",
        }
    finally:
        store.close()


def test_navigation_revision_tracks_only_real_node_changes(
    store: SessionCatalogStore,
) -> None:
    before_generation = store.current_generation()
    before_revision = store.current_navigation_revision()

    with store.write_transaction():
        pass
    assert store.current_generation() == before_generation + 1
    assert store.current_navigation_revision() == before_revision

    folder = store.create_folder(make_session_id(), WORKSPACE_ID, None, "目录")
    assert store.current_navigation_revision() == before_revision + 1
    assert store.current_generation() == before_generation + 2

    with store.write_transaction() as connection:
        connection.execute(
            "UPDATE nodes SET display_name = display_name WHERE node_id = ?",
            (folder.node_id,),
        )
    assert store.current_navigation_revision() == before_revision + 1

    store.rename_node(folder.node_id, "已改名")
    assert store.current_navigation_revision() == before_revision + 2

    with store.write_transaction() as connection:
        connection.execute(
            "DELETE FROM nodes WHERE node_id = ?", (folder.node_id,)
        )
    assert store.current_navigation_revision() == before_revision + 3


@pytest.mark.parametrize(
    "table",
    [
        "nodes",
        "session_creation_records",
        "fork_source_captures",
        "subtree_delete_records",
        "fork_retention_claims",
        "catalog_metadata",
    ],
)
def test_store_rejects_lost_authoritative_table_on_reopen(
    tmp_path: Path, sessions_root: Path, table: str,
    external_catalog_connection: Callable[[Path], sqlite3.Connection],
) -> None:
    """已登记的权威表被外部删掉时重开必须响亮失败，不得静默重建空表。

    ``nodes`` 与其写入依赖表承载权威目录和可恢复记录。当前 schema 缺少其中
    任一张表时必须 fail closed，不能由 ``CREATE TABLE IF NOT EXISTS`` 静默补空表。
    """
    database_path = tmp_path / "navigation" / "session-catalog.sqlite"
    first = SessionCatalogStore(database_path, sessions_root)
    folder_id = make_session_id()
    first.create_folder(folder_id, WORKSPACE_ID, None, "外部改动前")
    first.close()

    connection = external_catalog_connection(database_path)
    try:
        connection.execute(f"DROP TABLE {table}")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match=table):
        SessionCatalogStore(database_path, sessions_root)


def test_store_reopens_canonical_navigation_revision_triggers(
    tmp_path: Path, sessions_root: Path
) -> None:
    database_path = tmp_path / "navigation" / "session-catalog.sqlite"
    first = SessionCatalogStore(database_path, sessions_root)
    first.close()

    reopened = SessionCatalogStore(database_path, sessions_root)
    try:
        assert reopened.current_navigation_revision() == 0
    finally:
        reopened.close()


@pytest.mark.parametrize(
    "trigger_name",
    [
        "nodes_navigation_revision_insert",
        "nodes_navigation_revision_update",
        "nodes_navigation_revision_delete",
    ],
)
def test_store_rejects_lost_navigation_revision_trigger_on_reopen(
    tmp_path: Path, sessions_root: Path, trigger_name: str,
    external_catalog_connection: Callable[[Path], sqlite3.Connection],
) -> None:
    database_path = tmp_path / "navigation" / "session-catalog.sqlite"
    first = SessionCatalogStore(database_path, sessions_root)
    first.create_folder(make_session_id(), WORKSPACE_ID, None, "触发器")
    first.close()

    connection = external_catalog_connection(database_path)
    try:
        connection.execute(f"DROP TRIGGER {trigger_name}")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(CatalogMaintenanceRequiredError, match="缺少导航 revision triggers"):
        SessionCatalogStore(database_path, sessions_root)


@pytest.mark.parametrize(
    ("trigger_name", "no_op_trigger_ddl"),
    [
        (
            "nodes_navigation_revision_insert",
            (
                "CREATE TRIGGER nodes_navigation_revision_insert "
                "AFTER INSERT ON nodes BEGIN SELECT 1; END"
            ),
        ),
        (
            "nodes_navigation_revision_update",
            (
                "CREATE TRIGGER nodes_navigation_revision_update "
                "AFTER UPDATE ON nodes BEGIN SELECT 1; END"
            ),
        ),
        (
            "nodes_navigation_revision_delete",
            (
                "CREATE TRIGGER nodes_navigation_revision_delete "
                "AFTER DELETE ON nodes BEGIN SELECT 1; END"
            ),
        ),
    ],
)
def test_store_rejects_same_name_no_op_navigation_revision_trigger_on_reopen(
    tmp_path: Path,
    sessions_root: Path,
    trigger_name: str,
    no_op_trigger_ddl: str,
    external_catalog_connection: Callable[[Path], sqlite3.Connection],
) -> None:
    database_path = tmp_path / "navigation" / "session-catalog.sqlite"
    first = SessionCatalogStore(database_path, sessions_root)
    first.create_folder(make_session_id(), WORKSPACE_ID, None, "触发器")
    first.close()

    connection = external_catalog_connection(database_path)
    try:
        connection.execute(f"DROP TRIGGER {trigger_name}")
        connection.execute(no_op_trigger_ddl)
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(
        CatalogMaintenanceRequiredError,
        match=f"definition_mismatch=\\['{trigger_name}'\\]",
    ):
        SessionCatalogStore(database_path, sessions_root)


# ----------------------------------------------------------------------
# NavigationSubtreeDeleteRecord journal（8.1-B，R14）
# ----------------------------------------------------------------------


def build_delete_tree(store: SessionCatalogStore, *, root_name: str = "删除根") -> dict[str, str]:
    """测试辅助：嵌套删除树（全部 active）并返回 id→kind 映射。

    root(folder)
    ├── session_s1（session）
    │   └── session_s2（session）
    └── folder_inner（folder）
        └── session_s3（session）
    """
    ids: dict[str, str] = {}
    ids["root"] = store.create_folder(
        make_session_id(), WORKSPACE_ID, None, root_name
    ).node_id
    ids["s1"] = create_session(
        store, parent_node_id=ids["root"], display_name="会话1"
    ).node_id
    ids["s2"] = create_session(
        store, parent_node_id=ids["s1"], display_name="会话2"
    ).node_id
    ids["folder_inner"] = store.create_folder(
        make_session_id(), WORKSPACE_ID, ids["root"], "内层文件夹"
    ).node_id
    ids["s3"] = create_session(
        store, parent_node_id=ids["folder_inner"], display_name="会话3"
    ).node_id
    return ids


def create_subtree_record(
    store: SessionCatalogStore,
    *,
    key: str = "del-key-1",
    workspace_id: str = WORKSPACE_ID,
    root_node_id: str,
) -> SubtreeDeleteRecord:
    """测试辅助：create-or-get 一个 subtree delete record。"""
    return store.create_or_get_subtree_delete_record(
        idempotency_key=key,
        workspace_id=workspace_id,
        root_node_id=root_node_id,
    )


def test_create_or_get_subtree_delete_record_freezes_subtree(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    record = create_subtree_record(store, root_node_id=ids["root"])
    assert record.state == "preparing"
    assert record.abort_reason is None
    assert record.subtree_delete_idempotency_key == "del-key-1"
    assert record.workspace_id == WORKSPACE_ID
    assert record.root_node_id == ids["root"]
    # 冻结集合含 root 全部后代（含 root 自身），按 node_id 排序
    expected_ids = sorted(ids.values())
    assert [item.node_id for item in record.frozen_node_ids] == expected_ids
    assert all(item.revision == 1 for item in record.frozen_node_ids)
    # session locator 只含 session（folder 无物理 locator）
    assert set(record.frozen_session_locators) == {
        ids["s1"],
        ids["s2"],
        ids["s3"],
    }
    for session_id, locator in record.frozen_session_locators.items():
        assert locator == f"sessions/2026/06/01/{session_id}"
    assert record.drained_session_ids == ()
    assert record.record_created_at
    assert record.record_updated_at == record.record_created_at
    # record 建立不改变任何节点状态
    assert store.get_node(ids["root"]).state == "active"
    assert store.get_node(ids["s3"]).state == "active"


def test_create_or_get_subtree_delete_idempotent_same_key(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    first = create_subtree_record(store, root_node_id=ids["root"])
    second = create_subtree_record(store, root_node_id=ids["root"])
    assert second == first
    rows = store.connection.execute(
        "SELECT COUNT(*) FROM subtree_delete_records"
    ).fetchone()
    assert int(rows[0]) == 1


def test_create_or_get_subtree_delete_conflicting_root_rejected(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    with pytest.raises(RuntimeError, match="冲突"):
        create_subtree_record(store, root_node_id=ids["s1"])


def test_create_or_get_subtree_delete_conflicting_workspace_rejected(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    with pytest.raises(RuntimeError, match="冲突"):
        create_subtree_record(
            store, workspace_id=OTHER_WORKSPACE_ID, root_node_id=ids["root"]
        )


def test_create_or_get_subtree_delete_missing_root_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        create_subtree_record(store, root_node_id=make_session_id())


def test_create_or_get_subtree_delete_cross_workspace_root_rejected(
    store: SessionCatalogStore,
) -> None:
    other_root = store.create_folder(
        make_session_id(), OTHER_WORKSPACE_ID, None, "其他工作区根"
    )
    with pytest.raises(RuntimeError, match="其他 workspace"):
        create_subtree_record(store, root_node_id=other_root.node_id)


def test_create_or_get_subtree_delete_non_active_root_rejected(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    store.set_node_state(ids["root"], "deleting")
    with pytest.raises(RuntimeError, match="非 active"):
        create_subtree_record(store, root_node_id=ids["root"])


def test_create_or_get_subtree_delete_deleting_node_in_subtree_rejected(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    # 子树内任一节点非 active → 拒绝新删除（防部分重叠删除）
    store.set_node_state(ids["s2"], "deleting")
    with pytest.raises(RuntimeError, match="非 active"):
        create_subtree_record(store, root_node_id=ids["root"])


def test_mark_subtree_deleting_marks_whole_subtree(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    for node_id in ids.values():
        node = store.get_node(node_id)
        assert node.state == "deleting"
        assert node.revision == 2
    record = store.get_subtree_delete_record("del-key-1")
    assert record.state == "deleting"


def test_mark_subtree_deleting_revision_drift_rejected(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    # 冻结后 rename 子树内节点（revision 漂移）
    store.rename_node(ids["s1"], "漂移")
    with pytest.raises(RuntimeError, match="漂移"):
        store.mark_subtree_deleting("del-key-1")
    # 失败整体回滚：子树仍全部 active，record 保持 preparing
    for node_id in ids.values():
        assert store.get_node(node_id).state == "active"
    record = store.get_subtree_delete_record("del-key-1")
    assert record.state == "preparing"
    assert record.abort_reason is None


def test_mark_subtree_deleting_partial_active_rejected(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    # 直连 SQL 注入：子树内一个节点已被标记 deleting（模拟并发删除已 mark）
    store.connection.execute(
        "UPDATE nodes SET state = 'deleting' WHERE node_id = ?",
        (ids["s3"],),
    )
    with pytest.raises(RuntimeError, match="非 active"):
        store.mark_subtree_deleting("del-key-1")
    # 失败回滚：其余节点未被 mark 改动
    assert store.get_node(ids["root"]).state == "active"
    assert store.get_node(ids["s1"]).state == "active"
    assert store.get_node(ids["s3"]).state == "deleting"
    assert store.get_subtree_delete_record("del-key-1").state == "preparing"


def test_mark_subtree_deleting_missing_node_rejected(
    store: SessionCatalogStore,
    external_catalog_connection: Callable[[Path], sqlite3.Connection],
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    # 直连 SQL 删除冻结节点行（模拟绕过软件的外部改动）
    connection = external_catalog_connection(store.database_path)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("DELETE FROM nodes WHERE node_id = ?", (ids["s2"],))
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(RuntimeError, match="已不存在"):
        store.mark_subtree_deleting("del-key-1")
    assert store.get_subtree_delete_record("del-key-1").state == "preparing"


def test_mark_subtree_deleting_idempotent_on_deleting(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    store.mark_subtree_deleting("del-key-1")  # 幂等 no-op
    assert store.get_node(ids["root"]).revision == 2
    assert store.get_subtree_delete_record("del-key-1").state == "deleting"


def test_mark_subtree_deleting_wrong_state_rejected(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.abort_subtree_delete("del-key-1", "外部原因")
    with pytest.raises(RuntimeError, match="不允许 mark"):
        store.mark_subtree_deleting("del-key-1")


def test_record_drain_progress_transitions_to_draining_and_appends(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    store.record_drain_progress("del-key-1", ids["s1"])
    record = store.get_subtree_delete_record("del-key-1")
    assert record.state == "draining"
    assert record.drained_session_ids == (ids["s1"],)
    store.record_drain_progress("del-key-1", ids["s2"])
    store.record_drain_progress("del-key-1", ids["s3"])
    record = store.get_subtree_delete_record("del-key-1")
    assert record.state == "draining"
    assert record.drained_session_ids == (ids["s1"], ids["s2"], ids["s3"])


def test_record_drain_progress_idempotent_for_already_drained(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    store.record_drain_progress("del-key-1", ids["s1"])
    store.record_drain_progress("del-key-1", ids["s1"])  # 幂等 no-op
    record = store.get_subtree_delete_record("del-key-1")
    assert record.drained_session_ids == (ids["s1"],)


def test_record_drain_progress_rejects_unknown_session(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    outsider = create_session(store, parent_node_id=None).node_id
    with pytest.raises(RuntimeError, match="冻结集合"):
        store.record_drain_progress("del-key-1", outsider)
    assert store.get_subtree_delete_record("del-key-1").state == "deleting"


def test_record_drain_progress_rejects_preparing(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    with pytest.raises(RuntimeError, match="drain 进度"):
        store.record_drain_progress("del-key-1", ids["s1"])


def test_finish_subtree_delete_requires_complete_drain(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    store.record_drain_progress("del-key-1", ids["s1"])
    with pytest.raises(RuntimeError, match="未完成"):
        store.finish_subtree_delete("del-key-1")
    # 失败回滚：节点行未删除、record 保持 draining
    for node_id in ids.values():
        store.get_node(node_id)
    assert store.get_subtree_delete_record("del-key-1").state == "draining"


def test_finish_subtree_delete_tombstones_rows_and_completes(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    for session_id in (ids["s1"], ids["s2"], ids["s3"]):
        store.record_drain_progress("del-key-1", session_id)
    store.finish_subtree_delete("del-key-1")
    # tombstone=行删除：全部冻结行消失
    for node_id in ids.values():
        with pytest.raises(KeyError):
            store.get_node(node_id)
    rows = store.connection.execute("SELECT COUNT(*) FROM nodes").fetchone()
    assert int(rows[0]) == 0
    record = store.get_subtree_delete_record("del-key-1")
    assert record.state == "completed"
    assert record.abort_reason is None


def test_finish_subtree_delete_rejects_deleting_with_sessions(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    # 有 session 未 drain：deleting 状态直接 finish 被完整性校验拒绝
    with pytest.raises(RuntimeError, match="未完成"):
        store.finish_subtree_delete("del-key-1")


def test_finish_subtree_delete_allows_deleting_without_sessions(
    store: SessionCatalogStore,
) -> None:
    # 空子树（纯 folder，无 session）：deleting → finish（无 drain 需要）
    root_id = store.create_folder(
        make_session_id(), WORKSPACE_ID, None, "空文件夹"
    ).node_id
    create_subtree_record(store, root_node_id=root_id)
    store.mark_subtree_deleting("del-key-1")
    store.finish_subtree_delete("del-key-1")
    with pytest.raises(KeyError):
        store.get_node(root_id)
    assert store.get_subtree_delete_record("del-key-1").state == "completed"


def test_finish_subtree_delete_wrong_state_rejected(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    with pytest.raises(RuntimeError, match="不允许 finish"):
        store.finish_subtree_delete("del-key-1")  # preparing
    store.abort_subtree_delete("del-key-1", "外部原因")
    with pytest.raises(RuntimeError, match="不允许 finish"):
        store.finish_subtree_delete("del-key-1")  # aborted


def test_finish_subtree_delete_missing_record_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.finish_subtree_delete("missing-key")


def test_abort_subtree_delete_records_reason(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    aborted = store.abort_subtree_delete("del-key-1", "预检 blocker")
    assert aborted.state == "aborted"
    assert aborted.abort_reason == "预检 blocker"
    fetched = store.get_subtree_delete_record("del-key-1")
    assert fetched.state == "aborted"
    assert fetched.abort_reason == "预检 blocker"


def test_abort_subtree_delete_does_not_rollback_nodes(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    store.record_drain_progress("del-key-1", ids["s1"])
    store.abort_subtree_delete("del-key-1", "中途人工中止")
    # abort 只终结 record，不回滚节点状态（design.md「不回滚 active」）
    for node_id in ids.values():
        assert store.get_node(node_id).state == "deleting"
    record = store.get_subtree_delete_record("del-key-1")
    assert record.state == "aborted"
    assert record.drained_session_ids == (ids["s1"],)


def test_abort_subtree_delete_completed_rejected(
    store: SessionCatalogStore,
) -> None:
    root_id = store.create_folder(
        make_session_id(), WORKSPACE_ID, None, "空文件夹"
    ).node_id
    create_subtree_record(store, root_node_id=root_id)
    store.mark_subtree_deleting("del-key-1")
    store.finish_subtree_delete("del-key-1")
    with pytest.raises(RuntimeError, match="不可撤销"):
        store.abort_subtree_delete("del-key-1", "迟到的中止")


def test_abort_subtree_delete_idempotent_for_aborted(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    first = store.abort_subtree_delete("del-key-1", "第一次")
    second = store.abort_subtree_delete("del-key-1", "第二次")
    assert second.state == "aborted"
    # 幂等：不覆盖原 abort_reason
    assert second.abort_reason == first.abort_reason == "第一次"


def test_abort_subtree_delete_missing_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.abort_subtree_delete("missing-key", "原因")


def test_get_subtree_delete_record_missing_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError, match="不存在"):
        store.get_subtree_delete_record("missing-key")


def test_subtree_delete_state_check_rejected_by_constraint(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "UPDATE subtree_delete_records SET state = 'paused' "
            "WHERE subtree_delete_idempotency_key = 'del-key-1'"
        )


def test_subtree_delete_drained_session_ids_defaults_to_empty_array(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    row = store.connection.execute(
        "SELECT drained_session_ids FROM subtree_delete_records "
        "WHERE subtree_delete_idempotency_key = 'del-key-1'"
    ).fetchone()
    assert str(row[0]) == "[]"


def test_delete_empty_folder_deletes_row(store: SessionCatalogStore) -> None:
    folder_id = make_session_id()
    store.create_folder(folder_id, WORKSPACE_ID, None, "空文件夹")
    store.delete_empty_folder(folder_id)
    with pytest.raises(KeyError):
        store.get_node(folder_id)


def test_delete_empty_folder_with_children_rejected(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    with pytest.raises(RuntimeError, match="明确拒绝"):
        store.delete_empty_folder(ids["root"])
    # 子节点不受影响
    assert store.get_node(ids["s1"]).state == "active"


def test_delete_empty_folder_rejects_session_node(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    with pytest.raises(RuntimeError, match="非 folder"):
        store.delete_empty_folder(ids["s3"])


def test_delete_empty_folder_rejects_deleting_folder(
    store: SessionCatalogStore,
) -> None:
    folder_id = make_session_id()
    store.create_folder(folder_id, WORKSPACE_ID, None, "将删除")
    store.set_node_state(folder_id, "deleting")
    with pytest.raises(RuntimeError, match="非 active"):
        store.delete_empty_folder(folder_id)


def test_delete_empty_folder_missing_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.delete_empty_folder(make_session_id())


# ----------------------------------------------------------------------
# R18-3：单连接跨线程事务串行化（确定性回归，Event 强制交叠窗口）
# ----------------------------------------------------------------------


def _park_inside_transaction(
    store: SessionCatalogStore,
    *,
    kind: str,
    entered: threading.Event,
    settled: threading.Event,
    release: threading.Event,
    holder_errors: list[BaseException],
) -> None:
    """在共享连接上持有读/写事务并停住（确定性交叠窗口的持有侧）。

    ``settled`` 由并发方线程在调用返回后置位——修复前这是持有方退出事务
    的正常路径，保证并发方的 BEGIN 必然落在持有方事务打开的窗口内（交叠
    确定性成立，不靠概率）；``release`` 是主线程超时兜底（修复后并发方
    阻塞在连接串行锁上无法及时置位 settled，由主线程放行持有方解除阻塞）。
    """
    try:
        if kind == "read":
            with store.read_transaction() as connection:
                connection.execute("SELECT COUNT(*) FROM nodes")
                entered.set()
                while not (settled.wait(0.01) or release.is_set()):
                    pass
        else:
            with store.write_transaction() as connection:
                connection.execute("SELECT COUNT(*) FROM nodes")
                entered.set()
                while not (settled.wait(0.01) or release.is_set()):
                    pass
    except BaseException as exc:  # noqa: BLE001 —— 线程内收集后交主线程断言（fail loud）
        holder_errors.append(exc)
        entered.set()


def _run_overlap_scenario(
    store: SessionCatalogStore,
    *,
    holder_kind: str,
    concurrent_op: Callable[[], object],
    settled_timeout: float = 0.5,
) -> tuple[object | None, BaseException | None, list[BaseException]]:
    """确定性交叠一次：持有方在事务内停住，并发方在另一线程发起调用。

    返回 (并发方结果, 并发方异常, 持有方异常列表)。修复前并发方的 BEGIN
    必然撞上持有方打开的事务并抛 OperationalError；修复后并发方阻塞在
    连接串行锁上，持有方释放后正常完成。
    """
    entered = threading.Event()
    settled = threading.Event()
    release = threading.Event()
    holder_errors: list[BaseException] = []
    worker: dict[str, object] = {}

    def run_concurrent() -> None:
        try:
            worker["result"] = concurrent_op()
        except BaseException as exc:  # noqa: BLE001 —— 线程内收集后交主线程断言
            worker["error"] = exc
        finally:
            settled.set()

    holder = threading.Thread(
        target=_park_inside_transaction,
        kwargs={
            "store": store,
            "kind": holder_kind,
            "entered": entered,
            "settled": settled,
            "release": release,
            "holder_errors": holder_errors,
        },
    )
    worker_thread = threading.Thread(target=run_concurrent)
    holder.start()
    assert entered.wait(5), "持有方未能在 5s 内进入事务"
    worker_thread.start()
    # 修复前：并发方立即失败并置位 settled；修复后：并发方阻塞在串行锁上，
    # settled 超时 → 兜底放行持有方。
    settled.wait(settled_timeout)
    release.set()
    worker_thread.join(10)
    holder.join(10)
    assert not worker_thread.is_alive(), "并发方调用未能在 10s 内返回"
    assert not holder.is_alive(), "持有方事务未能在 10s 内退出"
    return worker.get("result"), worker.get("error"), holder_errors


def test_read_transaction_hold_does_not_break_concurrent_writer(
    store: SessionCatalogStore,
) -> None:
    """R18-3 回归：读事务 hold 窗口内的并发写不抛 OperationalError。

    修复前：并发写 BEGIN IMMEDIATE 撞上持有中的读事务 →
    OperationalError("cannot start a transaction within a transaction")。
    修复后：并发写阻塞至读事务释放后正常完成，断言最终状态一致。
    """
    result, error, holder_errors = _run_overlap_scenario(
        store,
        holder_kind="read",
        concurrent_op=lambda: store.create_folder(
            make_session_id(), WORKSPACE_ID, None, "并发写（读持有窗口）"
        ),
    )
    assert error is None
    assert holder_errors == []
    assert isinstance(result, SessionCatalogNode)
    # 最终状态一致：并发写真正落库可见
    assert store.get_node(result.node_id).display_name == "并发写（读持有窗口）"


def test_write_transaction_hold_does_not_break_concurrent_reader(
    store: SessionCatalogStore,
) -> None:
    """R18-3 回归：写事务 hold 窗口内的并发读不抛 OperationalError。

    修复前：并发读 BEGIN DEFERRED 撞上持有中的写事务 → OperationalError。
    修复后：并发读阻塞至写事务提交后正常返回节点投影。
    """
    node = create_session(store)
    result, error, holder_errors = _run_overlap_scenario(
        store,
        holder_kind="write",
        concurrent_op=lambda: store.get_node(node.node_id),
    )
    assert error is None
    assert holder_errors == []
    assert isinstance(result, SessionCatalogNode)
    assert result.node_id == node.node_id


def test_interleaved_read_write_rounds_without_operational_error(
    store: SessionCatalogStore,
) -> None:
    """R18-3 回归：20 轮确定性交错全成功、无 OperationalError。

    每轮用 Event 强制交叠（持有方在事务内停住 + 并发方后发），四种组合
    轮转覆盖：读hold+写 / 写hold+读 / 读hold+读 / 写hold+写。修复前首轮
    即失败；修复后全部成功且最终状态一致。
    """
    reader_target = create_session(store)
    created_folders: list[str] = []
    for round_index in range(20):
        combo = round_index % 4
        holder_kind = "read" if combo in (0, 2) else "write"
        folder_name = f"交错轮{round_index}"
        if combo in (0, 3):

            def concurrent_write(name: str = folder_name) -> object:
                return store.create_folder(
                    make_session_id(), WORKSPACE_ID, None, name
                )

            op: Callable[[], object] = concurrent_write
        else:

            def concurrent_read(target: str = reader_target.node_id) -> object:
                return store.get_node(target)

            op = concurrent_read
        result, error, holder_errors = _run_overlap_scenario(
            store,
            holder_kind=holder_kind,
            concurrent_op=op,
            settled_timeout=0.05,
        )
        assert error is None, f"第 {round_index} 轮并发方异常: {error!r}"
        assert holder_errors == [], f"第 {round_index} 轮持有方异常: {holder_errors!r}"
        if combo in (0, 3):
            assert isinstance(result, SessionCatalogNode)
            created_folders.append(result.node_id)
        else:
            assert isinstance(result, SessionCatalogNode)
            assert result.node_id == reader_target.node_id
    # 全部落库可见 + 读目标完好
    children, _, _ = store.list_children(None, limit=64)
    child_ids = {child.node_id for child in children}
    assert set(created_folders) == child_ids - {reader_target.node_id}
    assert store.get_node(reader_target.node_id).node_id == reader_target.node_id


def test_same_thread_reentrant_lock_within_write_transaction(
    store: SessionCatalogStore,
) -> None:
    """R19（R18 审查非阻断 3）：同线程写事务体内嵌套重入连接串行锁不死锁。

    R18-3 选型 RLock 的可重入性是刻意选择（同线程事务体内再取
    ``connection`` 属性等嵌套获锁路径必须不死锁），但 R18 的 3 个跨线程
    回归用例对 ``RLock→Lock`` 变异无检出力（R18 审查 M2 实证变异下仍
    3 passed）——本用例补上该盲区：

    - 探针 1：事务体内 ``acquire(blocking=False)``——RLock 同线程重入
      立即成功；变异为不可重入 Lock 时立即返回 False（无死锁、无悬挂，
      用例确定性失败且不阻塞同套件其余用例）；
    - 探针 2：功能路径——事务体内经 ``connection`` 属性再次获锁并裸
      SELECT（R18 审查 M2 构造探针的功能等价物）。
    """
    node = create_session(store)
    with store.write_transaction() as connection:
        # 探针 1：非阻塞重入（同线程持锁期间的第二次获取）。
        assert store._connection_lock.acquire(blocking=False), (
            "同线程写事务内无法重入连接串行锁——_connection_lock 已不是"
            "可重入 RLock（RLock→Lock 变异）"
        )
        store._connection_lock.release()
        # 探针 2：功能重入——事务体内经 connection 属性获锁后裸查询，
        # 且能读到本事务内可见的既有数据。
        nested_connection = store.connection
        assert nested_connection is connection
        row = nested_connection.execute("SELECT COUNT(*) FROM nodes").fetchone()
        assert int(row[0]) >= 1
    # 事务正常提交后状态一致（重入未破坏提交语义）。
    assert store.get_node(node.node_id).node_id == node.node_id


# ----------------------------------------------------------------------
# 8.1-D：pinned ForkRetentionClaim 与整树删除竞争同一 CAS 事务
# ----------------------------------------------------------------------


def _create_claim(
    store: SessionCatalogStore,
    *,
    source_session_id: str,
    target_session_id: str,
    claim_id: str = "fork-claim-1",
    generation: int = 1,
    workspace_id: str = WORKSPACE_ID,
) -> ForkRetentionClaim:
    return store.create_or_get_fork_retention_claim(
        claim_id=claim_id,
        workspace_id=workspace_id,
        source_session_id=source_session_id,
        target_session_id=target_session_id,
        source_lifecycle_generation=generation,
    )


def test_fork_retention_claim_create_is_preparing_and_idempotent(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    claim = _create_claim(
        store, source_session_id=ids["s1"], target_session_id=ids["s2"]
    )
    assert claim.state == "preparing"
    assert claim.source_session_id == ids["s1"]
    assert claim.target_session_id == ids["s2"]
    assert claim.source_lifecycle_generation == 1
    assert claim.release_reason is None
    # 同 preimage 幂等返回（崩溃恢复不重复建 claim）。
    again = _create_claim(
        store, source_session_id=ids["s1"], target_session_id=ids["s2"]
    )
    assert again == claim
    assert store.get_fork_retention_claim("fork-claim-1") == claim


def test_fork_retention_claim_preimage_conflict_rejected(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    _create_claim(
        store, source_session_id=ids["s1"], target_session_id=ids["s2"]
    )
    with pytest.raises(RuntimeError, match="preimage 冲突"):
        _create_claim(
            store,
            source_session_id=ids["s1"],
            target_session_id=ids["s3"],
        )


def test_fork_retention_claim_rejects_deleting_source(
    store: SessionCatalogStore,
) -> None:
    """删除先行（source 已 deleting）时 claim 零副作用失败。"""
    ids = build_delete_tree(store)
    store.set_node_state(ids["s1"], "deleting")
    with pytest.raises(RuntimeError, match="零副作用失败"):
        _create_claim(
            store, source_session_id=ids["s1"], target_session_id=ids["s2"]
        )
    # 零副作用：未产生任何 claim 行。
    assert store.list_pinned_claims_for_source(ids["s1"]) == []


def test_fork_retention_claim_activate_then_release(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    _create_claim(
        store,
        source_session_id=ids["s1"],
        target_session_id=ids["s2"],
        generation=7,
    )
    active = store.activate_fork_retention_claim(
        "fork-claim-1", expected_generation=7
    )
    assert active.state == "active"
    # 幂等重激活。
    assert store.activate_fork_retention_claim(
        "fork-claim-1", expected_generation=7
    ).state == "active"
    released = store.release_fork_retention_claim("fork-claim-1", "target 删除")
    assert released.state == "released"
    assert released.release_reason == "target 删除"
    # 已 released 不从 preparing/active 复活。
    with pytest.raises(RuntimeError, match="状态不允许激活"):
        store.activate_fork_retention_claim(
            "fork-claim-1", expected_generation=7
        )
    # released 不再计入 blocker。
    assert store.list_pinned_claims_for_source(ids["s1"]) == []


def test_thread_retention_does_not_block_sibling_after_source_is_frozen(store: SessionCatalogStore) -> None:
    source, target = create_session(store), create_session(store)
    claim = _create_claim(store, source_session_id=source.node_id, target_session_id=target.node_id)
    sibling_id = make_thread_id()
    assert store.blocking_thread_retention_claim(source.node_id, sibling_id) == claim.fork_retention_claim_id
    store.reserve_fork_source_capture(
        copy_operation_id="retention/freeze-source", creation_key=None, fork_id=claim.fork_retention_claim_id,
        source_session_id=source.node_id, source_thread_id=source.main_thread_id,
        target_session_id=target.node_id, target_thread_id=target.main_thread_id, request={"relationship": "pinned"},
    )
    assert store.blocking_thread_retention_claim(source.node_id, sibling_id) is None
    assert store.blocking_thread_retention_claim(source.node_id, source.main_thread_id) == claim.fork_retention_claim_id
    store.release_fork_retention_claim(claim.fork_retention_claim_id, "目标 Fork 已删除")
    assert store.blocking_thread_retention_claim(source.node_id, source.main_thread_id) is None


def test_fork_retention_claim_activate_generation_drift_fails_closed(
    store: SessionCatalogStore,
) -> None:
    ids = build_delete_tree(store)
    _create_claim(
        store,
        source_session_id=ids["s1"],
        target_session_id=ids["s2"],
        generation=3,
    )
    with pytest.raises(RuntimeError, match="generation 已漂移"):
        store.activate_fork_retention_claim(
            "fork-claim-1", expected_generation=4
        )


def test_release_fork_retention_claim_missing_raises_keyerror(
    store: SessionCatalogStore,
) -> None:
    with pytest.raises(KeyError):
        store.release_fork_retention_claim("missing", "原因")


def test_mark_subtree_deleting_reports_active_claim_blocker(
    store: SessionCatalogStore,
) -> None:
    """claim 先行：删除在整树 catalog deleting 前返回具体 blocker 且全树 active。"""
    ids = build_delete_tree(store)
    _create_claim(
        store, source_session_id=ids["s1"], target_session_id=ids["s2"]
    )
    store.activate_fork_retention_claim(
        "fork-claim-1", expected_generation=1
    )
    record = create_subtree_record(store, root_node_id=ids["root"])
    with pytest.raises(SourceRetainedByForkError) as excinfo:
        store.mark_subtree_deleting("del-key-1")
    # blocker 具体到 Session 与 claim。
    assert excinfo.value.source_session_id == ids["s1"]
    assert excinfo.value.claim_id == "fork-claim-1"
    assert excinfo.value.target_session_id == ids["s2"]
    # 整棵子树保持 active，record 保持 preparing。
    for node_id in (ids["root"], ids["s1"], ids["s2"], ids["s3"]):
        assert store.get_node(node_id).state == "active"
    assert store.get_subtree_delete_record("del-key-1").state == "preparing"
    assert record.frozen_node_ids


def test_mark_subtree_deleting_reports_preparing_claim_blocker(
    store: SessionCatalogStore,
) -> None:
    """preparing claim 无墙钟过期，删除须 fail closed 要求 recovery。"""
    ids = build_delete_tree(store)
    _create_claim(
        store, source_session_id=ids["s2"], target_session_id=ids["s3"]
    )
    create_subtree_record(store, root_node_id=ids["root"])
    with pytest.raises(SourceRetentionOperationPendingError) as excinfo:
        store.mark_subtree_deleting("del-key-1")
    assert excinfo.value.source_session_id == ids["s2"]
    assert excinfo.value.claim_id == "fork-claim-1"
    for node_id in (ids["root"], ids["s1"], ids["s2"], ids["s3"]):
        assert store.get_node(node_id).state == "active"


def test_mark_subtree_deleting_blocker_in_nested_child_session(
    store: SessionCatalogStore,
) -> None:
    """blocker 位于不同子 Session 时同样被整树预检捕获。"""
    ids = build_delete_tree(store)
    # s3 是 s1→folder_b→s3 的深层后代。
    _create_claim(
        store, source_session_id=ids["s3"], target_session_id=ids["s2"]
    )
    create_subtree_record(store, root_node_id=ids["root"])
    with pytest.raises(SourceRetentionOperationPendingError) as excinfo:
        store.mark_subtree_deleting("del-key-1")
    assert excinfo.value.source_session_id == ids["s3"]


def test_mark_subtree_deleting_succeeds_without_claims(
    store: SessionCatalogStore,
) -> None:
    """无 claim 时既有删除语义不变（零回归）。"""
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    for node_id in (ids["root"], ids["s1"], ids["s2"], ids["s3"]):
        assert store.get_node(node_id).state == "deleting"


def test_claim_after_delete_committed_catalog_deleting_fails(
    store: SessionCatalogStore,
) -> None:
    """删除先行：整树 deleting 提交后 fork 建 claim 零副作用失败。"""
    ids = build_delete_tree(store)
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    with pytest.raises(RuntimeError, match="非 active"):
        _create_claim(
            store, source_session_id=ids["s1"], target_session_id=ids["s2"]
        )
    assert store.list_pinned_claims_for_source(ids["s1"]) == []


def test_released_claim_then_delete_succeeds(
    store: SessionCatalogStore,
) -> None:
    """claim 释放后删除可继续（active/preparing/released 三态覆盖）。"""
    ids = build_delete_tree(store)
    _create_claim(
        store, source_session_id=ids["s1"], target_session_id=ids["s2"]
    )
    store.activate_fork_retention_claim("fork-claim-1", expected_generation=1)
    store.release_fork_retention_claim("fork-claim-1", "target 删除")
    create_subtree_record(store, root_node_id=ids["root"])
    store.mark_subtree_deleting("del-key-1")
    assert store.get_node(ids["s1"]).state == "deleting"


def test_claim_and_delete_share_write_transaction_generation(
    store: SessionCatalogStore,
) -> None:
    """claim 推进备份 generation，但不使导航 revision 变化。"""
    ids = build_delete_tree(store)
    before_generation = store.current_generation()
    before_revision = store.current_navigation_revision()
    _create_claim(
        store, source_session_id=ids["s1"], target_session_id=ids["s2"]
    )
    assert store.current_generation() == before_generation + 1
    assert store.current_navigation_revision() == before_revision


def test_create_or_get_claim_in_caller_transaction_rolls_back_together(
    store: SessionCatalogStore,
) -> None:
    """caller 事务内建 claim 与旁挂写入可整体回滚（原子性 seam）。"""
    ids = build_delete_tree(store)
    with (
        pytest.raises(RuntimeError, match="注入失败"),
        store.write_transaction() as connection,
    ):
        store.create_or_get_fork_retention_claim(
            claim_id="fork-claim-atomic",
            workspace_id=WORKSPACE_ID,
            source_session_id=ids["s1"],
            target_session_id=ids["s2"],
            source_lifecycle_generation=1,
            connection=connection,
        )
        raise RuntimeError("注入失败")
    with pytest.raises(KeyError):
        store.get_fork_retention_claim("fork-claim-atomic")


# ----------------------------------------------------------------------
# 8.1-F：SQLite online backup / generation+checksum / 维护模式 fail-closed
# ----------------------------------------------------------------------


def test_online_backup_records_generation_and_checksum(
    store: SessionCatalogStore, tmp_path: Path
) -> None:
    create_session(store, display_name="备份会话")
    backup_path = tmp_path / "backup" / "session-catalog.sqlite"
    manifest = store.create_consistent_backup(backup_path)
    assert isinstance(manifest, CatalogBackupManifest)
    assert manifest.generation == store.current_generation()
    assert backup_path.is_file()
    assert manifest.checksum == hashlib.sha256(backup_path.read_bytes()).hexdigest()
    # 备份是可打开的完整库（online backup 而非 WAL 复制）。
    restored = SessionCatalogStore(backup_path, store.sessions_root)
    try:
        assert restored.current_generation() == manifest.generation
    finally:
        restored.close()


def test_online_backup_rejects_existing_target(
    store: SessionCatalogStore, tmp_path: Path
) -> None:
    backup_path = tmp_path / "session-catalog.sqlite"
    store.create_consistent_backup(backup_path)
    with pytest.raises(RuntimeError, match="拒绝覆盖"):
        store.create_consistent_backup(backup_path)


@pytest.mark.parametrize("commit_before_copy", [True, False], ids=["before-copy", "after-copy"])
def test_backup_manifest_generation_belongs_to_copied_database(
    store: SessionCatalogStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    commit_before_copy: bool,
) -> None:
    from app.core.session_catalog_store import backup

    create_session(store, display_name="备份前会话")
    generation_before = store.current_generation()
    writer = SessionCatalogStore(store.database_path, store.sessions_root)
    backup_path = tmp_path / "concurrent-backup.sqlite"
    connect = sqlite3.connect
    checksum = backup._sha256_file
    written = []

    def commit_concurrent_change() -> None:
        written.append(create_session(writer, display_name="并发提交的目录"))

    def open_destination(path, *args, **kwargs):
        if path == sqlite_file_uri(backup_path):
            assert kwargs["uri"] is True
            commit_concurrent_change()
        return connect(path, *args, **kwargs)

    def hash_after_commit(path: Path) -> str:
        commit_concurrent_change()
        return checksum(path)

    if commit_before_copy:
        monkeypatch.setattr(backup.sqlite3, "connect", open_destination)
    else:
        monkeypatch.setattr(backup, "_sha256_file", hash_after_commit)
    try:
        manifest = store.create_consistent_backup(backup_path)
        assert len(written) == 1
        with closing(connect(backup_path.as_uri() + "?mode=ro", uri=True)) as copied:
            generation = copied.execute("SELECT generation FROM catalog_metadata WHERE singleton_id=1").fetchone()[0]
            names = {row[0] for row in copied.execute("SELECT display_name FROM nodes")}
        assert generation == generation_before + int(commit_before_copy)
        assert ("并发提交的目录" in names) is commit_before_copy
        assert manifest.generation == generation, "备份清单必须描述复制的正文，不能采样复制前或复制后的活动库版本"
        assert manifest.checksum == hashlib.sha256(backup_path.read_bytes()).hexdigest()
        assert store.current_generation() == generation_before + 1
    finally:
        writer.close()


@pytest.mark.parametrize("generation_delta", [-1, 1])
def test_verify_backup_rejects_generation_that_disagrees_with_its_bytes(
    store: SessionCatalogStore, tmp_path: Path, generation_delta: int,
) -> None:
    create_session(store, display_name="清单版本核验")
    backup_path = tmp_path / "manifest-generation.sqlite"
    manifest = store.create_consistent_backup(backup_path)
    original = backup_path.read_bytes()
    with pytest.raises(CatalogMaintenanceRequiredError, match="generation 与备份正文不一致"):
        store.verify_consistent_backup(backup_path, expected_checksum=manifest.checksum,
                                       backup_generation=manifest.generation + generation_delta)
    assert backup_path.read_bytes() == original
    assert store.current_generation() == manifest.generation


def test_verify_stale_backup_cannot_bypass_check_with_current_generation(
    store: SessionCatalogStore, tmp_path: Path,
) -> None:
    backup_path = tmp_path / "stale-manifest.sqlite"
    manifest = store.create_consistent_backup(backup_path)
    create_session(store, display_name="备份后新增")
    with pytest.raises(CatalogMaintenanceRequiredError, match="generation 与备份正文不一致"):
        store.verify_consistent_backup(backup_path, expected_checksum=manifest.checksum,
                                       backup_generation=store.current_generation())


@pytest.mark.parametrize("invalid_database", [True, False], ids=["invalid-sqlite", "wrong-schema"])
def test_matching_checksum_does_not_replace_backup_structure_validation(
    store: SessionCatalogStore, tmp_path: Path, invalid_database: bool,
) -> None:
    backup_path = tmp_path / "invalid-snapshot.sqlite"
    if invalid_database:
        backup_path.write_bytes(b"not a SQLite database")
    else:
        store.create_consistent_backup(backup_path)
        with closing(sqlite3.connect(backup_path)) as copied:
            copied.execute("PRAGMA user_version=999")
    original = backup_path.read_bytes()
    with pytest.raises(CatalogMaintenanceRequiredError, match="备份.*(损坏|schema)"):
        store.verify_consistent_backup(backup_path, expected_checksum=hashlib.sha256(original).hexdigest(),
                                       backup_generation=store.current_generation())
    assert backup_path.read_bytes() == original


def test_verify_backup_rejects_checksum_mismatch(
    store: SessionCatalogStore, tmp_path: Path
) -> None:
    backup_path = tmp_path / "session-catalog.sqlite"
    manifest = store.create_consistent_backup(backup_path)
    backup_path.write_bytes(b"corrupted")
    with pytest.raises(CatalogMaintenanceRequiredError, match="checksum 不符"):
        store.verify_consistent_backup(
            backup_path,
            expected_checksum=manifest.checksum,
            backup_generation=manifest.generation,
        )


def test_verify_backup_rejects_stale_generation(
    store: SessionCatalogStore, tmp_path: Path
) -> None:
    """备份落后于已提交操作 → 维护模式，不扫盘补齐。"""
    backup_path = tmp_path / "session-catalog.sqlite"
    manifest = store.create_consistent_backup(backup_path)
    # 备份之后又提交了新的操作：backup_generation < current。
    create_session(store, display_name="备份后会话")
    with pytest.raises(CatalogMaintenanceRequiredError, match="落后于已提交操作"):
        store.verify_consistent_backup(
            backup_path,
            expected_checksum=manifest.checksum,
            backup_generation=manifest.generation,
        )
    # 一致备份则通过。
    fresh = store.create_consistent_backup(tmp_path / "fresh.sqlite")
    report = store.verify_consistent_backup(
        tmp_path / "fresh.sqlite",
        expected_checksum=fresh.checksum,
        backup_generation=fresh.generation,
    )
    assert report.generation == fresh.generation
    assert report.quick_check == "ok"


def test_verify_backup_missing_enters_maintenance(
    store: SessionCatalogStore, tmp_path: Path
) -> None:
    with pytest.raises(CatalogMaintenanceRequiredError, match="备份缺失"):
        store.verify_consistent_backup(
            tmp_path / "nope.sqlite",
            expected_checksum="deadbeef",
            backup_generation=0,
        )


def test_startup_detects_and_orders_unregistered_date_directories(
    store: SessionCatalogStore, sessions_root: Path
) -> None:
    """未登记日期桶按稳定顺序进入维护模式，保留原数据且不补 active node。"""
    node = create_session(store, display_name="已登记会话")
    # 倒序放入两个未登记日期桶，输出仍必须稳定排序。
    later_rogue_session = sessions_root / "2026" / "07" / "15" / make_session_id()
    earlier_rogue_session = sessions_root / "2026" / "07" / "14" / make_session_id()
    later_rogue_session.mkdir(parents=True, exist_ok=True)
    earlier_rogue_session.mkdir(parents=True, exist_ok=True)
    with pytest.raises(CatalogMaintenanceRequiredError, match="未登记日期目录") as error:
        store.verify_registered_date_directories()
    message = str(error.value)
    assert message.index("2026/07/14") < message.index("2026/07/15")
    # 原数据保留，未吸收为 active node。
    assert later_rogue_session.is_dir() and earlier_rogue_session.is_dir()
    assert store.get_node(node.node_id).state == "active"
    assert store.get_node(node.node_id).display_name == "已登记会话"


def test_registered_date_directories_pass(
    store: SessionCatalogStore,
) -> None:
    """catalog locator 与日期桶一一对应时校验通过。"""
    node = create_session(store, display_name="正常会话")
    sessions_root = store.sessions_root
    locator = store.get_node(node.node_id).storage_relative_locator
    assert locator is not None
    target = sessions_root / locator[len("sessions/"):]
    target.mkdir(parents=True, exist_ok=True)
    store.verify_registered_date_directories()


def test_store_rejects_corrupt_catalog_on_open(
    tmp_path: Path, sessions_root: Path
) -> None:
    """catalog 文件被截断/损坏时打开 fail closed（quick_check）。"""
    database_path = tmp_path / "navigation" / "session-catalog.sqlite"
    first = SessionCatalogStore(database_path, sessions_root)
    create_session(first, display_name="将被损坏")
    first.close()
    # 覆写文件头，破坏页结构。
    database_path.write_bytes(b"\x00" * 4096)
    with pytest.raises(CatalogMaintenanceRequiredError, match="无法打开"):
        SessionCatalogStore(database_path, sessions_root)


# ----------------------------------------------------------------------
# 8.1-G 复用面：write/read 事务公开别名与 CAS 导航写
# ----------------------------------------------------------------------


def test_apply_navigation_mutation_rename_cas(store: SessionCatalogStore) -> None:
    node = store.create_folder(make_session_id(), WORKSPACE_ID, None, "旧名")
    updated = store.apply_navigation_mutation(
        node.node_id, expected_revision=1, new_display_name="新名"
    )
    assert updated.display_name == "新名"
    assert updated.revision == 2


def test_apply_navigation_mutation_revision_drift_rejected(
    store: SessionCatalogStore,
) -> None:
    node = store.create_folder(make_session_id(), WORKSPACE_ID, None, "名")
    store.rename_node(node.node_id, "先改名")
    with pytest.raises(RuntimeError, match="CAS 失败"):
        store.apply_navigation_mutation(
            node.node_id, expected_revision=1, new_display_name="再加名"
        )


def test_apply_navigation_mutation_move_and_sentinel(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    # 只改名（不改父）：哨兵让父保持不变。
    renamed = store.apply_navigation_mutation(
        tree.session_s5, expected_revision=1, new_display_name="仅改名"
    )
    assert renamed.parent_node_id is None
    # 移到根：显式传 None。
    moved = store.apply_navigation_mutation(
        tree.session_s2, expected_revision=1, new_parent_node_id=None
    )
    assert moved.parent_node_id is None
    assert moved.revision == 2


def test_folder_names_are_unique_only_at_destination_parent(
    store: SessionCatalogStore,
) -> None:
    parent = store.create_folder(make_session_id(), WORKSPACE_ID, None, "父")
    store.create_folder(make_session_id(), WORKSPACE_ID, parent.node_id, "同名")
    with pytest.raises(RuntimeError, match="同名会话文件夹"):
        store.create_folder(make_session_id(), WORKSPACE_ID, parent.node_id, "同名")

    other = store.create_folder(make_session_id(), WORKSPACE_ID, parent.node_id, "另一个")
    with pytest.raises(RuntimeError, match="同名会话文件夹"):
        store.apply_navigation_mutation(
            other.node_id, expected_revision=1, new_display_name="同名"
        )
    root_folder = store.create_folder(make_session_id(), WORKSPACE_ID, None, "同名")
    with pytest.raises(RuntimeError, match="同名会话文件夹"):
        store.apply_navigation_mutation(
            root_folder.node_id, expected_revision=1, new_parent_node_id=parent.node_id
        )
    moved = store.apply_navigation_mutation(
        root_folder.node_id, expected_revision=1, new_parent_node_id=parent.node_id, new_display_name="可用名称"
    )
    assert (moved.parent_node_id, moved.display_name) == (parent.node_id, "可用名称")


def test_apply_navigation_mutation_cycle_rejected(
    store: SessionCatalogStore, tree: CatalogTree
) -> None:
    with pytest.raises(RuntimeError, match="循环"):
        store.apply_navigation_mutation(
            tree.folder_a, expected_revision=1, new_parent_node_id=tree.session_s3
        )


def test_apply_navigation_mutation_in_caller_transaction(
    store: SessionCatalogStore,
) -> None:
    """同一 caller 事务内做 node CAS + 旁挂写入（原子性 seam）。"""
    node = store.create_folder(make_session_id(), WORKSPACE_ID, None, "原子")
    with store.write_transaction() as connection:
        updated = store.apply_navigation_mutation(
            node.node_id,
            expected_revision=1,
            new_display_name="原子改",
            connection=connection,
        )
        assert updated.revision == 2
    assert store.get_node(node.node_id).display_name == "原子改"


def test_read_transaction_shared_snapshot(
    store: SessionCatalogStore,
) -> None:
    node = create_session(store, display_name="读事务")
    with store.read_transaction() as connection:
        row = connection.execute(
            "SELECT display_name FROM nodes WHERE node_id = ?", (node.node_id,)
        ).fetchone()
        assert str(row[0]) == "读事务"


def test_create_folder_in_caller_transaction(
    store: SessionCatalogStore,
) -> None:
    with store.write_transaction() as connection:
        created = store.create_folder(
            make_session_id(),
            WORKSPACE_ID,
            None,
            "事务内 folder",
            connection=connection,
        )
    assert store.get_node(created.node_id).display_name == "事务内 folder"


# ----------------------------------------------------------------------
# §5.1 DDL 未被 v7 变更：nodes 主键/索引形态冻结
# ----------------------------------------------------------------------

def test_nodes_authority_columns_are_typed_and_complete(store: SessionCatalogStore) -> None:
    """业务字段进入同一 nodes 表，folder 无业务值、会话保留 canonical 主键。"""
    columns = {str(row[1]): row for row in store.connection.execute("PRAGMA table_info(nodes)")}
    assert columns["node_id"][2] == "TEXT"
    assert columns["node_id"][5] == 1
    assert {"session_kind", "context_source_session_id", "updated_at"} <= columns.keys()
    assert {"current_agent_id", "current_model_plan_id"}.isdisjoint(columns)
    folder = store.create_folder(make_session_id(), WORKSPACE_ID, None, "仅导航")
    assert folder.session_kind is None
    assert folder.context_source_session_id is folder.updated_at is None


def test_session_business_fields_survive_reopen_in_one_catalog_owner(
    tmp_path: Path, sessions_root: Path,
) -> None:
    database = tmp_path / "navigation" / "session-catalog.sqlite"
    store = SessionCatalogStore(database, sessions_root)
    session_id, source_id = make_session_id_at(JUNE_1), make_session_id_at(JUNE_1)
    try:
        node = store.create_session_node(
            session_id, WORKSPACE_ID, None, "权威配置", JUNE_1,
            make_locator(session_id, JUNE_1), thread_id_for_name_at("authority", JUNE_1),
            session_kind="context_fork", context_source_session_id=source_id,
            updated_at=JUNE_1 + timedelta(days=1),
        )
        with pytest.raises(sqlite3.IntegrityError):
            store.connection.execute("UPDATE nodes SET context_source_session_id = NULL WHERE node_id = ?", (session_id,))
    finally:
        store.close()
    reopened = SessionCatalogStore(database, sessions_root)
    try:
        assert reopened.get_node(session_id) == node
        assert node.session_kind == "context_fork"
        assert node.context_source_session_id == source_id
        assert node.updated_at != node.created_at
    finally:
        reopened.close()

def test_nodes_primary_key_columns_unchanged(store: SessionCatalogStore) -> None:
    """§5.1：nodes 主键仍为 node_id；列表派生索引不另建成员权威。"""
    columns = store.connection.execute("PRAGMA table_info(nodes)").fetchall()
    pk_columns = [str(c[1]) for c in columns if int(c[5]) > 0]
    assert pk_columns == ["node_id"]
    index_names = {
        str(r[0])
        for r in store.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name = 'nodes' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert index_names == {"idx_nodes_parent", "idx_nodes_workspace", "idx_nodes_session_list", "idx_nodes_archived", "idx_nodes_position"}



@pytest.fixture()
def session_list_work_counter(store: SessionCatalogStore):
    """同时计入完整/轻量返回行；查询期禁止逐成员 Python UDF 计算。"""
    from app.core.session_catalog_store.queries import _register_session_list_functions

    result_rows: list[tuple[str, ...]] = []
    udf_calls: list[tuple[object, ...]] = []

    def counted_row(cursor, row):
        result_rows.append(tuple(column[0] for column in cursor.description))
        return sqlite3.Row(cursor, row)

    def rejected_udf(*args):
        udf_calls.append(args)
        raise AssertionError("查询必须消费 nodes 派生索引，不能逐成员回调 Python")

    store.connection.row_factory = counted_row
    store.connection.create_function("session_list_created_us", 1, rejected_udf, deterministic=True)
    store.connection.create_function("session_list_member_part", 3, rejected_udf, deterministic=True)
    try:
        yield result_rows, udf_calls
    finally:
        store.connection.row_factory = sqlite3.Row
        _register_session_list_functions(store.connection)


@pytest.mark.parametrize("population", [30, 200])
def test_session_list_query_fetches_only_page_and_shared_ancestors(
    store: SessionCatalogStore, population: int, request: pytest.FixtureRequest,
) -> None:
    parent = create_session(store, display_name="最近会话祖先")
    folder = store.create_folder(make_session_id(), WORKSPACE_ID, parent.node_id, "第一层")
    leaf = store.create_folder(make_session_id(), WORKSPACE_ID, folder.node_id, "第二层")
    for index in range(population):
        create_session(store, parent_node_id=leaf.node_id, created_at=JUNE_1 + timedelta(microseconds=index + 1))
    hidden = store.create_folder(make_session_id(), WORKSPACE_ID, None, "删除中祖先")
    create_session(store, parent_node_id=hidden.node_id, created_at=JUNE_1 + timedelta(seconds=1))
    store.set_node_state(hidden.node_id, "deleting")

    rows, udf_calls = request.getfixturevalue("session_list_work_counter")
    for skip, limit in ((0, 5), (10, 5), (0, 20)):
        rows.clear()
        nodes, parents, total, _, _ = store.read_session_list_page(skip=skip, limit=limit, cursor=None)
        assert total == population + 1
        assert len(nodes) == limit
        assert all(parents[node.node_id] == parent.node_id for node in nodes)
        assert len(rows) == 1 + limit + 3  # 固定摘要、本页、共享的两folder及最近session。
        assert udf_calls == []


def test_session_list_keeps_microseconds_timezones_and_equal_instant_ties(
    store: SessionCatalogStore,
) -> None:
    moments = [
        JUNE_1 + timedelta(microseconds=2),
        (JUNE_1 + timedelta(microseconds=1)).astimezone(timezone(timedelta(hours=14))),
        JUNE_1 + timedelta(microseconds=1),
        (JUNE_1 + timedelta(microseconds=3)).astimezone(timezone(timedelta(hours=-8))),
    ]
    inserted = [create_session(store, created_at=moment) for moment in moments]
    expected = sorted(
        sorted(inserted, key=lambda node: node.node_id),
        key=lambda node: datetime.fromisoformat(node.created_at), reverse=True,
    )
    actual, _, total, cursor, has_more = store.read_session_list_page(skip=0, limit=2, cursor=None)
    tail, _, _, _, _ = store.read_session_list_page(skip=99, limit=2, cursor=cursor)
    assert actual + tail == expected
    assert total == 4 and has_more is True
    offset_page, _, _, _, _ = store.read_session_list_page(skip=1, limit=2, cursor=None)
    assert offset_page == expected[1:3]


def test_session_list_cursor_preserves_exact_member_drift_semantics(
    store: SessionCatalogStore,
) -> None:
    folder = store.create_folder(make_session_id(), WORKSPACE_ID, None, "原目录")
    other = store.create_folder(make_session_id(), WORKSPACE_ID, None, "新目录")
    inserted = [create_session(store, parent_node_id=folder.node_id, created_at=JUNE_1 + timedelta(microseconds=index)) for index in range(3)]
    _, _, total, cursor, _ = store.read_session_list_page(skip=0, limit=1, cursor=None)
    assert total == 3 and cursor is not None
    store.rename_node(inserted[0].node_id, "改名")
    store.move_node(inserted[0].node_id, other.node_id)
    # 非节点journal写、空目录新增/删除及 active 成员重挂父均不改变原成员revision。
    with store.write_transaction() as connection:
        pass
    empty = store.create_folder(make_session_id(), WORKSPACE_ID, None, "空目录")
    with store.write_transaction() as connection:
        connection.execute("DELETE FROM nodes WHERE node_id = ?", (empty.node_id,))
    tail, parents, _, _, _ = store.read_session_list_page(skip=0, limit=5, cursor=cursor)
    assert [node.node_id for node in tail] == [inserted[1].node_id, inserted[0].node_id]
    assert parents[inserted[0].node_id] is None

    extra = create_session(store, created_at=JUNE_1 + timedelta(seconds=1))
    with pytest.raises(ValueError, match="会话列表已更新"):
        store.read_session_list_page(skip=0, limit=1, cursor=cursor)
    # 成员集恢复后旧摘要也恢复，不能换成单调navigation_revision的更严格失效。
    with store.write_transaction() as connection:
        connection.execute("DELETE FROM nodes WHERE node_id = ?", (extra.node_id,))
    store.read_session_list_page(skip=0, limit=1, cursor=cursor)
    store.set_node_state(folder.node_id, "deleting")
    with pytest.raises(ValueError, match="会话列表已更新"):
        store.read_session_list_page(skip=0, limit=1, cursor=cursor)
    page, _, total, _, _ = store.read_session_list_page(skip=0, limit=10, cursor=None)
    assert total == 1 and [node.node_id for node in page] == [inserted[0].node_id]

    with pytest.raises(ValueError, match="cursor offset 越界"):
        store.read_session_list_page(skip=2, limit=1, cursor=None)
    with pytest.raises(ValueError, match="cursor offset 越界"):
        store.read_session_list_page(skip=-1, limit=1, cursor=None)
    _, _, _, active_cursor, _ = store.read_session_list_page(skip=0, limit=1, cursor=None)
    assert active_cursor is None


def test_session_list_index_survives_store_readonly_and_backup_reopens(
    store: SessionCatalogStore, tmp_path: Path,
) -> None:
    from app.core.session_catalog_store.queries import _register_session_list_functions

    first = create_session(store)
    second = create_session(store, created_at=JUNE_1 + timedelta(microseconds=1))
    backup = store.create_consistent_backup(tmp_path / "list-backup.sqlite")
    reopened = SessionCatalogStore(store.database_path, store.sessions_root)
    try:
        nodes, _, total, _, _ = reopened.read_session_list_page(skip=0, limit=2, cursor=None)
        assert [node.node_id for node in nodes] == [second.node_id, first.node_id] and total == 2
    finally:
        reopened.close()
    for database_path in (store.database_path, Path(backup.database_path)):
        connection = sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)
        try:
            _register_session_list_functions(connection)
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT node_id FROM nodes "
                "WHERE kind = 'session' AND state = 'active' "
                "ORDER BY session_list_created_us(created_at) DESC, node_id ASC LIMIT 1"
            ).fetchall()
            assert any("idx_nodes_session_list" in str(row[3]) for row in plan)
            assert not any("TEMP B-TREE" in str(row[3]) for row in plan)
        finally:
            connection.close()

# ----------------------------------------------------------------------
# §5.2 v7 主键按 id 排序 ≈ 按时间顺序
# ----------------------------------------------------------------------


def test_uuidv7_primary_key_ordering_matches_time_order(
    store: SessionCatalogStore,
) -> None:
    """§5.2：v7 id 插入 nodes 后，按 node_id 文本排序 == 按创建时刻顺序。"""
    moments = [
        datetime(2026, 6, 1, 12, 0, 0, ms * 1000, tzinfo=UTC)
        for ms in range(6)
    ]
    created = [create_session(store, created_at=moment) for moment in moments]
    # 生成顺序（=创建时刻顺序）的 id 列表。
    chronological = [node.node_id for node in created]
    # SQLite 主键文本排序结果。
    sorted_ids = [
        str(row[0])
        for row in store.connection.execute(
            "SELECT node_id FROM nodes WHERE kind = 'session' ORDER BY node_id"
        )
    ]
    assert sorted_ids == chronological
    # 按内嵌时间戳解码的排序亦与文本排序一致（同毫秒分辨率）。
    assert sorted_ids == sorted(
        sorted_ids, key=lambda value: int(value[4:16], 16)
    )


def test_write_transaction_rolls_back_real_deferred_commit_failure(store: SessionCatalogStore) -> None:
    generation = store.current_generation()
    connection = store.connection
    connection.execute("CREATE TABLE commit_parent(id INTEGER PRIMARY KEY)")
    connection.execute(
        "CREATE TABLE commit_child(parent_id INTEGER REFERENCES commit_parent(id) DEFERRABLE INITIALLY DEFERRED)"
    )
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), store.write_transaction() as transaction:
        transaction.execute("INSERT INTO commit_child VALUES (101)")
    assert not connection.in_transaction
    assert store.current_generation() == generation
    assert connection.execute("SELECT count(*) FROM commit_child").fetchone()[0] == 0
    with store.write_transaction() as transaction:
        transaction.execute("INSERT INTO commit_parent VALUES (101)")
        transaction.execute("INSERT INTO commit_child VALUES (101)")
    assert store.current_generation() == generation + 1


@pytest.mark.parametrize("failure_site", ["body", "generation"])
def test_write_transaction_preserves_first_failure_and_allows_next_write(
    store: SessionCatalogStore, monkeypatch: pytest.MonkeyPatch, failure_site: str,
) -> None:
    generation = store.current_generation()
    failure = RuntimeError(failure_site)
    bump = store._bump_generation

    def fail_generation(_connection: sqlite3.Connection) -> None:
        raise failure

    if failure_site == "generation":
        monkeypatch.setattr(store, "_bump_generation", fail_generation)
    with pytest.raises(RuntimeError) as raised, store.write_transaction():
        if failure_site == "body":
            raise failure
    assert raised.value is failure
    assert not store.connection.in_transaction
    assert store.current_generation() == generation
    monkeypatch.setattr(store, "_bump_generation", bump)
    with store.write_transaction():
        pass
    assert store.current_generation() == generation + 1


@pytest.mark.parametrize("failure_site", ["body", "commit"])
def test_read_transaction_rolls_back_failure_and_allows_next_transaction(
    store: SessionCatalogStore,
    failure_site: str,
) -> None:
    generation = store.current_generation()
    connection = store.connection

    if failure_site == "body":
        failure = RuntimeError("读事务体失败")
        with pytest.raises(RuntimeError) as raised, store.read_transaction():
            raise failure
        assert raised.value is failure
    else:
        connection.execute("CREATE TABLE read_commit_parent(id INTEGER PRIMARY KEY)")
        connection.execute(
            "CREATE TABLE read_commit_child(parent_id INTEGER REFERENCES read_commit_parent(id) DEFERRABLE INITIALLY DEFERRED)"
        )
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), store.read_transaction() as transaction:
            transaction.execute("INSERT INTO read_commit_child VALUES (101)")
    assert not connection.in_transaction
    assert store.current_generation() == generation
    if failure_site == "commit":
        assert connection.execute("SELECT count(*) FROM read_commit_child").fetchone()[0] == 0
    with store.read_transaction():
        pass
    assert store.current_generation() == generation
    with store.write_transaction():
        pass
    assert store.current_generation() == generation + 1


@pytest.mark.parametrize("close_fails", [False, True])
@pytest.mark.parametrize("transaction_kind", ["read", "write"])
def test_transaction_closes_store_when_rollback_fails(
    store: SessionCatalogStore,
    monkeypatch: pytest.MonkeyPatch,
    close_fails: bool,
    transaction_kind: str,
) -> None:
    connection = store.connection
    failure = RuntimeError("原业务失败")

    class RollbackFailure:
        close_called = False

        @property
        def in_transaction(self) -> bool:
            return connection.in_transaction

        def execute(self, statement: str):
            if statement == "ROLLBACK":
                raise sqlite3.OperationalError("rollback 拒绝")
            return connection.execute(statement)

        def close(self) -> None:
            self.close_called = True
            if close_fails:
                raise sqlite3.OperationalError("close 拒绝")
            connection.close()

    wrapped_connection = RollbackFailure()
    transaction = (
        store.read_transaction()
        if transaction_kind == "read"
        else store.write_transaction()
    )
    try:
        with monkeypatch.context() as patch:
            patch.setattr(store, "_connection", wrapped_connection)
            with pytest.raises(RuntimeError) as raised, transaction:
                raise failure
        assert raised.value is failure
        assert any("rollback 拒绝" in note for note in raised.value.__notes__)
        assert wrapped_connection.close_called
        if close_fails:
            assert any("close 拒绝" in note for note in raised.value.__notes__)
        else:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connection.execute("SELECT 1")

        with pytest.raises(RuntimeError, match="已关闭"), store.read_transaction():
            pass
        with pytest.raises(RuntimeError, match="已关闭"), store.write_transaction():
            pass
        with pytest.raises(RuntimeError, match="已关闭"):
            _ = store.connection
        # 业务访问已隔离，物理关闭仍须允许原owner重试并真实释放连接。
        store.close()
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")
    finally:
        if close_fails:
            connection.close()


async def test_catalog_changes_only_publish_commits_and_release_subscription(store: SessionCatalogStore) -> None:
    """读、回滚不唤醒；真实线程中的提交可到达订阅，关闭后释放监听。"""
    changes = store.changes()
    await anext(changes)
    pending = asyncio.create_task(anext(changes))
    try:
        await asyncio.sleep(0)
        with store.read_transaction() as connection:
            connection.execute("SELECT 1").fetchone()
        with pytest.raises(ValueError, match="撤销"), store.write_transaction():
            raise ValueError("撤销")
        done, _ = await asyncio.wait({pending}, timeout=0.02)
        assert not done

        def commit() -> None:
            with store.write_transaction() as connection:
                connection.execute("SELECT 1").fetchone()
        await asyncio.to_thread(commit)
        await asyncio.wait_for(pending, timeout=1)
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await changes.aclose()
    assert not store._commit_listeners


async def test_catalog_changes_subscribe_before_first_snapshot_and_coalesce(store: SessionCatalogStore) -> None:
    changes = store.changes()
    try:
        await anext(changes)
        for _ in range(3):
            with store.write_transaction():
                pass
        await asyncio.sleep(0)
        await asyncio.wait_for(anext(changes), timeout=1)
        assert store.current_generation() == 3
    finally:
        await changes.aclose()


@pytest.mark.asyncio
async def test_workspace_copy_publishes_archived_branch_with_original_receipts(
    store: SessionCatalogStore, sessions_root: Path,
) -> None:
    from app.core.session_catalog_store.workspace_copy import CopyDirectoryNode
    from app.core.session_creation import SessionCreationService

    owner = SessionCreationService(store=store, sessions_root=sessions_root, workspace_id=WORKSPACE_ID)
    source_parent, source_folder, source_child = [make_session_id() for _ in range(3)]
    existing = store.create_folder(make_session_id(), WORKSPACE_ID, None, "导入")
    options = {
        "operation_id": "catalog-copy", "workspace_id": WORKSPACE_ID,
        "source_workspace_id": OTHER_WORKSPACE_ID, "source_catalog_revision": 12, "source_scope_json": "frozen",
        "folder_name": "导入", "nodes": [
            CopyDirectoryNode(source_parent, None, "同名会话", 1, make_thread_id(), JUNE_1),
            CopyDirectoryNode(source_folder, source_parent, "子目录", 1, None, None),
            CopyDirectoryNode(source_child, source_folder, "下一层", 1, make_thread_id(), JUNE_1),
        ],
    }
    root = store.begin_workspace_copy(**options)
    assert root.catalog_revision is None
    root = store.publish_workspace_copy_folder(root.target_node_id, workspace_id=WORKSPACE_ID)
    assert store.get_node(existing.node_id).display_name == "导入"
    assert store.get_node(root.target_node_id).display_name == "导入 (2)"
    assert store.workspace_copy_progress("catalog-copy", workspace_id=WORKSPACE_ID, after_revision=None) == (
        root.catalog_revision, 0, 2, False,
    )
    assert store.begin_workspace_copy(**options) == root
    with pytest.raises(RuntimeError, match="不能修改来源"):
        store.begin_workspace_copy(**{**options, "source_scope_json": "different"})

    async def prepare(source_id):
        entry = store.workspace_copy_entry("catalog-copy", source_id)
        return await owner.prepare(
            idempotency_key=entry.target_node_id, title=entry.display_name,
            parent_node_id=entry.target_parent_id, purpose="workspace_copy", graph_binding=TEST_THREAD_GRAPH_BINDING,
            session_metadata={
                "kind": "normal", "delegation": None,
                "current_agent_id": "default", "current_model_plan_id": "default",
                "context_source_session_id": None,
            },
        )

    parent = await prepare(source_parent)
    with pytest.raises(KeyError):
        store.get_node(parent.session_id)
    with pytest.raises(ValueError, match="验证本次已完成"):
        await owner.publish_prepared(parent)
    await owner.publish_prepared(parent, verify_workspace_copy=lambda _: None)
    receipt = store.workspace_copy_entry("catalog-copy", source_parent)
    assert receipt.catalog_revision == store.current_navigation_revision()
    assert store.workspace_copy_progress(
        "catalog-copy", workspace_id=WORKSPACE_ID, after_revision=root.catalog_revision,
    ) == (receipt.catalog_revision, 1, None, False)
    assert store.get_node(parent.session_id).archived_at == JUNE_1.isoformat()
    assert store.get_model_cache_affinity_id(parent.session_id, workspace_id=WORKSPACE_ID) == parent.session_id
    folder = store.workspace_copy_entry("catalog-copy", source_folder)
    store.publish_workspace_copy_folder(folder.target_node_id, workspace_id=WORKSPACE_ID)
    with pytest.raises(RuntimeError, match="先恢复归档"):
        create_session(store, parent_node_id=folder.target_node_id)
    child = await prepare(source_child)
    await owner.publish_prepared(child, verify_workspace_copy=lambda _: None)
    assert store.get_node(child.session_id).archived_at == JUNE_1.isoformat()
    assert store.get_node(child.session_id).parent_node_id == folder.target_node_id
    first = store.workspace_copy_entry("catalog-copy", source_child)
    store.set_node_state(child.session_id, "deleting")
    assert store.workspace_copy_entry("catalog-copy", source_child) == first
    assert store.get_node(child.session_id).state == "deleting"


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["cancel", "moved_ancestor"])
async def test_workspace_copy_checks_cancel_and_entire_ancestor_chain_at_commit(
    store: SessionCatalogStore, sessions_root: Path, conflict: str,
) -> None:
    from app.core.session_catalog_store.workspace_copy import CopyDirectoryNode
    from app.core.session_creation import SessionCreationService

    owner = SessionCreationService(store=store, sessions_root=sessions_root, workspace_id=WORKSPACE_ID)
    source_folder, source_session = make_session_id(), make_session_id()
    root = store.begin_workspace_copy(
        operation_id="copy-conflict", workspace_id=WORKSPACE_ID, source_workspace_id=OTHER_WORKSPACE_ID,
        source_catalog_revision=1, source_scope_json="frozen", folder_name="导入",
        nodes=[CopyDirectoryNode(source_folder, None, "文件夹", 1, None, None),
               CopyDirectoryNode(source_session, source_folder, "会话", 1, make_thread_id(), None)],
    )
    store.publish_workspace_copy_folder(root.target_node_id, workspace_id=WORKSPACE_ID)
    folder = store.workspace_copy_entry("copy-conflict", source_folder)
    store.publish_workspace_copy_folder(folder.target_node_id, workspace_id=WORKSPACE_ID)
    target = store.workspace_copy_entry("copy-conflict", source_session)
    prepared = await owner.prepare(
        idempotency_key=target.target_node_id, title=target.display_name,
        parent_node_id=target.target_parent_id, purpose="workspace_copy", graph_binding=TEST_THREAD_GRAPH_BINDING,
        session_metadata={
            "kind": "normal", "delegation": None,
            "current_agent_id": "default", "current_model_plan_id": "default", "context_source_session_id": None,
        },
    )
    if conflict == "cancel":
        store.cancel_workspace_copy("copy-conflict", workspace_id=WORKSPACE_ID)
        assert store.workspace_copies_to_abort(workspace_id=WORKSPACE_ID, before="") == [
            ("copy-conflict", source_session, "会话导入已取消"),
        ]
    else:
        other = store.create_folder(make_session_id(), WORKSPACE_ID, None, "其它位置")
        store.move_node(root.target_node_id, other.node_id)
    with pytest.raises(RuntimeError, match="目标父级|导入已取消"):
        await owner.publish_prepared(prepared, verify_workspace_copy=lambda _: None)
    with pytest.raises(KeyError):
        store.get_node(prepared.session_id)
    assert store.workspace_copy_entry("copy-conflict", source_session).catalog_revision is None
