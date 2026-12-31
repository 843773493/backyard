"""工作区只保存有未结工作的 Thread 身份，结果与推进依据仍由各业务持有。"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import RLock
from typing import TYPE_CHECKING, NamedTuple

from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.core.key_lock_pool import KeyLockPool
from app.core.shielded_cleanup import run_sync_shielded

if TYPE_CHECKING:
    from app.services.infrastructure.workspace_state_store import WorkspaceStateStore

logger = logging.getLogger(__name__)
Key = tuple[str, str]
Check = Callable[[str, str], Awaitable[bool]]
Recover = Callable[[str, str], Awaitable[object]]


@dataclass(frozen=True, slots=True)
class RecoveryStep:
    """一个持久义务的精确检查与接管操作，由工作区容器一起装配。"""

    pending: Callable[[str, str], bool]
    prepare: Recover | None = None
    resume: Recover | None = None

    def __post_init__(self) -> None:
        callbacks = (self.prepare, self.resume)
        if not callable(self.pending) or not any(callbacks) or any(
            callback is not None and not callable(callback) for callback in callbacks
        ):
            raise ValueError("恢复步骤需要精确检查和至少一个接管或推进操作")


class RecoverySteps(NamedTuple):
    """必填 owner 与执行顺序只声明一次，容器按名装配。"""

    fork: RecoveryStep
    memory: RecoveryStep
    session: RecoveryStep
    execution: RecoveryStep
    background: RecoveryStep
    initial: RecoveryStep
    communication: RecoveryStep
    source: RecoveryStep

    def validate(self) -> None:
        if not all(isinstance(step, RecoveryStep) for step in self):
            raise ValueError("工作区恢复步骤缺失")
        if len({step.pending for step in self}) != len(self):
            raise ValueError("工作区恢复步骤重复绑定")


@dataclass(slots=True)
class _Candidate:
    writers: int = 0
    revision: int = 0
    prepared: bool = False
    restored: bool = False
    observing: asyncio.Event | None = None


class ThreadRecoveryPendingError(RuntimeError):
    """单个 Thread 未完成对账，其他 Thread 仍可准入。"""


class RecoveryOwnershipError(RuntimeError):
    """同一工作区仍持有活动写权，禁止继续开放新执行。"""


class ThreadRecovery:
    """同一挂载代次共享准入和核销。仅在首次登记和最终撤销时写工作区库。"""

    _DISCOVERY_CONCURRENCY = 4

    def __init__(self, store: WorkspaceStateStore) -> None:
        self._store = store
        self._lock = RLock()
        self._cover_locks = KeyLockPool()
        self._unresolved: dict[str, dict[str, str]] = {}
        self._live: dict[Key, _Candidate] = {}
        self._failures: dict[Key, dict[str, str]] = {}
        self._inflight: dict[Key, asyncio.Future[object]] = {}
        self._dirty: set[Key] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._scope: LifetimeScope | None = None
        self._stopped = False
        self._discovering = False
        self._admission_open: Callable[[], bool] = lambda: True
        self._coverage: str | None = None
        self._pending: Check
        self._prepare: Recover
        self._resume: Recover
        self._fatal: BaseException | None = None

    @property
    def failures(self) -> list[dict[str, str]]:
        self.assert_healthy()
        return [*self._unresolved.values(), *self._failures.values()]

    def failure(self, session_id: str, thread_id: str) -> dict[str, str] | None:
        self.assert_healthy()
        return self._failures.get((session_id, thread_id))

    def assert_healthy(self) -> None:
        if self._fatal is not None:
            raise RuntimeError("工作区恢复索引或发现任务失败") from self._fatal

    def _register(self, key: Key, *, writing: bool = False) -> _Candidate:
        with self._lock:
            self.assert_healthy()
            if self._stopped:
                raise RuntimeError("工作区恢复代次已关闭")
            if (state := self._live.get(key)) is None:
                try:
                    fresh = self._store.register_thread_recovery(*key)
                except Exception as error:
                    self._fatal = error
                    raise
                # 仅原入口正在提交的新工作无需启动接管。存量补入必须按原身份恢复。
                owned = writing and fresh
                state = self._live[key] = _Candidate(prepared=owned, restored=owned)
            return state

    @contextmanager
    def writing(self, session_id: str, thread_id: str) -> Iterator[None]:
        """写前持久登记。跨库失败允许留下空行，不能留下找不到的工作。"""
        key = session_id, thread_id
        with self._lock:
            state = self._register(key, writing=True)
            state.writers += 1
            state.revision += 1
        try:
            yield
        finally:
            with self._lock:
                state.writers -= 1
            self.changed(*key)

    def changed(self, session_id: str, thread_id: str) -> None:
        key = session_id, thread_id
        with self._lock:
            if self._stopped or (state := self._live.get(key)) is None:
                return
            state.revision += 1
            if state.writers or key in self._dirty:
                return
            self._dirty.add(key)
            if self._loop is not None and self._scope is not None:
                self._loop.call_soon_threadsafe(self._schedule, key)

    def register_pending(self, session_id: str, thread_id: str) -> None:
        """原 owner 发现精确未结身份后先登记；实际读取交给逐 Thread worker。"""
        with self._lock:
            self._register((session_id, thread_id))
            self.changed(session_id, thread_id)

    def _schedule(self, key: Key) -> None:
        with self._lock:
            if self._stopped or self._scope is None or self._scope.state != "open" or key in self._inflight:
                return
            if key not in self._live or key in self._failures:
                self._dirty.discard(key)
                return
            if key in self._dirty:
                self._launch(key)

    def _launch(self, key: Key) -> asyncio.Future[object]:
        if (task := self._inflight.get(key)) is not None:
            return task
        self.assert_healthy()
        if self._scope is None or self._scope.state != "open" or self._stopped:
            raise RuntimeError("工作区恢复尚未开放")
        task = self._scope.start_task(lambda: self._run(key), label=f"recover:{key[0]}:{key[1]}")
        self._inflight[key] = task
        return task

    async def ensure_ready(self, session_id: str, thread_id: str, *, observe: bool = False) -> None:
        """首次准入优先处理本项。已完成本地接管后允许跨 Thread 交接。"""
        self.assert_healthy()
        if self._stopped:
            raise RuntimeError("工作区恢复代次已关闭")
        if self._scope is None:
            return
        key = session_id, thread_id
        state = self._live.get(key)
        if state is None:
            if self._discovering:
                await run_sync_shielded(self._load_candidate, key)
            if not observe and self._coverage is not None and session_id > self._coverage:
                await self._cover(key)
            state = self._live.get(key)
        if state is None or self._inflight.get(key) is asyncio.current_task():
            return
        if observe and key in self._failures:
            return
        if state.prepared and key not in self._failures:
            return
        if state.prepared and key in self._inflight and asyncio.current_task() in self._inflight.values():
            # 交叉回报可能正重试同一环上的另一项。目标已取得本地写权即可接收，
            # 不能等待它的外发步骤再次回到当前来源。普通重试仍等待重新核验。
            return
        if observe:
            # 观察只等恢复 owner 发布本地结果，不能通过 GET 触发派发或重试。
            if state.observing is None:
                state.observing = asyncio.Event()
            async with asyncio.timeout(10):
                await state.observing.wait()
            self.assert_healthy()
            if self._stopped:
                raise RuntimeError("工作区恢复代次已关闭")
        else:
            # 异步交接在旧复核期间失败，用户的本次重试必须等到旧复核释放后再接管。
            prior = self._failures.get(key)
            if prior is not None and (inflight := self._inflight.get(key)) is not None:
                await asyncio.shield(inflight)
            if prior is None or self._failures.get(key) is prior:
                await asyncio.shield(self._launch(key))
        # 故障由原状态入口公开。并发等到故障的只读观察和故障已知后的观察保持一致。
        if not observe and (failure := self._failures.get(key)) is not None:
            raise ThreadRecoveryPendingError(f"Thread 对账未完成，修复后重试: {failure}")

    async def pending_keys(self) -> tuple[Key, ...]:
        """排空已关闭准入时，只从持久候选获取尚待核实的身份。"""
        self.assert_healthy()
        keys: list[Key] = []
        while page := await run_sync_shielded(
            self._store.pending_thread_recoveries, after=keys[-1] if keys else None,
        ):
            keys.extend(page)
        return tuple(keys)

    def _load_candidate(self, key: Key) -> None:
        with self._lock:
            if self._stopped:
                raise RuntimeError("工作区恢复代次已关闭")
            try:
                if key not in self._live and self._store.has_thread_recovery(*key):
                    self._live[key] = _Candidate()
            except Exception as error:
                self._fatal = error
                raise

    def _load_page(self, after: Key | None = None) -> list[Key]:
        # 同核销共享临界区。前台已完成的项不能被先前取出的旧页重新加入。
        with self._lock:
            keys = self._store.pending_thread_recoveries(after=after)
            for key in keys:
                self._live.setdefault(key, _Candidate())
            return keys

    def _retire(self, key: Key, state: _Candidate, revision: int) -> None:
        with self._lock:
            if (not self._stopped and self._live.get(key) is state
                    and not state.writers and state.revision == revision):
                self._store.unregister_thread_recovery(*key)
                del self._live[key]

    async def _run(self, key: Key) -> None:
        with self._lock:
            state = self._live[key]
            self._dirty.discard(key)
            prior_failure = self._failures.get(key)
        stage = "prepare"
        try:
            if self._stopped:
                return
            if not state.prepared:
                await self._prepare(*key)
                state.prepared = True
                if state.observing is not None:
                    state.observing.set()
            if not state.restored:
                if self._stopped or not self._admission_open():
                    return
                stage = "resume"
                await self._resume(*key)
                if self._failures.get(key) is not prior_failure or self._stopped or not self._admission_open():
                    return
                state.restored = True
            stage = "verify"
            with self._lock:
                self._dirty.discard(key)
                revision = state.revision
                if state.writers:
                    return
            if not await self._pending(*key) and self._failures.get(key) is prior_failure:
                stage = "retire"
                await run_sync_shielded(self._retire, key, state, revision)
            if self._failures.get(key) is prior_failure:
                self._failures.pop(key, None)
        except Exception as error:
            if stage == "retire" or isinstance(error, RecoveryOwnershipError):
                self._fatal = error
                raise
            self.report_failure(*key, stage, error)
        finally:
            if state.observing is not None:
                state.observing.set()
                state.observing = None
            self._inflight.pop(key, None)
            self._schedule(key)

    def report_failure(self, session_id: str, thread_id: str, stage: str, error: BaseException) -> None:
        """已登记工作在异步交接后失败，保留本项并允许按原身份定点重试。"""
        key = session_id, thread_id
        with self._lock:
            if self._stopped:
                return
            if (state := self._live.get(key)) is None:
                logger.error("已核销的 Thread 收到迟到失败: %s/%s stage=%s", *key, stage, exc_info=error)
                return
            state.revision += 1
            if stage != "verify":
                state.restored = False
            self._failures[key] = {
                "session_id": key[0], "thread_id": key[1], "stage": stage,
                "error_type": type(error).__name__, "message": str(error),
                "retry": "修复原数据后重新访问该 Thread",
            }
        logger.error("Thread 恢复失败，保留登记: session_id=%s thread_id=%s stage=%s", *key, stage, exc_info=error)

    async def _cover(self, key: Key) -> None:
        async with self._cover_locks.lock_for(f"{key[0]}/{key[1]}"):
            if key in self._live or self._coverage is None or key[0] <= self._coverage:
                return
            try:
                pending = await self._pending(*key)
            except Exception as error:  # noqa: BLE001 — 单项故障保留原身份及异常，不能取消同批恢复。
                await run_sync_shielded(self._register, key)
                self.report_failure(*key, "coverage", error)
                return
            if pending:
                await run_sync_shielded(self._register, key)

    async def start(
        self, scope: LifetimeScope, *, pending: Check, prepare: Recover, resume: Recover,
        page: Callable[[str], list[tuple[str, bool]]], threads: Callable[[str], tuple[str, ...]],
        admission_open: Callable[[], bool] = lambda: True,
    ) -> None:
        if self._loop is not None or self._stopped:
            raise RuntimeError("工作区恢复代次不能重复启动")
        self._loop = asyncio.get_running_loop()
        self._pending, self._prepare, self._resume = pending, prepare, resume
        self._admission_open = admission_open
        self._coverage = await run_sync_shielded(self._store.thread_recovery_coverage)
        first = await run_sync_shielded(self._load_page)
        self._scope = scope
        self._discovering = True

        async def discover() -> None:
            try:
                active: set[asyncio.Future[object]] = set()
                batch = first
                while batch and not self._stopped:
                    await self._recover_batch(batch, active)
                    batch = await run_sync_shielded(self._load_page, batch[-1])
                self._discovering = False
                cursor = self._coverage
                while cursor is not None and not self._stopped:
                    nodes = await run_sync_shielded(page, cursor)
                    for session_id, is_active in nodes:
                        if not is_active:
                            continue
                        try:
                            members = await run_sync_shielded(threads, session_id)
                        except Exception as error:  # Session 索引损坏不能取消其他 Session 的恢复。
                            self._unresolved[session_id] = {
                                "session_id": session_id, "stage": "coverage", "error_type": type(error).__name__,
                                "message": str(error), "retry": "修复会话控制库后重新挂载工作区",
                            }
                            logger.exception("无法确认会话恢复范围，保留覆盖进度: session_id=%s", session_id)
                            continue
                        keys = [(session_id, thread_id) for thread_id in dict.fromkeys(members)]
                        for key in keys:
                            await self._cover(key)
                        await self._recover_batch(keys, active)
                    after = nodes[-1][0] if nodes else None
                    # 只有整个前缀可证明时才能推进。后页仍在本轮逐项完成接管。
                    if not self._unresolved:
                        if not await run_sync_shielded(
                            self._store.advance_thread_recovery_coverage, expected=cursor, after=after,
                        ):
                            raise RuntimeError("恢复覆盖进度被其他写入者改变")
                        self._coverage = after
                    cursor = after
                await asyncio.gather(*(asyncio.shield(task) for task in active))
            except Exception as error:
                self._fatal = error
                self._release_observers()
                raise

        self.discovery = scope.start_task(discover, label="thread-recovery-discovery")

    async def _recover_batch(self, keys: list[Key], active: set[asyncio.Future[object]]) -> None:
        # 跨页沿用在途集合。一个远端交接阻塞时，其余槽仍能处理后页。
        for key in keys:
            if len(active) >= self._DISCOVERY_CONCURRENCY:
                done, _ = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                active.difference_update(done)
                for task in done:
                    task.result()
            with self._lock:
                if self._stopped:
                    return
                state = self._live.get(key)
                if state is not None and (not state.restored or key in self._dirty) and key not in self._failures:
                    active.add(self._launch(key))

    async def resume_deferred(self) -> None:
        with self._lock:
            keys = [key for key, state in self._live.items() if not state.restored]
        active: set[asyncio.Future[object]] = set()
        await self._recover_batch(keys, active)
        await asyncio.gather(*(asyncio.shield(task) for task in active))

    def _release_observers(self) -> None:
        with self._lock:
            for state in self._live.values():
                if state.observing is not None:
                    state.observing.set()

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            self._loop = None
            self._release_observers()
