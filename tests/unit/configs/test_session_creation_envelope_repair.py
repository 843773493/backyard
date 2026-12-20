"""旧创建 journal 的一次性 envelope 修复：只处理带下线字段的冻结记录。"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from app.core.session_catalog_store import (
    SessionCatalogStore,
    catalog_database_path,
)
from app.core.session_catalog_store.creation_envelope import (
    compute_session_creation_preimage_hash,
    serialize_session_creation_metadata,
)
from app.core.sqlite_state import sqlite_file_uri
from app.core.workspace_identity import bind_workspace_id
from configs.maintenance.session_creation_envelope_repair import (
    JOURNAL_NAME,
    preview_legacy_creation_records,
    repair_legacy_creation_records,
)
from configs.maintenance.startup import prepare_startup_migrations
from tests.support.canonical_id_at import session_id_for_name_at, thread_id_for_name_at
from tests.support.graph_binding import TEST_THREAD_GRAPH_BINDING

WORKSPACE_ID = "01a23588-8dd5-71b2-b1f8-bd459aa6f57e"


def _catalog_path(workspace_root: Path) -> Path:
    return catalog_database_path(workspace_root / ".boxteam/sessions")


def _metadata(*, legacy: bool) -> dict[str, object]:
    metadata: dict[str, object] = {
        "context_source_session_id": None,
        "current_agent_id": "default",
        "current_model_plan_id": "default",
        "delegation": None,
        "kind": "normal",
    }
    if legacy:
        metadata["generation_origin"] = None
    return metadata


def _create_legacy_record(workspace_root: Path) -> str:
    """造一条旧构建形态的冻结记录：带 generation_origin 且 preimage 自洽。"""
    workspace_root.mkdir(parents=True, exist_ok=True)
    bind_workspace_id(workspace_root, WORKSPACE_ID)
    catalog_path = _catalog_path(workspace_root)
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    store = SessionCatalogStore(catalog_path, workspace_root / ".boxteam/sessions")
    try:
        metadata = _metadata(legacy=True)
        preimage = compute_session_creation_preimage_hash(
            workspace_id=WORKSPACE_ID,
            parent_node_id=None,
            title="旧会话",
            title_source="user",
            purpose="normal",
            graph_binding=TEST_THREAD_GRAPH_BINDING,
            session_metadata=metadata,
            request_intent=None,
        )
        record = store.create_or_get_creation_record(
            idempotency_key="legacy-key",
            workspace_id=WORKSPACE_ID,
            parent_node_id=None,
            display_name="旧会话",
            purpose="normal",
            graph_binding=TEST_THREAD_GRAPH_BINDING,
            session_metadata_json=json.dumps(
                metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ),
            preimage_hash=preimage,
            created_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            session_id=session_id_for_name_at("legacy-key", datetime(2026, 6, 1, 12, 0, tzinfo=UTC)),
            main_thread_id=thread_id_for_name_at("legacy-key", datetime(2026, 6, 1, 12, 0, tzinfo=UTC)),
        )
        return record.session_creation_idempotency_key
    finally:
        store.close()


def _envelope_validates(workspace_root: Path) -> bool:
    catalog_path = _catalog_path(workspace_root)
    store = SessionCatalogStore(catalog_path, workspace_root / ".boxteam/sessions")
    try:
        store.verify_creation_record_envelopes(connection=store.connection)
        return True
    except Exception:  # noqa: BLE001 - 测试只关心是否通过
        return False
    finally:
        store.close()


def test_preview_counts_only_legacy_records(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    _create_legacy_record(workspace_root)

    assert preview_legacy_creation_records(workspace_root) == 1
    assert not _envelope_validates(workspace_root)


def test_repair_removes_legacy_field_and_keeps_envelope_valid(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    _create_legacy_record(workspace_root)

    report = repair_legacy_creation_records(workspace_root=workspace_root)

    assert report["state"] == "completed"
    assert report["repaired"] == 1
    assert Path(str(report["backup"])).is_file()
    assert preview_legacy_creation_records(workspace_root) == 0
    assert _envelope_validates(workspace_root)
    journal = json.loads((workspace_root / ".boxteam" / JOURNAL_NAME).read_text(encoding="utf-8"))
    assert journal["state"] == "completed"
    assert journal["repaired"] == 1
    # 重复执行无副作用
    assert repair_legacy_creation_records(workspace_root=workspace_root)["repaired"] == 0


def test_repair_keeps_current_records_untouched(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    catalog_path = _catalog_path(workspace_root)
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    store = SessionCatalogStore(catalog_path, workspace_root / ".boxteam/sessions")
    try:
        metadata = _metadata(legacy=False)
        store.create_or_get_creation_record(
            idempotency_key="current-key",
            workspace_id=WORKSPACE_ID,
            parent_node_id=None,
            display_name="新会话",
            purpose="normal",
            graph_binding=TEST_THREAD_GRAPH_BINDING,
            session_metadata_json=serialize_session_creation_metadata(metadata),
            preimage_hash=compute_session_creation_preimage_hash(
                workspace_id=WORKSPACE_ID, parent_node_id=None, title="新会话",
                title_source="user", purpose="normal",
                graph_binding=TEST_THREAD_GRAPH_BINDING, session_metadata=metadata,
            ),
            created_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            session_id=session_id_for_name_at("current-key", datetime(2026, 6, 1, 12, 0, tzinfo=UTC)),
            main_thread_id=thread_id_for_name_at("current-key", datetime(2026, 6, 1, 12, 0, tzinfo=UTC)),
        )
        before = store.connection.execute(
            "SELECT session_metadata_json, preimage_hash FROM session_creation_records"
        ).fetchone()
    finally:
        store.close()

    assert preview_legacy_creation_records(workspace_root) == 0
    assert repair_legacy_creation_records(workspace_root=workspace_root)["repaired"] == 0
    with sqlite3.connect(sqlite_file_uri(catalog_path), uri=True) as connection:
        after = connection.execute(
            "SELECT session_metadata_json, preimage_hash FROM session_creation_records"
        ).fetchone()
    assert tuple(after) == tuple(before)


def test_repair_refuses_tampered_preimage(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    _create_legacy_record(workspace_root)
    catalog_path = _catalog_path(workspace_root)
    with sqlite3.connect(sqlite_file_uri(catalog_path), uri=True) as connection:
        connection.execute(
            "UPDATE session_creation_records SET preimage_hash = ? WHERE session_creation_idempotency_key = 'legacy-key'",
            ("0" * 64,),
        )

    try:
        repair_legacy_creation_records(workspace_root=workspace_root)
    except ValueError as error:
        assert "preimage" in str(error)
    else:  # pragma: no cover - 必须拒绝
        raise AssertionError("篡改的 preimage 必须被拒绝")
    assert preview_legacy_creation_records(workspace_root) == 1


def test_startup_preview_reports_without_writing(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    _create_legacy_record(workspace_root)
    catalog_file = _catalog_path(workspace_root)
    before = catalog_file.read_bytes()

    report = prepare_startup_migrations(
        boxteam_home=tmp_path / "home",
        project_root=Path.cwd(),
        gateway_root=tmp_path / "home/state/gateway",
        workspaces=(workspace_root,),
        preview=True,
    )

    assert report["session_creation_envelopes"]["state"] == "migration_required"
    assert preview_legacy_creation_records(workspace_root) == 1
    assert not (workspace_root / ".boxteam" / JOURNAL_NAME).exists()
    assert catalog_file.read_bytes() == before


def test_startup_repairs_legacy_envelope(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    _create_legacy_record(workspace_root)

    report = prepare_startup_migrations(
        boxteam_home=tmp_path / "home",
        project_root=Path.cwd(),
        gateway_root=tmp_path / "home/state/gateway",
        workspaces=(workspace_root,),
    )

    assert report["session_creation_envelopes"]["state"] == "completed"
    assert report["session_creation_envelopes"]["workspaces"][0]["repaired"] == 1
    assert preview_legacy_creation_records(workspace_root) == 0
    assert _envelope_validates(workspace_root)
    assert (workspace_root / ".boxteam" / JOURNAL_NAME).is_file()
