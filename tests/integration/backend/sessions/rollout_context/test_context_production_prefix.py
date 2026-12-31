"""真实 Saver prepare → seal → CSM 确认 → Provider request 的纵向验证。"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from zlib import compress

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
    compute_capability_profile_hash,
)
from app.agents.providers.request_budget import estimate_wire_input
from app.agents.providers.wire_finalize import finalize_provider_wire
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_prefixed_id, create_uuid_hex
from app.core.session_catalog_store import SessionCatalogStore
from app.core.session_control_store import SessionControlStore
from app.core.session_thread_context import session_thread_owner_scope
from app.core.sqlite_state import utc_now_text
from app.core.thread_creation import ThreadCreationService
from app.domain.context_compaction import (
    CompactionPolicy,
    ContextCapacityError,
    ModelCapacity,
)
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import selection_ref_identity
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.serialization import normalize_wire_request
from app.prompting.validation import parse_root_section
from app.services.infrastructure.rollout_context.assembly import (
    reader as assembly_reader,
)
from app.services.infrastructure.rollout_context.assembly.content_store import (
    load_snapshot,
    pack_snapshot_manifest,
    read_snapshot_manifest,
    store_snapshot,
    without_snapshot_replay,
)
from app.services.infrastructure.rollout_context.assembly.plans import (
    registry as plan_registry,
)
from app.services.infrastructure.rollout_context.assembly.plans import (
    sealing as plan_sealing,
)
from app.services.infrastructure.rollout_context.checkpoint.owner import context_owner
from app.services.infrastructure.rollout_context.checkpoint.owner.context_projection import (
    ContextProjectionResult,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.checkpoint.seal import preparation
from app.services.infrastructure.rollout_context.provider import native_request
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceDescriptor,
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    DetailUnavailableError,
)
from app.services.infrastructure.rollout_context.storage.catalog.context_notices import (
    context_notice_metadata,
)
from app.services.mapping.itemized.canonical_langchain import (
    project_summary_source,
    summary_source_groups,
)
from tests.support.rollout.context_registry import mutate_seal_projection
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)
from tests.support.rollout.detail_payloads import DetailPayload

pytestmark = pytest.mark.parametrize("registry_db", ["protected"], indirect=True)

@pytest.fixture
def production_context(frozen_provider_activation, frozen_provider_wire, registry_db, request):
    saver, session, connection, accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    manager = ContextSourceManager(
        owner=ContextSourceOwnerKey(session, thread), control_state_port=saver,
    )
    if getattr(request, "param", True):
        manager.register(ContextSourceDescriptor(
            source_id="instruction:R01", source_kind="agent_instructions", name="Agent 基础说明",
            description="Agent 基础说明", internal_locator="instruction-producer://R01",
            root_placement="root_eligible",
        ), tracking_status="tracked")
        manager.observe("instruction:R01", "基础规则第一版", revision="instructions:1")
    selected = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
    def prepare(
        key, *, supplier=None, target_format="chat_completions",
        request_messages=(), source_message_grouping="aggregate", freeze_only=False, accepted_turn=None,
        model_capacity=None, exact_replay=False, source_manager=manager,
    ):
        turn = accepted if accepted_turn is None else accepted_turn
        admission = saver.execution_admission(
            session, thread_id=thread, execution_id=turn["initial_execution_id"],
        )
        with (
            session_thread_owner_scope(
                MutationIntentOwner(session, thread), langgraph_thread_id=thread,
            ),
            execution_admission_scope(admission, langgraph_thread_id=thread),
        ):
            prepare_request = saver.freeze_context_for_provider if freeze_only else saver.prepare_context_for_provider
            return prepare_request(
                session, thread, turn_id=turn["turn_id"],
                execution_id=turn["initial_execution_id"],
                plan_creation_idempotency_key="create:" + key,
                seal_idempotency_key="seal:" + key,
                request_messages=request_messages, exact_replay=exact_replay,
                model_capacity=model_capacity,
                source_message_grouping=source_message_grouping,
                context_source_manager=source_manager,
                tool_set_supplier=supplier or (lambda: selected),
                **frozen_provider_wire("production-provider", target_format),
                **frozen_provider_activation(saver, plan_creation_idempotency_key='create:' + key),
            )

    return saver, session, thread, connection, manager, prepare


@pytest.fixture
async def production_sibling(production_context):
    """建立与 owner 真实 ingress 同 ID、正文不同的 sibling canonical 输入。"""
    saver, session, thread, _connection, _manager, _prepare = production_context
    storage = saver._storage.storage
    owner_item = next(item for item in storage.read_items(session, thread) if item.semantic_kind == "user_input")
    sessions = storage.sessions_dir
    catalog = SessionCatalogStore(sessions.parent / "navigation/session-catalog.sqlite", sessions)
    control = SessionControlStore(storage._path_resolver.resolve_session_node(session) / "session-control.sqlite")
    creator = ThreadCreationService(
        store=catalog, control_store=control, sessions_root=sessions,
        workspace_id=catalog.get_node(session).workspace_id,
        compute_capability_profile_hash=compute_capability_profile_hash,
    )
    try:
        child = await creator.create(
            idempotency_key="prefix-sibling", session_id=session, thread_id=None,
            delegation_id=None, initial_state="idle", artifact_manifest={},
            session_metadata={
                "graph_binding": {
                    "graph_id": DEEP_AGENT_GRAPH_BINDING.graph_id,
                    "graph_revision": DEEP_AGENT_GRAPH_BINDING.graph_revision,
                    "graph_schema_hash": DEEP_AGENT_GRAPH_BINDING.graph_schema_hash,
                    "capability_profile_hash": DEEP_AGENT_GRAPH_BINDING.capability_profile_hash,
                }, "capability_profile": dict(DEEP_AGENT_CAPABILITY_PROFILE),
                "task_seed": None, "task_reference": None,
            },
        )
        saver.accept_turn(
            session, thread_id=child.child_thread_id, root_item_id=owner_item.item_id,
            accepted_ingress_id="prefix-sibling-ingress", acceptance_idempotency_key="prefix-sibling-accept",
            job_id="prefix-sibling-job", admission_idempotency_key="prefix-sibling-admit",
            payload="兄弟线程同名输入不能进入 owner 的前缀或 source-cut", payload_kind="text",
        )
        sibling_item = storage.read_items(session, child.child_thread_id, item_ids=(owner_item.item_id,))[0]
        yield owner_item, child.child_thread_id, sibling_item
    finally:
        control.close()
        catalog.close()


@pytest.mark.parametrize("source_count", [1, 4])
@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_cold_projection_preserves_content_and_rejects_damaged_storage(
    production_context, source_count, target_format,
):
    saver, session, thread, _connection, manager, prepare = production_context
    for index in range(1, source_count):
        source_id = f"instruction:locator:{index}"
        manager.register(ContextSourceDescriptor(
            source_id=source_id, source_kind="agent_instructions", name=source_id,
            description="快照定位共享验证", internal_locator=f"instruction-producer://locator/{index}",
            root_placement="root_eligible",
        ), tracking_status="tracked")
        manager.observe(source_id, f"补充规则{index}", revision=f"locator:{index}")
    prepared = prepare("detail-snapshot-locator", target_format=target_format)
    expected = ContextProjectionResult(
        prepared["snapshot"], prepared["messages"], prepared["tools"], prepared["losses"],
        prepared.get("native_projection"), prepared["resource_refs"], prepared["plan"],
    )
    if target_format == "responses":
        native = prepared["native_projection"]
        snapshot = prepared["snapshot"]
        assert native["assembly_id"] == snapshot.assembly_id
        assert native["selection"] == [entry.to_dict() for entry in snapshot.selection]
    source = next(source for source in prepared["snapshot"].contributions
                  if source.source_binding is not None and source.source_binding.source_ref == "instruction:R01")
    detail_ref = next(entry.detail_ref for entry in prepared["snapshot"].selection
                      if entry.contribution_id == source.contribution_id and entry.included)
    target = DetailPayload.for_owner(saver._detail_store, detail_ref)
    raw = target.read()
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        plan = prepared["snapshot"].as_sealed_plan()
        for _ in range(2):
            assert cold.project_context_plan_for_dispatch(session, thread, plan, target_format=target_format) == expected
        damaged = raw.replace("基础规则第一版".encode(), "基础规则被篡改".encode(), 1)
        assert damaged != raw
        try:
            target.replace(damaged)
            with pytest.raises(DetailUnavailableError, match="hash/length 不一致"):
                cold.project_context_plan_for_dispatch(session, thread, plan, target_format=target_format)
            assert target.read() == damaged
        finally:
            target.replace(raw)
        # 同一 Saver 的下一次调用须重新核验 catalog locator，不能跨快照保留目录。
        node = cold._storage.storage.fork_paths.thread_node(session, thread)
        hidden = node.with_name(node.name + "-moved")
        node.rename(hidden)
        try:
            with pytest.raises(RuntimeError, match="冻结 locator 缺失"):
                cold.project_context_plan_for_dispatch(session, thread, plan, target_format=target_format)
        finally:
            hidden.rename(node)


def test_prepare_bounds_predecessor_reads_and_public_composition_per_snapshot(
    production_context, monkeypatch,
):
    saver, session, thread, _connection, manager, prepare = production_context
    assemblies = saver._storage.assemblies
    original_latest = assemblies.latest_context_assembly
    original_transaction_latest = assemblies._latest_context_assembly_connection
    original_id = assemblies._latest_context_assembly_id_connection
    reads = []
    seal_predecessors = []
    identities = []
    historical_cuts = []

    def read_latest(snapshot, **kwargs):
        previous = original_latest(snapshot, **kwargs)
        reads.append((snapshot, previous))
        return previous

    def read_transaction_latest(connection, *args, **kwargs):
        if kwargs.get("excluding_assembly_id") is not None:
            assert connection.in_transaction
            seal_predecessors.append(kwargs["excluding_assembly_id"])
        return original_transaction_latest(connection, *args, **kwargs)

    def read_id(*args, **kwargs):
        assembly_id = original_id(*args, **kwargs)
        (historical_cuts if kwargs.get("include_retired") else identities).append(assembly_id)
        return assembly_id

    monkeypatch.setattr(assemblies, "latest_context_assembly", read_latest)
    monkeypatch.setattr(assemblies, "_latest_context_assembly_connection", read_transaction_latest)
    monkeypatch.setattr(assemblies, "_latest_context_assembly_id_connection", read_id)
    first = prepare("snapshot-first")
    manager.observe("instruction:R01", "基础规则第二版", revision="instructions:2")
    second = prepare("snapshot-second")
    assert not reads
    assert seal_predecessors == [first["assembly_id"], second["assembly_id"]]
    assert identities == [None] * 3 + [first["assembly_id"]] * 3
    # 第一次没有活动前驱，仍须确认是否存在已退役请求留下的历史来源切点。
    assert historical_cuts == [None]
    cold = RolloutCheckpointSaver(saver._storage.storage.sessions_dir)
    restored = cold.get_context_assembly(session, thread, assembly_id=second["assembly_id"])
    messages, tools, losses = cold.project_context_plan_to_provider(
        session, thread, restored.as_sealed_plan(), target_format="chat_completions",
        include_runtime_notices=True, include_summaries=True,
    )
    assert (messages, tools, losses) == (second["messages"], second["tools"], ())
    with saver._context_reader.open_snapshot(session, thread, "") as snapshot:
        plan = saver.compose_committed_context_plan(
            session, thread, plan_id="public-snapshot",
            tool_set=ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()),
            read_snapshot=snapshot,
        )
        assert reads[-1][0] is snapshot
        assert reads[-1][1].assembly_id == second["assembly_id"]
    assert len(reads) == 1
    assert (plan.session_id, plan.thread_id) == (session, thread)


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_prepare_preserves_source_frontiers_and_provider_request(production_context, target_format):
    saver, session, thread, connection, manager, prepare = production_context
    selected = ToolSetSnapshot(
        selection_revision=sha256_jcs("source-frontier-tools"),
        tools=({
            "name": "inspect_frontier", "description": "保留完整工具正文" * 256,
            "parameters": {"type": "object", "properties": {
                "value": {"type": "string", "examples": ["来源正文" * 128]},
            }},
        },),
    )
    prepare("frontier-first", target_format=target_format, supplier=lambda: selected)
    for key in ("frontier-second", "frontier-third"):
        manager.observe("instruction:R01", "基础规则第二版", revision="instructions:2")
        prepared = prepare(key, target_format=target_format, supplier=lambda: selected)
        source_positions = connection.execute(
            "SELECT source_cut_position_kind,source_cut_item_id FROM context_assembly_selections "
            "WHERE assembly_id=? AND included=1 AND ref_type='request_only'",
            (prepared["assembly_id"],),
        ).fetchall()
        assert source_positions and all(kind == "after_canonical" and item_id for kind, item_id in source_positions)
    raw, = connection.execute(
        "SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (prepared["assembly_id"],),
    ).fetchone()
    manifest = read_snapshot_manifest(raw)
    assert set(manifest["_adopted"]) == {"seal_binding"}
    tool_ref, = [entry["ref"] for entry in manifest["selection"]
                 if entry["included"] and entry["ref"]["ref_type"] == "tool_set"]
    assert tool_ref["tools"][0]["name"] == "inspect_frontier"
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        restored = cold.get_context_assembly(session, thread, assembly_id=prepared["assembly_id"])
        assert restored.to_dict() == prepared["snapshot"].to_dict()
        assert cold.project_context_plan_to_provider(
            session, thread, restored.as_sealed_plan(), target_format=target_format,
            include_runtime_notices=True, include_summaries=True,
        ) == (prepared["messages"], prepared["tools"], prepared["losses"])


@pytest.mark.parametrize("damage", ["old-request-body", "source-binding", "source-position"])
def test_source_frontier_reads_only_its_consumed_history(production_context, damage):
    saver, session, thread, connection, manager, prepare = production_context
    first = prepare("source-history-first", exact_replay=True)
    manager.observe("instruction:R01", "基础规则第二版", revision="instructions:2")
    second = prepare("source-history-second")
    if damage == "old-request-body":
        raw = connection.execute("SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (first["assembly_id"],)).fetchone()[0]
        connection.execute(
            "UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?",
            (without_snapshot_replay(raw) + b"broken", first["assembly_id"]),
        )
    elif damage == "source-binding":
        mutate_seal_projection(connection,"UPDATE context_assembly_contributions SET binding_manifest_json=json_set(binding_manifest_json, '$.source_binding.source_ref', 'forged-source') WHERE assembly_id=?", (first["assembly_id"],))
    else:
        mutate_seal_projection(connection,"UPDATE context_assembly_selections SET source_cut_position_kind=NULL, source_cut_item_id=NULL WHERE assembly_id=?", (first["assembly_id"],))
    connection.commit()
    third = prepare("source-history-third")
    assert third["snapshot"].seal_binding.previous_assembly_id == second["assembly_id"]
    match = {
        "old-request-body": "assembly content 精确正文损坏",
        "source-binding": "context assembly frozen sources",
        "source-position": "context assembly frozen sources",
    }[damage]
    with pytest.raises((ValueError, RuntimeError), match=match):
        saver.get_context_assembly(session, thread, assembly_id=first["assembly_id"])


@pytest.mark.parametrize("production_context", [False], indirect=True, ids=["no-sources"])
def test_prepare_reuses_frozen_predecessor_only_within_one_attempt(
    production_context, monkeypatch,
):
    saver, session, thread, _connection, _manager, prepare = production_context
    first = prepare("pure-validation-first", exact_replay=True)
    assemblies = saver._storage.assemblies
    original_registration = assembly_reader.read_registration
    original_read = assemblies._read_context_assembly_connection
    original_validate = plan_registry.validate_sealed_plan
    original_hash = plan_registry.persisted_runtime_seal_hash
    original_parse = ContextAssemblySnapshot.from_dict
    original_draft_hash = plan_registry.canonical_json_bytes_and_hash
    validations, hashes, parsed, drafts, reads, registrations = [], [], [], [], [], []

    def validate(plan, snapshot):
        original_validate(plan, snapshot)
        validations.append(snapshot.assembly_id)

    def seal_hash(snapshot_json, *args):
        result = original_hash(snapshot_json, *args)
        hashes.append(json.loads(snapshot_json)["assembly_id"])
        return result

    def parse(cls, value):
        snapshot = original_parse(value)
        parsed.append(snapshot)
        return snapshot

    def draft_hash(value):
        result = original_draft_hash(value)
        drafts.append(result[1])
        return result

    def read_registration(connection, *args, **kwargs):
        validated_rows = kwargs.get("validated_predecessors")
        before = (len(validations), len(hashes), len(parsed), len(drafts))
        initial_size = None if validated_rows is None else len(validated_rows)
        result = original_registration(connection, *args, **kwargs)
        delta = tuple(after - start for after, start in zip(
            (len(validations), len(hashes), len(parsed), len(drafts)), before, strict=True,
        ))
        registrations.append((validated_rows, initial_size, result, delta))
        return result

    def read(connection, *args, **kwargs):
        statements = []
        connection.set_trace_callback(statements.append)
        try:
            result = original_read(connection, *args, **kwargs)
        finally:
            connection.set_trace_callback(None)
        # 预检调用方拿到的可编辑 JSON 不得污染随后写事务中的原请求。
        if not reads:
            result[0].request_hash_preimage.clear()
        reads.append((connection, result[0], statements))
        return result

    monkeypatch.setattr(plan_registry, "validate_sealed_plan", validate)
    monkeypatch.setattr(plan_registry, "persisted_runtime_seal_hash", seal_hash)
    monkeypatch.setattr(plan_registry, "canonical_json_bytes_and_hash", draft_hash)
    monkeypatch.setattr(ContextAssemblySnapshot, "from_dict", classmethod(parse))
    monkeypatch.setattr(assembly_reader, "read_registration", read_registration)
    monkeypatch.setattr(assemblies, "_read_context_assembly_connection", read)
    second = prepare("pure-validation-second", exact_replay=True)
    assert [entry[1] for entry in registrations] == [0, 1]
    assert [entry[3] for entry in registrations] == [(1, 1, 1, 1), (0, 0, 0, 0)]
    assert registrations[0][0] is registrations[1][0]
    assert registrations[0][2] is registrations[1][2]
    assert reads[0][0] is not reads[1][0]
    assert reads[0][1] is reads[1][1]
    assert reads[1][1].request_hash_preimage == first["snapshot"].request_hash_preimage
    assert [snapshot.assembly_id for _, snapshot, _ in reads] == [first["assembly_id"]] * 2
    for _connection, _snapshot, statements in reads:
        assert any("FROM context_assemblies WHERE assembly_id =" in sql for sql in statements)
        for table in (
            "context_plans",
            "context_assembly_contributions", "context_assembly_selections",
        ):
            assert any(f"FROM {table} WHERE" in sql for sql in statements), table

    # 下一次 Graph prepare 仍须重新完整校验；独立摘要不成为前驱另由派生请求测试证明。
    prepare("pure-validation-third", exact_replay=True)
    assert [entry[1] for entry in registrations] == [0, 1, 0, 1]
    assert [entry[2].assembly_id for entry in registrations[2:]] == [second["assembly_id"]] * 2
    assert [entry[3] for entry in registrations[2:]] == [(1, 1, 1, 1), (0, 0, 0, 0)]
    assert registrations[2][0] is registrations[3][0]
    assert registrations[0][0] is not registrations[2][0]
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        restored = cold.get_context_assembly(session, thread, assembly_id=second["assembly_id"])
        again = cold.get_context_assembly(session, thread, assembly_id=second["assembly_id"])
    assert again is not restored
    assert [entry[0] for entry in registrations[-2:]] == [None, None]
    assert [entry[3] for entry in registrations[-2:]] == [(1, 1, 1, 1), (1, 1, 1, 1)]


@pytest.mark.parametrize("production_context", [False], indirect=True, ids=["no-sources"])
@pytest.mark.parametrize("changed_field", ["seal_hash", "seal_input_hash", "detail_ref", "snapshot_json"])
def test_prepare_revalidates_predecessor_changed_after_assembly_insert(
    production_context, monkeypatch, changed_field,
):
    saver, session, thread, connection, manager, prepare = production_context
    first = prepare("predecessor-before-trigger", exact_replay=True)
    assembly_id, plan_id = first["assembly_id"], first["plan"].plan_id
    old_plan = connection.execute("SELECT * FROM context_plans WHERE plan_id=?", (plan_id,)).fetchone()
    old_assembly = connection.execute(
        "SELECT * FROM context_assemblies WHERE assembly_id=?", (assembly_id,),
    ).fetchone()
    old_commits = connection.execute("SELECT * FROM storage_commits").fetchall()
    original_jsonl = saver._storage.storage.jsonl_path(session).read_bytes()
    pending = manager.prepare_pending()
    changed_value = sha256_jcs({"changed": changed_field})
    table, identity, identity_value = "context_plans", "plan_id", plan_id
    if changed_field == "detail_ref":
        table, identity, identity_value = "context_assemblies", "assembly_id", assembly_id
        changed_value = json.dumps(DetailRef(session, thread, assembly_id, "forged-detail").to_dict())
    elif changed_field == "snapshot_json":
        table, identity, identity_value = "context_assemblies", "assembly_id", assembly_id
        changed_value = b" " + connection.execute(
            "SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (assembly_id,),
        ).fetchone()[0]
    changed_sql = f"X'{changed_value.hex()}'" if isinstance(changed_value, bytes) else "'" + changed_value.replace("'", "''") + "'"
    connection.execute(
        "CREATE TRIGGER change_predecessor_after_insert AFTER INSERT ON context_assemblies "
        f"BEGIN UPDATE {table} SET {changed_field}={changed_sql} "
        f"WHERE {identity}='{identity_value}'; END"
    )
    connection.commit()
    original_registration = assembly_reader.read_registration
    original_validate = plan_registry.validate_sealed_plan
    original_hash = plan_registry.persisted_runtime_seal_hash
    stages, validations, hashes = [], [], []

    def read_registration(connection, *args, **kwargs):
        validated_rows = kwargs.get("validated_predecessors")
        assert args == (session, thread, plan_id)
        assert validated_rows is not None
        observed = connection.execute(
            f"SELECT {changed_field} FROM {table} WHERE {identity}=?", (identity_value,),
        ).fetchone()[0]
        assembly_count = connection.execute("SELECT count(*) FROM context_assemblies").fetchone()[0]
        stages.append((connection.in_transaction, validated_rows, len(validated_rows), observed, assembly_count))
        return original_registration(connection, *args, **kwargs)

    def validate(plan, snapshot):
        validations.append(snapshot.assembly_id)
        return original_validate(plan, snapshot)

    def seal_hash(snapshot_json, detail_ref, input_hash):
        hashes.append((json.loads(snapshot_json)["assembly_id"], detail_ref, input_hash))
        return original_hash(snapshot_json, detail_ref, input_hash)

    monkeypatch.setattr(assembly_reader, "read_registration", read_registration)
    monkeypatch.setattr(plan_registry, "validate_sealed_plan", validate)
    monkeypatch.setattr(plan_registry, "persisted_runtime_seal_hash", seal_hash)
    expected_error = "source-mismatch: assembly content manifest 格式不受支持" if changed_field == "snapshot_json" else "source-mismatch: sealed plan preimage 与 assembly 不一致"
    with pytest.raises(ValueError, match=expected_error):
        prepare("predecessor-after-trigger", exact_replay=True)
    assert len(stages) == 2
    assert stages[0][1] is stages[1][1]
    assert [stage[2] for stage in stages] == [0, 1]
    assert stages[0][3] != changed_value and stages[1][3] == changed_value
    assert [stage[4] for stage in stages] == [1, 2]
    assert stages[1][0]
    # 非canonical引用manifest在解码准入即失败，不能继续验证或缓存伪造行。
    expected_validations = [assembly_id] if changed_field == "snapshot_json" else [assembly_id, assembly_id]
    assert validations == expected_validations
    assert [entry[0] for entry in hashes] == expected_validations
    assert len(stages[1][1]) == 1  # 失败的 fresh 行不得登记。
    assert connection.execute("SELECT * FROM context_plans WHERE plan_id=?", (plan_id,)).fetchone() == old_plan
    assert connection.execute("SELECT * FROM context_assemblies").fetchall() == [old_assembly]
    assert connection.execute("SELECT * FROM storage_commits").fetchall() == old_commits
    assert connection.execute("SELECT seal_idempotency_key, error_code FROM context_plan_seal_failures").fetchall() == [
        ("seal:predecessor-after-trigger", "source-mismatch"),
    ]
    assert connection.execute("SELECT plan_state FROM context_plans WHERE plan_id<>?", (plan_id,)).fetchall() == [("unsealed",)]
    for table in (
        "context_assembly_contributions", "context_assembly_selections",
        "resource_activation_assembly_bindings",
    ):
        assert connection.execute(f"SELECT DISTINCT assembly_id FROM {table} WHERE assembly_id<>?", (assembly_id,)).fetchall() == []
    assert manager.prepare_pending() == pending
    assert saver._storage.storage.jsonl_path(session).read_bytes() == original_jsonl


def test_ordinary_adoption_uses_index_without_replay_or_plan_digest(
    production_context, monkeypatch, frozen_provider_wire,
):
    saver, session, thread, connection, manager, prepare = production_context

    def reject_projection(*args, **kwargs):
        raise AssertionError("普通请求不得生成完整封存投影或请求摘要")

    monkeypatch.setattr(ContextRequestPlan, "plan_hash", reject_projection)
    monkeypatch.setattr(ContextAssemblySnapshot, "to_dict", reject_projection)
    monkeypatch.setattr(plan_sealing, "runtime_seal_projection", reject_projection)
    # 普通采用连待写入的内存记录也只需身份，不能直到写完才释放整个草稿。
    monkeypatch.setattr(preparation, "ContextPlanRegistration", reject_projection)
    first = prepare("ordinary-source")
    assert first["wire_request"]["messages"]
    assert first["dispatch_ref"].request_hash is None
    row = connection.execute(
        "SELECT snapshot_json,plan_hash,request_hash,draft_manifest,creation_manifest,draft_hash,creation_hash,"
        "seal_hash,seal_input_hash FROM context_assemblies JOIN context_plans USING(assembly_id) WHERE assembly_id=?",
        (first["assembly_id"],),
    ).fetchone()
    assert row[1:] == (None,) * 8
    manifest = read_snapshot_manifest(row[0])
    assert "_replay" not in manifest and not manifest["refs"]
    assert all(entry["ref"]["ref_type"] != "canonical_item" for entry in manifest["selection"])
    index = manifest["_adopted"]["seal_binding"]["prefix"]["state"]["frames"]
    assert index["format_version"] == 1
    assert {"start": 0, "count": 1} in index["entries"]
    manager.observe("instruction:R01", "基础规则第二版", revision="instructions:2")
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        restored = cold.get_context_assembly(session, thread, assembly_id=first["assembly_id"])
        assert restored.selection == first["snapshot"].selection
        assert restored.seal_binding == first["snapshot"].seal_binding
        wire = frozen_provider_wire("production-provider", "chat_completions")
        with pytest.raises(ValueError, match="context-request-unavailable"):
            cold.read_context_for_dispatch(
                first["dispatch_ref"], wire_profile=wire["wire_profile"], wire_params=wire["wire_params"],
            )
    with pytest.raises(ValueError, match="assembly-idempotency-conflict"):
        prepare("ordinary-source")
    assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (1,)


def test_cold_adoption_rejects_damaged_frame_index(production_context):
    saver, session, thread, connection, _manager, prepare = production_context
    assembly_id = prepare("damaged-index")["assembly_id"]
    query = "SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?"
    original, = connection.execute(query, (assembly_id,)).fetchone()
    for damage in (
        {"format_version": 2, "entries": []},
        {"format_version": 1, "entries": [{"start": False, "count": 1}]},
        {"format_version": 1, "entries": [{"start": -1, "count": 1}]},
        {"format_version": 1, "entries": [{"start": 0, "count": 2}]},
        {"format_version": 1, "entries": [{"start": 0, "count": 1}] * 2},
        {"format_version": 1, "entries": [["foreign"]]},
    ):
        manifest = read_snapshot_manifest(original)
        manifest["_adopted"]["seal_binding"]["prefix"]["state"]["frames"] = damage
        damaged = pack_snapshot_manifest(manifest)
        with connection:
            connection.execute("UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?", (damaged, assembly_id))
        with (
            RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold,
            pytest.raises(ValueError, match="source-mismatch: (普通采用帧|历史帧引用)"),
        ):
            cold.get_context_assembly(session, thread, assembly_id=assembly_id)
        assert connection.execute(query, (assembly_id,)).fetchone() == (damaged,)


def test_cold_assembly_recomputes_one_plan_hash_per_validation(
    production_context, monkeypatch,
):
    saver, session, thread, _connection, _manager, prepare = production_context
    result = prepare("cold-hash-recomputation", exact_replay=True)
    original_validate = ContextAssemblySnapshot.validate_hashes
    original_plan_hash = ContextRequestPlan.plan_hash
    plans, validated = [], []

    def recompute(plan):
        plans.append(plan)
        return original_plan_hash(plan)

    def validate(assembly):
        before = len(plans)
        original_validate(assembly)
        assert len(plans) - before == 1
        assert plans[before].assembly_id == assembly.assembly_id
        validated.append(assembly.assembly_id)

    monkeypatch.setattr(ContextRequestPlan, "plan_hash", recompute)
    monkeypatch.setattr(ContextAssemblySnapshot, "validate_hashes", validate)
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        first = cold.get_context_assembly(session, thread, assembly_id=result["assembly_id"])
        first_validations = len(validated)
        assert first_validations > 0
        second = cold.get_context_assembly(session, thread, assembly_id=result["assembly_id"])
        assert len(validated) > first_validations
        assert second is not first
        assert (second.plan_hash, second.request_hash) == (first.plan_hash, first.request_hash)
        assert cold.project_context_plan_to_provider(
            session, thread, second.as_sealed_plan(), target_format="chat_completions",
            include_runtime_notices=True, include_summaries=True,
        ) == (result["messages"], result["tools"], result["losses"])
    assert set(validated) == {result["assembly_id"]}


def test_new_prepare_reuses_seal_validation_and_cold_projection_revalidates(
    production_context, monkeypatch,
):
    saver, session, thread, _connection, manager, prepare = production_context
    validated, reads = [], []
    original_validate = ContextAssemblySnapshot.validate_hashes
    original_read = saver._storage.assemblies._read_context_assembly_connection
    original_registration = plan_sealing.read_registration
    original_ack = manager.acknowledge_sealed_pending
    registration_reads = []
    phase = "seal"

    def validate(snapshot):
        original_validate(snapshot)
        validated.append((phase, snapshot.assembly_id))

    def read(*args, **kwargs):
        reads.append(kwargs["assembly_id"])
        return original_read(*args, **kwargs)

    def read_registration(connection, *args):
        assert connection.in_transaction
        registration_reads.append(args)
        return original_registration(connection, *args)

    def acknowledge(*args, **kwargs):
        assert len(validated) == 1
        assert reads == []
        return original_ack(*args, **kwargs)

    monkeypatch.setattr(ContextAssemblySnapshot, "validate_hashes", validate)
    monkeypatch.setattr(saver._storage.assemblies, "_read_context_assembly_connection", read)
    monkeypatch.setattr(plan_sealing, "read_registration", read_registration)
    monkeypatch.setattr(manager, "acknowledge_sealed_pending", acknowledge)
    result = prepare("one-seal-admission", exact_replay=True)
    assert validated == [("seal", result["assembly_id"])]
    assert reads == []
    assert registration_reads == [(session, thread, result["plan"].plan_id)]
    phase = "cold-projection"
    assert saver.project_context_plan_for_dispatch(
        session, thread, result["plan"], target_format="chat_completions",
    ) == ContextProjectionResult(result["snapshot"], result["messages"], result["tools"], result["losses"], None, result["resource_refs"], result["plan"])
    assert validated == [
        ("seal", result["assembly_id"]),
        ("cold-projection", result["assembly_id"]),
    ]
    assert reads == [result["assembly_id"]]
    phase = "external-retry"
    reference = result["dispatch_ref"]
    assert saver.issue_context_dispatch_ref(
        result["snapshot"], attempt_key=reference.attempt_key, callback_model_call_id=reference.callback_model_call_id,
    ) == reference
    assert validated[-1] == ("external-retry", result["assembly_id"])


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_seal_projection_is_reused_and_independent_cold_projection_maps_after_close(
    production_context, frozen_provider_wire, monkeypatch, target_format,
):
    saver, session, thread, _connection, manager, prepare = production_context
    manager.observe("instruction:R01", "基础规则第一版", revision=sha256_jcs("基础规则第一版"))
    storage, assemblies = saver._storage.storage, saver._storage.assemblies
    original_open = storage.open_read_snapshot
    original_ack = manager.acknowledge_sealed_pending
    original_read_assembly = assemblies._read_context_assembly_connection
    original_seal = preparation.seal_registered_plan
    original_dispatch = saver.project_context_plan_for_dispatch
    snapshots, lifecycle = [], []
    phase = {"name": "prepare", "ack_done": False}
    observed = {"snapshots": [], "reads": set(), "counts": {}, "callbacks": 0}
    sealed = []
    prepare_callbacks = []

    def open_snapshot(*args, **kwargs):
        snapshot = original_open(*args, **kwargs)
        snapshots.append(snapshot)
        if phase["ack_done"]:
            assert phase["name"] == "cold"
            observed["snapshots"].append(snapshot)
        return snapshot

    def lifecycle_sink(event):
        assert all(snapshot.closed for snapshot in snapshots)
        lifecycle.append(event.kind)

    def acknowledge(*args, **kwargs):
        receipt = original_ack(*args, **kwargs)
        assert lifecycle == ["committed"]
        assert all(snapshot.closed for snapshot in snapshots)
        phase["ack_done"] = True
        return receipt

    def seal(*args, **kwargs):
        receipt = original_seal(*args, **kwargs)
        assert not phase["ack_done"]
        assert receipt.projection is not None
        sealed.append(receipt)
        return receipt

    def cold_projection(*args, **kwargs):
        assert phase["ack_done"]
        assert phase["name"] == "cold"
        return original_dispatch(*args, **kwargs)

    def read(original, label):
        def read_with_snapshot(*args, **kwargs):
            if phase["name"] == "cold":
                current = observed
                assert len(current["snapshots"]) == 1
                assert kwargs.get("snapshot") is current["snapshots"][0]
                assert not kwargs["snapshot"].closed
                current["reads"].add(label)
                current["counts"][label] = current["counts"].get(label, 0) + 1
                if label == "detail_body":
                    current["reads"].add(kwargs["record"].detail_kind)
            return original(*args, **kwargs)
        return read_with_snapshot

    def read_assembly(connection, *args, **kwargs):
        if phase["name"] == "cold":
            current = observed
            assert connection is current["snapshots"][0].connection
            assert connection.in_transaction
            current["reads"].add("assembly")
            current["counts"]["assembly"] = current["counts"].get("assembly", 0) + 1
        return original_read_assembly(connection, *args, **kwargs)

    def unlocked(original):
        def callback(*args, **kwargs):
            assert all(snapshot.closed for snapshot in snapshots)
            if phase["name"] == "cold":
                current = observed
                assert current["snapshots"][0].closed
                current["callbacks"] += 1
            elif phase["name"] == "prepare":
                assert not phase["ack_done"]
                prepare_callbacks.append(original)
            return original(*args, **kwargs)
        return callback

    monkeypatch.setattr(storage, "open_read_snapshot", open_snapshot)
    monkeypatch.setattr(manager, "_lifecycle_event_sink", lifecycle_sink)
    monkeypatch.setattr(manager, "acknowledge_sealed_pending", acknowledge)
    monkeypatch.setattr(assemblies, "_read_context_assembly_connection", read_assembly)
    for owner, name, label in (
        (saver._activation_store(), "find_assembly_binding", "activation"),
        (assemblies, "get_context_plan_detail", "detail_manifest"),
        (saver._detail_store, "read", "detail_body"),
        (storage, "read_ref_items", "items"),
    ):
        monkeypatch.setattr(owner, name, read(getattr(owner, name), label))
    monkeypatch.setattr(preparation, "seal_registered_plan", seal)
    monkeypatch.setattr(saver, "project_context_plan_for_dispatch", cold_projection)
    for owner, name in (
        (context_owner, "project_context_plan"),
        (native_request, "project_native_context"),
        (saver._storage.attachment_projection, "message_updates"),
        (saver._storage.attachment_projection, "project_attachment_payload"),
    ):
        monkeypatch.setattr(owner, name, unlocked(getattr(owner, name)))

    result = prepare("seal-receipt-final", exact_replay=True, target_format=target_format)
    assert observed["snapshots"] == []
    assert len(sealed) == 1
    assert sealed[0].snapshot == result["snapshot"]
    assert sealed[0].projection == ContextProjectionResult(
        result["snapshot"], result["messages"], result["tools"], result["losses"],
        result.get("native_projection"), result["resource_refs"], result["plan"],
    )
    assert len(prepare_callbacks) > 1
    phase["name"] = "cold"
    assert saver.project_context_plan_for_dispatch(
        session, thread, result["plan"], target_format=target_format,
    ) == sealed[0].projection
    assert len(observed["snapshots"]) == 1
    assert observed["snapshots"][0].closed
    assert observed["reads"] == {
        "assembly", "activation", "detail_manifest", "detail_body", "items",
        "resource_activation_lineage", "request_source",
    }
    assert {label: observed["counts"][label] for label in ("assembly", "activation", "items")} == {
        "assembly": 1, "activation": 1, "items": 1,
    }
    assert observed["callbacks"] > 1
    phase["name"] = "restore"
    native = result.get("native_projection")
    if target_format == "responses":
        snapshot = result["snapshot"]
        assert (native["session_id"], native["assembly_id"], native["plan_hash"]) == (
            session, snapshot.assembly_id, snapshot.plan_hash,
        )
        assert native["selection"] == [entry.to_dict() for entry in snapshot.selection]
    else:
        assert native is None
    wire = frozen_provider_wire("production-provider", target_format)
    assert normalize_wire_request(finalize_provider_wire(
        messages=result["messages"], tools=result["tools"],
        native_request=None if native is None else native["request"],
        profile=wire["wire_profile"], params=wire["wire_params"],
    )) == result["snapshot"].request_hash_preimage
    with RolloutCheckpointSaver(storage.sessions_dir) as cold:
        restored = cold.get_context_assembly(session, thread, assembly_id=result["assembly_id"])
        assert cold.project_context_plan_to_provider(
            session, thread, restored.as_sealed_plan(), target_format=target_format,
            include_runtime_notices=True, include_summaries=True,
        ) == (result["messages"], result["tools"], result["losses"])
        if native is not None:
            assert cold.project_context_plan_to_native(
                session, thread, restored.as_sealed_plan(),
            ) == native


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_cold_wire_read_uses_frozen_request_without_current_attachment_projection(
    production_context, monkeypatch, session_bundle_factory, target_format,
):
    saver, session, thread, _connection, _manager, prepare = production_context
    result = prepare("cold-frozen-wire", exact_replay=True, target_format=target_format)
    snapshot = result["snapshot"]
    foreign = create_prefixed_id("ses")
    session_bundle_factory(saver._storage.storage.sessions_dir, foreign)
    foreign_thread = saver._storage.storage.main_thread_id(foreign)
    saver.accept_turn(
        foreign, thread_id=foreign_thread, accepted_ingress_id="foreign-wire-ingress",
        acceptance_idempotency_key="foreign-wire-root", job_id="foreign-wire-job",
        admission_idempotency_key="foreign-wire-admission", payload="未授权历史的独立owner", payload_kind="text",
    )

    def reject_live_projection(*args, **kwargs):
        raise AssertionError("读取历史 wire 不得查询当前附件 alias")

    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        for name in ("message_updates", "project_attachment_payload"):
            monkeypatch.setattr(cold._storage.attachment_projection, name, reject_live_projection)
        wire = cold.read_sealed_context_wire(session, thread, snapshot.as_sealed_plan())
        assert wire == snapshot.request_hash_preimage
        message_field = "messages" if target_format == "chat_completions" else "input"
        messages = wire[message_field]
        assert isinstance(messages, list) and messages
        messages.clear()
        assert cold.read_sealed_context_wire(session, thread, snapshot.as_sealed_plan()) == snapshot.request_hash_preimage
        with pytest.raises(ValueError, match="历史 SessionThread 不属于目标本地冻结 snapshot"):
            cold.read_sealed_context_wire(foreign, foreign_thread, snapshot.as_sealed_plan())


@pytest.mark.parametrize("damage", ["assembly-manifest", "activation-binding"])
@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_independent_cold_projection_and_retry_reject_persisted_damage_after_ack(
    production_context, monkeypatch, damage, target_format,
):
    saver, session, thread, connection, manager, prepare = production_context
    original_ack = manager.acknowledge_sealed_pending
    acknowledged = []

    def acknowledge_then_damage(*args, **kwargs):
        receipt = original_ack(*args, **kwargs)
        acknowledged.append(receipt.assembly_id)
        if damage == "assembly-manifest":
            connection.execute(
                "UPDATE context_assemblies SET plan_hash='forged-after-ack' WHERE assembly_id=?",
                (receipt.assembly_id,),
            )
        else:
            connection.execute(
                "UPDATE resource_activation_snapshot_facts SET bindings_hash='forged-after-ack' "
                "WHERE facts_id=(SELECT facts_id FROM resource_activation_snapshots "
                "JOIN resource_activation_assembly_bindings USING(session_id,thread_id,activation_snapshot_id) "
                "WHERE assembly_id=?)",
                (receipt.assembly_id,),
            )
        connection.commit()
        return receipt

    monkeypatch.setattr(manager, "acknowledge_sealed_pending", acknowledge_then_damage)
    expected_error = "context assembly header" if damage == "assembly-manifest" else "resource-activation-hash-mismatch"
    result = prepare("damaged-after-ack", exact_replay=True, target_format=target_format)
    sealed_json = connection.execute(
        "SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?",
        (result["assembly_id"],),
    ).fetchone()
    with (
        RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold,
        pytest.raises((ValueError, RuntimeError), match=expected_error),
    ):
        cold.project_context_plan_for_dispatch(
            session, thread, result["plan"], target_format=target_format,
        )
    with (
        RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold,
        pytest.raises((ValueError, RuntimeError), match=expected_error),
    ):
        cold.read_sealed_context_wire(session, thread, result["plan"])
    with pytest.raises((ValueError, RuntimeError), match=expected_error):
        prepare("damaged-after-ack", exact_replay=True, target_format=target_format)
    assert len(acknowledged) == 1
    assert manager.prepare_pending() is None
    assert connection.execute(
        "SELECT latest_visible_committed_revision FROM context_source_control_states"
    ).fetchone() == ("instructions:1",)
    assert connection.execute("SELECT assembly_id FROM context_assemblies").fetchall() == [(acknowledged[0],)]
    assert [item["dispatch_ref"] for queue in saver._pending_sealed_dispatches.values() for item in queue] == [result["dispatch_ref"]]
    assert connection.execute(
        "SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?",
        (result["assembly_id"],),
    ).fetchone() == sealed_json


@pytest.mark.parametrize(("column", "damaged_value", "error_type", "reason"), [
    ("session_id", "ses_foreign_header", ValueError, "source-mismatch"),
    ("thread_id", "thr_foreign_header", ValueError, "source-mismatch"),
    ("plan_id", "plan:foreign-header", KeyError, "context plan 不存在"),
    ("plan_hash", "forged-plan-hash", RuntimeError, "context assembly header"),
    ("request_hash", "forged-request-hash", RuntimeError, "context assembly header"),
    ("turn_id", "turn:foreign-header", RuntimeError, "context assembly header"),
    ("execution_id", "execution:foreign-header", RuntimeError, "context assembly header"),
    ("history_view_revision", 10001, RuntimeError, "context assembly header"),
    ("source_overlay_epoch", 10001, RuntimeError, "context assembly header"),
    ("status", "not-sealed", RuntimeError, "context assembly manifest status"),
])
def test_restart_rejects_changed_assembly_header_identity(
    production_context, column, damaged_value, error_type, reason,
):
    saver, session, thread, connection, _manager, prepare = production_context
    result = prepare("changed-header:" + column, exact_replay=True)
    original_body = saver._storage.storage.jsonl_path(session).read_bytes()
    connection.execute(
        f"UPDATE context_assemblies SET {column}=? WHERE assembly_id=?",
        (damaged_value, result["assembly_id"]),
    )
    connection.commit()
    damaged = connection.execute("SELECT * FROM context_assemblies").fetchall()
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        with pytest.raises(error_type, match=reason):
            cold.get_context_assembly(session, thread, assembly_id=result["assembly_id"])
        with pytest.raises(error_type, match=reason):
            cold.project_context_plan_for_dispatch(
                session, thread, result["plan"], target_format="chat_completions",
            )
    assert connection.execute("SELECT * FROM context_assemblies").fetchall() == damaged
    assert saver._storage.storage.jsonl_path(session).read_bytes() == original_body


@pytest.mark.parametrize("damage", ["unexpected", "nested-value", "missing", "order"])
def test_cold_assembly_rejects_independently_damaged_tool_snapshot(production_context, damage):
    saver, session, thread, connection, _manager, prepare = production_context
    tools = ToolSetSnapshot(
        selection_revision=sha256_jcs("raw-tool-snapshot"),
        tools=() if damage == "unexpected" else tuple({
            "type": "function", "function": {
                "name": name,
                "parameters": {"type": "object", "additionalProperties": False},
            },
        } for name in ("read_file", "write_file")),
    )
    result = prepare("raw-tool-snapshot", exact_replay=True, supplier=lambda: tools)
    assembly_id = result["assembly_id"]
    original = connection.execute(
        "SELECT snapshot_json, plan_hash, request_hash FROM context_assemblies WHERE assembly_id=?",
        (assembly_id,),
    ).fetchone()
    raw = load_snapshot(connection, original[0])
    if damage == "unexpected":
        raw["tool_snapshot"].append({"name": "forged-only-snapshot"})
    elif damage == "nested-value":
        raw["tool_snapshot"][0]["function"]["parameters"]["additionalProperties"] = 0
    elif damage == "missing":
        raw["tool_snapshot"].pop()
    else:
        raw["tool_snapshot"].reverse()
    connection.execute("BEGIN IMMEDIATE")
    damaged_json = store_snapshot(connection, raw)
    connection.execute(
        "UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?",
        (damaged_json, assembly_id),
    )
    connection.commit()
    with (
        RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold,
        pytest.raises(ItemSchemaError, match="tool_snapshot.*ToolSet"),
    ):
        cold.get_context_assembly(session, thread, assembly_id=assembly_id)
    assert connection.execute(
        "SELECT snapshot_json, plan_hash, request_hash FROM context_assemblies WHERE assembly_id=?",
        (assembly_id,),
    ).fetchone() == (damaged_json, *original[1:])


@pytest.mark.parametrize("terminal_available", [False, True])
def test_summary_prepare_requires_closed_frozen_tool_group(
    production_context, frozen_summary_prepare, terminal_available,
):
    """冻结来源自身须闭合；派生请求不会补写父工具结果。"""
    saver, session, thread, connection, _manager, _prepare = production_context
    root = saver.read_canonical_items(session, thread)[0]
    assistant = AIMessage(
        content="", id="summary-tail-call", response_metadata={"model_call_id": "summary-tail-model"},
        tool_calls=[{"id": "summary-tail-tool", "name": "read_file", "args": {"path": "README.md"}}],
    )
    result = ToolMessage(content="真实末轮结果", id="summary-tail-result", tool_call_id="summary-tail-tool", name="read_file")
    execution_id, = connection.execute("SELECT execution_id FROM item_catalog WHERE item_id=?", (root.item_id,)).fetchone()
    admission = saver.execution_admission(session, thread_id=thread, execution_id=execution_id)
    with (
        session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
        execution_admission_scope(admission, langgraph_thread_id=thread),
    ):
        saver.ensure_request_items(session, thread, turn_id=root.turn_id, execution_id=execution_id,
                                   messages=(assistant, result) if terminal_available else (assistant,))
    items = saver.read_canonical_items(session, thread)
    if not terminal_available:
        with pytest.raises(ValueError, match="未闭合 tool calls"):
            frozen_summary_prepare(saver, session, thread, key="open-group", items=items)
        assert connection.execute("SELECT assembly_id FROM context_assemblies").fetchall() == []
    else:
        prepared = frozen_summary_prepare(saver, session, thread, key="closed-group", items=items)
        snapshot = prepared["snapshot"]
        assert snapshot.selection_policy == "derived_request"
        backing = [entry for entry in snapshot.selection if entry.ref.ref_type == "canonical_item"]
        assert {entry.ref.ref_id for entry in backing} == {item.item_id for item in items}
        assert all(entry.included for entry in backing)
        assert [message.tool_call_id for message in prepared["messages"] if isinstance(message, ToolMessage)] == ["summary-tail-tool"]
        with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
            assert cold.get_context_assembly(session, thread, assembly_id=snapshot.assembly_id) == snapshot
    assert saver.read_canonical_items(session, thread) == items


@pytest.mark.parametrize("with_predecessor", [False, True])
def test_summary_prepare_keeps_canonical_sources_without_applying_pending(
    production_context, frozen_summary_prepare, with_predecessor,
):
    saver, session, thread, connection, manager, prepare = production_context
    previous = prepare("summary-base") if with_predecessor else None
    manager.observe("instruction:R01", "尚未确认的摘要指引", revision="instructions:2")
    pending = manager.prepare_pending()
    items = saver.read_canonical_items(session, thread)
    result = frozen_summary_prepare(saver, session, thread, key="summary-candidate", items=items)
    snapshot = saver.get_context_assembly(session, thread, assembly_id=result["assembly_id"])
    assert snapshot.selection_policy == "derived_request"
    assert snapshot.turn_id is None
    assert snapshot.seal_binding.previous_assembly_id is None
    assert snapshot.seal_binding.source_revisions == ()
    assert snapshot.seal_binding.prefix.consumed_transition is None
    backing = [entry for entry in snapshot.selection if entry.ref.ref_type == "canonical_item"]
    assert {entry.ref.ref_id for entry in backing} == {item.item_id for item in items}
    assert all(entry.included for entry in backing)
    messages = tuple(project_summary_source(group) for group in summary_source_groups(items).values())
    instruction = "Summarize the provided conversation. Return only a factual plain-text summary. Do not call tools."
    instruction_indexes = [
        index for index, message in enumerate(result["messages"])
        if isinstance(message, HumanMessage) and message.content == instruction
    ]
    assert len(instruction_indexes) == 1
    instruction_index, = instruction_indexes
    assert instruction_index == len(result["messages"]) - 1
    expected_sources = [(message.type, message.content) for message in messages]
    actual_sources = [
        (message.type, message.content)
        for message in result["messages"][:instruction_index]
    ]
    assert actual_sources == expected_sources
    assert result["messages"][instruction_index].type == "human"
    assert manager.prepare_pending() == pending
    assert connection.execute(
        "SELECT latest_visible_committed_revision FROM context_source_control_states"
    ).fetchone() == ("instructions:1" if with_predecessor else None,)
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        restored = cold.get_context_assembly(session, thread, assembly_id=result["assembly_id"])
        assert restored.to_dict() == snapshot.to_dict()
        projected, tools, losses = cold.project_context_plan_to_provider(
            session, thread, restored.as_sealed_plan(), target_format="chat_completions",
            include_runtime_notices=True, include_summaries=True,
        )
        assert (projected, tools, losses) == (result["messages"], result["tools"], ())
    with saver._context_reader.open_snapshot(session, thread, "") as read_snapshot:
        latest = saver._storage.assemblies.latest_context_assembly(read_snapshot)
    assert (None if latest is None else latest.assembly_id) == (
        None if previous is None else previous["assembly_id"]
    )


def test_summary_prepare_does_not_read_unrelated_parent_detail(frozen_provider_wire, production_context, frozen_summary_prepare):
    saver, session, thread, _connection, manager, prepare = production_context
    previous = prepare("summary-damaged-base", exact_replay=True)
    snapshot = saver.get_context_assembly(session, thread, assembly_id=previous["assembly_id"])
    source = next(entry for entry in snapshot.selection if entry.included and entry.ref.ref_type == "request_only")
    path = DetailPayload.for_owner(saver._detail_store, source.detail_ref)
    assert path is not None
    path.replace(b"{}")
    pending = manager.prepare_pending()
    items = saver.read_canonical_items(session, thread)
    result = frozen_summary_prepare(saver, session, thread, key="summary-damaged-candidate", items=items, exact_replay=True)
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        assert cold.read_context_for_dispatch(
            result["dispatch_ref"],
            wire_profile=frozen_provider_wire("summary-provider", "chat_completions")["wire_profile"],
            wire_params=frozen_provider_wire("summary-provider", "chat_completions")["wire_params"],
        )["snapshot"] == result["snapshot"]
        with pytest.raises(DetailUnavailableError, match="typed v3"):
            cold.read_context_for_dispatch(
                previous["dispatch_ref"],
                wire_profile=frozen_provider_wire("production-provider", "chat_completions")["wire_profile"],
                wire_params=frozen_provider_wire("production-provider", "chat_completions")["wire_params"],
            )
    assert manager.prepare_pending() == pending


@pytest.mark.parametrize(
    "change,error,match",
    [
        ("UPDATE context_plans SET revision=revision+1 WHERE plan_id=NEW.plan_id;", RuntimeError, "CAS"),
        ("UPDATE context_plans SET draft_hash='forged' WHERE plan_id=NEW.plan_id;", ValueError, "draft manifest hash"),
        (f"UPDATE context_plans SET draft_manifest=X'{compress(b'{}').hex()}' WHERE plan_id=NEW.plan_id;", ValueError, "draft manifest hash"),
    ],
    ids=["revision-cas", "draft-hash-cas", "draft-text-cas"],
)
def test_prepare_rejects_registry_changes_after_preflight(
    production_context, change, error, match,
):
    saver, session, _thread, connection, manager, prepare = production_context
    pending = manager.prepare_pending()
    original_jsonl = saver._storage.storage.jsonl_path(session).read_bytes()
    connection.execute(
        "CREATE TRIGGER change_after_preflight AFTER INSERT ON context_assemblies "
        f"BEGIN {change} END"
    )
    connection.commit()
    with pytest.raises(error, match=match):
        prepare("changed-after-preflight", exact_replay=True)
    assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (0,)
    assert connection.execute("SELECT plan_state, revision FROM context_plans").fetchall() == [("unsealed", 0)]
    assert connection.execute(
        "SELECT latest_visible_committed_revision FROM context_source_control_states"
    ).fetchone() == (None,)
    assert manager.prepare_pending() == pending
    assert saver._storage.storage.jsonl_path(session).read_bytes() == original_jsonl


def test_initial_and_delta_use_one_seal_and_exact_prefix(production_context):
    saver, session, thread, connection, manager, prepare = production_context
    first = prepare("first")
    assert [type(message) for message in first["messages"]] == [SystemMessage, HumanMessage]
    assert parse_root_section(first["messages"][0].content, tag="context_sources")["sources"][0]["body"] == "基础规则第一版"
    assert first["tools"] == []
    first_snapshot = saver._storage.assemblies.get_context_assembly(
        session, thread, assembly_id=first["assembly_id"],
    )
    assert len(first_snapshot.tool_set_refs) == 1
    assert connection.execute(
        "SELECT latest_visible_committed_revision FROM context_source_control_states"
    ).fetchone() == ("instructions:1",)
    manager.observe("instruction:R01", "基础规则第二版", revision="instructions:2")
    second = prepare("second")
    second_snapshot = saver._storage.assemblies.get_context_assembly(
        session, thread, assembly_id=second["assembly_id"],
    )
    assert second_snapshot.seal_binding.root == first_snapshot.seal_binding.root
    assert second_snapshot.seal_binding.prefix.state.frames[:2] == first_snapshot.seal_binding.prefix.state.frames
    assert parse_root_section(second["messages"][0].content, tag="context_sources")["sources"][0]["body"] == "基础规则第一版"
    assert isinstance(second["messages"][-1], HumanMessage)
    assert "基础规则第二版" in second["messages"][-1].content
    assert manager.prepare_pending() is None
    assert connection.execute(
        "SELECT count(*) FROM storage_commits WHERE commit_kind='assembly_sealed'"
    ).fetchone() == (2,)


@pytest.mark.parametrize("target_format,retry", [("chat_completions", False), ("responses", True)])
def test_budget_reuses_reported_input_and_counts_only_new_wire(production_context, target_format, retry):
    saver, session, thread, connection, _manager, prepare = production_context
    snapshot = prepare("usage-base", exact_replay=True, target_format=target_format)["snapshot"]
    call_id = snapshot.model_call_id
    saver.register_model_call(session, thread_id=thread, execution_id=snapshot.execution_id,
        model_call_id=call_id, attempt=1, provider="production-provider",
        assembly_id=snapshot.assembly_id, dispatch_state="dispatched")
    if retry:
        saver.update_model_call_outcome(session, thread_id=thread, model_call_id=call_id,
            outcome="failed", dispatch_state="failed")
        call_id = create_uuid_hex()
        saver.register_model_call(session, thread_id=thread, execution_id=snapshot.execution_id,
            model_call_id=call_id, attempt=2, provider="production-provider", assembly_id=snapshot.assembly_id,
            previous_model_call_id=snapshot.model_call_id, dispatch_state="dispatched")
    admission = saver.execution_admission(session, thread_id=thread, execution_id=snapshot.execution_id)
    reply = AIMessage(content="中文补充" * 250, id="usage-reply",
        response_metadata={"model_call_id": call_id},
        usage_metadata={"input_tokens": 70000, "output_tokens": 19000, "total_tokens": 89000})
    with (session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
          execution_admission_scope(admission, langgraph_thread_id=thread)):
        items = saver._storage.storage._codec().items_for_message(
            reply, item_sequence=1, message_id=reply.id, turn_id=admission.turn_id,
            execution_id=admission.execution_id, timestamp=utc_now_text(), model_call_id=call_id,
        )
        saver.append_items(session, items, thread_id=thread)
    saver.update_model_call_outcome(session, thread_id=thread, model_call_id=call_id,
        outcome="completed", dispatch_state="completed")

    request = prepare("usage-tail", target_format=target_format, freeze_only=True).request
    capacity = ModelCapacity(max_input_tokens=78000)
    budget = request.budget(capacity)
    assert 70750 <= budget.estimate.input_tokens <= 70850
    assert budget.estimate.known_tokens > estimate_wire_input(request.wire_request).known_tokens
    assert budget.decision(CompactionPolicy(), auto_summarize=True) == "compact"

    # 直接走正式准备入口，关闭自动压缩的调用也不能在封存时丢掉同一前缀的实测量。
    with pytest.raises(ContextCapacityError) as rejected:
        prepare("usage-limit", target_format=target_format, model_capacity=ModelCapacity(max_input_tokens=70000))
    assert rejected.value.budget.estimate == budget.estimate
    assert connection.execute("SELECT assembly_id FROM context_assemblies").fetchall() == [(snapshot.assembly_id,)]

    tools = ToolSetSnapshot(selection_revision=sha256_jcs("usage-new-tools"), tools=({
        "name": "inspect", "description": "检查", "parameters": {"type": "object"},
    },))
    replaced = prepare("usage-rebuilt", target_format=target_format, freeze_only=True, supplier=lambda: tools).request
    assert replaced.budget(capacity).estimate == estimate_wire_input(replaced.wire_request)


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_source_returning_to_root_revision_preserves_distinct_frozen_selections(
    production_context, target_format,
):
    saver, session, thread, connection, manager, prepare = production_context
    first = prepare("root-return-initial", target_format=target_format)
    manager.observe("instruction:R01", "基础规则第二版", revision="instructions:2")
    second = prepare("root-return-update", target_format=target_format)
    manager.observe("instruction:R01", "基础规则第一版", revision="instructions:1")
    third = prepare("root-return-original", target_format=target_format)
    initial = first["snapshot"]
    snapshot = third["snapshot"]
    assert snapshot.seal_binding.root == initial.seal_binding.root
    prior_frames = second["snapshot"].seal_binding.prefix.state.frames
    assert snapshot.seal_binding.prefix.state.frames[:len(prior_frames)] == prior_frames
    assert "基础规则第一版" in third["messages"][-1].content
    sources = [
        source for source in snapshot.contributions
        if source.source_binding is not None and source.source_binding.source_ref == "instruction:R01"
    ]
    assert [(source.contribution_kind, source.source_revision) for source in sources] == [
        ("prompt", "instructions:1"), ("notice", "instructions:2"),
        ("notice", "instructions:1"),
    ]
    ordinals = [connection.execute(
        "SELECT source_ordinal FROM context_contributions WHERE contribution_id=?",
        (source.contribution_id,),
    ).fetchone()[0] for source in sources]
    assert len(set(ordinals)) == 3
    assert ordinals[0] == snapshot.seal_binding.root.sources[0].source_ordinal
    assert connection.execute(
        "SELECT ref_id,source_cut_position_kind,source_cut_item_id "
        "FROM context_assembly_selections WHERE assembly_id=? "
        "AND ref_type='request_only' AND included=1 ORDER BY plan_ordinal",
        (snapshot.assembly_id,),
    ).fetchall() == [
        (source.contribution_id, "after_canonical", initial.refs[-1].ref_id)
        for source in sources
    ]
    assert manager.prepare_pending() is None
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        restored = cold.get_context_assembly(session, thread, assembly_id=snapshot.assembly_id)
        assert restored == snapshot
        assert cold.project_context_plan_for_dispatch(
            session, thread, restored.as_sealed_plan(), target_format=target_format,
        ) == ContextProjectionResult(
            snapshot, third["messages"], third["tools"], third["losses"],
            third.get("native_projection"), third["resource_refs"], third["plan"],
        )


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
async def test_prepare_source_cut_uses_owner_view_with_same_id_sibling(
    production_context, production_sibling, target_format,
):
    saver, session, thread, connection, manager, prepare = production_context
    owner_item, sibling_thread, sibling_item = production_sibling
    assert owner_item.item_id == sibling_item.item_id and sibling_thread != thread
    assert owner_item.payload != sibling_item.payload
    first = prepare("owner-source-cut-first", target_format=target_format)
    manager.observe("instruction:R01", "基础规则第二版", revision="instructions:2")
    second = prepare("owner-source-cut-delta", target_format=target_format)
    for result, source_count in ((first, 1), (second, 2)):
        snapshot = result["snapshot"]
        assert tuple(selection_ref_identity(ref) for ref in snapshot.refs if ref.ref_type == "canonical_item") == (
            ("canonical_item", owner_item.item_id, thread),
        )
        assert parse_root_section(result["messages"][0].content, tag="context_sources")["sources"][0]["body"] == "基础规则第一版"
        assert result["messages"][1].content == owner_item.payload
        assert connection.execute(
            "SELECT visible,source_kind FROM context_view_items WHERE view_id=? AND item_id=?",
            (snapshot.active_view_id, owner_item.item_id),
        ).fetchone() == (1, "canonical")
        assert connection.execute(
            "SELECT ref_thread_id,source_cut_position_kind,source_cut_item_id FROM context_assembly_selections "
            "WHERE assembly_id=? AND ref_type='request_only' AND included=1 ORDER BY plan_ordinal",
            (snapshot.assembly_id,),
        ).fetchall() == [(thread, "after_canonical", owner_item.item_id)] * source_count
    assert second["snapshot"].seal_binding.prefix.state.frames[:len(first["snapshot"].seal_binding.prefix.state.frames)] == first["snapshot"].seal_binding.prefix.state.frames
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        restored = cold.get_context_assembly(session, thread, assembly_id=second["assembly_id"])
        assert cold.project_context_plan_for_dispatch(
            session, thread, restored.as_sealed_plan(), target_format=target_format,
        ) == ContextProjectionResult(second["snapshot"], second["messages"], second["tools"], second["losses"], second.get("native_projection"), second["resource_refs"], second["plan"])


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_prefix_preserves_same_id_canonical_and_request_only_on_inheritance_and_cold_read(
    production_context, target_format,
):
    saver, session, thread, connection, _manager, prepare = production_context
    item = next(item for item in saver._storage.storage.read_items(session, thread)
                if item.semantic_kind == "user_input")
    overlay_body = "同名 request-only 的独立正文"
    saver.register_source_overlay(
        SimpleNamespace(
            overlay_id="same-id-overlay", session_id=session, thread_id=thread,
            checkpoint_ns="", source_kind="workspace_policy", source_revision="same-id:1",
            source_overlay_epoch=1, base_ref=item.item_id, delta_ref=None,
            status="active", idempotency_key="same-id-overlay-create",
        ),
        session_id=session, thread_id=thread, base_content=overlay_body,
    )
    expected_keys = (
        ("canonical_item", item.item_id, thread),
        ("request_only", item.item_id, thread),
    )
    first = prepare("same-id-first", target_format=target_format)
    second = prepare("same-id-inherited", target_format=target_format)
    for attempt, result in enumerate((first, second), 1):
        snapshot = result["snapshot"]
        has_notices = saver.register_model_call(session, thread_id=thread, execution_id=snapshot.execution_id,
            model_call_id=snapshot.model_call_id, attempt=attempt, provider="same-id-provider",
            assembly_id=snapshot.assembly_id, dispatch_state="dispatched")
        assert has_notices is (attempt == 1)
    markers = context_notice_metadata(connection, second["snapshot"].active_view_id,
        turn_ids=[second["snapshot"].turn_id], execution_ids=[])
    overlay_markers = [row for row in markers if row.kind == "overlay:workspace_policy"]
    assert len(overlay_markers) == 1
    assert overlay_markers[0].model_call_id == first["snapshot"].model_call_id
    assert overlay_markers[0].item_id is None
    assert saver.read_context_contribution(session, thread, historical_owner=(session, thread),
        assembly_id=overlay_markers[0].assembly_id, contribution_id=overlay_markers[0].contribution_id) == overlay_body
    for result in (first, second):
        selection = tuple(entry for entry in result["snapshot"].selection if entry.ref.ref_id == item.item_id)
        assert tuple(selection_ref_identity(entry.ref) for entry in selection) == expected_keys
        assert all(entry.included for entry in selection)
        assert parse_root_section(result["messages"][0].content, tag="context_sources")["sources"][0]["body"] == "基础规则第一版"
        assert result["messages"][1].content == item.payload
        assert parse_root_section(result["messages"][2].content, tag="context_sources")["sources"][0]["body"] == overlay_body
    assert second["snapshot"].seal_binding.prefix.state.frames == first["snapshot"].seal_binding.prefix.state.frames
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        restored = cold.get_context_assembly(session, thread, assembly_id=second["assembly_id"])
        assert tuple(selection_ref_identity(ref) for ref in restored.refs if ref.ref_id == item.item_id) == expected_keys
        assert cold.project_context_plan_for_dispatch(
            session, thread, restored.as_sealed_plan(), target_format=target_format,
        ) == ContextProjectionResult(second["snapshot"], second["messages"], second["tools"], second["losses"], second.get("native_projection"), second["resource_refs"], second["plan"])


def test_failed_seal_never_acknowledges_source(production_context):
    _saver, _session, _thread, connection, manager, prepare = production_context
    batch = manager.prepare_pending()
    connection.execute(
        "CREATE TRIGGER refuse_assembly BEFORE INSERT ON context_assemblies "
        "BEGIN SELECT RAISE(ABORT, 'injected assembly failure'); END"
    )
    connection.commit()
    with pytest.raises(sqlite3.IntegrityError, match="injected assembly failure"):
        prepare("failure")
    assert manager.prepare_pending() == batch
    assert connection.execute(
        "SELECT latest_visible_committed_revision FROM context_source_control_states"
    ).fetchone() == (None,)
    assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (0,)


def test_sealed_retry_does_not_read_live_desired(production_context, monkeypatch):
    saver, session, thread, _connection, manager, prepare = production_context
    first = prepare("retry", exact_replay=True)
    manager.observe("instruction:R01", "尚未发送的新 desired", revision="instructions:2")
    pending = manager.prepare_pending()
    read_sources = manager.prepare_sources

    def refuse_desired():
        raise AssertionError("sealed retry 不得重新读取 desired")

    monkeypatch.setattr(manager, "prepare_sources", refuse_desired)
    retry = prepare("retry", exact_replay=True, supplier=refuse_desired)
    assert retry["assembly_id"] == first["assembly_id"]
    assert retry["messages"] == first["messages"]
    assert pending is not None
    assert read_sources().deltas == pending.deltas
    restored = saver._storage.assemblies.get_context_assembly(session, thread, assembly_id=retry["assembly_id"])
    assert restored.seal_binding.source_revisions[0].revision == "instructions:1"


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_late_desired_after_seal_is_preserved_and_next_call_applies_exact_base(
    production_context, monkeypatch, target_format,
):
    _saver, _session, _thread, connection, manager, prepare = production_context
    original_seal = preparation.seal_registered_plan

    def seal_then_observe(*args, **kwargs):
        snapshot = original_seal(*args, **kwargs)
        manager.observe("instruction:R01", "封存后到达的第二版", revision="instructions:2")
        return snapshot

    monkeypatch.setattr(preparation, "seal_registered_plan", seal_then_observe)
    first = prepare("late-first", target_format=target_format, exact_replay=True)
    assert parse_root_section(first["messages"][0].content, tag="context_sources")["sources"][0]["body"] == "基础规则第一版"
    pending = manager.prepare_pending()
    assert pending.deltas[0].previous_revision == "instructions:1"
    assert pending.deltas[0].revision == "instructions:2"
    assert connection.execute(
        "SELECT latest_visible_committed_revision, latest_revision FROM context_source_control_states"
    ).fetchone() == ("instructions:1", "instructions:2")
    monkeypatch.setattr(preparation, "seal_registered_plan", original_seal)
    second = prepare("late-second", target_format=target_format)
    assert second["messages"][0].content == first["messages"][0].content
    assert "封存后到达的第二版" in second["messages"][-1].content
    assert manager.prepare_pending() is None


def test_same_body_new_revision_updates_observation_without_an_application(production_context):
    _saver, _session, _thread, connection, manager, prepare = production_context
    first = prepare("same-body-first")
    manager.observe("instruction:R01", "基础规则第一版", revision="instructions:2")
    assert manager.prepare_pending() is None
    second = prepare("same-body-second")
    assert second["messages"] == first["messages"]
    assert second["snapshot"].seal_binding.source_revisions == ()
    assert connection.execute(
        "SELECT latest_visible_committed_revision, latest_revision FROM context_source_control_states"
    ).fetchone() == ("instructions:1", "instructions:2")
