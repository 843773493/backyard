"""详情查询只恢复命中的真实封存快照，未命中正文按需检测损坏。"""

import json
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from unittest.mock import create_autospec

import pytest

from app.abstractions.session_context import (
    SessionContextMessageSourceProtocol,
)
from app.abstractions.session_read import SessionListReaderProtocol
from app.schemas.internal_v2.session import SessionDTO
from app.schemas.internal_v2.session_context import SessionContextReadRequest
from app.services.business.session_context_query.workspace import (
    SessionContextQueryService,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_identity,
    session_resource_uri,
)
from app.services.infrastructure.rollout_context.assembly.content_store import (
    without_snapshot_replay,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.rollout_context.test_assembly_manifest import (
    _seal,
)
from tests.integration.backend.sessions.rollout_context.test_assembly_manifest import (
    assembly_case as assembly_case,  # noqa: PLC0414 - 按当前测试文件隔离真实存储
)
from tests.support.rollout.request_snapshots import read_retained_request_snapshots


@pytest.fixture
def assembly_detail(assembly_case):
    case = assembly_case
    snapshots = tuple(_seal(case, f"detail-{index}") for index in range(12))
    workspace_id = "00000000-0000-4000-8000-000000000001"
    identity = session_resource_identity(workspace_id, case.session_id)
    uri = session_resource_uri(workspace_id, case.session_id)
    lookup = create_autospec(SessionListReaderProtocol, spec_set=True)
    lookup.session_read_admission.return_value = nullcontext()
    lookup.get.return_value = SessionDTO(
        session_id=case.session_id, thread_id=case.thread_id,
        workspace_id=workspace_id, resource_identity=identity, uri=uri, scope="workspace",
        title="详情读取",
        created_at=datetime.now(UTC), updated_at=datetime.now(UTC),
    )
    with RolloutCheckpointSaver(case.sessions) as cold:
        service = SessionContextQueryService(
            assembly_source=cold, session_lookup=lookup, workspace_id=workspace_id,
            message_source=create_autospec(SessionContextMessageSourceProtocol, spec_set=True),
        )
        query = SessionContextReadRequest(
            resource_identity=identity, uri=uri, scope="workspace", view="assembly",
            assembly_ref=snapshots[-1].assembly_id,
            max_chars=65_536,
        )
        yield case, snapshots, cold, service, query


@pytest.mark.asyncio
async def test_detail_read_only_restores_selected_assembly(assembly_detail, request):
    case, snapshots, cold, service, query = assembly_detail
    target = snapshots[-1]
    listing = await service.read_context(query.model_copy(update={"view": "assemblies", "assembly_ref": None}))
    assert [item.data for item in listing.items] == [
        {"session_id": value.session_id, "assembly_id": value.assembly_id, "plan_id": value.plan_id,
         "history_view_revision": value.history_view_revision, "source_overlay_epoch": value.source_overlay_epoch,
         "selection_count": len(value.selection), "target_format": value.target_format}
        for value in reversed(snapshots)
    ]
    expected = cold.read_context_assembly_history(
        case.session_id, case.thread_id, target.assembly_id,
    )
    before = case.jsonl_path.read_bytes()
    started = perf_counter()
    result = await service.read_context(query)
    elapsed = (perf_counter() - started) * 1000
    assert result.items[0].data["assembly_id"] == target.assembly_id
    assert result.items[0].data["selection_count"] == len(target.selection)
    assert result.items[0].data["history_message_count"] == len(expected.messages)
    assert result.items[0].data["history_loss_count"] == len(expected.losses)
    assert len([item for item in result.items if item.kind == "selection"]) == len(target.selection)
    assert case.jsonl_path.read_bytes() == before
    evidence = TestRunContext.from_test_file(Path(request.node.path)).prepare().artifacts_dir
    (evidence / "detail-read.json").write_text(json.dumps({
        "milliseconds": elapsed,
        "result": result.model_dump(mode="json"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"milliseconds": elapsed}))


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["header", "body", "replay"])
async def test_detail_defers_unselected_damage_but_rejects_selected_damage(assembly_detail, damage):
    case, snapshots, cold, service, query = assembly_detail
    expected = await service.read_context(query)
    list_query = query.model_copy(update={"view": "assemblies", "assembly_ref": None})
    listing = await service.read_context(list_query)
    old = snapshots[0]
    with case.connection:
        if damage == "header":
            case.connection.execute("UPDATE context_assemblies SET plan_hash='forged' WHERE assembly_id=?", (old.assembly_id,))
        elif damage == "body":
            case.connection.execute("UPDATE context_assemblies SET snapshot_json='{}' WHERE assembly_id=?", (old.assembly_id,))
        else:
            raw, = case.connection.execute(
                "SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (old.assembly_id,),
            ).fetchone()
            case.connection.execute(
                "UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?",
                (without_snapshot_replay(raw) + b"broken", old.assembly_id),
            )
    before = case.connection.execute("SELECT * FROM context_assemblies ORDER BY rowid").fetchall()
    jsonl = case.jsonl_path.read_bytes()
    assert (await service.read_context(query)).model_dump() == expected.model_dump()
    broken_query = query.model_copy(update={
        "assembly_ref": old.assembly_id,
    })
    error, message = {
        "header": (RuntimeError, "context assembly header"),
        "body": (ValueError, "assembly content manifest 格式不受支持"),
        "replay": (ValueError, "assembly content 精确正文损坏"),
    }[damage]
    with pytest.raises(error, match=message):
        await service.read_context(broken_query)
    # 完整列表仍维持恢复全部快照的校验合同。
    with pytest.raises(error, match=message):
        read_retained_request_snapshots(cold._storage, case.session_id, case.thread_id)
    if damage == "replay":
        assert (await service.read_context(list_query)).model_dump() == listing.model_dump()
    else:
        with pytest.raises(error, match="summary header" if damage == "header" else message):
            await service.read_context(list_query)
    assert case.connection.execute("SELECT * FROM context_assemblies ORDER BY rowid").fetchall() == before
    assert case.jsonl_path.read_bytes() == jsonl
