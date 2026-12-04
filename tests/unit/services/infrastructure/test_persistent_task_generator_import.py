"""旧生成器的原身份、历史与计划游标一次性进入同一 SQLite 事务。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import aclosing, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.abstractions.state_conflict import ClientStateConflictError
from app.schemas.internal_v2.generator_import import SessionGeneratorImportRequest
from app.schemas.internal_v2.persistent_task import (
    PersistentTaskCheckRequest,
    PersistentTaskCreateRequest,
)
from app.schemas.internal_v2.session_navigation.generation_state import (
    GenerationHistoricalState,
)
from app.schemas.internal_v2.session_navigation.models import (
    SessionGenerationExecuteResultDTO,
    SessionGenerationOutputDTO,
)
from app.services.infrastructure.events.event_channel_service import EventChannelService
from app.services.infrastructure.persistent_tasks.events import TaskObservation
from app.services.infrastructure.persistent_tasks.generator_import import (
    ImportedGenerationRun,
    imported_files,
    install_generator,
)
from app.services.infrastructure.persistent_tasks.store import PersistentTaskStore
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from tests.harness.python.run_context import TestRunContext


@pytest.fixture
def imported_case(empty_workspace_scope):
    now = datetime(2026, 10, 27, tzinfo=UTC)
    request = SessionGeneratorImportRequest.model_validate({
        "task_id": "gen_old", "source_hash": "a" * 64, "revision": 9, "lifecycle": "active", "workspace_ids": {"route": "ws_owner"},
        "created_at": now, "updated_at": now, "next_run_at": now + timedelta(seconds=60), "runs": [],
        "configuration": {"name": "原任务", "trigger": {"type_id": "builtin.interval", "version": "1", "interval_seconds": 60},
            "condition": {"type_id": "builtin.always", "version": "1"}, "context": {"type_id": "builtin.literal", "version": "1", "content": ""},
            "action": {"type_id": "builtin.session_generation", "version": "1", "generation": {
                "generator_type": {"type_id": "builtin.agent_prompt", "version": "1"}, "config": {"prompt": "原提示"},
                "placement": {"kind": "workspace", "workspace_id": "ws_owner"}, "context_source": {"kind": "fresh"},
                "session_strategy": {"mode": "new_per_run"},
            }},
        },
    })
    with WorkspaceStateStore(workspace_root=empty_workspace_scope[1]) as state:
        yield PersistentTaskStore(state, workspace_id="ws_owner"), state, request, now


def test_import_keeps_terminal_output_after_session_deletion_and_advances_accepted_prefix(imported_case):
    store, state, request, now = imported_case
    result = SessionGenerationExecuteResultDTO(run_id="grun_original", status="completed", job_id="job_original", message_id="msg_original",
        outputs=[SessionGenerationOutputDTO(workspace_id="ws_owner", session_id="ses_deleted", title="旧标题", navigation_path=["旧目录"])])
    old = ImportedGenerationRun(run_id=result.run_id, trigger_key="old-scheduler-key", trigger_type="interval", scheduled_for=request.next_run_at,
        created_at=now, updated_at=now, phase="delivered", state=GenerationHistoricalState(value=result), configuration=request.configuration, error=None)
    install_generator(store, request, [old], {".boxteam/generation-runs/input.json": "b" * 64}, reason=None)
    task = store.get(request.task_id)
    assert task.revision == 9 and task.next_run_at == now + timedelta(seconds=120)
    run, = store.runs(task.task_id)
    assert run.run_id == result.run_id and run.trigger_key == "old-scheduler-key" and run.generation == result
    assert store.runs(task.task_id, pending_only=True) == []
    assert store.get_for_session(task.task_id, "ses_deleted") == task
    assert store.get_for_session("other-task", "ses_deleted") is None
    assert store.get_for_session(task.task_id, "other-session") is None
    assert imported_files(store, request) == {".boxteam/generation-runs/input.json": "b" * 64}
    changed = request.model_copy(update={"source_hash": "c" * 64})
    with pytest.raises(ClientStateConflictError, match="源快照发生变化"):
        imported_files(store, changed)
    with closing(state.connection()) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_import_rolls_back_definition_run_schedule_and_receipt_together(imported_case):
    store, state, request, _now = imported_case
    with closing(state.connection()) as connection:
        connection.execute("CREATE TRIGGER reject_import BEFORE INSERT ON persistent_task_generator_imports BEGIN SELECT RAISE(ABORT,'receipt-fault'); END")
    with pytest.raises(sqlite3.IntegrityError, match="receipt-fault"):
        install_generator(store, request, [], {}, reason=None)
    assert store.list() == [] and imported_files(store, request) is None
    with closing(state.connection()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM persistent_task_definitions").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM persistent_task_schedules").fetchone()[0] == 0


async def test_committed_task_recovers_when_observation_association_read_fails(imported_case, monkeypatch):
    store, _, request, now = imported_case
    store.observations = TaskObservation(EventChannelService(), store.workspace_id)

    def unavailable(*_args):
        raise sqlite3.OperationalError("观察关联读取故障")

    with store.observations.subscribe(None) as (scope, subscriber):
        async with aclosing(scope.deliveries(subscriber, scope.failures)) as deliveries:
            with monkeypatch.context() as fault:
                fault.setattr(store, "_associated_sessions", unavailable)
                accepted = store.create(PersistentTaskCreateRequest(
                    idempotency_key="lost-observation", configuration=request.configuration,
                ), now)
            assert await anext(deliveries) is None
            assert store.get(accepted.task_id) == accepted


def test_generation_observation_work_is_independent_of_unrelated_and_terminal_runs(
    imported_case, monkeypatch, request,
):
    store, state, source, now = imported_case
    other = source.model_copy(update={"task_id": "gen_unrelated"})
    for definition, session in ((source, "ses_observed"), (other, "ses_unrelated")):
        result = SessionGenerationExecuteResultDTO(
            run_id=f"grun_{session}", status="completed", job_id="job_original", message_id="msg_original",
            outputs=[SessionGenerationOutputDTO(workspace_id=store.workspace_id, session_id=session, title=session, navigation_path=[])],
        )
        history = ImportedGenerationRun(
            run_id=result.run_id, trigger_key="historical", trigger_type="manual", scheduled_for=None,
            created_at=now, updated_at=now, phase="delivered", state=GenerationHistoricalState(value=result),
            configuration=definition.configuration, error=None,
        )
        install_generator(store, definition, [history], {}, reason=None)
    active = store.trigger(source.task_id, PersistentTaskCheckRequest(
        idempotency_key="current", expected_revision=source.revision, check_only=True,
    ), now, request_id="test-current-run")

    original = state.connection
    work = 0

    def count() -> int:
        nonlocal work
        work += 1
        return 0

    def tracked():
        connection = original()
        connection.set_progress_handler(count, 1)
        return connection

    def measure() -> int:
        nonlocal work
        work = 0
        assert store.get_for_session(other.task_id, "ses_observed") is None
        task = store.get_for_session(source.task_id, "ses_observed")
        assert task is not None and task.task_id == source.task_id
        assert store.pending_phase(task.task_id) == "pending"
        assert [item.run_id for item in store.active_run_summaries(task.task_id)] == [active.run_id]
        assert [item.run_id for item in store.runs(task.task_id, pending_only=True)] == [active.run_id]
        return work

    monkeypatch.setattr(state, "connection", tracked)
    small = measure()
    with closing(original()) as connection:
        connection.execute("""
            WITH RECURSIVE samples(i) AS (VALUES(1) UNION ALL SELECT i + 1 FROM samples WHERE i < 10000)
            INSERT INTO persistent_task_runs(run_id,task_id,task_revision,definition_revision,trigger_key,
                trigger_hash,check_only,phase,created_at,updated_at,trigger_type,generation_json)
            SELECT r.run_id || '-' || i,task_id,task_revision,definition_revision,'history-' || i,
                trigger_hash,0,'delivered',created_at,updated_at,trigger_type,generation_json
            FROM persistent_task_runs r CROSS JOIN samples WHERE r.trigger_key='historical'
        """)
        large_history = connection.execute("SELECT COUNT(*) FROM persistent_task_runs").fetchone()[0]
    assert large_history == 20_003
    large = measure()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    context.artifacts_dir.mkdir(parents=True, exist_ok=True)
    (context.artifacts_dir / "generation-observation-work.json").write_text(json.dumps({
        "small": {"runs": 3, "sqlite_vm_steps": small},
        "large": {"runs": large_history, "sqlite_vm_steps": large},
    }) + "\n", encoding="utf-8")
    assert large <= small + 4
