"""Checkpoint fork 的显式 source/copy/recovery 编排入口。"""


from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import replace

from app.abstractions.session_context import SessionForkTransportProtocol
from app.core.execution_identity import get_current_gateway_id
from app.core.identifier import create_uuid_hex
from app.core.phase_observer import observe_phase
from app.core.resource_uri import (
    parse_resource_uri,
    parse_session_thread_uri,
    thread_resource_uri,
)
from app.core.session_catalog_store import SessionCreationRecord
from app.core.session_catalog_store.creation_envelope import (
    compute_session_creation_preimage_hash,
)
from app.core.session_catalog_store.workspace_copy import WorkspaceCopyConflict
from app.core.session_control_store import SessionControlStore, ThreadCreationRecord
from app.core.session_lifecycle_gate import NavigationTopologyGate, SessionLifecycleGate
from app.core.shielded_cleanup import run_sync_shielded
from app.core.sqlite_state import sqlite_file_uri
from app.core.thread_creation import compute_thread_creation_preimage_hash
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.session_catalog import (
    ForkSourceCaptureRecord,
    SharedForkPrefix,
    ThreadForkCompletion,
)
from app.schemas.internal_v2.session import (
    ForkItemSelector,
    SessionForkRequest,
    SessionForkResourceChoice,
)
from app.schemas.internal_v2.session_navigation.copy_scope import (
    SessionCopyRolloutPoint,
)
from app.services.infrastructure.attachment_blob_catalog.fork_store import (
    SharedForkAttachmentTarget,
)
from app.services.infrastructure.rollout_context.checkpoint.fork_copy import (
    CheckpointForkCopy,
)
from app.services.infrastructure.rollout_context.checkpoint.fork_recovery import (
    CheckpointForkRecovery,
)
from app.services.infrastructure.rollout_context.checkpoint.fork_source import (
    CheckpointForkSource,
    RolloutForkResult,
)
from app.services.infrastructure.rollout_context.fork.snapshot_copy import (
    finalize_target_snapshot_publication,
    recover_target_snapshot_publication,
)
from app.services.infrastructure.rollout_context.fork.source_capture import (
    IncompleteForkSourceCaptureError,
    capture_directory,
    read_captured_snapshot,
    remove_captured_snapshot,
)
from app.services.infrastructure.rollout_context.fork.source_snapshot import (
    ForkSourceSnapshot,
)
from app.services.infrastructure.rollout_context.fork.transfer import (
    import_captured_artifact,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_text,
)


class CheckpointForkOwner:
    def __init__(
        self, *, storage, source: CheckpointForkSource,
        copy: CheckpointForkCopy, recovery: CheckpointForkRecovery,
    ) -> None:
        self._storage = storage
        self.source = source
        self.copy = copy
        self.recovery = recovery
        # 只证明本次授权请求落到同一个实际 owner；不是持久 storage identity。
        self.instance_id = create_uuid_hex(namespace="fork/owner_instance")

    def verify_source_domain(self, source_domain: str, target_domain: str, source_instance_id: str) -> bool:
        """稳定域来自实际 catalog owner；同域必须由本次活 owner 握手证明。"""
        same_owner = source_instance_id == self.instance_id
        if (source_domain == target_domain) != same_owner:
            raise ValueError("fork_owner_overlap: 稳定资源域与本次实际 owner 不一致，拒绝捕获或导入")
        return same_owner

    def require_creation_capture_decision(
        self, creation: SessionCreationRecord | ThreadCreationRecord, *, target_session_id: str,
        intent: dict[str, object],
    ) -> tuple[str, str, bool]:
        """恢复消费 creation preimage 内的授权决定，不重新用 scope 猜测实际 owner。"""
        catalog = self._storage.forks._catalog_store()
        if creation.request_intent_json is None or json.loads(creation.request_intent_json) != intent:
            raise ValueError("fork_owner_overlap: capture 决定缺少原 creation 的完整冻结意图")
        request = SessionForkRequest.model_validate(intent["request"])
        if isinstance(creation, SessionCreationRecord):
            key, creation_kind, purposes = creation.session_creation_idempotency_key, "new_session_main", {"context_fork"}
            target_domain = creation.workspace_id
            if creation.session_id != target_session_id:
                raise ValueError("fork_owner_overlap: capture 决定与实际 target Session 不一致")
            preimage = compute_session_creation_preimage_hash(
                workspace_id=creation.workspace_id, parent_node_id=creation.parent_node_id,
                title=creation.display_name, title_source=creation.title_source, purpose=creation.purpose,
                graph_binding=creation.graph_binding, session_metadata=json.loads(creation.session_metadata_json),
                request_intent=intent,
            )
        else:
            key, creation_kind, purposes = creation.thread_creation_idempotency_key, "new_child_thread", {"task", "fork"}
            target_domain = catalog.get_node(target_session_id).workspace_id
            preimage = compute_thread_creation_preimage_hash(
                workspace_id=target_domain, session_id=target_session_id, thread_id=None,
                delegation_id=creation.delegation_id, initial_state=creation.initial_state,
                session_metadata={
                    "graph_binding": json.loads(creation.graph_binding),
                    "capability_profile": json.loads(creation.capability_profile),
                    "task_seed": json.loads(creation.task_seed) if creation.task_seed is not None else None,
                    "task_reference": json.loads(creation.task_reference) if creation.task_reference is not None else None,
                },
                artifact_manifest={}, purpose=creation.purpose, request_intent=intent,
            )
        if (self._target_creation(key, creation_kind, target_session_id) != creation
            or creation.purpose not in purposes or creation.state not in {"preparing", "published", "aborted"}
            or request.creation_kind != creation_kind or preimage != creation.preimage_hash):
            raise ValueError("fork_owner_overlap: capture 决定与本地 creation 原件/preimage 不一致")
        source, source_session_id, source_thread_id = parse_session_thread_uri(intent["source_uri"])
        target = parse_resource_uri(request.target_container_uri)
        decision = intent["capture_decision"]
        if not isinstance(decision, dict) or set(decision) != {
            "source_storage_domain_id", "target_storage_domain_id", "capture_owner",
        }:
            raise ValueError("fork_owner_overlap: creation 缺少完整的持久 capture 决定")
        source_domain = decision["source_storage_domain_id"]
        local = decision["capture_owner"] == "local"
        if (decision["capture_owner"] not in {"local", "source_export"}
            or source_domain != source.scope_id or decision["target_storage_domain_id"] != target_domain
            or target.scope_id != target_domain or local != (source_domain == target_domain)
            or not intent["source_remote"] and not local
            or (source_session_id, source_thread_id) != (intent["source_session_id"], intent["source_thread_id"])
            or source_thread_id is None or source.gateway_authority not in {None, intent["source_gateway_id"]}
            or target.gateway_authority not in {None, intent["target_gateway_id"]}):
            raise ValueError("fork_owner_overlap: 持久 capture 决定与冻结请求/实际 target owner 不一致")
        # 相等只核对已授权的持久决定；首次 local 决定必须先经实际 owner nonce 握手。
        return source_domain, target_domain, local

    @staticmethod
    def writes_local_prefix_directly(creation: SessionCreationRecord | None) -> bool:
        if creation is None or creation.purpose != "context_fork" or creation.request_intent_json is None:
            return False
        intent = json.loads(creation.request_intent_json)
        return intent["capture_decision"]["capture_owner"] == "local" and intent["request"]["mode"] != "full_rollout_copy"

    def require_target_capture(
        self, expected: ForkSourceCaptureRecord, *, creation: SessionCreationRecord | ThreadCreationRecord | None = None,
    ) -> ForkSourceCaptureRecord:
        """物化、终结与清理只消费原 target creation 的同一 capture 和完整冻结请求。"""
        catalog = self._storage.forks._catalog_store()
        capture = catalog.get_fork_source_capture(copy_operation_id=expected.copy_operation_id)
        if (capture != expected or capture.copy_operation_id != capture.creation_key
            or hashlib.sha256(capture.request_json.encode()).hexdigest() != capture.preimage_hash):
            raise ValueError("fork_owner_overlap: target capture 缺失或 operation/preimage 已漂移")
        request = json.loads(capture.request_json)
        current = self._capture_target_creation(capture)
        if creation is not None and current != creation:
            raise ValueError("fork_owner_overlap: target capture 不属于传入的 creation owner")
        creation = current
        if creation is None or creation.request_intent_json is None:
            raise ValueError("fork_owner_overlap: target capture 缺少精确本地 creation")
        if request["creation_kind"] == "new_session_main":
            target_session, target_id = creation.session_id, creation.main_thread_id
            purposes = {"context_fork"}
            target_main = creation.main_thread_id
        else:
            target_session, target_id = capture.target_session_id, creation.child_thread_id
            purposes = {"task", "fork"}
            target_main = self._storage.storage._path_resolver.main_thread_id(target_session)
        if (target_session, target_id, creation.preimage_hash) != (
            capture.target_session_id, capture.target_thread_id, request["creation_preimage_hash"],
        ) or creation.purpose not in purposes or creation.state not in {"preparing", "published", "aborted"}:
            raise ValueError("fork_owner_overlap: target capture 与本地 creation owner 不一致")
        intent = json.loads(creation.request_intent_json)
        source_domain, target_domain, local = self.require_creation_capture_decision(
            creation, target_session_id=target_session, intent=intent,
        )
        release_state, _ = catalog.get_fork_export_release(capture.copy_operation_id)
        if (local and release_state is not None) or (not local and release_state not in {"pending", "confirmed"}):
            raise ValueError("fork_owner_overlap: target capture 的 release 状态与原 creation 决定不一致")
        if (intent["source_session_id"], intent["source_thread_id"], intent["source_uri"]) != (
            capture.source_session_id, capture.source_thread_id, request["source_uri"],
        ):
            raise ValueError("fork_owner_overlap: target capture 与 creation 来源不一致")
        frozen = SessionForkRequest.model_validate(intent["request"])
        selector = frozen.item_selector
        point = RolloutForkResult(**intent["source_point"]) if selector is None else None
        # 域值核对原 creation 的持久授权；不从域相等或 release 缺省推导实际 owner。
        if request != {
            "source_uri": intent["source_uri"],
            "source_view_id": selector.view_id if selector is not None else point.source_view_id,
            "source_view_revision": frozen.source_view_revision if selector is not None else point.source_view_revision,
            "anchor_item_id": selector.item_id if selector is not None else point.anchor_item_id,
            "mode": frozen.mode, "anchor_mode": frozen.anchor_mode, "relationship": frozen.relationship or "detached",
            "checkpoint_ns": "", "creation_kind": frozen.creation_kind,
            "resources": [choice.model_dump(mode="json") for choice in self.materialized_resource_choices(frozen, intent)],
            "source_storage_domain_id": source_domain, "target_storage_domain_id": target_domain,
            "target_gateway_id": intent["target_gateway_id"],
            "target_main_thread_id": target_main, "creation_preimage_hash": creation.preimage_hash,
        }:
            raise ValueError("fork_owner_overlap: target capture 与完整冻结 creation 请求不一致")
        return capture

    def export_release_decision(
        self, capture: ForkSourceCaptureRecord,
    ) -> tuple[SessionCreationRecord | ThreadCreationRecord, bool] | None:
        """只有目标已发布或中止的冻结回执才授权结算来源。"""
        creation = self._capture_target_creation(capture)
        if creation is None:
            raise ValueError("fork export release 缺少精确本地 creation")
        self.require_target_capture(capture, creation=creation)
        state, _ = self._storage.forks._catalog_store().get_fork_export_release(capture.copy_operation_id)
        if state in {None, "confirmed"} or creation.state == "preparing":
            return None
        committed = creation.state == "published"
        if (state != "pending" or creation.state not in {"published", "aborted"}
                or capture.state != ("materialized" if committed else "aborted")):
            raise RuntimeError("fork export release 的 target capture、creation 或 journal 终态不一致")
        return creation, committed

    def _capture_target_creation(self, capture: ForkSourceCaptureRecord) -> SessionCreationRecord | ThreadCreationRecord | None:
        """只按精确 target key 查找；远端 source export 没有本地 target creation。"""
        request = json.loads(capture.request_json)
        return self._target_creation(capture.creation_key, request["creation_kind"], capture.target_session_id)

    def _target_creation(
        self, key: str, creation_kind: str, target_session_id: str,
    ) -> SessionCreationRecord | ThreadCreationRecord | None:
        """只从当前 storage owner 的精确 journal 解析目标，不跨库寻找同名 ID。"""
        catalog = self._storage.forks._catalog_store()
        if creation_kind == "new_session_main":
            try:
                return catalog.get_creation_record(key)
            except KeyError:
                return None
        if creation_kind != "new_child_thread":
            return None
        try:
            catalog.get_node(target_session_id)
        except KeyError:
            return None
        directory = self._storage.storage._path_resolver.resolve_session_node(target_session_id)
        control = SessionControlStore(directory / "session-control.sqlite", read_only=True)
        try:
            try:
                return control.get_thread_creation_record(key)
            except KeyError:
                return None
        finally:
            control.close()

    def require_source_export(self, capture: ForkSourceCaptureRecord) -> None:
        """来源释放不能消费本地 target 的 journal，即使稳定资源域恰好相同。"""
        catalog = self._storage.forks._catalog_store()
        if (catalog.get_fork_source_capture(copy_operation_id=capture.copy_operation_id) != capture
            or catalog.get_fork_export_release(capture.copy_operation_id) != (None, None)
            or self._capture_target_creation(capture) is not None):
            raise ValueError("fork_owner_overlap: source export 与本地 target creation/capture 重叠")

    @staticmethod
    def materialized_resource_choices(
        request: SessionForkRequest, intent: dict[str, object],
    ) -> list[SessionForkResourceChoice]:
        source_uri = intent["source_uri"]
        source, source_session_id, source_thread_id = parse_session_thread_uri(source_uri)
        source_gateway_id = intent["source_gateway_id"]
        if source_thread_id is None:
            raise RuntimeError("fork materialization source owner 未返回精确 Thread URI")
        if not isinstance(source_gateway_id, str) or not source_gateway_id:
            raise RuntimeError("fork materialization source owner 缺少 Gateway identity")
        if source.gateway_authority not in {None, source_gateway_id}:
            raise RuntimeError("fork materialization source Thread URI 与 owner Gateway 不一致")

        local_thread_uri = thread_resource_uri(source.scope_id, source_session_id, source_thread_id)
        owner_thread_uris = {source_uri, local_thread_uri}
        owner_thread_uris.add(thread_resource_uri(
            source.scope_id, source_session_id, source_thread_id,
            gateway_authority=source_gateway_id,
        ))
        choices: list[SessionForkResourceChoice] = []
        canonical_uris: set[str] = set()
        for choice in request.resources:
            if choice.owner_reference is not None:
                continue
            canonical_uri = choice.resource_uri
            if canonical_uri is None:
                raise ValueError("静态资源选择缺少 URI")
            if canonical_uri in owner_thread_uris:
                canonical_uri = source_uri
            if canonical_uri in canonical_uris:
                raise ValueError("duplicate_fork_resource_after_owner_normalization")
            canonical_uris.add(canonical_uri)
            choices.append(choice.model_copy(update={"resource_uri": canonical_uri}))
        return choices

    def copy_resource_results(self, capture: ForkSourceCaptureRecord) -> list[dict[str, object]]:
        """结果从各资源 owner 的持久发布证据读取，重试不读取来源。"""
        resources = self.source.attachment_store.copy_resource_results(capture) if self.source.attachment_store is not None else []
        return resources

    async def prepare_shared_child(
        self, session_id: str, record: ThreadCreationRecord, *,
        freeze_completion: Callable[[ThreadForkCompletion], ThreadCreationRecord],
        request: SessionForkRequest, intent: dict[str, object],
    ) -> None:
        source_ids = record.shared_fork_source
        assert source_ids is not None
        source = MutationIntentOwner(*source_ids)
        if record.fork_completion is None:
            _, _, same_owner = self.require_creation_capture_decision(record, target_session_id=session_id, intent=intent)
            if not same_owner or source.session_id != session_id:
                raise RuntimeError("共享 Fork 必须由同一 Session 的 Rollout owner 冻结")
            selector = request.item_selector
            completed_view_revision = None
            if request.mode == "last_completed_turn_fork":
                point = RolloutForkResult(**intent["source_point"])
                selector = ForkItemSelector(
                    item_id=point.anchor_item_id, view_id=point.source_view_id, anchor_mode=request.anchor_mode,
                )
                completed_view_revision = point.source_view_revision
            assert selector is not None

            def freeze(prefix: SharedForkPrefix) -> None:
                nonlocal record
                record = freeze_completion(ThreadForkCompletion(
                    target_session_id=session_id, target_thread_id=record.child_thread_id, shared_prefix=prefix,
                ))

            await self.source.freeze_shared_prefix(
                source, selector, freeze, completed_view_revision=completed_view_revision,
            )
        proof = self.read_child_fork_completion(session_id, record)
        choices = {
            choice.resource_uri: choice.action
            for choice in self.materialized_resource_choices(request, intent)
        } if request.resources else {}
        if choices.pop(intent["source_uri"], None) in {"omit", "unsupported"}:
            raise ValueError("context_required_resource: 必需正文不能遗漏")
        attachments = self.source.attachment_store
        async with self.source._source_read_admission(session_id):
            self.source.resolve_thread_owner(session_id, source.thread_id)
            references = await run_sync_shielded(self.source.shared_prefix_attachments, session_id, proof.shared_prefix)
            if not references and not choices:
                return
            if attachments is None:
                raise RuntimeError("共享 Fork 缺少原附件 owner")
            target = SharedForkAttachmentTarget.from_creation(session_id, record)
            snapshots = await run_sync_shielded(
                attachments.prepare_shared_fork_attachments, target, source_thread_id=source.thread_id,
                references=references, choices=choices, target_gateway_id=intent["target_gateway_id"],
            )
        await attachments.reserve_copy_attachments(target, record, snapshots)

    def shared_child_resource_results(self, session_id: str, record: ThreadCreationRecord) -> list[dict[str, object]]:
        attachments = self.source.attachment_store
        return attachments.copy_resource_results(
            SharedForkAttachmentTarget.from_creation(session_id, record),
        ) if attachments is not None else []

    async def afork(
        self,
        *,
        source_session_id: str,
        target_session_id: str,
        source_uri: str,
        source_owner: MutationIntentOwner | None = None,
        target_owner: MutationIntentOwner | None = None,
        creation_record: SessionCreationRecord | None = None,
        thread_creation_record: ThreadCreationRecord | None = None,
        fork_id: str | None = None,
        materialization_id: str | None = None,
        mode: str = "last_completed_turn_fork",
        anchor_mode: str = "inclusive",
        relationship: str = "detached",
        checkpoint_ns: str = "",
        source_preflight: RolloutForkResult | None = None,
        source_view_id: str | None = None,
        source_view_revision: int | None = None,
        anchor_item_id: str | None = None,
        resource_choices: list[dict[str, object]] | None = None,
        source_storage_domain_id: str | None = None,
        target_storage_domain_id: str | None = None,
        source_transport: SessionForkTransportProtocol | None = None,
        transfer_request: SessionForkRequest | None = None,
        source_owner_instance_id: str | None = None,
    ) -> RolloutForkResult:
        """先冻结全部 source facts，再只从私有快照物化 target。"""
        if creation_record is not None and thread_creation_record is not None:
            raise ValueError("fork target 只能有一个 creation owner")
        if thread_creation_record is not None:
            if thread_creation_record.request_intent_json is None or thread_creation_record.state != "preparing":
                raise RuntimeError("fork child target 必须是本次 preparing creation intent")
            prepared_owner = MutationIntentOwner(session_id=target_session_id, thread_id=thread_creation_record.child_thread_id)
            if target_owner is not None and target_owner != prepared_owner:
                raise RuntimeError("fork child target owner 与 creation intent 不匹配")
            target_owner = prepared_owner
            with self._storage.storage.fork_paths.prepared_child_fork_target_scope(target_session_id, thread_creation_record):
                pass
        elif creation_record is None:
            target_owner = self.source._require_thread_owner(
                target_session_id, target_owner
            )
        else:
            if creation_record.session_id != target_session_id:
                raise RuntimeError("prepared fork creation record target 不匹配")
            prepared_owner = self.source.resolve_prepared_main_thread_owner(creation_record)
            if target_owner is not None and target_owner != prepared_owner:
                raise RuntimeError(
                    "fork prepared target owner 与 creation record 不匹配"
                )
            target_owner = prepared_owner
        catalog = self._storage.forks._catalog_store()
        creation_key = (
            creation_record.session_creation_idempotency_key if creation_record is not None
            else thread_creation_record.thread_creation_idempotency_key if thread_creation_record is not None else None
        )
        operation_id = creation_key or (fork_id if fork_id is not None else create_uuid_hex(namespace="fork/operation"))
        source_external = source_transport is not None
        creation = creation_record or thread_creation_record
        creation_intent = json.loads(creation.request_intent_json) if creation is not None else None
        if creation is not None:
            _, _, local = self.require_creation_capture_decision(
                creation, target_session_id=target_session_id, intent=creation_intent,
            )
            if local == source_external:
                raise ValueError("fork_owner_overlap: capture 执行方式与原 creation 的授权决定不一致")
        if source_external and (transfer_request is None or source_owner is None):
            raise ValueError("跨端 fork 必须提供精确 source owner 和冻结 transfer request")
        if source_external and relationship == "pinned":
            raise ValueError("fork_remote_retention_unsupported: 来源端未提供独立 pinned retention 授权")
        capture = catalog.get_fork_source_capture(copy_operation_id=operation_id)
        if capture is None:
            if not source_external:
                source_owner = self.source._require_thread_owner(source_session_id, source_owner)
            elif not isinstance(source_owner_instance_id, str) or not source_owner_instance_id:
                raise ValueError("fork source capture 缺少本次实际 owner 握手")
        else:
            frozen_owner = MutationIntentOwner(session_id=capture.source_session_id, thread_id=capture.source_thread_id)
            if source_owner is not None and source_owner != frozen_owner:
                raise RuntimeError("fork recovery source owner 与冻结 capture 不一致")
            source_owner = frozen_owner
        frozen_request = json.loads(capture.request_json) if capture is not None else None
        actual_target_domain = (creation_record.workspace_id if creation_record is not None
                                else catalog.get_node(target_session_id).workspace_id)
        source_domain = source_storage_domain_id or (frozen_request["source_storage_domain_id"] if frozen_request is not None
                                                    else catalog.get_node(source_session_id).workspace_id)
        target_domain = target_storage_domain_id or actual_target_domain
        if target_domain != actual_target_domain:
            raise ValueError("fork_owner_overlap: 冻结 target 资源域与实际 creation owner 不一致")
        if capture is None:
            same_owner = self.verify_source_domain(
                source_domain, target_domain, source_owner_instance_id if source_external else self.instance_id,
            )
            if same_owner and catalog.get_node(source_session_id).workspace_id != source_domain:
                raise ValueError("fork_owner_overlap: 冻结 source 资源域与实际 source owner 不一致")
            if source_external and same_owner:
                raise ValueError("fork_owner_overlap: 同 owner capture 不允许绕行来源 export")
        else:
            release_state, _ = catalog.get_fork_export_release(operation_id)
            if (source_external and release_state not in {"pending", "confirmed"}
                or not source_external and release_state is not None):
                raise RuntimeError("fork capture 的冻结 release owner 状态非法")
        capture = catalog.reserve_fork_source_capture(
            copy_operation_id=operation_id, creation_key=creation_key,
            source_session_id=source_session_id, source_thread_id=source_owner.thread_id,
            target_session_id=target_session_id, target_thread_id=target_owner.thread_id,
            fork_id=strict_text(fork_id, field="fork_id") if fork_id is not None else None,
            materialization_id=strict_text(materialization_id, field="materialization_id") if materialization_id is not None else None,
            source_external=source_external,
            request={"source_uri": strict_text(source_uri, field="source_uri"),
                     "source_view_id": source_view_id, "source_view_revision": source_view_revision,
                     "anchor_item_id": anchor_item_id,
                     "mode": mode, "anchor_mode": anchor_mode, "relationship": relationship,
                     "checkpoint_ns": checkpoint_ns,
                      "creation_kind": "new_session_main" if creation_record is not None else "new_child_thread" if thread_creation_record is not None else "existing_empty_thread",
                      "resources": resource_choices or [],
                       "source_storage_domain_id": source_domain,
                       "target_storage_domain_id": target_domain,
                       "target_gateway_id": get_current_gateway_id(),
                       "target_main_thread_id": target_owner.thread_id if creation_record is not None
                       else self.source.resolve_main_thread_owner(target_session_id).thread_id,
                      "creation_preimage_hash": creation_record.preimage_hash if creation_record is not None else thread_creation_record.preimage_hash if thread_creation_record is not None else None},
        )
        if capture.state == "aborted":
            raise RuntimeError("fork source capture 已 aborted，拒绝复用")
        if creation is not None:
            self.require_target_capture(capture, creation=creation)
        await observe_phase(operation_id, "copy.source.reserved")
        fork_id, materialization_id = capture.fork_id, capture.materialization_id
        if relationship == "pinned" and capture.state != "materialized":
            await self.recovery.begin_pinned_fork_retention_claim(capture)
            await observe_phase(operation_id, "fork.retention.claimed", details={
                "fork_id": fork_id, "source_session_id": source_session_id,
                "target_session_id": target_session_id,
            })
        target_scope = (
            self._storage.storage.fork_paths.prepared_fork_target_scope(creation_record)
            if creation_record is not None else self._storage.storage.fork_paths.prepared_child_fork_target_scope(target_session_id, thread_creation_record)
            if thread_creation_record is not None else nullcontext()
        )
        with target_scope:
            if capture.state == "materialized":
                with self._storage.storage._connect(target_owner.thread_id, checkpoint_ns,
                                                   session_id=target_session_id, read_only=True) as connection:
                    row = connection.execute(
                        "SELECT source_checkpoint_id,source_view_id,status,source_snapshot_sha256 "
                        "FROM fork_materializations WHERE materialization_id=? AND target_session_id=? AND target_thread_id=? AND checkpoint_ns=?",
                        (capture.materialization_id, target_session_id, target_owner.thread_id, checkpoint_ns),
                    ).fetchone()
                if row is None or row[2:] != ("committed", capture.snapshot_sha256):
                    raise RuntimeError("fork materialized capture 缺少精确 target committed journal")
                point = capture.captured_point
                if row[1] != point.source_view_id:
                    raise RuntimeError("source-mismatch: committed journal 与冻结 source point 的 view 不一致")
                if source_preflight is not None and (
                    row[0], row[1], point.source_view_revision, point.anchor_item_id,
                ) != (
                    source_preflight.source_checkpoint_id, source_preflight.source_view_id,
                    source_preflight.source_view_revision, source_preflight.anchor_item_id,
                ):
                    raise RuntimeError("source-mismatch: committed journal 与原 creation 的冻结 source point 不一致")
                return RolloutForkResult(
                    source_checkpoint_id=row[0], source_view_id=row[1],
                    source_view_revision=point.source_view_revision, anchor_item_id=point.anchor_item_id,
                    fork_id=capture.fork_id, materialization_id=capture.materialization_id,
                    journal_state="committed", source_snapshot_sha256=capture.snapshot_sha256,
                )
            storage = self._storage.storage
            root = capture_directory(storage.sessions_dir, capture)
            direct = self.writes_local_prefix_directly(creation_record)
            if not direct and (root.exists() or root.is_symlink()):
                source_snapshot, marker_hash = await run_sync_shielded(
                    read_captured_snapshot, self._storage.storage.sessions_dir, capture,
                )
            else:
                if capture.state != "preparing":
                    raise RuntimeError("fork captured journal 缺少冻结 snapshot，禁止读取当前 source 补齐")
                if source_external:
                    # 来源先确认独立 export；首次接收正文时才创建目标 artifact 目录。
                    source_snapshot, marker_hash = await import_captured_artifact(
                        source_transport, transfer_request, self._storage.storage.sessions_dir, capture,
                    )
                else:
                    # creation 已固定 local 授权；无目录才允许由当前实际 owner 捕获原 source point。
                    source_owner = self.source._require_thread_owner(source_session_id, source_owner)
                    if catalog.get_node(source_session_id).workspace_id != source_domain:
                        raise ValueError("fork_owner_overlap: 本地 capture 的实际 source catalog 归属已漂移")
                    await observe_phase(operation_id, "copy.source.local_capture_authorized", details={
                        "gateway_id": get_current_gateway_id(), "same_storage_owner": True,
                        "source_gateway_id": creation_intent["source_gateway_id"] if creation_intent is not None else get_current_gateway_id(),
                    })
                    if not direct:
                        root.mkdir(parents=True, exist_ok=False, mode=0o700)
                    source_snapshot, marker_hash = await self.source._capture_fork_source_snapshot(
                        source_session_id=source_session_id, source_owner=source_owner, mode=mode,
                        checkpoint_ns=checkpoint_ns, snapshot_root=root, capture_record=capture,
                        same_storage_owner=True,
                        allow_tool_item_fork=(creation_record is not None and creation_record.purpose == "context_fork"
                                              or thread_creation_record is not None and thread_creation_record.purpose == "fork"),
                        source_gateway_id=creation_intent["source_gateway_id"] if creation_intent is not None else get_current_gateway_id(),
                        direct_target_root=storage.root(
                            target_session_id, checkpoint_ns, thread_id=target_owner.thread_id,
                        ).parent if direct else None,
                    )
            if source_external and source_snapshot.attachments:
                if self.source.attachment_store is None:
                    raise RuntimeError("fork import 附件缺少目标 AttachmentBlobStore owner")
                await self.source.attachment_store.accept_fork_import(
                    replace(capture, snapshot_sha256=source_snapshot.snapshot_sha256, marker_sha256=marker_hash),
                    source_snapshot.attachments,
                )
            await observe_phase(operation_id, "copy.source.before_captured_cas")
            capture = catalog.mark_fork_source_captured(
                capture, snapshot_sha256=source_snapshot.snapshot_sha256, marker_sha256=marker_hash,
                source_point=source_snapshot.source_point,
            )
            await observe_phase(operation_id, "copy.source.captured")
            result = await self._install_captured_history(
                capture, source_snapshot, source_owner=source_owner, target_owner=target_owner,
                source_uri=source_uri, mode=mode, anchor_mode=anchor_mode, relationship=relationship,
                checkpoint_ns=checkpoint_ns, source_preflight=source_preflight,
                creation_record=creation_record or thread_creation_record,
            )
            catalog.finish_fork_source_capture(operation_id, state="materialized")
            if creation_record is None and thread_creation_record is None and self.source.attachment_store is not None:
                await self.source.attachment_store.finalize_copy_attachments(capture, publication_preimage_hash=capture.preimage_hash)
            await run_sync_shielded(remove_captured_snapshot, self._storage.storage.sessions_dir, capture)
            return replace(result, journal_state="committed")

    async def _install_captured_history(
        self, capture_record: ForkSourceCaptureRecord, source_snapshot: ForkSourceSnapshot,
        *, source_owner: MutationIntentOwner, target_owner: MutationIntentOwner,
        source_uri: str, mode: str, anchor_mode: str, relationship: str, checkpoint_ns: str,
        source_preflight: RolloutForkResult | None,
        creation_record: SessionCreationRecord | ThreadCreationRecord | None,
    ) -> RolloutForkResult:
        operation_id = capture_record.copy_operation_id
        fork_id, materialization_id = capture_record.fork_id, capture_record.materialization_id
        source_session_id, target_session_id = source_owner.session_id, target_owner.session_id
        result = await self.copy._afork_from_snapshot(
            source_session_id=source_session_id,
            source_uri=source_uri,
            target_session_id=target_session_id,
            source_owner=source_owner,
            target_owner=target_owner,
            source_snapshot=source_snapshot,
            fork_id=fork_id,
            materialization_id=materialization_id,
            mode=mode,
            anchor_mode=anchor_mode,
            relationship=relationship,
            checkpoint_ns=checkpoint_ns,
            source_preflight=source_preflight,
            capture_record=capture_record,
            creation_record=creation_record,
        )
        await observe_phase(operation_id, "fork.target_committed", details={
            "fork_id": fork_id, "source_session_id": source_session_id,
            "target_session_id": target_session_id,
            "target_index_relative_locator": str(self._storage.storage.index_path(
                target_session_id, checkpoint_ns, thread_id=target_owner.thread_id,
            ).relative_to(self._storage.storage.sessions_dir.parent)),
        })
        if relationship == "pinned":
            await self.recovery.activate_pinned_fork_retention(capture_record)

        def complete_target() -> None:
            self._storage.forks.complete_fork_materialization(
                materialization_id=materialization_id,
                target_session_id=target_session_id,
                target_thread_id=target_owner.thread_id,
                checkpoint_ns=checkpoint_ns,
            )
            if capture_record.marker_sha256 is not None:
                finalize_target_snapshot_publication(
                    self._storage.storage, target_session_id=target_session_id,
                    target_thread_id=target_owner.thread_id, checkpoint_ns=checkpoint_ns,
                    materialization_id=materialization_id,
                )

        # 取消后也须等此次 journal 提交与暂存清理结束，才能交还创建准入。
        await run_sync_shielded(complete_target)
        return result

    async def install_workspace_copy_history(
        self, *, creation: SessionCreationRecord, target_thread_id: str, source_workspace_id: str,
        source_owner: MutationIntentOwner, point: SessionCopyRolloutPoint, capture_key: str,
        request: SessionForkRequest, transport: SessionForkTransportProtocol,
    ) -> ForkSourceCaptureRecord:
        """分块传输并安装精确历史；Session 可见性和附件结算仍由上层创建 owner 决定。"""
        storage = self._storage.storage
        catalog = self._storage.forks._catalog_store()
        target = MutationIntentOwner(session_id=creation.session_id, thread_id=target_thread_id)
        with storage.fork_paths.prepared_fork_target_scope(creation, thread_id=target_thread_id):
            capture = catalog.reserve_fork_source_capture(
                copy_operation_id=capture_key, creation_key=capture_key, workspace_copy_creation_key=creation.session_creation_idempotency_key,
                source_session_id=source_owner.session_id, source_thread_id=source_owner.thread_id,
                target_session_id=target.session_id, target_thread_id=target.thread_id, source_external=True,
                request={
                    "source_uri": request.source_uri, "source_view_id": point.view_id,
                    "source_view_revision": point.view_revision, "anchor_item_id": None, "mode": "full_rollout_copy",
                    "anchor_mode": "inclusive", "relationship": "detached", "checkpoint_ns": "",
                    "creation_kind": "new_session_main", "resources": [choice.model_dump(mode="json") for choice in request.resources],
                    "source_storage_domain_id": source_workspace_id, "target_storage_domain_id": creation.workspace_id,
                    "target_gateway_id": get_current_gateway_id(), "target_main_thread_id": creation.main_thread_id,
                    "creation_preimage_hash": creation.preimage_hash,
                },
            )
            if capture.state == "materialized":
                self.verify_installed_copy_history(capture)
                return capture
            if capture.state == "aborted":
                raise WorkspaceCopyConflict("已中止的来源快照不能在同一操作重新捕获")
            root = capture_directory(storage.sessions_dir, capture)
            source_snapshot = None
            if root.exists() or root.is_symlink():
                try:
                    source_snapshot, marker_hash = await run_sync_shielded(read_captured_snapshot, storage.sessions_dir, capture)
                except IncompleteForkSourceCaptureError:
                    # 仅清理本 owner 尚未完整接收的一份副本。同身份的来源快照仍然独立持久。
                    await run_sync_shielded(remove_captured_snapshot, storage.sessions_dir, capture)
            if source_snapshot is None:
                if capture.state != "preparing":
                    raise WorkspaceCopyConflict("已冻结的导入快照丢失，不能重新读取变化后的来源")
                source_snapshot, marker_hash = await import_captured_artifact(transport, request, storage.sessions_dir, capture)
            with closing(sqlite3.connect(
                sqlite_file_uri(source_snapshot.captured_root / "rollout/index.sqlite") + "?mode=ro&immutable=1", uri=True,
            )) as frozen:
                position = frozen.execute(
                    "SELECT rollout_id, history_view_revision, last_item_sequence FROM database_meta WHERE singleton_id = 1",
                ).fetchone()
            if position != (point.rollout_id, point.view_revision, point.committed_sequence):
                raise WorkspaceCopyConflict("来源 rollout 与本批已冻结的历史位置不一致")
            if any(snapshot.availability != "available" for snapshot in source_snapshot.attachments):
                raise WorkspaceCopyConflict("来源历史引用的附件无法完整复制")
            if source_snapshot.attachments:
                if self.source.attachment_store is None:
                    raise RuntimeError("会话导入缺少目标 AttachmentBlobStore")
                await self.source.attachment_store.accept_fork_import(
                    replace(capture, snapshot_sha256=source_snapshot.snapshot_sha256, marker_sha256=marker_hash),
                    source_snapshot.attachments,
                )
            capture = catalog.mark_fork_source_captured(
                capture, snapshot_sha256=source_snapshot.snapshot_sha256, marker_sha256=marker_hash,
                source_point=source_snapshot.source_point,
            )
            await self._install_captured_history(
                capture, source_snapshot, source_owner=source_owner, target_owner=target, source_uri=request.source_uri,
                mode="full_rollout_copy", relationship="detached", anchor_mode="inclusive", checkpoint_ns="",
                source_preflight=RolloutForkResult(point.checkpoint_id, point.view_id, point.view_revision),
                creation_record=creation,
            )
            catalog.finish_fork_source_capture(capture_key, state="materialized")
            await run_sync_shielded(remove_captured_snapshot, storage.sessions_dir, capture)
            return catalog.get_fork_source_capture(copy_operation_id=capture_key)

    def verify_installed_copy_history(
        self, capture: ForkSourceCaptureRecord, *, prepared_session: SessionCreationRecord | None = None,
    ) -> None:
        storage = self._storage.storage
        scope = storage.fork_paths.prepared_fork_target_scope(
            prepared_session, thread_id=capture.target_thread_id,
        ) if prepared_session is not None else nullcontext()
        with scope, storage._connect(capture.target_thread_id, "", session_id=capture.target_session_id, read_only=True) as connection:
            proof = connection.execute(
                "SELECT status, source_snapshot_sha256 FROM fork_materializations "
                "WHERE materialization_id=? AND target_session_id=? AND target_thread_id=? AND checkpoint_ns=''",
                (capture.materialization_id, capture.target_session_id, capture.target_thread_id),
            ).fetchone()
        if proof != ("committed", capture.snapshot_sha256):
            raise RuntimeError("目标 Thread 缺少本次导入的完整历史回执")

    async def export_source_capture(self, expected: ForkSourceCaptureRecord) -> ForkSourceCaptureRecord:
        """来源 owner 按目标冻结 identity 导出既有 artifact，重试不回读 live source。"""
        catalog = self._storage.forks._catalog_store()
        request = json.loads(expected.request_json)
        existing = catalog.get_fork_source_capture(copy_operation_id=expected.copy_operation_id)
        if existing is None and request["source_storage_domain_id"] != catalog.get_node(expected.source_session_id).workspace_id:
            raise ValueError("fork_owner_overlap: 冻结 source export 资源域与实际 owner 不一致")
        if request["source_storage_domain_id"] == request["target_storage_domain_id"]:
            raise ValueError("fork_owner_overlap: 同一稳定资源域只允许原 creation owner 本地捕获")
        if existing is not None and catalog.get_fork_export_release(expected.copy_operation_id)[0] is not None:
            raise ValueError("fork_owner_overlap: source export 命中独立 target capture，拒绝重叠状态")
        if existing is not None and self._capture_target_creation(existing) is not None:
            raise ValueError("fork_owner_overlap: 本地 creation 的 capture 不允许独立 export")
        capture = catalog.reserve_fork_source_capture(
            copy_operation_id=expected.copy_operation_id, creation_key=expected.creation_key,
            source_session_id=expected.source_session_id, source_thread_id=expected.source_thread_id,
            target_session_id=expected.target_session_id, target_thread_id=expected.target_thread_id,
            request=request, fork_id=expected.fork_id, materialization_id=expected.materialization_id,
            snapshot_id=expected.snapshot_id, target_external=True,
        )
        if capture.state not in {"preparing", "source_captured"}:
            raise RuntimeError("fork source export 已终结，拒绝重新捕获")
        root = capture_directory(self._storage.storage.sessions_dir, capture)
        if not root.exists():
            if capture.state != "preparing":
                raise RuntimeError("fork export captured artifact 丢失，禁止回源补齐")
            root.mkdir(parents=True, exist_ok=False, mode=0o700)
            try:
                snapshot, marker_hash = await self.source._capture_fork_source_snapshot(
                    source_session_id=capture.source_session_id,
                    source_owner=MutationIntentOwner(session_id=capture.source_session_id, thread_id=capture.source_thread_id),
                    mode=request["mode"], checkpoint_ns=request["checkpoint_ns"], snapshot_root=root, capture_record=capture,
                    same_storage_owner=False, allow_tool_item_fork=True,
                    source_gateway_id=get_current_gateway_id(),
                )
            except Exception:
                catalog.finish_fork_source_capture(capture.copy_operation_id, state="aborted", reason="source export capture failed")
                if self.source.attachment_store is not None:
                    await self.source.attachment_store.release_fork_export(capture)
                await run_sync_shielded(remove_captured_snapshot, self._storage.storage.sessions_dir, capture)
                raise
        else:
            snapshot, marker_hash = await run_sync_shielded(
                read_captured_snapshot, self._storage.storage.sessions_dir, capture,
            )
        return catalog.mark_fork_source_captured(
            capture, snapshot_sha256=snapshot.snapshot_sha256, marker_sha256=marker_hash,
            source_point=snapshot.source_point,
        )

    async def release_source_export(self, capture: ForkSourceCaptureRecord, *, committed: bool) -> ForkSourceCaptureRecord:
        """只释放本导出的 artifact/附件 claim；目标生命周期由目标 journal 决定。"""
        catalog = self._storage.forks._catalog_store()
        self.require_source_export(capture)
        if committed and capture.state not in {"source_captured", "materialized"}:
            raise RuntimeError("fork source export 未完整 captured，不能接受 committed 回执")
        catalog.finish_fork_source_capture(capture.copy_operation_id, state="materialized" if committed else "aborted")
        if self.source.attachment_store is not None:
            await self.source.attachment_store.release_fork_export(capture)
        await run_sync_shielded(remove_captured_snapshot, self._storage.storage.sessions_dir, capture)
        return catalog.get_fork_source_capture(copy_operation_id=capture.copy_operation_id)

    def read_child_fork_completion(self, target_session_id: str, record: ThreadCreationRecord) -> ThreadForkCompletion:
        """精确 target journal 是 child 发布/失败清理的正文归属证明。"""
        if record.shared_fork_source is not None:
            proof = record.fork_completion
            if (proof is None or proof.shared_prefix is None
                    or (proof.target_session_id, proof.target_thread_id) != (target_session_id, record.child_thread_id)):
                raise RuntimeError("共享 Fork 缺少精确归属的原冻结回执")
            return proof
        return self._read_child_fork_proof(target_session_id, record, completed=True)

    def _read_child_fork_proof(
        self, target_session_id: str, record: ThreadCreationRecord, *, completed: bool,
    ) -> ThreadForkCompletion:
        capture = self._storage.forks._catalog_store().get_fork_source_capture(
            creation_key=record.thread_creation_idempotency_key,
        )
        if capture is None or capture.snapshot_sha256 is None or (completed and capture.state != "materialized"):
            raise RuntimeError("fork child 缺少本 operation 的 materialized capture")
        request = json.loads(capture.request_json)
        if (capture.target_session_id, capture.target_thread_id, request["creation_preimage_hash"]) != (
            target_session_id, record.child_thread_id, record.preimage_hash,
        ):
            raise RuntimeError("fork child completion 与冻结 creation owner 不一致")
        with (
            self._storage.storage.fork_paths.prepared_child_fork_target_scope(target_session_id, record),
            self._storage.storage._connect(
                record.child_thread_id, request["checkpoint_ns"], session_id=target_session_id, read_only=True,
            ) as connection,
        ):
            row = connection.execute(
                "SELECT fork_id,source_session_id,source_thread_id,target_session_id,target_thread_id,"
                "source_view_id,fork_mode,relationship,status,source_snapshot_sha256 "
                "FROM fork_materializations WHERE materialization_id=? AND checkpoint_ns=?",
                (capture.materialization_id, request["checkpoint_ns"]),
            ).fetchone()
        if row is None or row[:8] + row[9:] != (
            capture.fork_id, capture.source_session_id, capture.source_thread_id,
            target_session_id, record.child_thread_id, capture.captured_point.source_view_id,
            request["mode"], request["relationship"], capture.snapshot_sha256,
        ) or row[8] not in ({"committed"} if completed else {"prepared", "target_committed", "committed"}):
            raise RuntimeError("fork child 缺少精确 target committed journal/快照证明")
        return ThreadForkCompletion(
            fork_id=capture.fork_id, materialization_id=capture.materialization_id,
            source_snapshot_sha256=capture.snapshot_sha256,
            target_session_id=target_session_id, target_thread_id=record.child_thread_id,
        )

    async def mark_published_child_fork(self, target_session_id: str, record: ThreadCreationRecord) -> None:
        def confirm() -> None:
            proof = self.read_child_fork_completion(target_session_id, record)
            if record.fork_completion != proof:
                raise RuntimeError("fork child publication completion 已漂移")
            capture = (
                SharedForkAttachmentTarget.from_creation(target_session_id, record) if proof.shared_prefix is not None
                else self._storage.forks._catalog_store().get_fork_source_capture(creation_key=record.thread_creation_idempotency_key)
            )
            if capture is not None and self.source.attachment_store is not None:
                self.source.attachment_store.mark_copy_published(capture, publication_preimage_hash=record.preimage_hash)

        await run_sync_shielded(confirm)

    async def finalize_published_child_fork(self, target_session_id: str, record: ThreadCreationRecord) -> None:
        if record.state != "published":
            raise RuntimeError("fork child 附件只能在真实 catalog publication 后终结")
        proof = self.read_child_fork_completion(target_session_id, record)
        capture = (
            SharedForkAttachmentTarget.from_creation(target_session_id, record) if proof.shared_prefix is not None
            else self._storage.forks._catalog_store().get_fork_source_capture(creation_key=record.thread_creation_idempotency_key)
        )
        if capture is not None and self.source.attachment_store is not None:
            if isinstance(capture, SharedForkAttachmentTarget) and not self.source.attachment_store.has_prepared_fork_attachments(capture):
                return
            await self.source.attachment_store.finalize_copy_attachments(capture, publication_preimage_hash=record.preimage_hash)
            await self.source.attachment_store.recover_idle_session(capture.target_session_id, messages=self.source._checkpoint)

    async def abort_prepared_child_fork(self, target_session_id: str, record: ThreadCreationRecord) -> bool:
        if record.state != "preparing" or record.request_intent_json is None:
            raise RuntimeError("fork child 清理缺少原 preparing creation intent")
        if record.shared_fork_source is not None:
            if self.source.attachment_store is not None:
                target = SharedForkAttachmentTarget.from_creation(target_session_id, record)
                if self.source.attachment_store.has_prepared_fork_attachments(target):
                    await self.source.attachment_store.abort_copy_attachments(target, record)
            return False
        catalog = self._storage.forks._catalog_store()
        capture = catalog.get_fork_source_capture(creation_key=record.thread_creation_idempotency_key)
        if capture is None:
            return False
        request = json.loads(capture.request_json)
        if (capture.target_session_id, capture.target_thread_id, request["creation_preimage_hash"]) != (
            target_session_id, record.child_thread_id, record.preimage_hash,
        ):
            raise RuntimeError("fork child 清理与冻结 capture owner 冲突")
        self.require_target_capture(capture, creation=record)
        final = self._storage.storage._path_resolver.resolve_session_node(target_session_id) / record.final_relative_locator
        if capture.state == "aborted" and not (final.exists() or final.is_symlink()):
            # 中止已 durable 也须重试临时导入及上传 pin 收敛。
            if self.source.attachment_store is not None:
                await self.source.attachment_store.collect_fork_import_staging(capture.copy_operation_id)
                await self.source.attachment_store.recover_idle_session(target_session_id, messages=self.source._checkpoint)
            await run_sync_shielded(remove_captured_snapshot, self._storage.storage.sessions_dir, capture)
            return False
        with self._storage.storage.fork_paths.prepared_child_fork_target_scope(target_session_id, record):
            storage = self._storage.storage
            target_root = storage.root(target_session_id, request["checkpoint_ns"], thread_id=record.child_thread_id)
            if target_root.exists() or target_root.with_name(f".fork-{capture.materialization_id}.rollout").exists() or target_root.with_name(f".fork-{capture.materialization_id}.rollback").exists():
                recover_target_snapshot_publication(storage, target_session_id=target_session_id,
                                                    target_thread_id=record.child_thread_id,
                                                    checkpoint_ns=request["checkpoint_ns"], materialization_id=capture.materialization_id)
            has_rollout = target_root.exists()
            if has_rollout:
                proof = self._read_child_fork_proof(target_session_id, record, completed=False)
                frozen = record.fork_completion
                if frozen is not None and frozen != proof:
                    raise RuntimeError("fork child 中止的冻结 completion 与真实 journal 不一致")
                finalize_target_snapshot_publication(storage, target_session_id=target_session_id,
                                                     target_thread_id=record.child_thread_id,
                                                     checkpoint_ns=request["checkpoint_ns"], materialization_id=capture.materialization_id)
            await self._storage.forks.release_fork_retentions(target_session_id, target_thread_id=record.child_thread_id,
                                                            copy_operation_id=capture.copy_operation_id)
            sessions_root = self._storage.storage.sessions_dir
            async with NavigationTopologyGate(sessions_root).shared(), SessionLifecycleGate(sessions_root).exclusive(target_session_id):
                if self.source.attachment_store is not None:
                    await self.source.attachment_store.abort_copy_attachments(capture, record)
                catalog.abort_unpublished_fork_capture(capture, creation=record, reason="child publication failed")
            if self.source.attachment_store is not None:
                await self.source.attachment_store.recover_idle_session(target_session_id, messages=self.source._checkpoint)
            await run_sync_shielded(remove_captured_snapshot, self._storage.storage.sessions_dir, capture)
            return has_rollout

    async def mark_published_fork(self, record: SessionCreationRecord) -> None:
        def confirm() -> None:
            capture = self._storage.forks._catalog_store().get_fork_source_capture(creation_key=record.session_creation_idempotency_key)
            if capture is not None and self.source.attachment_store is not None:
                self.source.attachment_store.mark_copy_published(capture, publication_preimage_hash=record.preimage_hash)

        await run_sync_shielded(confirm)

    async def register_materialized_history(self, session_id: str, thread_id: str) -> None:
        """持目标 Session 发布锁，先登记已验证的物化历史，再发布目录。"""
        await run_sync_shielded(self._storage.storage.register_history_prune, session_id, thread_id)

    async def finalize_published_fork(self, record: SessionCreationRecord) -> None:
        capture = self._storage.forks._catalog_store().get_fork_source_capture(creation_key=record.session_creation_idempotency_key)
        if capture is not None and self.source.attachment_store is not None:
            await self.source.attachment_store.finalize_copy_attachments(capture, publication_preimage_hash=record.preimage_hash)
            await self.source.attachment_store.recover_idle_session(capture.target_session_id, messages=self.source._checkpoint)

    async def abort_prepared_capture(self, record: SessionCreationRecord, reason: str) -> None:
        if record.state != "preparing" or record.purpose != "context_fork":
            raise RuntimeError("fork main 清理缺少原 preparing creation intent")
        catalog = self._storage.forks._catalog_store()
        capture = catalog.get_fork_source_capture(creation_key=record.session_creation_idempotency_key)
        if capture is None:
            return
        self.require_target_capture(capture, creation=record)
        if self.source.attachment_store is not None:
            await self.source.attachment_store.abort_copy_attachments(capture, record)
        if capture.state != "aborted":
            # 未发布 target 即使已完成 rollout 物化，也允许创建 operation 失败终结。
            catalog.abort_unpublished_fork_capture(capture, creation=record, reason=reason)
        await run_sync_shielded(remove_captured_snapshot, self._storage.storage.sessions_dir, capture)
        if self.source.attachment_store is not None:
            await self.source.attachment_store.process_pending_directories()
        await self.recovery.release_prepared_fork_retentions(record)
