"""执行 admission 的 SQLite owner 合同。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.core.execution_admission_context import execution_admission_scope
from app.core.path_utils import get_session_path_resolver
from app.core.session_control_store import SessionControlStore
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.enums import PayloadKind
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    InternalExecutionIntent,
    internal_execution_request_preimage,
)
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.domain.itemized.hashing import content_hash, sha256_jcs
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ItemProvenanceRelation,
    ProjectionPartRef,
)
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import CanonicalItemRecord, InternalDisplayProvenance
from app.domain.itemized.runtime_wakeup import RuntimeExecutionWakeup
from app.domain.itemized.serde.runtime import (
    execution_record_from_dict,
    execution_record_to_dict,
)
from app.prompting.factory import PromptSection, internal_message_factory
from app.services.business.runtime_reminder import (
    submit_runtime_reminder,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)

SESSION_ID = "ses_019c3dbcb2f6749b85bed7b51dfe889d"


@pytest.fixture
def saver(tmp_path: Path, session_bundle_factory) -> RolloutCheckpointSaver:
    session_bundle_factory(tmp_path, SESSION_ID)
    return RolloutCheckpointSaver(sessions_dir=tmp_path)


def _internal_notice(message_id: str, *, control: str = "任务已完成") -> HumanMessage:
    prepared = internal_message_factory.build(
        kind="generated_session_result",
        control=control,
        sections=(
            PromptSection("control_context", {"source": "test"}),
            PromptSection("generated_session_result", "内部结果"),
        ),
        display_content="内部任务已经完成。",
    )
    return HumanMessage(
        content=prepared.content,
        id=message_id,
        response_metadata={
            "message_id": message_id,
            "created_at": "2026-10-04T12:00:00+00:00",
            "message_metadata": prepared.metadata,
        },
    )


@pytest.mark.parametrize("invalid_input,error", [
    ("missing_metadata", "缺少 structured_prompt metadata"),
    ("missing_version", "schema version: None"),
    ("bare_content", "不是合法标记结构"),
])
def test_internal_admission_rejects_unregistered_input_before_publishing(
    saver: RolloutCheckpointSaver, invalid_input: str, error: str,
) -> None:
    thread_id = saver._storage.storage.main_thread_id(SESSION_ID)
    intent = InternalExecutionIntent(message_id="msg-invalid", execution_id="exe-invalid",
                                     admission_idempotency_key="admission-invalid")
    message = _internal_notice(intent.message_id)
    if invalid_input == "missing_metadata":
        message.response_metadata.pop("message_metadata")
        message.response_metadata["internal"] = True
    elif invalid_input == "missing_version":
        message.response_metadata["message_metadata"].pop("structured_prompt_schema_version")
    else:
        message.content = "未封装的新内部正文"
    with pytest.raises(ValueError, match=error):
        saver.admit_internal_execution(
            SESSION_ID, thread_id=thread_id, job_id="job-invalid", intent=intent, message=message,
        )
    # 同一身份随后可正确准入，非法输入没有抢占幂等键或发布 notice。
    accepted = saver.admit_internal_execution(
        SESSION_ID, thread_id=thread_id, job_id="job-valid", intent=intent,
        message=_internal_notice(intent.message_id),
    )
    assert accepted.job_id == "job-valid"
    stored, = saver._storage.storage.read_items(SESSION_ID, thread_id, item_ids=(intent.notice_item_id,))
    assert stored.payload["prompt"] == _internal_notice(intent.message_id).content


@pytest.fixture
def notice_turn_factory(saver: RolloutCheckpointSaver) -> Callable[[str], ExecutionAdmission]:
    def accept(suffix: str) -> ExecutionAdmission:
        thread_id = saver._storage.storage.main_thread_id(SESSION_ID)
        accepted = saver.accept_turn(
            SESSION_ID, thread_id=thread_id,
            accepted_ingress_id=f"ingress-notice-{suffix}",
            acceptance_idempotency_key=f"acceptance-notice-{suffix}",
            job_id=f"job-notice-{suffix}", admission_idempotency_key=f"admission-notice-{suffix}",
            root_item_id=f"item-root-notice-{suffix}", payload=f"真实用户输入 {suffix}",
        )
        execution_id = accepted["initial_execution_id"]
        assert isinstance(execution_id, str)
        return saver.execution_admission(
            SESSION_ID, thread_id=thread_id, execution_id=execution_id,
        )
    return accept


@pytest.mark.parametrize("timing", ["prior_before_acceptance", "prior_after_acceptance", "current_after_acceptance"])
def test_committed_context_preserves_acceptance_cut_and_internal_owner(
    saver: RolloutCheckpointSaver,
    notice_turn_factory: Callable[[str], ExecutionAdmission],
    timing: str,
) -> None:
    previous = notice_turn_factory("previous")
    thread_id = previous.thread_id
    kind = "empty_response_retry" if timing == "current_after_acceptance" else "job_timeout"
    source_id = f"checkpoint:{kind}:notice-fence"
    notice_id = f"item-{source_id}"
    if timing == "prior_before_acceptance":
        submit_runtime_reminder(
            checkpointer=saver, session_id=SESSION_ID, thread_id=thread_id,
            reminder="真实接纳游标前的来源", response_metadata={"source": kind},
            checkpoint_source=kind, event_identity="notice-fence", execution_id=previous.execution_id,
        )
    intent = InternalExecutionIntent(
        message_id="msg-notice-internal", execution_id="execution-notice-internal",
        admission_idempotency_key="admission-notice-internal",
    )
    saver.admit_internal_execution(
        SESSION_ID, thread_id=thread_id, job_id="job-notice-internal",
        intent=intent, message=_internal_notice(intent.message_id),
    )
    current = notice_turn_factory("current")
    if timing != "prior_before_acceptance":
        submit_runtime_reminder(
            checkpointer=saver, session_id=SESSION_ID, thread_id=thread_id,
            reminder="真实接纳游标后的来源", response_metadata={"source": kind},
            checkpoint_source=kind, event_identity="notice-fence",
            execution_id=current.execution_id if timing == "current_after_acceptance" else previous.execution_id,
        )
    stored, = saver._storage.storage.read_items(SESSION_ID, thread_id, item_ids=(notice_id,))
    original_hash = stored.content_hash
    # 先前执行的晚到通知到下一次真实 acceptance 才可见；当前请求仍沿原 cut。
    # 重试来源由真正的重试请求读取，不出现在通用执行上下文中。
    checks = [(current, {notice_id} if timing == "prior_before_acceptance" else set())]
    if timing == "prior_after_acceptance":
        checks.append((notice_turn_factory("following"), {notice_id}))
    tools = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
    for admission, expected_notices in checks:
        with (
            session_thread_owner_scope(MutationIntentOwner(SESSION_ID, thread_id), langgraph_thread_id=thread_id),
            execution_admission_scope(admission, langgraph_thread_id=thread_id),
        ):
            plan = saver.compose_committed_context_plan(
                SESSION_ID, thread_id, plan_id=f"notice-cut-{admission.execution_id}", tool_set=tools,
            )
        selected = {ref.ref_id for ref in plan.refs if ref.ref_type == "canonical_item"}
        assert {ref.ref_id for ref in plan.refs if ref.semantic_kind == "runtime_notice"} == expected_notices
        assert intent.notice_item_id not in selected
        expected_roots = {"item-root-notice-previous", "item-root-notice-current"}
        if admission is not current:
            expected_roots.add("item-root-notice-following")
        assert {ref.ref_id for ref in plan.refs if ref.semantic_kind == "user_input"} == expected_roots
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        restored, = cold._storage.storage.read_items(SESSION_ID, thread_id, item_ids=(notice_id,))
        assert restored.to_dict() == stored.to_dict() and restored.content_hash == original_hash


def test_terminal_pages_keep_first_end_order_when_control_correction_follows_another_execution(
    saver: RolloutCheckpointSaver,
) -> None:
    thread_id = saver._storage.storage._path_resolver.main_thread_id(SESSION_ID)
    with saver:
        for suffix in ("first", "second"):
            intent = InternalExecutionIntent(message_id=f"msg-{suffix}", execution_id=f"exe-{suffix}",
                                             admission_idempotency_key=f"completion-{suffix}")
            saver.admit_internal_execution(SESSION_ID, thread_id=thread_id, job_id=f"job-{suffix}",
                                            intent=intent, message=_internal_notice(intent.message_id))
        lost = saver.converge_execution(SESSION_ID, thread_id=thread_id, turn_id=None,
                                        execution_id="exe-first", outcome="execution_lost", turn_status=None)
        second = saver.converge_execution(SESSION_ID, thread_id=thread_id, turn_id=None,
                                          execution_id="exe-second", outcome="cancelled", turn_status=None)
        correction = saver.converge_execution(SESSION_ID, thread_id=thread_id, turn_id=None,
                                              execution_id="exe-first", outcome="cancelled", turn_status=None)
        assert lost < second < correction
        owner = saver._storage.executions
        first_page = owner.execution_completions(SESSION_ID, thread_id, after_commit_id=0, limit=1)
        first_event, = first_page.records
        assert (first_event.execution_id, first_event.outcome, first_event.commit_id) == ("exe-first", "cancelled", correction)
        assert first_event.cursor_commit_id == first_page.through_commit_id == lost
        second_page = owner.execution_completions(SESSION_ID, thread_id, after_commit_id=first_page.through_commit_id, limit=1)
        second_event, = second_page.records
        assert second_event.execution_id == "exe-second" and second_event.commit_id == second
        assert second_event.cursor_commit_id == second_page.through_commit_id == second
        final = owner.execution_completions(SESSION_ID, thread_id, after_commit_id=second_page.through_commit_id, limit=1)
        assert final.records == () and final.through_commit_id == correction
        # 已结束的执行不能因后续控制修正再次进入已有订阅。
        assert owner.execution_completions(SESSION_ID, thread_id, after_commit_id=lost, limit=1).records == (second_event,)


@pytest.mark.parametrize("timestamps", [
    ("2026-10-04T12:00:02+00:00", "2026-10-04T12:00:01+00:00"),
    ("2026-10-04T12:00:01+00:00", "2026-10-04T12:00:01+00:00"),
])
def test_pending_runtime_wakeups_keep_admission_order_after_restart(
    saver: RolloutCheckpointSaver, timestamps: tuple[str, str],
) -> None:
    resolver = saver._storage.storage._path_resolver
    thread_id = resolver.main_thread_id(SESSION_ID)
    accepted = []
    with saver, closing(SessionControlStore(resolver.resolve_session_node(SESSION_ID) / "session-control.sqlite")) as control:
        for suffix, created_at in zip(("z-first", "a-second"), timestamps, strict=True):
            intent = InternalExecutionIntent(
                message_id=f"msg-{suffix}", execution_id=f"execution-{suffix}",
                admission_idempotency_key=f"admission-{suffix}",
            )
            lease = control.create_or_get_lease(
                operation_kind="context_control", operation_identity=intent.admission_idempotency_key,
                preimage_hash=sha256_jcs({"identity": suffix}).rsplit(":", 1)[1],
                recovery_ref=intent.execution_id,
            )
            lease = control.mark_lease_settling(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token)
            wakeup = RuntimeExecutionWakeup(
                session_id=SESSION_ID, thread_id=thread_id, source_id=f"source-{suffix}",
                source_item_id=intent.notice_item_id, execution_id=intent.execution_id, job_id=f"job-{suffix}",
                admission_idempotency_key=intent.admission_idempotency_key, agent_id="default",
                message_created_at=created_at, gateway_id=None, request_id=None, lease_id=lease.lease_id,
                lifecycle_generation=lease.captured_lifecycle_generation, lease_fencing_token=lease.fencing_token,
            )
            message = _internal_notice(intent.message_id)
            message.response_metadata["created_at"] = created_at
            message.response_metadata["backyard_model_plan_id"] = "default"
            accepted.append(saver.commit_runtime_source_wakeup(
                wakeup, intent=intent, message=message, task_trigger="follow_up",
            ))
            control.settle_lease(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token, outcome="completed")
    sessions_dir = saver._storage.storage.sessions_dir
    with RolloutCheckpointSaver(sessions_dir=sessions_dir) as restarted:
        assert restarted.pending_runtime_wakeups(SESSION_ID, thread_id) == tuple(accepted)
        with restarted._storage.storage.read_connection(SESSION_ID, thread_id, "") as connection:
            cursors = [restarted._storage.executions.execution_admission_cursor(
                restarted.execution_admission(SESSION_ID, thread_id=thread_id, execution_id=wakeup.execution_id),
                connection=connection,
            ).commit_id for wakeup in accepted]
            assert cursors[0] < cursors[1]
        for wakeup in accepted:
            generation = restarted.claim_runtime_wakeup(wakeup)
            restarted.finish_runtime_wakeup(wakeup, dispatch_generation=generation, receipt={"started": True})
    with RolloutCheckpointSaver(sessions_dir=sessions_dir) as restarted:
        # dispatch generation/CAS 与 Job started 不能释放 canonical unknown owner。
        assert restarted.pending_runtime_wakeups(SESSION_ID, thread_id) == tuple(accepted)
        cancelled = accepted[0]
        admission = restarted.execution_admission(SESSION_ID, thread_id=thread_id, execution_id=cancelled.execution_id)
        restarted.converge_execution(
            SESSION_ID, thread_id=thread_id, turn_id=admission.turn_id, execution_id=cancelled.execution_id,
            outcome="cancelled", turn_status="cancelled",
        )
    with RolloutCheckpointSaver(sessions_dir=sessions_dir) as restarted:
        assert restarted.pending_runtime_wakeups(SESSION_ID, thread_id) == (accepted[1],)
        terminal = restarted.execution_queue_record(SESSION_ID, thread_id, cancelled.job_id)
        assert terminal.phase == "terminal" and terminal.outcome == "cancelled"
        remaining, = restarted.execution_queue_snapshot(SESSION_ID, thread_id).records
        assert remaining.cursor.admission.job_id == accepted[1].job_id
        assert remaining.cursor.commit_id == cursors[1]
        assert restarted.execution_progress(cancelled.session_id, cancelled.thread_id, job_id=cancelled.job_id,
                                             execution_id=cancelled.execution_id).outcome == "cancelled"
        progress = restarted.execution_progress(accepted[1].session_id, accepted[1].thread_id,
                                                job_id=accepted[1].job_id, execution_id=accepted[1].execution_id)
        assert progress.outcome == "unknown" and progress.total_tokens == 0
        with pytest.raises(RuntimeError, match="原准入 identity"):
            restarted.execution_progress(accepted[1].session_id, accepted[1].thread_id,
                                         job_id=accepted[1].job_id, execution_id="another-execution")


def test_old_turnless_wakeup_keeps_history_but_blocks_unsettled_queue_on_cold_start(
    saver: RolloutCheckpointSaver,
) -> None:
    storage = saver._storage.storage
    thread_id = storage.main_thread_id(SESSION_ID)
    intent = InternalExecutionIntent("old-message", "old-execution", "old-admission")
    message = _internal_notice(intent.message_id)
    created_at = message.response_metadata["created_at"]
    frozen = ExecutionQueueInput(intent, intent.message_id, "default", "default", "after_execution",
                                 None, None, created_at)
    admission = saver.admit_internal_execution(
        SESSION_ID, thread_id=thread_id, job_id="old-job", intent=intent, message=message, queue_input=frozen,
    )
    wakeup = RuntimeExecutionWakeup(
        session_id=SESSION_ID, thread_id=thread_id, source_id="old-source",
        source_item_id=intent.notice_item_id, execution_id=admission.execution_id, job_id=admission.job_id,
        admission_idempotency_key=admission.admission_idempotency_key, agent_id="default",
        message_created_at=created_at, gateway_id=None, request_id=None, lease_id="old-lease",
        lifecycle_generation=1, lease_fencing_token=1,
    )
    with closing(sqlite3.connect(storage.index_path(SESSION_ID, thread_id=thread_id))) as connection, connection:
        # 只补旧入口特有的 wakeup 行；队列、原执行和私有正文来自真实准入。
        connection.execute(
            "INSERT INTO runtime_execution_wakeups (session_id,thread_id,source_id,source_item_id,execution_id,"
            "job_id,admission_idempotency_key,agent_id,message_created_at,lease_id,lifecycle_generation,"
            "lease_fencing_token,queue_dispatch_policy,state,updated_at) VALUES ("
            ":session_id,:thread_id,:source_id,:source_item_id,:execution_id,:job_id,:admission_idempotency_key,"
            ":agent_id,:message_created_at,:lease_id,:lifecycle_generation,:lease_fencing_token,"
            ":queue_dispatch_policy,'pending',:message_created_at)", asdict(wakeup),
        )
    with RolloutCheckpointSaver(storage.sessions_dir) as cold:
        assert cold.runtime_wakeup_for_admission(SESSION_ID, thread_id, intent.admission_idempotency_key) == wakeup
        assert cold.runtime_wakeup_message(wakeup).content == message.content
        with pytest.raises(RuntimeError, match="旧无 Turn 运行时任务须在旧 runtime 结算后再升级"):
            cold.execution_queue_snapshot(SESSION_ID, thread_id, validate_inputs=True)
        assert cold.runtime_execution_outcome(SESSION_ID, thread_id, admission.execution_id) == "unknown"
    commit = saver.converge_execution(SESSION_ID, thread_id=thread_id, turn_id=None,
        execution_id=admission.execution_id, outcome="execution_lost", turn_status=None)
    with RolloutCheckpointSaver(storage.sessions_dir) as cold:
        assert cold.execution_queue_record(SESSION_ID, thread_id, admission.job_id).input == frozen
        result = cold.execution_terminal_result(admission)
        assert result is not None and result.commit_id == commit and result.outcome == "execution_lost"
        assert cold.runtime_wakeup_message(wakeup).content == message.content


def test_internal_admission_creates_turnless_execution_and_reuses_exact_identity(
    saver: RolloutCheckpointSaver,
) -> None:
    thread_id = get_session_path_resolver(saver._storage.storage.sessions_dir).main_thread_id(
        SESSION_ID
    )
    message = _internal_notice("msg-internal-admission")
    intent = InternalExecutionIntent(
        message_id="msg-internal-admission",
        execution_id="execution-internal-1",
        admission_idempotency_key="team-task:event-1",
    )
    expected_notice = saver._storage.storage._codec().items_for_message(
        message,
        item_sequence=1,
        message_id=intent.message_id,
        turn_id=None,
        execution_id=intent.execution_id,
        timestamp=message.response_metadata["created_at"],
    )[0]
    expected = ExecutionAdmission(
        session_id=SESSION_ID,
        thread_id=thread_id,
        execution_id="execution-internal-1",
        job_id="job-internal-1",
        admission_idempotency_key=intent.admission_idempotency_key,
        execution_origin="internal",
        turn_id=None,
    )

    first = saver.admit_internal_execution(
        SESSION_ID,
        thread_id=thread_id,
        job_id=expected.job_id,
        intent=intent,
        message=message,
    )
    repeated = saver.admit_internal_execution(
        SESSION_ID,
        thread_id=thread_id,
        job_id=expected.job_id,
        intent=intent,
        message=message,
    )

    assert first == repeated == expected
    assert asdict(first) == {
        "session_id": SESSION_ID, "thread_id": thread_id,
        "execution_id": expected.execution_id, "job_id": expected.job_id,
        "admission_idempotency_key": intent.admission_idempotency_key,
        "execution_origin": "internal", "turn_id": None,
    }
    assert saver.execution_admission(
        SESSION_ID,
        thread_id=thread_id,
        execution_id=expected.execution_id,
    ) == expected
    assert saver.execution_admission_for_job(
        SESSION_ID, thread_id=thread_id, job_id=expected.job_id
    ) == expected
    with sqlite3.connect(
        saver._storage.storage.index_path(SESSION_ID, thread_id=thread_id)
    ) as db:
        row = db.execute(
            "SELECT turn_id, accepted_ingress_id, execution_origin, job_id, "
            "admission_idempotency_key, admission_payload_hash "
            "FROM executions WHERE execution_id = ?",
            (expected.execution_id,),
        ).fetchone()
        db.row_factory = sqlite3.Row
        execution_row = dict(db.execute(
            "SELECT session_id, thread_id, execution_id, turn_id, attempt, outcome, "
            "resumed_from_execution_id FROM executions WHERE execution_id = ?",
            (expected.execution_id,),
        ).fetchone())
    execution = execution_record_from_dict(execution_row)
    assert execution.turn_id is None
    assert execution_record_to_dict(execution) == execution_row
    assert row == (
        None,
        None,
        "internal",
        expected.job_id,
        expected.admission_idempotency_key,
        sha256_jcs(internal_execution_request_preimage(
            session_id=SESSION_ID,
            thread_id=thread_id,
            execution_id=expected.execution_id,
            job_id=expected.job_id,
            admission_idempotency_key=expected.admission_idempotency_key,
            request_input={"kind": "runtime_notice", "payload": expected_notice.payload},
        )),
    )
    item = saver._storage.storage.read_items(
        SESSION_ID,
        thread_id,
        item_ids=(intent.notice_item_id,),
    )[0]
    assert item.item_id == intent.notice_item_id
    with sqlite3.connect(
        saver._storage.storage.index_path(SESSION_ID, thread_id=thread_id)
    ) as db:
        item_row = db.execute(
            "SELECT turn_id, turn_scope, execution_id FROM item_catalog "
            "WHERE item_id = ?",
            (intent.notice_item_id,),
        ).fetchone()
        membership = db.execute(
            "SELECT logical_item_ordinal, visible, source_kind "
            "FROM context_view_items "
            "WHERE item_id = ?",
            (intent.notice_item_id,),
        ).fetchone()
        notice_projection = db.execute(
            "SELECT message.message_id, message.turn_id, message.execution_id, "
            "message.visibility, message.message_sequence, meta.last_message_sequence "
            "FROM item_catalog AS item JOIN messages AS message "
            "ON message.jsonl_offset = item.jsonl_offset AND message.jsonl_length = item.jsonl_length "
            "JOIN storage_commits AS commit_record "
            "ON commit_record.commit_id = item.commit_id AND message.commit_id = commit_record.commit_id "
            "CROSS JOIN database_meta AS meta WHERE item.item_id = ?",
            (intent.notice_item_id,),
        ).fetchall()
    assert item_row == (None, "pending_next_turn", expected.execution_id)
    assert membership is not None and membership[0] >= 0
    assert membership[1:] == (1, "display_only")
    assert len(notice_projection) == 1
    projection = notice_projection[0]
    assert projection[:4] == (intent.message_id, None, expected.execution_id, "internal")
    assert projection[4] > 0
    assert projection[4] == projection[5]


def test_internal_admission_rejects_key_replay_with_changed_preimage(
    saver: RolloutCheckpointSaver,
) -> None:
    thread_id = get_session_path_resolver(saver._storage.storage.sessions_dir).main_thread_id(
        SESSION_ID
    )
    kwargs = {
        "thread_id": thread_id,
        "job_id": "job-internal-2",
    }
    intent = InternalExecutionIntent(
        message_id="msg-internal-admission-conflict",
        execution_id="execution-internal-2",
        admission_idempotency_key="team-task:event-2",
    )
    saver.admit_internal_execution(
        SESSION_ID,
        **kwargs,
        intent=intent,
        message=_internal_notice(intent.message_id),
    )

    with pytest.raises(ValueError, match="幂等键已绑定不同"):
        saver.admit_internal_execution(
            SESSION_ID,
            **kwargs,
            intent=intent,
            message=_internal_notice(intent.message_id, control="任务失败"),
        )


@pytest.mark.parametrize("late_shadow", [False, True])
@pytest.mark.parametrize("shadow_matches_final", [False, True])
def test_execution_output_excludes_typed_shadows_after_restart(
    saver: RolloutCheckpointSaver, late_shadow: bool, shadow_matches_final: bool,
) -> None:
    thread_id = get_session_path_resolver(saver._storage.storage.sessions_dir).main_thread_id(SESSION_ID)
    intent = InternalExecutionIntent(
        message_id="msg-output", execution_id="execution-output",
        admission_idempotency_key="generated-session:output",
    )
    content = "不同模型调用可以产生相同正文。"
    items: list[CanonicalItemRecord] = []
    for model_call_id in ("model-first", "model-second"):
        checkpoint_id = f"checkpoint-{model_call_id}"
        carriers = (
            ("stream", ItemProjectionIdentity(
                model_call_id=model_call_id, block_id=f"{model_call_id}:block:part-0", block_index=0,
            ), ()),
            ("checkpoint", ItemProjectionIdentity(
                model_call_id=model_call_id, projection_message_id=checkpoint_id,
            ), ()),
            ("final", ItemProjectionIdentity(
                model_call_id=model_call_id, projection_message_id=f"final-{model_call_id}",
                content_part_refs=(ProjectionPartRef("part-0", 0, "text"),),
            ), (ItemProvenanceRelation(
                relation="replaces", target_kind="projection_message", target_id=checkpoint_id,
                target_model_call_id=model_call_id,
            ),)),
        )
        items.extend(CanonicalItemRecord.create(
            item_sequence=1, item_id=f"item-{kind}-{model_call_id}",
            semantic_kind="assistant_output", payload_kind="text", status="completed",
            producer_ref={"producer_kind": "provider", "producer_id": model_call_id,
                          "invocation_id": model_call_id},
            payload=content if kind == "final" or shadow_matches_final else f"不得进入输出的 {kind} shadow",
            created_at="2026-10-16T00:00:00+00:00", wire_role="assistant",
            projection_identity=identity, provenance_relations=relations,
        ) for kind, identity, relations in carriers)
    if late_shadow:
        # 最后落盘的 shadow 不能覆盖最终保留结果的来源引用。
        items.append(items.pop(0))
    expected = (f"{content}\n{content}", InternalDisplayProvenance(
        source_session_id=SESSION_ID, source_thread_id=thread_id,
        source_execution_id=intent.execution_id, source_item_id="item-final-model-second",
    ))
    sessions_dir = saver._storage.storage.sessions_dir
    with saver:
        admission = saver.admit_internal_execution(
            SESSION_ID, thread_id=thread_id, job_id="job-output", intent=intent,
            message=_internal_notice(intent.message_id),
        )
        with (
            session_thread_owner_scope(MutationIntentOwner(SESSION_ID, thread_id), langgraph_thread_id=thread_id),
            execution_admission_scope(admission, langgraph_thread_id=thread_id),
        ):
            saver.append_items(SESSION_ID, items, thread_id=thread_id)
        assert saver.execution_output(SESSION_ID, thread_id, intent.execution_id) == expected
        assert len(saver._storage.storage.read_items(
            SESSION_ID, thread_id, item_ids=tuple(item.item_id for item in items),
        )) == 6
    with RolloutCheckpointSaver(sessions_dir=sessions_dir) as restarted:
        assert restarted.execution_output(SESSION_ID, thread_id, intent.execution_id) == expected
        assert restarted.execution_admission(
            SESSION_ID, thread_id=thread_id, execution_id=intent.execution_id,
        ) == admission


@pytest.mark.parametrize("invalid_calls", [[], [{
    "id": "invalid", "name": "read", "args": "{private-arguments", "error": "invalid JSON", "type": "invalid_tool_call",
}]])
@pytest.mark.parametrize("with_tool_call", [False, True])
def test_execution_output_reads_selected_members_without_reconstructing_incomplete_group(
    saver, invalid_calls, with_tool_call,
) -> None:
    thread_id = saver._storage.storage.main_thread_id(SESSION_ID)
    intent = InternalExecutionIntent(message_id="output-group-input", execution_id="output-group-execution",
                                     admission_idempotency_key="output-group")
    admission = saver.admit_internal_execution(
        SESSION_ID, thread_id=thread_id, job_id="output-group-job", intent=intent,
        message=_internal_notice(intent.message_id),
    )
    model_call_id = "output-group-model"
    message = AIMessage(
        id="output-group-message",
        content=[
            {"type": "thinking", "thinking": "不得进入输出的私有思考", "signature": "private-signature"},
            {"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"},
        ],
        tool_calls=[{"id": "read-file", "name": "read", "args": {"path": "notes.md"}}] if with_tool_call else [],
        invalid_tool_calls=invalid_calls,
        response_metadata={
            "model_call_id": model_call_id,
            "content_part_refs": [{"id": "first-text", "index": 1, "type": "text"}],
        },
    )
    stream = CanonicalItemRecord.create(
        item_sequence=1, item_id="stream-output-group-first-text", semantic_kind="assistant_output",
        payload_kind="text", status="completed", payload="第一段", wire_role="assistant",
        producer_ref={"producer_kind": "provider", "producer_id": model_call_id,
                      "invocation_id": admission.execution_id},
        projection_identity=ItemProjectionIdentity(
            model_call_id=model_call_id, block_id=f"{model_call_id}:block:first-text", block_index=1,
        ),
    )
    items = saver._storage.storage._codec().items_for_message(
        message, item_sequence=2, message_id=message.id, turn_id=None,
        execution_id=admission.execution_id, timestamp="2026-11-23T00:00:00Z",
    )
    with (
        session_thread_owner_scope(MutationIntentOwner(SESSION_ID, thread_id), langgraph_thread_id=thread_id),
        execution_admission_scope(admission, langgraph_thread_id=thread_id),
    ):
        saver.append_items(SESSION_ID, (stream, *items), thread_id=thread_id)
    last_output = next(item for item in reversed(items) if item.semantic_kind == "assistant_output")
    expected = ("第一段\n第二段", InternalDisplayProvenance(
        source_session_id=SESSION_ID, source_thread_id=thread_id,
        source_execution_id=admission.execution_id, source_item_id=last_output.item_id,
    ))
    assert saver.execution_output(SESSION_ID, thread_id, admission.execution_id) == expected
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        assert cold.execution_output(SESSION_ID, thread_id, admission.execution_id) == expected


def test_internal_execution_lost_converges_without_creating_a_turn(
    saver: RolloutCheckpointSaver,
) -> None:
    thread_id = get_session_path_resolver(saver._storage.storage.sessions_dir).main_thread_id(
        SESSION_ID
    )
    intent = InternalExecutionIntent(
        message_id="msg-internal-lost",
        execution_id="execution-internal-lost",
        admission_idempotency_key="team-task:event-lost",
    )
    saver.admit_internal_execution(
        SESSION_ID,
        thread_id=thread_id,
        job_id="job-internal-lost",
        intent=intent,
        message=_internal_notice(intent.message_id),
    )

    lost = saver.mark_execution_lost(
        SESSION_ID,
        thread_id=thread_id,
        turn_id=None,
        execution_id=intent.execution_id,
        reason="provider_result_commit_missing",
    )
    replayed = saver.mark_execution_lost(
        SESSION_ID,
        thread_id=thread_id,
        turn_id=None,
        execution_id=intent.execution_id,
        reason="provider_result_commit_missing",
    )

    assert replayed == lost
    assert lost["status"] == "execution_lost"
    with sqlite3.connect(
        saver._storage.storage.index_path(SESSION_ID, thread_id=thread_id)
    ) as db:
        execution = db.execute(
            "SELECT turn_id, execution_origin, outcome FROM executions "
            "WHERE execution_id = ?",
            (intent.execution_id,),
        ).fetchone()
        turn_count = db.execute("SELECT COUNT(*) FROM turns").fetchone()
        terminal = db.execute(
            "SELECT COUNT(*) FROM storage_commits WHERE commit_kind = "
            "'terminal_convergence' AND subject_id = ? AND outcome = 'execution_lost'",
            (intent.execution_id,),
        ).fetchone()
    assert execution == (None, "internal", "execution_lost")
    assert turn_count == (0,)
    assert terminal == (1,)


def test_user_turn_admission_hash_binds_acceptance_payload_without_conflating_hashes(
    saver: RolloutCheckpointSaver,
) -> None:
    thread_id = get_session_path_resolver(saver._storage.storage.sessions_dir).main_thread_id(
        SESSION_ID
    )
    payload = "accepted user payload"
    accepted = saver.accept_turn(
        SESSION_ID,
        thread_id=saver._storage.storage.main_thread_id(SESSION_ID), accepted_ingress_id="ingress-user-admission",
        acceptance_idempotency_key="acceptance-user-admission",
        job_id="job-user-admission",
        admission_idempotency_key="admission-user-admission",
        payload=payload,
        payload_kind=PayloadKind.TEXT,
        turn_id="turn-user-admission",
        initial_execution_id="execution-user-admission",
    )

    admission = saver.execution_admission(
        SESSION_ID,
        thread_id=thread_id,
        execution_id="execution-user-admission",
    )

    payload_digest = content_hash(PayloadKind.TEXT, payload)
    assert accepted["admission_payload_hash"] != payload_digest
    assert admission == ExecutionAdmission(
        session_id=SESSION_ID,
        thread_id=thread_id,
        execution_id="execution-user-admission",
        job_id="job-user-admission",
        admission_idempotency_key="admission-user-admission",
        execution_origin="turn",
        turn_id="turn-user-admission",
    )
    assert saver.execution_admission_for_job(
        SESSION_ID, thread_id=thread_id, job_id="job-user-admission"
    ) == admission


@pytest.mark.parametrize("checkpoint_ns", ["", "input-checkpoint"])
@pytest.mark.parametrize("corruption", [None, "preimage", "root_binding"])
def test_accepted_user_reader_returns_matching_admission_and_keeps_frozen_checks(
    saver: RolloutCheckpointSaver, checkpoint_ns: str, corruption: str | None,
) -> None:
    thread_id = saver._storage.storage.main_thread_id(SESSION_ID)
    for suffix in ("original", "other"):
        saver.accept_turn(
            SESSION_ID, thread_id=thread_id, checkpoint_ns=checkpoint_ns,
            accepted_ingress_id=f"message-{suffix}", acceptance_idempotency_key=f"accept-{suffix}",
            job_id=f"job-{suffix}", admission_idempotency_key=f"admit-{suffix}",
            payload=f"冻结输入 {suffix}", turn_id=f"turn-{suffix}", root_item_id=f"item-message-{suffix}",
        )
    admission, message = saver.accepted_user_message(
        SESSION_ID, thread_id=thread_id, job_id="job-original",
        message_id="message-original", checkpoint_ns=checkpoint_ns,
    )
    assert admission == saver.execution_admission_for_job(
        SESSION_ID, thread_id=thread_id, job_id="job-original", checkpoint_ns=checkpoint_ns,
    )
    assert message.id == "message-original" and message.content == "冻结输入 original"
    assert message.response_metadata["message_metadata"]["turn_id"] == admission.turn_id
    if corruption is None:
        with pytest.raises(KeyError, match="Job execution admission 不存在"):
            saver.accepted_user_message(SESSION_ID, thread_id=thread_id, job_id="wrong-job",
                                        message_id="message-original", checkpoint_ns=checkpoint_ns)
        with pytest.raises(ValueError, match="Job 消息身份"):
            saver.accepted_user_message(SESSION_ID, thread_id=thread_id, job_id="job-original",
                                        message_id="message-other", checkpoint_ns=checkpoint_ns)
        return
    with sqlite3.connect(saver._storage.storage.index_path(SESSION_ID, checkpoint_ns, thread_id=thread_id)) as db:
        if corruption == "preimage":
            db.execute("UPDATE executions SET admission_payload_hash=? WHERE execution_id=?",
                       (sha256_jcs({"changed": True}), admission.execution_id))
        else:
            db.execute("UPDATE turn_records SET root_input_item_id='missing-other-root' WHERE turn_id='turn-other'")
            db.execute("UPDATE turn_records SET root_input_item_id='item-message-other' WHERE turn_id='turn-original'")
    error = ("preimage" if corruption == "preimage" else "已接受的任务根输入与 Turn/acceptance 不一致")
    with pytest.raises(RuntimeError, match=error):
        saver.accepted_user_message(SESSION_ID, thread_id=thread_id, job_id="job-original",
                                    message_id="message-original", checkpoint_ns=checkpoint_ns)


def test_job_admission_lookup_rejects_missing_and_ambiguous_identity(
    saver: RolloutCheckpointSaver,
) -> None:
    thread_id = get_session_path_resolver(saver._storage.storage.sessions_dir).main_thread_id(
        SESSION_ID
    )
    with pytest.raises(KeyError, match="Job execution admission 不存在") as missing:
        saver.execution_admission_for_job(
            SESSION_ID, thread_id=thread_id, job_id="job-unresolved"
        )
    assert SESSION_ID in str(missing.value)
    assert thread_id in str(missing.value)
    assert "job-unresolved" in str(missing.value)

    for suffix in ("a", "b"):
        message_id = f"msg-ambiguous-{suffix}"
        saver.admit_internal_execution(
            SESSION_ID,
            thread_id=thread_id,
            job_id="job-ambiguous",
            intent=InternalExecutionIntent(
                message_id=message_id,
                execution_id=f"execution-ambiguous-{suffix}",
                admission_idempotency_key=f"admission-ambiguous-{suffix}",
            ),
            message=_internal_notice(message_id),
        )
    with pytest.raises(RuntimeError, match="Job execution admission 不唯一"):
        saver.execution_admission_for_job(
            SESSION_ID, thread_id=thread_id, job_id="job-ambiguous"
        )


def test_job_admission_lookup_keeps_session_owner_and_nullable_turn(
    saver: RolloutCheckpointSaver,
    session_bundle_factory,
) -> None:
    other_session = "ses_019c3dbcb2f6749b85bed7b51dfe889e"
    session_bundle_factory(saver._storage.storage.sessions_dir, other_session)
    resolver = get_session_path_resolver(saver._storage.storage.sessions_dir)
    expected = []
    for session_id in (SESSION_ID, other_session):
        thread_id = resolver.main_thread_id(session_id)
        message_id = f"msg-owner-{session_id}"
        expected.append(saver.admit_internal_execution(
            session_id,
            thread_id=thread_id,
            job_id="job-reused-across-owner",
            intent=InternalExecutionIntent(
                message_id=message_id,
                execution_id=f"execution-{session_id}",
                admission_idempotency_key=f"admission-{session_id}",
            ),
            message=_internal_notice(message_id),
        ))
    for admission in expected:
        assert admission.turn_id is None
        assert saver.execution_admission_for_job(
            admission.session_id,
            thread_id=admission.thread_id,
            job_id=admission.job_id,
        ) == admission


@pytest.mark.parametrize("correction_has_failure", [False, True])
@pytest.mark.parametrize("turnless", [False, True])
def test_timeout_correction_preserves_same_execution_failure(
    saver: RolloutCheckpointSaver, notice_turn_factory: Callable[[str], ExecutionAdmission],
    correction_has_failure: bool, turnless: bool,
) -> None:
    if turnless:
        thread_id = saver._storage.storage.main_thread_id(SESSION_ID)
        intent = InternalExecutionIntent("timeout-input", "timeout-execution", "timeout-admission")
        admission = saver.admit_internal_execution(
            SESSION_ID, thread_id=thread_id, job_id="timeout-job",
            intent=intent, message=_internal_notice(intent.message_id),
        )
    else:
        admission = notice_turn_factory("timeout-correction")
    failure = {"code": "job_timeout", "message": "Job 长时间没有真实进展"}
    saver.mark_execution_lost(
        SESSION_ID, thread_id=admission.thread_id, turn_id=admission.turn_id,
        execution_id=admission.execution_id, reason="job_timeout", failure=failure,
    )
    detailed = {"code": "job_timeout", "message": "Job 连续 600 秒没有真实进展，已停止"}
    assert saver.mark_job_terminal_status(
        session_id=SESSION_ID, thread_id=admission.thread_id, job_id=admission.job_id,
        status="timed_out", failure=detailed if correction_has_failure else None,
    )
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        result = cold.execution_terminal_result(admission)
        assert result is not None and result.outcome == "interrupted"
        assert result.failure == (detailed if correction_has_failure else failure)


def test_turnless_failure_is_kept_in_original_terminal_commit(saver: RolloutCheckpointSaver) -> None:
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    intent = InternalExecutionIntent("msg-internal-failure", "execution-internal-failure", "admit-internal-failure")
    admission = saver.admit_internal_execution(SESSION_ID, thread_id=thread, job_id="job-internal-failure",
        intent=intent, message=_internal_notice(intent.message_id))
    failure = {"code": "execution_error", "message": "内部执行配置无效", "details": {"error_type": "ValueError"}}
    commit = saver.converge_execution(SESSION_ID, thread_id=thread, turn_id=None,
        execution_id=intent.execution_id, outcome="failed", turn_status=None, failure=failure)
    result = saver.execution_terminal_result(admission)
    assert result is not None and result.commit_id == commit and result.failure == failure
    with saver._storage.storage.read_connection(SESSION_ID, thread) as connection:
        assert connection.execute("SELECT COUNT(*) FROM turn_records").fetchone()[0] == 0
        metadata, = connection.execute("SELECT metadata_json FROM storage_commits WHERE commit_id=?", (commit,)).fetchone()
        assert json.loads(metadata)["failure"] == failure
    assert saver.converge_execution(SESSION_ID, thread_id=thread, turn_id=None,
        execution_id=intent.execution_id, outcome="failed", turn_status=None, failure=failure) == commit


def test_committed_hook_facts_are_not_repeated_by_submission_or_history(
    saver: RolloutCheckpointSaver, notice_turn_factory: Callable[[str], ExecutionAdmission],
) -> None:
    from app.domain.itemized.execution_queue import ComposerQueueInput
    from app.schemas.internal_v2.turn import TurnHistoryLoadRequest

    owner = saver._storage.executions
    accepted, settled = [], []
    owner.on_input_accepted = lambda *fact: accepted.append(fact)
    owner.on_turn_finished = lambda *fact: settled.append(fact)
    admission = notice_turn_factory("hook")
    assert notice_turn_factory("hook") == admission
    for _ in range(2):
        assert saver.mark_job_terminal_status(session_id=SESSION_ID, thread_id=admission.thread_id,
                                              job_id=admission.job_id, status="cancelled")
        saver.execution_admission(SESSION_ID, thread_id=admission.thread_id, execution_id=admission.execution_id)
        saver.load_history(SESSION_ID, admission.thread_id, TurnHistoryLoadRequest())
        saver.enqueue_composer_input(SESSION_ID, admission.thread_id, operation_id="queue-hook", message_id="input-hook",
            submission_hash="payload-hash", delivery="after_execution",
            frozen=ComposerQueueInput("default", "default", None, None, "2026-10-04T12:00:00+00:00",
                                      "不可传给插件", "text", {}))
    assert accepted == [(SESSION_ID, admission.thread_id, "ingress-notice-hook", "user"),
                        (SESSION_ID, admission.thread_id, "input-hook", "user")]
    assert settled == [(SESSION_ID, admission.thread_id, admission.turn_id, "cancelled")]


def test_model_attempts_do_not_publish_turn_completion(source_seal_case):
    case = source_seal_case
    saver, owner = case.saver, case.owner
    execution = str(case.accepted["initial_execution_id"])
    turn = str(case.accepted["turn_id"])
    settled = []
    saver._storage.executions.on_turn_finished = lambda *fact: settled.append(fact)
    for attempt in (1, 2):
        call = f"00000000-0000-4000-8000-{attempt:012d}"
        admission = saver.execution_admission(owner.session_id, thread_id=owner.thread_id, execution_id=execution)
        with (
            session_thread_owner_scope(MutationIntentOwner(owner.session_id, owner.thread_id), langgraph_thread_id=owner.thread_id),
            execution_admission_scope(admission, langgraph_thread_id=owner.thread_id),
        ):
            prepared = saver.prepare_context_for_provider(
                owner.session_id, owner.thread_id, turn_id=turn, execution_id=execution,
                plan_creation_idempotency_key=call, seal_idempotency_key=call,
                context_source_manager=case.manager(),
                tool_set_supplier=lambda: ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()),
                **case.wire_contract("test-provider", "chat_completions"),
                **case.activation_contract(saver, plan_creation_idempotency_key=call, model_call_id=call),
            )
        saver.register_model_call(owner.session_id, thread_id=owner.thread_id, execution_id=execution,
            model_call_id=call, attempt=attempt, provider="test-provider", assembly_id=str(prepared["assembly_id"]))
        saver.update_model_call_outcome(owner.session_id, thread_id=owner.thread_id, model_call_id=call,
                                        outcome="failed", dispatch_state="failed")
        assert not settled
    saver.converge_execution(owner.session_id, thread_id=owner.thread_id, execution_id=execution,
                             turn_id=turn, outcome="failed", turn_status="failed")
    assert settled == [(owner.session_id, owner.thread_id, turn, "failed")]
