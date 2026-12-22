"""collaboration pending 投递、冷恢复与 Registry 发布；显式任务才消费 wakeup。"""

from __future__ import annotations

import asyncio
import json
import logging
from _thread import RLock
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Protocol

from app.abstractions.internal_message import PreparedInternalMessage
from app.abstractions.state_conflict import (
    ClientStateConflictError,
    SessionArchiveConflictError,
)
from app.core.exceptions import NotFoundError
from app.core.key_lock_pool import KeyLockPool
from app.core.phase_observer import observe_phase, observe_phase_sync
from app.core.session_control_store import SessionControlStore
from app.core.session_control_store.collaboration_fanout import (
    CollaborationFanoutRecord,
)
from app.core.session_lifecycle_gate import (
    OperationHolderGate,
    SessionDeletionPendingError,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_queue import DispatchPrerequisite
from app.domain.itemized.resource_activation import ResourceProvenanceRef
from app.domain.itemized.runtime_wakeup import RuntimeExecutionWakeup
from app.schemas.gateway.service_plugin import PluginState
from app.schemas.internal_v2.message import MessageRunAccepted
from app.services.business.resource_derivations.team import (
    TEAM_EVENT_SOURCE_ID,
    TEAM_FACETS,
    TEAM_LEDGER_SOURCE_ID,
    TEAM_RESOURCE_KIND,
    TeamFacetLoader,
    team_facet_id,
    team_source_qualifications,
)
from app.services.business.session_service import SessionService
from app.services.infrastructure.resource_platform.derivation.graph import (
    ResourceDerivationGraph,
)
from app.services.infrastructure.resource_platform.derivation.types import (
    SemanticResourceDescriptor,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
    ResourceRegistryCapture,
)
from app.services.orchestration.runtime_source_dispatcher import RuntimeSourceDispatcher

from .rules import RESOLUTION_STATUSES, wakeup_follows_archive
from .store import deliver_recipient

logger = logging.getLogger(__name__)


class TeamFanoutProtocol(Protocol):
    def require_ready(self) -> None: ...

    async def reconcile(self, session_id: str) -> None: ...

    async def dispatch(self, session_id: str, revision: int) -> str | None: ...

    async def cancel_assignment(
        self, session_id: str, team_id: str, task_id: str,
        cancel: Callable[[CollaborationFanoutRecord, RuntimeExecutionWakeup | None], Awaitable[None]],
    ) -> None: ...


class TeamAdmissionClosedError(ClientStateConflictError):
    """本代正在退出，已提交的团队工作留给原 owner 恢复。"""


@dataclass(frozen=True, slots=True)
class _TeamAcceptedRevision:
    revision: str
    content: str
    available: bool
    error: str | None


@dataclass(frozen=True, slots=True)
class _TeamAcceptedSources:
    """原 fanout 的冻结输入与持久投递门；不保存第二份协作正文。"""

    session_id: str
    record: CollaborationFanoutRecord | None
    latest_revision: int
    qualifications: dict[str, int]
    ready: bool

    def observed_revision(self, source_id: str) -> _TeamAcceptedRevision:
        record = self.record
        revision = 0 if record is None else record.ledger_revision
        event_hash = "empty" if record is None else record.event_hash
        if source_id == TEAM_LEDGER_SOURCE_ID:
            source_revision = str(revision)
            content = record.require_payload() if record is not None else json.dumps({
                "session_id": self.session_id, "ledger_revision": 0, "event_hash": event_hash,
                "event": None, "boards": [], "members": [],
            })
        elif source_id == TEAM_EVENT_SOURCE_ID:
            source_revision, content = event_hash, event_hash
        else:
            raise KeyError(source_id)
        return _TeamAcceptedRevision(source_revision, content, self.ready,
            None if self.ready else f"collaboration required revision={revision} 尚未完成 recipient 持久投递")


class TeamFanoutService:
    def __init__(self, *, sessions: SessionService,
                 dispatcher: RuntimeSourceDispatcher,
                 publication_lock: RLock) -> None:
        self._sessions, self._dispatcher = sessions, dispatcher
        self._control_access = sessions.path_resolver.control_access
        self._publication_lock = publication_lock
        self._holder = OperationHolderGate(sessions.path_resolver.sessions_root, namespace="collaboration")
        self._locks = KeyLockPool()
        self._accepted: dict[tuple[str, str], _TeamAcceptedSources] = {}
        self._published: dict[tuple[str, str], ResourceRegistry] = {}
        self._recovered: asyncio.Future[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._changed = asyncio.Event()
        self._dirty_sessions: set[str] = set()
        self._thread_lifecycle_sessions: set[str] = set()
        self._worker: asyncio.Task[None] | None = None
        self._on_state_change: Callable[[], None] | None = None
        self._admission_closed = False
        self._finalizer: Callable[[CollaborationFanoutRecord, MessageRunAccepted], Awaitable[None]] | None = None
        self._settle_thread_lifecycle: Callable[[str], Awaitable[None]] | None = None
        self._control_access.bind_collaboration_publication(self.observe_commit, publication_lock)

    def release_publication(self) -> None:
        self._control_access.bind_collaboration_publication(None, None)

    def bind_wakeup_finalizer(
        self, callback: Callable[[CollaborationFanoutRecord, MessageRunAccepted], Awaitable[None]],
    ) -> None:
        self._finalizer = callback

    def bind_thread_lifecycle_settlement(self, settle: Callable[[str], Awaitable[None]]) -> None:
        self._settle_thread_lifecycle = settle

    def observe_thread_lifecycle(self, session_id: str) -> None:
        self._thread_lifecycle_sessions.add(session_id)
        self._changed.set()

    def observe_commit(self, record: CollaborationFanoutRecord, *, recovered_threads: tuple[str, ...] | None = None) -> None:
        """ledger commit 与 unavailable 发布受同一锁保护，active slot 不捕获旧 ready。"""
        with self._publication_lock:
            if recovered_threads is None:
                self._dirty_sessions.add(record.session_id)
            ledger = json.loads(record.require_payload())
            thread_ids = (item.thread_id for item in record.recipients) if recovered_threads is None else recovered_threads
            for thread_id in thread_ids:
                pair = record.session_id, thread_id
                previous = self._accepted.get(pair)
                if previous is not None and previous.latest_revision > record.ledger_revision:
                    continue
                self._accepted[pair] = _TeamAcceptedSources(
                    record.session_id, record, record.ledger_revision,
                    team_source_qualifications(ledger, pair[1]), ready=False,
                )
                self._publish(pair)
        if recovered_threads is not None:
            return
        if loop := self._loop:
            loop.call_soon_threadsafe(self._changed.set)
        observe_phase_sync(record.lease_id, "team.mutation.committed", details={
            "session_id": record.session_id, "ledger_revision": record.ledger_revision,
            "event_hash": record.event_hash,
        })

    def _publish(self, pair: tuple[str, str]) -> None:
        if not self._publication_open():
            return
        sources = self._accepted[pair]
        team_ids = () if sources.record is None else tuple(
            team_id for team_id, since in sources.qualifications.items() if since <= sources.record.ledger_revision
        )
        if team_ids and sources.record.ledger_revision != sources.latest_revision:
            # 失败的派发可保留先前正文，资格仍取最新提交。
            previous = team_source_qualifications(json.loads(sources.record.require_payload()), pair[1])
            team_ids = tuple(team_id for team_id in team_ids if previous.get(team_id) == sources.qualifications[team_id])
        if not team_ids:
            self._published.pop(pair, None)
            return
        registry = self._published.get(pair)
        if registry is None:
            registry = self._published[pair] = ResourceRegistry(publication_lock=self._publication_lock)
        self._publish_registry(sources, pair[1], team_ids, registry)

    def _publication_open(self) -> bool:
        return (not self._admission_closed and self._recovered is not None and self._recovered.done()
                and self._worker is not None and not self._worker.done())

    def _withdraw_sources(self) -> None:
        with self._publication_lock:
            self._published.clear()
            self._accepted.clear()
            self._dirty_sessions.clear()

    @staticmethod
    def _publish_registry(
        sources: _TeamAcceptedSources, thread_id: str, team_ids: tuple[str, ...], registry: ResourceRegistry,
    ) -> None:
        facets = {team_facet_id(team_id, thread_id, facet): (team_id, facet)
                  for team_id in team_ids for facet in TEAM_FACETS}
        with registry.publication():
            for descriptor in registry.descriptors():
                if descriptor.resource_kind == TEAM_RESOURCE_KIND and descriptor.resource_id not in facets:
                    registry.withdraw(descriptor.resource_id)
            graph = ResourceDerivationGraph(reconciler=sources, registry=registry)
            for resource_id, (team_id, facet) in facets.items():
                graph.register(SemanticResourceDescriptor(
                    resource_id=resource_id, resource_kind=TEAM_RESOURCE_KIND, facet=facet,
                    display_uri=None, source_ids=(TEAM_LEDGER_SOURCE_ID, TEAM_EVENT_SOURCE_ID),
                    loader_version=TeamFacetLoader.version,
                ), TeamFacetLoader(sources.session_id, team_id, thread_id, facet))
            graph.publish_all()

    def capture_sources(self, session_id: str, thread_id: str) -> ResourceRegistryCapture:
        """激活只读取精确 Thread 的已发布来源；未参与团队的 Thread 无需登记。"""
        with self._publication_lock:
            registry = self._published.get((session_id, thread_id)) if self._publication_open() else None
            if registry is None:
                return ResourceRegistryCapture((), (), frozenset({TEAM_RESOURCE_KIND}))
            return registry.capture()

    def authorized_sources(
        self, session_id: str, thread_id: str, bindings: tuple[ResourceProvenanceRef, ...],
    ) -> frozenset[str]:
        """按当前资格核验冻结来源，旧登记不能借再加入获得新的读取资格。"""
        with self._publication_lock:
            sources = self._accepted.get((session_id, thread_id))
            if sources is None or not self._publication_open():
                return frozenset()
            qualified = {team_facet_id(team_id, thread_id, facet): since
                         for team_id, since in sources.qualifications.items() for facet in TEAM_FACETS}
            return frozenset(
                binding.resource_id for binding in bindings
                if binding.resource_id in qualified
                and int(dict(binding.source_lineage_ref.sources)[TEAM_LEDGER_SOURCE_ID]) >= qualified[binding.resource_id]
            )

    def result_is_current(self, session_id: str, thread_id: str, source_id: str) -> bool:
        """原 fanout 保留资格与归档边界，执行 owner 只消费其结论。"""
        if not self._publication_open():
            return False
        revision = int(source_id.removeprefix("team-result:"))
        try:
            with self._control_access.open(session_id, read_only=True) as control, control.read_transaction():
                record = control.get_collaboration_fanout(revision)
                wakeup = json.loads(record.wakeup_json)
                metadata = wakeup["metadata"]
                if wakeup["target_thread_id"] != thread_id or metadata["source"] != "team_task_update":
                    raise RuntimeError("后台队列引用的团队结论归属不一致")
                if record.state == "cancelled" or not wakeup_follows_archive(control, self._sessions, record.session_id, record.ledger_revision, thread_id):
                    return False
                team_id, task_id, member = metadata["team_id"], metadata["team_task_id"], metadata["member_thread_id"]
                activity = control.collaboration_task_activity(team_id, task_id)
                return (activity["thread_id"] == member and activity["status"] in RESOLUTION_STATUSES
                        and control.collaboration_assignment_has_membership(team_id, task_id, member))
        except (NotFoundError, SessionArchiveConflictError, SessionDeletionPendingError):
            return False

    def require_open_admission(self) -> None:
        if self._admission_closed:
            raise TeamAdmissionClosedError("团队贡献正在关闭")
        if self._worker is not None and self._worker.done():
            self.require_ready()

    @asynccontextmanager
    async def _control(self, session_id: str, *, read_only: bool = False) -> AsyncIterator[SessionControlStore]:
        admission = self._sessions.session_read_admission if read_only else self._sessions.session_write_admission
        async with admission(session_id):
            with self._control_access.open(session_id, read_only=read_only) as control:
                yield control

    async def _deliver(self, session_id: str) -> None:
        failures: list[Exception] = []
        async with self._control(session_id, read_only=True) as control:
            records = await run_sync_shielded(control.list_collaboration_fanouts, pending_only=True)
        for record in records:
            target = None if record.wakeup_json is None else json.loads(record.wakeup_json)["target_thread_id"]
            async with self._control(session_id) as control:
                lease = await run_sync_shielded(control.get_lease, record.lease_id)
                # 团队 worker 的原 holder 仍串行派发。Session 删除只排空正在访问存储的片段。
                lease = await run_sync_shielded(
                    control.takeover_lease, lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                )
            for recipient in record.recipients:
                if recipient.state != "pending":
                    continue
                await observe_phase(record.lease_id, "team.fanout.before_recipient/" + recipient.thread_id, details={
                    "session_id": session_id, "thread_id": recipient.thread_id,
                    "ledger_revision": record.ledger_revision,
                    "captured_lifecycle_generation": lease.captured_lifecycle_generation,
                })
                async with self._control(session_id) as control:
                    try:
                        await run_sync_shielded(
                            deliver_recipient, self._sessions, control, record, lease, recipient.thread_id,
                            wakeup_target=target,
                        )
                    except (NotFoundError, SessionArchiveConflictError):
                        await run_sync_shielded(control.finish_collaboration_delivery, record.ledger_revision, recipient.thread_id,
                                                fencing_token=lease.fencing_token, outcome="fence_closed")
                    except Exception as error:  # 记录部分失败后继续其它 recipient，最终原样聚合抛出
                        detail = (
                            f"collaboration 投递失败: session_id={session_id}, "
                            f"thread_id={recipient.thread_id}, ledger_revision={record.ledger_revision}, "
                            f"stage=recipient_delivery, error={type(error).__name__}"
                        )
                        for name in ("errno", "winerror", "sqlite_errorcode"):
                            if isinstance(code := getattr(error, name, None), int):
                                detail += f", {name}={code}"
                        logger.error("%s；完整诊断见异常链", detail, exc_info=error)
                        await run_sync_shielded(control.record_collaboration_delivery_failure, record.ledger_revision, recipient.thread_id,
                                                fencing_token=lease.fencing_token, error=detail)
                        failures.append(error)
            async with self._control(session_id) as control:
                updated = await run_sync_shielded(control.get_collaboration_fanout, record.ledger_revision)
                if all(item.state != "pending" for item in updated.recipients):
                    cancelled = any(
                        item.state != "delivered" for item in updated.recipients if target is None or item.thread_id == target
                    )
                    if target is None or cancelled:
                        await run_sync_shielded(control.finish_collaboration_fanout, record.ledger_revision,
                                                fencing_token=lease.fencing_token, cancelled=cancelled)
        await self._publish_reconciled(session_id)
        if failures:
            raise ExceptionGroup("collaboration recipient 部分投递失败，原 pending 保留且其它 recipient 已收敛", failures)

    async def _publish_reconciled(self, session_id: str) -> None:
        with self._publication_lock:
            pending = [(pair, sources) for pair, sources in self._accepted.items()
                       if pair[0] == session_id and not sources.ready and sources.record is not None]
        if not pending:
            return
        async with self._control(session_id, read_only=True) as control:
            # 取得读准入前，较新的提交可能已替换内存来源并允许回收旧正文。
            with self._publication_lock:
                pending = [(pair, sources) for pair, sources in pending if self._accepted.get(pair) is sources]
            ready = await run_sync_shielded(self._read_reconciled, control, pending)
        with self._publication_lock:
            for pair, sources, delivered in ready:
                if self._accepted.get(pair) is sources:
                    self._accepted[pair] = replace(sources, record=delivered, ready=True)
                    self._publish(pair)

    def _read_reconciled(self, control: SessionControlStore, pending: list[tuple[tuple[str, str], _TeamAcceptedSources]]) -> list[tuple[tuple[str, str], _TeamAcceptedSources, CollaborationFanoutRecord | None]]:
        ready = []
        records = {}
        with control.read_transaction():
            for pair, sources in pending:
                desired = sources.record
                assert desired is not None
                try:
                    control.require_thread_present(pair[0], pair[1])
                except (KeyError, SessionArchiveConflictError):
                    continue
                if control.collaboration_recipient_pending(pair[1], desired.ledger_revision):
                    continue
                if desired.ledger_revision not in records:
                    records[desired.ledger_revision] = control.get_collaboration_fanout(desired.ledger_revision)
                record = records[desired.ledger_revision]
                delivery = next(item for item in record.recipients if item.thread_id == pair[1])
                if delivery.state != "delivered":
                    record = control.last_delivered_collaboration_fanout(pair[1], record.ledger_revision)
                if record is not None:
                    record.require_payload()
                ready.append((pair, sources, record))
        return ready

    async def reconcile(self, session_id: str) -> None:
        self.require_open_admission()
        async with self._locks.lock_for(session_id), self._holder.lock_for(session_id):
            self._sessions.assert_session_active(session_id)
            await self._deliver(session_id)

    async def dispatch(self, session_id: str, revision: int) -> str | None:
        self.require_open_admission()
        async with self._locks.lock_for(session_id), self._holder.lock_for(session_id):
            self._sessions.assert_session_active(session_id)
            await self._deliver(session_id)
            async with self._control(session_id) as control:
                record = control.get_collaboration_fanout(revision)
                if record.wakeup_json is None:
                    return None
                wakeup = json.loads(record.wakeup_json)
                thread_id = wakeup["target_thread_id"]
                source = wakeup["metadata"]["source"]
                assignment = source == "team_task_assignment"
                if assignment:
                    activity = control.collaboration_task_activity(
                        wakeup["metadata"]["team_id"], wakeup["metadata"]["team_task_id"],
                    )
                    if activity["status"] == "cancelled":
                        if record.state == "pending":
                            lease = control.get_lease(record.lease_id)
                            control.finish_collaboration_fanout(revision, fencing_token=lease.fencing_token, cancelled=True)
                        return None
                if record.state == "cancelled":
                    return None
                if any(item.thread_id == thread_id and item.state != "delivered" for item in record.recipients):
                    raise RuntimeError("collaboration 显式 wakeup 的原 recipient/lifecycle 已终结")
                if record.state == "completed" and source != "team_task_update":
                    return str(json.loads(record.wakeup_receipt_json)["job_id"])
                lease = control.get_lease(record.lease_id)
                fencing_token = lease.fencing_token
                source_execution_id = None
                if source == "team_task_update" and record.state == "pending":
                    # 已发布给成员的看板与尚未入队的唤醒分别结算。
                    if (not wakeup_follows_archive(control, self._sessions, session_id, revision, thread_id)
                        and self._dispatcher.background_result_receipt(
                            session_id, thread_id, idempotency_key=wakeup["idempotency_key"],
                        ) is None):
                        control.finish_collaboration_fanout(revision, fencing_token=fencing_token, cancelled=True)
                        return None
                    source_execution_id = control.collaboration_assignment_execution(
                        wakeup["metadata"]["team_id"], wakeup["metadata"]["team_task_id"],
                    )

            def authorize_wakeup() -> None:
                self.require_open_admission()
                # dispatcher 已持目标写准入；只在核验冻结选点时打开控制库。
                with self._control_access.open(session_id, read_only=True) as control:
                    if not wakeup_follows_archive(control, self._sessions, session_id, revision, thread_id):
                        raise SessionArchiveConflictError("thread_archived", session_id, thread_id, "原团队唤醒已被目标归档结算")

            if source == "team_task_update":
                key = wakeup["idempotency_key"]
                team_id = wakeup["metadata"]["team_id"]
                if record.state != "completed":
                    source_id = f"team-result:{revision}"
                    try:
                        receipt = await self._dispatcher.submit_background_result(
                            session_id, thread_id, PreparedInternalMessage(wakeup["content"], wakeup["metadata"]),
                            source_id=source_id, idempotency_key=key, batch=f"team:{team_id}",
                            source_execution_id=source_execution_id, authorize=authorize_wakeup,
                            required_source_revision=(team_facet_id(team_id, thread_id, "tasks"), TEAM_LEDGER_SOURCE_ID, revision),
                        )
                    except SessionArchiveConflictError:
                        async with self._control(session_id) as control:
                            control.finish_collaboration_fanout(revision, fencing_token=fencing_token, cancelled=True)
                        return None
                    async with self._control(session_id) as control:
                        control.record_collaboration_wakeup_receipt(
                            revision, fencing_token=fencing_token, receipt_json=json.dumps({"operation_id": receipt.operation_id}),
                        )
                        control.finish_collaboration_fanout(revision, fencing_token=fencing_token)
                current = self._dispatcher.background_result_receipt(session_id, thread_id, idempotency_key=key)
                if current is None:
                    raise RuntimeError("已交付团队结论缺少原后台队列回执")
                return current.job_id

            if record.wakeup_receipt_json is None:
                try:
                    receipt = await self._dispatcher.submit(
                        session_id, thread_id, PreparedInternalMessage(wakeup["content"], wakeup["metadata"]),
                        source_id=wakeup["source_id"], idempotency_key=wakeup["idempotency_key"],
                        task_trigger="seed" if wakeup["metadata"]["source"] == "team_member_startup" else "delegation",
                        dispatch_prerequisite=DispatchPrerequisite(TEAM_LEDGER_SOURCE_ID, revision),
                        authorize=authorize_wakeup,
                    )
                except SessionArchiveConflictError:
                    async with self._control(session_id) as control:
                        control.finish_collaboration_fanout(revision, fencing_token=fencing_token, cancelled=True)
                    return None
                async with self._control(session_id) as control:
                    control.record_collaboration_wakeup_receipt(revision, fencing_token=fencing_token,
                                                                receipt_json=receipt.model_dump_json())
            else:
                receipt = MessageRunAccepted.model_validate_json(record.wakeup_receipt_json)
            if self._finalizer is None:
                raise RuntimeError("collaboration wakeup 未绑定业务 finalizer")
            await self._finalizer(record, receipt)
            async with self._control(session_id) as control:
                control.finish_collaboration_fanout(revision, fencing_token=fencing_token)
            return receipt.job_id

    async def cancel_assignment(
        self, session_id: str, team_id: str, task_id: str,
        cancel: Callable[[CollaborationFanoutRecord, RuntimeExecutionWakeup | None], Awaitable[None]],
    ) -> None:
        async with self._locks.lock_for(session_id), self._holder.lock_for(session_id):
            async with self._control(session_id, read_only=True) as control:
                revision = control.collaboration_assignment_revision(team_id, task_id)
                record = control.get_collaboration_fanout(revision)
                submitted = None
                if record.wakeup_json is not None and record.wakeup_receipt_json is None:
                    wakeup = json.loads(record.wakeup_json)
                    submitted = await run_sync_shielded(
                        self._dispatcher.submitted, session_id, wakeup["target_thread_id"],
                        idempotency_key=wakeup["idempotency_key"],
                    )
            # 只发起原任务的取消。原 outbox 由 dispatch 根据已提交的任务结论收尾。
            await cancel(record, submitted)

    def start(self, on_state_change: Callable[[], None] | None = None) -> asyncio.Future[None]:
        if self._worker is not None:
            raise RuntimeError("团队贡献已启动")
        self._loop = asyncio.get_running_loop()
        self._on_state_change = on_state_change
        recovered = self._loop.create_future()
        with self._publication_lock:
            self._recovered = recovered
            self._worker = self._loop.create_task(self._run(recovered), name="collaboration-fanout")
            self._worker.add_done_callback(lambda worker: self._worker_finished(worker, recovered))
        return recovered

    def require_ready(self) -> None:
        if not self._admission_closed and self._publication_open():
            return
        worker = self._worker
        if worker is not None and worker.done() and not worker.cancelled():
            raise ClientStateConflictError("团队贡献后台工作失败，请查看 Workspace 日志") from worker.exception()
        raise ClientStateConflictError("团队贡献正在恢复或已停止，暂不能提交团队操作")

    def status(self) -> tuple[PluginState, str | None]:
        if self._admission_closed:
            return "stopping", None
        worker = self._worker
        if worker is None:
            return "starting", None
        if worker.cancelled():
            return "failed", "团队工作进程意外取消"
        if worker.done():
            failure = worker.exception()
            return "failed", str(failure) if failure is not None else "团队工作进程意外结束"
        return ("ready" if self._publication_open() else "starting"), None

    async def _run(self, recovered: asyncio.Future[None]) -> None:
        recovered_sessions = await self._recover()
        with self._publication_lock:
            recovered.set_result(None)
            for pair in self._accepted:
                self._publish(pair)
        if self._on_state_change is not None:
            self._on_state_change()
        # 待恢复的原派发也经过领取检查，先发布来源就绪，再允许其启动。
        for session_id in recovered_sessions:
            try:
                await self._dispatch_pending(session_id)
            except (NotFoundError, SessionDeletionPendingError, SessionArchiveConflictError):
                continue
        while True:
            await self._changed.wait()
            self._changed.clear()
            with self._publication_lock:
                owners = self._dirty_sessions.copy()
                self._dirty_sessions.clear()
            lifecycle = self._thread_lifecycle_sessions.copy()
            self._thread_lifecycle_sessions.clear()
            for session_id in sorted(owners | lifecycle):
                try:
                    if session_id in lifecycle and self._settle_thread_lifecycle is not None:
                        async with self._holder.lock_for(session_id):
                            await self._settle_thread_lifecycle(session_id)
                    await self.reconcile(session_id)
                    await self._dispatch_pending(session_id)
                except (NotFoundError, SessionDeletionPendingError, SessionArchiveConflictError):
                    # dirty 列表可能早于删除或归档提交，旧通知由原生命周期结算。
                    continue

    async def _recover(self) -> list[str]:
        catalog = self._sessions.path_resolver.catalog_store
        _revision, nodes = await run_sync_shielded(catalog.read_nodes_snapshot, kind="session")
        recovered_sessions = []
        for node in nodes:
            if node.state != "active":
                continue
            session_id = node.node_id
            async with self._locks.lock_for(session_id), self._holder.lock_for(session_id):
                try:
                    self._sessions.assert_session_active(session_id)
                    if self._settle_thread_lifecycle is not None:
                        await self._settle_thread_lifecycle(session_id)
                    async with self._control(session_id, read_only=True) as control:
                        with control.read_transaction():
                            records = await run_sync_shielded(control.latest_collaboration_fanouts)
                        for record, threads in records:
                            self.observe_commit(record, recovered_threads=threads)
                    if records:
                        await self._deliver(session_id)
                        recovered_sessions.append(session_id)
                except (NotFoundError, SessionDeletionPendingError, SessionArchiveConflictError):
                    continue
        return recovered_sessions

    def _worker_finished(self, worker: asyncio.Task[None], recovered: asyncio.Future[None]) -> None:
        if self._worker is worker and not self._admission_closed:
            self._withdraw_sources()
        error = (
            None if self._admission_closed else RuntimeError("团队工作进程意外取消")
        ) if worker.cancelled() else worker.exception()
        if not recovered.done():
            if error is None:
                recovered.cancel()
            else:
                recovered.set_exception(error)
                # Workspace 不等待团队恢复，显式观察者仍可读取原异常。
                recovered.exception()
        if error is not None:
            logger.error("collaboration fanout worker 失败；后续 dispatch 明确拒绝", exc_info=error)
            if self._on_state_change is not None:
                self._on_state_change()

    async def _dispatch_pending(self, session_id: str) -> None:
        async with self._control(session_id, read_only=True) as control:
            records = await run_sync_shielded(control.list_collaboration_fanouts, pending_only=True)
        for record in records:
            if record.wakeup_json is not None:
                await self.dispatch(session_id, record.ledger_revision)

    def forget_session(self, session_id: str) -> None:
        """删除 owner 已关闭写准入，撤下原 Session 的内存发布。"""
        self._thread_lifecycle_sessions.discard(session_id)
        with self._publication_lock:
            self._dirty_sessions.discard(session_id)
            for pair in tuple(self._accepted):
                if pair[0] == session_id:
                    self._accepted.pop(pair)
                    self._published.pop(pair, None)

    async def stop(self) -> None:
        with self._publication_lock:
            worker = self._worker
            self._recovered = None
            self._loop = None
            self._on_state_change = None
            self._withdraw_sources()
        if worker is not None:
            if not worker.done():
                worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            if self._worker is worker:
                self._worker = None

    def revoke_admission(self) -> None:
        self._admission_closed = True

    async def close_admission(self) -> None:
        self.revoke_admission()
        self._on_state_change = None
        if (worker := self._worker) is not None and not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
