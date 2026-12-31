"""真实 Saver、Turn 生命周期与 SQLite/JSONL 的跨模块恢复合同。"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langgraph.checkpoint.base import empty_checkpoint

from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.job_event_bus import EventType
from app.core.path_utils import get_session_path_resolver
from app.core.session_control_thread_catalog import activity
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.context_compaction import estimate_utf8_text_tokens
from app.domain.itemized.derived_execution import ComposerPredictionHistoryPolicy
from app.domain.itemized.enums import (
    CanonicalItemStatus,
    PayloadKind,
    SemanticKind,
    TurnScope,
)
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    contribution_content_hash,
    payload_content_length,
    sha256_jcs,
)
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ItemSourceManifest,
)
from app.domain.itemized.identity.refs import selection_ref_identity
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.plans.contributions import ContextContribution
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.message_stream_store import (
    MessageStreamError,
    MessageStreamStore,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.mapping.itemized.canonical_langchain import project_canonical_items
from app.services.mapping.itemized.history_turns.item_content import item_contents
from app.services.orchestration.execution.failures import handle_execution_failure
from app.services.orchestration.execution.model_call import ExecutionModelCallAdapter
from app.services.orchestration.execution.stream_bindings import CanonicalItemSink
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from tests.harness.python.run_context import TestRunContext
from tests.support.rollout.context_registry import mutate_seal_projection
from tests.support.rollout.view_mutations import (
    insert_unreadable_layout_items,
    mutate_view_members,
)
from tests.support.workspaces import prepare_test_workspace

SESSION_ID = "ses_019c205391bb7a4b81b6728df70f63e6"
EMPTY_TOOL_SET = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())


@pytest.fixture
def directory_writes(monkeypatch):
    register = Mock(wraps=activity.register_activity)
    monkeypatch.setattr(activity, "register_activity", register)
    return register


@pytest.fixture
def execution_scope():
    """dispatch 用例显式注入真实准入上下文；不封存、不补造业务结果。"""
    @contextmanager
    def activate(saver: RolloutCheckpointSaver, accepted: dict[str, object]):
        thread = saver._storage.storage.main_thread_id(SESSION_ID)
        admission = saver.execution_admission(
            SESSION_ID, thread_id=thread,
            execution_id=str(accepted["initial_execution_id"]),
        )
        with (
            session_thread_owner_scope(
                MutationIntentOwner(SESSION_ID, thread), langgraph_thread_id=thread,
            ),
            execution_admission_scope(admission, langgraph_thread_id=thread),
        ):
            yield thread, ContextSourceManager(
                owner=ContextSourceOwnerKey(SESSION_ID, thread), control_state_port=saver,
            )

    return activate


def _accept(
    saver: RolloutCheckpointSaver, session_id: str,
    *, initial_execution_id: str = "execution-user-1",
) -> dict[str, object]:
    return saver.accept_turn(
        session_id,
        thread_id=saver._storage.storage.main_thread_id(session_id),
        accepted_ingress_id="ingress-user-1",
        acceptance_idempotency_key="acceptance-user-1",
        job_id="job-user-1",
        admission_idempotency_key="admission-user-1",
        payload="请检查当前状态",
        payload_kind=PayloadKind.TEXT,
        turn_id="turn-user-1",
        root_item_id="item-user-1",
        initial_execution_id=initial_execution_id,
    )


def _register_provider_model_call(
    saver,
    accepted,
    execution_scope,
    frozen_provider_activation,
    frozen_provider_wire,
    *,
    key: str,
    attempt: int = 1,
) -> str:
    """经真实 provider prepare 与 ModelCall 登记把已接受 Turn 推进 active。"""
    execution_id = str(accepted["initial_execution_id"])
    with execution_scope(saver, accepted) as (thread, manager):
        activation = frozen_provider_activation(
            saver,
            plan_creation_idempotency_key=f"{key}:create",
        )
        prepared = saver.prepare_context_for_provider(
            SESSION_ID,
            thread,
            turn_id=str(accepted["turn_id"]),
            execution_id=execution_id,
            plan_creation_idempotency_key=f"{key}:create",
            seal_idempotency_key=f"{key}:seal",
            context_source_manager=manager,
            tool_set_supplier=lambda: EMPTY_TOOL_SET,
            **frozen_provider_wire("test-provider-v1", "chat_completions"),
            **activation,
        )

    model_call_id = str(activation["model_call_id"])
    saver.register_model_call(
        SESSION_ID,
        thread_id=thread,
        execution_id=execution_id,
        model_call_id=model_call_id,
        attempt=attempt,
        provider="test-provider",
        assembly_id=str(prepared["assembly_id"]),
    )
    return model_call_id


def _rollout_db(sessions_dir: Path, session_id: str) -> Path:
    resolver = get_session_path_resolver(sessions_dir)
    thread_id = resolver.main_thread_id(session_id)
    return (
        resolver.resolve_thread_node(session_id, thread_id) / "rollout" / "index.sqlite"
    )


def _assistant_item(
    item_id: str,
    *,
    payload: str = "一个待写入的 assistant item",
    projection_identity: ItemProjectionIdentity | None = None,
    source_manifest: ItemSourceManifest | None = None,
) -> CanonicalItemRecord:
    return CanonicalItemRecord.create(
        item_sequence=1,
        item_id=item_id,
        semantic_kind=SemanticKind.ASSISTANT_OUTPUT,
        payload_kind=PayloadKind.TEXT,
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={
            "producer_kind": "provider",
            "producer_id": "provider-1",
            "invocation_id": "execution-user-1",
        },
        payload=payload,
        projection_identity=projection_identity,
        source_manifest=source_manifest,
        turn_id="turn-user-1",
        turn_scope=TurnScope.TURN_MEMBER,
        message_group_id="message-group-1",
        wire_role="assistant",
    )


@pytest.mark.parametrize("history_size", [50_000, 100_000])
def test_composer_prediction_reads_a_bounded_projection_inside_large_turn(
    tmp_path: Path, session_bundle_factory, execution_scope, frozen_provider_activation, frozen_provider_wire,
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, history_size: int,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    _register_provider_model_call(saver, accepted, execution_scope, frozen_provider_activation, frozen_provider_wire,
                                  key="prediction-large-turn")
    storage = saver._storage.storage
    thread = storage.main_thread_id(SESSION_ID)
    with execution_scope(saver, accepted):
        for start in range(0, history_size, 5000):
            items = tuple(_assistant_item(f"prediction-unselected-{index}")
                          for index in range(start, start + 5000))
            saver.append_items(SESSION_ID, items, thread_id=thread)
        if history_size == 100_000:
            adopted_users = tuple(CanonicalItemRecord.create(
                item_sequence=1, item_id=f"prediction-user-{index}", semantic_kind=SemanticKind.USER_INPUT,
                payload_kind=PayloadKind.TEXT, status=CanonicalItemStatus.COMPLETED,
                producer_ref={"producer_kind": "user", "producer_id": f"user-{index}"},
                payload="长" * 1800 if index == 20 else f"已经采用的用户补充 {index}",
                turn_id="turn-user-1", turn_scope=TurnScope.TURN_MEMBER,
                message_group_id=f"prediction-user-{index}", wire_role="user",
            ) for index in range(23))
            saver.append_items(SESSION_ID, adopted_users, thread_id=thread)
    # 不可压缩到短预览的正文会按 Item 定位回读 canonical 文件。
    final_text = "".join(sha256(str(index).encode()).hexdigest() for index in range(120))
    final_text = final_text[:6143] + "界" + final_text[6143:]
    final = _assistant_item("prediction-authoritative-final", payload=final_text, projection_identity=ItemProjectionIdentity(
        projection_message_id="prediction-final-output",
    ))
    saver.converge_execution(
        SESSION_ID, thread_id=thread, turn_id="turn-user-1", execution_id=str(accepted["initial_execution_id"]),
        outcome="completed", turn_status="completed", items=(final,), final_item_id=final.item_id,
    )

    queries: list[str] = []
    vm_ticks = 0
    reads: list[tuple[tuple[str, ...], int]] = []
    original_connect, original_read_items = storage._connect, storage.read_items

    def progress() -> int:
        nonlocal vm_ticks
        vm_ticks += 1
        return int(vm_ticks > 100)

    def measured_connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connection.set_trace_callback(queries.append)
        connection.set_progress_handler(progress, 1000)
        return connection

    def measured_read_items(*args, item_ids, max_item_bytes, **kwargs):
        reads.append((tuple(item_ids), max_item_bytes))
        return original_read_items(*args, item_ids=item_ids, max_item_bytes=max_item_bytes, **kwargs)

    elapsed = perf_counter()
    with monkeypatch.context() as patch:
        patch.setattr(storage, "_connect", measured_connect)
        patch.setattr(storage, "read_items", measured_read_items)
        source = saver.read_composer_prediction_source(SESSION_ID, thread, turn_id="turn-user-1", job_id="job-user-1")
    elapsed = (perf_counter() - elapsed) * 1000
    body_queries = [query for query in queries if "context_membership_items" in query]
    artifacts = TestRunContext.from_test_file(Path(request.node.path)).prepare().artifacts_dir
    (artifacts / f"prediction-seeks-{history_size}.json").write_text(json.dumps({
        "items": history_size, "elapsed_ms": elapsed, "sqlite_trace_callbacks": len(queries),
        "membership_queries": len(body_queries),
        "sqlite_steps_lower_bound": vm_ticks * 1000, "canonical_reads": reads,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    assert source is not None
    users = source.fields[:-1]
    expected_ids = (["item-user-1"] if history_size == 50_000
                    else [f"prediction-user-{index}" for index in range(3, 23)])
    assert [field.item_id for field in users] == expected_ids
    assert users[-1].name == "question"
    assert source.fields[-1].item_id == final.item_id
    assert source.fields[-1].text == final_text
    assert 5 <= len(body_queries) <= 25
    assert reads == [((final.item_id,), 32 * 1024)]
    assert estimate_utf8_text_tokens(json.dumps(source.render(), ensure_ascii=False)) <= 16_384
    if history_size == 100_000:
        assert next(field.text for field in users if field.item_id == "prediction-user-20") == "长" * (4096 // 3)
        tight = saver.read_composer_prediction_source(
            SESSION_ID, thread, turn_id="turn-user-1", job_id="job-user-1",
            policy=ComposerPredictionHistoryPolicy(history_tokens=1400),
        )
        assert tight is not None
        assert [field.name for field in tight.fields] == ["question", "final_reply"]
        assert final_text.startswith(tight.fields[-1].text)
        assert estimate_utf8_text_tokens(json.dumps(tight.render(), ensure_ascii=False)) <= 1400


@pytest.mark.parametrize(
    ("column", "value_factory", "match"),
    [
        ("status", lambda row: "prepared", "尚未 committed|未收敛"),
        ("metadata_json", lambda row: "[]", "metadata_json"),
        (
            "jsonl_end_offset",
            lambda row: int(row) + 1,
            "JSONL offset 链断裂|与 end 冲突",
        ),
    ],
)
def test_acceptance_retry_rejects_corrupted_idempotency_ledger(
    tmp_path: Path,
    session_bundle_factory,
    column: str,
    value_factory,
    match: str,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    _accept(saver, SESSION_ID)
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        current = connection.execute(
            f"SELECT {column} FROM storage_commits WHERE commit_kind = 'acceptance'"
        ).fetchone()[0]
        connection.execute(
            f"UPDATE storage_commits SET {column} = ? WHERE commit_kind = 'acceptance'",
            (value_factory(current),),
        )
        connection.commit()

    with pytest.raises(RuntimeError, match=match):
        _accept(RolloutCheckpointSaver(sessions_dir), SESSION_ID)


@pytest.mark.parametrize(
    "invalid_manifest",
    [
        {"source_revision": 1},
        {"block_id": "block-1", "block_index": "0"},
        {"block_id": "block-1", "block_index": -1},
        {"block_index": 0},
    ],
)
def test_item_commit_rejects_non_canonical_locator_metadata(
    tmp_path: Path,
    session_bundle_factory,
    invalid_manifest: dict[str, object],
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    rollout_path = saver._storage.storage.jsonl_path(SESSION_ID)
    before = rollout_path.read_bytes()

    with pytest.raises(ItemSchemaError, match="source_revision|block_id|block_index"):
        saver._storage.executions.append_item(
            SESSION_ID,
            thread,
            _assistant_item(
                "item-invalid-storage-metadata",
                source_manifest=ItemSourceManifest.from_dict(
                    {**invalid_manifest, "visibility": "public", "protection": "public"}
                )
                if "source_revision" in invalid_manifest
                else None,
                projection_identity=ItemProjectionIdentity.from_dict(
                    {"model_call_id": "model-call-1", **invalid_manifest}
                )
                if "source_revision" not in invalid_manifest
                else None,
            ),
            execution_id=str(accepted["initial_execution_id"]),
        )

    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM item_catalog WHERE item_id = ?",
                ("item-invalid-storage-metadata",),
            ).fetchone()[0]
            == 0
        )
    assert rollout_path.read_bytes() == before


@pytest.mark.parametrize("structured", [False, True])
def test_item_commit_keeps_provider_block_in_canonical_item_locator(
    tmp_path: Path,
    session_bundle_factory,
    structured: bool,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)

    item = _assistant_item(
        "item-block-projection",
        projection_identity=ItemProjectionIdentity(
            model_call_id="model-call-1", block_id="block-1", block_index=0
        ),
    )
    payload = {"parts": ["块正文" * 2048]} if structured else "块正文" * 2048
    payload_kind = PayloadKind.STRUCTURED_CONTENT if structured else PayloadKind.TEXT
    item = replace(item, payload=payload, payload_kind=payload_kind)
    commit_id = saver._storage.executions.append_item(
        SESSION_ID, thread, item,
        execution_id=str(accepted["initial_execution_id"]),
    )
    db_path = _rollout_db(sessions_dir, SESSION_ID)
    with sqlite3.connect(db_path) as connection:
        locator = connection.execute(
            "SELECT jsonl_offset,jsonl_length,commit_id,payload_length,projection_manifest_json "
            "FROM item_catalog WHERE item_id=?", (item.item_id,),
        ).fetchone()
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        columns = {row[1] for row in connection.execute("PRAGMA table_info(item_catalog)")}
    assert not tables.intersection({"item_parts", "operation_anchors"})
    assert "operation_anchor_capable" not in columns
    assert locator[2] == commit_id
    assert json.loads(locator[4])["projection_identity"]["block_id"] == "block-1"
    raw = saver._storage.storage.jsonl_path(SESSION_ID).read_bytes()
    stored = raw[locator[0]:locator[0] + locator[1]]
    persisted = json.loads(stored)
    assert persisted["item_id"] == item.item_id and persisted["payload"] == payload
    assert canonical_json_bytes(persisted) + b"\n" == stored
    assert locator[3] == payload_content_length(payload_kind, payload)
    with RolloutCheckpointSaver(sessions_dir) as cold:
        assert cold._storage.storage.read_items(SESSION_ID, thread, item_ids=[item.item_id]) == [
            replace(item, item_sequence=persisted["item_sequence"]),
        ]


def test_commit_uses_accepted_nested_payload_after_producer_mutation(
    tmp_path: Path, session_bundle_factory,
) -> None:
    sessions = tmp_path / "sessions"
    session_bundle_factory(sessions, SESSION_ID)
    with RolloutCheckpointSaver(sessions) as saver:
        accepted = _accept(saver, SESSION_ID)
        storage = saver._storage.storage
        thread = storage.main_thread_id(SESSION_ID)
        payload = {"parts": ["原始正文"]}
        item = replace(
            _assistant_item("mutated-before-commit"), item_sequence=2,
            payload_kind=PayloadKind.STRUCTURED_CONTENT, payload=payload,
        )
        payload["parts"].append("构造后篡改")
        with pytest.raises(TypeError, match="不可修改"):
            item.payload["parts"].clear()
        saver._storage.executions.append_item(
            SESSION_ID, thread, item, execution_id=str(accepted["initial_execution_id"]),
        )
        original = storage.jsonl_path(SESSION_ID, thread_id=thread).read_bytes()
        assert "构造后篡改".encode() not in original
    with RolloutCheckpointSaver(sessions) as cold:
        restored, = cold._storage.storage.read_items(SESSION_ID, thread, item_ids=[item.item_id])
        assert restored.payload == {"parts": ["原始正文"]}
        assert "content_hash" not in restored.to_dict()


def _source_overlay_for_test(*, thread_id: str, **overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "overlay_id": "overlay-contract",
        "session_id": SESSION_ID,
        "thread_id": thread_id,
        "checkpoint_ns": "",
        "source_kind": "workspace_policy",
        "source_revision": "policy-1",
        "source_overlay_epoch": 0,
        "base_ref": "policy-base",
        "delta_ref": None,
        "base_source_revision": "policy-base-rev-1",
        "base_content_length": None,
        "base_content_hash": None,
        "delta_source_revision": None,
        "delta_content_length": None,
        "delta_content_hash": None,
        "delta_from_revision": None,
        "delta_to_revision": None,
        "delta_diff_hash": None,
        "supersedes_overlay_id": None,
        "materializes_overlay_id": None,
        "status": "active",
        "idempotency_key": "overlay-contract-key",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_acceptance_and_provider_retry_keep_one_real_user_root(frozen_provider_activation,
    frozen_provider_wire, tmp_path: Path,
    session_bundle_factory,
    execution_scope,
) -> None:
    model_call_1, model_call_2 = str(uuid4()), str(uuid4())
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)

    accepted = _accept(saver, SESSION_ID)
    assert accepted["turn_id"] == "turn-user-1"
    assert accepted["root_input_item_id"] == "item-user-1"
    assert accepted["initial_execution_id"] == "execution-user-1"
    assert accepted["idempotent"] is False
    execution_id = str(accepted["initial_execution_id"])
    with execution_scope(saver, accepted) as (thread, manager):
        prepared = saver.prepare_context_for_provider(
            SESSION_ID, thread, turn_id=str(accepted["turn_id"]),
            execution_id=execution_id,
            plan_creation_idempotency_key="acceptance-retry:create",
            seal_idempotency_key="acceptance-retry:seal",
            context_source_manager=manager, tool_set_supplier=lambda: EMPTY_TOOL_SET,
            **frozen_provider_wire("test-provider-v1", "chat_completions"),
            **frozen_provider_activation(saver, plan_creation_idempotency_key='acceptance-retry:create', model_call_id=model_call_1),
        )
    assembly_1 = str(prepared["assembly_id"])
    saver.register_model_call(
        SESSION_ID,
        thread_id=saver._storage.storage.main_thread_id(SESSION_ID), execution_id=execution_id,
        model_call_id=model_call_1,
        attempt=1,
        provider="test-provider",
        assembly_id=assembly_1,
    )
    saver.update_model_call_outcome(
        SESSION_ID,
        thread_id=saver._storage.storage.main_thread_id(SESSION_ID), model_call_id=model_call_1,
        outcome="failed",
        dispatch_state="failed",
    )
    saver.register_model_call(
        SESSION_ID,
        thread_id=saver._storage.storage.main_thread_id(SESSION_ID), execution_id=execution_id,
        model_call_id=model_call_2,
        attempt=2,
        provider="test-provider",
        previous_model_call_id=model_call_1,
        assembly_id=assembly_1,
    )
    saver.update_model_call_outcome(
        SESSION_ID,
        thread_id=saver._storage.storage.main_thread_id(SESSION_ID), model_call_id=model_call_2,
        outcome="completed_empty",
        dispatch_state="completed",
    )
    saver.converge_execution(
        SESSION_ID,
        thread_id=saver._storage.storage.main_thread_id(SESSION_ID), turn_id="turn-user-1",
        execution_id=execution_id,
        outcome="completed_empty",
        turn_status="completed_empty",
    )

    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        root_count, turn_status, execution_outcome = connection.execute(
            "SELECT (SELECT COUNT(*) FROM item_catalog WHERE semantic_kind = 'user_input'), "
            "(SELECT status FROM turn_records WHERE turn_id = 'turn-user-1'), "
            "(SELECT outcome FROM executions WHERE execution_id = 'execution-user-1')"
        ).fetchone()
        model_calls = connection.execute(
            "SELECT model_call_id, attempt, retry_of_model_call_id, outcome "
            "FROM model_calls ORDER BY attempt"
        ).fetchall()
        assembly_model_call_id = connection.execute(
            "SELECT model_call_id FROM context_assemblies WHERE assembly_id = ?",
            (assembly_1,),
        ).fetchone()[0]
    assert (root_count, turn_status, execution_outcome) == (
        1,
        "completed_empty",
        "completed_empty",
    )
    assert model_calls == [
        (model_call_1, 1, None, "failed"),
        (model_call_2, 2, model_call_1, "completed_empty"),
    ]
    assert assembly_model_call_id == model_call_2


def test_turn_projection_uses_canonical_tool_identity_before_message_projection(
    tmp_path: Path,
    session_bundle_factory,
    execution_scope,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    common = {
        "turn_id": "turn-user-1",
        "turn_scope": TurnScope.TURN_MEMBER,
        "wire_role": "assistant",
        "status": CanonicalItemStatus.COMPLETED,
    }
    live_call = CanonicalItemRecord.create(
        item_sequence=1,
        item_id="item-model-call-1-block-model-call-1-tool-call-call-1",
        semantic_kind=SemanticKind.TOOL_CALL,
        payload_kind=PayloadKind.TOOL_CALL,
        producer_ref={
            "producer_kind": "provider",
            "producer_id": "model-call-1",
            "invocation_id": "model-call-1",
        },
        payload={
            "tool_call_id": "model-call-1:tool-call:call-1",
            "name": "get_goal",
            "args": {},
        },
        projection_identity=ItemProjectionIdentity(
            model_call_id="model-call-1",
            block_id="model-call-1:tool-call:call-1", block_index=0,
        ),
        message_group_id="message-model-call-1",
        **common,
    )
    checkpoint_shadow = CanonicalItemRecord.create(
        item_sequence=1,
        item_id="item-lc_run--model-call-1",
        semantic_kind=SemanticKind.TOOL_CALL,
        payload_kind=PayloadKind.TOOL_CALL,
        producer_ref={
            "producer_kind": "provider",
            "producer_id": "lc_run--model-call-1",
            "invocation_id": "turn-user-1",
        },
        payload={"tool_calls": [{"id": "call-1", "name": "get_goal", "args": {}}]},
        projection_identity=ItemProjectionIdentity(
            projection_message_id="lc_run--model-call-1", model_call_id="model-call-1",
        ),
        message_group_id="message-lc_run--model-call-1",
        **common,
    )
    result = CanonicalItemRecord.create(
        item_sequence=1,
        item_id="item-result-1",
        semantic_kind=SemanticKind.TOOL_RESULT,
        payload_kind=PayloadKind.TOOL_RESULT,
        producer_ref={
            "producer_kind": "provider",
            "producer_id": "result-1",
            "invocation_id": "turn-user-1",
        },
        payload={
            "tool_call_id": "model-call-1:tool-call:call-1",
            "result_id": "result-1",
            "name": "get_goal",
            "content": "{}",
            "tool_outcome": "success",
            "execution_confirmed": True,
        },
        extensions={},
        projection_identity=ItemProjectionIdentity(model_call_id="model-call-1"),
        message_group_id="message-result-1",
        wire_role="tool",
        turn_id="turn-user-1",
        turn_scope=TurnScope.TURN_MEMBER,
        status=CanonicalItemStatus.COMPLETED,
    )
    with execution_scope(saver, accepted) as (thread, _manager):
        saver.append_items(SESSION_ID, (live_call,), thread_id=thread)
        saver.append_items(SESSION_ID, (checkpoint_shadow, result), thread_id=thread)

    with saver._storage.storage.open_read_snapshot(SESSION_ID, thread) as snapshot:
        view_id = saver._storage.storage._active_context_view_id(snapshot.connection, snapshot.checkpoint_ns)
        assert view_id is not None
        projection = saver._storage.storage.read_turn_projections(snapshot, view_id, ("turn-user-1",))[
            "turn-user-1"
        ]
        canonical_coordinates = snapshot.connection.execute(
            "SELECT assistant_message_sequence, result_message_sequence, call_index "
            "FROM tool_calls WHERE tool_call_id = ?",
            ("model-call-1:tool-call:call-1",),
        ).fetchone()

    assert projection["activity_stats"]["item_count"] == 2
    assert [item["kind"] for item in projection["activity_items"]] == [
        "tool_call",
        "tool_result",
    ]
    assert {item["tool_call_id"] for item in projection["activity_items"]} == {
        "model-call-1:tool-call:call-1"
    }
    assert canonical_coordinates is not None
    # raw checkpoint carrier 只能归一化身份，不能覆盖已选 canonical 调用的配对坐标。
    assert [
        (item["assistant_message_sequence"], item["result_message_sequence"], item["call_index"])
        for item in projection["activity_items"]
    ] == [tuple(canonical_coordinates)] * 2


def test_canonical_tool_call_recovers_coordinates_from_scoped_block_id(
    tmp_path: Path,
    session_bundle_factory,
    execution_scope,
) -> None:
    """实时 canonical tool_call 用 typed scope 回填权威坐标。

    SQLite ``tool_calls`` 派生表按 provider 原始 call ID 保存
    ``assistant_message_sequence`` / ``call_index`` / ``result_message_sequence``。
    实时 canonical tool_call 显式携带 model-call scope 与 ``block_id``，
    必须在同一 scope 中回查 provider 原始 call ID，否则坐标会退化为
    ``assistant_message_sequence=None``，后续定点详情只能依赖“原始 call ID 全局
    唯一”的脆弱匹配，遇到 ID 复用就会静默丢参数。
    """
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = saver.accept_turn(
        SESSION_ID,
        thread_id=saver._storage.storage.main_thread_id(SESSION_ID), accepted_ingress_id="ingress-tool-coordinate",
        acceptance_idempotency_key="acceptance-tool-coordinate",
        job_id="job-tool-coordinate", admission_idempotency_key="admission-tool-coordinate",
        payload="请检查状态", turn_id="turn-tool-call",
        root_item_id="item-user-tool-call",
    )

    # 先提交带 tool_calls 的 assistant 消息，建立 SQLite tool_calls 派生表。
    checkpoint = empty_checkpoint()
    checkpoint["id"] = "checkpoint-tool-call"
    checkpoint["channel_values"] = {
        "messages": [
            HumanMessage(
                content="请检查状态",
                id="user-tool-call",
                response_metadata={
                    "message_id": "user-tool-call",
                    "message_metadata": {"turn_id": "turn-tool-call"},
                },
            ),
            AIMessage(
                content=[{"type": "text", "text": "我先调用工具"}],
                id="assistant-tool-call",
                tool_calls=[
                    {
                        "name": "get_goal",
                        "args": {"path": "fixture.json"},
                        "id": "call-shared",
                    }
                ],
                response_metadata={
                    "model_call_id": "model-call-2",
                    "message_metadata": {"turn_id": "turn-tool-call"},
                },
            ),
        ]
    }
    checkpoint["channel_versions"] = {"messages": "1"}
    checkpoint["updated_channels"] = ["messages"]
    with execution_scope(saver, accepted) as (thread, _manager):
        saver.put(
            build_checkpoint_config(thread),
            checkpoint,
            {"source": "canonical-coordinate-test", "step": 1},
            {"messages": "1"},
        )

    common = {
        "turn_id": "turn-tool-call",
        "turn_scope": TurnScope.TURN_MEMBER,
        "wire_role": "assistant",
        "status": CanonicalItemStatus.COMPLETED,
    }
    live_call = CanonicalItemRecord.create(
        item_sequence=3,
        item_id="item-model-call-2-block-model-call-2-tool-call-call-shared",
        semantic_kind=SemanticKind.TOOL_CALL,
        payload_kind=PayloadKind.TOOL_CALL,
        producer_ref={
            "producer_kind": "provider",
            "producer_id": "model-call-2",
            "invocation_id": "model-call-2",
        },
        payload={
            "tool_call_id": "model-call-2:tool-call:call-shared",
            "name": "get_goal",
            "args": {"path": "fixture.json"},
        },
        projection_identity=ItemProjectionIdentity(
            model_call_id="model-call-2",
            block_id="model-call-2:tool-call:call-shared", block_index=0,
        ),
        message_group_id="message-model-call-2",
        **common,
    )
    with execution_scope(saver, accepted):
        saver.append_items(SESSION_ID, (live_call,), thread_id=thread)

    with saver._storage.storage.open_read_snapshot(SESSION_ID, thread) as snapshot:
        view_id = saver._storage.storage._active_context_view_id(snapshot.connection, snapshot.checkpoint_ns)
        assert view_id is not None
        projection = saver._storage.storage.read_turn_projections(
            snapshot, view_id, ("turn-tool-call",)
        )["turn-tool-call"]

    tool_calls = [
        item for item in projection["activity_items"] if item["kind"] == "tool_call"
    ]
    assert tool_calls, "canonical tool_call 必须出现在 activity_items"
    for item in tool_calls:
        assert item["assistant_message_sequence"] is not None
        assert item["call_index"] is not None


def test_item_catalog_reads_fail_closed_on_missing_item_and_view_reference(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    _accept(saver, SESSION_ID)

    with pytest.raises(KeyError, match="canonical item catalog 缺少请求的 item"):
        saver._storage.storage.read_items(
            SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID),
            item_ids=("item-does-not-exist",),
        )

    rollout_db = _rollout_db(sessions_dir, SESSION_ID)
    with sqlite3.connect(rollout_db) as connection:
        view_id = str(
            connection.execute(
                "SELECT head_view_id FROM branches WHERE status = 'active' LIMIT 1"
            ).fetchone()[0]
        )
        next_ordinal = int(
            connection.execute(
                "SELECT COALESCE(MAX(logical_item_ordinal), 0) + 1 "
                "FROM context_view_items WHERE view_id = ?",
                (view_id,),
            ).fetchone()[0]
        )
        insert_unreadable_layout_items(connection, ("item-does-not-exist",))
        mutate_view_members(connection,
            "INSERT INTO context_view_items(view_id, item_id, logical_item_ordinal, "
            "visible, source_kind, context_selected, context_ordinal) VALUES (?, ?, ?, 1, 'canonical', 1, ?)",
            (view_id, "item-does-not-exist", next_ordinal, next_ordinal),
        )
        connection.execute("DELETE FROM item_catalog WHERE item_id='item-does-not-exist'")
        connection.commit()

    with (
        saver._storage.storage.open_read_snapshot(
            SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID),
        ) as snapshot,
        pytest.raises(RuntimeError, match="context view 引用缺少 canonical item"),
    ):
        saver._storage.checkpoints.read_items_for_view(snapshot, view_id)


def test_index_validation_rejects_catalog_sequence_gaps_even_when_jsonl_matches(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    _accept(saver, SESSION_ID)
    rollout_root = _rollout_db(sessions_dir, SESSION_ID).parent

    raw = (rollout_root / "rollout.jsonl").read_bytes()
    assert raw.count(b'"item_sequence":1') == 1
    (rollout_root / "rollout.jsonl").write_bytes(
        raw.replace(b'"item_sequence":1', b'"item_sequence":7', 1)
    )
    with sqlite3.connect(rollout_root / "index.sqlite") as connection:
        connection.execute(
            "UPDATE item_catalog SET item_sequence = 7 WHERE item_id = ?",
            ("item-user-1",),
        )
        connection.commit()

    with pytest.raises(RuntimeError, match="item_sequence 不连续"):
        saver._storage.storage.validate_index(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID))


def test_item_projection_read_rejects_invalid_length(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    _accept(saver, SESSION_ID)
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        connection.execute(
            "UPDATE item_projections SET content_length = 999 "
            "WHERE item_sequence = (SELECT item_sequence FROM item_catalog WHERE item_id = ?)",
            ("item-user-1",),
        )

    with pytest.raises(RuntimeError, match="item_projections.content_length"):
        saver._storage.storage.read_item_projections(
            SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID), item_ids=("item-user-1",),
        )


def test_execution_lost_resume_creates_execution_without_a_new_user_root(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    thread_id = saver._storage.storage.main_thread_id(SESSION_ID)
    accepted = _accept(saver, SESSION_ID)
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        accepted_offset = connection.execute(
            "SELECT committed_jsonl_offset FROM database_meta WHERE singleton_id = 1"
        ).fetchone()[0]

    lost = saver.mark_execution_lost(
        SESSION_ID,
        thread_id=thread_id,
        turn_id="turn-user-1",
        execution_id=str(accepted["initial_execution_id"]),
        reason="provider response lost before durable result commit",
    )
    resumed = saver.resume_turn(
        SESSION_ID,
        thread_id=thread_id,
        job_id="job-user-resume-1",
        turn_id="turn-user-1",
    )
    assert lost["status"] == "unknown"
    assert lost["outcome"] == "execution_lost"
    assert resumed["job_id"] == "job-user-resume-1"
    assert resumed["job_id"] != resumed["turn_id"]
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        metadata_only = connection.execute(
            "SELECT commit_mode, jsonl_start_offset, jsonl_end_offset, "
            "jsonl_record_count, outcome FROM storage_commits "
            "WHERE commit_id = ?",
            (lost["commit_id"],),
        ).fetchone()
        lost_offset = connection.execute(
            "SELECT committed_jsonl_offset FROM database_meta WHERE singleton_id = 1"
        ).fetchone()[0]
        notices = connection.execute(
            "SELECT item_id,execution_id FROM item_catalog WHERE semantic_kind='runtime_notice'"
        ).fetchall()
    # 丢失提醒先于终态位置写入。续接只登记新 execution，不追加第二份输入或提醒。
    assert notices == [(f"item-checkpoint:execution_lost:{accepted['initial_execution_id']}", accepted["initial_execution_id"])]
    assert lost_offset > accepted_offset
    assert metadata_only == ("metadata_only", lost_offset, lost_offset, 0, "execution_lost")
    assert resumed["execution_id"] != accepted["initial_execution_id"]
    assert resumed["attempt"] == 2
    saver.converge_execution(
        SESSION_ID,
        thread_id=thread_id,
        turn_id="turn-user-1",
        execution_id=str(resumed["execution_id"]),
        outcome="completed_empty",
        turn_status="completed_empty",
    )

    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        root_count = connection.execute(
            "SELECT COUNT(*) FROM item_catalog WHERE semantic_kind = 'user_input'"
        ).fetchone()[0]
        turns = connection.execute(
            "SELECT turn_id, status, initial_execution_id, last_execution_id "
            "FROM turn_records"
        ).fetchall()
        executions = connection.execute(
            "SELECT execution_id, attempt, outcome, job_id FROM executions ORDER BY attempt"
        ).fetchall()
    assert root_count == 1
    assert turns == [
        ("turn-user-1", "completed_empty", "execution-user-1", resumed["execution_id"])
    ]
    assert executions == [
        ("execution-user-1", 1, "execution_lost", "job-user-1"),
        (
            resumed["execution_id"],
            2,
            "completed_empty",
            "job-user-resume-1",
        ),
    ]


def test_interrupted_turn_resumes_after_restart_without_new_user_root(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    thread_id = saver._storage.storage.main_thread_id(SESSION_ID)
    accepted = _accept(saver, SESSION_ID)
    saver.converge_execution(
        SESSION_ID,
        thread_id=thread_id,
        turn_id="turn-user-1",
        execution_id=str(accepted["initial_execution_id"]),
        outcome="interrupted",
        turn_status="interrupted",
    )

    restarted = RolloutCheckpointSaver(sessions_dir)
    resumed = restarted.resume_turn(
        SESSION_ID,
        thread_id=restarted._storage.storage.main_thread_id(SESSION_ID),
        job_id="job-user-resume-2",
        turn_id="turn-user-1",
    )

    assert resumed["execution_id"] != accepted["initial_execution_id"]
    assert resumed["job_id"] == "job-user-resume-2"
    assert resumed["job_id"] != resumed["turn_id"]
    assert resumed["attempt"] == 2
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        root_count = connection.execute(
            "SELECT COUNT(*) FROM item_catalog WHERE semantic_kind = 'user_input'"
        ).fetchone()[0]
        turn_row = connection.execute(
            "SELECT turn_id, status, initial_execution_id, last_execution_id "
            "FROM turn_records"
        ).fetchone()
        executions = connection.execute(
            "SELECT execution_id, attempt, outcome, job_id FROM executions ORDER BY attempt"
        ).fetchall()
    assert root_count == 1
    assert turn_row == (
        "turn-user-1",
        "active",
        "execution-user-1",
        resumed["execution_id"],
    )
    assert executions == [
        ("execution-user-1", 1, "interrupted", "job-user-1"),
        (resumed["execution_id"], 2, "unknown", "job-user-resume-2"),
    ]

    restarted.converge_execution(
        SESSION_ID,
        thread_id=restarted._storage.storage.main_thread_id(SESSION_ID),
        turn_id="turn-user-1",
        execution_id=str(resumed["execution_id"]),
        outcome="completed_empty",
        turn_status="completed_empty",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_size", [8, 4, 1], ids=["one-chunk", "two-chunks", "eight-chunks"])
async def test_partial_stream_item_and_provider_source_survive_runtime_restart(frozen_provider_activation,
    directory_writes, chunk_size,
    tmp_path: Path,
    session_bundle_factory,
    execution_scope,
    frozen_provider_wire,
) -> None:
    """真实 stream/runtime 写入的 partial item 与定位 anchor 可跨进程恢复。"""
    model_call_id = str(uuid4())
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID, initial_execution_id=model_call_id)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    resolver = get_session_path_resolver(sessions_dir)
    stream_store = MessageStreamStore(path_resolver=resolver)
    writer = await stream_store.open(thread_id=stream_store._path_resolver.main_thread_id(SESSION_ID),
        session_id=SESSION_ID,
        turn_id="turn-user-1",
    )
    item_sink = CanonicalItemSink(
        saver,
        session_id=SESSION_ID,
        thread_id=thread,
        checkpoint_ns="",
    )
    model_calls = ExecutionModelCallAdapter(
        checkpointer=saver, session_id=SESSION_ID, thread_id=thread,
        job_id=str(accepted["job_id"]), checkpoint_ns="",
    )
    runtime = MessageStreamRuntime(
        writer,
        canonical_item_sink=item_sink.append,
        tool_result_sink=item_sink.complete_tool_result,
        canonical_turn_id="turn-user-1",
        model_call_registrar=model_calls.register,
        model_call_outcome_sink=model_calls.update_outcome,
    )
    with execution_scope(saver, accepted) as (_, manager):
        saver.prepare_context_for_provider(
            SESSION_ID, thread, turn_id="turn-user-1",
            execution_id=str(accepted["initial_execution_id"]),
            plan_creation_idempotency_key="partial-stream:create",
            seal_idempotency_key="partial-stream:seal",
            context_source_manager=manager, tool_set_supplier=lambda: EMPTY_TOOL_SET,
            **frozen_provider_wire("test-provider", "chat_completions"),
            **frozen_provider_activation(saver, plan_creation_idempotency_key='partial-stream:create', model_call_id=model_call_id),
        )
        await runtime.start_model(model_call_id, "test-provider")
        text = "流式前半流式后半"
        for offset in range(0, len(text), chunk_size):
            await runtime.accept_message_chunk(AIMessageChunk(content=[{
                "id": "answer-partial", "index": 0, "type": "text", "text": text[offset:offset + chunk_size],
            }]))
        await runtime.fail_model(
            code="user_interrupt",
            message="用户在 provider 输出中断开流",
            outcome="user_interrupt",
            retryable=False,
        )
        await writer.commit("stream.interrupted", {"interrupt_request_id": "interrupt-partial-restart", "status": "interrupted"})

    # 只有准入登记一次。请求封存、模型事件和文本分片均不改目录。
    directory_writes.assert_called_once()
    partial_items = [
        item
        for item in saver._storage.storage.read_items(SESSION_ID, thread)
        if item.status == CanonicalItemStatus.PARTIAL.value
    ]
    assert len(partial_items) == 1
    partial_item = partial_items[0]
    # block 身份已提升为 model-call scoped（见 _scoped_block_id）；item_id 由
    # execution_id + model_call_id + scoped block_id 组成，本用例中 execution_id
    # 与 model_call_id 同为当前 admission 的真实 UUID。
    assert partial_item.item_id == (
        f"item-{model_call_id}-model-{model_call_id}-block-"
        f"{model_call_id}:block:answer-partial"
    )
    assert partial_item.payload_kind == "structured_content"
    assert partial_item.payload == [{
        "id": "answer-partial", "index": 0, "type": "text", "text": "流式前半流式后半",
    }]
    assert partial_item.producer_ref == {
        "producer_kind": "provider",
        "producer_id": model_call_id,
        "invocation_id": model_call_id,
    }

    assert partial_item.projection_identity.block_id == f"{model_call_id}:block:answer-partial"
    assert partial_item.projection_identity.block_index == 0
    restarted_saver = RolloutCheckpointSaver(sessions_dir)
    restarted_items = restarted_saver._storage.storage.read_items(SESSION_ID, thread, item_ids=[partial_item.item_id])
    assert restarted_items == [partial_item]

    restarted_stream_store = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted_stream_store.open_existing(
        thread_id=restarted_stream_store._path_resolver.main_thread_id(SESSION_ID), session_id=SESSION_ID,
        turn_id="turn-user-1",
        turn_stream_id=writer.turn_stream_id,
    )
    stream_state = await restarted_stream_store.get_state(
        restarted_writer.turn_stream_id
    )
    assert stream_state["stream_status"] == "interrupted"
    # 冷启动仅保留已提交的终态和原 Rollout，活动展示正文不跨代重建。
    assert stream_state["model_calls"] == [] and stream_state["blocks"] == []
    stream_state = await stream_store.get_state(writer.turn_stream_id)
    assert len(stream_state["model_calls"]) == 1
    model_call = stream_state["model_calls"][0]
    assert {
        key: model_call[key]
        for key in ("model_call_id", "attempt", "outcome", "status")
    } == {
        "model_call_id": model_call_id,
        "attempt": 1,
        "outcome": "user_interrupt",
        "status": "failed",
    }
    assert len(stream_state["blocks"]) == 1
    block = stream_state["blocks"][0]
    assert {
        key: block[key]
        for key in (
            "block_id",
            "block_index",
            "carrier_type",
            "status",
            "text",
            "model_call_id",
            "projection",
            "completion_reason",
            "partial",
        )
    } == {
        "block_id": f"{model_call_id}:block:answer-partial",
        "block_index": 0,
        "carrier_type": "text",
        "status": "completed",
        "text": "流式前半流式后半",
        "model_call_id": model_call_id,
        "projection": "streaming",
        "completion_reason": "user_interrupt",
        "partial": True,
    }


@pytest.mark.parametrize(
    "root_options",
    [{}, {"root_item_id": "item-explicit-root"}],
    ids=["default", "explicit"],
)
def test_acceptance_root_identity_survives_checkpoint_seal_and_restart(frozen_provider_activation,
    directory_writes,
    frozen_provider_wire,
    tmp_path: Path,
    session_bundle_factory,
    execution_scope,
    root_options: dict[str, str],
) -> None:
    """真实投影往返不能再分配 root；接受重试和封存重试只读既存身份。"""
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    payload = "接受根项的真实投影"

    def accept(checkpoint_saver: RolloutCheckpointSaver) -> dict[str, object]:
        return checkpoint_saver.accept_turn(
            SESSION_ID,
            thread_id=thread,
            accepted_ingress_id="ingress-root-roundtrip",
            acceptance_idempotency_key="acceptance-root-roundtrip",
            job_id="job-root-roundtrip",
            admission_idempotency_key="admission-root-roundtrip",
            payload=payload,
            payload_kind=PayloadKind.TEXT,
            **root_options,
        )

    accepted = accept(saver)
    assert accepted["idempotent"] is False
    root_id = str(accepted["root_input_item_id"])
    if root_options:
        assert root_id == root_options["root_item_id"]
    else:
        assert root_id.startswith("item-root-")
    jsonl_path = saver._storage.storage.jsonl_path(SESSION_ID, thread_id=thread)
    accepted_jsonl = jsonl_path.read_bytes()
    database_path = _rollout_db(sessions_dir, SESSION_ID)
    with sqlite3.connect(database_path) as connection:
        accepted_dump = tuple(connection.iterdump())
    retry = accept(saver)
    assert {key: retry[key] for key in accepted} == {
        **accepted, "idempotent": True,
    }
    with sqlite3.connect(database_path) as connection:
        assert tuple(connection.iterdump()) == accepted_dump
    assert jsonl_path.read_bytes() == accepted_jsonl

    roots = saver._storage.storage.read_items(SESSION_ID, thread)
    assert len(roots) == 1
    root = roots[0]
    assert root.item_id == root_id
    assert root.turn_id == accepted["turn_id"]
    assert root.projection_identity is not None
    message_id = root.projection_identity.projection_message_id
    assert message_id == root_id.removeprefix("item-")
    projected = project_canonical_items(roots)
    assert len(projected) == 1
    assert isinstance(projected[0], HumanMessage)
    assert (projected[0].id, projected[0].content) == (message_id, payload)

    checkpoint = empty_checkpoint()
    checkpoint["id"] = "checkpoint-root-roundtrip"
    checkpoint["channel_values"] = {"messages": projected}
    checkpoint["channel_versions"] = {"messages": "1"}
    checkpoint["updated_channels"] = ["messages"]
    wire = frozen_provider_wire("root-provider", "chat_completions")
    with execution_scope(saver, accepted) as (owner_thread, manager):
        assert owner_thread == thread
        config = saver.put(
            build_checkpoint_config(thread), checkpoint,
            {"source": "loop", "step": 1}, {"messages": "1"},
        )
        saved = saver.get_tuple(config)
        assert saved is not None
        saved_messages = saved.checkpoint["channel_values"]["messages"]
        assert [(message.id, message.content) for message in saved_messages] == [
            (message_id, payload),
        ]
        assert saved_messages[0].response_metadata["canonical_item_manifests"] == [
            {"item_id": root_id, **root.projection_manifest()},
        ]
        prepared = saver.prepare_context_for_provider(
            SESSION_ID, thread, turn_id=str(accepted["turn_id"]),
            execution_id=str(accepted["initial_execution_id"]),
            plan_creation_idempotency_key="root-roundtrip:create",
            seal_idempotency_key="root-roundtrip:seal", exact_replay=True,
            context_source_manager=manager, tool_set_supplier=lambda: EMPTY_TOOL_SET,
            **wire,
            **frozen_provider_activation(saver, plan_creation_idempotency_key='root-roundtrip:create'),
        )
    assert prepared["messages"] == projected
    assembly_id = str(prepared["assembly_id"])
    snapshot_bytes = canonical_json_bytes(
        saver.get_context_assembly(SESSION_ID, thread, assembly_id=assembly_id).to_dict()
    )
    assert saver._storage.storage.read_items(SESSION_ID, thread) == roots
    assert jsonl_path.read_bytes() == accepted_jsonl
    with sqlite3.connect(database_path) as connection:
        sealed_dump = tuple(connection.iterdump())

    restarted = RolloutCheckpointSaver(sessions_dir)
    restarted_acceptance = accept(restarted)
    assert {key: restarted_acceptance[key] for key in accepted} == {
        **accepted, "idempotent": True,
    }
    assert restarted._storage.storage.read_items(SESSION_ID, thread) == roots

    def refuse_live_supplier(*_args):
        pytest.fail("已封存的 root 重启重试不得重新读取 ToolSet 或 published source")

    with execution_scope(restarted, restarted_acceptance) as (_, manager):
        restored = restarted.get_tuple(config)
        assert restored is not None
        assert restored.checkpoint["channel_values"]["messages"] == saved_messages
        manager.bind_published_revision_supplier(refuse_live_supplier)
        sealed_retry = restarted.prepare_context_for_provider(
            SESSION_ID, thread, turn_id=str(accepted["turn_id"]),
            execution_id=str(accepted["initial_execution_id"]),
            plan_creation_idempotency_key="root-roundtrip:create",
            seal_idempotency_key="root-roundtrip:seal", exact_replay=True,
            context_source_manager=manager, tool_set_supplier=refuse_live_supplier,
            **wire,
            **frozen_provider_activation(restarted, plan_creation_idempotency_key='root-roundtrip:create'),
        )
    assert sealed_retry["assembly_id"] == assembly_id
    assert sealed_retry["messages"] == projected
    assert canonical_json_bytes(restarted.get_context_assembly(
        SESSION_ID, thread, assembly_id=assembly_id,
    ).to_dict()) == snapshot_bytes
    with sqlite3.connect(database_path) as connection:
        assert tuple(connection.iterdump()) == sealed_dump
    assert jsonl_path.read_bytes() == accepted_jsonl
    directory_writes.assert_called_once()


def test_checkpoint_root_projection_preserves_acceptance_turn_ordinal(
    tmp_path: Path,
    session_bundle_factory,
    execution_scope,
) -> None:
    """LangGraph root projection 复用 acceptance-time 的真实 Turn lineage。"""
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = saver.accept_turn(
        SESSION_ID,
        thread_id=saver._storage.storage.main_thread_id(SESSION_ID), accepted_ingress_id="ingress-checkpoint-root",
        acceptance_idempotency_key="acceptance-checkpoint-root",
        job_id="job-checkpoint-root",
        admission_idempotency_key="admission-checkpoint-root",
        payload="checkpoint 先到的用户输入",
        payload_kind=PayloadKind.TEXT,
        turn_id="turn-checkpoint-first",
        root_item_id="item-checkpoint-first-user",
        initial_execution_id="execution-checkpoint-root",
    )
    checkpoint = empty_checkpoint()
    checkpoint["id"] = "checkpoint-first-root"
    checkpoint["channel_values"] = {
        "messages": [
            HumanMessage(
                content="checkpoint 先到的用户输入",
                id="checkpoint-first-user",
                response_metadata={
                    "message_metadata": {"turn_id": "turn-checkpoint-first"}
                },
            )
        ]
    }
    checkpoint["channel_versions"] = {"messages": "1"}
    checkpoint["updated_channels"] = ["messages"]

    with execution_scope(saver, accepted) as (thread, _manager):
        saver.put(
            build_checkpoint_config(thread),
            checkpoint,
            {"source": "checkpoint-first-test", "step": 1},
            {"messages": "1"},
        )

    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        turn = connection.execute(
            "SELECT turn_id, turn_ordinal, root_input_item_id, status FROM turn_records"
        ).fetchone()
        root = connection.execute(
            "SELECT item_id, semantic_kind, turn_scope, turn_id FROM item_catalog"
        ).fetchone()
    assert turn == (
        "turn-checkpoint-first",
        1,
        "item-checkpoint-first-user",
        "open",
    )
    assert root == (
        "item-checkpoint-first-user",
        "user_input",
        "turn_root",
        "turn-checkpoint-first",
    )
    assert accepted["initial_execution_id"] == "execution-checkpoint-root"


def test_committed_overlay_selection_is_epoch_stable_after_restart(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    """active overlay 的 base/delta 顺序不能依赖 registry 或内存插入顺序。"""
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    _accept(saver, SESSION_ID)
    thread_id = saver._storage.storage._path_resolver.main_thread_id(SESSION_ID)

    def overlay(epoch: int) -> SimpleNamespace:
        return SimpleNamespace(
            overlay_id=f"overlay-{epoch}",
            session_id=SESSION_ID,
            thread_id=thread_id,
            checkpoint_ns="",
            source_kind="workspace_policy",
            source_revision=f"policy-{epoch}",
            source_overlay_epoch=epoch,
            base_ref=f"policy-base-{epoch}",
            delta_ref=f"policy-delta-{epoch}",
            base_source_revision=f"policy-base-rev-{epoch}",
            base_content_length=None,
            base_content_hash=None,
            delta_source_revision=f"policy-delta-rev-{epoch}",
            delta_content_length=None,
            delta_content_hash=None,
            delta_from_revision=f"policy-base-rev-{epoch}",
            delta_to_revision=f"policy-delta-rev-{epoch}",
            delta_diff_hash=f"diff-{epoch}",
            supersedes_overlay_id=None,
            materializes_overlay_id=None,
            status="active",
            idempotency_key=f"overlay-key-{epoch}",
        )

    # 把创建时间改成逆序，验证 composition 依据 source_overlay_epoch 重新
    # 建立 selection，而不是让时间戳或 Python ledger 顺序决定语义。
    for epoch in (2, 3):
        current = overlay(epoch)
        saver.register_source_overlay(
            current,
            session_id=SESSION_ID,
            thread_id=thread_id,
            base_content={"policy": f"base-{epoch}"},
            delta_content={"policy": f"delta-{epoch}"},
        )
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        connection.execute(
            "UPDATE source_overlays SET created_at = CASE overlay_id "
            "WHEN 'overlay-2' THEN '2026-09-07T00:00:03+00:00' "
            "WHEN 'overlay-3' THEN '2026-09-07T00:00:02+00:00' END"
        )
        connection.commit()

    def ref_ids(checkpoint_saver: RolloutCheckpointSaver) -> list[str]:
        plan = checkpoint_saver.compose_committed_context_plan(SESSION_ID, thread_id=thread_id, plan_id='plan-overlay-order', tool_set=EMPTY_TOOL_SET)
        assert [entry.contribution_id for entry in plan.contributions] == [
            "overlay:overlay-2:base", "overlay:overlay-2:delta",
            "overlay:overlay-3:base", "overlay:overlay-3:delta",
        ]
        return [ref.ref_id for ref in plan.refs]

    expected = [
        "item-user-1",
        "policy-base-2",
        "policy-delta-2",
        "policy-base-3",
        "policy-delta-3",
    ]
    assert ref_ids(saver) == expected
    assert ref_ids(RolloutCheckpointSaver(sessions_dir)) == expected


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("source_overlay_epoch", True),
        ("source_overlay_epoch", "0"),
        ("checkpoint_ns", 1),
        ("base_content_length", "not-a-length"),
        ("base_content_hash", 123),
        ("base_source_revision", 123),
        ("idempotency_key", 123),
        ("status", "corrupted"),
    ],
)
def test_source_overlay_registration_rejects_coerced_manifest_values(
    tmp_path: Path,
    session_bundle_factory,
    field_name: str,
    value: object,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    _accept(saver, SESSION_ID)
    thread_id = saver._storage.storage._path_resolver.main_thread_id(SESSION_ID)
    overlay = _source_overlay_for_test(thread_id=thread_id, **{field_name: value})

    with pytest.raises((TypeError, ValueError)):
        saver.register_source_overlay(
            overlay,
            session_id=SESSION_ID,
            thread_id=thread_id,
            base_content={"policy": "must not be accepted"},
        )


def test_source_overlay_registration_rejects_ref_identity_collision(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    _accept(saver, SESSION_ID)
    thread_id = saver._storage.storage._path_resolver.main_thread_id(SESSION_ID)
    overlay = _source_overlay_for_test(
        thread_id=thread_id,
        delta_ref="policy-base",
        delta_source_revision="policy-delta-rev-1",
        delta_from_revision="policy-base-rev-1",
        delta_to_revision="policy-delta-rev-1",
        delta_diff_hash="diff-1",
    )

    with pytest.raises(ValueError, match="不能复用同一 ref"):
        saver.register_source_overlay(
            overlay,
            session_id=SESSION_ID,
            thread_id=thread_id,
            base_content={"policy": "base"},
            delta_content={"policy": "delta"},
        )


def test_source_overlay_writer_persists_the_complete_session_thread_owner(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    _accept(saver, SESSION_ID)
    thread_id = saver._storage.storage._path_resolver.main_thread_id(SESSION_ID)
    overlay = _source_overlay_for_test(thread_id=thread_id, idempotency_key=None)

    saver.register_source_overlay(
        overlay,
        session_id=SESSION_ID,
        thread_id=thread_id,
        base_content={"policy": "persisted"},
    )

    index_path = saver._storage.storage.index_path(SESSION_ID, thread_id=thread_id)
    with sqlite3.connect(index_path) as connection:
        owner = connection.execute(
            "SELECT session_id, thread_id FROM database_meta WHERE singleton_id = 1"
        ).fetchone()
        registered = connection.execute(
            "SELECT session_id, thread_id, source_overlay_epoch, idempotency_key "
            "FROM source_overlays WHERE session_id = ? AND thread_id = ? "
            "AND checkpoint_ns = ?",
            (SESSION_ID, thread_id, ""),
        ).fetchone()

    assert owner == (SESSION_ID, thread_id)
    assert registered is not None
    assert registered[:3] == (SESSION_ID, thread_id, 0)
    assert isinstance(registered[3], str) and registered[3].startswith("overlay:")
    assert saver._request_only_content[(SESSION_ID, thread_id, "", "policy-base")] == {
        "policy": "persisted"
    }


@pytest.mark.parametrize(
    ("column", "value"),
    [("status", "corrupted"), ("source_overlay_epoch", "not-an-epoch")],
)
def test_source_overlay_restore_rejects_corrupted_registry_rows(
    tmp_path: Path,
    session_bundle_factory,
    column: str,
    value: object,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    _accept(saver, SESSION_ID)
    thread_id = saver._storage.storage._path_resolver.main_thread_id(SESSION_ID)
    saver.register_source_overlay(
        _source_overlay_for_test(thread_id=thread_id),
        session_id=SESSION_ID,
        thread_id=thread_id,
        base_content={"policy": "persisted"},
    )
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        connection.execute(
            f"UPDATE source_overlays SET {column} = ? WHERE overlay_id = ?",
            (value, "overlay-contract"),
        )
        connection.commit()

    with pytest.raises(RuntimeError, match="source overlay"):
        RolloutCheckpointSaver(sessions_dir).list_source_overlays(SESSION_ID, thread_id)


def test_item_bearing_terminal_convergence_materializes_output_and_restart(
    tmp_path: Path,
    session_bundle_factory,
    execution_scope,
    frozen_provider_activation,
    frozen_provider_wire,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    model_call_id = _register_provider_model_call(
        saver,
        accepted,
        execution_scope,
        frozen_provider_activation,
        frozen_provider_wire,
        key="terminal-item-bearing",
    )
    execution_id = str(accepted["initial_execution_id"])
    output = CanonicalItemRecord.create(
        item_sequence=99,
        item_id="item-output-without-projection",
        semantic_kind=SemanticKind.ASSISTANT_OUTPUT,
        payload_kind=PayloadKind.TEXT,
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={
            "producer_kind": "provider",
            "producer_id": model_call_id,
            "invocation_id": execution_id,
        },
        payload="没有对应 message projection",
        projection_identity=ItemProjectionIdentity(
            projection_message_id="output-without-projection",
        ),
        turn_id="turn-user-1",
        turn_scope=TurnScope.TURN_MEMBER,
        message_group_id="message-group-1",
        wire_role="assistant",
    )
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        assert connection.execute(
            "SELECT count(*) FROM messages WHERE message_id='output-without-projection'"
        ).fetchone() == (0,)
    commit_id = saver.converge_execution(
        SESSION_ID,
        thread_id=saver._storage.storage.main_thread_id(SESSION_ID), turn_id="turn-user-1",
        execution_id=execution_id,
        outcome="completed",
        turn_status="completed",
        items=(output,),
        final_item_id=output.item_id,
    )

    restarted = RolloutCheckpointSaver(sessions_dir)
    assert [item.item_id for item in restarted._storage.storage.read_items(
        SESSION_ID, restarted._storage.storage.main_thread_id(SESSION_ID),
    )] == [
        "item-user-1",
        output.item_id,
    ]
    rollout_root = _rollout_db(sessions_dir, SESSION_ID).parent
    with sqlite3.connect(rollout_root / "index.sqlite") as connection:
        status, final_item_id, item_count = connection.execute(
            "SELECT tr.status, tr.final_item_id, "
            "(SELECT COUNT(*) FROM item_catalog) "
            "FROM turn_records AS tr WHERE tr.turn_id = 'turn-user-1'"
        ).fetchone()
        commit = connection.execute(
            "SELECT commit_id, commit_mode, jsonl_record_count, status "
            "FROM storage_commits WHERE commit_id = ?",
            (commit_id,),
        ).fetchone()
        messages = connection.execute(
            "SELECT message_sequence, message_id, turn_id, role, commit_id FROM messages "
            "ORDER BY message_sequence"
        ).fetchall()
        projected_turn = connection.execute(
            "SELECT first_message_sequence, last_message_sequence, "
            "user_message_sequence, final_message_sequence, final_message_id, status "
            "FROM turns WHERE turn_id = 'turn-user-1'"
        ).fetchone()
        view_turn = connection.execute(
            "SELECT user_message_sequence, final_message_sequence "
            "FROM context_view_turns WHERE turn_id = 'turn-user-1'"
        ).fetchone()
    assert (status, final_item_id, item_count) == (
        "completed",
        output.item_id,
        2,
    )
    # acceptance 已在独立 commit 中投影 sequence 1 的用户 root；终态 commit
    # 只拥有本事务新增的 assistant sequence 2，不能把旧消息计入自身边界。
    assert commit == (commit_id, "item_bearing", 1, "committed")
    assert messages[0][4] != commit_id and messages[1][4] == commit_id
    assert [message[:4] for message in messages] == [
        (1, "user-1", "turn-user-1", "user"),
        (2, "output-without-projection", "turn-user-1", "assistant"),
    ]
    assert projected_turn == (1, 2, 1, 2, "output-without-projection", "completed")
    assert view_turn == (1, 2)
    # 历史读取须保留终态收敛后的 phase 和时间。投影缺失时也应按原 Turn 重建。
    storage = restarted._storage.storage
    thread = storage.main_thread_id(SESSION_ID)
    with sqlite3.connect(rollout_root / "index.sqlite") as connection:
        query = "SELECT * FROM item_projections WHERE item_sequence=2"
        original = connection.execute(query).fetchone()
        assert original[-2:] == ("final_answer", connection.execute(
            "SELECT updated_at FROM turn_records WHERE final_item_id=?", (output.item_id,),
        ).fetchone()[0])
        assert not storage.read_available_items(SESSION_ID, thread, item_ids=[output.item_id]).gaps
        assert connection.execute(query).fetchone() == original
        connection.execute("DELETE FROM item_projections WHERE item_sequence=2")
        connection.commit()
        with storage.open_read_snapshot(SESSION_ID, thread) as snapshot:
            for _ in range(2):
                assert not storage.read_available_items(SESSION_ID, thread, item_ids=[output.item_id], snapshot=snapshot).gaps
        assert connection.execute(query).fetchone() == original
    latest, cursor, projection_epoch = restarted._history_reader.bootstrap(
        SESSION_ID, restarted._storage.storage.main_thread_id(SESSION_ID),
    )
    assert latest is not None
    assert latest.turn_id == "turn-user-1"
    assert latest.response_preview == "没有对应 message projection"
    assert cursor is not None
    assert projection_epoch == 1
    assert (
        restarted.converge_execution(
            SESSION_ID,
            thread_id=restarted._storage.storage.main_thread_id(SESSION_ID), turn_id="turn-user-1",
            execution_id=execution_id,
            outcome="completed",
            turn_status="completed",
            items=(output,),
            final_item_id=output.item_id,
        )
        == commit_id
    )
    conflicting_output = CanonicalItemRecord.create(
        item_sequence=99,
        item_id=output.item_id,
        semantic_kind=SemanticKind.ASSISTANT_OUTPUT,
        payload_kind=PayloadKind.TEXT,
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={
            "producer_kind": "provider",
            "producer_id": model_call_id,
            "invocation_id": execution_id,
        },
        payload="另一个终态正文",
        projection_identity=ItemProjectionIdentity(
            projection_message_id="output-without-projection",
        ),
        turn_id="turn-user-1",
        turn_scope=TurnScope.TURN_MEMBER,
        message_group_id="message-group-1",
        wire_role="assistant",
    )
    with pytest.raises(ValueError, match="幂等键冲突"):
        restarted.converge_execution(
            SESSION_ID,
            thread_id=restarted._storage.storage.main_thread_id(SESSION_ID), turn_id="turn-user-1",
            execution_id=execution_id,
            outcome="completed",
            turn_status="completed",
            items=(conflicting_output,),
            final_item_id=conflicting_output.item_id,
        )


def test_item_bearing_terminal_projection_failure_rolls_back_jsonl_and_sqlite(
    tmp_path: Path,
    session_bundle_factory,
    execution_scope,
    frozen_provider_activation,
    frozen_provider_wire,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    model_call_id = _register_provider_model_call(
        saver,
        accepted,
        execution_scope,
        frozen_provider_activation,
        frozen_provider_wire,
        key="terminal-projection-rollback",
    )
    execution_id = str(accepted["initial_execution_id"])
    output = CanonicalItemRecord.create(
        item_sequence=99,
        item_id="item-output-with-invalid-wire-role",
        semantic_kind=SemanticKind.ASSISTANT_OUTPUT,
        payload_kind=PayloadKind.TEXT,
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={
            "producer_kind": "provider",
            "producer_id": model_call_id,
            "invocation_id": execution_id,
        },
        payload="projection should fail",
        turn_id="turn-user-1",
        turn_scope=TurnScope.TURN_MEMBER,
        message_group_id="message-group-1",
        wire_role="user",
    )
    with pytest.raises(ValueError, match="wire_role 与 message projection 不匹配"):
        saver.converge_execution(
            SESSION_ID,
            thread_id=saver._storage.storage.main_thread_id(SESSION_ID), turn_id="turn-user-1",
            execution_id=execution_id,
            outcome="completed",
            turn_status="completed",
            items=(output,),
            final_item_id=output.item_id,
        )

    restarted = RolloutCheckpointSaver(sessions_dir)
    assert [item.item_id for item in restarted._storage.storage.read_items(
        SESSION_ID, restarted._storage.storage.main_thread_id(SESSION_ID),
    )] == [
        "item-user-1"
    ]
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        item_count, message_count, turn_status, terminal_commits = connection.execute(
            "SELECT "
            "(SELECT COUNT(*) FROM item_catalog), "
            "(SELECT COUNT(*) FROM messages), "
            "(SELECT status FROM turn_records WHERE turn_id = 'turn-user-1'), "
            "(SELECT COUNT(*) FROM storage_commits WHERE commit_kind = 'terminal_convergence')"
        ).fetchone()
    # 失败只回滚终态事务；acceptance 的 canonical root 与 message projection
    # 已经提交，必须继续保留，不能把跨事务清空误当作回滚成功。
    assert (item_count, message_count, turn_status, terminal_commits) == (
        1,
        1,
        "active",
        0,
    )


def test_cancelled_turn_rejects_original_dispatch_and_replays_as_new_turn(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    thread_id = saver._storage.storage.main_thread_id(SESSION_ID)
    accepted = _accept(saver, SESSION_ID)
    execution_id = str(accepted["initial_execution_id"])

    saver.converge_execution(
        SESSION_ID,
        thread_id=thread_id,
        turn_id="turn-user-1",
        execution_id=execution_id,
        outcome="cancelled",
        turn_status="cancelled",
    )

    with pytest.raises(ValueError, match="turn_not_resumable"):
        saver.resume_turn(
            SESSION_ID,
            thread_id=thread_id,
            job_id="job-user-resume-rejected-1",
            turn_id="turn-user-1",
        )
    with pytest.raises(ValueError, match="turn_not_resumable"):
        saver.dispatch_replay(SESSION_ID, thread_id=thread_id, turn_id="turn-user-1")

    replayed = saver.replay_as_new_turn(
        SESSION_ID,
        thread_id=thread_id,
        source_turn_id="turn-user-1",
        acceptance_idempotency_key="replay-acceptance-1",
    )
    assert replayed["turn_id"] != "turn-user-1"
    assert replayed["replay_of_turn_id"] == "turn-user-1"

    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        turns = connection.execute(
            "SELECT turn_id, turn_ordinal, root_input_item_id, status, replay_of_turn_id "
            "FROM turn_records ORDER BY turn_ordinal"
        ).fetchall()
        roots = connection.execute(
            "SELECT item_id, turn_id FROM item_catalog WHERE semantic_kind = 'user_input' "
            "ORDER BY item_sequence"
        ).fetchall()
        acceptances = connection.execute(
            "SELECT turn_id, accepted_ingress_id, acceptance_idempotency_key "
            "FROM turn_acceptances ORDER BY created_at, turn_id"
        ).fetchall()
        view_turns = connection.execute(
            "SELECT turn_id, logical_turn_ordinal FROM context_view_turns "
            "WHERE turn_id IN (?, ?) ORDER BY logical_turn_ordinal",
            ("turn-user-1", str(replayed["turn_id"])),
        ).fetchall()

    assert turns[0] == (
        "turn-user-1",
        1,
        "item-user-1",
        "cancelled",
        None,
    )
    assert turns[1][0] == replayed["turn_id"]
    assert turns[1][1] > turns[0][1]
    assert turns[1][2] != turns[0][2]
    assert turns[1][3] == "open"
    assert turns[1][4] == "turn-user-1"
    assert len(roots) == 2
    assert roots[0][0] != roots[1][0]
    assert roots[1][1] == replayed["turn_id"]
    assert len(acceptances) == 2
    assert acceptances[0][2] != acceptances[1][2]
    assert [row[0] for row in view_turns] == ["turn-user-1", replayed["turn_id"]]


@pytest.mark.parametrize(
    ("turn_status", "outcome"),
    [("completed_empty", "completed_empty"), ("failed", "failed")],
)
def test_terminal_turn_rejects_resume_and_original_dispatch_without_mutation(
    tmp_path: Path,
    session_bundle_factory,
    execution_scope,
    frozen_provider_activation,
    frozen_provider_wire,
    turn_status: str,
    outcome: str,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    thread_id = saver._storage.storage.main_thread_id(SESSION_ID)
    accepted = _accept(saver, SESSION_ID)
    if outcome == "completed_empty":
        _register_provider_model_call(
            saver,
            accepted,
            execution_scope,
            frozen_provider_activation,
            frozen_provider_wire,
            key="terminal-empty",
        )
    saver.converge_execution(
        SESSION_ID,
        thread_id=thread_id,
        turn_id="turn-user-1",
        execution_id=str(accepted["initial_execution_id"]),
        outcome=outcome,
        turn_status=turn_status,
    )

    db_path = _rollout_db(sessions_dir, SESSION_ID)
    with sqlite3.connect(db_path) as connection:
        before_turn = connection.execute(
            "SELECT status, last_execution_id, final_item_id FROM turn_records "
            "WHERE turn_id = 'turn-user-1'"
        ).fetchone()
        before_execution_count = connection.execute(
            "SELECT COUNT(*) FROM executions WHERE turn_id = 'turn-user-1'"
        ).fetchone()[0]

    with pytest.raises(ValueError, match="turn_not_resumable"):
        saver.resume_turn(
            SESSION_ID,
            thread_id=thread_id,
            job_id="job-user-resume-rejected-2",
            turn_id="turn-user-1",
        )
    with pytest.raises(ValueError, match="turn_not_resumable"):
        saver.dispatch_replay(SESSION_ID, thread_id=thread_id, turn_id="turn-user-1")

    with sqlite3.connect(db_path) as connection:
        after_turn = connection.execute(
            "SELECT status, last_execution_id, final_item_id FROM turn_records "
            "WHERE turn_id = 'turn-user-1'"
        ).fetchone()
        after_execution_count = connection.execute(
            "SELECT COUNT(*) FROM executions WHERE turn_id = 'turn-user-1'"
        ).fetchone()[0]

    assert after_turn == before_turn
    assert after_execution_count == before_execution_count == 1


@pytest.mark.parametrize("task_root", [False, True], ids=["user", "task"])
def test_replay_as_new_turn_is_idempotent_after_saver_restart(
    tmp_path: Path,
    session_bundle_factory,
    task_root: bool,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    thread_id = saver._storage.storage.main_thread_id(SESSION_ID)
    if task_root:
        source = saver.accept_turn(
            SESSION_ID, thread_id=thread_id, accepted_ingress_id=None,
            acceptance_idempotency_key="acceptance-task", job_id="job-task",
            admission_idempotency_key="admission-task",
            payload={"trigger": "goal", "source_id": "goal-replay-test", "input": "私有任务提示"},
            payload_kind=PayloadKind.STRUCTURED_CONTENT,
        )
    else:
        source = _accept(saver, SESSION_ID)
    source_turn_id = str(source["turn_id"])

    first = saver.replay_as_new_turn(
        SESSION_ID,
        thread_id=thread_id,
        source_turn_id=source_turn_id,
        acceptance_idempotency_key="replay-acceptance-restart-1",
    )
    restarted = RolloutCheckpointSaver(sessions_dir)
    second = restarted.replay_as_new_turn(
        SESSION_ID,
        thread_id=restarted._storage.storage.main_thread_id(SESSION_ID),
        source_turn_id=source_turn_id,
        acceptance_idempotency_key="replay-acceptance-restart-1",
    )

    assert second["idempotent"] is True
    for field in (
        "turn_id",
        "root_input_item_id",
        "initial_execution_id",
        "commit_id",
        "replay_of_turn_id",
        "operation",
    ):
        assert second[field] == first[field]

    replay, = restarted._storage.storage.read_items(
        SESSION_ID, thread_id, item_ids=(str(first["root_input_item_id"]),),
    )
    original, = restarted._storage.storage.read_items(
        SESSION_ID, thread_id, item_ids=(str(source["root_input_item_id"]),),
    )
    assert (replay.semantic_kind, replay.payload) == (original.semantic_kind, original.payload)
    assert replay.item_id != original.item_id
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        turn_count, root_count, acceptance_count, lineage_count = connection.execute(
            "SELECT "
            "(SELECT COUNT(*) FROM turn_records), "
            "(SELECT COUNT(*) FROM item_catalog WHERE semantic_kind = ?), "
            "(SELECT COUNT(*) FROM turn_acceptances), "
            "(SELECT COUNT(*) FROM item_relations WHERE relation = 'replay_input')",
            (original.semantic_kind,),
        ).fetchone()
        ingress, trigger = connection.execute(
            "SELECT accepted_ingress_id,task_trigger FROM turn_acceptances WHERE turn_id=?", (first["turn_id"],),
        ).fetchone()
    assert (turn_count, root_count, acceptance_count, lineage_count) == (2, 2, 2, 1)
    if task_root:
        assert (ingress, trigger) == (None, "goal")
        (detail,) = item_contents(replay)
        assert (detail.name, detail.content) == ("task", "私有任务提示")
    else:
        assert ingress is not None and trigger is None


def test_item_reference_survives_restart_and_rejects_corrupt_canonical_line(
    tmp_path: Path, session_bundle_factory,
) -> None:
    """Item locator 唯一负责重启定位与正文校验，不注册另一层持久 Part。"""
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    item_id = str(accepted["root_input_item_id"])
    original_item, = saver._storage.storage.read_items(SESSION_ID, thread, item_ids=[item_id])
    restarted = RolloutCheckpointSaver(sessions_dir)
    assert restarted._storage.storage.read_items(SESSION_ID, thread, item_ids=[item_id]) == [original_item]
    db_path = _rollout_db(sessions_dir, SESSION_ID)
    with sqlite3.connect(db_path) as connection:
        before = tuple(connection.iterdump())
    jsonl_path = restarted._storage.storage.jsonl_path(SESSION_ID, thread_id=thread)
    original = jsonl_path.read_bytes()
    corrupted = original.replace(item_id.encode(), b"x" * len(item_id.encode()), 1)
    assert corrupted != original
    jsonl_path.write_bytes(corrupted)
    with pytest.raises(RuntimeError, match="catalog 与 JSONL identity 不一致"):
        restarted._storage.storage.read_items(SESSION_ID, thread, item_ids=[item_id])
    with sqlite3.connect(db_path) as connection:
        assert tuple(connection.iterdump()) == before
    assert jsonl_path.read_bytes() == corrupted


def test_sealed_selection_drives_langchain_and_provider_projection_after_restart(frozen_provider_activation,
    frozen_provider_wire, tmp_path: Path,
    session_bundle_factory,
    execution_scope,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    tool_definitions = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "读取文件",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    selected = ToolSetSnapshot(
        selection_revision=sha256_jcs(tool_definitions), tools=tool_definitions,
    )
    with execution_scope(saver, accepted) as (thread, manager):
        prepared = saver.prepare_context_for_provider(
            SESSION_ID, thread, turn_id=str(accepted["turn_id"]),
            execution_id=str(accepted["initial_execution_id"]),
            plan_creation_idempotency_key="projection:create",
            seal_idempotency_key="projection:seal",
            context_source_manager=manager,
            tool_set_supplier=lambda: selected,
            **frozen_provider_wire("provider-v2", "chat_completions"),
            **frozen_provider_activation(saver, plan_creation_idempotency_key='projection:create'),
        )
    assembly_id = str(prepared["assembly_id"])
    snapshot = saver.get_context_assembly(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID), assembly_id=assembly_id)
    plan = snapshot.as_sealed_plan()
    first_messages, first_tools, first_losses = saver.project_context_plan_to_provider(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID), plan, target_format='chat_completions')
    assert [entry.plan_ordinal for entry in plan.selection] == list(
        range(len(plan.selection))
    )
    assert [message.content for message in first_messages] == ["请检查当前状态"]
    assert [tool["function"]["name"] for tool in first_tools] == ["read_file"]
    assert first_losses == ()
    history_messages = saver.project_context_plan_to_messages(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID), plan)
    history_projection = saver.project_context_plan_to_history(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID), plan)
    diagnostic_messages, diagnostic_losses = (
        saver.project_context_plan_with_diagnostics(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID), plan)
    )
    assert [message.content for message in history_messages] == [
        message.content for message in first_messages
    ]
    assert [message.id for message in history_messages] == [
        message.id for message in first_messages
    ]
    assert [message.content for message in history_projection] == [
        message.content for message in history_messages
    ]
    assert [message.id for message in history_projection] == [
        message.id for message in history_messages
    ]
    assert [message.content for message in diagnostic_messages] == [
        message.content for message in first_messages
    ]
    assert diagnostic_losses == first_losses

    restarted = RolloutCheckpointSaver(sessions_dir)
    restored_snapshot = restarted.get_context_assembly(SESSION_ID, restarted._storage.storage.main_thread_id(SESSION_ID), assembly_id=assembly_id)
    second_messages, second_tools, second_losses = (
        restarted.project_context_plan_to_provider(SESSION_ID, restarted._storage.storage.main_thread_id(SESSION_ID), restored_snapshot.as_sealed_plan(), target_format='chat_completions')
    )
    assert restored_snapshot.selection == snapshot.selection
    assert [message.content for message in second_messages] == [
        message.content for message in first_messages
    ]
    assert second_tools == first_tools
    assert second_losses == first_losses


def test_optional_omitted_selection_skips_detail_body_and_provider_tools(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    body = {"policy": "只在需要时注入", "scope": "optional"}
    contribution = ContextContribution(
        contribution_id="optional-policy-1",
        source_kind="workspace_policy",
        source_revision="optional-policy-rev-1",
        content_hash=contribution_content_hash("prompt", body),
        body=body,
        source_ordinal=0,
    )
    saver.register_context_contribution(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID), contribution, request_content=body)

    draft = saver.compose_committed_context_plan(
        SESSION_ID, thread, plan_id="optional-omission", tool_set=EMPTY_TOOL_SET,
    )
    draft = saver.create_context_plan(
        SESSION_ID, replace(draft, plan_creation_idempotency_key="optional-omission:create"),
    ).draft
    snapshot = saver.seal_context_plan(
        SESSION_ID, thread, draft,
        wire_profile=None, wire_params=None, turn_id=str(accepted["turn_id"]),
        execution_id=str(accepted["initial_execution_id"]),
        provider_version="provider-v2", target_format="chat_completions",
        seal_idempotency_key="optional-omission:seal",
        omitted_ref_identities=(selection_ref_identity(next(ref for ref in draft.refs if ref.ref_id == contribution.contribution_id)),),
    )
    omitted = next(
        entry
        for entry in snapshot.selection
        if entry.ref.ref_id == contribution.contribution_id
    )
    assert omitted.included is False
    assert omitted.detail_ref is None
    assert omitted.contribution_id is None
    assert omitted.content_length == contribution.content_length
    assert omitted.loss == ("selection_omitted",)

    messages, tools, losses = saver.project_context_plan_to_provider(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID), snapshot.as_sealed_plan(), target_format='chat_completions')
    assert [message.content for message in messages] == ["请检查当前状态"]
    assert tools == []
    assert losses == ("selection_omitted",)
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM context_plan_details").fetchone()[
                0
            ]
            == 0
        )


def test_request_only_detail_and_selection_restore_without_memory_body(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    body = {"policy": "先读取工作区配置", "scope": "request"}
    contribution = ContextContribution(
        contribution_id="policy-contribution-1",
        source_kind="workspace_policy",
        source_revision="policy-revision-1",
        content_hash=contribution_content_hash("prompt", body),
        body=body,
        content_length=len(canonical_json_bytes(body)),
        source_ordinal=0,
    )

    saver.register_context_contribution(
        SESSION_ID, thread, contribution, request_content=body,
    )
    draft = saver.compose_committed_context_plan(
        SESSION_ID, thread, plan_id="request-detail", tool_set=ToolSetSnapshot(selection_revision=sha256_jcs({'read_file': True}), tools=({'type': 'function', 'function': {'name': 'read_file'}},)),
    )
    draft = saver.create_context_plan(
        SESSION_ID, replace(draft, plan_creation_idempotency_key="request-detail:create"),
    ).draft
    snapshot = saver.seal_context_plan(
        SESSION_ID, thread, draft,
        wire_profile=None, wire_params=None, turn_id=str(accepted["turn_id"]),
        execution_id=str(accepted["initial_execution_id"]),
        provider_version="provider-v2", target_format="chat_completions",
        seal_idempotency_key="request-detail:seal",
    )
    assembly_id = snapshot.assembly_id
    plan = snapshot.as_sealed_plan()
    assert isinstance(plan, ContextRequestPlan)
    assert plan.plan_state == "sealed"
    assert [entry.plan_ordinal for entry in plan.selection] == list(
        range(len(plan.selection))
    )
    assert any(
        entry.selection_kind == "request_only"
        and entry.included
        and entry.detail_ref
        and entry.contribution_id == contribution.contribution_id
        for entry in plan.selection
    )
    first_messages, first_tools, first_losses = saver.project_context_plan_to_provider(
        SESSION_ID, thread, plan, target_format="chat_completions",
    )
    assert first_losses == ()
    assert [message.content for message in first_messages] == [
        [{"policy": "先读取工作区配置", "scope": "request"}],
        "请检查当前状态",
    ]
    assert first_tools == [{"type": "function", "function": {"name": "read_file"}}]

    restarted = RolloutCheckpointSaver(sessions_dir)
    restored = restarted.get_context_assembly(SESSION_ID, restarted._storage.storage.main_thread_id(SESSION_ID), assembly_id=assembly_id)
    restored_plan = restored.as_sealed_plan()
    messages, tools, losses = restarted.project_context_plan_to_provider(SESSION_ID, restarted._storage.storage.main_thread_id(SESSION_ID), restored_plan, target_format='chat_completions')
    assert restored_plan.selection == plan.selection
    assert [message.content for message in messages] == [
        message.content for message in first_messages
    ]
    assert tools == first_tools
    assert losses == ()
    history_messages = restarted.project_context_plan_to_history(SESSION_ID, restarted._storage.storage.main_thread_id(SESSION_ID), restored_plan)
    assert [message.content for message in history_messages] == ["请检查当前状态"]
    assert all(
        message.id != contribution.contribution_id for message in history_messages
    )


def test_protected_request_only_detail_projects_after_restart_with_injected_key(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(
        sessions_dir,
    )
    accepted = _accept(saver, SESSION_ID)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    body = {"secret_policy": "只允许 provider 使用"}
    contribution = ContextContribution(
        contribution_id="protected-policy-1",
        source_kind="workspace_secret",
        source_revision="protected-policy-revision-1",
        content_hash=contribution_content_hash("prompt", body),
        body=body,
        content_length=len(canonical_json_bytes(body)),
        visibility="private",
        protection="protected",
        source_ordinal=0,
    )

    saver.register_context_contribution(
        SESSION_ID, thread, contribution, request_content=body,
    )
    draft = saver.compose_committed_context_plan(
        SESSION_ID, thread, plan_id="protected-detail", tool_set=EMPTY_TOOL_SET,
    )
    draft = saver.create_context_plan(
        SESSION_ID, replace(draft, plan_creation_idempotency_key="protected-detail:create"),
    ).draft
    snapshot = saver.seal_context_plan(
        SESSION_ID, thread, draft,
        wire_profile=None, wire_params=None, turn_id=str(accepted["turn_id"]),
        execution_id=str(accepted["initial_execution_id"]),
        provider_version="provider-v2", target_format="chat_completions",
        seal_idempotency_key="protected-detail:seal",
    )
    plan = snapshot.as_sealed_plan()
    assert isinstance(plan, ContextRequestPlan)
    protected_entries = [
        entry
        for entry in plan.selection
        if entry.ref.ref_id == contribution.contribution_id
    ]
    assert len(protected_entries) == 1
    assert protected_entries[0].protection == "protected"
    assert protected_entries[0].detail_ref is not None

    restarted = RolloutCheckpointSaver(
        sessions_dir,
    )
    restored = restarted.get_context_assembly(SESSION_ID, restarted._storage.storage.main_thread_id(SESSION_ID), assembly_id=snapshot.assembly_id)
    restored_plan = restored.as_sealed_plan()
    messages, _, losses = restarted.project_context_plan_to_provider(SESSION_ID, restarted._storage.storage.main_thread_id(SESSION_ID), restored_plan, target_format='chat_completions')
    assert losses == ()
    assert [message.content for message in messages] == [
        [body],
        "请检查当前状态",
    ]
    assert (
        restarted.read_context_plan_detail(SESSION_ID, restarted._storage.storage.main_thread_id(SESSION_ID), detail_ref=protected_entries[0].detail_ref, include_sensitive=True)["detail"]
        == body
    )


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("context_assemblies", "status", 1),
        ("context_assemblies", "history_view_revision", -1),
        ("context_assembly_selections", "content_length", -1),
    ],
)
def test_sealed_assembly_restore_rejects_coerced_sqlite_manifest_values(frozen_provider_activation,
    frozen_provider_wire, tmp_path: Path,
    session_bundle_factory,
    execution_scope,
    table: str,
    column: str,
    value: object,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    with execution_scope(saver, accepted) as (thread, manager):
        prepared = saver.prepare_context_for_provider(
            SESSION_ID, thread, turn_id=str(accepted["turn_id"]),
            execution_id=str(accepted["initial_execution_id"]),
            plan_creation_idempotency_key="corrupt-manifest:create",
            seal_idempotency_key="corrupt-manifest:seal",
            context_source_manager=manager,
            tool_set_supplier=lambda: EMPTY_TOOL_SET,
            **frozen_provider_wire("provider-v2", "chat_completions"),
            **frozen_provider_activation(saver, plan_creation_idempotency_key='corrupt-manifest:create'),
        )
    assembly_id = str(prepared["assembly_id"])
    where = "assembly_id = ?"
    parameters: tuple[object, ...] = (value, assembly_id)
    if table == "context_assembly_selections":
        where = "assembly_id = ? AND plan_ordinal = 0"
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        mutate_seal_projection(connection,
            f"UPDATE {table} SET {column} = ? WHERE {where}",
            parameters,
        )
        connection.commit()

    expected = ItemSchemaError if column == "content_length" else (RuntimeError, TypeError)
    with pytest.raises(expected, match="ContextRef.content_length" if column == "content_length" else "manifest"):
        saver.get_context_assembly(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID), assembly_id=assembly_id)


def test_sealed_assembly_restore_rejects_missing_detail_manifest(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    body = {"policy": "只能在本次请求使用"}
    contribution = ContextContribution(
        contribution_id="restore-detail-missing",
        source_kind="workspace_policy",
        source_revision="restore-detail-revision",
        content_hash=contribution_content_hash("prompt", body),
        body=body,
        content_length=len(canonical_json_bytes(body)),
        source_ordinal=0,
    )
    saver.register_context_contribution(
        SESSION_ID, thread, contribution, request_content=body,
    )
    draft = saver.compose_committed_context_plan(
        SESSION_ID, thread, plan_id="missing-detail", tool_set=EMPTY_TOOL_SET,
    )
    draft = saver.create_context_plan(
        SESSION_ID, replace(draft, plan_creation_idempotency_key="missing-detail:create"),
    ).draft
    snapshot = saver.seal_context_plan(
        SESSION_ID, thread, draft,
        wire_profile=None, wire_params=None, turn_id=str(accepted["turn_id"]),
        execution_id=str(accepted["initial_execution_id"]),
        provider_version="provider-v2", target_format="chat_completions",
        seal_idempotency_key="missing-detail:seal",
    )
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        connection.execute(
            "DELETE FROM context_plan_details WHERE assembly_id = ?",
            (snapshot.assembly_id,),
        )
        connection.commit()

    with pytest.raises(RuntimeError, match="detail-unavailable"):
        saver.get_context_assembly(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID), assembly_id=str(snapshot.assembly_id))


def test_canonical_read_uses_context_owner_for_model_namespace_without_mutation(
    tmp_path: Path,
    session_bundle_factory,
) -> None:
    """模型子 namespace 读同一 context owner，查询不能补建或隐藏真实损坏。"""
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    _accept(saver, SESSION_ID)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    database = _rollout_db(sessions_dir, SESSION_ID)
    before = database.read_bytes()
    with sqlite3.connect(database) as connection:
        namespaces_before = connection.execute(
            "SELECT checkpoint_ns FROM checkpoint_namespace_state ORDER BY checkpoint_ns"
        ).fetchall()

    items = saver.read_canonical_items(SESSION_ID, thread, checkpoint_ns="model:provider-call")
    assert [(item.item_id, item.payload) for item in items] == [("item-user-1", "请检查当前状态")]
    with pytest.raises(RuntimeError, match="namespace 状态缺失"):
        saver.read_canonical_items(SESSION_ID, thread, checkpoint_ns="named-owner")
    with sqlite3.connect(database) as connection:
        namespaces_after = connection.execute(
            "SELECT checkpoint_ns FROM checkpoint_namespace_state ORDER BY checkpoint_ns"
        ).fetchall()
    assert namespaces_after == namespaces_before == [("",)]
    assert database.read_bytes() == before

    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM checkpoint_namespace_state WHERE checkpoint_ns = ''")
    with pytest.raises(RuntimeError, match="namespace 状态缺失"):
        saver.read_canonical_items(SESSION_ID, thread, checkpoint_ns="model:provider-call")


@pytest.mark.asyncio
async def test_post_commit_tool_observer_failure_keeps_result_and_converges_execution(
    frozen_provider_activation,
    frozen_provider_wire,
    request: pytest.FixtureRequest,
    session_bundle_factory,
    execution_scope,
) -> None:
    """真实工具结果已提交后 observer 抛错，失败收口不得重写 canonical item。"""

    class PostCommitObserverFailure(RuntimeError):
        pass

    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace_root = prepare_test_workspace(
        workspace_root=context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(),
    )
    sessions_dir = workspace_root / ".bkyd" / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    admission = saver.execution_admission_for_job(
        SESSION_ID, thread_id=thread, job_id=str(accepted["job_id"]),
    )
    resolver = get_session_path_resolver(sessions_dir)
    stream_store = MessageStreamStore(path_resolver=resolver)
    writer = await stream_store.open(
        session_id=SESSION_ID,
        thread_id=thread,
        turn_id="turn-user-1",
        job_id="job-user-1",
    )
    model_call_id = str(uuid4())
    tool_execution_id = "tool-execution-post-commit"
    result_text = "Saver 中已提交的工具结果"
    observer_error = PostCommitObserverFailure("commit observer failed after append")
    observer_results: list[dict[str, object]] = []
    observer_failures = 0

    def observe_committed_items(
        session_id: str,
        observed_thread_id: str,
        items: Sequence[CanonicalItemRecord],
    ) -> None:
        nonlocal observer_failures
        for item in items:
            if item.semantic_kind != SemanticKind.TOOL_RESULT.value:
                continue
            persisted_items = saver._storage.storage.read_items(
                session_id,
                observed_thread_id,
                item_ids=(item.item_id,),
            )
            persisted_item = persisted_items[0] if len(persisted_items) == 1 else None
            observer_results.append(
                {
                    "item_id": item.item_id,
                    "persisted": persisted_item is not None,
                    "same_item_id": (
                        persisted_item is not None and persisted_item.item_id == item.item_id
                    ),
                    "same_payload": (
                        persisted_item is not None and persisted_item.payload == item.payload
                    ),
                    "same_item_sequence": (
                        persisted_item is not None
                        and persisted_item.item_sequence == item.item_sequence
                    ),
                    "content": (
                        persisted_item.payload["content"] if persisted_item else None
                    ),
                    "item_sequence": (
                        persisted_item.item_sequence if persisted_item else None
                    ),
                }
            )
            observer_failures += 1
            if observer_failures == 1:
                raise observer_error

    canonical_sink = CanonicalItemSink(
        saver,
        session_id=SESSION_ID,
        thread_id=thread,
        checkpoint_ns="",
        committed_item_observer=observe_committed_items,
    )
    model_calls = ExecutionModelCallAdapter(
        checkpointer=saver,
        session_id=SESSION_ID,
        thread_id=thread,
        job_id=str(accepted["job_id"]),
        checkpoint_ns="",
    )
    runtime = MessageStreamRuntime(
        writer,
        canonical_item_sink=canonical_sink.append,
        tool_result_sink=canonical_sink.complete_tool_result,
        canonical_turn_id="turn-user-1",
        model_call_registrar=model_calls.register,
        model_call_outcome_sink=model_calls.update_outcome,
    )
    published: list[tuple[str, dict[str, object]]] = []
    settlement_error: Exception | None = None
    primary_error: Exception | None = None

    async def publish(event_type: str, payload: dict[str, object]) -> None:
        published.append((event_type, payload))

    with execution_scope(saver, accepted) as (thread, manager):
        saver.prepare_context_for_provider(
            SESSION_ID,
            thread,
            turn_id="turn-user-1",
            execution_id=str(accepted["initial_execution_id"]),
            plan_creation_idempotency_key="post-commit-failure:create",
            seal_idempotency_key="post-commit-failure:seal",
            context_source_manager=manager,
            tool_set_supplier=lambda: EMPTY_TOOL_SET,
            **frozen_provider_wire("test-provider", "chat_completions"),
            **frozen_provider_activation(
                saver,
                plan_creation_idempotency_key="post-commit-failure:create",
                model_call_id=model_call_id,
            ),
        )
        await runtime.start_model(model_call_id, "test-provider")
        await runtime.accept_message_chunk(
            AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {
                        "index": 0,
                        "id": "provider-call-post-commit",
                        "name": "read_fixture",
                        "args": '{"path":"test.md"}',
                    }
                ]
            )
        )
        await runtime.prepare_tool_execution(model_call_id)
        tool_call_id = runtime.claim_tool_call_id(model_call_id, "provider-call-post-commit")
        assert tool_call_id is not None
        await runtime.start_tool(
            tool_execution_id=tool_execution_id,
            tool_call_id=tool_call_id,
            tool_name="read_fixture",
        )
        try:
            await runtime.complete_tool(
                tool_execution_id=tool_execution_id,
                tool_call_id=tool_call_id,
                tool_name="read_fixture",
                status="succeeded",
                result=result_text,
                outcome="success",
            )
        except RuntimeError as error:
            primary_error = error
            try:
                await handle_execution_failure(
                    error=error,
                    interrupt_state=SimpleNamespace(tool_name="read_fixture"),
                    message_stream_runtime=runtime,
                    message_stream_writer=writer,
                    checkpointer=saver,
                    session_id=SESSION_ID,
                    thread_id=thread,
                    job_id=str(accepted["job_id"]),
                    admission=admission,
                    checkpoint_ns="",
                    publish=publish,
                    logger=logging.getLogger(__name__),
                )
            except RuntimeError as cleanup_error:
                settlement_error = cleanup_error

    result_items = [
        item
        for item in saver._storage.storage.read_items(SESSION_ID, thread)
        if item.semantic_kind == SemanticKind.TOOL_RESULT.value
    ]
    with sqlite3.connect(_rollout_db(sessions_dir, SESSION_ID)) as connection:
        result_row_count = connection.execute(
            "SELECT COUNT(*) FROM item_catalog WHERE semantic_kind = 'tool_result'"
        ).fetchone()[0]
        turn_status = connection.execute(
            "SELECT status FROM turn_records WHERE turn_id = ?",
            ("turn-user-1",),
        ).fetchone()[0]
        execution_outcome = connection.execute(
            "SELECT outcome FROM executions WHERE execution_id = ?",
            (accepted["initial_execution_id"],),
        ).fetchone()[0]
        model_call = connection.execute(
            "SELECT outcome, dispatch_state FROM model_calls WHERE model_call_id = ?",
            (model_call_id,),
        ).fetchone()
    stream_state = await stream_store.get_state(writer.turn_stream_id)
    stream_events = await stream_store.list_events(
        session_id=SESSION_ID,
        turn_stream_id=writer.turn_stream_id,
    )
    actual = {
        "observer_confirmed_commit": observer_results,
        "observer_failure_count": observer_failures,
        "primary_error_is_injected": primary_error is observer_error,
        "settlement_error": (
            {
                "type": type(settlement_error).__name__,
                "message": str(settlement_error),
            }
            if settlement_error is not None
            else None
        ),
        "canonical_result_count": result_row_count,
        "canonical_results": [
            {
                "item_id": item.item_id,
                "status": item.status,
                "turn_id": item.turn_id,
                "turn_scope": item.turn_scope,
                "model_call_id": item.projection_identity.model_call_id,
                "producer_kind": item.producer_ref["producer_kind"],
                "producer_id": item.producer_ref["producer_id"],
                "producer_invocation_id": item.producer_ref["invocation_id"],
                "content": item.payload["content"],
                "tool_call_id": item.payload["tool_call_id"],
                "tool_invocation_id": item.payload["tool_invocation_id"],
                "tool_attempt_id": item.payload["tool_attempt_id"],
                "result_id": item.payload["result_id"],
                "name": item.payload["name"],
                "outcome": item.payload["tool_outcome"],
                "execution_confirmed": item.payload["execution_confirmed"],
                "item_sequence": item.item_sequence,
            }
            for item in result_items
        ],
        "turn_status": turn_status,
        "execution_outcome": execution_outcome,
        "model_call": model_call,
        "stream": {
            "status": stream_state["stream_status"],
            "agent_loop_status": stream_state["agent_loop_status"],
            "failure_code": (stream_state["failure"] or {}).get("code"),
            "resumable": stream_state["resumable"],
        },
        "tool_completed_events": [
            {
                "status": event["payload"].get("status"),
                "result": event["payload"].get("result"),
            }
            for event in stream_events
            if event["type"] == "tool.completed"
        ],
        "published": published,
    }
    expected_item_id = f"item-{tool_execution_id}-result-{tool_call_id}"
    expected = {
        "observer_confirmed_commit": [
            {
                "item_id": expected_item_id,
                "persisted": True,
                "same_item_id": True,
                "same_payload": True,
                "same_item_sequence": True,
                "content": result_text,
                "item_sequence": result_items[0].item_sequence if result_items else None,
            }
        ],
        "observer_failure_count": 1,
        "primary_error_is_injected": True,
        "settlement_error": None,
        "canonical_result_count": 1,
        "canonical_results": [
            {
                "item_id": expected_item_id,
                "status": "completed",
                "turn_id": "turn-user-1",
                "turn_scope": "turn_member",
                "model_call_id": model_call_id,
                "producer_kind": "tool",
                "producer_id": tool_execution_id,
                "producer_invocation_id": model_call_id,
                "content": result_text,
                "tool_call_id": tool_call_id,
                "tool_invocation_id": f"tool-invocation:{model_call_id}:provider-call-post-commit",
                "tool_attempt_id": tool_execution_id,
                "result_id": tool_execution_id,
                "name": "read_fixture",
                "outcome": "success",
                "execution_confirmed": True,
                "item_sequence": result_items[0].item_sequence if result_items else None,
            }
        ],
        "turn_status": "failed",
        "execution_outcome": "failed",
        "model_call": ("failed", "failed"),
        "stream": {
            "status": "failed",
            "agent_loop_status": "failed",
            "failure_code": "execution_error",
            "resumable": False,
        },
        "tool_completed_events": [{"status": "completed", "result": result_text}],
        "published": [
            (
                EventType.ERROR,
                {"error": str(observer_error), "phase": "agent_execution"},
            )
        ],
    }
    print("TC001_ACTUAL=" + json.dumps(actual, ensure_ascii=False, default=str))
    assert actual == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "completed_empty", "cancelled", "interrupted"])
async def test_committed_result_survives_startup_before_stream_closure(
    tmp_path: Path, session_bundle_factory, outcome: str, execution_scope,
    frozen_provider_activation, frozen_provider_wire, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实启动恢复只镜像已提交终态，不创建 Job、重放执行或追加失联 Trace。"""
    from unittest.mock import AsyncMock

    from app.schemas.event import JobCompletedEvent, JobCompletedPayload
    from app.schemas.internal_v2.turn import TurnHistoryLoadRequest
    from app.services.infrastructure.session_trace.store import TraceEventStore
    from app.services.infrastructure.session_trace.trace_database import TraceDatabase
    from app.services.orchestration.execution_queue import ExecutionQueueService
    from app.services.orchestration.workspace_runtime_lifecycle import (
        WorkspaceRuntimeLifecycleService,
    )

    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    if outcome == "completed_empty":
        _register_provider_model_call(saver, accepted, execution_scope, frozen_provider_activation,
            frozen_provider_wire, key="startup-completed")
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    admission = saver.execution_admission(SESSION_ID, thread_id=thread, execution_id="execution-user-1")
    resolver = get_session_path_resolver(sessions_dir)
    store = MessageStreamStore(path_resolver=resolver)
    writer = await store.open(session_id=SESSION_ID, thread_id=thread, turn_id="turn-user-1", job_id="job-user-1")
    failure = {"code": "execution_error", "message": "工具配置校验失败", "details": {"stage": "agent_execution"}} if outcome == "failed" else None
    # 原提交之后、Job/stream 收尾之前发生进程中断。
    commit_id = saver.converge_execution(SESSION_ID, thread_id=thread, turn_id="turn-user-1",
        execution_id="execution-user-1", outcome=outcome, turn_status=outcome, failure=failure)
    if outcome == "completed_empty":
        # 取消意图晚于原成功提交；恢复不得把成功镜像成 interrupted。
        await writer.commit("interrupt.requested", {"interrupt_request_id": "late-interrupt", "reason": "user_requested"})
    terminal = saver.execution_terminal_result(admission)
    assert terminal is not None and terminal.commit_id == commit_id and terminal.failure == failure
    restarted = RolloutCheckpointSaver(sessions_dir)
    cold = MessageStreamStore(path_resolver=resolver)
    trace = TraceEventStore(sessions_dir=sessions_dir)
    history_size = 2048 if outcome == "failed" else 0
    if history_size:
        history = TraceDatabase(resolver.resolve_session_node(SESSION_ID) / "logs" / "traces" / "trace.sqlite")
        try:
            for index in range(history_size):
                history.append(JobCompletedEvent(
                    event_id=f"evt_history_{index}", job_id=f"job_history_{index}", agent_id="default",
                    timestamp=datetime.now(UTC),
                    payload=JobCompletedPayload(session_id=SESSION_ID, result="历史诊断" * 128),
                ))
        finally:
            history.close()
    jobs = SimpleNamespace(restore_paused_threads=lambda _pauses: None, restore_active_job=AsyncMock())
    inspector = AsyncMock(side_effect=AssertionError("已提交终态不得读取或恢复 checkpoint"))
    queue = ExecutionQueueService(sessions_dir=sessions_dir, owner=restarted,
        input_reader=lambda _reference: pytest.fail("已提交执行不得重读输入"))
    runtime = WorkspaceRuntimeLifecycleService(
        workspace_id="00000000-0000-4000-8000-000000000001", job_service=jobs,
        background_task_registry=SimpleNamespace(), trace_event_store=trace, message_stream_store=cold,
        terminal_status_writer=restarted, pending_tool_checkpoint_id=inspector,
        execution_queue_service=queue,
    )
    body_reads = 0
    queue_reads = []
    connect = TraceDatabase._connect
    read_queue = queue._snapshots

    def authorize(action, table, column, _database, _trigger):
        nonlocal body_reads
        if action == sqlite3.SQLITE_READ and table == "trace_events" and column == "raw":
            body_reads += 1
        return sqlite3.SQLITE_OK

    def observe_connection(database, *, write):
        connection = connect(database, write=write)
        if connection is not None:
            connection.set_authorizer(authorize)
        return connection

    def observe_queue(*args, **kwargs):
        snapshots = read_queue(*args, **kwargs)
        queue_reads.append((len(snapshots), sum(len(snapshot.records) for _, snapshot in snapshots)))
        return snapshots

    with monkeypatch.context() as observe:
        observe.setattr(TraceDatabase, "_connect", observe_connection)
        observe.setattr(queue, "_snapshots", observe_queue)
        assert await runtime.reconcile_stale_executions(SESSION_ID, thread) == 1
    assert body_reads == 0
    assert queue_reads == [(1, 0)]
    print("STARTUP_READS=" + json.dumps({
        "outcome": outcome, "trace_history_events": history_size, "trace_body_queries": body_reads,
        "queue_snapshots": queue_reads[0][0], "active_queue_records": queue_reads[0][1],
        "terminal_commit_id": commit_id,
    }))
    await cold.open_existing(session_id=SESSION_ID, thread_id=thread, turn_id="turn-user-1")
    state = await cold.get_state(writer.turn_stream_id)
    assert state["terminal_commit_id"] == commit_id
    assert state["terminal_outcome"] == outcome
    assert state["stream_status"] == ("completed" if outcome == "completed_empty" else "failed" if outcome == "failed" else "interrupted")
    if failure is not None:
        assert {key: state["failure"][key] for key in failure} == failure
    assert len(trace.read_events(SESSION_ID)) == history_size
    jobs.restore_active_job.assert_not_awaited()
    inspector.assert_not_awaited()
    before = await cold.list_events(session_id=SESSION_ID, turn_stream_id=writer.turn_stream_id)
    assert await runtime.reconcile_stale_executions(SESSION_ID, thread) == 0
    await cold.open_existing(session_id=SESSION_ID, thread_id=thread, turn_id="turn-user-1")
    assert await cold.list_events(session_id=SESSION_ID, turn_stream_id=writer.turn_stream_id) == before
    page = restarted.load_history(SESSION_ID, thread, TurnHistoryLoadRequest(turn_ids=[str(accepted["turn_id"])]))
    assert page.items[0].activity_stats.item_count == 0
    assert (page.items[0].failure.model_dump(exclude_none=True) if page.items[0].failure else None) == failure


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed_empty", "failed", "cancelled", "interrupted"])
@pytest.mark.parametrize("canonical_mirror", [False, True])
async def test_startup_preserves_already_closed_streams(
    tmp_path: Path, session_bundle_factory, outcome: str, canonical_mirror: bool,
    execution_scope, frozen_provider_activation, frozen_provider_wire,
) -> None:
    """闭合事件不因缺少或已持有 canonical 镜像身份而在重启时重复追加。"""
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    if outcome == "completed_empty":
        _register_provider_model_call(saver, accepted, execution_scope, frozen_provider_activation,
            frozen_provider_wire, key="closed-stream")
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    admission = saver.execution_admission(SESSION_ID, thread_id=thread, execution_id="execution-user-1")
    resolver = get_session_path_resolver(sessions_dir)
    store = MessageStreamStore(path_resolver=resolver)
    writer = await store.open(session_id=SESSION_ID, thread_id=thread, turn_id="turn-user-1", job_id="job-user-1")
    failure = {"code": "execution_error", "message": "执行失败"} if outcome == "failed" else None
    saver.converge_execution(SESSION_ID, thread_id=thread, turn_id="turn-user-1",
        execution_id=admission.execution_id, outcome=outcome, turn_status=outcome, failure=failure)
    if canonical_mirror:
        await writer.close_from_execution(saver, admission)
    elif outcome == "completed_empty":
        await writer.commit("stream.completed", {"status": "completed"})
    elif outcome == "failed":
        await writer.commit("stream.failed", failure)
    else:
        await writer.commit("stream.interrupted", {"status": "interrupted"})
    events = await store.list_events(session_id=SESSION_ID, turn_stream_id=writer.turn_stream_id)
    stream_path = resolver.resolve_session_node(SESSION_ID) / "message_streams" / f"{writer.turn_stream_id}.jsonl"
    assert not stream_path.exists()
    cold = MessageStreamStore(path_resolver=resolver)
    for _ in range(2):
        assert await cold.reconcile_thread(SESSION_ID, thread, terminal_status_writer=saver) == 0
        assert cold._states == {} and cold._event_ids == {}
        assert not stream_path.exists()
    await cold.open_existing(session_id=SESSION_ID, thread_id=thread, turn_id="turn-user-1")
    recovered = await cold.list_events(session_id=SESSION_ID, turn_stream_id=writer.turn_stream_id)
    assert len(recovered) == 1
    assert recovered[0]["event_id"] == events[-1]["event_id"]
    assert recovered[0]["payload"] == events[-1]["payload"]


@pytest.mark.asyncio
async def test_lost_mirror_accepts_only_new_committed_control_correction(
    tmp_path: Path, session_bundle_factory,
) -> None:
    from dataclasses import replace

    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    _accept(saver, SESSION_ID)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    admission = saver.execution_admission(SESSION_ID, thread_id=thread, execution_id="execution-user-1")
    store = MessageStreamStore(path_resolver=get_session_path_resolver(sessions_dir))
    writer = await store.open(session_id=SESSION_ID, thread_id=thread, turn_id="turn-user-1", job_id="job-user-1")
    saver.mark_execution_lost(SESSION_ID, thread_id=thread, turn_id="turn-user-1", execution_id=admission.execution_id,
        failure={"code": "execution_lost", "message": "原执行丢失"})
    lost = saver.execution_terminal_result(admission)
    assert lost is not None
    first = await store.mirror_terminal_result(writer.turn_stream_id, admission, lost)
    frozen = await store.get_state(writer.turn_stream_id)
    with pytest.raises(MessageStreamError, match="event_id"):
        await store.mirror_terminal_result(writer.turn_stream_id, admission, replace(lost, failure={"code": "execution_lost", "message": "冲突内容"}))
    saver.converge_execution(SESSION_ID, thread_id=thread, turn_id="turn-user-1", execution_id=admission.execution_id,
        outcome="cancelled", turn_status="cancelled")
    corrected = saver.execution_terminal_result(admission)
    assert corrected is not None and corrected.commit_id > lost.commit_id
    # 原进程在修正提交后、展示交付前退出。新实例只能依靠持久登记发现这条义务。
    store = MessageStreamStore(path_resolver=get_session_path_resolver(sessions_dir))
    assert await store.has_unfinished_streams(SESSION_ID, thread)
    assert await store.reconcile_thread(SESSION_ID, thread, terminal_status_writer=saver) == 1
    assert not await store.has_unfinished_streams(SESSION_ID, thread)
    assert await store.reconcile_thread(SESSION_ID, thread, terminal_status_writer=saver) == 0
    await store.open_existing(session_id=SESSION_ID, thread_id=thread, turn_id="turn-user-1")
    second = await store.mirror_terminal_result(writer.turn_stream_id, admission, corrected)
    assert first["event_id"] != second["event_id"]
    current = await store.get_state(writer.turn_stream_id)
    assert current["stream_status"] == "interrupted" and "failure" not in current
    assert frozen["stream_status"] == "failed" and frozen["failure"]["message"] == "原执行丢失"
    assert await store.mirror_terminal_result(writer.turn_stream_id, admission, corrected) == second


def test_resumed_execution_does_not_inherit_previous_terminal_failure(tmp_path: Path, session_bundle_factory) -> None:
    from app.schemas.internal_v2.turn import TurnHistoryLoadRequest

    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions_dir)
    accepted = _accept(saver, SESSION_ID)
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    original = saver.execution_admission(SESSION_ID, thread_id=thread, execution_id="execution-user-1")
    saver.mark_execution_lost(SESSION_ID, thread_id=thread, turn_id="turn-user-1", execution_id=original.execution_id,
        failure={"code": "execution_lost", "message": "保留原执行失败原因"})
    request = TurnHistoryLoadRequest(turn_ids=[str(accepted["turn_id"])])
    frozen = saver.load_history(SESSION_ID, thread, request).items[0]
    assert frozen.failure is not None and frozen.failure.message == "保留原执行失败原因"
    resumed = saver.resume_turn(SESSION_ID, thread_id=thread, turn_id="turn-user-1", job_id="job-resumed")
    active = saver.load_history(SESSION_ID, thread, request).items[0]
    assert active.status.value == "running" and active.failure is None
    saver.converge_execution(SESSION_ID, thread_id=thread, turn_id="turn-user-1",
        execution_id=str(resumed["execution_id"]), outcome="completed_empty", turn_status="completed_empty")
    completed = saver.load_history(SESSION_ID, thread, request).items[0]
    assert completed.status.value == "completed" and completed.failure is None
    assert frozen.failure.message == "保留原执行失败原因"
    assert saver.execution_terminal_result(original).failure["message"] == "保留原执行失败原因"
