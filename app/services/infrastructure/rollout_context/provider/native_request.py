"""从 Saver sealed selection 直接生成 Responses 原生 request。"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from langchain_core.messages import BaseMessage, message_to_dict

from app.agents.provider_capabilities import IMAGE_INPUT, ProviderCapability
from app.domain.itemized.compaction import CanonicalTextRange
from app.domain.itemized.epoch.seal_binding import ContextSealBinding
from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.itemized.identity.model_source import ModelSource
from app.domain.itemized.identity.refs import (
    ToolSetRef,
    ref_identity,
    selection_ref_identity,
)
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.records import CanonicalItemRecord, task_input_notice
from app.services.infrastructure.rollout_context.provider.target_projection import (
    ProjectionPrefix,
)
from app.services.infrastructure.rollout_context.provider.toolset_request_bridge import (
    project_tool_set_ref,
)
from app.services.mapping.itemized.canonical_langchain import (
    project_reasoning_carrier,
    project_user_input,
)
from app.services.mapping.itemized.carrier_dedup import superseded_item_ids
from app.services.mapping.itemized.prefix_frames import (
    project_sealed_prefix,
    project_text_range,
)
from app.services.mapping.itemized.provider_request import (
    project_ai_message_content,
    project_runtime_notice_content,
    project_user_request_content,
    responses_tool_output,
)
from app.services.mapping.itemized.selection import (
    resolve_selected_item,
    resolve_selected_request_body,
    validate_projection_selection,
)


def _summary_message_inputs(
    body: object, *, target_source: ModelSource | None,
    target_capabilities: frozenset[str],
    omitted_required: set[ProviderCapability] | None,
) -> tuple[list[dict[str, object]], list[str]]:
    """候选正文来自同一封存 frame；直接按其声明角色编码 Responses。"""
    if not isinstance(body, Mapping) or set(body) not in ({"message", "result_ref", "dispatch_ref", "coverage"}, {"message", "model_call_id"}):
        raise ValueError("source-mismatch: 摘要候选缺少精确 message manifest")
    message = body["message"]
    return project_message_inputs(
        message, target_source=target_source, target_capabilities=target_capabilities,
        omitted_required=omitted_required,
    )


def project_message_inputs(
    message: object, *, target_source: ModelSource | None, target_capabilities: frozenset[str],
    omitted_required: set[ProviderCapability] | None = None,
) -> tuple[list[dict[str, object]], list[str]]:
    """完整封存 frame 与稳定增量共用 Responses 的安全消息编码。"""
    if not isinstance(message, Mapping) or not isinstance(message.get("data"), Mapping):
        raise TypeError("source-mismatch: Responses message 非法")
    data = message["data"]
    role = {"human": "user", "ai": "assistant", "tool": "tool"}.get(message.get("type"))
    if role is None:
        raise ValueError("source-mismatch: 摘要候选 message role 非法")
    if role == "tool":
        call_id = data.get("tool_call_id")
        if not isinstance(call_id, str) or not call_id:
            raise ValueError("source-mismatch: 摘要候选 tool result 缺少 call_id")
        output = responses_tool_output(data.get("content"), image_input=IMAGE_INPUT in target_capabilities)
        return [{"type": "function_call_output", "call_id": call_id,
                 "output": output}], []
    inputs: list[dict[str, object]] = []
    losses: list[str] = []
    if role == "user":
        content = project_user_request_content(
            data.get("content"), target_format="responses", image_input=IMAGE_INPUT in target_capabilities,
            omitted_required=omitted_required,
        )
        content = _text_blocks(content, role=role) if isinstance(content, str) else content
    else:
        projection = project_ai_message_content(
            data.get("content"), response_metadata=data.get("response_metadata"),
            target_source=target_source, target_capabilities=target_capabilities,
        )
        inputs.extend(projection.get("reasoning_items", ()))
        losses.extend(diagnostic["detail"] for diagnostic in projection["diagnostics"])
        content = _text_blocks(projection["content"], role=role) if projection["content"] else []
    if content:
        inputs.append({"role": role, "content": content})
    if role == "assistant":
        for call in data.get("tool_calls", []):
            if not isinstance(call, Mapping) or not call.get("id") or not call.get("name"):
                raise ValueError("source-mismatch: 摘要候选 tool call identity 非法")
            inputs.append({"type": "function_call", "call_id": call["id"], "name": call["name"],
                           "arguments": canonical_json_bytes(call["args"]).decode("utf-8")})
    return inputs, losses


def _text_blocks(body: object, *, role: str) -> list[dict[str, object]]:
    block_type = "output_text" if role == "assistant" else "input_text"
    if isinstance(body, str):
        return [{"type": block_type, "text": body}]
    blocks = body if isinstance(body, (list, tuple)) else [body]
    result: list[dict[str, object]] = []
    for block in blocks:
        if isinstance(block, str):
            result.append({"type": block_type, "text": block})
        elif (
            isinstance(block, Mapping)
            and block.get("type")
            in {
                "text",
                "input_text",
                "output_text",
            }
            and isinstance(block.get("text"), str)
        ):
            result.append({"type": block_type, "text": block["text"]})
        else:
            raise ValueError(
                "source-mismatch: native request source 包含无法编码的 text block"
            )
    return result


def project_native_context(
    plan: ContextRequestPlan,
    items: Mapping[tuple[str, str, str], CanonicalItemRecord],
    request_only_content: Mapping[str, object],
    *, seal_binding: ContextSealBinding | None = None,
    projected_prefix: ProjectionPrefix | None = None,
    attachment_projector: Callable[[object], object] | None = None,
    target_source: ModelSource | None = None,
    target_capabilities: frozenset[str] = frozenset(),
    omitted_required: set[ProviderCapability] | None = None,
) -> tuple[list[BaseMessage] | None, dict[str, object]]:
    """编码封存消息、Native 请求与来源映射；assembly 身份由调用 owner 附加。"""
    if plan.plan_state != "sealed" or plan.assembly_id is None:
        raise ValueError("context plan 未 sealed，不能进入 projector")
    # Responses 的另一份消息视图直接消费此次校验结果，不再重放整段封存前缀。
    frame_start = projected_prefix.frame_count if projected_prefix else 0
    messages = project_sealed_prefix(
        plan, seal_binding, items, request_only_content, frame_start=frame_start,
    ) if seal_binding is not None else None
    image_input = IMAGE_INPUT in target_capabilities
    entries = list(validate_projection_selection(plan.selection))
    # 只有本次确实发送的事实才参与载体归并。派生请求可以加载未选原件
    # 供溯源校验，截点外的 checkpoint 结果不能屏蔽入选的 stream 结果。
    selected_items = {
        ref_identity(entry.ref): resolve_selected_item(entry, items)
        for entry in entries if entry.included and entry.ref.ref_type == "canonical_item"
    }
    by_thread: dict[str, list[CanonicalItemRecord]] = {}
    for (_ref_type, _item_id, thread_id), item in selected_items.items():
        by_thread.setdefault(thread_id, []).append(item)
    superseded = {
        ("canonical_item", item_id, thread_id)
        for thread_id, values in by_thread.items()
        for item_id in superseded_item_ids(values)
    }
    inputs: list[dict[str, object]] = []
    tools: list[dict[str, object]] = []
    losses: list[str] = []
    wire_sources: list[dict[str, object]] = []
    contributions = {source.contribution_id: source for source in plan.contributions}
    receipt_ids = {source.contribution_id for source in plan.contributions
                   if source.is_tool_receipt}
    receipts = {message.id: message for message in (messages or ()) if message.id in receipt_ids} if receipt_ids else {}
    frame_by_ref = {}
    if seal_binding is not None:
        # 派生请求可以保留来源 Thread 的 canonical 引用。封存校验已确认
        # frame 中每个 item_id 唯一，按实际选集取得它的归属。
        canonical_identities = {identity[1]: identity for identity in selected_items}
        for frame in seal_binding.prefix.state.frames[frame_start:]:
            if frame.role != "system":
                for ref in frame.item_refs:
                    if ref.ref_type == "canonical_item":
                        for item_id in frame.content["item_ids"]:
                            frame_by_ref[canonical_identities[item_id]] = frame
                    else:
                        frame_by_ref[("request_only", ref.ref_id, plan.thread_id)] = frame
        if not frame_start and seal_binding.root is not None:
            inputs.append({"role": "system", "content": _text_blocks(seal_binding.root.content, role="system")})
        entries.sort(key=lambda entry: (
            frame_by_ref[selection_ref_identity(entry.ref)].ordinal if selection_ref_identity(entry.ref) in frame_by_ref else -1
        ))
    emitted_source_frames: dict[int, int] = {}
    for entry in entries:
        losses.extend(entry.loss)
        if not entry.included:
            if not entry.loss:
                losses.append(entry.omission_reason or "omitted")
            continue
        ref = entry.ref
        if isinstance(ref, ToolSetRef):
            if projected_prefix is None:
                tools.extend(project_tool_set_ref(ref, target_format="responses"))
            else:
                tools.extend(projected_prefix.tools)
            continue
        identity = ref_identity(ref)
        frame = frame_by_ref.get(identity)
        if ref.ref_type == "request_only" and seal_binding is not None and frame is None:
            continue
        start = len(inputs)
        if ref.ref_type == "request_only":
            body = resolve_selected_request_body(contributions, entry, request_only_content)
            source = contributions.get(entry.contribution_id)
            if source is not None and source.is_tool_receipt:
                receipt = receipts.get(ref.ref_id)
                if receipt is None:
                    raise ValueError("source-mismatch: 分支回执缺少封存的工具帧")
                receipt_inputs, _ = project_message_inputs(
                    message_to_dict(receipt), target_source=target_source, target_capabilities=target_capabilities,
                )
                inputs.extend(receipt_inputs)
            elif source is not None and source.contribution_kind == "model_message":
                if plan.selection_policy != "derived_request":
                    raise ValueError("source-mismatch: model_message 只能属于摘要候选")
                summary_inputs, summary_losses = _summary_message_inputs(
                    body, target_source=target_source, target_capabilities=target_capabilities,
                    omitted_required=omitted_required,
                )
                inputs.extend(summary_inputs)
                losses.extend(f"{ref.ref_id}:{loss}" for loss in summary_losses)
            else:
                role = "user" if seal_binding is not None else "system"
                content = _text_blocks(body, role=role)
                # 原始正文仍须能编码；已封存来源只发送 frame 中确定的模型正文。
                if frame is not None:
                    content = _text_blocks(frame.content, role=role)
                    if frame.ordinal in emitted_source_frames:
                        wire_sources.append({"input_index": emitted_source_frames[frame.ordinal],
                                             "plan_ordinal": entry.plan_ordinal, "ref_id": ref.ref_id})
                        continue
                    emitted_source_frames[frame.ordinal] = len(inputs)
                inputs.append({"role": role, "content": content})
        else:
            if identity in superseded:
                continue
            item = selected_items[identity]
            if frame is not None and isinstance(frame.content, Mapping) and "text_range" in frame.content:
                part = CanonicalTextRange.from_dict(frame.content["text_range"])
                message = project_text_range(item, part)
                inputs.append({"role": frame.role, "content": _text_blocks(message.content, role=frame.role)})
                wire_sources.append({"input_index": start, "plan_ordinal": entry.plan_ordinal, "ref_id": ref.ref_id})
                continue
            kind = item.semantic_kind
            if kind in {"user_input", "assistant_output", "reasoning"}:
                role = "user" if kind == "user_input" else "assistant"
                if role == "user":
                    content = project_user_request_content(
                        project_user_input(item, attachment_projector(item.payload) if attachment_projector is not None else item.payload),
                        target_format="responses",
                        image_input=image_input,
                        omitted_required=omitted_required,
                    )
                    if isinstance(content, str):
                        content = _text_blocks(content, role=role)
                else:
                    body = project_reasoning_carrier(item) if kind == "reasoning" else item.payload
                    if body is None:
                        losses.append(f"{item.item_id}:{kind}/{item.payload_kind}")
                        continue
                    source = ModelSource.from_extensions(item.extensions)
                    projection = project_ai_message_content(
                        [body] if isinstance(body, Mapping) else body,
                        target_source=target_source, target_capabilities=target_capabilities,
                        response_metadata={"model_source": source.to_dict()} if source is not None else None,
                    )
                    inputs.extend(projection.get("reasoning_items", ()))
                    losses.extend(f"{item.item_id}:{diagnostic['detail']}" for diagnostic in projection["diagnostics"])
                    content = _text_blocks(projection["content"], role=role) if projection["content"] else []
                if content:
                    inputs.append({"role": role, "content": content})
            elif kind == "tool_call":
                payload = item.payload
                if not isinstance(payload, Mapping):
                    raise ValueError(
                        f"source-mismatch: native tool_call: {item.item_id}"
                    )
                calls = payload.get("tool_calls", [payload])
                for call in calls:
                    raw_call_id = call.get("id") or call.get("tool_call_id")
                    if not isinstance(raw_call_id, str) or not call.get("name"):
                        raise ValueError(
                            f"source-mismatch: native tool identity: {item.item_id}"
                        )
                    # wire 只认 provider 原始 ID；stream 的 model-call scope
                    # 前缀必须在这里还原，否则 provider 会拒绝超长 call_id。
                    inputs.append(
                        {
                            "type": "function_call",
                            "call_id": provider_tool_call_id(
                                item.projection_identity, raw_call_id
                            ),
                            "name": call["name"],
                            "arguments": canonical_json_bytes(
                                call.get("args", {})
                            ).decode("utf-8"),
                        }
                    )
            elif kind == "tool_result":
                payload = item.payload
                if item.tool_result_evidence is None and (not isinstance(payload, Mapping) or not payload.get("tool_call_id")):
                    raise ValueError(
                        f"source-mismatch: native tool_result: {item.item_id}"
                    )
                raw_call_id = item.tool_result_evidence.tool_call_id if item.tool_result_evidence is not None else payload["tool_call_id"]
                output = responses_tool_output(
                    payload.get("content", payload) if isinstance(payload, Mapping) else payload,
                    image_input=image_input,
                )
                inputs.append(
                    {
                        "type": "function_call_output",
                        "call_id": provider_tool_call_id(
                            item.projection_identity, raw_call_id
                        ),
                        "output": output,
                    }
                )
            elif kind == "compaction_summary":
                inputs.append({"role": "user", "content": _text_blocks(item.summary_text, role="user")})
            elif kind in {"runtime_notice", "task_input"}:
                if item.wire_role != "user":
                    raise ValueError(
                        f"source-mismatch: native {kind} 必须投影为 user: {item.item_id}"
                    )
                payload = task_input_notice(item.payload) if kind == "task_input" else item.payload
                if attachment_projector is not None:
                    payload = attachment_projector(payload)
                content = project_user_request_content(
                    project_runtime_notice_content(payload),
                    target_format="responses", image_input=image_input, omitted_required=omitted_required,
                )
                if isinstance(content, str):
                    content = _text_blocks(content, role="user")
                if kind == "task_input" and not any(
                    block.get("type") == "input_text" and str(block.get("text", "")).strip()
                    for block in content
                ):
                    raise ValueError(f"source-mismatch: native task_input 缺少模型正文: {item.item_id}")
                if content:
                    inputs.append({"role": "user", "content": content})
            else:
                # Responses 对受保护 reasoning/扩展不承诺跨 provider 回放。
                # 不复制密文或伪造空正文；明确记录未发送的来源与能力损失。
                losses.append(f"{item.item_id}:{kind}/{item.payload_kind}")
        wire_sources.extend(
            {
                "input_index": index,
                "plan_ordinal": entry.plan_ordinal,
                "ref_id": ref.ref_id,
            }
            for index in range(start, len(inputs))
        )
    if projected_prefix is not None:
        for source in wire_sources:
            source["input_index"] += len(projected_prefix.inputs)
            source["plan_ordinal"] += projected_prefix.selection_count
    return messages, {
        "request": {"input": inputs, "tools": tools},
        "wire_sources": wire_sources,
        "losses": losses,
    }


__all__ = ["project_native_context"]
