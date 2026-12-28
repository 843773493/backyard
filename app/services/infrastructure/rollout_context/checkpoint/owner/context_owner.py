"""RolloutCheckpointSaver 的 context owner 与 provider projection 边界。

本 mixin 只封装 Saver 对已提交 context plan/assembly 的 ownership、detail
和 projector 调用；checkpoint/fork persistence 仍由 Saver/persistence owner
提供，避免业务层旁路 RolloutContextStore。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import replace

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
)

from app.agents.provider_capabilities import (
    ProviderCapability,
    ProviderInputRequirements,
    detect_wire_input_capabilities,
)
from app.agents.providers.chat_history_projection import finalize_chat_messages
from app.agents.providers.wire_finalize import (
    WIRE_PROJECTOR_ID,
    WIRE_PROJECTOR_VERSION,
    ChatWireProfile,
    ResponsesWireProfile,
    finalize_provider_wire,
)
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.identity.refs import ToolSetRef, ref_identity
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.serialization import normalize_wire_request
from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
    SelectedItems,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.composition import (
    ContextPlanCompositionMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_details import (
    ContextDetailOwnerMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_dispatch import (
    ContextDispatchOwnerMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_projection import (
    ContextProjectionInput,
    ContextProjectionOwnerMixin,
    ContextProjectionResult,
    ProviderContextRequest,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.resource_activation import (
    ResourceActivationOwnerMixin,
)
from app.services.infrastructure.rollout_context.provider.target_projection import (
    ProjectionPrefix,
)
from app.services.infrastructure.rollout_context.provider.toolset_request_bridge import (
    project_tool_set_ref,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.mapping.itemized.history import project_history_plan
from app.services.mapping.itemized.langchain import project_context_plan
from app.services.mapping.itemized.projection import (
    ProjectionEvidence,
    build_projection_evidence,
)
from app.services.mapping.itemized.provider_request import project_ai_message_content
from app.services.mapping.itemized.resource_activation import (
    project_sealed_resource_refs,
)


class ContextOwnerMixin(
    ContextDispatchOwnerMixin,
    ContextDetailOwnerMixin,
    ContextPlanCompositionMixin,
    ContextProjectionOwnerMixin,
    ResourceActivationOwnerMixin,
):
    def project_context_plan_to_messages(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        checkpoint_ns: str = "",
        include_runtime_notices: bool = False,
        include_summaries: bool = False,
        request_only_content: Mapping[str, object] | None = None,
    ) -> list[BaseMessage]:
        """把 Saver 提供的已提交 plan 临时投影成 LangChain messages。"""
        projection = self._project_committed_context_plan(
            session_id,
            thread_id,
            plan,
            checkpoint_ns=checkpoint_ns,
            include_runtime_notices=include_runtime_notices,
            include_summaries=include_summaries,
            request_only_content=request_only_content,
        )
        return projection.messages

    def project_context_plan_to_history(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        checkpoint_ns: str = "",
        include_runtime_notices: bool = False,
        include_summaries: bool = False,
    ) -> list[BaseMessage]:
        """用同一 sealed selection 生成不含 request-only body 的历史消息。

        历史投影不应为了证明 request-only source 存在而读取 detail store，也
        不应把工具定义伪造成 LangChain message。它仍通过同一 assembly owner
        校验 plan/selection，并只读取 selection 中的 canonical item；因此
        Web/诊断历史与 provider/LangChain 请求不会各自重排一套 item。
        """
        projection = self._project_committed_context_plan(
            session_id,
            thread_id,
            plan,
            checkpoint_ns=checkpoint_ns,
            include_runtime_notices=include_runtime_notices,
            include_summaries=include_summaries,
            include_request_only=False,
        )
        return projection.messages

    def project_context_plan_with_diagnostics(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        checkpoint_ns: str = "",
        include_runtime_notices: bool = False,
        include_summaries: bool = False,
        request_only_content: Mapping[str, object] | None = None,
    ) -> tuple[list[BaseMessage], tuple[str, ...]]:
        """投影消息并显式返回 provider 不支持的 item capability loss。"""
        projection = self._project_committed_context_plan(
            session_id,
            thread_id,
            plan,
            checkpoint_ns=checkpoint_ns,
            include_runtime_notices=include_runtime_notices,
            include_summaries=include_summaries,
            request_only_content=request_only_content,
            collect_capability_losses=True,
        )
        return projection.messages, projection.losses

    def project_context_plan_to_provider(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        target_format: str,
        checkpoint_ns: str = "",
        include_runtime_notices: bool = False,
        include_summaries: bool = False,
        request_only_content: Mapping[str, object] | None = None,
    ) -> tuple[list[BaseMessage], list[dict[str, object]], tuple[str, ...]]:
        """按 sealed selection 投影当前目标的消息与 tools；历史 wire 由专用读取入口返回。"""
        projection = self._project_committed_context_plan(
            session_id,
            thread_id,
            plan,
            checkpoint_ns=checkpoint_ns,
            include_runtime_notices=include_runtime_notices,
            include_summaries=include_summaries,
            request_only_content=request_only_content,
            target_format=target_format,
            collect_capability_losses=True,
        )
        return projection.messages, projection.tools, projection.losses

    def read_sealed_context_wire(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        checkpoint_ns: str = "",
    ) -> dict[str, object]:
        """读取该次实际封存的请求，不以当前附件 alias 或 Provider 配置重新编码。

        fork 保留来源 assembly；即使来源已是另一次 fork，历史请求仍使用当时
        的目标 URI。scope、canonical、detail、prefix 与 activation 沿原冷读链
        校验，正文复用 assembly 已保存的规范化 wire，不建立另一套消息历史。
        """
        committed, items, content = self._read_committed_context_projection(
            session_id, thread_id, plan,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
        )
        snapshot = committed.assembly
        # 纯映射核对封存 selection/prefix 与正文，不查询当前可变附件目录。
        project_context_plan(
            committed.plan, items,
            include_runtime_notices=True, include_summaries=True,
            request_only_content=content, seal_binding=snapshot.seal_binding,
        )
        wire = snapshot.request_hash_preimage
        if (snapshot.projector_id != WIRE_PROJECTOR_ID
                or snapshot.target_format not in {"chat_completions", "responses"}
                or not isinstance(wire, dict)):
            raise ValueError("detail-unavailable: assembly 未封存完整 Provider wire")
        # snapshot 的公开 getter 已隔离可变 JSON；调用方不能改写封存正文。
        return wire

    def project_context_plan_for_dispatch(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        target_format: str,
        checkpoint_ns: str = "",
        wire_profile: ChatWireProfile | ResponsesWireProfile | None = None,
    ) -> ContextProjectionResult:
        """从一次已提交读取生成本次 dispatch 的 provider 与 native 投影。"""
        return self._project_committed_context_plan(
            session_id, thread_id, plan, checkpoint_ns=checkpoint_ns,
            include_runtime_notices=True, include_summaries=True,
            target_format=target_format, collect_capability_losses=True,
            include_native=target_format == "responses",
            wire_profile=wire_profile,
        )

    def project_context_plan_to_messages_with_evidence(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        checkpoint_ns: str = "",
        include_runtime_notices: bool = False,
        include_summaries: bool = False,
        request_only_content: Mapping[str, object] | None = None,
    ) -> tuple[list[BaseMessage], ProjectionEvidence]:
        """返回 LangChain message 与同一 Saver selection 的完整证据。"""
        projection = self._project_committed_context_plan(
            session_id,
            thread_id,
            plan,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            include_runtime_notices=include_runtime_notices,
            include_summaries=include_summaries,
            request_only_content=request_only_content,
            collect_capability_losses=True,
        )
        return projection.messages, projection.evidence("langchain")

    def project_context_plan_to_history_with_evidence(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        checkpoint_ns: str = "",
        include_runtime_notices: bool = False,
        include_summaries: bool = False,
    ) -> tuple[list[BaseMessage], ProjectionEvidence]:
        """返回 Web/history message 与同一 Saver selection 的完整证据。"""
        normalized_ns = self.context_owner_namespace(checkpoint_ns)
        projection = self._project_committed_context_plan(
            session_id,
            thread_id,
            plan,
            checkpoint_ns=normalized_ns,
            include_runtime_notices=include_runtime_notices,
            include_summaries=include_summaries,
            include_request_only=False,
            collect_capability_losses=True,
        )
        return projection.messages, projection.evidence("web_history")

    def project_context_plan_to_native_with_evidence(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        checkpoint_ns: str = "",
    ) -> tuple[dict[str, object], ProjectionEvidence]:
        """返回 native request 与同一 Saver selection 的完整证据。"""
        committed, items, content = self._read_committed_context_projection(
            session_id, thread_id, plan,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
        )
        resources = (project_sealed_resource_refs(committed.resource_activation)
                     if committed.resource_activation is not None else ())
        _, native = self._project_native_context(
            session_id, thread_id, committed, items, content,
            resource_refs=resources,
        )
        evidence = build_projection_evidence(
            committed.assembly, projection="native",
            losses=native["losses"], resource_refs=resources,
        )
        if native["selection"] != list(evidence.selection):
            raise ValueError("plan-order-integrity: native projection selection evidence 不一致")
        return native, evidence

    def project_context_plan_to_provider_with_evidence(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        target_format: str,
        checkpoint_ns: str = "",
        include_runtime_notices: bool = False,
        include_summaries: bool = False,
        request_only_content: Mapping[str, object] | None = None,
    ) -> tuple[list[BaseMessage], list[dict[str, object]], ProjectionEvidence]:
        """返回 provider/LangChain 双 wire 与同一 selection 证据。"""
        projection = self._project_committed_context_plan(
            session_id, thread_id, plan, target_format=target_format,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            include_runtime_notices=include_runtime_notices,
            include_summaries=include_summaries,
            request_only_content=request_only_content,
            collect_capability_losses=True,
        )
        return projection.messages, projection.tools, projection.evidence("provider")

    def _project_committed_context_plan(
        self,
        session_id: str,
        thread_id: str,
        expected: ContextRequestPlan | SealedContextDispatchRef,
        *,
        checkpoint_ns: str,
        include_runtime_notices: bool = False,
        include_summaries: bool = False,
        request_only_content: Mapping[str, object] | None = None,
        target_format: str | None = None,
        collect_capability_losses: bool = False,
        include_request_only: bool = True,
        include_native: bool = False,
        wire_profile: ChatWireProfile | ResponsesWireProfile | None = None,
    ) -> ContextProjectionResult:
        """从同一个已提交 selection 生成所有外部 context projection。

        LangChain history、诊断 view 和 provider dispatch 必须共享同一份
        assembly manifest。这个 owner helper 统一完成 plan identity 校验、
        canonical item 读取、request-only source 恢复以及 ToolSetRef 投影，
        让不同调用方不能各自重新选择 history 或工具。
        """
        committed_snapshot, items, resolved_request_content = self._read_committed_context_projection(
            session_id, thread_id, expected, checkpoint_ns=checkpoint_ns,
            request_only_content=request_only_content, include_request_only=include_request_only,
        )
        return self._project_context_projection(
            session_id, thread_id, committed_snapshot, items, resolved_request_content,
            include_runtime_notices=include_runtime_notices, include_summaries=include_summaries,
            target_format=target_format, collect_capability_losses=collect_capability_losses,
            include_request_only=include_request_only, include_native=include_native,
            wire_profile=wire_profile,
        )

    def project_frozen_context_request(
        self,
        context: ContextProjectionInput,
        items: Mapping[tuple[str, str, str], CanonicalItemRecord] | Sequence[CanonicalItemRecord],
        request_content: Mapping[str, object],
        *,
        wire_profile: ChatWireProfile | ResponsesWireProfile,
        wire_params: Mapping[str, object],
        prepared_request: ProviderContextRequest | None = None,
        projected_prefix: ProjectionPrefix | None = None,
        collect_prefix: bool = False,
    ) -> ProviderContextRequest:
        """预算与 seal 共用冻结材料；不创建 assembly 或刷新 CSM／工具目录。"""
        selection_count = len(context.plan.refs)
        start = context.projection_start(projected_prefix)
        if not start:
            projected_prefix = None
        context = context.select_preview(start)
        if not isinstance(items, Mapping):
            # 先确定目标实际采用的范围，才读取所需正文。切回旧目标可能跨越本轮尾部。
            refs = tuple(ref for ref in context.plan.refs if ref.ref_type == "canonical_item")
            # 切回已缓存的目标时，未映射范围还包含中间各轮。来源不占用 Item 位置。
            candidates = items[len(items) - len(refs):] if start and isinstance(items, SelectedItems) else items
            by_id = {item.item_id: item for item in candidates}
            if candidates is not items and any(ref.ref_id not in by_id for ref in refs):
                by_id = {item.item_id: item for item in items}
            items = {ref_identity(ref): by_id[ref.ref_id] for ref in refs if ref.ref_id in by_id}
        responses = isinstance(wire_profile, ResponsesWireProfile)
        omitted_required: set[ProviderCapability] = set()
        projection = self._project_context_projection(
            context.plan.session_id, context.plan.thread_id, context, items, request_content,
            include_runtime_notices=True, include_summaries=True,
            target_format="responses" if responses else "chat_completions",
            include_native=responses,
            wire_profile=wire_profile, projected_prefix=projected_prefix,
            omitted_required=omitted_required,
        )
        native_request = None if projection.native is None else projection.native["request"]
        if prepared_request is not None:
            preview = prepared_request.projection
            preview_request = None if preview.native is None else preview.native["request"]
            if (
                projection.messages != preview.messages or projection.tools != preview.tools
                or (projection.native is None) != (preview.native is None)
                or native_request != preview_request
            ):
                raise ValueError("source-mismatch: seal 投影与本次冻结请求不一致")
            return replace(prepared_request, projection=projection, input_estimate=None)
        prefix = None
        chat_messages = None
        if collect_prefix:
            binding = context.seal_binding
            if binding is None:
                raise ValueError("活动投影缺少已验证的前缀")
            native = projection.native
            if isinstance(wire_profile, ChatWireProfile):
                inputs = finalize_chat_messages(
                    projection.messages, profile=wire_profile, omitted_required=omitted_required,
                )
            else:
                inputs = native["request"]["input"]
            prefix = ProjectionPrefix.extend(
                wire_profile, projected_prefix,
                frame_count=len(binding.prefix.state.frames), selection_count=selection_count,
                messages=projection.messages, inputs=inputs, sources=native["wire_sources"] if native else [],
                tools=projection.tools, losses=projection.losses, omitted=omitted_required,
            )
            messages = projection.messages
            if projected_prefix is not None:
                root_id = binding.prefix.state.frames[0].item_refs[0].ref_id if binding.root else None
                messages = [*projected_prefix.messages, *messages]
                if root_id is not None and messages[0].id != root_id:
                    messages[0] = messages[0].model_copy(update={"id": root_id})
                omitted_required.update(projected_prefix.omitted)
            if native is None:
                chat_messages = prefix.history
            else:
                native_request = {"input": prefix.history, "tools": prefix.tools}
                native = {
                    "request": {"input": prefix.inputs, "tools": prefix.tools},
                    "wire_sources": prefix.sources, "losses": list(prefix.losses),
                }
            projection = replace(projection, messages=messages, native=native, losses=prefix.losses)
            # 附件身份映射由当前 owner 决定，不能沿用前一次可用性结论。
            if projection.has_attachment_projection:
                prefix = None
        wire_request = normalize_wire_request(finalize_provider_wire(
            messages=projection.messages, tools=prefix.tools if prefix is not None else projection.tools,
            chat_messages=chat_messages,
            native_request=native_request,
            profile=wire_profile, params=wire_params, omitted_required=omitted_required,
        ))
        # Anthropic 会重新组合内容块；其他协议的增量检测使用实际最终元素，额外首条说明仅含文本。
        sent = (
            prefix.history.sent
            if prefix is not None and wire_profile.custom_llm_provider != "anthropic"
            and (responses or "input" not in wire_request)
            else detect_wire_input_capabilities(wire_request)
        )
        return ProviderContextRequest(
            projection=projection,
            wire_request=wire_request, projected_prefix=prefix,
            input_requirements=ProviderInputRequirements(
                sent=sent, omitted_required=frozenset(omitted_required),
            ),
        )

    def _project_context_projection(
        self,
        session_id: str,
        thread_id: str,
        context: ContextProjectionInput,
        items: Mapping[tuple[str, str, str], CanonicalItemRecord],
        resolved_request_content: Mapping[str, object],
        *,
        include_runtime_notices: bool,
        include_summaries: bool,
        target_format: str | None,
        collect_capability_losses: bool = True,
        include_request_only: bool = True,
        include_native: bool = False,
        wire_profile: ChatWireProfile | ResponsesWireProfile | None = None,
        omitted_required: set[ProviderCapability] | None = None,
        projected_prefix: ProjectionPrefix | None = None,
    ) -> ContextProjectionResult:
        """只映射当前 seal owner 或冷读取 owner 已验证的材料，不读取持久化。"""
        # 正文解析、LangChain/Native 投影共用本次已构造的 plan；不跨操作缓存。
        committed_plan = context.plan
        activation = context.resource_activation
        if activation is None:
            resources = ()
        elif (writes := self.active_writes()) is not None and writes.selection.activation is activation:
            # 仅复用原冻结对象的公开字段。权限由来源和派发入口逐次核实。
            resources = writes.selection.resource_refs
        else:
            resources = project_sealed_resource_refs(activation)
        native_messages, native = self._project_native_context(
            session_id, thread_id, context, items, resolved_request_content,
            resource_refs=resources,
            wire_profile=wire_profile if isinstance(wire_profile, ResponsesWireProfile) else None,
            omitted_required=omitted_required, projected_prefix=projected_prefix,
        ) if include_native else (None, None)
        losses: list[str] = []
        if include_request_only and native_messages is not None:
            messages = native_messages
        elif include_request_only:
            messages = project_context_plan(
                committed_plan,
                items,
                include_runtime_notices=include_runtime_notices,
                include_summaries=include_summaries,
                request_only_content=resolved_request_content,
                capability_losses=losses if collect_capability_losses else None,
                include_request_only=True,
                seal_binding=context.seal_binding,
                frame_start=projected_prefix.frame_count if projected_prefix else 0,
            )
        else:
            messages = project_history_plan(
                committed_plan,
                items,
                include_runtime_notices=include_runtime_notices,
                include_summaries=include_summaries,
                capability_losses=losses if collect_capability_losses else None,
            )
        original_messages = messages
        messages = self.project_message_attachment_refs(session_id, thread_id, messages)
        if native is not None:
            losses.extend(native["losses"])
        elif wire_profile is not None:
            for message in messages:
                if isinstance(message, AIMessage):
                    projection = project_ai_message_content(
                        message.content, target_source=wire_profile.model_source,
                        target_capabilities=wire_profile.replay_capabilities(),
                        response_metadata=message.response_metadata,
                    )
                    losses.extend(f"{message.id}:{diagnostic['detail']}" for diagnostic in projection["diagnostics"])
        tools: list[dict[str, object]] = []
        if projected_prefix is not None:
            tools = list(projected_prefix.tools)
        elif target_format == "responses" and native is not None:
            # 同次 Responses 只编码一次工具；返回副本保持两份投影可独立编辑。
            tools = deepcopy(native["request"]["tools"])
        elif target_format is not None:
            for entry in committed_plan.selection:
                if entry.included and isinstance(entry.ref, ToolSetRef):
                    tools.extend(
                        project_tool_set_ref(entry.ref, target_format=target_format)
                    )
        return ContextProjectionResult(
            assembly=context.source if isinstance(context.source, ContextAssemblySnapshot) else None,
            messages=messages, tools=tools,
            losses=tuple(losses), native=native, resource_refs=resources,
            plan=committed_plan, has_attachment_projection=any(
                before is not after for before, after in zip(original_messages, messages, strict=True)
            ),
        )

    def project_message_attachment_refs(self, session_id: str, thread_id: str, messages: list[BaseMessage]) -> list[BaseMessage]:
        """所有派生请求/历史复用附件投影 owner 的 target-local mapping，canonical 不改写。"""
        projection = self._storage.attachment_projection
        result = []
        for message in messages:
            updates = projection.message_updates(session_id, thread_id, {
                "content": message.content, "response_metadata": message.response_metadata,
            })
            result.append(message.model_copy(update=updates) if updates else message)
        return result

    def _committed_context_snapshot(
        self,
        expected: ContextRequestPlan | SealedContextDispatchRef | str,
        *,
        snapshot: RolloutReadSnapshot,
    ) -> ContextProjectionInput:
        """从当前快照读取 assembly，并核对调用方提供的 plan 或派发引用。

        ``ContextRequestPlan`` 是不可变值对象，但调用方仍可能自行构造一个
        形式上 sealed 的对象。assembly snapshot 才是持久化授权边界；投影前
        必须从 storage 读回并比较 plan identity/hash/selection，不能让业务层
        以自造的 plan 旁路 SQLite manifest 或 context reader。
        """
        session_id, thread_id, checkpoint_ns = snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns
        if isinstance(expected, ContextRequestPlan):
            self._require_context_plan_read_owner(
                session_id, thread_id, expected, checkpoint_ns, snapshot=snapshot,
            )
        with self._storage.storage.read_connection(
            session_id, thread_id, checkpoint_ns, snapshot=snapshot,
        ) as connection:
            persisted, _ = self._storage.assemblies._read_context_assembly_connection(
                connection, session_id, thread_id,
                assembly_id=expected if isinstance(expected, str) else expected.assembly_id,
                checkpoint_ns=checkpoint_ns,
            )
        if isinstance(expected, SealedContextDispatchRef):
            # 冷派发引用在同一次权威读取中核对全部 binding，再读取 activation 和正文。
            # 不先读 assembly 再拿其 plan 重开快照，避免重复审计和重复展开 registry。
            expected.validate_snapshot(persisted)
        elif isinstance(expected, ContextRequestPlan) and (
            persisted.plan_id != expected.plan_id
            or (persisted.plan_hash is not None and persisted.plan_hash != expected.plan_hash())
            or (persisted.plan_hash is None and persisted.as_sealed_plan() != expected)
            or persisted.selection != expected.selection
        ):
            raise ValueError(
                "plan-order-integrity: projector plan 与已提交 assembly 不一致"
            )
        activation = None
        # 正式 wire v2 投影必须复用 sealed activation；纯 plan v1 保持自身合同。
        if (persisted.projector_id, persisted.projector_version) == (
            WIRE_PROJECTOR_ID, WIRE_PROJECTOR_VERSION,
        ):
            activation = self.load_sealed_resource_activation(
                session_id,
                thread_id=thread_id,
                assembly_id=persisted.assembly_id,
                model_call_id=persisted.model_call_id,
                checkpoint_ns=checkpoint_ns,
                snapshot=snapshot,
            )
        return ContextProjectionInput(persisted, persisted.as_sealed_plan(), activation)

    def get_canonical_item(
        self,
        session_id: str,
        *,
        thread_id: str,
        item_id: str,
        checkpoint_ns: str = "",
    ) -> CanonicalItemRecord | None:
        """读取已提交 item，供 finalization 复用标准 checkpoint 已写入的事实。"""
        items = self._storage.storage.read_items(
            session_id,
            thread_id,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            item_ids=(item_id,),
        )
        return items[0] if items else None

    def read_canonical_items(
        self,
        session_id: str,
        thread_id: str,
        *,
        checkpoint_ns: str = "",
        item_ids: Iterable[str] | None = None,
    ) -> tuple[CanonicalItemRecord, ...]:
        """按精确 SessionThread 提供已提交 canonical item 的只读 API。"""
        return tuple(
            self._storage.storage.read_items(
                session_id,
                thread_id,
                checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
                item_ids=item_ids,
            )
        )

    @staticmethod
    def context_owner_namespace(checkpoint_ns: str) -> str:
        """把 LangGraph model 子 namespace 归一到 rollout context owner。"""
        if checkpoint_ns.startswith("model:"):
            return ""
        return checkpoint_ns


__all__ = ["ContextOwnerMixin"]
