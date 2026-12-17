"""Provider dispatch 的封存边界、短生命周期 handle 与工具资源读取。"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast

from langchain_core.messages import BaseMessage

from app.abstractions.resource_file_content import ResourceFileContent
from app.agents.policy.tool_capability import ToolCapabilityPolicy, ToolMetadata
from app.agents.providers.wire_finalize import ChatWireProfile, ResponsesWireProfile
from app.core.execution_admission_context import require_current_execution_admission
from app.core.execution_identity import get_current_gateway_id
from app.core.failures import mark_public_failure
from app.core.resource_uri import parse_attachment_uri, parse_message_attachment_uri
from app.core.sqlite_state import utc_now_text
from app.domain.context_compaction import ModelCapacity
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.epoch.seal_binding import ContextSealPreparation
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.identity.item_projection import ItemProjectionManifest
from app.domain.itemized.identity.tool_call_identity import (
    matches_tool_call_id,
    provider_tool_call_id,
)
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.resource_activation import (
    ResourceActivationSnapshotRef,
    ResourceProvenanceRef,
)
from app.domain.itemized.serde.assembly import parse_context_selection_entry
from app.schemas.internal_v2.session_context import SessionContextResourceDTO
from app.services.infrastructure.rollout_context.assembly.plans.registry import (
    _ValidatedPredecessors,
    read_registration,
    require_plan_not_retired,
)
from app.services.infrastructure.rollout_context.assembly.plans.types import (
    ContextPlanRegistration,
)
from app.services.infrastructure.rollout_context.assembly.reader import (
    read_committed_assembly_manifest,
)
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    ToolProtocolBoundary,
    ToolProtocolBoundaryConflict,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    canonical_message_anchor,
)
from app.services.infrastructure.rollout_context.checkpoint.seal.preparation import (
    PreparedProviderContext,
    ProviderPreparationConflict,
    _require_sealed_wire,
    prepare_context_or_reuse_seal,
    prepared_context_plan_id,
    seal_prepared_context,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.agent_memory import (
    MEMORY_CONTEXT_SOURCE,
    withdrawn_memory_frame_refs,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_ancestry import (
    is_view_ancestor,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.mapping.itemized.carrier_dedup import select_item_carriers
from app.services.mapping.itemized.selection import resolve_selected_item

if TYPE_CHECKING:
    from _thread import RLock

    from app.services.infrastructure.attachment_blob_catalog.store import (
        AttachmentBlobStore,
    )
    from app.services.infrastructure.rollout_context.checkpoint.owner.context_projection import (
        ContextProjectionResult,
    )
    from app.services.infrastructure.rollout_context.checkpoint.reader import (
        RolloutContextReader,
    )
    from app.services.infrastructure.rollout_context.store import RolloutContextStore


class ContextDispatchPayload(TypedDict):
    """Saver 交付的同一封存引用与精确投影，不包含框架运行时对象。"""

    snapshot: ContextAssemblySnapshot
    dispatch_ref: SealedContextDispatchRef
    assembly_id: str
    execution_id: str
    plan: ContextRequestPlan
    messages: list[BaseMessage]
    tools: list[dict[str, object]]
    losses: tuple[str, ...]
    resource_refs: tuple[SessionContextResourceDTO, ...]
    native_projection: NotRequired[dict[str, object]]
    provider_params: dict[str, object]


class ContextDispatchOwnerMixin:
    """统一管理 dispatch 准备与发起工具调用的封存资源权限。"""

    if TYPE_CHECKING:
        # 这些端口由组合后的 Saver 提供；这里只声明 mixin 的实际依赖。
        _storage: RolloutContextStore
        _lock: RLock
        _attachment_store: AttachmentBlobStore | None
        _context_reader: RolloutContextReader
        _pending_sealed_dispatches: dict[tuple[str, str, str, str], list[dict[str, object]]]

        @staticmethod
        def context_owner_namespace(checkpoint_ns: str) -> str: ...

        def _project_committed_context_plan(
            self, session_id: str, thread_id: str,
            expected: ContextRequestPlan | SealedContextDispatchRef, *,
            checkpoint_ns: str, include_runtime_notices: bool = False,
            include_summaries: bool = False,
            request_only_content: Mapping[str, object] | None = None,
            target_format: str | None = None,
            collect_capability_losses: bool = False,
            include_request_only: bool = True, include_native: bool = False,
            wire_profile: ChatWireProfile | ResponsesWireProfile | None = None,
        ) -> ContextProjectionResult: ...

    def require_current_memory_dispatch(self, snapshot: ContextAssemblySnapshot) -> None:
        """已封存正文仍是历史事实，实际派发按当前接收者资格校验。"""
        if not any(source.source_kind == MEMORY_CONTEXT_SOURCE.source_kind for source in snapshot.contributions):
            return
        reader = self.read_memory_view
        if reader is None or snapshot.seal_binding is None or withdrawn_memory_frame_refs(
            snapshot.seal_binding.prefix.state.frames, reader(),
        ):
            raise mark_public_failure(RuntimeError(
                "memory-source-withdrawn: 封存请求含当前不可发送的记忆，无法复用该请求",
            ))

    def issue_context_dispatch_ref(
        self, snapshot: ContextAssemblySnapshot, *, checkpoint_ns: str = "",
        attempt_key: str, callback_model_call_id: str,
    ) -> SealedContextDispatchRef:
        """用本次提交 receipt 签发引用；新 seal 不再冷读 assembly/selection。"""
        return SealedContextDispatchRef.from_snapshot(
            snapshot, checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            attempt_key=attempt_key, callback_model_call_id=callback_model_call_id,
        )

    def read_context_for_dispatch(
        self, reference: SealedContextDispatchRef, *,
        wire_profile: ChatWireProfile | ResponsesWireProfile, wire_params: Mapping[str, object],
    ) -> ContextDispatchPayload:
        """冷恢复只读精确 assembly；不访问 CSM、实时 ToolSet 或最新 view。"""
        if not isinstance(reference, SealedContextDispatchRef):
            raise TypeError("sealed-assembly binding violation: 缺少 typed dispatch reference")
        namespace = self.context_owner_namespace(reference.checkpoint_ns)
        if namespace != reference.checkpoint_ns:
            raise ValueError("sealed-assembly binding violation: namespace 不一致")
        with self._lock, self._storage.storage.catalog_body_validation_scope():
            projection = self._project_committed_context_plan(
                reference.session_id, reference.thread_id, reference,
                checkpoint_ns=namespace, target_format=reference.target_format,
                include_runtime_notices=True, include_summaries=True,
                collect_capability_losses=True,
                include_native=reference.target_format == "responses",
                wire_profile=wire_profile,
            )
            snapshot = projection.assembly
            _require_sealed_wire(snapshot, projection, wire_profile=wire_profile, wire_params=wire_params)
        result: ContextDispatchPayload = {"snapshot": snapshot, "dispatch_ref": reference,
                  "assembly_id": snapshot.assembly_id, "plan": projection.plan,
                  "execution_id": snapshot.execution_id,
                  "messages": projection.messages, "tools": projection.tools,
                  "losses": projection.losses, "resource_refs": projection.resource_refs,
                  "provider_params": {**wire_params, **({"tools": projection.tools} if projection.tools else {})}}
        if projection.native is not None:
            result["native_projection"] = projection.native
        return result

    def _read_tool_call_context_manifest(
        self, session_id: str, *, thread_id: str, tool_call_id: str,
        model_call_id: str | None = None, checkpoint_ns: str = "",
    ) -> dict[str, object]:
        """沿 canonical emitting assistant 定位工具冻结身份和选择，直接读取封存清单。"""
        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        with self._storage.storage._connect(
            thread_id, checkpoint_ns, session_id=session_id, read_only=True,
        ) as connection:
            self._storage.storage._require_current_rollout_format(connection)
            # 分别使用调用 ID / model-call 索引定位候选；用 OR 合并会遍历全部 assistant 历史。
            # 这里只缩小候选集合，下方仍逐条核对 canonical typed provenance 与 scope。
            call_rows = connection.execute(
                "SELECT t.tool_call_id, i.projection_manifest_json "
                "FROM tool_calls t JOIN messages m "
                "ON m.message_sequence = t.assistant_message_sequence "
                "JOIN item_catalog i " + (
                    "INDEXED BY item_catalog_model_tool_index " if model_call_id is not None else ""
                ) + "ON i.jsonl_offset = m.jsonl_offset "
                "AND i.jsonl_length = m.jsonl_length "
                "WHERE m.role = 'assistant' AND " + (
                    "t.tool_call_id = ?" if model_call_id is None else
                    "json_extract(i.projection_manifest_json, '$.projection_identity.model_call_id') = ?"
                ),
                (tool_call_id if model_call_id is None else model_call_id,),
            ).fetchall()
            model_call_ids: set[str] = set()
            for stored_call_id, raw_manifest in call_rows:
                identity = ItemProjectionManifest.from_dict(json.loads(raw_manifest)).projection_identity
                if identity is None or identity.model_call_id is None:
                    if stored_call_id == tool_call_id:
                        raise RuntimeError(f"tool_call 缺少 typed model_call provenance: {tool_call_id}")
                    continue
                raw_call_id = provider_tool_call_id(identity, tool_call_id)
                if not raw_call_id or (model_call_id is None and raw_call_id == tool_call_id):
                    raise RuntimeError(
                        "tool_call 无 model-call scope 时必须提供与 canonical typed owner "
                        f"一致的非空 persisted scoped ID: {tool_call_id}"
                    )
                if matches_tool_call_id(identity, stored_call_id, tool_call_id):
                    model_call_ids.add(identity.model_call_id)
            if len(model_call_ids) != 1:
                raise RuntimeError(f"tool_call canonical assistant/model_call identity 缺失或歧义: {tool_call_id}")
            resolved_model_call_id = model_call_ids.pop()
            row = connection.execute(
                "SELECT assembly_id, session_id, thread_id FROM model_calls WHERE model_call_id = ?",
                (resolved_model_call_id,),
            ).fetchone()
            if row is None or not row[0]:
                raise RuntimeError(f"tool_call 原 model-call 缺少 sealed assembly: {tool_call_id}")
            require_historical_scope(connection, row[1], row[2], current_owner=(session_id, thread_id))
            manifest = read_committed_assembly_manifest(connection, session_id, thread_id, assembly_id=row[0])
            if manifest["model_call_id"] != resolved_model_call_id:
                raise RuntimeError("tool_call 原 assembly model-call identity 不一致")
            return manifest

    def find_sealed_context_for_provider_creation(
        self, session_id: str, thread_id: str, *,
        plan_creation_idempotency_key: str, checkpoint_ns: str = "",
        plan_id: str | None = None,
    ) -> ContextPlanRegistration | None:
        """按唯一 plan key 完整冷恢复；将核验结果交给本次派发继续消费。"""

        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        plan_id = plan_id if plan_id is not None else prepared_context_plan_id(plan_creation_idempotency_key)
        with self._lock, self._storage.storage.open_read_snapshot(
            session_id, thread_id, checkpoint_ns,
        ) as read_snapshot:
            connection = read_snapshot.connection
            row = connection.execute(
                "SELECT plan_state FROM context_plans WHERE session_id=? AND thread_id=? AND plan_id=?",
                (session_id, thread_id, plan_id),
            ).fetchone()
            if row is None:
                require_plan_not_retired(connection, session_id, thread_id, plan_id)
                return None
            registered = read_registration(
                connection, session_id, thread_id, plan_id,
            )
            if registered.plan_state != "sealed":
                return None
            if registered.assembly_id is None:
                raise ValueError("source-mismatch: sealed provider registration 缺少 assembly_id")
            snapshot, _ = self._storage.assemblies._read_context_assembly_connection(
                connection, session_id, thread_id, assembly_id=registered.assembly_id,
                checkpoint_ns=checkpoint_ns, registration=registered,
            )
        if (snapshot.session_id, snapshot.thread_id, snapshot.plan_id) != (
            session_id, thread_id, plan_id,
        ):
            raise ValueError("source-mismatch: sealed provider creation owner 不一致")
        return registered

    def prepare_context_for_provider(
        self,
        session_id: str,
        thread_id: str,
        *,
        turn_id: str | None,
        execution_id: str,
        plan_creation_idempotency_key: str,
        seal_idempotency_key: str,
        request_messages: Sequence[BaseMessage] = (),
        context_source_manager: ContextSourceManager | None = None,
        tool_set_supplier: Callable[[], ToolSetSnapshot] | None = None,
        extension_policy_resolver: Callable[[Sequence[ToolMetadata]], Mapping[str, ToolCapabilityPolicy]] | None = None,
        provider_version: str,
        wire_profile: ChatWireProfile | ResponsesWireProfile,
        wire_params: Mapping[str, object],
        target_format: str,
        checkpoint_ns: str = "",
        model_call_id: str,
        callback_model_call_id: str | None = None,
        activation_snapshot: ResourceActivationSnapshotRef,
        authorize_frozen_sources: Callable[[tuple[ResourceProvenanceRef, ...]], frozenset[str]] | None = None,
        frozen_plan: ContextRequestPlan | None = None,
        context_preparation: ContextSealPreparation | None = None,
        request_only_content: Mapping[str, object] | None = None,
        sealed_context: ContextPlanRegistration | None = None,
        allow_provider_reprojection: bool = False,
        source_message_grouping: Literal["aggregate", "separate"] = "aggregate",
        model_capacity: ModelCapacity | None = None,
    ) -> ContextDispatchPayload:
        """最终过滤后显式注册；稳定请求 key 必须由 execution owner 提供。

        ``wire_params`` 是 execution 从实际模型绑定提取的纯数据有效参数
        （wire_finalize 提取器输出），Saver 只透传，不持有模型实例。
        """
        # 同步 prepare 的 storage/detail 共用已验证 locator，退出后下一请求重新检查。
        with (
            self._storage.storage._path_resolver.thread_resolution_scope(),
            self._storage.storage.catalog_body_validation_scope(),
        ):
            context = self.freeze_context_for_provider(
                session_id,
                thread_id,
                turn_id=turn_id,
                execution_id=execution_id,
                plan_creation_idempotency_key=plan_creation_idempotency_key,
                seal_idempotency_key=seal_idempotency_key,
                request_messages=request_messages,
                context_source_manager=context_source_manager,
                tool_set_supplier=tool_set_supplier,
                extension_policy_resolver=extension_policy_resolver,
                provider_version=provider_version,
                wire_profile=wire_profile,
                wire_params=wire_params,
                target_format=target_format,
                model_call_id=model_call_id, activation_snapshot=activation_snapshot,
                authorize_frozen_sources=authorize_frozen_sources,
                checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
                frozen_plan=frozen_plan, context_preparation=context_preparation,
                request_only_content=request_only_content,
                sealed_context=sealed_context,
                allow_provider_reprojection=allow_provider_reprojection,
                source_message_grouping=source_message_grouping,
                model_capacity=model_capacity,
            )
            return self.seal_context_for_provider(
                context, callback_model_call_id=callback_model_call_id,
                checkpoint_ns=checkpoint_ns,
            )

    def freeze_context_for_provider(
        self, session_id: str, thread_id: str, **options,
    ) -> PreparedProviderContext | dict[str, object]:
        """冻结现有组装链；返回前不创建 draft、seal 或消费 pending 来源。"""
        options["checkpoint_ns"] = self.context_owner_namespace(options.get("checkpoint_ns", ""))
        with (
            self._storage.storage._path_resolver.thread_resolution_scope(),
            self._storage.storage.catalog_body_validation_scope(),
        ):
            for attempt in range(2):
                try:
                    return prepare_context_or_reuse_seal(self, session_id, thread_id, **options)
                except ProviderPreparationConflict:
                    if attempt:
                        raise
        raise RuntimeError("provider-preparation-unavailable: 未生成冻结请求")

    def seal_context_for_provider(
        self, prepared_context: PreparedProviderContext | dict[str, object], *,
        callback_model_call_id: str | None = None, checkpoint_ns: str = "",
        expected_draft_revision: int | None = None,
    ) -> ContextDispatchPayload:
        """封存同一次冻结值并登记唯一 dispatch；重试沿原 sealed receipt。"""
        # freeze 与 seal 拆开后，仍沿原同步操作复用 locator 和正文校验。
        # 只保留本次同步调用的实际字节回执，不跨异步等待或复用旧事务。
        with (
            self._storage.storage._path_resolver.thread_resolution_scope(),
            self._storage.storage.catalog_body_validation_scope(),
        ):
            sealed_payload = (
                seal_prepared_context(self, prepared_context, expected_draft_revision=expected_draft_revision)
                if isinstance(prepared_context, PreparedProviderContext)
                else prepared_context
            )
            snapshot = sealed_payload["snapshot"]
            if not isinstance(snapshot, ContextAssemblySnapshot):
                raise TypeError("sealed-assembly binding violation: Saver prepare 缺少 snapshot")
            snapshot_namespace = self.context_owner_namespace(checkpoint_ns)
            reference = self.issue_context_dispatch_ref(
                snapshot, checkpoint_ns=snapshot_namespace,
                attempt_key=snapshot.plan_id,
                callback_model_call_id=callback_model_call_id if callback_model_call_id is not None else snapshot.model_call_id,
            )
            sealed_payload["dispatch_ref"] = reference
            with self._lock:
                key = (snapshot.session_id, snapshot.thread_id, snapshot_namespace, snapshot.execution_id)
                queue = self._pending_sealed_dispatches.setdefault(key, [])
                existing = [item for item in queue if isinstance(stored := item.get("dispatch_ref"), SealedContextDispatchRef)
                            and stored.callback_model_call_id == reference.callback_model_call_id]
                if existing and existing[0]["dispatch_ref"] != reference:
                    raise ValueError("sealed-assembly binding violation: 同 callback 绑定了不同请求")
                if not existing:
                    queue.append(sealed_payload)
            return cast(ContextDispatchPayload, sealed_payload)


    def consume_pending_sealed_dispatch(
        self,
        session_id: str,
        thread_id: str,
        *,
        execution_id: str,
        model_call_id: str,
        checkpoint_ns: str = "",
    ) -> ContextDispatchPayload | None:
        """把下一个已 sealed pre-dispatch plan 绑定到 model-call event。"""
        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        with self._lock:
            key = (session_id, thread_id, checkpoint_ns, execution_id)
            pending = self._pending_sealed_dispatches.get(key)
            if not pending:
                return None
            matches = [index for index, item in enumerate(pending)
                       if isinstance(reference := item.get("dispatch_ref"), SealedContextDispatchRef)
                       and reference.callback_model_call_id == model_call_id]
            if len(matches) != 1:
                raise RuntimeError("sealed-assembly binding violation: callback 没有唯一 prepared reference")
            result = pending.pop(matches[0])
            if not pending:
                del self._pending_sealed_dispatches[key]
            return cast(ContextDispatchPayload, dict(result))

    def interrupt_unsent_context(self, snapshot: ContextAssemblySnapshot, *, checkpoint_ns: str = "") -> None:
        self._storage.assemblies.interrupt_unsent_context(snapshot, checkpoint_ns=checkpoint_ns)
        self.discard_pending_sealed_dispatch(
            snapshot.session_id, snapshot.thread_id, execution_id=snapshot.execution_id,
            assembly_id=snapshot.assembly_id, checkpoint_ns=checkpoint_ns,
        )

    def discard_pending_sealed_dispatch(
        self,
        session_id: str,
        thread_id: str,
        *,
        execution_id: str,
        assembly_id: str,
        checkpoint_ns: str = "",
    ) -> None:
        """清除尚未被 model-start event 消费的短生命周期 pending handle。"""
        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        with self._lock:
            key = (session_id, thread_id, checkpoint_ns, execution_id)
            pending = self._pending_sealed_dispatches.get(key)
            if not pending:
                return
            pending[:] = [
                item for item in pending if item.get("assembly_id") != assembly_id
            ]
            if not pending:
                del self._pending_sealed_dispatches[key]


    def ensure_request_items(
        self, session_id: str, thread_id: str, *, turn_id: str | None,
        execution_id: str, messages: Sequence[object], checkpoint_ns: str = "",
    ) -> tuple[str, ...]:
        """模型请求先映射完整 canonical group，再交唯一 storage owner 原子提交。"""
        codec = self._storage.storage._codec()
        eligible = []
        for index, message in enumerate(messages):
            role = codec.message_role(message)
            if role == "tool" or codec.tool_call_ids(message):
                eligible.append((index, message, codec.message_id(message, index), role))
        with self._storage.storage._lock(thread_id, checkpoint_ns, session_id=session_id):
            with self._storage.storage._connect(
                thread_id, checkpoint_ns, session_id=session_id, read_only=True,
            ) as connection:
                existing_groups = self._storage.storage.read_request_groups(
                    session_id, thread_id, turn_id=turn_id, execution_id=execution_id,
                    message_locators=tuple(
                        (message_id, canonical_message_anchor(message))
                        for _index, message, message_id, _role in eligible
                    ), checkpoint_ns=checkpoint_ns,
                    writer_connection=connection,
                )
            pending = []
            resolve_model_call = codec.tool_message_model_call_resolver(messages)
            for (index, message, message_id, role), stored in zip(eligible, existing_groups, strict=True):
                model_call_id = (
                    resolve_model_call(index) if role == "tool"
                    else codec.model_call_id(message) if role == "assistant" else None
                )
                group = tuple(codec.items_for_message(
                    message, item_sequence=stored.items[0].item_sequence if stored.items else 1, message_id=message_id,
                    turn_id=stored.turn_id, execution_id=stored.execution_id,
                    timestamp=utc_now_text(), model_call_id=model_call_id,
                    canonical_items=stored.items,
                ))
                if stored.items:
                    if (
                        len(group) != len(stored.items)
                        or codec.project_message(group) != codec.project_message(stored.items)
                        or any(
                            item.item_id != saved.item_id or item.semantic_kind != saved.semantic_kind
                            or item.content_hash != saved.content_hash or item.turn_id != saved.turn_id
                            or item.turn_scope != saved.turn_scope
                            for item, saved in zip(group, stored.items, strict=True)
                        )
                    ):
                        raise RuntimeError(f"request 与既有 canonical message group 不一致: {message_id}")
                else:
                    pending.append(group)
            return self._storage.executions.append_request_groups(
                session_id, thread_id, groups=pending, execution_id=execution_id, checkpoint_ns=checkpoint_ns,
            )

    def prepare_model_call_boundary(
        self, session_id: str, thread_id: str, *, turn_id: str | None,
        execution_id: str, messages: Sequence[object], checkpoint_ns: str = "",
        validated_predecessors: _ValidatedPredecessors,
        load_predecessor: bool = True,
    ) -> tuple[ToolProtocolBoundaryConflict | None, ContextAssemblySnapshot | None]:
        """先提交 canonical group 并检查闭合；预期冲突不撤销已提交事实。"""
        admission = require_current_execution_admission(langgraph_thread_id=thread_id)
        if (admission.session_id, admission.thread_id, admission.execution_id, admission.turn_id) != (
            session_id, thread_id, execution_id, turn_id,
        ):
            raise RuntimeError("model-call boundary 与当前 execution admission 不一致")
        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        # 独立准入只解析同一正文一次；Provider prepare 内借用外层作用域，
        # 避免重置已验证正文。作用域结束即释放，后续读取仍核实际字节与索引。
        with (
            self._lock,
            self._storage.storage._path_resolver.thread_resolution_scope(),
            self._storage.storage.catalog_body_validation_scope(),
        ):
            if turn_id is not None:
                self._storage.checkpoints.ensure_active_view_contains_turn_root(
                    session_id, thread_id, turn_id=turn_id, checkpoint_ns=checkpoint_ns,
                )
            self.ensure_request_items(
                session_id, thread_id, turn_id=turn_id, execution_id=execution_id,
                messages=messages, checkpoint_ns=checkpoint_ns,
            )
            with self._context_reader.open_snapshot(session_id, thread_id, checkpoint_ns) as snapshot:
                assemblies = self._storage.assemblies
                assembly_id = assemblies._latest_context_assembly_id_connection(
                    snapshot.connection, session_id, thread_id, checkpoint_ns=checkpoint_ns,
                )
                closed = assembly_id is not None and self._provider_preflight_closed(snapshot, admission, assembly_id)
                if closed and not load_predecessor:
                    return None, None
                predecessor = None if assembly_id is None else assemblies._read_context_assembly_connection(
                    snapshot.connection, session_id, thread_id, assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
                    validated_predecessors=validated_predecessors,
                )[0]
                if closed:
                    return None, predecessor
                items = self._storage.checkpoints.committed_context_items(
                    snapshot, predecessor=predecessor,
                )
                try:
                    self._storage.checkpoints.validate_selected_tool_boundary(snapshot, items=items)
                except ToolProtocolBoundaryConflict as conflict:
                    return conflict, predecessor
        return None, predecessor

    def _provider_preflight_selection(
        self, snapshot: RolloutReadSnapshot, admission: ExecutionAdmission, assembly_id: str,
    ) -> tuple[str, ...] | None:
        """只有能证明旧选集仍按原样继承时，才返回当前新增成员。"""
        if admission.turn_id is None:
            return None
        connection = snapshot.connection
        storage = self._storage.storage
        checkpoints = self._storage.checkpoints
        frozen = self._storage.assemblies.provider_preflight_record(
            snapshot, assembly_id=assembly_id,
        )
        if frozen is None or (frozen.turn_id == admission.turn_id and frozen.execution_id != admission.execution_id):
            return None
        branch_id = snapshot.manifest.active_branch_id
        if not self._storage.executions.has_dispatched_assembly(
            connection, assembly_id=assembly_id, session_id=snapshot.session_id,
            thread_id=snapshot.thread_id, execution_id=frozen.execution_id,
            view_id=frozen.view_id, branch_id=branch_id,
        ) or checkpoints._pending_context_epoch_row(connection, snapshot.checkpoint_ns) is not None:
            return None
        view_id = checkpoints.active_view_id(snapshot)
        if view_id is None or not is_view_ancestor(connection, frozen.view_id, view_id):
            return None
        if self._storage.executions.has_execution_steer(
            connection, admission.execution_id, frozen.execution_id,
        ):
            return None
        if storage.provider_preflight_prefix_changed(
            connection, assembly_id=assembly_id, thread_id=snapshot.thread_id, branch_id=branch_id, tail=frozen.tail,
        ):
            return None
        item_ids, excluded = checkpoints.execution_context_selection(
            connection, session_id=snapshot.session_id, thread_id=snapshot.thread_id,
            checkpoint_ns=snapshot.checkpoint_ns, view_id=view_id,
            predecessor=None, sealed_prefix=frozen,
        )
        return None if excluded else item_ids

    def _provider_preflight_closed(
        self, snapshot: RolloutReadSnapshot, admission: ExecutionAdmission, assembly_id: str,
    ) -> bool:
        item_ids = self._provider_preflight_selection(snapshot, admission, assembly_id)
        if item_ids is None:
            return False
        if not item_ids:
            return True
        storage = self._storage.storage
        by_id = {item.item_id: item for item in storage.read_items(
            snapshot.session_id, snapshot.thread_id, checkpoint_ns=snapshot.checkpoint_ns,
            item_ids=item_ids, snapshot=snapshot,
        )}
        items = tuple(by_id[item_id] for item_id in item_ids)
        if any(relation.relation == "replaces" and relation.target_kind == "canonical_item"
               for item in items for relation in item.provenance_relations):
            return False
        ids = tuple(item.item_id for item in select_item_carriers(items))
        sequences = storage.appended_tool_message_sequences(
            snapshot.connection, assembly_id=assembly_id, thread_id=snapshot.thread_id, item_ids=ids,
            require_new_tool_groups=True,
        )
        return sequences is not None and ToolProtocolBoundary(snapshot.connection, sequences).is_safe(len(sequences))

    def read_tool_call_attachment(
        self, session_id: str, *, thread_id: str, tool_call_id: str,
        model_call_id: str, file_id: str, checkpoint_ns: str = "",
    ) -> ResourceFileContent:
        """附件 capability 只来自 emitting model-call 的已封存 selection。"""
        if self._attachment_store is None:
            raise RuntimeError("附件工具未装配唯一 AttachmentBlobStore")
        target = parse_attachment_uri(file_id, local_gateway_id=get_current_gateway_id(), require_file=True).display_uri
        manifest = self._read_tool_call_context_manifest(
            session_id, thread_id=thread_id, tool_call_id=tool_call_id,
            model_call_id=model_call_id, checkpoint_ns=checkpoint_ns,
        )
        entries = tuple(
            parse_context_selection_entry(entry) for entry in manifest["selection"]
            if entry["included"] and entry["ref"]["ref_type"] == "canonical_item"
        )
        items = self._storage.storage.read_ref_items(
            session_id, thread_id, checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            refs=tuple(entry.ref for entry in entries),
        )
        for entry in entries:
            item = resolve_selected_item(entry, items)
            payload = self._storage.attachment_projection.project_attachment_payload(session_id, thread_id, item.payload)
            if not isinstance(payload, Mapping):
                continue
            attachments = payload.get("attachments", ())
            if any(isinstance(ref, Mapping) and isinstance(ref.get("file_id"), str)
                   and parse_message_attachment_uri(ref["file_id"], local_gateway_id=get_current_gateway_id()).display_uri == target
                   for ref in attachments):
                return self._attachment_store.read(session_id, file_id, owner_thread_id=thread_id)
        error = PermissionError("附件未属于当前工具原始 assembly 的 item/view membership")
        raise mark_public_failure(error, str(error))


__all__ = ["ContextDispatchOwnerMixin", "ContextDispatchPayload"]
