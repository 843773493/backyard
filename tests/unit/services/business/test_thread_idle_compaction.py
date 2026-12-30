import asyncio
from contextlib import nullcontext, suppress
from datetime import UTC, datetime, timedelta
from threading import RLock
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.session_control_store.contracts import ThreadSelection
from app.services.business.thread_idle_compaction import (
    ForkIdleTiming,
    ThreadIdleCompaction,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.config_service.config_agents import (
    DerivedTaskModelSettings,
    IdleCompactionSettings,
)
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from app.services.infrastructure.workspace_state_store.thread_idle import (
    ThreadIdlePeriod,
)


@pytest.fixture
def idle(empty_workspace_scope):
    _, root = empty_workspace_scope
    store = WorkspaceStateStore(workspace_root=root)
    config = Mock(spec=ConfigService)
    config.publication_lock = RLock()
    config.use_snapshot.return_value = nullcontext()
    config.get_model_plan.return_value = {"model_plan_id": "cheap", "models": [{"provider_id": "cheap-provider"}]}
    config.derived_authorization_continuous.return_value = True
    clock = SimpleNamespace(wall=datetime(2026, 1, 1, tzinfo=UTC), tick=0.0)

    def build():
        return ThreadIdleCompaction(
            store, config, wall=lambda: clock.wall, monotonic=lambda: clock.tick,
            selection=lambda _session, _thread: ThreadSelection("agent", "default"),
        )

    try:
        yield build, clock, store, config
    finally:
        store.close()


async def accept(_session, _thread, claim):
    return claim()


@pytest.mark.asyncio
async def test_clock_forward_preserves_monotonic_quiet_period_and_duplicate_settlement(idle):
    build, clock, _, config = idle
    config.idle_compaction_authorization.return_value = (
        IdleCompactionSettings(DerivedTaskModelSettings(True, "cheap"), 60, "at_deadline"), 1,
    )
    runtime = build()
    prepare = AsyncMock()
    runtime.settled("session", "thread", "finished", "agent")

    clock.wall += timedelta(minutes=20)
    assert await runtime.process_due(accept, prepare) == 1
    assert await runtime.process_due(accept, prepare) == 0
    prepare.assert_not_awaited()

    clock.wall += timedelta(minutes=1)
    clock.tick += 60
    assert await runtime.process_due(accept, prepare) == 1
    runtime.settled("session", "thread", "finished", "agent")
    assert await runtime.process_due(accept, prepare) == 0
    prepare.assert_awaited_once()


@pytest.mark.asyncio
async def test_restart_skips_missed_deadline_and_keeps_future_period(idle):
    build, clock, _, config = idle
    config.idle_compaction_authorization.return_value = (
        IdleCompactionSettings(DerivedTaskModelSettings(True, "cheap"), 60, "at_deadline"), 1,
    )
    before = build()
    before.settled("session", "missed", "first", "agent")
    clock.wall += timedelta(seconds=45)
    before.settled("session", "future", "second", "agent")
    clock.wall += timedelta(seconds=20)
    after = build()
    prepare = AsyncMock()
    assert await after.process_due(accept, prepare) == 1
    prepare.assert_not_awaited()
    clock.wall += timedelta(seconds=40)
    assert await after.process_due(accept, prepare) == 1
    prepare.assert_awaited_once()
    assert prepare.call_args.args[0].thread_id == "future"


@pytest.mark.asyncio
async def test_wall_clock_rollback_waits_for_due_index_even_after_one_monotonic_hour(idle):
    build, clock, _, config = idle
    config.idle_compaction_authorization.return_value = (
        IdleCompactionSettings(DerivedTaskModelSettings(True, "cheap"), 3600, "at_deadline"), 1,
    )
    runtime = build()
    prepare = AsyncMock()
    runtime.settled("session", "thread", "finished", "agent")
    clock.wall -= timedelta(hours=2)
    clock.tick += 3600
    assert await runtime.process_due(accept, prepare) == 0
    prepare.assert_not_awaited()
    clock.wall += timedelta(hours=3)
    assert await runtime.process_due(accept, prepare) == 1
    assert await runtime.process_due(accept, prepare) == 0
    prepare.assert_awaited_once()


@pytest.mark.asyncio
async def test_empty_timer_sleeps_until_registration_then_ignores_cleared_deadline(idle, monkeypatch):
    build, clock, store, config = idle
    config.idle_compaction_authorization.return_value = (
        IdleCompactionSettings(DerivedTaskModelSettings(True, "cheap"), 60, "at_deadline"), 1,
    )
    runtime = build()
    owner = store.thread_idle_periods
    read_deadlines = Mock(wraps=owner.deadlines)
    monkeypatch.setattr(owner, "deadlines", read_deadlines)
    prepare = AsyncMock()
    task = asyncio.create_task(runtime.run(accept, prepare))
    try:
        for _ in range(3):
            await asyncio.sleep(0)
        read_deadlines.assert_called_once()
        runtime.settled("session", "thread", "finished", "agent")
        clock.wall += timedelta(minutes=1)
        clock.tick += 60
        for _ in range(3):
            await asyncio.sleep(0)
        prepare.assert_awaited_once()
        runtime.settled("session", "thread", "new-boundary", "agent")
        runtime.clear("session", "thread", deleted=True)
        clock.wall += timedelta(minutes=1)
        clock.tick += 60
        for _ in range(3):
            await asyncio.sleep(0)
        prepare.assert_awaited_once()
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("configured", [None, "cheap"])
def test_idle_default_change_only_invalidates_inherited_period(idle, configured):
    build, _, store, config = idle
    config.idle_compaction_authorization.return_value = (
        IdleCompactionSettings(DerivedTaskModelSettings(True, configured), 60, "next_activity"), 1,
    )
    changed = ("session_defaults", "model_plan_by_agent", "agent")
    config.derived_authorization_continuous.side_effect = lambda cursor, paths: cursor == 1 and changed not in paths
    runtime = build()
    runtime.settled("session", "thread", "finished", "agent")
    runtime.enter("session", "thread", "next")
    period = store.thread_idle_periods.for_execution("session", "thread", "next")
    assert (runtime.policy(period) is None) == (configured is None)
    paths = config.derived_authorization_continuous.call_args.args[1]
    assert (("agents", "agent", "model_plan_id") in paths) == (configured is None)
    assert ("llm", "model_plans", "cheap") in paths


@pytest.mark.asyncio
async def test_only_first_execution_owns_next_activity_and_revocation_sticks(idle):
    build, clock, store, config = idle
    config.idle_compaction_authorization.return_value = (
        IdleCompactionSettings(DerivedTaskModelSettings(True, "cheap"), 60, "next_activity"), 1,
    )
    runtime = build()
    runtime.settled("session", "thread", "finished", "agent")
    clock.wall += timedelta(seconds=60)
    clock.tick += 60
    runtime.enter("session", "thread", "first")
    runtime.enter("session", "thread", "second")
    assert runtime.check_first_request("session", "thread", "second", "agent") is None
    assert runtime.check_first_request("session", "thread", "first", "other-agent") is None
    period, _ = runtime.check_first_request("session", "thread", "first", "agent")
    assert runtime.check_first_request("session", "thread", "first", "agent") is None
    assert runtime.claim_for_execution(period, "first")
    assert not runtime.claim_for_execution(period, "first")
    prepare = AsyncMock()
    assert await runtime.process_due(accept, prepare) == 0
    prepare.assert_not_awaited()
    config.derived_authorization_continuous.return_value = False
    assert runtime.policy(period) is None
    runtime.clear("session", "thread")
    assert store.thread_idle_periods.claimed("session", "thread", period.boundary_id) is None


def test_restored_agent_timing_revokes_prepared_fork_candidate(idle):
    build, clock, _, config = idle
    config.idle_compaction_authorization.return_value = (
        IdleCompactionSettings(DerivedTaskModelSettings(True, "cheap"), 3600, "at_deadline"), 1,
    )
    runtime = build()
    runtime.fork_published("session", "thread", "fork", "agent", clock.wall.isoformat(),
                           ForkIdleTiming(config_cursor=1, quiet_seconds=60, trigger="next_activity"), live=True)
    clock.wall += timedelta(seconds=60)
    clock.tick += 60
    runtime.enter("session", "thread", "execution")
    period, _ = runtime.check_first_request("session", "thread", "execution", "agent")
    assert runtime.claim_for_execution(period, "execution")
    adopt = Mock(return_value="adopted")
    assert runtime.adopt_if_authorized(period, wait_until=None, adopt=adopt) == "adopted"
    runtime.restore_agent_timing("session", "thread")
    assert runtime.adopt_if_authorized(period, wait_until=None, adopt=adopt) is None
    adopt.assert_called_once_with()


@pytest.mark.parametrize("count", [1_000, 10_000])
def test_due_read_uses_partial_index_and_fixed_page(idle, count):
    _, clock, store, _ = idle
    now = clock.wall.timestamp()
    with store.connection() as conn:
        conn.executemany(
            "INSERT INTO thread_idle_periods (session_id,thread_id,boundary_id,agent_id,config_cursor,"
            "run_generation,settled_at,settled_tick,due_at,trigger) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (("s", f"t{i:05}", str(i), "agent", 1, "old", now - 60, 0, now, "at_deadline")
             for i in range(count)),
        )
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT session_id, thread_id FROM thread_idle_periods "
            "WHERE trigger = 'at_deadline' AND entered_by IS NULL AND timer_consumed = 0 AND due_at <= ? "
            "ORDER BY due_at, session_id, thread_id LIMIT 64", (now,),
        ).fetchall()
    assert "SEARCH thread_idle_periods USING INDEX thread_idle_deadline" in plan[0][3]
    page = store.thread_idle_periods.deadlines(now)
    assert len(page) == 64
    assert page[0] == ThreadIdlePeriod(
        "s", "t00000", "0", "agent", 1, "old", now - 60, 0, now, "at_deadline",
    )
