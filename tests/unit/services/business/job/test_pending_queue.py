import pytest

from app.services.business.job.pending_queue import JobPendingQueue, QueueEntry


def test_queue_is_strict_fifo_and_tail_policy_update_preserves_order() -> None:
    queue = JobPendingQueue()
    first = queue.append("session", "job_1", "after_execution", thread_id="thread", enqueue_sequence=10)
    second = queue.append("session", "job_2", "after_execution_interrupt", thread_id="thread", enqueue_sequence=14)

    assert first.enqueue_sequence == 10
    assert second.enqueue_sequence == 14
    assert queue.queued_job_ids("session") == ("job_1", "job_2")

    updated = queue.update_policy("session", "job_2", "after_execution")

    assert updated.queue_dispatch_policy == "after_execution"
    assert queue.queued_job_ids("session") == ("job_1", "job_2")
    assert queue.peek_head("session", "thread") is first


def test_remove_head_makes_successor_the_new_head() -> None:
    queue = JobPendingQueue()
    first = queue.append("session", "job_1", "after_execution", thread_id="thread", enqueue_sequence=4)
    second = queue.append("session", "job_2", "after_execution", thread_id="thread", enqueue_sequence=8)

    queue.remove("session", first.job_id)

    assert queue.peek_head("session", "thread") is second
    assert queue.queued_job_ids("session") == ("job_2",)


def test_restore_preserves_authoritative_order_and_acceptance_identity() -> None:
    queue = JobPendingQueue()
    queue.restore("session", [QueueEntry("job_2", "thread", 2, "after_execution_interrupt"),
                              QueueEntry("job_1", "thread", 1, "after_execution")])
    assert queue.queued_job_ids("session", "thread") == ("job_2", "job_1")
    assert queue.peek_head("session", "thread").enqueue_sequence == 2
    assert queue.peek_head("session", "thread").queue_dispatch_policy == "after_execution_interrupt"


def test_restore_only_restores_still_queued_messages() -> None:
    queue = JobPendingQueue()
    queue.restore("session", [QueueEntry("job", "thread", 1, "after_execution")])

    assert queue.queued_job_ids("session") == ("job",)


def test_promoted_head_after_remove_records_no_waiting_reason() -> None:
    """撤回队首后接替者同样不得残留「等待队首」。"""
    queue = JobPendingQueue()
    queue.append("session", "job_1", "after_execution", thread_id="thread", enqueue_sequence=1)
    second = queue.append("session", "job_2", "after_execution", thread_id="thread", enqueue_sequence=2)

    queue.remove("session", "job_1")

    assert queue.peek_head("session", "thread") is second
    assert second.waiting_reason is None
    assert queue.queued_job_ids("session") == ("job_2",)


def test_clear_releases_queue_entries_and_snapshot_revision_is_cached_from_owner() -> None:
    """清空内存队列；快照 revision 只接受 owner 发布的缓存值。"""
    queue = JobPendingQueue()
    for session_id in ("ses_a", "ses_b", "ses_c"):
        queue.append(session_id, f"job_{session_id}", "after_execution", thread_id="thread", enqueue_sequence=5)
        queue.clear(session_id)

    assert queue._waiting == {}
    assert queue._entries == {}
    assert queue._snapshot_versions == {}
    assert queue.snapshot_version("ses_a") == 0
    queue.set_snapshot_version("ses_a", 23)
    assert queue.snapshot_version("ses_a") == 23


def test_clear_is_idempotent_and_reusable_session_keeps_admission_cursor() -> None:
    """clear 幂等；再次入队继续使用调用方提供的 canonical cursor。"""
    queue = JobPendingQueue()
    queue.append("session", "job_1", "after_execution", thread_id="thread", enqueue_sequence=7)
    queue.clear("session")
    assert queue.clear("session") == ()

    entry = queue.append("session", "job_2", "after_execution", thread_id="thread", enqueue_sequence=19)

    assert entry.enqueue_sequence == 19
    assert entry.waiting_reason is None
    assert queue.snapshot_version("session") == 0


def test_policy_update_keeps_positional_reason_semantics() -> None:
    """改策略不改位置：队首保持无位置理由，非队首标注「等待队首」。"""
    queue = JobPendingQueue()
    head = queue.append("session", "job_head", "after_execution", thread_id="thread", enqueue_sequence=3)
    tail = queue.append("session", "job_tail", "after_execution", thread_id="thread", enqueue_sequence=8)

    assert queue.update_policy("session", "job_head", "after_execution_interrupt") is head
    assert head.waiting_reason is None
    assert queue.update_policy("session", "job_tail", "after_execution_interrupt") is tail
    assert tail.waiting_reason == "等待队首"
    assert queue.peek_head("session", "thread") is head


def test_admission_cursor_may_have_gaps_but_same_thread_may_not_move_backwards() -> None:
    queue = JobPendingQueue()
    first = queue.append("session", "job_1", "after_execution", thread_id="thread", enqueue_sequence=6)
    second = queue.append("session", "job_2", "after_execution", thread_id="thread", enqueue_sequence=21)

    assert [first.enqueue_sequence, second.enqueue_sequence] == [6, 21]
    with pytest.raises(RuntimeError, match="同 Thread 的准入顺序"):
        queue.append("session", "job_3", "after_execution", thread_id="thread", enqueue_sequence=20)


def test_distinct_threads_may_have_the_same_admission_cursor() -> None:
    queue = JobPendingQueue()
    main = queue.append("session", "job_main", "after_execution", thread_id="main", enqueue_sequence=12)
    child = queue.append("session", "job_child", "after_execution", thread_id="child", enqueue_sequence=12)

    assert queue.peek_head("session", "main") is main
    assert queue.peek_head("session", "child") is child
    assert queue.queued_job_ids("session", "main") == ("job_main",)
    assert queue.queued_job_ids("session", "child") == ("job_child",)
