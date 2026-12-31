"""执行摘要随提交更新，无观察者时同样可恢复。"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from math import ceil
from pathlib import Path
from threading import Barrier
from time import perf_counter_ns

import pytest

from app.core.identifier import create_uuid_hex
from app.core.session_control_thread_catalog import activity, deletion
from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.execution.directory import (
    recover_directory,
)
from tests.harness.python.run_context import TestRunContext
from tests.unit.services.business.session_children.helpers import _create_child_thread


@pytest.fixture
def directory(tmp_path, session_bundle_factory):
    session = f"ses_{create_uuid_hex()}"
    session_bundle_factory(tmp_path, session)
    saver = RolloutCheckpointSaver(tmp_path)
    storage = saver._storage.storage
    with storage._path_resolver.control_access.open(session) as control:
        child = _create_child_thread(
            control, owner_session_id=session, coordinator_thread_id=storage.main_thread_id(session),
            key="directory", created_at=datetime.now(UTC), delegation_id="del_" + "a" * 32, title="初始任务",
        )
        yield saver, control, session, child


def _admit(saver, session, thread, suffix, *, intent=None, queued=False):
    job = intent.job_id if intent else f"job-{suffix}"
    binding = TurnExecutionIdentity(job, f"turn-{suffix}", f"admit-{suffix}")
    return saver.accept_turn(
        session, thread_id=thread, job_id=job, turn_id=binding.turn_id,
        initial_execution_id=intent.execution_binding_id if intent else f"execution-{suffix}",
        admission_idempotency_key=binding.admission_idempotency_key, root_item_id=f"item-message-{suffix}",
        accepted_ingress_id=f"ingress-{suffix}", acceptance_idempotency_key=f"accept-{suffix}", payload=suffix,
        queue_input=ExecutionQueueInput(
            binding, f"message-{suffix}", "default", "default", "after_execution", None, None, datetime.now(UTC).isoformat(),
        ) if queued else None,
    )


def test_initial_report_and_queue_settle_independently(directory):
    saver, control, session, child = directory
    intent = control.claim_initial_execution_intent("directory", claim_owner="test", claim_generation=1)
    _admit(saver, session, child, "A", intent=intent, queued=True)
    control.mark_initial_execution_bound(
        "directory", execution_binding_id=intent.execution_binding_id, job_id=intent.job_id,
        claim_owner="test", claim_generation=1,
    )
    pending, report, state = activity.current_activity(control, child)
    assert (pending, report, state.phase, state.report_outcome) == (None, intent.execution_binding_id, "queued", "unknown")
    claim = saver.claim_execution_queue(session, child, job_id=intent.job_id, claim_owner="worker", previous_generation=0)
    assert activity.current_activity(control, child)[2].phase == "claimed"
    saver.start_execution_queue(session, child, job_id=intent.job_id, claim_owner="worker", claim_generation=claim.claim_generation)
    pause = saver.pause_execution_queue(session, child, execution_id=intent.execution_binding_id)
    assert pause is not None
    _admit(saver, session, child, "B", queued=True)
    state = activity.current_activity(control, child)[2]
    assert (state.phase, state.paused, state.job_id, state.turn_id) == ("started", True, intent.job_id, "turn-B")
    saver.mark_job_terminal_status(session_id=session, thread_id=child, job_id=intent.job_id, status="cancelled")
    state = activity.current_activity(control, child)[2]
    assert (state.phase, state.paused, state.job_id) == ("queued", True, "job-B")
    saver.resume_execution_queue(session, child, pause_id=pause.pause_id)
    saver.mark_job_terminal_status(session_id=session, thread_id=child, job_id="job-B", status="failed")
    state = activity.current_activity(control, child)[2]
    assert (state.phase, state.paused, state.outcome, state.turn_id) == (None, False, "failed", "turn-B")
    assert (state.report_outcome, state.report_turn_id) == ("cancelled", "turn-A")


def test_recovery_only_opens_unsettled_thread_and_keeps_failures(directory, monkeypatch):
    saver, control, session, child = directory
    storage = saver._storage.storage
    main = storage.main_thread_id(session)
    _admit(saver, session, main, "ok")
    opened = []
    connect = storage._connect

    def observe(thread, *args, **kwargs):
        opened.append(thread)
        return connect(thread, *args, **kwargs)

    # 真实事务内拒绝标记结清，保留已经提交的准入。
    control.connection.execute(
        "CREATE TRIGGER reject_settlement BEFORE UPDATE OF directory_pending ON thread_catalog "
        "WHEN NEW.directory_pending IS NULL BEGIN SELECT RAISE(ABORT,'控制库不可写'); END"
    )
    with pytest.raises(RuntimeError, match="Thread 目录待恢复"):
        _admit(saver, session, child, "problem")
    assert activity.pending_threads(control) == [child]
    monkeypatch.setattr(storage, "_connect", observe)
    with pytest.raises(RuntimeError, match="控制库不可写"):
        recover_directory(storage, control, session, child)
    assert activity.pending_threads(control) == [child]
    control.connection.execute("DROP TRIGGER reject_settlement")
    recover_directory(storage, control, session, child)
    recover_directory(storage, control, session, child)
    recover_directory(storage, control, session, main)
    assert opened == [child, child]
    assert activity.pending_threads(control) == []
    assert activity.current_activity(control, child)[2].turn_id == "turn-problem"
    assert _admit(saver, session, child, "problem")["idempotent"]


def test_directory_recovery_never_truncates_a_tail_above_a_broken_commit_chain(directory):
    saver, control, session, child = directory
    storage = saver._storage.storage
    for key in ("first", "second", "third"):
        _admit(saver, session, child, key)
    activity.register_activity(control, child, activity.current_activity(control, child)[1])
    path = storage.jsonl_path(session, thread_id=child)
    with path.open("ab") as stream:
        stream.write(b"uncommitted")
    original = path.read_bytes()
    with sqlite3.connect(storage.index_path(session, thread_id=child)) as connection:
        connection.execute("UPDATE storage_commits SET jsonl_start_offset=1 WHERE commit_id=1")
    with pytest.raises(RuntimeError, match="链断裂"):
        recover_directory(storage, control, session, child)
    assert path.read_bytes() == original
    assert activity.pending_threads(control) == [child]


def test_only_the_current_claim_can_recover_the_tail_after_directory_settlement(directory):
    saver, control, session, child = directory
    _admit(saver, session, child, "started", queued=True)
    claim = saver.claim_execution_queue(session, child, job_id="job-started", claim_owner="first", previous_generation=0)
    saver.start_execution_queue(
        session, child, job_id="job-started", claim_owner="first", claim_generation=claim.claim_generation,
    )
    assert not activity.pending_threads(control)
    path = saver._storage.storage.jsonl_path(session, thread_id=child)
    original = path.read_bytes()
    path.write_bytes(original + b"uncommitted")
    with pytest.raises(RuntimeError, match="generation 冲突"):
        saver.claim_execution_queue(session, child, job_id="job-started", claim_owner="late", previous_generation=0)
    assert path.read_bytes() == original + b"uncommitted"
    restored = saver.claim_execution_queue(
        session, child, job_id="job-started", claim_owner="next", previous_generation=claim.claim_generation,
    )
    assert restored.claim_generation == claim.claim_generation + 1
    assert path.read_bytes() == original


def test_notification_failure_preserves_settled_snapshot(directory, monkeypatch):
    saver, control, session, child = directory

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("观察端已关闭")

    monkeypatch.setattr(type(control), "notify_change", staticmethod(unavailable))
    with pytest.raises(RuntimeError, match="目录已结清，通知失败"):
        _admit(saver, session, child, "notify")
    pending, _, state = activity.current_activity(control, child)
    assert pending is None and state.job_id == "job-notify"
    assert _admit(saver, session, child, "notify")["idempotent"]


def test_same_thread_writers_and_late_settlement_cannot_resurrect_deleted_thread(directory):
    saver, control, session, child = directory
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(_admit, saver, session, child, suffix) for suffix in ("A", "B")]
        results = [job.result() for job in jobs]
    pending, report, state = activity.current_activity(control, child)
    assert pending is None
    assert state.turn_id == max(results, key=lambda row: row["commit_id"])["turn_id"]
    first = activity.register_activity(control, child, report)
    second = activity.register_activity(control, child, report)
    with pytest.raises(RuntimeError, match="代次"):
        activity.settle_activity(control, child, first, report, state)
    assert activity.current_activity(control, child)[0] == second
    intent = deletion.ThreadDeleteIntent(("gateway", "user", "delete"), child, 1, control.get_thread_catalog_revision(), None)
    plan = deletion.plan_thread_delete(scope=deletion.read_thread_delete_scope(control, intent), rejection=None)
    assert deletion.register_thread_delete(control, plan=plan, retired_queue_revision=0).state == "deleting"
    with pytest.raises(RuntimeError, match="结清目标"):
        activity.settle_activity(control, child, second, report, state)
    assert activity.pending_threads(control) == []
    with pytest.raises(KeyError):
        activity.current_activity(control, child)


def test_parallel_admission_and_terminal_directory_cost(directory, request):
    saver, control, session, child = directory
    main = saver._storage.storage.main_thread_id(session)
    barrier = Barrier(2, timeout=15)
    rounds = 20
    path = control.database_path
    wal = path.with_name(path.name + "-wal")
    db = control.connection

    def measure(thread):
        samples = []
        for index in range(rounds):
            suffix = f"{thread}-{index}"
            barrier.wait()
            start = perf_counter_ns()
            accepted = _admit(saver, session, thread, suffix, queued=True)
            admission_ms = (perf_counter_ns() - start) / 1e6
            claim = saver.claim_execution_queue(
                session, thread, job_id=accepted["job_id"], claim_owner=thread, previous_generation=0,
            )
            saver.start_execution_queue(
                session, thread, job_id=accepted["job_id"], claim_owner=thread, claim_generation=claim.claim_generation,
            )
            barrier.wait()
            start = perf_counter_ns()
            saver.converge_execution(
                session, thread_id=thread, turn_id=accepted["turn_id"], execution_id=accepted["execution_id"],
                outcome="completed_empty", turn_status="completed_empty",
            )
            samples.append({"admission_ms": admission_ms, "terminal_ms": (perf_counter_ns() - start) / 1e6})
        return samples

    assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    before = path.stat().st_size
    # 固定起始快照，避免测试期间 checkpoint 复用 WAL 帧，累计量和本次峰值可由同一文件核验。
    with control.read_transaction() as snapshot, ThreadPoolExecutor(2) as pool:
        assert snapshot.execute("SELECT count(*) FROM thread_catalog").fetchone()[0] == 2
        samples = dict(zip((main, child), pool.map(measure, (main, child)), strict=True))
        frames = wal.read_bytes()
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    frame_size = page_size + 24
    assert (len(frames) - 32) % frame_size == 0
    # WAL 帧头第二个大端整数非零表示该帧提交一次事务。
    transactions = sum(frames[offset + 4:offset + 8] != bytes(4) for offset in range(32, len(frames), frame_size))
    assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    rows = db.execute("SELECT count(*),count(directory_turn_id),count(directory_pending) FROM thread_catalog").fetchone()
    p95 = {
        field: sorted(row[field] for series in samples.values() for row in series)[ceil(len(samples) * rounds * 0.95) - 1]
        for field in ("admission_ms", "terminal_ms")
    }
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    (context.artifacts_dir / "directory-writes.json").write_text(json.dumps({
        "samples": samples, "p95_nearest_rank": p95, "transactions": transactions, "control_before_bytes": before,
        "wal_frames": (len(frames) - 32) // frame_size, "wal_page_size": page_size,
        "wal_cumulative_bytes": len(frames), "wal_peak_bytes": len(frames), "wal_after_bytes": wal.stat().st_size,
        "control_net_bytes": path.stat().st_size - before, "rows": rows[0], "summaries": rows[1], "pending": rows[2],
    }, indent=2), encoding="utf-8")
    assert transactions == 2 * rounds * 4 * 2  # 两个 Thread，每轮准入、领取、启动和终结分别登记、结清。
    assert tuple(rows) == (2, 2, 0)
    for thread in (main, child):
        state = activity.current_activity(control, thread)[2]
        assert (state.turn_id, state.outcome) == (f"turn-{thread}-{rounds - 1}", "completed_empty")
