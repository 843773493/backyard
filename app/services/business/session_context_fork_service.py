from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext
from dataclasses import asdict, replace
from typing import TYPE_CHECKING

from backyard_plugin_sdk.request_context import (
    require_current_request_id,
)
from pydantic import TypeAdapter

from app.abstractions.session_context import (
    SessionForkTransportProtocol,
)
from app.abstractions.state_conflict import (
    ClientStateConflictError,
)
from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
)
from app.core.execution_identity import (
    get_current_gateway_id,
    get_current_navigation_actor,
    require_current_gateway_id,
)
from app.core.failures import failure_detail
from app.core.identifier import create_prefixed_id
from app.core.in_flight_read import start_in_flight_read
from app.core.key_lock_pool import KeyLockPool
from app.core.phase_observer import observe_phase
from app.core.resource_uri import (
    parse_resource_uri,
    parse_session_thread_uri,
    resource_display_uri,
    thread_resource_uri,
)
from app.core.session_catalog_store import SessionCreationRecord
from app.core.session_catalog_store.creation_envelope import (
    validate_session_creation_envelope,
)
from app.core.session_control_store import ThreadCreationRecord
from app.core.session_control_store.contracts import ThreadSelection
from app.core.session_control_store.copy_attachment_settlement import (
    get_copy_attachment_settlement,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.core.thread_creation import (
    ThreadCreationAbortedError,
    ThreadCreationResult,
    ThreadCreationService,
)
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.session_catalog import (
    ForkCapturedPoint,
    ForkSourceCaptureRecord,
    ThreadForkCompletion,
)
from app.schemas.gateway.federation_targets import ForkGrantTarget
from app.schemas.internal_v2.session import (
    SessionDTO,
    SessionForkExportReleaseDTO,
    SessionForkGoalSelection,
    SessionForkMode,
    SessionForkOriginDTO,
    SessionForkRequest,
    SessionForkResourceChoice,
    SessionForkResourceResult,
    SessionForkResultDTO,
    SessionForkSourcePointDTO,
    SessionTaskContext,
)
from app.schemas.internal_v2.session_fork_transfer import (
    ForkSourceCaptureDTO,
    SessionForkTransferRequest,
    SessionForkTransferResultDTO,
)
from app.schemas.internal_v2.workspace_resource import (
    WorkspaceResourceDTO,
)
from app.services.business.persistent_tasks.goal import normalize_objective
from app.services.business.session_goal_service import SessionGoalService
from app.services.business.session_navigation.copy_target import (
    WorkspaceSessionCopyOwner,
)
from app.services.business.session_service import SessionService
from app.services.business.thread_idle_compaction import ForkIdleTiming
from app.services.business.workspace_resources.owner import (
    WorkspaceResourceOwner,
)
from app.services.business.workspace_resources.records import ThreadRef
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    parse_session_context_ref,
    workspace_session_inventory_uri,
)
from app.services.infrastructure.rollout_context.checkpoint.fork_source import (
    RolloutForkResult,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.fork.source_capture import (
    IncompleteForkSourceCaptureError,
    capture_directory,
)
from app.services.infrastructure.rollout_context.fork.transfer import (
    export_file_batch,
    export_file_chunk,
    fork_delivery_context,
    settle_export_release,
    source_transfer_request,
    verify_capture_identity,
    verify_capture_receipt,
)
from app.services.orchestration.owner_thread_creation_factory import (
    OwnerThreadCreationFactory,
)

if TYPE_CHECKING:
    from app.services.business.persistent_task_service import PersistentTaskService
    from app.services.business.thread_idle_compaction import ThreadIdleCompaction
    from app.services.orchestration.thread_recovery import ThreadRecovery

logger = logging.getLogger(__name__)


class SessionContextForkService:
    """冻结公开请求；Session/child 的可见性与资源副作用仍交给原 owner。"""

    def __init__(
        self, *, session_service: SessionService, checkpointer: RolloutCheckpointSaver,
        thread_creation_factory: OwnerThreadCreationFactory, goal_service: SessionGoalService,
        resource_owners: Mapping[str, WorkspaceResourceOwner],
        transport: SessionForkTransportProtocol | None = None,
        persistent_tasks: Callable[[], PersistentTaskService] | None = None,
        offer_published_name: Callable[[str, str, str, str, str], Awaitable[None]] | None = None,
        idle: ThreadIdleCompaction | None = None,
        recovery: ThreadRecovery | None = None,
    ) -> None:
        self._session_service = session_service
        self._checkpointer = checkpointer
        self._threads = thread_creation_factory
        self._goals = goal_service
        self._transport = transport
        self._persistent_tasks = persistent_tasks
        self._offer_published_name = offer_published_name
        self._idle = idle
        self._recovery = recovery
        self._resource_owners = resource_owners
        self._key_locks = KeyLockPool()
        self._source_reads: dict[
            tuple[str | int | None, ...], asyncio.Task[SessionForkSourcePointDTO]
        ] = {}
        self._source_waiters: dict[asyncio.Task[SessionForkSourcePointDTO], int] = {}
        self.workspace_copy = WorkspaceSessionCopyOwner(
            session_service, thread_creation_factory, checkpointer.forks, transport,
        )

    async def _preflight_live_choices(self, request: SessionForkRequest) -> None:
        for choice in request.resources:
            reference = choice.owner_reference
            if reference is not None and choice.action != "omit":
                await self._resource_owners[reference.kind].preflight_fork_attachment(reference, choice.action)

    async def _settle_live_resources(
        self, request: SessionForkRequest, *, key: str, session_id: str, thread_id: str,
    ) -> list[SessionForkResourceResult]:
        target = ThreadRef(session_id, thread_id)
        return [
            await self._resource_owners[choice.owner_reference.kind].settle_fork_attachment(
                choice.owner_reference, action=choice.action, creation_key=key, thread=target,
            )
            for choice in request.resources if choice.owner_reference is not None
        ]

    @staticmethod
    def _creation_key(idempotency_key: str) -> str:
        return "fork-" + hashlib.sha256(idempotency_key.encode()).hexdigest()

    async def source_point(
        self, *, session_id: str, thread_id: str | None = None,
        turn_id: str | None = None, item_id: str | None = None,
        upper_bound_item_id: str | None = None,
        group_item_ids: list[str] | None = None,
        source_view_id: str | None = None, source_view_revision: int | None = None,
        mode: SessionForkMode = "view_prefix_fork", anchor_mode: str = "inclusive",
        quick: bool = False,
    ) -> SessionForkSourcePointDTO:
        if quick and (mode != "view_prefix_fork" or anchor_mode != "inclusive"
                      or all(value is None for value in (turn_id, item_id, upper_bound_item_id, group_item_ids))):
            raise ValueError("快捷分支必须选择已提交的历史位置")
        if upper_bound_item_id is not None and thread_id is None:
            raise ValueError("空白处快捷分支必须携带实际展示的来源 Thread")
        if group_item_ids is not None and thread_id is None:
            raise ValueError("工具整组分支必须携带实际展示的来源 Thread")
        if (
            quick and upper_bound_item_id is not None and source_view_id is not None and source_view_revision is not None
            and turn_id is None and item_id is None and group_item_ids is None
            and mode == "view_prefix_fork" and anchor_mode == "inclusive"
        ):
            # 各请求仍经路由鉴权；同一精确切点的重叠读取共用临时结果，
            # 完成后释放，提交仍重新核对来源并独立持久化。
            key = (get_current_gateway_id(), get_current_navigation_actor(), session_id, thread_id,
                   source_view_id, source_view_revision, upper_bound_item_id)
            pending = start_in_flight_read(
                self._source_reads, key,
                lambda: self._read_source_point(
                    session_id, thread_id, None, None, upper_bound_item_id, None,
                    source_view_id, source_view_revision, mode, anchor_mode, quick,
                ),
                name="fork-source-point",
            )
            self._source_waiters[pending] = self._source_waiters.get(pending, 0) + 1
            try:
                return await asyncio.shield(pending)
            finally:
                self._source_waiters[pending] -= 1
                if not self._source_waiters[pending]:
                    del self._source_waiters[pending]
                    if not pending.done():
                        # 最后一个请求离开时先撤下共享入口，再排空仍占用存储的 worker。
                        del self._source_reads[key]
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
        return await self._read_source_point(
            session_id, thread_id, turn_id, item_id, upper_bound_item_id,
            group_item_ids, source_view_id, source_view_revision, mode, anchor_mode, quick,
        )

    async def _read_source_point(
        self, session_id: str, thread_id: str | None, turn_id: str | None,
        item_id: str | None, upper_bound_item_id: str | None, group_item_ids: list[str] | None,
        source_view_id: str | None, source_view_revision: int | None,
        mode: SessionForkMode, anchor_mode: str, quick: bool,
    ) -> SessionForkSourcePointDTO:
        session = await self._session_service.get(session_id)
        if thread_id is None:
            thread_id = session.thread_id
            if thread_id is None:
                raise RuntimeError("fork 来源 Session 缺少权威 main Thread")
        owner = MutationIntentOwner(session_id, thread_id)
        source_uri = thread_resource_uri(session.workspace_id, session_id, thread_id)
        point, resources, anchor_kind, anchor_preview = await self._checkpointer.forks.source.read_display_point(
            source_session_id=session_id, source_owner=owner, turn_id=turn_id, item_id=item_id,
            upper_bound_item_id=upper_bound_item_id, group_item_ids=group_item_ids,
            source_view_id=source_view_id, source_view_revision=source_view_revision,
            mode=mode, anchor_mode=anchor_mode, quick=quick,
        )
        if point.source_view_id is None or point.source_view_revision is None:
            raise RuntimeError("fork source point 缺少真实 view/revision")
        main_container_uri = workspace_session_inventory_uri(session.workspace_id)
        if quick:
            catalog = self._session_service.path_resolver.catalog_store
            parent_id = catalog.get_node(session_id).parent_node_id
            if parent_id is not None:
                parent = catalog.get_node(parent_id)
                main_container_uri = resource_display_uri(
                    scope="workspace", scope_id=session.workspace_id, kind=parent.kind,
                    tail_segments=(parent.node_id,),
                )
        async with self._session_service.session_read_admission(session_id):
            source_title, title, source_agent_id = await run_sync_shielded(self._threads.branch_labels, session_id, thread_id)
        return SessionForkSourcePointDTO(
            source_uri=source_uri,
            source_view_id=point.source_view_id, source_view_revision=point.source_view_revision,
            anchor_item_id=point.anchor_item_id, child_container_uri=session.uri,
            main_container_uri=main_container_uri,
            title=title, source_title=source_title, goal_available=await self._goals.get(session_id) is not None,
            source_agent_id=source_agent_id,
            resources=list(resources), resource_mode=mode, resource_anchor_mode=point.anchor_mode,
            anchor_kind=anchor_kind, anchor_preview=anchor_preview,
            live_resources=[] if quick else [WorkspaceResourceDTO.from_owner(snapshot)
                            for owner in self._resource_owners.values()
                            for snapshot in await owner.list_resources()],
        )

    async def fork(self, request: SessionForkRequest) -> SessionForkResultDTO:
        gateway_id = get_current_gateway_id()
        source, source_session_id, source_thread_id = parse_session_thread_uri(
            request.source_uri, local_gateway_id=gateway_id,
        )
        target = parse_resource_uri(request.target_container_uri, local_gateway_id=gateway_id)
        if target.scope != "workspace":
            raise ValueError("fork target 必须是明确的 Workspace/Session 容器")
        if request.naming_intent is not None and (
            source.scope_id != target.scope_id or source.scope_id != self._session_service.workspace_id
            or (source.gateway_authority or gateway_id) != (target.gateway_authority or gateway_id)
        ):
            raise ValueError("Fork 自动命名只针对同一工作区的 Transcript 快捷创建")
        if request.persistent_task_ids:
            self._task_service().validate_fork_copy_scope(request.source_uri, request.target_container_uri)
        for choice in request.resources:
            if choice.owner_reference is not None and choice.action != "omit":
                self._resource_owners[choice.owner_reference.kind].validate_fork_attachment_scope(
                    choice.owner_reference, source, target, gateway_id=gateway_id,
                )
        if target.gateway_authority is not None or target.scope_id != self._session_service.workspace_id:
            if self._transport is None:
                raise RuntimeError("fork_transport_unavailable: 指定目标未装配资源导入 owner")
            origin = require_current_gateway_id("fork target transport")
            source_gateway_id = source.gateway_authority or origin
            if (
                source_thread_id is None
                and source.gateway_authority is None
                and source.scope_id == self._session_service.workspace_id
            ):
                source_thread_id = await self._session_service.resolve_main_thread(source_session_id)
            source_uri = (
                thread_resource_uri(
                    source.scope_id, source_session_id, source_thread_id,
                    gateway_authority=source_gateway_id,
                )
                if source_thread_id is not None else resource_display_uri(
                    scope=source.scope, scope_id=source.scope_id, kind=source.kind,
                    tail_segments=source.tail_segments, gateway_authority=source_gateway_id,
                )
            )
            target_uri = resource_display_uri(
                scope=target.scope, scope_id=target.scope_id, kind=target.kind,
                tail_segments=target.tail_segments, gateway_authority=target.gateway_authority or origin,
            )
            qualified = request.model_copy(update={
                "source_uri": source_uri,
                "target_container_uri": target_uri,
            })
            target_session_id = (
                parse_session_thread_uri(target.display_uri)[1]
                if request.creation_kind == "new_child_thread" else None
            )
            audience = target.gateway_authority or origin
            reply = await self._transport.fork_transfer(SessionForkTransferRequest(
                source_gateway_id=origin,
                fork_target=ForkGrantTarget(gateway_id=audience, uri=qualified.target_container_uri, fork_role="target"),
                action="create", request=qualified,
            ))
            try:
                if reply.result is None or reply.result.session.workspace_id != target.scope_id:
                    raise RuntimeError("fork target owner 未返回固定目标 Workspace 的真实发布结果")
                if reply.result.target_gateway_id != audience:
                    raise RuntimeError("fork target owner 返回的 Gateway 身份与固定目标不一致")
                if reply.result.creation_kind != request.creation_kind:
                    raise RuntimeError("fork target owner 返回的创建意图与固定请求不一致")
                if reply.result.mode != qualified.mode:
                    raise RuntimeError("fork target owner 返回的 mode 与固定请求不一致")
                self._validate_source_response(qualified, reply.result.source_uri, reply.result)
                if target_session_id is not None and reply.result.session.session_id != target_session_id:
                    raise RuntimeError("fork target owner 返回的 child 不属于固定目标 Session")
                session_ref = parse_session_context_ref(
                    resource_identity=reply.result.session.resource_identity,
                    uri=reply.result.session.uri, scope=reply.result.session.scope,
                    local_gateway_id=audience,
                )
                if (
                    session_ref.gateway_authority is not None or session_ref.scope != "workspace"
                    or session_ref.scope_id != target.scope_id or session_ref.kind != "session"
                    or session_ref.session_id != reply.result.session.session_id
                ):
                    raise RuntimeError("fork target owner 返回的 Session URI 与固定目标身份不一致")
                if not session_ref.identity_matches_uri():
                    raise RuntimeError("fork target owner 返回的 Session resource_identity 与固定目标身份不一致")
                expected_thread_uri = thread_resource_uri(
                    target.scope_id, reply.result.session.session_id, reply.result.thread_id, gateway_authority=audience,
                )
                if reply.result.thread_uri != expected_thread_uri:
                    raise RuntimeError("fork target owner 返回的 Thread URI 与固定目标身份不一致")
            except (KeyError, TypeError, ValueError) as error:
                raise RuntimeError(f"fork_response_protocol_invalid: 远端 target 发布回执协议无效: {error}") from error
            return reply.result
        # 在权威创建 owner 冻结前统一补齐 Gateway；本机 authority 的两种写法共用同一请求。
        request = request.model_copy(update={
            "source_uri": resource_display_uri(
                scope=source.scope, scope_id=source.scope_id, kind=source.kind,
                tail_segments=source.tail_segments, gateway_authority=source.gateway_authority or gateway_id,
            ),
            "target_container_uri": resource_display_uri(
                scope=target.scope, scope_id=target.scope_id, kind=target.kind,
                tail_segments=target.tail_segments, gateway_authority=target.gateway_authority or gateway_id,
            ),
        })
        parent_node_id, target_session_id = self._target_container(request, target)
        if request.naming_intent is not None and request.creation_kind == "new_child_thread" and target_session_id != source_session_id:
            raise ValueError("快捷子 Thread 必须发布在原 Session")
        key = self._creation_key(request.idempotency_key)
        async with self._key_locks.lock_for(key):
            if request.creation_kind == "new_child_thread":
                if target_session_id is None:
                    raise ValueError("new_child_thread 必须指定已有 Session/Thread 容器")
                return await self._fork_child(request, key, target_session_id, source_session_id, source_thread_id)
            return await self._fork_main(request, key, parent_node_id, source_session_id, source_thread_id)

    async def transfer(self, payload: SessionForkTransferRequest) -> SessionForkTransferResultDTO:
        """只消费 federation 已校验的固定 role；任何不匹配都先于业务访问。"""
        gateway_id = require_current_gateway_id("fork transfer workspace owner")
        target = parse_resource_uri(payload.fork_target.uri, local_gateway_id=gateway_id)
        if payload.fork_target.gateway_id != gateway_id or target.gateway_authority is not None or target.scope_id != self._session_service.workspace_id:
            raise ValueError("fork transfer 固定 audience/workspace 与实际 owner 不一致")
        source = parse_resource_uri(payload.request.source_uri)
        destination = parse_resource_uri(payload.request.target_container_uri)
        if source.gateway_authority is None or destination.gateway_authority is None:
            raise ValueError("fork transfer 必须显式绑定来源和目标 Gateway/Workspace，禁止激活工作区回退")
        if payload.action == "create":
            result = await self.fork(payload.request)
            return SessionForkTransferResultDTO(result=result)
        if destination.gateway_authority != payload.source_gateway_id:
            raise ValueError("fork source export 的目标 Gateway 与授权 origin 不一致")
        _, source_session_id, source_thread_id = parse_session_thread_uri(payload.request.source_uri)
        if payload.action == "intent":
            intent = await self._new_intent(payload.request, source_session_id, source_thread_id)
            target_creation = None
            if destination.scope_id == self._session_service.workspace_id:
                key = self._creation_key(payload.request.idempotency_key)
                try:
                    if payload.request.creation_kind == "new_session_main":
                        target_creation = self._session_service.path_resolver.catalog_store.get_creation_record(key)
                    else:
                        _, target_session_id, _ = parse_session_thread_uri(payload.request.target_container_uri)
                        with self._threads.for_owner_session(target_session_id) as thread_owner:
                            target_creation = thread_owner.control_store.get_thread_creation_record(key)
                except KeyError:
                    # 没有本地 target 是普通独立来源；不扫描磁盘或注册第二份身份。
                    pass
            return SessionForkTransferResultDTO(intent={
                **intent, "source_owner_instance_id": self._checkpointer.forks.instance_id,
                "source_storage_domain_id": self._session_service.path_resolver.catalog_store.get_node(source_session_id).workspace_id,
                "source_target_creation_preimage_hash": target_creation.preimage_hash if target_creation is not None else None,
            })
        expected = payload.capture.to_record()
        frozen = json.loads(expected.request_json)
        owner = self._checkpointer.forks
        catalog = self._session_service.path_resolver.catalog_store
        local_capture = catalog.get_fork_source_capture(copy_operation_id=expected.copy_operation_id)
        if local_capture is not None and owner._capture_target_creation(local_capture) is not None:
            raise ValueError("fork_owner_overlap: 本地 creation 的 capture 只由当前 owner 执行，拒绝外域导出或释放")
        source_domain = self._session_service.workspace_id
        target_domain = frozen["target_storage_domain_id"]
        if source_domain != source.scope_id or target_domain != destination.scope_id or source_domain == target_domain:
            raise ValueError("fork_owner_overlap: source export 的稳定资源域与实际 owner 不一致")
        if (expected.copy_operation_id != self._creation_key(payload.request.idempotency_key)
            or expected.creation_key != expected.copy_operation_id
            or (expected.source_session_id, expected.source_thread_id) != (source_session_id, source_thread_id)
            or frozen != {
                "source_uri": payload.request.source_uri,
                "source_view_id": payload.request.source_view_id,
                "source_view_revision": payload.request.source_view_revision,
                "anchor_item_id": payload.request.anchor_item_id,
                "mode": payload.request.mode, "anchor_mode": payload.request.anchor_mode,
                "relationship": payload.request.relationship or "detached", "checkpoint_ns": "",
                "creation_kind": payload.request.creation_kind,
                "resources": [choice.model_dump(mode="json") for choice in payload.request.resources if choice.owner_reference is None],
                "source_storage_domain_id": source_domain,
                "target_storage_domain_id": target_domain,
                "target_gateway_id": destination.gateway_authority,
                "target_main_thread_id": frozen.get("target_main_thread_id"),
                "creation_preimage_hash": frozen.get("creation_preimage_hash"),
            }
            or not frozen.get("target_main_thread_id") or not frozen.get("creation_preimage_hash")):
            raise ValueError("fork source export 的冻结请求/owner/domain 与授权请求不一致")
        if payload.request.creation_kind == "new_child_thread":
            _, target_session_id, _ = parse_session_thread_uri(payload.request.target_container_uri)
            if target_session_id != expected.target_session_id:
                raise ValueError("fork source export target Session 与冻结 capture 不一致")
        async with self._key_locks.lock_for("export:" + expected.copy_operation_id):
            if payload.action == "capture":
                await observe_phase(expected.copy_operation_id, "copy.source.export_authorized", details={
                    "gateway_id": gateway_id, "same_storage_owner": False,
                })
                capture = await owner.export_source_capture(expected)
                verify_capture_receipt(expected, ForkSourceCaptureDTO.from_record(capture))
            else:
                capture = self._session_service.path_resolver.catalog_store.get_fork_source_capture(copy_operation_id=expected.copy_operation_id)
                if capture is None:
                    raise KeyError("fork source export 缺少本 operation 的冻结 capture")
                verify_capture_identity(expected, ForkSourceCaptureDTO.from_record(capture))
                if payload.action == "release":
                    capture = await owner.release_source_export(capture, committed=payload.release_state == "committed")
                    await observe_phase(expected.copy_operation_id, "copy.source.released")
                else:
                    verify_capture_receipt(expected, ForkSourceCaptureDTO.from_record(capture))
                    sessions_root = self._checkpointer._storage.storage.sessions_dir
                    if payload.action == "files":
                        return await run_sync_shielded(export_file_batch, sessions_root, capture, payload.cursor)
                    if payload.action == "chunk":
                        return await run_sync_shielded(export_file_chunk, sessions_root, capture, payload.file_name, payload.offset)
                    raise ValueError("fork transfer action 未派发")
            return SessionForkTransferResultDTO(capture=ForkSourceCaptureDTO.from_record(capture))

    def _target_container(self, request: SessionForkRequest, target) -> tuple[str | None, str | None]:
        if request.creation_kind == "new_child_thread":
            _, session_id, thread_id = parse_session_thread_uri(
                target.display_uri, local_gateway_id=get_current_gateway_id(),
            )
            if thread_id is not None:
                self._session_service.path_resolver.resolve_thread_node(session_id, thread_id)
            else:
                self._session_service.path_resolver.resolve_session_node(session_id)
            return None, session_id
        if target.kind == "session" and not target.tail_segments:
            return None, None
        if target.kind == "folder":
            node = self._session_service.path_resolver.catalog_store.get_node(target.tail_segments[0])
            if node.kind != "folder" or node.state != "active":
                raise ValueError("fork target Folder 不存在或不可创建")
            return node.node_id, None
        _, session_id, thread_id = parse_session_thread_uri(
            target.display_uri, local_gateway_id=get_current_gateway_id(),
        )
        if thread_id is not None:
            raise ValueError("新 Session 的导航容器不能是 Thread")
        self._session_service.path_resolver.resolve_session_node(session_id)
        return session_id, None

    @staticmethod
    def _validate_frozen_request(intent: dict[str, object], request: SessionForkRequest) -> None:
        if intent["request"] != request.model_dump(mode="json"):
            raise ClientStateConflictError("fork request conflict: 同 idempotency_key 不同冻结请求")

    @staticmethod
    def _validate_source_identity(
        request: SessionForkRequest, source_uri: str,
    ) -> tuple[str, str]:
        expected, expected_session, expected_thread = parse_session_thread_uri(request.source_uri)
        actual, actual_session, actual_thread = parse_session_thread_uri(source_uri)
        if (
            (actual.gateway_authority, actual.scope_id, actual_session)
            != (expected.gateway_authority, expected.scope_id, expected_session)
            or actual_thread is None
            or (expected_thread is not None and actual_thread != expected_thread)
        ):
            raise RuntimeError("fork owner 返回的来源 URI 与固定请求不一致")
        return actual_session, actual_thread

    @staticmethod
    def _validate_source_response(
        request: SessionForkRequest, source_uri: str, point: RolloutForkResult | SessionForkResultDTO,
    ) -> tuple[str, str]:
        owner = SessionContextForkService._validate_source_identity(request, source_uri)
        if request.mode == "view_prefix_fork":
            if (not point.source_view_id or point.source_view_revision is None or point.source_view_revision < 0
                or request.source_view_id is not None and point.source_view_id != request.source_view_id):
                raise RuntimeError("fork owner 返回的实际来源 view/revision 与前缀选择不一致")
        elif (point.source_view_id, point.source_view_revision) != (request.source_view_id, request.source_view_revision):
            raise RuntimeError("fork owner 返回的来源 view/revision 与固定请求不一致")
        # last_completed_turn_fork 未指定 anchor 时仍由来源 owner 解析安全截止点。
        if (request.mode != "last_completed_turn_fork" or request.anchor_item_id is not None) and point.anchor_item_id != request.anchor_item_id:
            raise RuntimeError("fork owner 返回的来源 anchor 与固定请求不一致")
        return owner

    async def _request_source_intent(self, request: SessionForkRequest) -> tuple[dict[str, object], str, str, str | None]:
        """临时 instance 回执只用于本次活 owner 核实，不进入 creation/capture。"""
        if self._transport is None:
            raise RuntimeError("fork_transport_unavailable: 指定来源未装配资源导出 owner")
        source = parse_resource_uri(request.source_uri)
        reply = await self._transport.fork_transfer(source_transfer_request(request, None, action="intent"))
        if reply.intent is None or reply.intent.get("request") != request.model_dump(mode="json"):
            raise RuntimeError("fork source owner 未返回同一冻结请求的真实来源意图")
        try:
            intent = dict(reply.intent)
            if "idle_fork" in intent:
                raise ValueError("来源导出不得携带 Thread 静默策略")
            owner_instance_id = TypeAdapter(str).validate_python(intent.pop("source_owner_instance_id"), strict=True)
            storage_domain_id = TypeAdapter(str).validate_python(intent.pop("source_storage_domain_id"), strict=True)
            target_preimage = TypeAdapter(str | None).validate_python(intent.pop("source_target_creation_preimage_hash"), strict=True)
            if not owner_instance_id:
                raise ValueError("fork source intent 缺少实际 owner instance 握手")
            if storage_domain_id != source.scope_id:
                raise ValueError("fork source intent 的实际存储域与寻址 Workspace 不一致")
            for field in (
                "source_gateway_id", "source_uri", "source_point", "source_session_id", "source_thread_id",
                "display_title", "source_agent_id", "goal_snapshot",
            ):
                if field not in intent:
                    raise KeyError(f"fork source intent 缺少字段: {field}")
            if intent["source_gateway_id"] != source.gateway_authority:
                raise RuntimeError("fork source owner 返回了其它 Gateway，拒绝改绑")
            if request.mode == "view_prefix_fork":
                if intent["source_point"] is not None:
                    raise ValueError("fork 前缀来源意图不能将预览当作实际 capture")
                frozen_owner = self._validate_source_identity(request, intent["source_uri"])
            else:
                point = TypeAdapter(RolloutForkResult).validate_json(json.dumps(intent["source_point"]), strict=True)
                frozen_owner = self._validate_source_response(request, intent["source_uri"], point)
            if (intent["source_session_id"], intent["source_thread_id"]) != frozen_owner:
                raise RuntimeError("fork source owner 返回的 Session/Thread 与来源 URI 不一致")
            for field in ("display_title", "source_agent_id"):
                TypeAdapter(str).validate_python(intent[field], strict=True)
            goal_snapshot = intent["goal_snapshot"]
            if goal_snapshot is not None:
                TypeAdapter(str).validate_python(goal_snapshot["goal_id"], strict=True)
                objective = TypeAdapter(str).validate_python(goal_snapshot["objective"], strict=True)
                normalize_objective(objective)
                SessionForkGoalSelection.model_validate({"token_budget": goal_snapshot["token_budget"]}, strict=True)
        except (KeyError, TypeError, ValueError) as error:
            detail = failure_detail(
                error, stage="source_intent_validation", label=(
                    f"fork_response_protocol_invalid: 远端 source intent 回执协议无效: "
                    f"operation_id={self._creation_key(request.idempotency_key)}, "
                    f"gateway_id={source.gateway_authority}, workspace_id={source.scope_id}"
                ),
            )
            raise RuntimeError(detail) from error
        return intent, owner_instance_id, storage_domain_id, target_preimage

    async def _new_intent(
        self, request: SessionForkRequest, source_session_id: str, source_thread_id: str | None, *,
        freeze_idle: bool = False,
    ) -> dict[str, object]:
        await self._preflight_live_choices(request)
        source = parse_resource_uri(request.source_uri, local_gateway_id=get_current_gateway_id())
        if source.gateway_authority is not None or source.scope_id != self._session_service.workspace_id:
            if self._transport is None:
                raise RuntimeError("fork_transport_unavailable: 指定来源未装配资源导出 owner")
            if request.relationship == "pinned":
                raise ValueError("fork_remote_retention_unsupported: 来源端未提供独立 pinned retention 授权")
            qualified = request.model_copy(update={
                "source_uri": resource_display_uri(scope=source.scope, scope_id=source.scope_id, kind=source.kind,
                    tail_segments=source.tail_segments, gateway_authority=source.gateway_authority or require_current_gateway_id("fork source identity")),
                "target_container_uri": self._qualified_target_uri(request),
            })
            intent, source_instance_id, source_domain, _ = await self._request_source_intent(qualified)
            same_owner = self._checkpointer.forks.verify_source_domain(
                source_domain, self._session_service.workspace_id, source_instance_id,
            )
            intent["request"] = request.model_dump(mode="json")
            intent["source_remote"] = True
            # 活 owner 握手只发生在冻结 creation 前；持久决定随原 creation preimage 固定。
            intent["capture_decision"] = {
                "source_storage_domain_id": source_domain,
                "target_storage_domain_id": self._session_service.workspace_id,
                "capture_owner": "local" if same_owner else "source_export",
            }
            intent["target_gateway_id"] = get_current_gateway_id()
            if freeze_idle and self._idle is not None:
                # 远端意图不会提供策略。只有原 owner 握手证明同一实际 Workspace 时才本地解析。
                local_source = None
                if same_owner:
                    local_session, local_thread = str(intent["source_session_id"]), str(intent["source_thread_id"])
                    selected = await self._session_service.thread_selection(local_session, local_thread)
                    local_source = (local_session, local_thread, selected.agent_id)
                intent["idle_fork"] = self._idle.freeze_fork_timing(
                    local_source, use_agent_default=request.use_target_idle_timing,
                ).model_dump(mode="json")
            return intent
        session = await self._session_service.get(source_session_id)
        if source_thread_id is None:
            source_thread_id = session.thread_id
            if source_thread_id is None:
                raise RuntimeError("fork 来源 Session 缺少权威 main Thread")
        point = await self._checkpointer.forks.source.preflight_fork(
            source_session_id=source_session_id, source_owner=MutationIntentOwner(source_session_id, source_thread_id),
            mode=request.mode,
            source_view_id=request.source_view_id, source_view_revision=request.source_view_revision,
            anchor_item_id=request.anchor_item_id, anchor_mode=request.anchor_mode,
        ) if request.item_selector is None else None
        goal_snapshot = None
        if request.goal is not None:
            goal = await self._goals.get(source_session_id)
            if goal is None:
                raise ValueError("fork source Session 没有可继承的 Goal")
            goal_snapshot = {"goal_id": create_prefixed_id("goal"), "objective": goal.objective,
                             "token_budget": request.goal.token_budget}
        source_uri = thread_resource_uri(session.workspace_id, source_session_id, source_thread_id,
                                         gateway_authority=parse_resource_uri(request.source_uri).gateway_authority)
        task_definitions = (
            {"persistent_task_definitions": self._task_service().fork_definitions(request.persistent_task_ids, source_uri)}
            if request.persistent_task_ids else {}
        )
        # 来源先分配，远端握手重试也消费同一份回执。目标发布失败时允许留下空号。
        # 编号账本自行序列化分配；Session guard 只保护来源目录的生命周期。
        async with self._session_service.session_read_admission(source_session_id):
            source_title, default_title, source_agent_id = await run_sync_shielded(
                self._threads.branch_labels, source_session_id, source_thread_id,
                operation_key=request.idempotency_key, reset=request.reset_fork_number,
            )
            idle_fork = {}
            if freeze_idle and self._idle is not None:
                idle_fork["idle_fork"] = self._idle.freeze_fork_timing(
                    (source_session_id, source_thread_id, source_agent_id), use_agent_default=request.use_target_idle_timing,
                ).model_dump(mode="json")
        return {
            "request": request.model_dump(mode="json"),
            "source_uri": source_uri,
            "source_session_id": source_session_id, "source_thread_id": source_thread_id,
            "source_gateway_id": get_current_gateway_id(), "target_gateway_id": get_current_gateway_id(),
            "source_remote": False,
            "capture_decision": {
                "source_storage_domain_id": session.workspace_id,
                "target_storage_domain_id": self._session_service.workspace_id,
                "capture_owner": "local",
            },
            "source_point": asdict(point) if point is not None else None,
            "display_title": request.title or default_title,
            "source_agent_id": source_agent_id, "goal_snapshot": goal_snapshot,
            "source_title": source_title,
            **task_definitions,
            **idle_fork,
        }

    async def _materialize(
        self, request: SessionForkRequest, intent: dict[str, object], target_session_id: str,
        *, creation: SessionCreationRecord | None = None, child: ThreadCreationRecord | None = None,
    ) -> RolloutForkResult:
        source_owner = MutationIntentOwner(session_id=intent["source_session_id"], thread_id=intent["source_thread_id"])
        selector = request.item_selector
        point = RolloutForkResult(**intent["source_point"]) if selector is None else None
        source_view_id = selector.view_id if selector is not None else point.source_view_id
        source_view_revision = request.source_view_revision if selector is not None else point.source_view_revision
        anchor_item_id = selector.item_id if selector is not None else point.anchor_item_id
        if creation is not None:
            key = creation.session_creation_idempotency_key
        elif child is not None:
            key = child.thread_creation_idempotency_key
        else:
            raise ValueError("fork materialization 必须由已冻结的目标 creation record 发起")
        owner = self._checkpointer.forks
        source_domain, target_domain, same_owner = owner.require_creation_capture_decision(
            creation or child, target_session_id=target_session_id, intent=intent,
        )
        source_external = not same_owner
        if source_external and self._transport is None:
            raise RuntimeError("fork_transport_unavailable: 冻结 export 来源缺少明确 transport，禁止本地回退")
        resource_choices = owner.materialized_resource_choices(request, intent)
        transfer_request = request.model_copy(update={
            "source_uri": intent["source_uri"], "target_container_uri": self._qualified_target_uri(request),
            "source_view_id": source_view_id, "source_view_revision": source_view_revision,
            "anchor_item_id": anchor_item_id, "resources": resource_choices,
        }) if source_external else None
        catalog = self._session_service.path_resolver.catalog_store
        capture = catalog.get_fork_source_capture(copy_operation_id=key)
        source_owner_instance_id = None
        if source_external and capture is None:
            fresh, source_owner_instance_id, actual_domain, source_target_preimage = await self._request_source_intent(transfer_request)
            if source_owner_instance_id != owner.instance_id and source_target_preimage == (creation or child).preimage_hash:
                raise ValueError("fork_owner_overlap: 不同活 owner 命中同一冻结 target creation，拒绝建立 capture")
            if actual_domain != source_domain or owner.verify_source_domain(actual_domain, target_domain, source_owner_instance_id):
                raise ValueError("fork_owner_overlap: 本次 source owner 与原 creation 的 export 决定不一致")
            if any(fresh[field] != intent[field] for field in (
                "source_uri", "source_session_id", "source_thread_id", "source_gateway_id",
                "source_point",
            )):
                raise RuntimeError("fork source owner handshake 与冻结来源 point/owner 不一致")
        if capture is not None:
            frozen = json.loads(capture.request_json)
            if (frozen["source_storage_domain_id"], frozen["target_storage_domain_id"]) != (source_domain, target_domain):
                raise ValueError("fork_owner_overlap: capture 与原 creation 的实际存储归属不一致")
        await observe_phase(key, "copy.target.prepared", details={
            "gateway_id": get_current_gateway_id(), "same_storage_owner": same_owner,
        })
        return await self._checkpointer.forks.afork(
            source_session_id=source_owner.session_id, target_session_id=target_session_id,
            source_uri=intent["source_uri"], source_owner=source_owner,
            creation_record=creation, thread_creation_record=child,
            mode=request.mode, anchor_mode=request.anchor_mode, relationship=request.relationship or "detached",
            source_view_id=source_view_id, source_view_revision=source_view_revision,
            anchor_item_id=anchor_item_id, source_preflight=point,
            resource_choices=[choice.model_dump(mode="json") for choice in resource_choices],
            source_storage_domain_id=source_domain, target_storage_domain_id=target_domain,
            source_transport=self._transport if source_external else None,
            transfer_request=transfer_request, source_owner_instance_id=source_owner_instance_id,
        )

    def _qualified_target_uri(self, request: SessionForkRequest) -> str:
        target = parse_resource_uri(request.target_container_uri)
        return resource_display_uri(scope=target.scope, scope_id=target.scope_id, kind=target.kind,
                                    tail_segments=target.tail_segments,
                                    gateway_authority=target.gateway_authority or require_current_gateway_id("fork target identity"))

    async def _finish_remote_export(self, intent: dict[str, object], key: str) -> None:
        if not intent["source_remote"]:
            return
        catalog = self._session_service.path_resolver.catalog_store
        capture = catalog.get_fork_source_capture(copy_operation_id=key)
        if capture is not None:
            await self._settle_remote_fork_capture(capture)

    async def _settle_remote_fork_capture(self, capture: ForkSourceCaptureRecord) -> None:
        decision = self._checkpointer.forks.export_release_decision(capture)
        if decision is None:
            return
        record, committed = decision
        if record.request_intent_json is None:
            raise RuntimeError("fork export cleanup 缺少冻结目标 creation intent")
        intent = json.loads(record.request_intent_json)
        frozen = json.loads(capture.request_json)
        frozen_request = SessionForkRequest.model_validate(intent["request"])
        catalog = self._session_service.path_resolver.catalog_store
        with fork_delivery_context(intent, record.fork_delivery_request_id):
            request = frozen_request.model_copy(update={
                "source_uri": frozen["source_uri"], "target_container_uri": self._qualified_target_uri(frozen_request),
                "source_view_id": frozen["source_view_id"], "source_view_revision": frozen["source_view_revision"],
                "anchor_item_id": frozen["anchor_item_id"],
                "resources": [SessionForkResourceChoice.model_validate(choice) for choice in frozen["resources"]],
            })
            await settle_export_release(catalog, self._transport, capture, frozen_request=request, committed=committed)

    async def retry_pending_remote_exports(self) -> None:
        """独立清理 owner 重试 delivery；已发布目标启动不等待来源。"""
        catalog = self._session_service.path_resolver.catalog_store
        for capture in catalog.list_pending_fork_export_captures():
            copy_owner = catalog.get_workspace_copy_capture_owner(capture.copy_operation_id)
            if copy_owner is not None:
                creation = catalog.get_creation_record(copy_owner)
                if creation.state == "published":
                    await self.workspace_copy.settle_published(creation, capture)
                elif creation.state == "aborted":
                    await self.workspace_copy.settle_export(creation, capture)
                continue
            await self._settle_remote_fork_capture(capture)

    async def _fork_main(
        self, request: SessionForkRequest, key: str, parent_node_id: str | None,
        source_session_id: str, source_thread_id: str | None,
    ) -> SessionForkResultDTO:
        catalog = self._session_service.path_resolver.catalog_store
        try:
            record = catalog.get_creation_record(key)
        except KeyError:
            record = None
        resuming = record is not None
        if record is None:
            intent = await self._new_intent(request, source_session_id, source_thread_id, freeze_idle=True)
            record = await self._session_service.prepare_context_fork(
                idempotency_key=key, title=intent["display_title"],
                agent_id=request.target_agent_id or intent["source_agent_id"],
                parent_session_id=self._session_service.path_resolver.nearest_session_ancestor(parent_node_id),
                context_source_session_id=source_session_id,
                parent_node_id=parent_node_id, request_intent=intent,
                fork_delivery_request_id=require_current_request_id("fork creation delivery") if intent["source_remote"] else None,
            )
        validate_session_creation_envelope(record)
        if record.purpose != "context_fork" or record.request_intent_json is None:
            raise RuntimeError("fork key 不属于完整 context fork 创建意图")
        intent = json.loads(record.request_intent_json)
        with fork_delivery_context(intent, record.fork_delivery_request_id):
            self._validate_frozen_request(intent, request)
            if record.state == "aborted":
                await self._finish_remote_export(intent, key)
                raise RuntimeError(f"fork operation 已中止: {record.abort_reason}")
            if record.state == "published":
                session = await self._session_service.get(record.session_id)
                return await self._result(intent, session, record.main_thread_id, key, creation=record)
            if resuming and self._checkpointer.forks.writes_local_prefix_directly(record):
                reason = "本地分支在发布前中断，请重新发起分支"
                await self._abort_if_unpublished(record, reason)
                raise RuntimeError(reason)
            try:
                # capture 接管物理树后，其 rollout 发布目录由原物化 owner 恢复。
                if resuming and catalog.get_fork_source_capture(copy_operation_id=key) is None:
                    record = await self._session_service.resume_prepared_context_creation(record)
                result = await self._materialize(request, intent, record.session_id, creation=record)
                proof = self._checkpointer.forks.recovery.read_committed_fork_completion_proof(
                    record=record, source_session_id=intent["source_session_id"],
                    source_owner=MutationIntentOwner(session_id=intent["source_session_id"], thread_id=intent["source_thread_id"]),
                    result=result, mode=request.mode, relationship=request.relationship or "detached", checkpoint_ns="",
                )
                candidate = (
                    self._recovery.writing(record.session_id, record.main_thread_id)
                    if self._recovery is not None else nullcontext()
                )
                with candidate:
                    session = await self._publish_prepared_fork(record, proof)
                    return await self._result(intent, session, record.main_thread_id, key, creation=record)
            except Exception:
                await self._abort_if_unpublished(record, "fork capture/materialization/publication failed")
                await self._finish_remote_export(intent, key)
                raise

    async def _fork_child(
        self, request: SessionForkRequest, key: str, target_session_id: str,
        source_session_id: str, source_thread_id: str | None,
    ) -> SessionForkResultDTO:
        with self._threads.for_owner_session(target_session_id) as service:
            control = service.control_store
            try:
                record = control.get_thread_creation_record(key)
            except KeyError:
                record = None
            if record is None:
                intent = await self._new_intent(request, source_session_id, source_thread_id, freeze_idle=True)
                if (request.relationship is None
                        and source_session_id == target_session_id
                        and intent["capture_decision"]["capture_owner"] == "local"
                        and (request.mode == "view_prefix_fork" or (
                            request.mode == "last_completed_turn_fork"
                            and intent["source_point"]["anchor_item_id"] is not None
                        ))):
                    intent["storage_mode"] = "shared_prefix"
            else:
                if record.purpose != "fork" or record.request_intent_json is None:
                    raise RuntimeError("fork key 不属于 child fork 创建意图")
                intent = json.loads(record.request_intent_json)
                self._validate_frozen_request(intent, request)
            delivery_request_id = (
                record.fork_delivery_request_id if record is not None else
                require_current_request_id("fork child creation delivery") if intent["source_remote"] else None
            )
            if record is None:
                graph_binding = asdict(DEEP_AGENT_GRAPH_BINDING)
                capability_profile = dict(DEEP_AGENT_CAPABILITY_PROFILE)
            else:
                graph_binding = json.loads(record.graph_binding)
                capability_profile = json.loads(record.capability_profile)

            result = await self._create_context_child(
                service=service, key=key, target_session_id=target_session_id, intent=intent,
                delivery_request_id=delivery_request_id,
                session_metadata={
                    "graph_binding": graph_binding, "capability_profile": capability_profile,
                    "task_seed": None, "task_reference": None,
                },
            )
            published = control.get_thread_creation_record(key)
            if self._recovery is not None:
                self._recovery.changed(target_session_id, result.child_thread_id)
            session = await self._session_service.get(target_session_id)
            return await self._result(intent, session, result.child_thread_id, key, creation=published)

    async def create_task_child(
        self, *, service: ThreadCreationService, session_id: str, parent_thread_id: str,
        key: str, context: SessionTaskContext, session_metadata: dict[str, object],
        title: str | None, child_thread_id: str,
    ) -> ThreadCreationResult:
        """委派复用 fork 创建内核；空历史不经过来源捕获。"""
        if context.mode == "empty":
            raise ValueError("空历史 task 不需要 fork 初始化")
        async with self._key_locks.lock_for(key):
            try:
                record = service.control_store.get_thread_creation_record(key)
            except KeyError:
                record = None
            if record is not None:
                if record.purpose != "task" or record.request_intent_json is None or record.task_seed is None:
                    raise RuntimeError("task context conflict: 同 key 的创建模式冲突")
                intent = json.loads(record.request_intent_json)
                if (json.loads(record.task_seed)["context"] != context.model_dump(mode="json")
                    or intent["source_session_id"] != session_id or intent["source_thread_id"] != parent_thread_id):
                    raise RuntimeError("task context conflict: 同 key 的上下文选择或来源冲突")
            else:
                if context.mode == "view_prefix_fork":
                    request = SessionForkRequest(
                        idempotency_key=key,
                        source_uri=thread_resource_uri(self._session_service.workspace_id, session_id, parent_thread_id),
                        source_view_id=context.view_id, anchor_item_id=context.item_id,
                        anchor_mode=context.anchor_mode, mode=context.mode,
                        target_container_uri=thread_resource_uri(self._session_service.workspace_id, session_id, parent_thread_id),
                        creation_kind="new_child_thread", title=title, relationship="detached",
                    )
                else:
                    owner = self._checkpointer.forks.source.resolve_thread_owner(session_id, parent_thread_id)
                    point = await self._checkpointer.forks.source.preflight_fork(
                        source_session_id=session_id, source_owner=owner, mode=context.mode,
                    )
                    if point.source_view_id is None or point.source_view_revision is None:
                        raise RuntimeError("task context source point 缺少真实 view/revision")
                    request = SessionForkRequest(
                        idempotency_key=key,
                        source_uri=thread_resource_uri(self._session_service.workspace_id, session_id, parent_thread_id),
                        source_view_id=point.source_view_id, source_view_revision=point.source_view_revision,
                        anchor_item_id=point.anchor_item_id, mode=context.mode,
                        target_container_uri=thread_resource_uri(self._session_service.workspace_id, session_id, parent_thread_id),
                        creation_kind="new_child_thread", title=title, relationship="detached",
                    )
                intent = await self._new_intent(request, session_id, parent_thread_id)
            return await self._create_context_child(
                service=service, key=key, target_session_id=session_id, intent=intent,
                delivery_request_id=None, session_metadata=session_metadata,
                delegation_id=key, child_thread_id=child_thread_id,
            )

    async def _create_context_child(
        self, *, service: ThreadCreationService, key: str, target_session_id: str,
        intent: dict[str, object], delivery_request_id: str | None,
        session_metadata: dict[str, object], delegation_id: str | None = None,
        child_thread_id: str | None = None,
    ) -> ThreadCreationResult:
        """上下文先物化，目录记录和委派初始 intent 由创建 owner 原子发布。"""
        request = SessionForkRequest.model_validate(intent["request"])
        task_seed = session_metadata["task_seed"]
        selection = ThreadSelection(task_seed["agent_id"], task_seed["model_plan_id"]) if task_seed is not None else None
        source_thread_id = (
            str(intent["source_thread_id"])
            if intent["capture_decision"]["capture_owner"] == "local"
            and intent["source_session_id"] == target_session_id
            else None
        )

        def freeze_completion(proof: ThreadForkCompletion) -> ThreadCreationRecord:
            return service.freeze_fork_completion(key, proof)

        async def materialize(record: ThreadCreationRecord) -> None:
            if record.shared_fork_source is not None:
                await observe_phase(key, "copy.source.local_capture_authorized")
                await self._checkpointer.forks.prepare_shared_child(
                    target_session_id, record, freeze_completion=freeze_completion, request=request, intent=intent,
                )
                await observe_phase(key, "copy.source.captured")
                return
            await self._materialize(request, intent, target_session_id, child=record)
            proof = self._checkpointer.forks.read_child_fork_completion(target_session_id, record)
            freeze_completion(proof)

        async def abort(record: ThreadCreationRecord) -> bool:
            return await self._checkpointer.forks.abort_prepared_child_fork(target_session_id, record)

        async def register_history(record: ThreadCreationRecord) -> None:
            if record.shared_fork_source is None:
                await self._checkpointer.forks.register_materialized_history(target_session_id, record.child_thread_id)

        async def confirm(record: ThreadCreationRecord, first_publication: bool) -> None:
            await self._register_fork_idle(target_session_id, record, live=first_publication)
            await self._checkpointer.forks.mark_published_child_fork(target_session_id, record)
            if first_publication and request.naming_intent is not None and self._offer_published_name is not None:
                await self._offer_published_name(
                    target_session_id, record.child_thread_id, record.initial_agent_id, key, intent["display_title"],
                )

        with fork_delivery_context(intent, delivery_request_id):
            try:
                if delegation_id is None:
                    try:
                        previous = service.control_store.get_thread_creation_record(key)
                    except KeyError:
                        previous = None
                    thread_id = child_thread_id or (
                        previous.child_thread_id if previous is not None else create_prefixed_id("thr")
                    )
                else:
                    thread_id = child_thread_id
                candidate = (
                    self._recovery.writing(target_session_id, thread_id)
                    if self._recovery is not None and delegation_id is None else nullcontext()
                )
                with candidate:
                    result = await service.create(
                        idempotency_key=key, session_id=target_session_id,
                        thread_id=thread_id, delegation_id=delegation_id,
                        initial_state="running" if delegation_id is not None else "idle",
                        purpose="task" if delegation_id is not None else "fork", request_intent=intent,
                        fork_delivery_request_id=delivery_request_id, session_metadata=session_metadata,
                        source_thread_id=source_thread_id,
                        selection=selection,
                        artifact_manifest={}, before_publish=materialize, before_abort=abort,
                        before_catalog_publish=register_history, on_published=confirm,
                    )
            except Exception:
                await self._finish_remote_export(intent, key)
                raise
            published = service.control_store.get_thread_creation_record(key)
            await observe_phase(key, "copy.target.published")
            if delegation_id is not None:
                await self._checkpointer.forks.finalize_published_child_fork(target_session_id, published)
            return result

    async def _resume_task_child(self, record: ThreadCreationRecord, session_id: str) -> None:
        """启动恢复只消费原冻结请求和委派，不再次读取父 Thread 当前状态。"""
        if record.delegation_id is None or record.request_intent_json is None or record.task_seed is None or record.task_reference is None:
            raise RuntimeError("task context recovery 缺少完整冻结委派、请求与 seed/reference")
        with self._threads.for_owner_session(session_id) as service:
            await self._create_context_child(
                service=service, key=record.thread_creation_idempotency_key, target_session_id=session_id,
                intent=json.loads(record.request_intent_json), delivery_request_id=record.fork_delivery_request_id,
                delegation_id=record.delegation_id,
                child_thread_id=record.child_thread_id,
                session_metadata={"graph_binding": json.loads(record.graph_binding),
                                  "capability_profile": json.loads(record.capability_profile),
                                  "task_seed": json.loads(record.task_seed), "task_reference": json.loads(record.task_reference)},
            )

    async def _result(
        self, intent: dict[str, object], session: SessionDTO, thread_id: str, key: str,
        *, creation: SessionCreationRecord | ThreadCreationRecord,
    ) -> SessionForkResultDTO:
        session_id = session.session_id
        point, capture = self._published_fork_point(session_id, thread_id, key, creation)
        request = SessionForkRequest.model_validate(intent["request"])
        target = parse_resource_uri(request.target_container_uri)
        if target.scope_id != session.workspace_id:
            raise RuntimeError("fork result 的冻结目标 Workspace 与已发布 Session 不一致")
        target_thread_uri = thread_resource_uri(
            target.scope_id, session_id, thread_id, gateway_authority=intent["target_gateway_id"],
        )
        resources = [
            SessionForkResourceResult.model_validate(resource)
            for resource in (
                self._checkpointer.forks.copy_resource_results(capture)
                if capture is not None else self._checkpointer.forks.shared_child_resource_results(session_id, creation)
            )
        ]
        # 先读取原 publication 的完整响应事实，再完成原 owner 的附件提交。
        # 提交成功后的删除可以关闭实时读取，但不能把原成功回执改成准入失败。
        if isinstance(creation, SessionCreationRecord):
            await self._checkpointer.forks.finalize_published_fork(creation)
        else:
            await self._checkpointer.forks.finalize_published_child_fork(session_id, creation)
        resources.extend(await self._settle_live_resources(request, key=key, session_id=session_id, thread_id=thread_id))
        if capture is not None:
            await self._finish_remote_export(intent, key)
        goal = intent["goal_snapshot"]
        release_state, release_error = (
            self._session_service.path_resolver.catalog_store.get_fork_export_release(key)
            if capture is not None else (None, None)
        )
        pending_tasks = await self._copy_persistent_tasks(intent, key, target_thread_uri)
        return SessionForkResultDTO(
            session=session, thread_id=thread_id,
            title=intent["display_title"],
            target_gateway_id=intent["target_gateway_id"],
            thread_uri=target_thread_uri,
            creation_kind=request.creation_kind, source_uri=intent["source_uri"],
            source_view_id=point.source_view_id, source_view_revision=point.source_view_revision,
            anchor_item_id=point.anchor_item_id, mode=request.mode,
            resources=resources,
            goal_id=goal["goal_id"] if goal is not None else None,
            pending_persistent_tasks=pending_tasks,
            export_release=SessionForkExportReleaseDTO(state=release_state, error=release_error) if release_state is not None else None,
        )

    def _task_service(self) -> PersistentTaskService:
        if self._persistent_tasks is None:
            raise RuntimeError("fork 持续任务 owner 未绑定")
        return self._persistent_tasks()

    async def _copy_persistent_tasks(self, intent: dict, key: str, target_uri: str) -> dict[str, str]:
        definitions = intent.get("persistent_task_definitions")
        if not definitions:
            return {}
        return await self._task_service().settle_fork_copies(
            key, definitions, source_uri=intent["source_uri"], target_uri=target_uri,
        )

    def _published_fork_point(
        self, session_id: str, thread_id: str, key: str, record: SessionCreationRecord | ThreadCreationRecord,
    ) -> tuple[ForkCapturedPoint, ForkSourceCaptureRecord | None]:
        if isinstance(record, ThreadCreationRecord) and record.shared_fork_source is not None:
            proof = self._checkpointer.forks.read_child_fork_completion(session_id, record)
            return proof.shared_prefix, None
        capture = self._session_service.path_resolver.catalog_store.get_fork_source_capture(creation_key=key)
        if (capture is None or capture.state != "materialized"
                or (capture.target_session_id, capture.target_thread_id) != (session_id, thread_id)):
            raise RuntimeError("fork result 缺少真实目标 committed operation")
        return capture.captured_point, capture

    def _published_fork(self, session_id: str, thread_id: str) -> tuple[str, ForkCapturedPoint, dict[str, object]] | None:
        resolver = self._session_service.path_resolver
        catalog = resolver.catalog_store
        resolver.resolve_thread_node(session_id, thread_id)
        if resolver.main_thread_id(session_id) == thread_id:
            capture = catalog.get_published_fork_target_capture(session_id, thread_id)
            if capture is None:
                return None
            record = catalog.get_creation_record(capture.creation_key)
            key, point = capture.copy_operation_id, capture.captured_point
        else:
            with self._threads.for_owner_session(session_id, read_only=True) as owner:
                record = owner.control_store.get_published_child_fork_record(thread_id)
            if record is None:
                return None
            key = record.thread_creation_idempotency_key
            point, _ = self._published_fork_point(session_id, thread_id, key, record)
        if record.state != "published":
            return None
        return key, point, json.loads(record.request_intent_json)

    async def fork_origin(self, session_id: str, thread_id: str) -> SessionForkOriginDTO | None:
        async with self._session_service.session_read_admission(session_id):
            return await run_sync_shielded(self._read_fork_origin, session_id, thread_id)

    def _read_fork_origin(self, session_id: str, thread_id: str) -> SessionForkOriginDTO | None:
        published = self._published_fork(session_id, thread_id)
        if published is None:
            return None
        key, point, intent = published
        request = SessionForkRequest.model_validate(intent["request"])
        anchor = point.anchor_item_id
        preview = None
        if anchor is not None and request.anchor_mode != "before":
            _, preview = self._checkpointer.forks.source.describe_anchor(MutationIntentOwner(session_id, thread_id), anchor)
        source, source_session_id, source_thread_id = parse_session_thread_uri(intent["source_uri"])
        definitions = intent.get("persistent_task_definitions")
        return SessionForkOriginDTO(
            source_uri=thread_resource_uri(source.scope_id, source_session_id, source_thread_id,
                                           gateway_authority=source.gateway_authority, item_id=anchor),
            source_title=intent.get("source_title"),
            anchor_preview=preview,
            mode=request.mode, anchor_mode=request.anchor_mode,
            pending_persistent_tasks=self._task_service().pending_fork_copy_names(key, definitions)
                if definitions else [],
        )

    async def retry_fork_tasks(self, session_id: str, thread_id: str) -> dict[str, str]:
        async with self._session_service.session_read_admission(session_id):
            published = await run_sync_shielded(self._published_fork, session_id, thread_id)
        if published is None:
            raise KeyError("目标 Thread 没有已发布的 fork")
        key, _, intent = published
        async with self._key_locks.lock_for(key):
            return await self._copy_persistent_tasks(intent, key, thread_resource_uri(
                self._session_service.workspace_id, session_id, thread_id, gateway_authority=intent["target_gateway_id"],
            ))

    async def _abort_if_unpublished(self, record: SessionCreationRecord, reason: str) -> None:
        current = self._session_service.path_resolver.catalog_store.get_creation_record(record.session_creation_idempotency_key)
        if replace(current, state=record.state, abort_reason=record.abort_reason, record_updated_at=record.record_updated_at) != record:
            raise ValueError("fork_owner_overlap: main 清理的 creation capability 与当前原件不一致")
        if current.state != "preparing":
            return

        async def release_resources() -> None:
            await self._checkpointer.forks.abort_prepared_capture(current, reason)
            await self._goals.abort_fork_goal(current)

        if self._checkpointer.forks.writes_local_prefix_directly(current):
            await self._session_service.abort_prepared_context_fork(current, reason, before_discard=release_resources)
        else:
            await release_resources()
            await self._session_service.abort_prepared_context_fork(current, reason)

    async def _recover_prepared_fork(
        self, record: SessionCreationRecord | ThreadCreationRecord, *, target_session_id: str,
    ) -> bool:
        if record.request_intent_json is None:
            raise RuntimeError("fork startup 缺少冻结请求")
        main = isinstance(record, SessionCreationRecord)
        if isinstance(record, SessionCreationRecord):
            key, thread_id = record.session_creation_idempotency_key, record.main_thread_id
        else:
            key, thread_id = record.thread_creation_idempotency_key, record.child_thread_id
        intent = json.loads(record.request_intent_json)
        try:
            with fork_delivery_context(intent, record.fork_delivery_request_id):
                if isinstance(record, SessionCreationRecord):
                    if self._checkpointer.forks.writes_local_prefix_directly(record):
                        await self._abort_if_unpublished(record, "本地分支在发布前中断，请重新发起分支")
                        return False
                    capture = self._session_service.path_resolver.catalog_store.get_fork_source_capture(copy_operation_id=key)
                    if capture is not None and capture.state == "aborted":
                        # capture 已终结时只继续原创建 owner 的清理，不能重新物化。
                        await self._abort_if_unpublished(record, "fork startup resumed aborted capture cleanup")
                        await self._finish_remote_export(intent, key)
                        return False
                if isinstance(record, ThreadCreationRecord) and record.purpose == "task":
                    await self._resume_task_child(record, target_session_id)
                else:
                    await self.fork(SessionForkRequest.model_validate(intent["request"]))
        except (IncompleteForkSourceCaptureError, ThreadCreationAbortedError) as error:
            # fork 原 owner 完成中止与清理后，startup 才能继续处理其他 operation。
            catalog = self._session_service.path_resolver.catalog_store
            if main:
                current = catalog.get_creation_record(key)
            else:
                with self._threads.for_owner_session(target_session_id) as thread_owner:
                    current = thread_owner.control_store.get_thread_creation_record(key)
            capture = catalog.get_fork_source_capture(copy_operation_id=key)
            if isinstance(error, ThreadCreationAbortedError):
                if intent.get("storage_mode") == "shared_prefix":
                    if main or error.record != current or current.state != "aborted" or capture is not None:
                        raise RuntimeError("共享 Fork 未由原创建记录完成中止") from error
                    logger.warning("fork startup 已中止共享前缀创建: %s", error)
                    return False
                if main or error.record != current or capture is None:
                    raise RuntimeError("fork child 清理未由原 creation owner 完成中止") from error
                self._checkpointer.forks.require_target_capture(capture, creation=current)
                expected_capture = capture
            else:
                expected_capture = error.capture
            if (expected_capture.copy_operation_id, expected_capture.creation_key) != (key, key) or current.state != "aborted" or (
                current.preimage_hash, current.request_intent_json,
            ) != (record.preimage_hash, record.request_intent_json) or capture is None or (
                capture.state, capture.creation_key, capture.target_session_id, capture.target_thread_id,
                capture.preimage_hash, capture.snapshot_id, capture.snapshot_relative_locator,
            ) != (
                "aborted", key, target_session_id, thread_id,
                expected_capture.preimage_hash, expected_capture.snapshot_id, expected_capture.snapshot_relative_locator,
            ):
                raise RuntimeError("fork incomplete capture 未由原 creation owner 完成精确中止") from error
            root = capture_directory(self._session_service.path_resolver.sessions_root, capture)
            if root.exists() or root.is_symlink():
                raise RuntimeError("fork incomplete capture 中止后仍残留私有 snapshot 目录") from error
            logger.warning("fork startup 已中止未完成 capture: %s", error)
            return False
        return True

    async def _register_fork_idle(
        self, session_id: str, record: SessionCreationRecord | ThreadCreationRecord, *, live: bool,
    ) -> None:
        if self._idle is None or record.request_intent_json is None:
            return
        frozen = json.loads(record.request_intent_json).get("idle_fork")
        if frozen is None:
            return
        if isinstance(record, SessionCreationRecord):
            thread_id, key = record.main_thread_id, record.session_creation_idempotency_key
            agent_id = json.loads(record.session_metadata_json)["current_agent_id"]
        else:
            thread_id, key, agent_id = record.child_thread_id, record.thread_creation_idempotency_key, record.initial_agent_id
        if not live:
            if await run_sync_shielded(self._idle.has_fork_receipt, session_id, thread_id, key):
                return
            selected = await self._session_service.thread_selection(session_id, thread_id)
            if selected.archived_at or selected.session_archived_at or selected.thread_delete_operation:
                return
        await run_sync_shielded(
            self._idle.fork_published, session_id, thread_id, key, agent_id, record.record_updated_at,
            ForkIdleTiming.model_validate(frozen), live=live,
        )

    async def register_prepared_sessions(self) -> int:
        """只把 Session owner 的 preparing 身份交给 ThreadRecovery。"""
        if self._recovery is None:
            raise RuntimeError("Session fork preparation 缺少 ThreadRecovery owner")
        registered = 0
        for record in self._session_service.list_preparing_creation_records(purpose="context_fork"):
            self._recovery.register_pending(record.session_id, record.main_thread_id)
            registered += 1
        return registered

    def has_pending_work(self, session_id: str, thread_id: str) -> bool:
        """只核对该 child 的创建记录及附件 settlement，不读 Fork 历史。"""
        main_record = self._session_service.path_resolver.catalog_store.find_context_fork_creation(
            session_id, thread_id,
        )
        if main_record is not None:
            return main_record.state == "preparing" or (
                main_record.state == "published" and self._published_fork_has_pending_work(
                    main_record, session_id=session_id, thread_id=thread_id,
                    key=main_record.session_creation_idempotency_key,
                )
            )
        with self._threads.for_owner_session(session_id, read_only=True) as owner:
            record = owner.control_store.find_context_thread_creation(thread_id)
            if record is None:
                return False
            if record.state == "preparing":
                return True
            if record.purpose == "task" or record.state != "published":
                return False
            settlement = get_copy_attachment_settlement(
                owner.control_store, record.thread_creation_idempotency_key,
            )
            if settlement is not None and settlement.state not in {"committed", "aborted", "target_deleted"}:
                return True
            return self._published_fork_has_pending_work(
                record, session_id=session_id, thread_id=thread_id,
                key=record.thread_creation_idempotency_key,
                settlement=settlement,
            )

    def _published_fork_has_pending_work(
        self, record: SessionCreationRecord | ThreadCreationRecord, *, session_id: str,
        thread_id: str, key: str, settlement=None,
    ) -> bool:
        intent = json.loads(record.request_intent_json)
        if settlement is None:
            with self._threads.for_owner_session(session_id, read_only=True) as owner:
                settlement = get_copy_attachment_settlement(owner.control_store, key)
        if settlement is not None and settlement.state not in {"committed", "aborted", "target_deleted"}:
            return True
        attachments_settled = settlement is not None and settlement.state == "committed"
        definitions = intent.get("persistent_task_definitions")
        if definitions and self._task_service().pending_fork_copy_names(key, definitions):
            return True
        if not attachments_settled:
            for choice in SessionForkRequest.model_validate(intent["request"]).resources:
                reference = choice.owner_reference
                if reference is None or choice.action == "omit":
                    continue
                receipt = self._resource_owners[reference.kind].fork_attach_receipt(
                    reference.resource_id, creation_key=key,
                    thread=ThreadRef(session_id, thread_id), expected_revision=reference.expected_revision,
                )
                if receipt is None or receipt.state != "committed":
                    return True
        if isinstance(record, SessionCreationRecord):
            capture = self._session_service.path_resolver.catalog_store.get_fork_source_capture(
                copy_operation_id=key,
            )
            return capture is not None and self._session_service.path_resolver.catalog_store.get_fork_export_release(
                key,
            )[0] == "pending"
        return False

    async def recover_thread(self, session_id: str, thread_id: str) -> bool | None:
        """按精确 child 身份恢复创建或附件提交，不枚举同 Session 其它 fork。"""
        main_record = self._session_service.path_resolver.catalog_store.find_context_fork_creation(
            session_id, thread_id,
        )
        if main_record is not None:
            if main_record.state == "preparing":
                recovered = await self._recover_prepared_fork(main_record, target_session_id=session_id)
                if not recovered:
                    if self._recovery is not None:
                        self._recovery.changed(session_id, thread_id)
                    return False
            else:
                await self.recover_published_session(session_id)
            if self._recovery is not None:
                self._recovery.changed(session_id, thread_id)
            return
        with self._threads.for_owner_session(session_id) as owner:
            record = owner.control_store.find_context_thread_creation(thread_id)
        if record is None:
            return
        if record.state == "preparing":
            if record.purpose == "task":
                if record.request_intent_json is None:
                    await self._resume_empty_task_child(record, session_id)
                else:
                    await self._resume_task_child(record, session_id)
            elif await self._recover_prepared_fork(record, target_session_id=session_id):
                intent = json.loads(record.request_intent_json)
                await self._copy_persistent_tasks(
                    intent, record.thread_creation_idempotency_key,
                    thread_resource_uri(
                        self._session_service.workspace_id, session_id, thread_id,
                        gateway_authority=intent["target_gateway_id"],
                    ),
                )
            else:
                if self._recovery is not None:
                    self._recovery.changed(session_id, thread_id)
                return False
            if self._recovery is not None:
                self._recovery.changed(session_id, thread_id)
            return
        if record.purpose == "task" or record.state != "published":
            return

        if not self._published_fork_has_pending_work(
            record, session_id=session_id, thread_id=thread_id,
            key=record.thread_creation_idempotency_key,
        ):
            return
        intent = json.loads(record.request_intent_json)
        with self._threads.for_owner_session(session_id, read_only=True) as owner:
            settlement = get_copy_attachment_settlement(
                owner.control_store, record.thread_creation_idempotency_key,
            )
        if settlement is not None and settlement.state not in {"committed", "aborted", "target_deleted"}:
            await self._checkpointer.forks.finalize_published_child_fork(session_id, record)
        await self._copy_persistent_tasks(
            intent, record.thread_creation_idempotency_key,
            thread_resource_uri(
                self._session_service.workspace_id, session_id, record.child_thread_id,
                gateway_authority=intent["target_gateway_id"],
            ),
        )
        await self._settle_live_resources(
            SessionForkRequest.model_validate(intent["request"]),
            key=record.thread_creation_idempotency_key, session_id=session_id, thread_id=thread_id,
        )
        if self._recovery is not None:
            self._recovery.changed(session_id, thread_id)

    async def _resume_empty_task_child(self, record: ThreadCreationRecord, session_id: str) -> None:
        """按创建记录恢复无上下文委派，不读取来源历史或重建 seed。"""
        if record.initial_state != "running" or record.delegation_id is None or record.task_seed is None or record.task_reference is None:
            raise RuntimeError("empty task creation 缺少冻结 seed/reference")
        with self._threads.for_owner_session(session_id) as service:
            await service.create(
                idempotency_key=record.thread_creation_idempotency_key,
                session_id=session_id, thread_id=record.child_thread_id,
                delegation_id=record.delegation_id, initial_state=record.initial_state,
                purpose="task", request_intent=None,
                session_metadata={
                    "graph_binding": json.loads(record.graph_binding),
                    "capability_profile": json.loads(record.capability_profile),
                    "task_seed": json.loads(record.task_seed),
                    "task_reference": json.loads(record.task_reference),
                },
                artifact_manifest={},
                selection=ThreadSelection(record.initial_agent_id, record.initial_model_plan_id),
            )

    async def recover_published_session(self, session_id: str) -> None:
        """恢复已发布 main fork 的原附件、任务和资源提交。"""
        thread_id = self._session_service.path_resolver.main_thread_id(session_id)
        record = self._session_service.path_resolver.catalog_store.find_context_fork_creation(
            session_id, thread_id,
        )
        if record is None or record.state != "published":
            return
        capture = self._session_service.path_resolver.catalog_store.get_fork_source_capture(
            copy_operation_id=record.session_creation_idempotency_key,
        )
        if capture is None:
            raise RuntimeError("已发布 context fork 缺少原 fork capture")
        intent = json.loads(record.request_intent_json)
        with self._threads.for_owner_session(session_id, read_only=True) as owner:
            settlement = get_copy_attachment_settlement(owner.control_store, record.session_creation_idempotency_key)
        attachments_pending = settlement is not None and settlement.state not in {"committed", "aborted", "target_deleted"}
        if attachments_pending:
            await self._checkpointer.forks.finalize_published_fork(record)
        target_uri = thread_resource_uri(
            record.workspace_id, session_id, thread_id, gateway_authority=intent["target_gateway_id"],
        )
        await self._copy_persistent_tasks(intent, record.session_creation_idempotency_key, target_uri)
        if not attachments_pending and settlement is None:
            await self._settle_live_resources(
                SessionForkRequest.model_validate(intent["request"]),
                key=record.session_creation_idempotency_key, session_id=session_id, thread_id=thread_id,
            )
        export_release_state, _ = self._session_service.path_resolver.catalog_store.get_fork_export_release(
            record.session_creation_idempotency_key,
        )
        if export_release_state == "pending":
            await self._settle_remote_fork_capture(capture)

    async def _publish_prepared_fork(self, record: SessionCreationRecord, proof) -> SessionDTO:
        await self._goals.install_fork_goal(record)

        async def register_history(current: SessionCreationRecord) -> None:
            await self._checkpointer.forks.register_materialized_history(current.session_id, current.main_thread_id)

        async def confirm(current: SessionCreationRecord) -> None:
            published = await run_sync_shielded(
                self._session_service.path_resolver.catalog_store.get_creation_record, current.session_creation_idempotency_key,
            )
            await self._register_fork_idle(current.session_id, published, live=current.state == "preparing")
            await self._checkpointer.forks.mark_published_fork(current)
            if (current.state == "preparing" and self._offer_published_name is not None
                and json.loads(current.request_intent_json)["request"].get("naming_intent") == "after_publish"):
                await self._offer_published_name(
                    current.session_id, current.main_thread_id,
                    json.loads(current.session_metadata_json)["current_agent_id"],
                    current.session_creation_idempotency_key, current.display_name,
                )
        session = await self._session_service.publish_prepared_context_fork(
            record, fork_completion=proof, before_catalog_publish=register_history, on_published=confirm,
        )
        await observe_phase(record.session_creation_idempotency_key, "copy.target.published")
        return session


__all__ = ["SessionContextForkService"]
