"""Provider dispatch 的封存边界、短生命周期 handle 与工具资源读取。"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast

from langchain_core.messages import BaseMessage

from app.abstractions.resource_file_content import ResourceFileContent
from app.agents.providers.wire_finalize import ChatWireProfile, ResponsesWireProfile
from app.agents.sealed_assembly_dispatch import ProviderDelivery, ProviderSourceChanged
from app.core.execution_admission_context import require_current_execution_admission
from app.core.execution_identity import get_current_gateway_id
from app.core.failures import mark_public_failure
from app.core.resource_uri import parse_attachment_uri, parse_message_attachment_uri
from app.core.sqlite_state import utc_now_text
from app.domain.context_compaction import ModelCapacity
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.dispatch_ref import DispatchWire, SealedContextDispatchRef
from app.domain.itemized.epoch.seal_binding import ContextSealPreparation
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.identity.refs import ref_identity
from app.domain.itemized.identity.tool_call_identity import (
    scoped_tool_call_id,
    split_scoped_tool_call_id,
)
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.records import CanonicalItemRecord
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
from app.services.infrastructure.rollout_context.checkpoint.durable.queries import (
    order_ambient_notices,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_projection import (
    native_with_evidence,
)
from app.services.infrastructure.rollout_context.checkpoint.seal.preparation import (
    PreparedProviderContext,
    ProviderPreparationConflict,
    _require_sealed_wire,
    prepare_context_or_reuse_seal,
    prepared_context_plan_id,
    seal_prepared_context,
)
from app.services.infrastructure.rollout_context.execution.item_commits import (
    declared_tool_name,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.agent_memory import (
    MEMORY_CONTEXT_SOURCE,
    memory_is_current,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.agents_md_context import (
    active_instruction_source,
    sealed_instruction_sources,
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
    from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
        ActiveSelection,
    )
    from app.services.infrastructure.rollout_context.checkpoint.owner.context_projection import (
        ContextProjectionResult,
    )
    from app.services.infrastructure.rollout_context.checkpoint.reader import (
        RolloutContextReader,
    )
    from app.services.infrastructure.rollout_context.store import RolloutContextStore


class ContextDispatchHandle(TypedDict):
    """模型启动回调只需要尝试身份，不持有消息、工具正文或协议投影。"""

    dispatch_ref: SealedContextDispatchRef
    delivery: NotRequired[ProviderDelivery]
    assembly_id: str
    execution_id: str


class ContextDispatchPayload(ContextDispatchHandle):
    """仅在本次派发期间交付冻结材料。"""

    snapshot: ContextAssemblySnapshot
    plan: ContextRequestPlan
    messages: list[BaseMessage]
    tools: list[dict[str, object]]
    losses: tuple[str, ...]
    resource_refs: tuple[SessionContextResourceDTO, ...]
    native_projection: NotRequired[dict[str, object]]
    provider_params: dict[str, object]
    wire_request: Mapping[str, object]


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

    def has_confirmed_dispatch(self, snapshot: ContextAssemblySnapshot, read_snapshot: RolloutReadSnapshot) -> bool:
        current = (read_snapshot.session_id, read_snapshot.thread_id)
        if (snapshot.session_id, snapshot.thread_id) != current:
            # 只认目标库已复制的历史身份和接收回执，绝不借用当前执行的内存水位。
            require_historical_scope(
                read_snapshot.connection, snapshot.session_id, snapshot.thread_id, current_owner=current,
            )
        else:
            queue = self.active_writes()
            if queue is not None and queue.selection.confirmed_assembly_id == snapshot.assembly_id:
                return True
        return self._storage.executions.has_confirmed_dispatch(
            read_snapshot.connection, assembly_id=snapshot.assembly_id,
            session_id=snapshot.session_id, thread_id=snapshot.thread_id,
        )

    def require_current_source_dispatch(self, snapshot: ContextAssemblySnapshot) -> None:
        """已封存正文仍是历史事实，实际派发按当前接收者资格校验。"""
        if instructions := sealed_instruction_sources(snapshot):
            current = self.read_user_instructions() if self.read_user_instructions else None
            selected = active_instruction_source(current)
            if current is None or selected is None or instructions != {selected: current[0].revision}:
                raise mark_public_failure(ProviderSourceChanged(
                    "user-instructions-withdrawn: 封存请求中的用户指令已失效，请按当前来源重新生成",
                ))
        if not any(source.source_kind == MEMORY_CONTEXT_SOURCE.source_kind for source in snapshot.selected_contributions):
            return
        reader = self.read_memory_view
        if reader is None or snapshot.seal_binding is None or not memory_is_current(
            snapshot.seal_binding.prefix.state.source_frames, reader(),
        ):
            raise mark_public_failure(ProviderSourceChanged(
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
        if reference.request_hash is None:
            raise ValueError("context-request-unavailable: 普通请求没有精确重放证据")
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
            if snapshot is None:
                raise ValueError("sealed-assembly binding violation: 冷恢复缺少正式封存记录")
            wire = _require_sealed_wire(snapshot, projection, wire_profile=wire_profile, wire_params=wire_params)
        result: ContextDispatchPayload = {"snapshot": snapshot, "dispatch_ref": reference, "wire_request": wire,
                  "assembly_id": snapshot.assembly_id, "plan": projection.plan,
                  "execution_id": snapshot.execution_id,
                  "messages": projection.messages, "tools": projection.tools,
                  "losses": projection.losses, "resource_refs": projection.resource_refs,
                  "provider_params": {**wire_params, **({"tools": projection.tools} if projection.tools else {})}}
        if projection.native is not None:
            result["native_projection"] = projection.native
        return result

    def _active_tool_call_context(
        self, session_id: str, *, thread_id: str, tool_call_id: str,
        model_call_id: str | None, checkpoint_ns: str,
    ) -> tuple[ContextAssemblySnapshot, ActiveSelection] | None:
        """只读工具可先于后台提交启动。只借用本执行已采用且已声明该调用的选集。"""
        writes = self.active_writes()
        if checkpoint_ns or writes is None or writes.owner != (session_id, thread_id) or model_call_id is None:
            return None
        selection = writes.selection
        assembly = selection.previous
        if assembly is None or assembly.model_call_id != model_call_id:
            return None
        writes.check()
        admission = require_current_execution_admission(langgraph_thread_id=thread_id)
        if (assembly.session_id, assembly.thread_id, assembly.execution_id, assembly.turn_id) != (
            session_id, thread_id, admission.execution_id, admission.turn_id,
        ):
            raise RuntimeError("tool_call 与活动选集的执行归属不一致")
        declared_tool_name(admission, model_call_id, tool_call_id, selection.tool_declarations(model_call_id))
        return assembly, selection

    def _read_tool_call_context_manifest(
        self, session_id: str, *, thread_id: str, tool_call_id: str,
        model_call_id: str | None = None, checkpoint_ns: str = "", snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[dict[str, object], str]:
        """分别返回原封存清单和真正产生工具声明的派发身份。"""
        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        if model_call_id is None:
            scoped = split_scoped_tool_call_id(tool_call_id)
            if scoped is None:
                raise RuntimeError(
                    "tool_call 无 model-call scope 时必须提供非空 persisted scoped ID: "
                    f"{tool_call_id}"
                )
            model_call_id, raw_call_id = scoped
        else:
            raw_call_id = tool_call_id.removeprefix(scoped_tool_call_id(model_call_id, ""))
        with self._storage.storage.read_connection(session_id, thread_id, checkpoint_ns, snapshot=snapshot) as connection:
            # 同一个 ModelCall 可以只保留 provider ID 载体；并行调用仍由 tool_calls 定位。
            declaration = connection.execute(
                "SELECT 1 "
                "FROM tool_calls t JOIN messages m "
                "ON m.message_sequence = t.assistant_message_sequence "
                "JOIN item_catalog i INDEXED BY item_catalog_model_tool_index ON i.jsonl_offset = m.jsonl_offset "
                "AND i.jsonl_length = m.jsonl_length "
                "WHERE m.role = 'assistant' AND t.tool_call_id IN (?, ?) "
                "AND json_extract(i.projection_manifest_json, '$.projection_identity.model_call_id') = ? LIMIT 1",
                (raw_call_id, scoped_tool_call_id(model_call_id, raw_call_id), model_call_id),
            ).fetchone()
            if declaration is None:
                raise RuntimeError(f"tool_call canonical assistant/model_call identity 缺失: {tool_call_id}")
            row = connection.execute(
                "SELECT c.assembly_id,c.session_id,c.thread_id,a.model_call_id FROM model_calls c "
                "JOIN context_assemblies a USING(assembly_id,session_id,thread_id,execution_id) "
                "WHERE c.model_call_id=?",
                (model_call_id,),
            ).fetchone()
            if row is None or not row[0]:
                raise RuntimeError(f"tool_call 原 model-call 缺少 sealed assembly: {tool_call_id}")
            require_historical_scope(connection, row[1], row[2], current_owner=(session_id, thread_id))
            if row[3] != model_call_id:
                raise RuntimeError("tool_call 原 assembly model-call identity 不一致")
            return read_committed_assembly_manifest(connection, session_id, thread_id, assembly_id=row[0]), model_call_id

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
                connection, session_id, thread_id, plan_id, storage=self._storage.storage, checkpoint_ns=checkpoint_ns,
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

    @contextmanager
    def provider_preparation_scope(self) -> Iterator[None]:
        """一次同步准备复用已核对的定位和相同字节的解析结果，不持有快照或锁。"""
        storage = self._storage.storage
        with storage._path_resolver.thread_resolution_scope(), storage.catalog_body_validation_scope():
            yield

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
        exact_replay: bool = False,
        allow_provider_reprojection: bool = False,
        source_message_grouping: Literal["aggregate", "separate"] = "aggregate",
        model_capacity: ModelCapacity | None = None,
    ) -> ContextDispatchPayload:
        """最终过滤后显式注册；稳定请求 key 必须由 execution owner 提供。

        ``wire_params`` 是 execution 从实际模型绑定提取的纯数据有效参数
        （wire_finalize 提取器输出），Saver 只透传，不持有模型实例。
        """
        # 同步 prepare 的 storage/detail 共用已验证 locator，退出后下一请求重新检查。
        with self.provider_preparation_scope():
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
                provider_version=provider_version,
                wire_profile=wire_profile,
                wire_params=wire_params,
                target_format=target_format,
                model_call_id=model_call_id, activation_snapshot=activation_snapshot,
                authorize_frozen_sources=authorize_frozen_sources,
                checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
                frozen_plan=frozen_plan, context_preparation=context_preparation,
                request_only_content=request_only_content,
                exact_replay=exact_replay,
                allow_provider_reprojection=allow_provider_reprojection,
                source_message_grouping=source_message_grouping,
                model_capacity=model_capacity,
            )
            result = self.seal_context_for_provider(
                context, callback_model_call_id=callback_model_call_id,
                checkpoint_ns=checkpoint_ns,
            )
            if result["snapshot"].request_hash is None and "native_projection" in result:
                result["native_projection"] = native_with_evidence(
                    result["native_projection"], result["snapshot"], result["resource_refs"],
                )
            return result

    def freeze_context_for_provider(
        self, session_id: str, thread_id: str, **options,
    ) -> PreparedProviderContext | dict[str, object]:
        """冻结现有组装链；返回前不创建 draft、seal 或消费 pending 来源。"""
        options["checkpoint_ns"] = self.context_owner_namespace(options.get("checkpoint_ns", ""))
        with self.provider_preparation_scope():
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
        with self.provider_preparation_scope():
            committing = isinstance(prepared_context, PreparedProviderContext)
            sealed_payload = (
                seal_prepared_context(self, prepared_context, expected_draft_revision=expected_draft_revision)
                if committing
                else prepared_context
            )
            snapshot = sealed_payload["snapshot"]
            if not isinstance(snapshot, ContextAssemblySnapshot):
                raise TypeError("sealed-assembly binding violation: Saver prepare 缺少 snapshot")
            if not committing and not snapshot.has_wire_request:
                raise ValueError("context-request-unavailable: 普通请求不能从外部载荷重新签发")
            snapshot_namespace = self.context_owner_namespace(checkpoint_ns)
            callback = callback_model_call_id if callback_model_call_id is not None else snapshot.model_call_id
            if snapshot.request_hash is None:
                wire = DispatchWire(cast(Mapping[str, object], sealed_payload["wire_request"]), snapshot, snapshot_namespace, callback)
                sealed_payload["wire_request"] = wire
                reference = wire.reference
            else:
                # 写事务已校验原快照。外部传回的重试载荷可能已变化，必须独立核验。
                issue = SealedContextDispatchRef.from_validated_seal if committing else SealedContextDispatchRef.from_snapshot
                reference = issue(
                    snapshot, checkpoint_ns=snapshot_namespace, attempt_key=snapshot.plan_id,
                    callback_model_call_id=callback,
                )
            sealed_payload["dispatch_ref"] = reference
            with self._lock:
                key = (snapshot.session_id, snapshot.thread_id, snapshot_namespace, snapshot.execution_id)
                queue = self._pending_sealed_dispatches.setdefault(key, [])
                existing = [item for item in queue if isinstance(stored := item.get("dispatch_ref"), SealedContextDispatchRef)
                            and stored.callback_model_call_id == reference.callback_model_call_id]
                if existing and existing[0]["dispatch_ref"] != reference:
                    raise ValueError("sealed-assembly binding violation: 同 callback 绑定了不同请求")
                delivery = existing[0]["delivery"] if existing else ProviderDelivery()
                sealed_payload["delivery"] = delivery
                if not existing:
                    queue.append({
                        "assembly_id": snapshot.assembly_id, "execution_id": snapshot.execution_id,
                        "dispatch_ref": reference, "delivery": delivery,
                    })
            return cast(ContextDispatchPayload, sealed_payload)


    def consume_pending_sealed_dispatch(
        self,
        session_id: str,
        thread_id: str,
        *,
        execution_id: str,
        model_call_id: str,
        checkpoint_ns: str = "",
    ) -> ContextDispatchHandle | None:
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
            return cast(ContextDispatchHandle, result)

    def close_unsent_assembly(self, snapshot: ContextAssemblySnapshot, *, checkpoint_ns: str = "") -> None:
        storage = self._storage.assemblies
        key = (snapshot.session_id, snapshot.thread_id, self.context_owner_namespace(checkpoint_ns), snapshot.execution_id)
        with self._lock:
            for handle in self._pending_sealed_dispatches.get(key, ()):
                if handle["assembly_id"] == snapshot.assembly_id and (
                    handle["delivery"].received is not False or handle["delivery"].pending
                ):
                    raise RuntimeError("请求已交给传输，无法确认为未发送")

        def close() -> None:
            storage.close_unsent_assembly(snapshot, checkpoint_ns=checkpoint_ns)

        if snapshot.request_hash is None and (writes := self.active_writes()) is not None:
            def invalidate() -> None:
                if writes.selection.previous is not snapshot:
                    raise RuntimeError("关闭的未发送请求已不是当前活动前驱")
                writes.selection.origin = None
                writes.selection.projections.clear()

            writes.submit_sync(close, retained=snapshot, on_accepted=invalidate)
        else:
            close()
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
        storage = self._storage.storage
        with storage._lock(thread_id, checkpoint_ns, session_id=session_id):
            # 同一次准入核实执行、工具组与 Turn 根。关闭连接后才追加缺失组，闭合检查另取提交后快照。
            with (
                storage.write_connection(session_id, thread_id, checkpoint_ns) if turn_id is not None
                else storage._connect(thread_id, checkpoint_ns, session_id=session_id, read_only=True)
            ) as connection:
                existing_groups = storage.read_request_groups(
                    session_id, thread_id, turn_id=turn_id, execution_id=execution_id,
                    message_locators=tuple(
                        (message_id, canonical_message_anchor(message))
                        for _index, message, message_id, _role in eligible
                    ), checkpoint_ns=checkpoint_ns,
                    writer_connection=connection,
                )
                if turn_id is not None:
                    connection.execute("BEGIN IMMEDIATE")
                    self._storage.checkpoints.ensure_active_view_contains_turn_root(
                        connection, turn_id=turn_id, checkpoint_ns=checkpoint_ns,
                    )
                    connection.commit()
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
                            or item.item_sequence != saved.item_sequence or item.turn_id != saved.turn_id
                            or item.payload_kind != saved.payload_kind or item.payload != saved.payload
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

    def _committed_user_predecessor(
        self, admission: ExecutionAdmission, messages: Sequence[object], snapshot: RolloutReadSnapshot,
    ) -> ContextAssemblySnapshot | None:
        """只读复核本执行已接收并提交到图的根。工具与历史闭合仍在选集快照中核验。"""
        execution = snapshot.connection.execution
        proof = execution.input_checkpoint if execution is not None else None
        if (proof is None or proof.execution_id != admission.execution_id or proof.manifest != snapshot.manifest
                or not admission.turn_id or len(messages) != 1
                or self._storage.storage._codec().message_role(messages[0]) != "user"):
            return None
        writes = self.active_writes()
        prefix = writes.predecessor if writes is not None else None
        if prefix is None or prefix.snapshot.turn_id == admission.turn_id:
            return None
        assembly_id = self._storage.assemblies._latest_context_assembly_id_connection(
            snapshot.connection, admission.session_id, admission.thread_id, checkpoint_ns=snapshot.checkpoint_ns,
        )
        if assembly_id != proof.assembly_id or not prefix.matches(snapshot, assembly_id):
            return None
        accepted, root = self._storage.executions.accepted_user_input(
            admission.session_id, thread_id=admission.thread_id, job_id=admission.job_id,
            checkpoint_ns=snapshot.checkpoint_ns, snapshot=snapshot,
        )
        if accepted != admission:
            raise RuntimeError("model-call boundary 与受理的任务准入不一致")
        # 图节点可替换输入。只有活动视图仍选中同一条已持久化的用户根才可免写。
        message = snapshot.connection.execute(
            "SELECT m.message_id FROM branches b JOIN context_view_items v ON v.view_id=b.head_view_id "
            "JOIN item_catalog i ON i.item_id=v.item_id JOIN messages m USING(jsonl_offset,jsonl_length) "
            "WHERE b.branch_id=? AND b.head_view_id=? AND v.item_id=? AND v.visible=1 AND v.context_selected=1 "
            "AND v.source_kind='canonical' AND i.semantic_kind='user_input' AND m.message_sequence=? AND m.execution_id=?",
            (snapshot.manifest.active_branch_id, proof.history_view, root.item_id, proof.sequence, admission.execution_id),
        ).fetchone()
        if (message != (self._storage.storage._codec().message_id(messages[0], 0),)
                or canonical_message_anchor(messages[0]) not in (None, root.item_id)):
            return None
        return prefix.snapshot

    def prepare_model_call_boundary(
        self, session_id: str, thread_id: str, *, turn_id: str | None,
        execution_id: str, messages: Sequence[object], checkpoint_ns: str = "",
        validated_predecessors: _ValidatedPredecessors,
        load_predecessor: bool = True,
        missing_tool_calls: set[str] | None = None,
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
        with self._lock, self.provider_preparation_scope():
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
                writes = self.active_writes() if not checkpoint_ns and closed else None
                prefix = writes.predecessor if writes is not None else None
                if (prefix is not None and prefix.snapshot.turn_id != turn_id
                        and prefix.matches(snapshot, assembly_id)):
                    predecessor = prefix.snapshot
                elif assembly_id is None:
                    predecessor = None
                else:
                    predecessor = assemblies._read_context_assembly_connection(
                        snapshot.connection, session_id, thread_id, assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
                        validated_predecessors=validated_predecessors,
                    )[0]
                # 新 Turn 首次封存以自身的受理凭据核对输入。历史缺口不能替代当前输入，
                # 同 Turn 工具续跑也不重复校验已采用的根正文。
                if load_predecessor and turn_id is not None and (predecessor is None or predecessor.turn_id != turn_id):
                    accepted, _ = self._storage.executions.accepted_user_input(
                        session_id, thread_id=thread_id, job_id=admission.job_id,
                        checkpoint_ns=checkpoint_ns, snapshot=snapshot,
                    )
                    if accepted != admission:
                        raise RuntimeError("model-call boundary 与受理的任务准入不一致")
                if closed:
                    return None, predecessor
                history_gaps: set[str] = set()
                items = self._storage.checkpoints.committed_context_items(
                    snapshot, predecessor=predecessor, history_gaps=history_gaps,
                )
                try:
                    receipts = self._storage.checkpoints.validate_selected_tool_boundary(
                        snapshot, item_ids=tuple(item.item_id for item in items), history_gaps=history_gaps,
                    )
                    if missing_tool_calls is not None:
                        missing_tool_calls.update(receipts)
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
        return self._closed_provider_tail(snapshot, admission, assembly_id) is not None

    def _closed_provider_tail(
        self, snapshot: RolloutReadSnapshot, admission: ExecutionAdmission, assembly_id: str,
    ) -> tuple[CanonicalItemRecord, ...] | None:
        item_ids = self._provider_preflight_selection(snapshot, admission, assembly_id)
        if item_ids is None:
            return None
        if not item_ids:
            return ()
        storage = self._storage.storage
        available = storage.read_available_items(
            snapshot.session_id, snapshot.thread_id, checkpoint_ns=snapshot.checkpoint_ns,
            item_ids=item_ids, snapshot=snapshot,
        )
        if available.gaps:
            return None
        items = available.items
        if any(relation.relation == "replaces" and relation.target_kind == "canonical_item"
               for item in items for relation in item.provenance_relations):
            return None
        ordered = order_ambient_notices(select_item_carriers(items))
        ids = tuple(item.item_id for item in ordered)
        sequences = storage.appended_tool_message_sequences(
            snapshot.connection, assembly_id=assembly_id, thread_id=snapshot.thread_id, item_ids=ids,
            require_new_tool_groups=True,
        )
        if sequences is None or not ToolProtocolBoundary(snapshot.connection, sequences).is_safe(len(sequences)):
            return None
        return ordered

    def read_tool_call_attachment(
        self, session_id: str, *, thread_id: str, tool_call_id: str,
        model_call_id: str, file_id: str, checkpoint_ns: str = "",
    ) -> ResourceFileContent:
        """附件 capability 只来自 emitting model-call 的已封存 selection。"""
        if self._attachment_store is None:
            raise RuntimeError("附件工具未装配唯一 AttachmentBlobStore")
        target = parse_attachment_uri(file_id, local_gateway_id=get_current_gateway_id(), require_file=True).display_uri
        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        active = self._active_tool_call_context(
            session_id, thread_id=thread_id, tool_call_id=tool_call_id,
            model_call_id=model_call_id, checkpoint_ns=checkpoint_ns,
        )
        if active is not None:
            assembly, selection = active
            entries = tuple(
                entry for entry in assembly.selection if entry.included and entry.ref.ref_type == "canonical_item"
            )
            items = {ref_identity(entry.ref): selection.known_items_by_id[entry.ref.ref_id] for entry in entries}
        else:
            manifest, _ = self._read_tool_call_context_manifest(
                session_id, thread_id=thread_id, tool_call_id=tool_call_id,
                model_call_id=model_call_id, checkpoint_ns=checkpoint_ns,
            )
            entries = tuple(
                parse_context_selection_entry(entry) for entry in manifest["selection"]
                if entry["included"] and entry["ref"]["ref_type"] == "canonical_item"
            )
            items = self._storage.storage.read_ref_items(
                session_id, thread_id, checkpoint_ns=checkpoint_ns,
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
