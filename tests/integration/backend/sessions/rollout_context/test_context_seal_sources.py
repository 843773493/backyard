"""真实 seal 的同次 canonical 读取、首错顺序与提交完整性合同。"""

from contextlib import nullcontext
from dataclasses import replace

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.refs import ref_identity
from app.services.infrastructure.rollout_context.assembly.seal_preflight import (
    ContextAssemblySealPreflightError,
)
from app.services.infrastructure.rollout_context.checkpoint.seal import preparation
from app.services.infrastructure.rollout_context.runtime.composer import (
    ContextPlanComposer,
)
from app.services.infrastructure.rollout_context.storage.catalog import (
    integrity,
)
from tests.integration.backend.sessions.rollout_context.test_context_production_prefix import (
    production_context as production_context,  # noqa: PLC0414 - 复用真实 prepare fixture
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)

pytestmark = pytest.mark.parametrize("registry_db", ["protected"], indirect=True)


@pytest.fixture(params=["batch", "checkpoint", "catalog"])
def canonical_reader(registry_db, request):
    saver, session, connection, _accepted = registry_db
    storage = saver._storage.storage
    # 从冷回执开始核对同次 prepare 的正文复用；跨调用的暖回执另有验收。
    storage._catalog_body_validation_cache = integrity.CatalogBodyValidationCache()
    thread = storage.main_thread_id(session)
    sequence, item_id, offset, length = connection.execute(
        "SELECT item_sequence,item_id,jsonl_offset,jsonl_length FROM item_catalog ORDER BY item_sequence LIMIT 1",
    ).fetchone()

    def read():
        if request.param == "batch":
            return storage.read_items(session, thread, item_ids=(item_id,), connection=connection)[0]
        if request.param == "checkpoint":
            with storage.jsonl_path(session, thread_id=thread).open("rb") as stream:
                return storage._read_item_at(
                    connection, stream, sequence=sequence, offset=offset, length=length,
                )
        return storage._read_canonical_item_from_catalog(
            connection, session_id=session, thread_id=thread, checkpoint_ns="", item_id=item_id,
        )

    return storage, session, thread, connection, item_id, read


@pytest.mark.parametrize("scoped", [False, True])
def test_canonical_readers_copy_only_when_validation_scope_retains_items(
    canonical_reader, monkeypatch, scoped,
):
    storage, session, thread, _connection, _item_id, read = canonical_reader
    jsonl = storage.jsonl_path(session, thread_id=thread)
    before = jsonl.read_bytes()
    copy = integrity.deepcopy
    copied = []

    def observe(item):
        copied.append(item.item_id)
        return copy(item)

    monkeypatch.setattr(integrity, "deepcopy", observe)
    with storage.catalog_body_validation_scope() if scoped else nullcontext():
        first = read()
        expected = first.to_dict()
        first.producer_ref["producer_id"] = "caller mutation"
        assert read().to_dict() == expected
    assert len(copied) == (2 if scoped else 0)
    assert jsonl.read_bytes() == before


def test_canonical_readers_reuse_validated_bytes_but_recheck_projection(
    canonical_reader, monkeypatch,
):
    storage, session, thread, connection, item_id, read = canonical_reader
    original_line = integrity.canonical_json_line
    validations = []

    def observe(value):
        validations.append(value)
        return original_line(value)

    monkeypatch.setattr(integrity, "canonical_json_line", observe)
    with storage.catalog_body_validation_scope():
        storage.initialize(session, thread_id=thread)
        assert len(validations) == 1
        first = read()
        original = first.to_dict()
        first.producer_ref["producer_id"] = "caller mutation"
        second = read()
        assert second.to_dict() == original
        assert len(validations) == 1

        connection.execute("UPDATE item_catalog SET tool_call_id='forged-projection' WHERE item_id=?", (item_id,))
        connection.commit()
        with pytest.raises(RuntimeError, match="tool_call_id 不一致"):
            read()
        assert len(validations) == 1


@pytest.fixture
def tool_messages():
    return (
        AIMessage(
            id="seal-source-assistant", content=[{"type": "text", "text": "读取前说明"}],
            tool_calls=[{"id": "seal-source-call", "name": "read_file", "args": {"path": "a.txt"}}],
        ),
        ToolMessage(
            id="seal-source-result", tool_call_id="seal-source-call",
            name="read_file", content="文件正文", status="success",
        ),
    )


@pytest.fixture
def during_wire_seal(monkeypatch):
    """区分准备阶段的预算投影和提交阶段的正式封存。"""
    original = preparation.seal_registered_plan
    active = False

    def seal(*args, **kwargs):
        nonlocal active
        active = True
        try:
            return original(*args, **kwargs)
        finally:
            active = False

    monkeypatch.setattr(preparation, "seal_registered_plan", seal)
    return lambda: active


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_wire_seal_reads_canonical_once_and_validates_after_projection(
    production_context, tool_messages, during_wire_seal, monkeypatch, target_format,
):
    saver, _session, _thread, _connection, _manager, prepare = production_context
    original_read = saver._storage.storage.read_ref_items
    original_project = saver._project_context_projection
    original_validate = saver._validate_snapshot_sources
    reads, projected, validated = [], [], []
    events = []

    def read(*args, **kwargs):
        result = original_read(*args, **kwargs)
        if during_wire_seal():
            assert kwargs.get("snapshot") is None
            reads.append((tuple(kwargs["refs"]), result))
            events.append("read")
        return result

    def project(*args, **kwargs):
        if during_wire_seal():
            projected.append(args[3])
            events.append("project")
        return original_project(*args, **kwargs)

    def validate(*args, **kwargs):
        validated.append(kwargs["items"])
        events.append("validate")
        return original_validate(*args, **kwargs)

    monkeypatch.setattr(saver._storage.storage, "read_ref_items", read)
    monkeypatch.setattr(saver, "_project_context_projection", project)
    monkeypatch.setattr(saver, "_validate_snapshot_sources", validate)
    result = prepare("one-source-read", request_messages=tool_messages, target_format=target_format)
    expected_refs = tuple(
        entry.ref for entry in result["snapshot"].selection
        if entry.ref.ref_type == "canonical_item" and entry.included
    )
    expected = {ref_identity(ref) for ref in expected_refs}
    assert len(reads) == len(projected) == len(validated) == 1
    assert reads[0][0] == expected_refs
    assert {ref_identity(ref) for ref in reads[0][0]} == expected == set(reads[0][1])
    assert reads[0][1] is projected[0] is validated[0]
    assert {item.semantic_kind for item in validated[0].values()} >= {"tool_call", "tool_result", "assistant_output"}
    assert events == ["read", "project", "validate"]


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_wire_seal_rejects_nested_payload_mutation_after_first_projection(
    production_context, tool_messages, during_wire_seal, monkeypatch, target_format,
):
    saver, session, _thread, connection, manager, prepare = production_context
    original_project = saver._project_context_projection
    original_validate = saver._validate_snapshot_sources
    pending = manager.prepare_pending()
    events = []

    def project(*args, **kwargs):
        result = original_project(*args, **kwargs)
        if not during_wire_seal():
            return result
        content = next(item for item in args[3].values() if item.semantic_kind == "assistant_output")
        assert isinstance(content.payload, list)
        content.payload[0]["text"] = "投影后正文已改变"
        events.append("project-mutate")
        return result

    def validate(*args, **kwargs):
        events.append("validate")
        return original_validate(*args, **kwargs)

    monkeypatch.setattr(saver, "_project_context_projection", project)
    monkeypatch.setattr(saver, "_validate_snapshot_sources", validate)
    with pytest.raises(ValueError, match="source-mismatch: context plan ref 与 canonical item 不一致"):
        prepare("mutated-local-source", request_messages=tool_messages, target_format=target_format)
    assert events == ["project-mutate", "validate"]
    assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (0,)
    assert connection.execute("SELECT plan_state FROM context_plans").fetchall() == [("unsealed",)]
    assert manager.prepare_pending() == pending
    assert "投影后正文已改变".encode() not in saver._storage.storage.jsonl_path(session).read_bytes()


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
@pytest.mark.parametrize("damage", ["catalog", "body"])
def test_full_audit_rejects_storage_damage_after_projection(
    production_context, during_wire_seal, monkeypatch, target_format, damage,
):
    saver, session, thread, connection, _manager, prepare = production_context
    storage = saver._storage.storage
    path = storage.jsonl_path(session, thread_id=thread)
    original_project = saver._project_context_projection
    original_bytes = path.read_bytes()
    damaged_bytes = original_bytes.replace("独立草稿".encode(), "损坏草稿".encode())
    assert original_bytes != damaged_bytes and len(original_bytes) == len(damaged_bytes)

    def project(*args, **kwargs):
        result = original_project(*args, **kwargs)
        if not during_wire_seal():
            return result
        if damage == "catalog":
            connection.execute("UPDATE item_catalog SET content_hash='forged-after-projection'")
            connection.commit()
        else:
            path.write_bytes(damaged_bytes)
        return result

    monkeypatch.setattr(saver, "_project_context_projection", project)
    # wire 使用已读取并校验的不可变副本；后续磁盘篡改由完整审计报告，不在每次写入重扫历史。
    result = prepare("storage-damage-after-projection", target_format=target_format)
    assert result["snapshot"].sealed
    assert any(message.content == "独立草稿" for message in result["messages"])
    assert connection.execute("SELECT plan_state FROM context_plans").fetchall() == [("sealed",)]
    error = "catalog 与 JSONL identity 不一致" if damage == "catalog" else "schema/content 非法"
    with pytest.raises(RuntimeError, match=error):
        storage.validate_index(session, thread)
    assert path.read_bytes() == (original_bytes if damage == "catalog" else damaged_bytes)


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
@pytest.mark.parametrize("missing_prefix", [False, True])
def test_wire_seal_keeps_plan_and_prefix_validation_before_source_read(
    production_context, during_wire_seal, monkeypatch, target_format, missing_prefix,
):
    _saver, _session, _thread, connection, manager, prepare = production_context
    original_assembly = ContextPlanComposer.assembly
    pending = manager.prepare_pending()

    def assembly(*args, **kwargs):
        snapshot = original_assembly(*args, **kwargs)
        if not during_wire_seal():
            return snapshot
        selection = snapshot.selection
        index = next(index for index, entry in enumerate(selection) if entry.ref.ref_type == "canonical_item")
        missing = replace(selection[index], ref=replace(selection[index].ref, ref_id="missing-wire-source"))
        object.__setattr__(snapshot, "refs", tuple(
            missing.ref if ref == selection[index].ref else ref for ref in snapshot.refs
        ))
        object.__setattr__(snapshot, "selection", (*selection[:index], missing, *selection[index + 1:]))
        if missing_prefix:
            object.__setattr__(snapshot, "seal_binding", None)
        else:
            object.__setattr__(snapshot.selection[0], "plan_ordinal", 9)
        return snapshot

    monkeypatch.setattr(ContextPlanComposer, "assembly", assembly)
    error, match = (
        (ValueError, "source-mismatch: wire seal 缺少已绑定 prefix")
        if missing_prefix
        else (ItemSchemaError, "selection.plan_ordinal 必须从 0 连续递增")
    )
    with pytest.raises(error, match=match):
        prepare("wire-first-error", target_format=target_format)
    assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (0,)
    assert manager.prepare_pending() == pending


@pytest.fixture
def direct_snapshot(registry_db, tool_messages):
    saver, session, _connection, accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    saver.ensure_request_items(
        session, thread, turn_id=accepted["turn_id"],
        execution_id=accepted["initial_execution_id"], messages=tool_messages,
    )
    plan = saver.compose_committed_context_plan(
        session, thread, plan_id="direct-source-seal", include_pending_notices=False,
        tool_set=ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()),
    )
    registered = saver.create_context_plan(
        session, replace(plan, plan_creation_idempotency_key="direct-source-create"),
    )
    return ContextPlanComposer().assembly(
        plan=registered.draft, assembly_id="direct-source-assembly", session_id=session,
        thread_id=thread, turn_id=accepted["turn_id"],
        execution_id=accepted["initial_execution_id"], provider_version="direct-source-provider",
    )


def test_direct_snapshot_reads_disjoint_tool_and_remaining_sources(
    registry_db, direct_snapshot, monkeypatch,
):
    saver, session, connection, _accepted = registry_db
    original_read = saver._storage.storage.read_ref_items
    reads = []

    def read(*args, **kwargs):
        reads.append(tuple(kwargs["refs"]))
        return original_read(*args, **kwargs)

    monkeypatch.setattr(saver._storage.storage, "read_ref_items", read)
    commit_id = saver.seal_context_assembly(
        session, direct_snapshot.thread_id, direct_snapshot,
        seal_idempotency_key="direct-source-key", seal_input_hash=sha256_jcs("direct-source-input"),
    )
    assert isinstance(commit_id, int)
    assert len(reads) == 2
    tool_keys, remaining_keys = ({ref_identity(ref) for ref in refs} for refs in reads)
    assert tool_keys.isdisjoint(remaining_keys)
    assert tool_keys == {
        ref_identity(ref) for ref in direct_snapshot.refs if ref.semantic_kind in {"tool_call", "tool_result"}
    }
    assert tool_keys | remaining_keys == {ref_identity(ref) for ref in direct_snapshot.refs}
    assert connection.execute("SELECT assembly_id FROM context_assemblies").fetchall() == [(direct_snapshot.assembly_id,)]


@pytest.mark.parametrize("missing_kind", ["tool_call", "tool-pair", "assistant_output"])
def test_direct_snapshot_keeps_tool_read_before_preflight_and_remaining_read_after(
    registry_db, direct_snapshot, monkeypatch, missing_kind,
):
    saver, session, connection, _accepted = registry_db
    selection = direct_snapshot.selection
    index = next(
        index for index, entry in enumerate(selection)
        if entry.ref.semantic_kind == ("tool_call" if missing_kind == "tool-pair" else missing_kind)
    )
    missing = replace(selection[index], ref=replace(selection[index].ref, ref_id="missing-source"))
    object.__setattr__(direct_snapshot, "selection", (*selection[:index], missing, *selection[index + 1:]))
    if missing_kind == "tool-pair":
        result_index = next(index for index, entry in enumerate(selection) if entry.ref.semantic_kind == "tool_result")
        object.__setattr__(
            direct_snapshot.selection[result_index], "ref",
            replace(selection[result_index].ref, ref_id="missing-result"),
        )
    object.__setattr__(direct_snapshot.selection[0], "plan_ordinal", 9)
    original_read = saver._storage.storage.read_ref_items
    reads = []

    def read(*args, **kwargs):
        reads.append(tuple(kwargs["refs"]))
        return original_read(*args, **kwargs)

    monkeypatch.setattr(saver._storage.storage, "read_ref_items", read)
    error, match = (
        (KeyError, "canonical item catalog 缺少请求的 item: missing-source")
        if missing_kind in {"tool_call", "tool-pair"}
        else (ContextAssemblySealPreflightError, "seal-dispatch-plan-ordinal-conflict")
    )
    with pytest.raises(error, match=match):
        saver.seal_context_assembly(
            session, direct_snapshot.thread_id, direct_snapshot,
            seal_idempotency_key="invalid-direct-key", seal_input_hash=sha256_jcs("invalid-direct-input"),
        )
    assert len(reads) == 1
    assert any(ref.ref_id == "missing-source" for ref in reads[0]) == (missing_kind in {"tool_call", "tool-pair"})
    if missing_kind == "tool-pair":
        assert tuple(ref_identity(ref) for ref in reads[0]) == (
            ("canonical_item", "missing-source", direct_snapshot.thread_id),
            ("canonical_item", "missing-result", direct_snapshot.thread_id),
        )
    assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (0,)
