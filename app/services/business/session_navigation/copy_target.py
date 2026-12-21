"""目标会话导入：目录、Thread、历史与附件均经各自原 owner 提交。"""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.agents.graph_binding import DEEP_AGENT_CAPABILITY_PROFILE
from app.core.exceptions import NotFoundError
from app.core.execution_identity import require_current_gateway_id
from app.core.key_lock_pool import KeyLockPool
from app.core.phase_observer import observe_phase
from app.core.resource_uri import thread_resource_uri
from app.core.session_catalog_store.workspace_copy import (
    CopyDirectoryNode,
    WorkspaceCopyConflict,
)
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.session_control_store.contracts import ThreadSelection
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.session import (
    SessionForkRequest,
    SessionForkResourceChoice,
)
from app.schemas.internal_v2.session_navigation.copy_scope import (
    SessionCopyCapturePlan,
    SessionCopyScope,
    WorkspaceCopyFailure,
    WorkspaceCopyProgress,
    WorkspaceCopyReceipt,
    WorkspaceCopyStatus,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    workspace_session_inventory_uri,
)
from app.services.infrastructure.rollout_context.fork.source_capture import (
    remove_captured_snapshot,
)
from app.services.infrastructure.rollout_context.fork.transfer import (
    fork_delivery_context,
    settle_export_release,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from app.abstractions.session_context import (
        SessionForkTransportProtocol,
        WorkspaceCopySourceProtocol,
    )
    from app.core.session_catalog_store import SessionCreationRecord
    from app.core.session_catalog_store.workspace_copy import CopyCatalogEntry
    from app.domain.session_catalog import ForkSourceCaptureRecord
    from app.schemas.gateway.workspaces import RunWorkspaceCopy, WorkspaceCopyRoutes
    from app.services.business.session_service import SessionService
    from app.services.infrastructure.rollout_context.checkpoint.fork_owner import (
        CheckpointForkOwner,
    )
    from app.services.orchestration.owner_thread_creation_factory import (
        OwnerThreadCreationFactory,
    )


def artifact_key(target_session_id: str, source_thread_id: str) -> tuple[str, str]:
    """在既有 Fork 传输合同内为每个导入 Thread 分配独立 artifact key。"""
    operation = f"workspace-copy:{target_session_id}:{source_thread_id}"
    return operation, "fork-" + hashlib.sha256(operation.encode()).hexdigest()


def workspace_copy_transfer_request(
    record: SessionCreationRecord, capture: ForkSourceCaptureRecord,
) -> SessionForkRequest:
    frozen = json.loads(capture.request_json)
    operation, key = artifact_key(record.session_id, capture.source_thread_id)
    if key != capture.copy_operation_id or frozen["creation_preimage_hash"] != record.preimage_hash:
        raise RuntimeError("导入历史的传输身份与冻结会话不一致")
    return SessionForkRequest(
        idempotency_key=operation,
        source_uri=frozen["source_uri"],
        target_container_uri=workspace_session_inventory_uri(record.workspace_id, gateway_authority=frozen["target_gateway_id"]),
        source_view_id=frozen["source_view_id"], source_view_revision=frozen["source_view_revision"],
        mode="full_rollout_copy", creation_kind="new_session_main",
        resources=[SessionForkResourceChoice.model_validate(choice) for choice in frozen["resources"]],
    )


class WorkspaceSessionCopyOwner:
    def __init__(
        self, sessions: SessionService, threads: OwnerThreadCreationFactory, forks: CheckpointForkOwner,
        transport: SessionForkTransportProtocol | None,
    ) -> None:
        self._sessions = sessions
        self._threads = threads
        self._forks = forks
        self._transport = transport
        self._resolver = sessions.path_resolver
        self._catalog = self._resolver.catalog_store
        self._locks = KeyLockPool()

    async def run(
        self, operation_id: str, command: RunWorkspaceCopy, source: WorkspaceCopySourceProtocol, *, delivery_request_id: str,
    ) -> WorkspaceCopyStatus:
        source_id = command.source_workspace_id
        async with self._locks.lock_for(operation_id):
            try:
                status = await self.status(operation_id, source_workspace_id=source_id)
            except KeyError:
                status = None
            if status is None:
                if command.confirmation is None:
                    raise WorkspaceCopyConflict("首次迁移前需要确认来源范围")
                binding = await source.bind_workspace_copy(command)
                scope = binding.scope
                if scope is None:
                    raise RuntimeError("来源工作区未返回已确认的冻结目录")
                await run_sync_shielded(
                    self._catalog.begin_workspace_copy, operation_id=operation_id,
                    workspace_id=self._sessions.workspace_id, source_workspace_id=scope.workspace_id,
                    source_catalog_revision=scope.catalog_revision, source_scope_json=scope.model_dump_json(),
                    folder_name=f"{binding.source_name[:480]} · 导入的会话", nodes=tuple(
                        CopyDirectoryNode(node.node_id, node.parent_node_id, node.name, node.revision, node.main_thread_id, node.archived_at)
                        for node in scope.nodes
                    ),
                )
                status = await self.status(operation_id, source_workspace_id=source_id)
                routes = binding.routes
            else:
                if (command.confirmation is not None
                        and status.source_catalog_revision != command.confirmation.source_catalog_revision):
                    raise WorkspaceCopyConflict("同一迁移批次不能改变已确认的来源范围")
                routes = None
            pending = [row.source_node_id for row in (status.root, *status.entries)
                       if not status.cancelled and row.status in {"pending", "retryable"}]
        if not pending:
            return status
        if routes is None:
            binding = await source.bind_workspace_copy(command.model_copy(update={"confirmation": None}))
            routes = binding.routes
        artifacts = source.workspace_copy_artifacts(routes)
        for node_id in pending:
            try:
                await self._copy_node(operation_id, node_id, source, routes, artifacts, delivery_request_id)
            except WorkspaceCopyConflict as error:
                if error.code != "workspace_copy_cancelled":
                    raise
                break
        return await self.status(operation_id, source_workspace_id=source_id)

    async def progress(
        self, operation_id: str, *, after_revision: int | None, previous: WorkspaceCopyProgress | None,
    ) -> tuple[int, WorkspaceCopyProgress] | None:
        observation = await run_sync_shielded(
            self._catalog.workspace_copy_progress, operation_id, workspace_id=self._sessions.workspace_id,
            after_revision=after_revision,
        )
        if observation is None:
            return None
        revision, delta, total, cancelled = observation
        return revision, WorkspaceCopyProgress(
            operation_id=operation_id, cancelled=cancelled,
            total_sessions=previous.total_sessions if previous is not None else total or 0,
            published_sessions=(previous.published_sessions if previous is not None else 0) + delta,
        )

    async def status(self, operation_id: str, *, source_workspace_id: str) -> WorkspaceCopyStatus:
        raw, cancelled, results = await run_sync_shielded(
            self._catalog.workspace_copy_results, operation_id, workspace_id=self._sessions.workspace_id,
        )
        scope = SessionCopyScope.model_validate_json(raw)
        if scope.workspace_id != source_workspace_id:
            raise WorkspaceCopyConflict("迁移批次与来源工作区不匹配")

        def receipt(entry: CopyCatalogEntry, present: bool, captured_at: str | None) -> WorkspaceCopyReceipt:
            status = (
                ("published" if present else "deleted") if entry.catalog_revision is not None else
                "cancelled" if cancelled else
                ("retryable" if entry.retryable else "failed") if entry.error is not None else "pending"
            )
            return WorkspaceCopyReceipt(
                source_node_id=entry.source_node_id or None, target_node_id=entry.target_node_id,
                source_revision=entry.source_revision, kind="session" if entry.source_main_thread_id else "folder",
                has_plan=captured_at is not None,
                captured_at=datetime.fromisoformat(captured_at) if captured_at is not None else None,
                name=entry.display_name, catalog_revision=entry.catalog_revision, status=status, message=entry.error,
            )

        by_source = {entry.source_node_id: receipt(entry, present, captured_at) for entry, present, captured_at in results}
        return WorkspaceCopyStatus(
            operation_id=operation_id, source_workspace_id=scope.workspace_id, target_workspace_id=self._sessions.workspace_id,
            source_catalog_revision=scope.catalog_revision, unavailable_session_ids=scope.unavailable_session_ids,
            root=by_source[""], entries=[by_source[node.node_id] for node in scope.nodes], cancelled=cancelled,
        )

    async def _copy_node(
        self, operation_id: str, source_node_id: str | None, source: WorkspaceCopySourceProtocol,
        routes: WorkspaceCopyRoutes, artifacts: SessionForkTransportProtocol, delivery_request_id: str,
    ) -> None:
        async with self._locks.lock_for(operation_id):
            entry = await run_sync_shielded(self._catalog.workspace_copy_entry, operation_id, source_node_id or "")
            if entry.catalog_revision is not None or (entry.error is not None and not entry.retryable):
                return
            try:
                if entry.source_main_thread_id is None:
                    await source.check_workspace_copy(routes)
                    await run_sync_shielded(
                        self._catalog.publish_workspace_copy_folder, entry.target_node_id, workspace_id=self._sessions.workspace_id,
                    )
                    return
                await run_sync_shielded(
                    self._catalog.check_workspace_copy_publication, entry.target_node_id, workspace_id=self._sessions.workspace_id,
                )
                try:
                    record = await run_sync_shielded(self._catalog.get_creation_record, entry.target_node_id)
                except KeyError:
                    assert entry.source_revision is not None and source_node_id is not None
                    outcome = (await source.capture_workspace_copy(routes, source_node_id, entry.source_revision)).result
                    if isinstance(outcome, WorkspaceCopyFailure):
                        if outcome.source_node_id != source_node_id:
                            raise RuntimeError("来源会话失败回执归属不一致")
                        await self._record_failure(entry, outcome.message, retryable=outcome.retryable)
                        return
                    if ((outcome.workspace_id, outcome.session_id, outcome.node_revision)
                            != (routes.source.workspace_id, source_node_id, entry.source_revision)
                            or [thread.thread_id for thread in outcome.threads if thread.kind == "main"] != [entry.source_main_thread_id]):
                        raise RuntimeError("来源 Thread 计划与本批冻结目录不一致")
                    record = await self._sessions.prepare_workspace_copy_session(entry, request_intent={
                        "plan": outcome.model_dump(mode="json"), "target_gateway_id": require_current_gateway_id("workspace copy target"),
                        "delivery_request_id": delivery_request_id,
                    })
                else:
                    if record.state != "preparing" or record.purpose != "workspace_copy":
                        raise WorkspaceCopyConflict("原导入会话已经终结，不能换绑或重新采集")
                    record = await self._sessions.resume_prepared_context_creation(record)
                plan = SessionCopyCapturePlan.model_validate(json.loads(record.request_intent_json)["plan"])
                await self._materialize(record, plan, artifacts)
                await self._finish(record, plan, operation_id, lambda: source.check_workspace_copy(routes))
            except (KeyError, NotFoundError, WorkspaceCopyConflict, WorkspaceSessionContextAccessError, ValueError) as error:
                if (source_node_id is None
                        or isinstance(error, WorkspaceCopyConflict) and error.code == "workspace_copy_cancelled"
                        or isinstance(error, WorkspaceSessionContextAccessError) and not error.owner_rejected):
                    raise
                await self._record_failure(
                    entry, (str(error) or "无法复制此节点")[:2000],
                    retryable=isinstance(error, WorkspaceCopyConflict) and error.code == "workspace_copy_parent_pending",
                )

    async def _record_failure(self, entry: CopyCatalogEntry, message: str, *, retryable: bool) -> None:
        await run_sync_shielded(
            self._catalog.record_workspace_copy_error, entry.target_node_id, message=message, retryable=retryable,
        )
        if not retryable:
            await self._abort_preparing(entry.target_node_id, message)

    async def collect_abandoned(self) -> None:
        before = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        for operation_id, source_node_id, reason in await run_sync_shielded(
            self._catalog.workspace_copies_to_abort, workspace_id=self._sessions.workspace_id, before=before,
        ):
            async with self._locks.lock_for(operation_id):
                entry = await run_sync_shielded(self._catalog.workspace_copy_entry, operation_id, source_node_id)
                if entry.catalog_revision is not None:
                    continue
                await run_sync_shielded(
                    self._catalog.record_workspace_copy_error, entry.target_node_id, message=reason, retryable=False,
                )
                await self._abort_preparing(entry.target_node_id, reason)

    async def cancel(self, operation_id: str, *, source_workspace_id: str) -> WorkspaceCopyStatus:
        source = await run_sync_shielded(
            self._catalog.workspace_copy_source_workspace, operation_id, workspace_id=self._sessions.workspace_id,
        )
        if source != source_workspace_id:
            raise WorkspaceCopyConflict("迁移批次与来源工作区不匹配")
        await run_sync_shielded(self._catalog.cancel_workspace_copy, operation_id, workspace_id=self._sessions.workspace_id)
        # 不等读传输完成才登记取消；释放单会话的物化 holder 后再按原回执清理。
        async with self._locks.lock_for(operation_id):
            result = await self.status(operation_id, source_workspace_id=source_workspace_id)
            for entry in result.entries:
                if entry.catalog_revision is None and entry.has_plan:
                    await self._abort_preparing(entry.target_node_id, "会话导入已取消")
            return result

    async def _abort_preparing(self, target_node_id: str, reason: str) -> None:
        try:
            record = await run_sync_shielded(self._catalog.get_creation_record, target_node_id)
        except KeyError:
            return
        if record.state != "preparing":
            return
        captures = await run_sync_shielded(self._catalog.list_workspace_copy_captures, record.session_creation_idempotency_key)
        attachments = self._forks.source.attachment_store
        for capture in captures:
            if capture.state != "aborted":
                if attachments is not None:
                    await attachments.abort_copy_attachments(capture, record)
                await run_sync_shielded(
                    self._catalog.abort_workspace_copy_capture, capture.copy_operation_id,
                    creation_key=record.session_creation_idempotency_key,
                )
            await run_sync_shielded(remove_captured_snapshot, self._resolver.sessions_root, capture)
        aborted = await self._sessions.abort_prepared_context_fork(record, reason)
        for capture in captures:
            await self.settle_export(aborted, capture)

    async def _materialize(
        self, record: SessionCreationRecord, plan: SessionCopyCapturePlan, transport: SessionForkTransportProtocol,
    ) -> None:
        metadata = json.loads(record.session_metadata_json)
        selection = ThreadSelection(metadata["current_agent_id"], metadata["current_model_plan_id"])
        gateway_id = require_current_gateway_id("workspace copy history")
        with self._threads.for_owner_session(record.session_id, prepared_copy=record) as service:
            for source in plan.threads:
                if source.kind == "main":
                    target_thread_id = record.main_thread_id
                else:
                    result = await service.create(
                        idempotency_key=source.thread_id, session_id=record.session_id, thread_id=None,
                        delegation_id=None, initial_state="idle", purpose="workspace_copy", selection=selection,
                        session_metadata={
                            "graph_binding": asdict(record.graph_binding),
                            "capability_profile": dict(DEEP_AGENT_CAPABILITY_PROFILE),
                            "task_seed": None, "task_reference": None,
                        },
                        artifact_manifest={},
                        request_intent={"display_title": source.title,
                                        "archived_at": source.archived_at.isoformat() if source.archived_at else None},
                    )
                    target_thread_id = result.child_thread_id
                if source.rollout is None:
                    continue
                operation, key = artifact_key(record.session_id, source.thread_id)
                request = SessionForkRequest(
                    idempotency_key=operation, source_uri=thread_resource_uri(
                        plan.workspace_id, plan.session_id, source.thread_id, gateway_authority=gateway_id,
                    ),
                    target_container_uri=workspace_session_inventory_uri(record.workspace_id, gateway_authority=gateway_id),
                    source_view_id=source.rollout.view_id, source_view_revision=source.rollout.view_revision,
                    mode="full_rollout_copy", creation_kind="new_session_main",
                    resources=[SessionForkResourceChoice(resource_uri=uri, action="copy_snapshot")
                               for uri in source.rollout.attachment_uris],
                )
                await self._forks.install_workspace_copy_history(
                    creation=record, target_thread_id=target_thread_id, source_workspace_id=plan.workspace_id,
                    source_owner=MutationIntentOwner(session_id=plan.session_id, thread_id=source.thread_id),
                    point=source.rollout, capture_key=key, request=request, transport=transport,
                )

    async def _finish(
        self, record: SessionCreationRecord, plan: SessionCopyCapturePlan, operation_id: str,
        check_routes: Callable[[], Awaitable[None]],
    ) -> None:
        captures = await run_sync_shielded(
            self._catalog.list_workspace_copy_captures, record.session_creation_idempotency_key,
        )
        await observe_phase(operation_id, "workspace.copy.before_publish", details={"session_id": record.session_id})

        async def register_history(current: SessionCreationRecord) -> None:
            for capture in captures:
                await self._forks.register_materialized_history(current.session_id, capture.target_thread_id)

        async def mark_published(current: SessionCreationRecord) -> None:
            if self._forks.source.attachment_store is not None:
                for capture in captures:
                    await run_sync_shielded(
                        self._forks.source.attachment_store.mark_copy_published, capture,
                        publication_preimage_hash=current.preimage_hash,
                    )

        await check_routes()
        await self._sessions.publish_workspace_copy_session(
            record, verify=lambda directory: self._verify_prepared(directory, record, plan, captures),
            before_catalog_publish=register_history, on_published=mark_published,
        )
        await observe_phase(operation_id, "workspace.copy.published", details={"session_id": record.session_id})
        published = await run_sync_shielded(self._catalog.get_creation_record, record.session_id)
        for capture in captures:
            await self.settle_published(published, capture)

    def _verify_prepared(
        self, directory: Path, record: SessionCreationRecord, plan: SessionCopyCapturePlan,
        captures: tuple[ForkSourceCaptureRecord, ...],
    ) -> None:
        by_thread = {capture.source_thread_id: capture for capture in captures}
        child_ids = []
        with closing(SessionControlStore(directory / CONTROL_DATABASE_NAME, read_only=True)) as control:
            for source in plan.threads:
                if source.kind == "main":
                    thread_id = record.main_thread_id
                else:
                    child = control.get_thread_creation_record(source.thread_id)
                    if child.purpose != "workspace_copy" or child.state != "published":
                        raise RuntimeError("会话导入还未完成全部 Thread")
                    thread_id = child.child_thread_id
                    child_ids.append(thread_id)
                thread_path = self._resolver.resolve_prepared_thread_node(record, thread_id)
                if source.rollout is None:
                    if source.thread_id in by_thread or (thread_path / "rollout").exists():
                        raise RuntimeError("空历史的目标 Thread 不应携带其它 rollout")
                    continue
                capture = by_thread.pop(source.thread_id, None)
                if capture is None or (capture.target_thread_id, capture.state) != (thread_id, "materialized"):
                    raise RuntimeError("目标 Thread 历史尚未完成物化")
                self._forks.verify_installed_copy_history(capture, prepared_session=record)
            if by_thread or set(child_ids) != {row.thread_id for row in control.list_child_thread_rows()}:
                raise RuntimeError("目标 Thread 集合与冻结来源集合不一致")

    async def settle_export(self, creation: SessionCreationRecord, capture: ForkSourceCaptureRecord) -> None:
        key = capture.copy_operation_id
        capture = self._catalog.get_fork_source_capture(copy_operation_id=key)
        state, _ = self._catalog.get_fork_export_release(key)
        if state == "confirmed":
            return
        committed = creation.state == "published"
        if (state != "pending" or capture is None or creation.state not in {"published", "aborted"}
                or capture.state != ("materialized" if committed else "aborted")):
            raise RuntimeError("会话导入来源释放与目标终态不一致")
        intent = json.loads(creation.request_intent_json)
        request = workspace_copy_transfer_request(creation, capture)
        with fork_delivery_context({**intent, "source_remote": True}, intent["delivery_request_id"]):
            await settle_export_release(self._catalog, self._transport, capture, frozen_request=request, committed=committed)

    async def settle_published(self, record: SessionCreationRecord, capture: ForkSourceCaptureRecord) -> None:
        if self._forks.source.attachment_store is not None:
            try:
                await self._forks.source.attachment_store.finalize_copy_attachments(
                    capture, publication_preimage_hash=record.preimage_hash,
                )
            except KeyError:
                # 用户可能在发布后立即删除；实际结算归原删除 owner。
                if await run_sync_shielded(self._catalog.get_published_creation_for_session, record.session_id) != record:
                    raise
                with self._catalog.read_transaction() as connection:
                    if connection.execute("SELECT 1 FROM nodes WHERE node_id = ? AND state = 'active'", (record.session_id,)).fetchone():
                        raise
        await self.settle_export(record, capture)
