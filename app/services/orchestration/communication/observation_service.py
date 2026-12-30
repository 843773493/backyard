"""持久冷观察：冻结分页、短生命周期事务和删除后的定点只读恢复。"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Iterator
from contextlib import aclosing, asynccontextmanager, closing, nullcontext
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

import psutil

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.exceptions import NotFoundError
from app.core.execution_identity import (
    get_current_gateway_id,
    require_current_gateway_id,
)
from app.core.phase_observer import observe_phase
from app.core.session_control_communication_ledger.observations import RemoteObservation
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.session_lifecycle_gate import (
    SESSION_OPERATION_LEASE_TERMINAL_STATES,
    OperationHolderGate,
    SessionDeletionPendingError,
    SessionLifecycleGate,
    SessionOperationLease,
)
from app.domain.communication_observation import (
    RemoteObservationError,
    observation_error_code,
)
from app.schemas.internal_v2.communication import CommunicationObservationRequest
from app.schemas.internal_v2.session_context import (
    SessionContextReadRequest,
    SessionContextReadResultDTO,
)
from app.services.business.communication.addresses import (
    GlobalThreadAddress,
    exact_thread_address,
)
from app.services.business.communication.errors import CommunicationContractError
from app.services.business.communication.wait import (
    DEFAULT_WAIT_TIMEOUT_SECONDS,
    DeadlineTimer,
    DurableDeadline,
    WaitClock,
    WaitObservation,
    WaitSelector,
    WaitSelectorKind,
    WaitState,
    WaitUntil,
    freeze_wait_deadline,
    remaining_wait_budget_seconds,
    resolve_wait_status,
)
from app.services.business.session_context_query.pagination import (
    set_exact_returned_chars,
)
from app.services.business.session_context_query.projection import (
    SessionContextReadSnapshot,
)
from app.services.business.session_context_query.workspace import (
    SessionContextQueryService,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    ParsedSessionContextResource,
    parse_session_context_ref,
    session_resource_identity,
    session_resource_uri,
)
from app.services.orchestration.communication.observation_cursor import (
    _decode_observation_cursor,
    _encode_observation_cursor,
)
from app.services.orchestration.communication.observation_persistence import (
    _all_observation_leases_terminal,
    _cancel_observation_lease_if_present,
    _frozen_read_parameters,
    _get_or_takeover_observation_lease,
    _observation_hash,
    _observation_lease_identities,
    _observation_page_identity,
    _raise_for_observation_error,
    _require_current_observation_lease,
    _settle_observation_lease,
    record_observation_failure,
)

if TYPE_CHECKING:
    from app.schemas.event import Event
    from app.services.infrastructure.workspace_state_store.collaboration_maintenance import (
        CollaborationMaintenance,
    )
    from app.services.orchestration.communication.service import (
        SessionCommunicationService,
    )

logger = logging.getLogger(__name__)
RECOVERY_WINDOW = timedelta(days=1)
_DELETED = (SessionDeletionPendingError, NotFoundError)


class SystemWaitClock:
    def __init__(self) -> None:
        if sys.platform == "linux":
            self.origin_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        else:
            self.origin_id = f"boot-{psutil.boot_time():.6f}"

    def monotonic_ns(self) -> int:
        return time.monotonic_ns()

    def utc_now(self) -> datetime:
        return datetime.now(UTC)


class SystemDeadlineTimer:
    async def wait(self, signal: Awaitable[object], timeout: float | None) -> None:
        await asyncio.wait_for(signal, timeout=timeout)


class CommunicationObservationService:
    def __init__(self, communication: SessionCommunicationService, query: SessionContextQueryService, *, maintenance: CollaborationMaintenance, clock: WaitClock | None = None, deadline_timer: DeadlineTimer | None = None) -> None:
        self._communication = communication
        self._query = query
        self._maintenance = maintenance
        self._clock = clock if clock is not None else SystemWaitClock()
        self._deadline_timer = deadline_timer if deadline_timer is not None else SystemDeadlineTimer()
        self._changed = asyncio.Condition()
        self._change_revision = 0
        self._gc_changed = asyncio.Event()
        sessions_root = communication._sessions.path_resolver.sessions_root
        self._source_locks = OperationHolderGate(sessions_root, namespace="observation_source")
        self._target_locks = OperationHolderGate(sessions_root, namespace="observation_target")

    def _gate(self) -> SessionLifecycleGate:
        return SessionLifecycleGate(self._communication._sessions.path_resolver.sessions_root)

    @asynccontextmanager
    async def _hold(self, side: str, observation_id: str, session_id: str, thread_id: str) -> AsyncIterator[None]:
        locks = self._source_locks if side == "source" else self._target_locks
        try:
            async with locks.lock_for(observation_id):
                yield
        finally:
            self._communication._recovery.changed(session_id, thread_id)

    def _replay_store(self, session_id: str) -> SessionControlStore:
        resolver = self._communication._sessions.path_resolver
        path = resolver.resolve_operation_replay_node(session_id, now=self._clock.utc_now())
        return SessionControlStore(path / CONTROL_DATABASE_NAME, read_only=True)

    async def notify(self) -> None:
        async with self._changed:
            self._change_revision += 1
            self._changed.notify_all()

    async def rotate_cursor_key(self, session_id: str) -> None:
        sessions = self._communication._sessions
        async with sessions.session_write_admission(session_id):
            sessions.assert_session_active(session_id)
            node = sessions.path_resolver.resolve_session_node(session_id)
            with closing(SessionControlStore(node / CONTROL_DATABASE_NAME)) as store:
                store.rotate_observation_cursor_key()

    async def on_event(self, event: Event) -> None:
        if event.type in {"job_created", "job_started", "job_completed", "job_failed", "job_cancelled", "status_change", "llm_request"}:
            await self.notify()

    def _source_cursor(self, store: SessionControlStore, source: GlobalThreadAddress, cursor: str) -> tuple[str, str, int]:
        value = _decode_observation_cursor(
            store,
            source,
            cursor,
            prefix="rc2.",
            now=self._clock.utc_now(),
        )
        observation_id, page_id = cast(str, value["o"]), cast(str, value["f"])
        observation = store.get_remote_observation(observation_id, side="source")
        if observation is None:
            raise RemoteObservationError("read-snapshot-expired")
        page = store.get_remote_page(observation_id, side="source", page_identity=page_id)
        if page.target_result is None or page.target_result.get("binding") != {key: item for key, item in value.items() if key != "f"}:
            raise RemoteObservationError("read-snapshot-mismatch")
        target_page = cast(dict[str, object], page.target_result["result"])
        if not isinstance(target_page.get("next_cursor"), str):
            raise RemoteObservationError("read-snapshot-invalid")
        return observation_id, cast(str, target_page["next_cursor"]), cast(int, value["n"])

    def read_wait_result(
        self, session_id: str, thread_id: str, operation_id: str, arguments: object,
    ) -> str | None:
        """只读本工作区同一等待的完整回执。跨端需要新授权，历史补齐不得发起远程请求。"""
        service = self._communication
        gateway_id = get_current_gateway_id()
        if gateway_id is None:
            return None
        try:
            service._sessions.assert_session_active(session_id)
            service._sessions.path_resolver.resolve_readable_thread_node(session_id, thread_id)
            source = GlobalThreadAddress(gateway_id, service._sessions.workspace_id, session_id, thread_id)
            observation_id = "obs_" + _observation_hash([asdict(source), operation_id])
            page_id = _observation_page_identity(source, operation_id)
            with closing(service._store(session_id, read_only=True)) as store, store.read_transaction():
                root = store.get_remote_observation(observation_id, side="source")
                if root is None or datetime.fromisoformat(root.expires_at) <= self._clock.utc_now():
                    return None
                envelope = CommunicationObservationRequest.model_validate(root.request["envelope"])
                target = envelope.target
                if (envelope.operation != "wait" or envelope.terminal_replay or envelope.source != source
                        or envelope.source_call_id != operation_id or envelope.observation_id != observation_id
                        or envelope.page_identity != page_id or envelope.expires_at != datetime.fromisoformat(root.expires_at)
                        or (target.gateway_id, target.workspace_id) != (source.gateway_id, source.workspace_id)):
                    return None
                service._sessions.assert_session_active(target.session_id)
                service._sessions.path_resolver.resolve_readable_thread_node(target.session_id, target.thread_id)
                args = json.loads(arguments) if isinstance(arguments, str) else arguments
                if not isinstance(args, dict):
                    return None
                query = {key: value for key, value in envelope.query.items() if key != "deadline"}
                selector = query["selector"]
                expected = {"until": query["until"], "timeout_seconds": query["timeout_seconds"]}
                if selector is not None:
                    expected[selector["kind"] + "_id"] = selector["selector_id"]
                supplied = {"until": "terminal", "timeout_seconds": DEFAULT_WAIT_TIMEOUT_SECONDS,
                            **{key: value for key, value in args.items() if value is not None}}
                if "target_thread_id" in supplied or "target_thread_uri" in supplied:
                    if exact_thread_address(source, target_thread_id=supplied.pop("target_thread_id", None),
                                            target_thread_uri=supplied.pop("target_thread_uri", None)) != target:
                        return None
                    selection = {"target": asdict(target)}
                elif "communication_id" in supplied:
                    selection = {"target_communication_id": supplied["communication_id"]}
                else:
                    return None
                if supplied != expected or root.request["input"] != {**selection, "operation": "wait", "query": query}:
                    return None
                page = store.get_remote_page(observation_id, side="source", page_identity=page_id)
                if page.page_ordinal != 0 or page.request != {"input": query, "envelope": root.request["envelope"]}:
                    return None
                for identity, preimage in (("source-observation|" + observation_id, root.request["input"]),
                                           ("source-page|" + page_id, page.request)):
                    lease = store.find_lease_by_operation(identity)
                    if (lease is None or lease.state != "completed" or lease.operation_kind != "remote_observation"
                            or lease.preimage_hash != _observation_hash(preimage)):
                        return None
                result = page.result
                if (not isinstance(result, dict) or result != page.target_result or result.get("observation_id") != observation_id
                        or not isinstance(result.get("observed"), list)
                        or result.get("target") != asdict(target) or result.get("target_session_id") != target.session_id
                        or result.get("latest_revision") != _observation_hash(result.get("observed"))
                        or not result.get("baseline_revision") or not result.get("status")):
                    return None
                return json.dumps(result, ensure_ascii=False)
        except (*_DELETED, SessionArchiveConflictError, CommunicationContractError, KeyError, ValueError):
            # 缺失或无法核验的观察不构成回执，保留原中断提示。
            return None

    async def _source_call(
        self, *, session_id: str, thread_id: str, source_call_id: str,
        source_call_created_at: datetime, operation: Literal["read", "wait"],
        destination: GlobalThreadAddress | ParsedSessionContextResource | str, query: dict[str, object],
    ) -> dict[str, object]:
        service = self._communication
        service._check_failure()
        if source_call_created_at.tzinfo is None:
            raise ValueError("source call 创建时刻必须包含时区")
        now = self._clock.utc_now()
        if source_call_created_at + RECOVERY_WINDOW <= now:
            raise RemoteObservationError("operation-retry-expired")
        if source_call_created_at > now + timedelta(seconds=30):
            raise RemoteObservationError("read-snapshot-mismatch")
        source = GlobalThreadAddress(require_current_gateway_id("通信 source"), service._sessions.workspace_id, session_id, thread_id)
        page_id = _observation_page_identity(source, source_call_id)
        observation_id = "obs_" + _observation_hash([asdict(source), source_call_id])
        if isinstance(destination, GlobalThreadAddress):
            selection = {"target": asdict(destination)}
        elif isinstance(destination, str):
            selection = {"target_communication_id": destination}
        else:
            selection = {"target_session_id": destination.uri, "target_workspace_id": destination.scope_id}
        input_value = {**selection, "operation": operation, "query": _frozen_read_parameters(query) if operation == "read" else query}
        cursor = query.get("cursor") if operation == "read" else None
        ordinal, target_cursor = 0, None
        if cursor is not None:
            async with self._gate().shared(session_id):
                try:
                    service._sessions.assert_session_active(session_id)
                    store = service._store(session_id)
                except _DELETED:
                    store = self._replay_store(session_id)
                with closing(store):
                    observation_id, target_cursor, ordinal = self._source_cursor(store, source, cast(str, cursor))
        async with self._hold("source", observation_id, session_id, thread_id):
            now = self._clock.utc_now()
            if source_call_created_at + RECOVERY_WINDOW <= self._clock.utc_now():
                raise RemoteObservationError("operation-retry-expired")
            async with self._gate().shared(session_id):
                try:
                    service._sessions.assert_session_active(session_id)
                    service.source_address(session_id, thread_id)
                    store = service._store(session_id)
                    deleted = False
                except _DELETED:
                    store = self._replay_store(session_id)
                    deleted = True
                with closing(store):
                    if cursor is not None:
                        observation_id, target_cursor, ordinal = self._source_cursor(store, source, cast(str, cursor))
                    existing = store.get_remote_observation(observation_id, side="source")
                    if existing is not None:
                        if existing.request["input"] != input_value:
                            raise RemoteObservationError("read-snapshot-mismatch")
                        envelope = CommunicationObservationRequest.model_validate(existing.request["envelope"])
                        if envelope.expires_at <= now:
                            raise RemoteObservationError("operation-retry-expired")
                    elif deleted:
                        raise RemoteObservationError("target-deleted")
                    elif cursor is not None:
                        raise RemoteObservationError("read-snapshot-expired")
                    else:
                        envelope = None
            if envelope is None:
                try:
                    if isinstance(destination, GlobalThreadAddress):
                        target = destination
                    elif isinstance(destination, str):
                        target = await service._resolve_operation_target(source, None, None, destination)
                    else:
                        assert destination.session_id is not None
                        target = (await service._transport.resolve_main(
                            source=source, gateway_id=destination.gateway_authority or source.gateway_id,
                            workspace_id=destination.scope_id, session_id=destination.session_id,
                        )).target
                except _DELETED as error:
                    raise RemoteObservationError("target-deleted") from error
                frozen_query = {"read": {**query, "resource_identity": session_resource_identity(target.workspace_id, target.session_id), "uri": session_resource_uri(target.workspace_id, target.session_id, gateway_authority=None if target.gateway_id == source.gateway_id else target.gateway_id), "cursor": None}} if operation == "read" else {**query, "deadline": asdict(freeze_wait_deadline(clock=self._clock, timeout_seconds=cast(int, query["timeout_seconds"])))}
                envelope = CommunicationObservationRequest(observation_id=observation_id, source_call_id=source_call_id, page_identity=page_id, page_ordinal=0, expires_at=source_call_created_at + RECOVERY_WINDOW, source=source, target=target, operation=operation, query=frozen_query)
            request_query = envelope.query
            if operation == "read":
                request_query = {"read": {**cast(dict[str, object], envelope.query["read"]), "cursor": target_cursor, "revision": query.get("revision")}}
            request = envelope.model_copy(update={"source_call_id": source_call_id, "page_identity": page_id, "page_ordinal": ordinal, "query": request_query})
            page_request = {"input": query, "envelope": request.model_dump(mode="json")}
            if deleted:
                async with self._gate().shared(session_id):
                    with closing(self._replay_store(session_id)) as store:
                        page = store.get_remote_page(observation_id, side="source", page_identity=page_id)
                        if page.request != page_request or page.result is None:
                            raise RemoteObservationError("target-deleted")
                        previous = page.result
            else:
                try:
                    async with service._sessions.session_write_admission(session_id, new_operation=True):
                        with closing(service._store(session_id)) as store:
                            with service._recovery.writing(session_id, thread_id):
                                if existing is None:
                                    self._maintenance.register_expiry(session_id, envelope.expires_at)
                                store.admit_remote_observation(observation_id, side="source", request={"input": input_value, "envelope": envelope.model_dump(mode="json")}, expires_at=envelope.expires_at.isoformat())
                                root_lease = _get_or_takeover_observation_lease(store, "source-observation|" + observation_id, input_value)
                                previous = store.admit_remote_page(observation_id, side="source", page_identity=page_id, page_ordinal=ordinal, request=page_request)
                                page_lease = _get_or_takeover_observation_lease(store, "source-page|" + page_id, page_request)
                except _DELETED as error:
                    raise RemoteObservationError("target-deleted") from error
                self._gc_changed.set()
            # 原结果重放仍经过新授权，source/target gate 与网络等待完全分离。
            try:
                transport_request = request.model_copy(update={"terminal_replay": previous is not None})
                await observe_phase(source_call_id, "observation.source.before_request", details={
                    "operation": operation, "observation_id": observation_id,
                    "page_identity": page_id, "page_ordinal": ordinal,
                })
                budget = None
                if operation == "wait":
                    deadline = DurableDeadline(**cast(dict[str, object], envelope.query["deadline"]))
                    budget = max(remaining_wait_budget_seconds(deadline, self._clock) or 0, 0)
                target_result = await service._transport.operation(
                    operation=operation, target=request.target, body=transport_request.model_dump(mode="json"),
                    wait_budget_seconds=budget,
                )
            except RemoteObservationError as error:
                if deleted and previous is not None and error.code == "target-deleted" and observation_error_code(previous.get("error")) == "target-deleted":
                    # 新授权已通过；原 source 取消而 target 尚未准入时只重放
                    # 自己已保存的 terminal，不建立目标 snapshot/baseline。
                    if envelope.expires_at <= self._clock.utc_now():
                        raise RemoteObservationError("operation-retry-expired") from error
                    return _raise_for_observation_error(previous)
                if not deleted and previous is None:
                    await record_observation_failure(service, session_id, request, root_lease, page_lease, error, side="source")
                raise
            if deleted:
                if envelope.expires_at <= self._clock.utc_now():
                    raise RemoteObservationError("operation-retry-expired")
                return _raise_for_observation_error(cast(dict[str, object], previous))
            try:
                if previous is not None:
                    async with service._sessions.session_write_admission(session_id):
                        with closing(service._store(session_id)) as store:
                            page = store.get_remote_page(observation_id, side="source", page_identity=page_id)
                            if page.target_result != target_result:
                                raise RemoteObservationError("read-snapshot-mismatch")
                            outcome = "failed" if observation_error_code(previous.get("error")) else "completed"
                            _settle_observation_lease(store, page_lease, outcome=outcome)
                            _settle_observation_lease(store, root_lease, outcome=outcome)
                    if envelope.expires_at <= self._clock.utc_now():
                        raise RemoteObservationError("operation-retry-expired")
                    return _raise_for_observation_error(previous)
                await observe_phase(source_call_id, "observation.source.response_received")
                async with service._sessions.session_write_admission(session_id):
                    with closing(service._store(session_id)) as store:
                        _require_current_observation_lease(store, page_lease)
                        _require_current_observation_lease(store, root_lease, allow_completed=True)
                        result = dict(target_result)
                        if operation == "read":
                            result = dict(cast(dict[str, object], target_result["result"]))
                            if result.get("next_cursor") is not None:
                                result["next_cursor"] = _encode_observation_cursor(
                                    store,
                                    source,
                                    {**cast(dict[str, object], target_result["binding"]), "f": page_id},
                                    prefix="rc2.",
                                )
                            result = set_exact_returned_chars(SessionContextReadResultDTO.model_validate(result), operation="read_context").model_dump(mode="json")
                            if result["returned_chars"] > query["max_chars"]:
                                raise RuntimeError("remote observation cursor 超出冻结 max_chars")
                        store.commit_remote_page(observation_id, side="source", page_identity=page_id, result=result, target_result=target_result)
                        _settle_observation_lease(store, page_lease)
                        _settle_observation_lease(store, root_lease)
                if envelope.expires_at <= self._clock.utc_now():
                    raise RemoteObservationError("operation-retry-expired")
                return _raise_for_observation_error(result)
            except _DELETED:
                async with self._gate().shared(session_id):
                    with closing(self._replay_store(session_id)) as store:
                        page = store.get_remote_page(observation_id, side="source", page_identity=page_id)
                        if page.request != page_request or page.result is None:
                            raise RemoteObservationError("target-deleted") from None
                        if envelope.expires_at <= self._clock.utc_now():
                            raise RemoteObservationError("operation-retry-expired")
                        return _raise_for_observation_error(page.result)

    async def read(self, *, session_id: str, thread_id: str, source_call_id: str, source_call_created_at: datetime, request: SessionContextReadRequest) -> SessionContextReadResultDTO:
        resource = parse_session_context_ref(resource_identity=request.resource_identity, uri=request.uri, scope=request.scope)
        if resource.kind != "session" or resource.session_id is None:
            raise ValueError("通信 read 只接受单个 Session 资源")
        result = await self._source_call(session_id=session_id, thread_id=thread_id, source_call_id=source_call_id, source_call_created_at=source_call_created_at, operation="read", destination=resource, query=request.model_dump(mode="json"))
        return SessionContextReadResultDTO.model_validate(result)

    @staticmethod
    def pending(store: SessionControlStore, thread_id: str) -> Iterator[tuple[str, str]]:
        for observation in store.list_remote_observations(thread_id=thread_id):
            if not _all_observation_leases_terminal(store, _observation_lease_identities(store, observation)):
                yield observation.side, observation.observation_id

    def cover_expiry(self, session_id: str, store: SessionControlStore) -> None:
        if (deadline := store.first_observation_expiry()) is not None:
            self._maintenance.register_expiry(session_id, deadline)
            if (loop := self._communication._loop) is not None:
                loop.call_soon_threadsafe(self._gc_changed.set)

    async def wait(
        self, *, session_id: str, thread_id: str, source_call_id: str, source_call_created_at: datetime,
        target_thread_id: str | None, target_thread_uri: str | None,
        selector: WaitSelector | None, until: WaitUntil, timeout_seconds: int,
    ) -> dict[str, object]:
        freeze_wait_deadline(clock=self._clock, timeout_seconds=timeout_seconds)
        if until not in {"terminal", "state_change"}:
            raise ValueError("wait until 必须为 terminal|state_change")
        source = GlobalThreadAddress(require_current_gateway_id("通信 source"), self._communication._sessions.workspace_id, session_id, thread_id)
        target = (selector.selector_id if target_thread_id is None and target_thread_uri is None
                  and selector is not None and selector.kind == "communication"
                  else exact_thread_address(source, target_thread_id=target_thread_id, target_thread_uri=target_thread_uri))
        return await self._source_call(session_id=session_id, thread_id=thread_id, source_call_id=source_call_id, source_call_created_at=source_call_created_at, operation="wait", destination=target, query={"selector": asdict(selector) if selector is not None else None, "until": until, "timeout_seconds": timeout_seconds})

    @staticmethod
    def _root_request(request: CommunicationObservationRequest) -> dict[str, object]:
        query = request.query
        if request.operation == "read":
            query = {"read": _frozen_read_parameters(cast(dict[str, object], request.query["read"]))}
        return {"source": asdict(request.source), "target": asdict(request.target), "operation": request.operation, "query": query, "expires_at": request.expires_at.isoformat()}

    def _binding(self, request: CommunicationObservationRequest, snapshot: SessionContextReadSnapshot, *, inner: str | None, ordinal: int, spent: int) -> dict[str, object]:
        return {
            "o": request.observation_id, "t": asdict(request.target), "r": snapshot.revision,
            "u": [len(snapshot.items), snapshot.raw_message_count, snapshot.effective_record_count, snapshot.compaction_cutoff],
            "p": _observation_hash(_frozen_read_parameters(cast(dict[str, object], request.query["read"]))),
            "b": [request.query["read"]["limit"], request.query["read"]["max_chars"]],
            "k": inner, "n": ordinal, "c": spent, "e": request.expires_at.isoformat(),
        }

    def _read_page(self, request: CommunicationObservationRequest, frozen: dict[str, object], store: SessionControlStore, *, recovery: bool = False) -> dict[str, object]:
        snapshot = SessionContextReadSnapshot.model_validate(frozen)
        read = SessionContextReadRequest.model_validate(request.query["read"])
        spent = 0
        if read.cursor is not None:
            binding = _decode_observation_cursor(
                store,
                request.source,
                read.cursor,
                prefix="rt2.",
                now=self._clock.utc_now(),
                allow_expired=recovery,
            )
            expected = self._binding(request, snapshot, inner=cast(str, binding.get("k")), ordinal=request.page_ordinal, spent=cast(int, binding.get("c")))
            if binding != expected:
                raise RemoteObservationError("read-snapshot-mismatch")
            read = read.model_copy(update={"cursor": binding["k"]})
            spent = cast(int, binding["c"])
        elif request.page_ordinal != 0:
            raise RemoteObservationError("read-snapshot-mismatch")
        if read.revision is not None and read.revision != snapshot.revision:
            raise RemoteObservationError("read-snapshot-mismatch")
        remaining = read.max_chars - spent
        # 给完整 AEAD 及 source 层不嵌套的 opaque token 留出有界序列化空间。
        try:
            page = snapshot.page(read.model_copy(update={"max_chars": max(remaining - 768, 1)}))
        except ValueError as error:
            raise RemoteObservationError("read-snapshot-mismatch") from error
        spent += page.returned_chars + (768 if page.next_cursor is not None else 0)
        binding = self._binding(request, snapshot, inner=page.next_cursor, ordinal=request.page_ordinal + 1, spent=spent)
        result = page.model_dump(mode="json")
        if page.next_cursor is not None:
            result["next_cursor"] = _encode_observation_cursor(
                store,
                request.source,
                binding,
                prefix="rt2.",
            )
        result = set_exact_returned_chars(SessionContextReadResultDTO.model_validate(result), operation="read_context").model_dump(mode="json")
        if result["returned_chars"] > remaining:
            raise RemoteObservationError("read-snapshot-mismatch")
        return {"result": result, "binding": binding}

    async def _replay_target(self, request: CommunicationObservationRequest) -> dict[str, object]:
        async with self._gate().shared(request.target.session_id):
            try:
                self._communication._sessions.assert_session_active(request.target.session_id)
                store = self._communication._store(request.target.session_id)
            except _DELETED:
                store = self._replay_store(request.target.session_id)
            with closing(store):
                observation = store.get_remote_observation(request.observation_id, side="target")
                if observation is None:
                    raise RemoteObservationError("target-deleted")
                if observation.request != self._root_request(request):
                    raise RemoteObservationError("read-snapshot-mismatch")
                if request.operation == "read":
                    read = SessionContextReadRequest.model_validate(request.query["read"])
                    if read.cursor is not None:
                        _decode_observation_cursor(
                            store, request.source, read.cursor, prefix="rt2.",
                            now=self._clock.utc_now(),
                        )
                pages = store.list_remote_pages(request.observation_id, side="target")
                page = next((page for page in pages if page.page_identity == request.page_identity), None)
                if page is None:
                    raise RemoteObservationError("target-deleted")
                durable_request = request.model_copy(update={"terminal_replay": False})
                if page.page_ordinal != request.page_ordinal or page.request != durable_request.model_dump(mode="json"):
                    raise RemoteObservationError("read-snapshot-mismatch")
                if page.result is None:
                    if request.terminal_replay:
                        raise RemoteObservationError("target-deleted")
                    raise RuntimeError("删除 drain 未终结原 observation page")
                return _raise_for_observation_error(page.result)

    async def observe(self, request: CommunicationObservationRequest) -> dict[str, object]:
        service = self._communication
        target = request.target
        if request.page_identity != _observation_page_identity(request.source, request.source_call_id):
            raise RemoteObservationError("read-snapshot-mismatch")
        if request.expires_at <= self._clock.utc_now():
            raise RemoteObservationError("operation-retry-expired")
        if request.expires_at > self._clock.utc_now() + RECOVERY_WINDOW + timedelta(seconds=30) or target.workspace_id != service._sessions.workspace_id:
            raise RemoteObservationError("read-snapshot-mismatch")
        if request.operation == "read":
            read_query = SessionContextReadRequest.model_validate(request.query["read"])
            resource = parse_session_context_ref(
                resource_identity=read_query.resource_identity, uri=read_query.uri,
                scope=read_query.scope, local_gateway_id=target.gateway_id,
            )
            if resource.gateway_authority is not None or (resource.resource_identity, resource.uri, resource.scope) != (
                session_resource_identity(target.workspace_id, target.session_id),
                session_resource_uri(target.workspace_id, target.session_id), "workspace",
            ):
                raise RemoteObservationError("read-snapshot-mismatch")
        async with self._hold("target", request.observation_id, target.session_id, target.thread_id):
            if request.expires_at <= self._clock.utc_now():
                raise RemoteObservationError("operation-retry-expired")
            # 模式被本次 grant 覆盖，但原冻结业务 envelope 始终不变。
            if request.terminal_replay:
                result = await self._replay_target(request)
            else:
                result = await self._observe_target(request)
            if request.expires_at <= self._clock.utc_now():
                raise RemoteObservationError("operation-retry-expired")
            return result

    async def _observe_target(self, request: CommunicationObservationRequest, *, recovery: bool = False) -> dict[str, object]:
        """已持原 holder guard；冷恢复接续原请求，不重新开放外部重试窗口。"""
        service = self._communication
        target = request.target
        read_query = SessionContextReadRequest.model_validate(request.query["read"]) if request.operation == "read" else None
        root_request = self._root_request(request)
        root_lease = page_lease = None
        try:
            async with service._sessions.session_write_admission(target.session_id, new_operation=not recovery):
                if not recovery:
                    if request.operation == "read" and await service._sessions.resolve_main_thread(target.session_id) != target.thread_id:
                        raise RemoteObservationError("read-snapshot-mismatch")
                    await service._sessions.resolve_thread(target.session_id, target.thread_id)
                with closing(service._store(target.session_id)) as store:
                    prepared = None
                    existing_observation = store.get_remote_observation(request.observation_id, side="target")
                    if not recovery and request.operation == "read" and read_query.cursor is not None:
                        if existing_observation is None or existing_observation.snapshot is None:
                            raise RemoteObservationError("read-snapshot-expired")
                        # 认证先于页准入；坏 cursor 不得占据 ordinal 或留下新 lease。
                        prepared = self._read_page(request, existing_observation.snapshot, store)
                    with (service._recovery.writing(target.session_id, target.thread_id)
                          if not recovery
                          else nullcontext()):
                        if existing_observation is None:
                            self._maintenance.register_expiry(target.session_id, request.expires_at)
                        observation = store.admit_remote_observation(request.observation_id, side="target", request=root_request, expires_at=request.expires_at.isoformat())
                        root_lease = _get_or_takeover_observation_lease(store, "target-observation|" + request.observation_id, root_request)
                        previous = store.admit_remote_page(request.observation_id, side="target", page_identity=request.page_identity, page_ordinal=request.page_ordinal, request=request.model_dump(mode="json"))
                        page_lease = _get_or_takeover_observation_lease(store, "target-page|" + request.page_identity, request.model_dump(mode="json"))
                    if recovery:
                        await service._sessions.resolve_thread(target.session_id, target.thread_id)
            await observe_phase(request.source_call_id, "observation.target.admitted", details={
                "operation": request.operation, "session_id": target.session_id,
                "observation_id": request.observation_id, "page_identity": request.page_identity,
                "lease_id": root_lease.lease_id,
                "captured_lifecycle_generation": root_lease.captured_lifecycle_generation,
            })
            self._gc_changed.set()
            if previous is not None:
                async with service._sessions.session_write_admission(target.session_id):
                    with closing(service._store(target.session_id)) as store:
                        outcome = "failed" if observation_error_code(previous.get("error")) else "completed"
                        _settle_observation_lease(store, page_lease, outcome=outcome)
                        _settle_observation_lease(store, root_lease, outcome=outcome)
                return _raise_for_observation_error(previous)
            if request.operation == "read":
                frozen = observation.snapshot
                if frozen is None:
                    snapshot = await self._query.freeze_read_context(read_query)
                    frozen = snapshot.model_dump(mode="json")
                    async with service._sessions.session_write_admission(target.session_id):
                        with closing(service._store(target.session_id)) as store:
                            _require_current_observation_lease(store, root_lease, allow_completed=True)
                            store.commit_remote_observation(request.observation_id, side="target", snapshot=frozen)
                await observe_phase(request.source_call_id, "observation.target.snapshot_frozen")
                async with self._gate().shared(target.session_id):
                    service._sessions.assert_session_active(target.session_id)
                    with closing(service._store(target.session_id)) as store:
                        result = prepared if prepared is not None else self._read_page(request, frozen, store, recovery=recovery)
            else:
                result = observation.result if observation.result is not None else await self._wait_target(request, observation.snapshot, root_lease)
            async with service._sessions.session_write_admission(target.session_id):
                with closing(service._store(target.session_id)) as store:
                    _require_current_observation_lease(store, page_lease)
                    _require_current_observation_lease(store, root_lease, allow_completed=True)
                    store.commit_remote_page(request.observation_id, side="target", page_identity=request.page_identity, result=result)
                    if request.operation == "wait":
                        store.commit_remote_observation(request.observation_id, side="target", result=result)
                    _settle_observation_lease(store, page_lease)
                    _settle_observation_lease(store, root_lease)
            return _raise_for_observation_error(result)
        except _DELETED:
            return await self._replay_target(request)
        except Exception as error:
            if root_lease is not None and page_lease is not None:
                await record_observation_failure(service, target.session_id, request, root_lease, page_lease, error, side="target")
            raise


    def _snapshot(self, request: CommunicationObservationRequest, identities: list[dict[str, str]] | None) -> tuple[list[WaitObservation], list[dict[str, str]]]:
        service = self._communication
        target = request.target
        selector_value = request.query["selector"]
        selector = WaitSelector(**selector_value) if selector_value is not None else None
        with closing(service._store(target.session_id)) as store:
            if identities is None:
                if selector is not None and selector.kind == "communication":
                    identities = [{"kind": "communication", "id": selector.selector_id}]
                else:
                    rows = service._saver.cold_execution_observations(target.session_id, target.thread_id, job_ids=[selector.selector_id] if selector is not None and selector.kind == "job" else None, turn_id=selector.selector_id if selector is not None and selector.kind == "turn" else None)
                    if selector is not None and not rows:
                        raise RemoteObservationError("selector_not_found")
                    if selector is None:
                        rows = [row for row in rows if row["state"] in {"pending", "running"}]
                    identities = [{"kind": selector.kind if selector is not None else "job", "id": selector.selector_id if selector is not None else row["job_id"], "job_id": row["job_id"], "execution_id": row["execution_id"]} for row in rows]
                    if selector is None:
                        identities.extend({"kind": "communication", "id": communication_id}
                                          for communication_id in store.pending_thread_communication_ids(target.thread_id))
            observed = []
            for identity in identities:
                adoption_revision = None
                if identity["kind"] == "communication":
                    try:
                        inbox = store.get_communication_receipt(identity["id"])
                    except KeyError:
                        raise RemoteObservationError("selector_not_found") from None
                    if inbox["target_thread_id"] != target.thread_id:
                        raise RemoteObservationError("selector_not_found")
                    communication_id = identity["id"]
                    if inbox["collaboration_json"] is not None:
                        delivery = json.loads(inbox["collaboration_json"])
                        if delivery.get("mailbox"):
                            identity["delivery"] = "mailbox"
                    else:
                        delivery = {}
                    if inbox["terminal_outcome"] == "mailbox_consumed":
                        observed.append(WaitObservation("communication", communication_id, "completed", inbox["updated_at"]))
                        continue
                    if inbox["state"] in {"cancelled", "failed"} or inbox["terminal_outcome"] is not None:
                        # 旧执行引导在通信账本中的终态仍按原规则显示。
                        state = "failed" if inbox["state"] == "failed" or (inbox["terminal_outcome"] or "").startswith("steer-") else "cancelled"
                        observed.append(WaitObservation("communication", communication_id, state, inbox["updated_at"]))
                        continue
                    job_id, execution_id = inbox["job_id"], inbox["execution_id"]
                    receipt = (None if delivery.get("mailbox") else
                               service._saver.composer_queue_receipt(target.session_id, target.thread_id, inbox["admission_id"]))
                    if receipt is not None:
                        if receipt.disposition not in {"opened", "applied"}:
                            state = {"queued": "pending", "pending_steering": "pending",
                                     "withdrawn": "cancelled", "not_applied": "cancelled"}[receipt.disposition]
                            revision = f"{receipt.received_commit_id}:{receipt.disposition}"
                            observed.append(WaitObservation("communication", communication_id, state, revision))
                            continue
                        if receipt.job_id is None or receipt.execution_id is None:
                            raise RuntimeError(f"已领取的通信缺少实际执行绑定: {communication_id}")
                        job_id, execution_id = receipt.job_id, receipt.execution_id
                        adoption_revision = f"{receipt.received_commit_id}:{receipt.disposition}:{receipt.assembly_id}"
                    elif execution_id is not None and not delivery.get("mailbox"):
                        # 按冻结身份查原采用事实。旧请求的动作值不是采用或完成的证据。
                        settlement = service._saver.read_legacy_execution_steering_settlement(
                            target.session_id, target.thread_id, execution_id=execution_id,
                            operation_id=inbox["admission_id"],
                        )
                        if settlement is not None:
                            disposition, adoption_revision = settlement
                            if disposition == "not_applied":
                                observed.append(WaitObservation("communication", communication_id, "cancelled", adoption_revision))
                                continue
                    if job_id is None:
                        observed.append(WaitObservation("communication", communication_id, "pending", inbox["state"]))
                        continue
                else:
                    job_id, execution_id = identity["job_id"], identity["execution_id"]
                rows = service._saver.cold_execution_observations(target.session_id, target.thread_id, job_ids=[job_id])
                if len(rows) != 1 or rows[0]["execution_id"] != execution_id:
                    raise RuntimeError(f"冻结 wait identity 没有唯一 execution: {job_id}")
                row = rows[0]
                revision = row["revision"] if adoption_revision is None else f"{adoption_revision}:{row['revision']}"
                observed.append(WaitObservation(cast(WaitSelectorKind, identity["kind"]), identity["id"], cast(WaitState, row["state"]), revision))
        return observed, identities


    async def _wait_target(self, request: CommunicationObservationRequest, frozen: dict[str, object] | None, lease: SessionOperationLease) -> dict[str, object]:
        service = self._communication
        deadline = DurableDeadline(**cast(dict[str, object], request.query["deadline"]))
        until = cast(WaitUntil, request.query["until"])
        if frozen is None:
            async with self._gate().shared(request.target.session_id):
                service._sessions.assert_session_active(request.target.session_id)
                with closing(service._store(request.target.session_id)) as store:
                    _require_current_observation_lease(store, lease)
                observed, identities = self._snapshot(request, None)
            frozen = {"identities": identities, "baseline_revision": _observation_hash([asdict(item) for item in observed])}
            async with service._sessions.session_write_admission(request.target.session_id):
                with closing(service._store(request.target.session_id)) as store:
                    _require_current_observation_lease(store, lease)
                    store.commit_remote_observation(request.observation_id, side="target", snapshot=frozen)
        await observe_phase(request.source_call_id, "observation.target.baseline_frozen")
        identities = frozen["identities"]
        mailbox_path = (
            service._sessions.path_resolver.resolve_session_node(request.target.session_id) / CONTROL_DATABASE_NAME
            if len(identities) == 1 and identities[0].get("delivery") == "mailbox" else None
        )
        source = (
            aclosing(SessionControlStore.changes(mailbox_path))
            if mailbox_path is not None else nullcontext()
        )
        async with source as mailbox_changes:
            if mailbox_changes is not None:
                await anext(mailbox_changes)
            return await self._wait_for_snapshot(request, frozen, lease, deadline, until, mailbox_changes)

    async def _wait_for_snapshot(
        self, request: CommunicationObservationRequest, frozen: dict[str, object], lease: SessionOperationLease,
        deadline: DurableDeadline, until: WaitUntil, mailbox_changes: AsyncIterator[None] | None,
    ) -> dict[str, object]:
        service = self._communication
        identities = frozen["identities"]
        while True:
            revision = self._change_revision
            async with self._gate().shared(request.target.session_id):
                service._sessions.assert_session_active(request.target.session_id)
                with closing(service._store(request.target.session_id)) as store:
                    _require_current_observation_lease(store, lease)
                observed, _identities = self._snapshot(request, identities)
            latest = _observation_hash([asdict(item) for item in observed])
            remaining = remaining_wait_budget_seconds(deadline, self._clock)
            expired = remaining is None or remaining <= 0
            changed = latest != frozen["baseline_revision"]
            status = resolve_wait_status(observed=observed, until=until, deadline_expired=expired, state_changed=changed)
            terminal = all(item.state in {"completed", "failed", "cancelled"} for item in observed)
            if expired or (terminal if until == "terminal" else changed) or not identities:
                return {"status": status, "target_session_id": request.target.session_id, "target": asdict(request.target), "observed": [asdict(item) for item in observed], "baseline_revision": frozen["baseline_revision"], "latest_revision": latest, "observation_id": request.observation_id}
            if mailbox_changes is not None:
                try:
                    await self._deadline_timer.wait(anext(mailbox_changes), remaining)
                except TimeoutError:
                    pass
                continue
            # 不持 gate/store 等待；revision 复核覆盖快照与订阅间的通知竞态。
            async with self._changed:
                if revision != self._change_revision:
                    continue
                try:
                    await self._deadline_timer.wait(self._changed.wait(), remaining)
                except TimeoutError:
                    pass

    def _drain_observations(self, store: SessionControlStore) -> None:
        for observation in store.list_remote_observations():
            error = {"error": RemoteObservationError("target-deleted").to_wire()}
            identities = _observation_lease_identities(store, observation)
            for page in store.list_remote_pages(observation.observation_id, side=observation.side):
                if page.result is None:
                    result = error
                    if observation.side == "target":
                        request = CommunicationObservationRequest.model_validate(page.request)
                        if observation.result is not None:
                            result = observation.result
                        elif request.operation == "read" and observation.snapshot is not None:
                            result = self._read_page(request, observation.snapshot, store, recovery=True)
                    store.commit_remote_page(observation.observation_id, side=observation.side, page_identity=page.page_identity, result=result)
            if observation.result is None:
                store.commit_remote_observation(observation.observation_id, side=observation.side, result=error)
            for identity in identities:
                _cancel_observation_lease_if_present(store, identity)

    async def drain_session(self, session_id: str) -> None:
        """生产删除 callback 已持有 gate；只完成原记录，不再准入/重入 gate。"""
        with closing(self._communication._store(session_id)) as store:
            self._drain_observations(store)
            store.drain_communication_outboxes()
            store.drain_communication_inboxes()
            for lease in store.list_non_terminal_leases():
                if lease.operation_kind in {"communication_source", "communication_target", "federated_call"}:
                    _cancel_observation_lease_if_present(store, lease.operation_identity)
        self._gc_changed.set()
        await self.notify()

    @staticmethod
    def _collect_observations(store: SessionControlStore, now: datetime) -> list[tuple[str, str]]:
        pending: list[tuple[str, str]] = []
        for observation in store.list_remote_observations(expired_by=now):
            identities = _observation_lease_identities(store, observation)
            if _all_observation_leases_terminal(store, identities):
                store.delete_remote_observation(observation.observation_id, side=observation.side)
            else:
                pending.append((observation.side, observation.observation_id))
        return pending

    async def _collect_session(self, session_id: str, now: datetime) -> None:
        # 持有者可以跨网络等待。释放 Session 门再核实，到期批次只覆盖本轮起点。
        for retried in (False, True):
            async with self._communication._sessions.session_write_admission(session_id):
                with closing(self._communication._store(session_id)) as store:
                    pending = self._collect_observations(store, now)
                    if not pending:
                        self._maintenance.finish_expiry(session_id, store.first_observation_expiry())
                        return
            if retried:
                raise RuntimeError(f"已到期观察仍有未结操作: {pending}")
            for side, observation_id in pending:
                await self.recover_observation(session_id, side, observation_id, wait=True)

    async def collect_expired(self) -> datetime | None:
        resolver = self._communication._sessions.path_resolver
        now = self._clock.utc_now()
        for session_id in self._maintenance.due_observations(now):
            try:
                await self._collect_session(session_id, now)
            except _DELETED:
                self._maintenance.finish_expiry(session_id, None)
            except Exception:
                logger.exception("通信观察到期清理失败，稍后重试: session_id=%s", session_id)
                self._maintenance.defer_expiry(session_id, now, now + timedelta(minutes=5))
        deadlines = (self._maintenance.next_expiry(), await resolver.collect_expired_operation_replays(now=now))
        return min((value for value in deadlines if value is not None), default=None)

    async def recover_observation(self, session_id: str, side: str, observation_id: str, *, wait: bool = False) -> None:
        locks = self._source_locks if side == "source" else self._target_locks
        async with locks.lock_for(observation_id, wait=wait) as guard:
            if not guard.acquired:
                return
            resumed = False
            try:
                async with self._gate().shared(session_id):
                    self._communication._sessions.assert_session_active(session_id)
                    with closing(self._communication._store(session_id)) as store:
                        observation = store.get_remote_observation(observation_id, side=side)
                        if observation is None:
                            return
                        if _all_observation_leases_terminal(store, _observation_lease_identities(store, observation)):
                            return
                        pages = store.list_remote_pages(observation_id, side=side)
                if side == "target" and pages:
                    resumed = True
                    for page in pages:
                        try:
                            await self._observe_target(CommunicationObservationRequest.model_validate(page.request), recovery=True)
                        except RemoteObservationError:
                            # 错误闭集已经由原 owner 落库；删除也只读原 drain 结果。
                            continue
                elif datetime.fromisoformat(observation.expires_at) <= self._clock.utc_now():
                    resumed = True
                    async with self._communication._sessions.session_write_admission(session_id):
                        with closing(self._communication._store(session_id)) as store:
                            self._cancel_stopped_holder(store, observation)
            except _DELETED:
                return
            finally:
                if resumed:
                    payload = observation.request["envelope"] if side == "source" else observation.request
                    self._communication._recovery.changed(session_id, payload[side]["thread_id"])

    def _cancel_stopped_holder(self, store: SessionControlStore, observation: RemoteObservation) -> None:
        """OS 锁证明旧 holder 停止且无法重放；取消证据先提交，再终结原 lease。"""
        side, observation_id = observation.side, observation.observation_id
        current = store.get_remote_observation(observation_id, side=side)
        if current is None:
            return
        preimage = current.request["input"] if side == "source" else current.request
        root = _get_or_takeover_observation_lease(store, side + "-observation|" + observation_id, preimage)
        result = current.result
        for page in store.list_remote_pages(observation_id, side=side):
            lease = _get_or_takeover_observation_lease(store, side + "-page|" + page.page_identity, page.request)
            value = page.result
            if value is None:
                value = {"error": RemoteObservationError("operation-retry-expired").to_wire(), "cancellation": {"reason": "holder-stopped", "lease_id": lease.lease_id, "fencing_token": lease.fencing_token}}
                store.commit_remote_page(observation_id, side=side, page_identity=page.page_identity, result=value)
            _settle_observation_lease(store, lease, outcome="cancelled" if observation_error_code(value.get("error")) else "completed")
            if result is None:
                result = value
        if root.state not in SESSION_OPERATION_LEASE_TERMINAL_STATES:
            if result is None:
                result = {"error": RemoteObservationError("operation-retry-expired").to_wire(), "cancellation": {"reason": "holder-stopped-before-page-admission", "lease_id": root.lease_id, "fencing_token": root.fencing_token}}
            store.commit_remote_observation(observation_id, side=side, result=result)
            _settle_observation_lease(store, root, outcome="cancelled" if observation_error_code(result.get("error")) else "completed")

    async def gc_loop(self) -> None:
        while True:
            self._communication._check_failure()
            self._gc_changed.clear()
            next_expiry = await self.collect_expired()
            timeout = None if next_expiry is None else max((next_expiry - self._clock.utc_now()).total_seconds(), 0)
            try:
                await self._deadline_timer.wait(self._gc_changed.wait(), timeout)
            except TimeoutError:
                pass
