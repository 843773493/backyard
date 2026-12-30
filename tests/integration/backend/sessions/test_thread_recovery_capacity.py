"""用真实 WorkspaceStateStore / ThreadRecovery owner 做启动与写入容量取样。"""
from __future__ import annotations

import asyncio
import json
import time
import tracemalloc
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psutil
import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.core.session_catalog_store import SessionCatalogStore
from app.core.workspace_identity import load_or_create_workspace_id
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from app.services.orchestration.thread_recovery import ThreadRecovery
from tests.harness.python.run_context import TestRunContext
from tests.support.canonical_id_at import session_id_at, thread_id_at


def _directory_bytes(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _make_store(root: Path) -> WorkspaceStateStore:
    root.mkdir(parents=True, exist_ok=True)
    store = WorkspaceStateStore(workspace_root=root)
    return store


async def _no_pending(_session: str, _thread: str) -> bool:
    return False


async def _gather_with_rss_sample(
    recoveries: list[ThreadRecovery], process: psutil.Process,
) -> tuple[float, int]:
    started = time.perf_counter()
    work = asyncio.ensure_future(asyncio.gather(*(item.discovery for item in recoveries)))
    peak_rss = process.memory_info().rss
    while not work.done():
        peak_rss = max(peak_rss, process.memory_info().rss)
        await asyncio.sleep(0.001)
    await work
    peak_rss = max(peak_rss, process.memory_info().rss)
    return time.perf_counter() - started, peak_rss


@pytest.mark.asyncio
async def test_thread_recovery_100_workspaces_and_16x128_capacity() -> None:
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    results: dict[str, object] = {
        "schema_version": 1,
        "scope": "真实新工作区 WorkspaceStateStore 与 ThreadRecovery owner；无 Gateway、Workbench 或 Rollout 业务写入",
        "steady_state_100_workspaces_3_pending_threads": {},
        "concurrency_16_sessions_128_threads": {},
    }
    steady_root = context.run_root / "workspace" / "steady-state-100"
    steady_root.mkdir(parents=True)
    workspace_roots = [steady_root / f"ws-{index:03d}" for index in range(100)]

    async def no_op(_session: str, _thread: str) -> None:
        return None

    # 新工作区没有历史 Catalog，owner 初始化时把覆盖标记置为已完成。
    # 先实际启动/关闭 100 个 owner，再关库；随后重开并只在全体合计登记 3 个候选。
    initial_stores = [_make_store(root) for root in workspace_roots]
    initial_page_calls = 0
    initial_thread_reads = 0
    initial_scopes = []
    for index, store in enumerate(initial_stores):
        scope = LifetimeScope(f"fresh-coverage-{index}")
        initial_scopes.append(scope)

        def page(_after: str) -> list[tuple[str, bool]]:
            nonlocal initial_page_calls
            initial_page_calls += 1
            return []

        def threads(_session: str) -> tuple[str, ...]:
            nonlocal initial_thread_reads
            initial_thread_reads += 1
            return ()

        await ThreadRecovery(store).start(
            scope, pending=_no_pending, prepare=no_op, resume=no_op,
            page=page, threads=threads,
        )
    await asyncio.gather(*(scope.close() for scope in initial_scopes))
    assert all(store.thread_recovery_coverage() is None for store in initial_stores)
    for store in initial_stores:
        store.close()
    assert initial_page_calls == initial_thread_reads == 0

    process = psutil.Process()
    io_before = process.io_counters()
    rss_before = process.memory_info().rss
    startup_started = time.perf_counter()
    stores = [_make_store(root) for root in workspace_roots]
    assert all(store.thread_recovery_coverage() is None for store in stores)
    candidate_owners = (0, 49, 99)
    candidate_keys = (("session-000", "thread-000"), ("session-049", "thread-049"), ("session-099", "thread-099"))
    for owner_index, (session_id, thread_id) in zip(candidate_owners, candidate_keys, strict=True):
        stores[owner_index].register_thread_recovery(session_id, thread_id)

    page_calls = 0
    thread_reads = 0
    pending_checks = 0
    prepare_calls = 0
    resume_calls = 0
    recoveries: list[ThreadRecovery] = []
    startup_scopes: list[LifetimeScope] = []

    async def pending(_session: str, _thread: str) -> bool:
        nonlocal pending_checks
        pending_checks += 1
        return False

    async def prepare(_session: str, _thread: str) -> None:
        nonlocal prepare_calls
        prepare_calls += 1

    async def resume(_session: str, _thread: str) -> None:
        nonlocal resume_calls
        resume_calls += 1

    for index, store in enumerate(stores):
        def no_catalog(_after: str) -> list[tuple[str, bool]]:
            nonlocal page_calls
            page_calls += 1
            raise AssertionError("coverage 已完成，常态启动不得读取 Catalog")

        def no_threads(_session: str) -> tuple[str, ...]:
            nonlocal thread_reads
            thread_reads += 1
            raise AssertionError("coverage 已完成，常态启动不得查询 Catalog Thread")

        recovery = ThreadRecovery(store)
        scope = LifetimeScope(f"steady-{index}")
        recoveries.append(recovery)
        startup_scopes.append(scope)
        await recovery.start(
            scope, pending=pending, prepare=prepare, resume=resume,
            page=no_catalog, threads=no_threads,
        )

    db_bytes_before = sum(_directory_bytes(root / ".bkyd/state") for root in workspace_roots)
    tracemalloc.start()
    recovery_seconds, rss_peak = await _gather_with_rss_sample(recoveries, process)
    allocated_current, allocated_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    db_bytes_after = sum(_directory_bytes(root / ".bkyd/state") for root in workspace_roots)
    startup_seconds = time.perf_counter() - startup_started
    io_after = process.io_counters()
    rss_after = process.memory_info().rss
    assert page_calls == thread_reads == 0
    assert pending_checks == prepare_calls == resume_calls == 3
    assert all(not store.pending_thread_recoveries() for store in stores)
    results["steady_state_100_workspaces_3_pending_threads"] = {
        "coverage_completed_before_reopen": True,
        "mounted_workspaces": 100,
        "pending_threads_total": 3,
        "candidate_owner_workspace_indexes": candidate_owners,
        "startup_reopen_register_and_recovery_seconds": startup_seconds,
        "recovery_completion_seconds": recovery_seconds,
        "catalog_page_calls": page_calls,
        "catalog_thread_reads": thread_reads,
        "pending_checks": pending_checks,
        "prepare_calls": prepare_calls,
        "resume_calls": resume_calls,
        "cumulative_process_read_bytes": io_after.read_bytes - io_before.read_bytes,
        "cumulative_process_write_bytes": io_after.write_bytes - io_before.write_bytes,
        "cumulative_process_read_operations": io_after.read_count - io_before.read_count,
        "cumulative_process_write_operations": io_after.write_count - io_before.write_count,
        "state_db_bytes_before_recovery": db_bytes_before,
        "state_db_bytes_after_recovery": db_bytes_after,
        "state_db_net_delta_bytes": db_bytes_after - db_bytes_before,
        "rss_before_bytes": rss_before,
        "rss_peak_during_recovery_bytes": rss_peak,
        "rss_after_bytes": rss_after,
        "rss_net_delta_bytes": rss_after - rss_before,
        "python_allocated_current_bytes": allocated_current,
        "python_allocated_peak_bytes": allocated_peak,
    }
    await asyncio.gather(*(scope.close() for scope in startup_scopes))
    for store in stores:
        store.close()

    # 16 前台会话各有 8 个 Thread。恢复用例完成后，128 个写入者同时持有
    # ThreadRecovery.writing，并持续产生短记录；这验证 owner 的候选登记/核销
    # 与 SQLite 写入压力，不模拟模型或页面渲染。
    concurrency_root = context.run_root / "workspace" / "concurrency-16x128"
    concurrency_root.mkdir()
    stores = []
    recoveries = []
    scopes = []
    max_active = 0
    active = 0
    produced = Counter()
    concurrency_pending_checks = 0
    for session_index in range(16):
        root = concurrency_root / f"ws-{session_index:02d}"
        root.mkdir()
        store = _make_store(root)
        stores.append(store)
        session_id = f"session-{session_index:02d}"
        for thread_index in range(8):
            store.register_thread_recovery(session_id, f"thread-{thread_index:02d}")

        async def pending(_session: str, _thread: str) -> bool:
            nonlocal concurrency_pending_checks
            concurrency_pending_checks += 1
            return False

        async def no_op(_session: str, _thread: str) -> None:
            return None

        recovery = ThreadRecovery(store)
        scope = LifetimeScope(f"live-session-{session_index:02d}")
        scopes.append(scope)
        recoveries.append(recovery)
        await recovery.start(
            scope, pending=pending, prepare=no_op, resume=no_op,
            page=lambda after, session=session_id: [(session, True)] if session > after else [],
            threads=lambda session=session_id: tuple(f"thread-{index:02d}" for index in range(8)),
        )
    await asyncio.gather(*(recovery.discovery for recovery in recoveries))

    started = time.perf_counter()

    async def produce(recovery: ThreadRecovery, session_id: str, thread_id: str, path: Path) -> None:
        nonlocal active, max_active
        with recovery.writing(session_id, thread_id):
            active += 1
            max_active = max(max_active, active)
            try:
                until = time.perf_counter() + 0.25
                while time.perf_counter() < until:
                    with path.open("ab") as stream:
                        stream.write(b"thread-update\n")
                    produced[(session_id, thread_id)] += 1
                    await asyncio.sleep(0.01)
            finally:
                active -= 1

    await asyncio.gather(*(
        produce(
            recoveries[session_index], f"session-{session_index:02d}", f"thread-{thread_index:02d}",
            concurrency_root / f"ws-{session_index:02d}" / f"thread-{thread_index:02d}.log",
        )
        for session_index in range(16) for thread_index in range(8)
    ))
    producer_seconds = time.perf_counter() - started
    assert max_active == 128
    assert len(produced) == 128 and min(produced.values()) >= 10
    assert concurrency_pending_checks == 128 * 2
    results["concurrency_16_sessions_128_threads"] = {
        "sessions": 16,
        "threads_per_session": 8,
        "concurrently_active_producers": max_active,
        "producer_window_seconds": producer_seconds,
        "records_per_thread_min": min(produced.values()),
        "records_per_thread_max": max(produced.values()),
        "records_total": sum(produced.values()),
        "state_database_bytes_after_production": sum(
            _directory_bytes(store.workspace_root / ".bkyd/state") for store in stores
        ),
        "thread_log_bytes": sum(path.stat().st_size for path in concurrency_root.glob("ws-*/*.log")),
        "candidate_pending_checks": concurrency_pending_checks,
        "scope": "ThreadRecovery.writing + WorkspaceStateStore SQLite 与合成 append；无模型、Gateway、Workbench/渲染",
    }
    await asyncio.gather(*(scope.close() for scope in scopes))
    for store in stores:
        store.close()

    output = context.artifacts_dir / "thread-recovery-capacity.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    assert results["steady_state_100_workspaces_3_pending_threads"]["catalog_page_calls"] == 0


@pytest.mark.asyncio
async def test_thread_recovery_idle_history_gradient() -> None:
    """真实 catalog 历史增长时，已完成覆盖后的稀疏候选恢复保持独立。"""
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    process = psutil.Process()
    root = context.run_root / "workspace" / "idle-history-gradient"
    root.mkdir(parents=True)
    samples: list[dict[str, object]] = []
    start_at = datetime(2026, 1, 1, tzinfo=UTC)

    async def no_op(_session: str, _thread: str) -> None:
        return None

    for history_size in (0, 10, 50):
        sample_root = root / f"history-{history_size:02d}"
        sample_root.mkdir()
        workspaces = [sample_root / f"ws-{index:03d}" for index in range(100)]
        shared_started = time.perf_counter()
        stores = [_make_store(path) for path in workspaces]
        shared_initialization_seconds = time.perf_counter() - shared_started
        catalogs: list[SessionCatalogStore] = []
        candidates = (0, 49, 99)
        history_seed_started = time.perf_counter()
        for workspace_index, workspace in enumerate(workspaces):
            workspace_id = load_or_create_workspace_id(workspace)
            catalog = SessionCatalogStore(
                workspace / ".bkyd/navigation/session-catalog.sqlite",
                workspace / ".bkyd/sessions",
            )
            catalogs.append(catalog)
            # 旧历史直接经真实 catalog 写入；这些会话不创建 session 存储，
            # 测得对象是目录历史，不应混入 Rollout 历史 I/O。
            for item in range(history_size):
                moment = start_at + timedelta(milliseconds=workspace_index * (history_size + 1) + item + 1)
                session_id = session_id_at(moment)
                catalog.create_session_node(
                    session_id, workspace_id, None, f"闲置历史 {item}", moment,
                    f"sessions/{moment:%Y/%m/%d}/{session_id}", thread_id_at(moment),
                )
        history_seed_seconds = time.perf_counter() - history_seed_started
        for catalog in catalogs:
            catalog.close()

        scopes: list[LifetimeScope] = []
        recoveries: list[ThreadRecovery] = []
        page_calls = 0
        thread_reads = 0
        pending_checks = 0
        recovery_started = time.perf_counter()
        for workspace_index, store in enumerate(stores):
            if workspace_index in candidates:
                candidate_at = start_at + timedelta(days=2, seconds=workspace_index)
                store.register_thread_recovery(session_id_at(candidate_at), thread_id_at(candidate_at))
            scope = LifetimeScope(f"history-{history_size}-{workspace_index}")
            scopes.append(scope)
            recovery = ThreadRecovery(store)
            recoveries.append(recovery)

            def no_catalog(_after: str) -> list[tuple[str, bool]]:
                nonlocal page_calls
                page_calls += 1
                raise AssertionError("覆盖完成后不应在恢复发现中扫描目录历史")

            def no_threads(_session: str) -> tuple[str, ...]:
                nonlocal thread_reads
                thread_reads += 1
                raise AssertionError("覆盖完成后不应枚举历史 Thread")

            async def pending(_session: str, _thread: str) -> bool:
                nonlocal pending_checks
                pending_checks += 1
                return False

            await recovery.start(
                scope, pending=pending, prepare=no_op, resume=no_op,
                page=no_catalog, threads=no_threads,
            )
        # 包含 owner.start 的覆盖读取、候选加载、调度及精确恢复完成。
        await asyncio.gather(*(recovery.discovery for recovery in recoveries))
        recovery_seconds = time.perf_counter() - recovery_started
        assert page_calls == thread_reads == 0
        assert pending_checks == len(candidates)
        assert all(store.pending_thread_recoveries() == [] for store in stores)
        samples.append({
            "idle_catalog_sessions_per_workspace": history_size,
            "idle_catalog_sessions_total": history_size * len(stores),
            "mounted_workspaces": len(stores),
            "pending_threads": len(candidates),
            "history_seed_seconds": history_seed_seconds,
            "workspace_store_mount_seconds": shared_initialization_seconds,
            "start_through_recovery_completion_seconds": recovery_seconds,
            "catalog_page_calls_during_discovery": page_calls,
            "catalog_thread_reads_during_discovery": thread_reads,
            "pending_checks": pending_checks,
            "remaining_candidates": sum(len(store.pending_thread_recoveries()) for store in stores),
            "resident_rss_bytes": process.memory_info().rss,
        })
        await asyncio.gather(*(scope.close() for scope in scopes))
        for store in stores:
            store.close()

    output = context.artifacts_dir / "thread-recovery-idle-history-gradient.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({
        "scope": "真实 WorkspaceStateStore + SessionCatalogStore；无 Gateway/Backend 容器，无物理 Session/Rollout 历史",
        "samples": samples,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
