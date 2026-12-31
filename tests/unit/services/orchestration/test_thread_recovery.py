"""实际 Workspace 索引、挂载接管与旧核销竞争。"""
from __future__ import annotations

import asyncio
from contextlib import closing

import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.core.sqlite_state import SQLiteStateDatabase
from app.services.infrastructure.workspace_state_store import (
    _WORKSPACE_MIGRATIONS,
    WorkspaceStateStore,
    preview_schema_version,
)
from app.services.orchestration.thread_recovery import (
    RecoveryStep,
    RecoverySteps,
    ThreadRecovery,
    ThreadRecoveryPendingError,
)


@pytest.fixture
def store(tmp_path):
    with closing(WorkspaceStateStore(workspace_root=tmp_path)) as database:
        yield database


@pytest.fixture
async def scope():
    owner = LifetimeScope("thread-recovery-test")
    try:
        yield owner
    finally:
        await owner.close()


async def _nothing(_session, _thread):
    return None


async def _empty(_session, _thread):
    return False


def _unexpected_scan(_cursor):
    pytest.fail("已经完成存量覆盖，不能再打开历史目录")


async def _start(recovery, scope, *, prepare=_nothing, resume=_nothing, pending=_empty, **options):
    await recovery.start(
        scope, pending=pending, prepare=prepare, resume=resume,
        page=options.pop("page", _unexpected_scan), threads=options.pop("threads", _unexpected_scan),
        **options,
    )


async def test_one_damaged_thread_does_not_block_next_page_or_sibling(store, scope):
    assert store.thread_recovery_coverage() is None
    ids = [("session", f"thread-{i:03d}") for i in range(71)]
    for key in reversed(ids):
        store.register_thread_recovery(*key)
    assert store.pending_thread_recoveries(after=ids[5], limit=2) == ids[6:8]
    damaged = True
    attempts = []
    completed = []

    async def prepare(session, thread):
        attempts.append((session, thread))
        if thread == ids[0][1] and damaged:
            raise ValueError("损坏的旧历史")

    async def resume(session, thread):
        completed.append((session, thread))

    recovery = ThreadRecovery(store)
    await _start(recovery, scope, prepare=prepare, resume=resume)
    await recovery.discovery
    assert sorted(attempts) == ids
    assert sorted(completed) == ids[1:]
    assert store.pending_thread_recoveries() == [ids[0]]
    assert [e["thread_id"] for e in recovery.failures] == [ids[0][1]]
    damaged = False
    await asyncio.gather(*(recovery.ensure_ready(*ids[0]) for _ in range(8)))
    assert sorted(completed) == ids
    assert store.pending_thread_recoveries() == []
    assert not recovery.failures


async def test_read_during_failed_recovery_observes_same_failure_without_retry(store, scope):
    key = ("session", "child")
    store.register_thread_recovery(*key)
    recovery = ThreadRecovery(store)
    entered, release = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def prepare(*_):
        nonlocal attempts
        attempts += 1
        entered.set()
        await release.wait()
        raise ValueError("原目标目录已丢失")

    await _start(recovery, scope, prepare=prepare)
    await entered.wait()
    reading = asyncio.create_task(recovery.ensure_ready(*key, observe=True))
    await asyncio.sleep(0)
    assert not reading.done()
    release.set()
    await reading
    await recovery.ensure_ready(*key, observe=True)
    assert attempts == 1 and recovery.failure(*key)["message"] == "原目标目录已丢失"
    with pytest.raises(ThreadRecoveryPendingError, match="原目标目录已丢失"):
        await recovery.ensure_ready(*key)
    assert attempts == 2 and store.has_thread_recovery(*key)


async def test_write_during_final_check_is_not_removed_by_stale_callback(store, scope):
    checked, resume, rechecked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    key = ("s", "t")
    current = False

    async def pending(*owner):
        assert owner == key
        snapshot = current
        if not checked.is_set():
            checked.set()
            await resume.wait()
        else:
            rechecked.set()
        return snapshot

    recovery = ThreadRecovery(store)
    await _start(recovery, scope, pending=pending)
    await recovery.discovery
    with recovery.writing(*key):
        assert store.has_thread_recovery(*key)
    await asyncio.wait_for(checked.wait(), 5)
    with recovery.writing(*key):
        current = True
    resume.set()
    await asyncio.wait_for(rechecked.wait(), 5)
    assert store.has_thread_recovery(*key)
    current = False
    await asyncio.to_thread(recovery.changed, *key)
    async with asyncio.timeout(5):
        while store.has_thread_recovery(*key):
            await asyncio.sleep(0.01)
    recovery.stop()
    with pytest.raises(RuntimeError, match="代次已关闭"), recovery.writing(*key):
        pytest.fail("已关闭的持有代次仍能写入")


async def test_crash_after_registration_before_business_commit_leaves_only_empty_candidate(store, scope):
    key = ("s", "t")
    first = ThreadRecovery(store)
    with pytest.raises(ValueError, match="提交失败"), first.writing(*key):
        raise ValueError("提交失败")
    assert store.has_thread_recovery(*key)
    first.stop()
    second = ThreadRecovery(store)
    await _start(second, scope)
    await second.discovery
    assert not store.has_thread_recovery(*key)


async def test_drain_keeps_candidate_until_original_admission_reopens(store, scope):
    store.register_thread_recovery("s", "t")
    started = []
    opened = False

    async def resume(*key):
        started.append(key)

    recovery = ThreadRecovery(store)
    await _start(recovery, scope, resume=resume, admission_open=lambda: opened)
    await recovery.discovery
    assert not started and store.has_thread_recovery("s", "t")
    opened = True
    await recovery.resume_deferred()
    assert started == [("s", "t")]
    assert not store.has_thread_recovery("s", "t")


async def test_workspace_migration_reenters_coverage_without_reopening_previous_sessions(tmp_path, scope):
    old = _WORKSPACE_MIGRATIONS[:36]
    with closing(SQLiteStateDatabase(
        path=tmp_path / ".bkyd/state/workspace.sqlite", schema_version=len(old), migrations=old,
    )):
        pass
    assert preview_schema_version(tmp_path) == 36
    with closing(WorkspaceStateStore(workspace_root=tmp_path)) as store:
        assert store.thread_recovery_coverage() == ""
        assert store.advance_thread_recovery_coverage(expected="", after="a")
        assert not store.advance_thread_recovery_coverage(expected="", after=None)
        store.register_thread_recovery("a", "original")

    attempted = []

    async def pending(session, thread):
        return (session, thread) == ("c", "pending")

    async def prepare(*key):
        attempted.append(key)

    with closing(WorkspaceStateStore(workspace_root=tmp_path)) as store:
        recovery = ThreadRecovery(store)
        await _start(
            recovery, scope, prepare=prepare, pending=pending,
            page=lambda after: {"a": [("b", False), ("c", True)], "c": []}[after],
            threads=lambda session: {"c": ("pending", "settled")}[session],
        )
        await recovery.discovery
        assert attempted == [("a", "original"), ("c", "pending")]
        assert store.pending_thread_recoveries() == [("c", "pending")]
        assert store.thread_recovery_coverage() is None
        recovery.stop()
        cold = ThreadRecovery(store)
        await _start(cold, scope)
        await cold.discovery
        assert store.pending_thread_recoveries() == []


@pytest.mark.parametrize("interrupt", ["before_commit", "after_commit", None])
async def test_coverage_recovers_an_earlier_key_after_discovery_pass(tmp_path, scope, monkeypatch, interrupt):
    """补登记发生在候选分页结束后，不能依赖下一次扫描或易丢的内存通知。"""
    with closing(SQLiteStateDatabase(
        path=tmp_path / ".bkyd/state/workspace.sqlite", schema_version=36, migrations=_WORKSPACE_MIGRATIONS[:36],
    )):
        pass
    earlier, last = ("a", "old"), ("z", "last")
    resumed = []

    async def pending(*key):
        return key == earlier and earlier not in resumed

    async def resume(*key):
        resumed.append(key)

    def page(cursor):
        return [] if cursor else [("a", True)]

    async def mount(store):
        recovery = ThreadRecovery(store)
        await _start(recovery, scope, resume=resume, pending=pending, page=page, threads=lambda _: ("old",))
        return recovery

    with closing(WorkspaceStateStore(workspace_root=tmp_path)) as store:
        store.register_thread_recovery(*last)
        register = store.register_thread_recovery

        def interrupted_register(*key):
            if key == earlier:
                if interrupt == "after_commit":
                    register(*key)
                raise asyncio.CancelledError
            return register(*key)

        if interrupt:
            monkeypatch.setattr(store, "register_thread_recovery", interrupted_register)
        recovery = await mount(store)
        if interrupt:
            with pytest.raises(asyncio.CancelledError):
                await recovery.discovery
            assert store.thread_recovery_coverage() == ""
            assert store.has_thread_recovery(*earlier) == (interrupt == "after_commit")
            assert earlier not in resumed
        else:
            await recovery.discovery
            assert resumed.count(earlier) == 1
        recovery.stop()

    with closing(WorkspaceStateStore(workspace_root=tmp_path)) as store:
        recovery = await mount(store)
        await recovery.discovery
        assert resumed.count(earlier) == 1
        assert store.thread_recovery_coverage() is None
        assert store.pending_thread_recoveries() == []
        recovery.stop()
        repeated = ThreadRecovery(store)
        await _start(repeated, scope, resume=resume)
        await repeated.discovery
        assert resumed.count(earlier) == 1


def test_recovery_binding_rejects_unpaired_checks_and_duplicates():
    def pending(_session, _thread):
        return False

    with pytest.raises(ValueError, match="接管"):
        RecoveryStep(pending)
    step = RecoveryStep(pending, prepare=_nothing)
    with pytest.raises(TypeError, match="source"):
        RecoverySteps(fork=step)
    with pytest.raises(ValueError, match="重复绑定"):
        RecoverySteps(*(step for _ in RecoverySteps._fields)).validate()


async def test_coverage_retains_unreadable_session_and_admits_later_page(store, scope):
    store.connection().execute("UPDATE thread_recovery_coverage SET after_session=''")
    ready = []

    def members(session):
        if session == "bad":
            raise ValueError("控制库损坏")
        return ("main",)

    async def resume(*key):
        ready.append(key)

    async def pending(*_key):
        return True

    recovery = ThreadRecovery(store)
    await _start(
        recovery, scope, resume=resume, pending=pending, threads=members,
        page=lambda after: {"": [("bad", True)], "bad": [("good", True)], "good": []}[after],
    )
    await recovery.discovery
    assert ready == [("good", "main")]
    assert store.thread_recovery_coverage() == ""
    assert [row["session_id"] for row in recovery.failures] == ["bad"]
    with pytest.raises(RuntimeError, match="重复启动"):
        await _start(recovery, scope)


async def test_coverage_and_first_input_share_one_check_and_one_handoff(store, scope):
    store.connection().execute("UPDATE thread_recovery_coverage SET after_session=''")
    entered, release = asyncio.Event(), asyncio.Event()
    checks, resumed = [], []

    async def pending(*key):
        checks.append(key)
        entered.set()
        await release.wait()
        return True

    async def resume(*key):
        resumed.append(key)

    recovery = ThreadRecovery(store)
    await _start(
        recovery, scope, pending=pending, resume=resume,
        page=lambda after: [] if after else [("s", True)], threads=lambda _: ("t",),
    )
    await asyncio.wait_for(entered.wait(), 5)
    first = asyncio.create_task(recovery.ensure_ready("s", "t"))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, recovery.discovery)
    assert resumed == [("s", "t")]
    assert checks == [("s", "t")] * 2  # 补登记一次，接管后复核一次。


async def test_one_slow_candidate_does_not_hold_a_whole_batch(store, scope):
    for i in range(71):
        store.register_thread_recovery("s", f"{i:03d}")
    last = asyncio.Event()
    release = asyncio.Event()

    async def resume(_session, thread):
        if thread == "000":
            await release.wait()
        if thread == "070":
            last.set()

    recovery = ThreadRecovery(store)
    await _start(recovery, scope, resume=resume)
    try:
        await asyncio.wait_for(last.wait(), 5)
    finally:
        release.set()
    await recovery.discovery
    assert store.pending_thread_recoveries() == []


async def test_unwritable_shared_index_prevents_business_admission(store, scope, monkeypatch):
    recovery = ThreadRecovery(store)
    await _start(recovery, scope)
    await recovery.discovery

    def broken(*_key):
        raise OSError("索引不可写")

    monkeypatch.setattr(store, "register_thread_recovery", broken)
    with pytest.raises(OSError, match="索引不可写"), recovery.writing("a", "b"):
        pytest.fail("登记失败后仍接纳业务工作")
    with pytest.raises(RuntimeError, match="工作区恢复索引"):
        await recovery.ensure_ready("other", "healthy")


async def test_settlement_before_mount_is_rechecked_without_dispatch(store, scope):
    recovery = ThreadRecovery(store)
    checks = []

    async def pending(*key):
        checks.append(key)
        return False

    async def forbidden(*_key):
        pytest.fail("本代刚刚提交的新工作不重复接管")

    with recovery.writing("s", "t"):
        recovery.changed("s", "t")
    await _start(recovery, scope, pending=pending, prepare=forbidden, resume=forbidden)
    await recovery.discovery
    assert checks == [("s", "t")]
    assert store.pending_thread_recoveries() == []


async def test_old_generation_cannot_dispatch_after_prepare(store, scope):
    recovery = ThreadRecovery(store)
    recovery.register_pending("s", "t")

    async def prepare(*_key):
        recovery.stop()

    async def forbidden(*_key):
        pytest.fail("失效代次不得派发或核销")

    await _start(recovery, scope, prepare=prepare, resume=forbidden, pending=forbidden)
    await recovery.discovery
    assert store.pending_thread_recoveries() == [("s", "t")]


async def test_async_handoff_failure_survives_earlier_verification(store, scope):
    key = ("session", "inbox")
    entered, release = asyncio.Event(), asyncio.Event()
    resumed = []

    async def pending(*_key):
        entered.set()
        await release.wait()
        return False

    async def resume(*key):
        resumed.append(key)

    recovery = ThreadRecovery(store)
    await _start(recovery, scope, pending=pending, resume=resume)
    await recovery.discovery
    with recovery.writing(*key):
        pass
    await asyncio.wait_for(entered.wait(), 3)
    recovery.report_failure(*key, "communication", RuntimeError("收件未提交"))
    release.set()
    await asyncio.sleep(0)
    assert store.has_thread_recovery(*key)
    assert recovery.failure(*key)["stage"] == "communication"
    await recovery.ensure_ready(*key)
    assert resumed == [key]
    assert recovery.failure(*key) is None
    assert not store.has_thread_recovery(*key)


async def test_handoff_failure_during_resume_requires_a_fresh_handoff(store, scope):
    recovery = ThreadRecovery(store)
    key = ("session", "result")
    recovery.register_pending(*key)
    attempts = []

    async def resume(*owner):
        attempts.append(owner)
        if len(attempts) == 1:
            recovery.report_failure(*owner, "delegated_result", RuntimeError("目标回执读取失败"))

    await _start(recovery, scope, resume=resume)
    await recovery.discovery
    assert recovery.failure(*key)["stage"] == "delegated_result"
    assert store.has_thread_recovery(*key)
    await asyncio.gather(*(recovery.ensure_ready(*key) for _ in range(6)))
    assert attempts == [key, key]
    assert not store.has_thread_recovery(*key)
    assert recovery.failure(*key) is None


async def test_single_slot_cross_delivery_retry_does_not_join_its_own_source(store, scope, monkeypatch):
    recovery = ThreadRecovery(store)
    monkeypatch.setattr(recovery, "_DISCOVERY_CONCURRENCY", 1)
    for thread in ("a", "b"):
        store.register_thread_recovery("s", thread)
    calls = []

    async def resume(session, thread):
        calls.append(thread)
        if len(calls) <= 2:
            raise RuntimeError("目标暂时不可读")
        await recovery.ensure_ready(session, "b" if thread == "a" else "a")

    await _start(recovery, scope, resume=resume)
    await recovery.discovery
    assert len(recovery.failures) == 2
    await asyncio.wait_for(recovery.ensure_ready("s", "a"), 3)
    assert calls == ["a", "b", "a", "b"]
    assert store.pending_thread_recoveries() == []
    recovery.report_failure("s", "a", "communication", RuntimeError("已完成后的过期回调"))
    assert not recovery.failures


async def test_unreadable_coverage_item_is_registered_before_cursor_moves(store, scope):
    store.connection().execute("UPDATE thread_recovery_coverage SET after_session=''")
    recovery = ThreadRecovery(store)
    broken = True

    async def pending(*_key):
        if broken:
            raise OSError("读取回执失败")
        return False

    await _start(recovery, scope, pending=pending,
                 page=lambda after: [] if after else [("s", True)], threads=lambda _: ("t",))
    await recovery.discovery
    assert store.thread_recovery_coverage() is None
    assert store.pending_thread_recoveries() == [("s", "t")]
    assert recovery.failure("s", "t")["stage"] == "coverage"
    broken = False
    await recovery.ensure_ready("s", "t")
    assert not recovery.failures
    assert store.pending_thread_recoveries() == []
