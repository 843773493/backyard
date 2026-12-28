"""LangChain 消息与 canonical item 的唯一适配器。

存储层只依赖 ``MessageCodec`` 端口；本模块是 checkpoint/integration 边界，
负责把 LangChain 的临时消息 view 转成 domain item，或从 item 恢复临时消息。
它不写 JSONL/SQLite，也不拥有 canonical payload。
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from functools import cache

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
    message_to_dict,
    messages_from_dict,
)

from app.agents.tool_result_text import tool_output_status
from app.domain.itemized.enums import (
    CanonicalItemStatus,
    PayloadKind,
    SemanticKind,
    TurnScope,
)
from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ItemProvenanceRelation,
    ItemSourceManifest,
    ProjectionPartRef,
)
from app.domain.itemized.identity.tool_call_identity import (
    provider_tool_call_id,
    scoped_tool_call_id,
)
from app.domain.itemized.records import (
    CanonicalItemRecord,
    InternalDisplayPart,
    InternalDisplayProvenance,
    RuntimeNoticePayload,
    user_input_payload,
)
from app.prompting.registry import (
    InternalDisplayPolicy,
    structured_prompt_registry,
)
from app.prompting.validation import internal_prompt_metadata, validate_internal_message
from app.schemas.internal_v2.mcp import McpInvocationReceipt
from app.services.infrastructure.rollout_context.checkpoint.codec.groups import (
    expand_message,
    message_projection_id,
    restore_group_manifests,
    validate_group,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    CANONICAL_GROUP_FIELD,
    TOOL_BINDING_FIELD,
    TOOL_BINDING_KEYS,
    message_annotations,
    project_annotations,
)
from app.services.infrastructure.rollout_context.storage.primitives import MessageCodec
from app.services.mapping.agent_content_mapper import stream_chunk_token_usage
from app.services.mapping.itemized.canonical_langchain import (
    project_compaction_summary,
    project_runtime_notice,
    project_summary_source,
    project_tool_result,
)
from app.services.mapping.itemized.provider_history import (
    canonical_reasoning_projection,
)
from app.services.mapping.itemized.provider_history import (
    visible_text as provider_visible_text,
)


def _message_content_value(value: object) -> object:
    if isinstance(value, Mapping):
        return [dict(value)]
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, (str, list)):
        return value
    return str(value)


def _stringify_content(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        block_type = value.get("type")
        if block_type in {"text", "output_text", "input_text"} and isinstance(
            value.get("text"), str
        ):
            return str(value["text"])
        return ""
    if isinstance(value, list):
        return "".join(
            part for part in (_stringify_content(item) for item in value) if part
        )
    return ""


def _internal_display_provenance(
    response_metadata: Mapping[str, object],
) -> InternalDisplayProvenance:
    raw = response_metadata.get("internal_display_provenance")
    nested = response_metadata.get("message_metadata")
    nested_value = (
        nested.get("internal_display_provenance")
        if isinstance(nested, Mapping)
        else None
    )
    if raw is not None and nested_value is not None and raw != nested_value:
        raise ValueError("internal display provenance 在顶层与 message_metadata 中冲突")
    value = raw if raw is not None else nested_value
    if value is None:
        return InternalDisplayProvenance()
    return InternalDisplayProvenance.from_dict(value)


def runtime_notice_payload(
    prompt: object,
    response_metadata: Mapping[str, object],
) -> RuntimeNoticePayload | None:
    metadata = internal_prompt_metadata(response_metadata)
    if metadata is None:
        return None
    if not isinstance(prompt, str):
        raise TypeError("内部结构消息 content 必须是字符串")
    validate_internal_message(prompt, response_metadata)
    kind = metadata.get("structured_prompt_kind")
    if not isinstance(kind, str):
        raise TypeError("内部结构消息 structured_prompt_kind 必须是字符串")
    kind_spec = structured_prompt_registry.internal_message_kind(kind)
    raw_attachments = response_metadata.get("attachments", [])
    raw_blocks = response_metadata.get("attachment_blocks", [])
    if not isinstance(raw_attachments, list) or not isinstance(raw_blocks, list):
        raise TypeError("内部结构消息附件及生成块必须是 array")
    if kind_spec.display_policy != InternalDisplayPolicy.explicit and not raw_attachments:
        return None
    display_kind = kind_spec.display_kind
    display_text = metadata.get("display_content")
    explicit = kind_spec.display_policy == InternalDisplayPolicy.explicit
    if explicit and (display_kind is None or not isinstance(display_text, str)):
        raise ValueError(f"显式展示内部消息 kind={kind} 缺少 typed display")
    return RuntimeNoticePayload(
        prompt=prompt,
        display_part=InternalDisplayPart(
            kind=display_kind,
            text=display_text,
            provenance=_internal_display_provenance(response_metadata),
        ) if explicit else None,
        attachments=tuple({key: value for key, value in attachment.items() if value is not None}
                          for attachment in raw_attachments),
        attachment_blocks=tuple(raw_blocks),
    )


class LangChainMessageCodec:
    """LangChain 专用 codec；其输出永远是临时 projection。"""

    @staticmethod
    def _metadata(message: object) -> Mapping[str, object]:
        value = getattr(message, "response_metadata", {})
        return value if isinstance(value, Mapping) else {}

    @classmethod
    def _message_metadata(cls, message: object) -> Mapping[str, object]:
        value = cls._metadata(message).get("message_metadata")
        return value if isinstance(value, Mapping) else {}

    def message_role(self, message: object) -> str:
        if isinstance(message, HumanMessage):
            return "user"
        if isinstance(message, ToolMessage):
            return "tool"
        if isinstance(message, AIMessage):
            return "assistant"
        raise TypeError(f"rollout 不支持的消息类型: {type(message).__name__}")

    def to_dict(self, message: object) -> dict[str, object]:
        if not isinstance(message, BaseMessage):
            raise TypeError("消息 codec 只接受 LangChain BaseMessage")
        return message_to_dict(message)

    def is_internal(self, message: object) -> bool:
        return bool(
            self._metadata(message).get("internal") is True
            or self._message_metadata(message).get("internal") is True
        )

    def message_id(self, message: object, index: int) -> str:
        value = getattr(message, "id", None)
        if isinstance(value, str) and value:
            return value
        raw = self._metadata(message).get("message_id")
        if isinstance(raw, str) and raw:
            return raw
        digest = hashlib.sha256(
            canonical_json_bytes({"index": index, "message": self.to_dict(message)})
        ).hexdigest()[:32]
        return f"generated-{digest}"

    def turn_id(self, message: object, current: str | None, message_id: str) -> str:
        metadata = self._message_metadata(message)
        for value in (
            metadata.get("turn_id"),
            self._metadata(message).get("turn_id"),
        ):
            if isinstance(value, str) and value:
                return value
        if self.is_internal(message):
            return f"internal-{hashlib.sha256(message_id.encode()).hexdigest()[:24]}"
        if isinstance(message, HumanMessage):
            return f"turn-{hashlib.sha256(message_id.encode()).hexdigest()[:24]}"
        return (
            current
            or f"internal-{hashlib.sha256(message_id.encode()).hexdigest()[:24]}"
        )

    def tool_call_ids(self, message: object) -> tuple[str | None, ...]:
        """只取声明身份；缺失 ID 的声明仍占位，交实际正文解析报告错误。"""
        if not isinstance(message, BaseMessage):
            raise TypeError("消息 codec 只接受 LangChain BaseMessage")
        # 筛选与归属只消费 ID，不能为此反复复制可能很大的 args；
        # 完整参数由 items_for_message 在生成 canonical 正文时统一解析。
        data = message.model_dump(include={"tool_calls": {"__all__": {"id", "tool_call_id"}}})
        calls = data.get("tool_calls")
        return tuple(
            call_id if isinstance(call_id := call.get("id") or call.get("tool_call_id"), str) else None
            for call in calls if isinstance(call, Mapping)
        ) if isinstance(calls, list) else ()

    def model_call_id(self, message: object) -> str | None:
        """从消息自身的持久 identity 读取所属模型调用。"""
        metadata = self._metadata(message)
        resolved: str | None = None
        for field, value in (
            ("response_metadata.model_call_id", metadata.get("model_call_id")),
            (
                "message_metadata.model_call_id",
                self._message_metadata(message).get("model_call_id"),
            ),
        ):
            if value is None:
                continue
            if not isinstance(value, str) or not value:
                raise ValueError(f"{field} 必须是非空字符串或 None: {value!r}")
            if resolved is not None and value != resolved:
                raise ValueError(
                    "checkpoint message model_call_id 身份不一致: "
                    f"message_id={getattr(message, 'id', None)!r}, "
                    f"model_call_id={resolved!r}, {field}={value!r}"
                )
            resolved = value
        if resolved is not None:
            return resolved
        message_id = getattr(message, "id", None)
        if isinstance(message_id, str) and message_id.startswith("lc_run--"):
            return message_id.removeprefix("lc_run--") or None
        return None

    def _declared_tool_ids(self, message: object, identity: ItemProjectionIdentity) -> frozenset[str]:
        return frozenset(
            provider_tool_call_id(identity, call_id)
            for call_id in self.tool_call_ids(message) if call_id is not None
        )

    def tool_message_model_call_resolver(
        self, messages: Sequence[object],
    ) -> Callable[[int], str | None]:
        """同一次消息消费共享前缀索引，保留最近声明、显式身份及懒报错边界。"""
        @cache
        def model_call(index: int) -> str | None:
            return self.model_call_id(messages[index])

        declarations: dict[int, tuple[int, ItemProjectionIdentity, frozenset[str]] | None] = {}

        def preceding(index: int) -> tuple[int, ItemProjectionIdentity, frozenset[str]] | None:
            visited = []
            while index >= 0 and index not in declarations:
                model_call_id = model_call(index)
                if model_call_id is not None:
                    identity = ItemProjectionIdentity(model_call_id=model_call_id)
                    call_ids = self._declared_tool_ids(messages[index], identity)
                    if call_ids:
                        declarations[index] = (index, identity, call_ids)
                        break
                visited.append(index)
                index -= 1
            declaration = declarations.get(index)
            # 只跨过实际核对过且没有声明的消息。并行结果不再反复扫前面所有结果，
            # 未经过的旧消息仍不预检，最近匹配之前的损坏不会被提前暴露。
            for position in visited:
                declarations[position] = declaration
            return declaration

        def resolve(index: int) -> str | None:
            direct = model_call(index)
            if direct is not None:
                return direct
            tool_call_id = getattr(messages[index], "tool_call_id", None)
            if not isinstance(tool_call_id, str) or not tool_call_id:
                return None
            declaration = preceding(index - 1)
            while declaration is not None:
                position, identity, call_ids = declaration
                if provider_tool_call_id(identity, tool_call_id) in call_ids:
                    return identity.model_call_id
                declaration = preceding(position - 1)
            return None

        return resolve

    def _reverse_graph_group(
        self, messages: Sequence[object], *, checkpoint: bool,
    ) -> Iterator[BaseMessage]:
        """只沿当前组逆读。同次调用可分多条相邻消息声明工具，不能借用更早调用。"""
        source = None
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if source is not None:
                if not isinstance(message, AIMessage) or not message.tool_calls or self.model_call_id(message) != source:
                    return
                yield message
                continue
            # 首次保存完整 Turn 时，同一快照可在工具结果之后带最终回复。
            if checkpoint and index == len(messages) - 1 and isinstance(message, AIMessage) and not message.tool_calls:
                continue
            if not isinstance(message, BaseMessage):
                raise TypeError("图消息必须是 LangChain BaseMessage")
            yield message
            if isinstance(message, AIMessage):
                source = self.model_call_id(message) if message.tool_calls else None
                if source is None:
                    return
            elif isinstance(message, HumanMessage) and not self.is_internal(message):
                return

    def latest_graph_group(self, messages: Sequence[object]) -> list[BaseMessage]:
        """图节点只提交末组。已闭合的前缀由 Saver 按当前视图选取。"""
        group = list(self._reverse_graph_group(messages, checkpoint=False))
        group.reverse()
        return group

    def latest_tool_results(
        self, messages: Sequence[object], *, checkpoint: bool = False,
    ) -> dict[str, tuple[ToolMessage, str | None]]:
        """图必须闭合当前工具组才能再次请求。只核对此组，不跨声明借用旧调用的身份。"""
        group = self._reverse_graph_group(messages, checkpoint=checkpoint)
        pending = []
        source = None
        declared: set[str] = set()
        for message in group:
            if isinstance(message, ToolMessage):
                pending.append(message)
            elif isinstance(message, AIMessage):
                source = self.model_call_id(message)
                if source is not None:
                    declared.update(self._declared_tool_ids(message, ItemProjectionIdentity(model_call_id=source)))
                break
        if not pending:
            return {}
        results: dict[str, tuple[ToolMessage, str | None]] = {}
        for message in reversed(pending):
            model_call_id = self.model_call_id(message) or source
            identity = ItemProjectionIdentity(model_call_id=model_call_id)
            raw = provider_tool_call_id(identity, message.tool_call_id)
            if source is not None and model_call_id == source and raw not in declared:
                for sibling in group:
                    declared.update(self._declared_tool_ids(sibling, identity))
                    if raw in declared:
                        break
            if source is not None and (model_call_id != source or raw not in declared):
                raise RuntimeError(f"source-mismatch: 工具结果与当前模型调用声明不一致: {message.tool_call_id}")
            key = scoped_tool_call_id(model_call_id, raw) if model_call_id is not None else raw
            previous, _ = results.setdefault(key, (message, model_call_id))
            if previous is not message and (
                previous.content != message.content or previous.status != message.status
                or previous.artifact != message.artifact or previous.name != message.name
            ):
                raise RuntimeError(f"source-mismatch: 同一工具调用的结果冲突: {key}")
        return results

    def items_for_message(
        self,
        message: object,
        *,
        item_sequence: int,
        message_id: str,
        turn_id: str | None,
        execution_id: str | None = None,
        timestamp: str,
        model_call_id: str | None = None,
        canonical_items: Sequence[CanonicalItemRecord] = (),
    ) -> tuple[CanonicalItemRecord, ...]:
        """timestamp 是消息 canonical 业务 UTC 时刻；fork 保留源 item.created_at。

        canonical_items 只接受 locator 读出的完整已存消息组，仅复用 item_id/
        message_group_id；正文与 typed 元数据重新解析，调用方完整比较后引用原组。
        空序列走新身份，候选 item_sequence 不改变已存组的索引或写入坐标。
        """
        if turn_id is not None and (not isinstance(turn_id, str) or not turn_id):
            raise ValueError("items_for_message.turn_id 必须是非空字符串或 None")
        if execution_id is not None and (
            not isinstance(execution_id, str) or not execution_id
        ):
            raise ValueError("items_for_message.execution_id 必须是非空字符串或 None")
        if turn_id is None and execution_id is None:
            raise ValueError(
                "Turn-less canonical message 必须带 admission 的 execution_id"
            )
        message_model_call_id = self.model_call_id(message)
        if model_call_id is None:
            model_call_id = message_model_call_id
        elif message_model_call_id is not None and model_call_id != message_model_call_id:
            raise ValueError(
                "items_for_message.model_call_id 与消息自身身份不一致: "
                f"message_id={message_id!r}, caller={model_call_id!r}, "
                f"message={message_model_call_id!r}"
            )
        if not isinstance(message, BaseMessage):
            raise TypeError("消息 codec 只接受 LangChain BaseMessage")
        # 复用前直接检查旧组的完整性、顺序和来源，无需为校验构造整条消息投影。
        if canonical_items:
            anchor = validate_group(canonical_items)
            if anchor.semantic_kind == SemanticKind.TASK_INPUT or (
                anchor.semantic_kind == SemanticKind.RUNTIME_NOTICE and anchor.turn_scope == TurnScope.TURN_MEMBER
            ):
                frozen = project_runtime_notice(anchor)
                if (not isinstance(message, HumanMessage) or frozen.id != message_id or anchor.turn_id != turn_id
                        or message.content != frozen.content):
                    raise ValueError("checkpoint 不得改写原任务输入或协作补充")
                return tuple(canonical_items)
        # 这里只适配正文；typed 身份和 annotations 已从 metadata 单独读取，
        # 不再序列化整份 metadata、artifact 和其它未消费字段。
        data_mapping = message.model_dump(include={"content", "tool_calls", "invalid_tool_calls", "tool_call_id", "name"})
        raw_tool_calls = data_mapping.get("tool_calls")
        tool_calls = [call for call in raw_tool_calls if isinstance(call, Mapping)] if isinstance(raw_tool_calls, list) else []
        if canonical_items and canonical_items[-1].semantic_kind == SemanticKind.COMPACTION_SUMMARY:
            stored = canonical_items[-1]
            if (len(canonical_items) != 1 or not isinstance(message, HumanMessage)
                or turn_id != stored.turn_id or message_id != message_projection_id(stored)
                or execution_id != stored.producer_ref.get("invocation_id")):
                raise ValueError("compaction summary 必须复用同一执行归属的唯一 canonical 来源")
            metadata = self._metadata(message)
            if metadata.get("compaction_summary") is not True or metadata.get("internal") is not True:
                raise ValueError("compaction summary 缺少真实 typed 消息标记")
            raw_relations = metadata.get("provenance_relations", [])
            if not isinstance(raw_relations, list) or tuple(ItemProvenanceRelation.from_dict(entry) for entry in raw_relations) != stored.provenance_relations:
                raise ValueError("compaction summary 的来源关系发生变化")
            if data_mapping.get("content") != stored.summary_text:
                raise ValueError("compaction summary 不得改写已确认的派生正文")
            return (stored,)
        role = self.message_role(message)
        internal = self.is_internal(message)
        content = data_mapping.get("content")
        response_metadata = self._metadata(message)
        item_status = CanonicalItemStatus.COMPLETED
        display_payload = (
            runtime_notice_payload(content, response_metadata)
            if (
                isinstance(message, HumanMessage)
                and internal_prompt_metadata(response_metadata) is not None
            )
            else None
        )
        nested_metadata = response_metadata.get("message_metadata")
        nested_metadata = (
            nested_metadata if isinstance(nested_metadata, Mapping) else {}
        )
        phase = response_metadata.get("phase", nested_metadata.get("phase"))
        refs = response_metadata.get(
            "content_part_refs", nested_metadata.get("content_part_refs", [])
        )
        if not isinstance(refs, list):
            raise TypeError("checkpoint content_part_refs 必须是有序 array")
        identity = ItemProjectionIdentity(
            projection_message_id=message_id,
            model_call_id=model_call_id,
            phase=phase,
            completion_reason=response_metadata.get(
                "completion_reason", nested_metadata.get("completion_reason")
            ),
            content_part_refs=tuple(ProjectionPartRef.from_dict(ref) for ref in refs),
        )
        raw_relations = response_metadata.get("provenance_relations", [])
        if not isinstance(raw_relations, list):
            raise TypeError("checkpoint provenance_relations 必须是有序 typed array")
        relations = tuple(
            ItemProvenanceRelation.from_dict(entry) for entry in raw_relations
        )
        # 完整 AIMessage 已合并最终 usage 帧；空回复及工具调用沿同一 canonical 写入。
        # 不从流式正文 delta 推测用量，也不把末次调用的统计当作整轮累计。
        if isinstance(message, AIMessage) and message.usage_metadata is not None and model_call_id is not None:
            usage = stream_chunk_token_usage(message)
            response_metadata = {**response_metadata,
                "model_token_usage": usage.total_tokens,
                "token_usage": usage.model_dump(mode="json"),
            }
        extensions = message_annotations(response_metadata)
        if role == "user" and not internal:
            content = user_input_payload(content, response_metadata.get("attachments"))
        internal_notice = (
            internal
            and isinstance(message, HumanMessage)
            and (turn_id is None or display_payload is not None)
        )
        if internal_notice:
            semantic_kind = SemanticKind.RUNTIME_NOTICE
            if display_payload is not None:
                if execution_id is None:
                    raise ValueError(
                        "显式 internal display notice 必须绑定 admission execution_id"
                    )
                payload_kind = PayloadKind.STRUCTURED_CONTENT
                payload = display_payload.to_dict()
            else:
                payload_kind = PayloadKind.TEXT
                payload = _stringify_content(content)
            item_turn_id: str | None = None
            turn_scope: str | None = TurnScope.PENDING_NEXT_TURN
        elif isinstance(message, HumanMessage):
            semantic_kind = SemanticKind.USER_INPUT
            if turn_id is None:
                raise ValueError("user_input 必须带已接受的 turn_id")
            payload_kind = (
                PayloadKind.TEXT
                if isinstance(content, str)
                else PayloadKind.STRUCTURED_CONTENT
            )
            payload = content
            item_turn_id = turn_id
            # 已接受补充输入复用原非 root 归属，不能按 user wire role 重建为 root。
            turn_scope = canonical_items[-1].turn_scope if canonical_items else TurnScope.TURN_ROOT
        elif isinstance(message, ToolMessage):
            semantic_kind = SemanticKind.TOOL_RESULT
            payload_kind = PayloadKind.TOOL_RESULT
            tool_call_id = data_mapping.get("tool_call_id")
            if not isinstance(tool_call_id, str) or not tool_call_id:
                raise ValueError("ToolMessage 缺少真实 tool_call_id")
            unknown_receipt = McpInvocationReceipt.from_artifact(message.artifact)
            tool_outcome = response_metadata.get(
                "tool_outcome", "unknown" if unknown_receipt is not None
                else "success" if tool_output_status(message) == "success" else "failure",
            )
            confirmed = response_metadata.get("execution_confirmed", tool_outcome != "unknown")
            if unknown_receipt is not None and (tool_outcome != "unknown" or confirmed):
                raise ValueError("MCP 结果未知回执与 checkpoint 终态 metadata 冲突")
            item_status = response_metadata.get("canonical_item_status", CanonicalItemStatus.COMPLETED)
            payload = {
                "tool_call_id": tool_call_id,
                "result_id": message_id,
                "name": str(data_mapping.get("name") or "tool"),
                "content": data_mapping.get("content"),
                "tool_outcome": tool_outcome,
                "execution_confirmed": confirmed,
                **({"artifact": message.artifact} if message.artifact is not None else {}),
            }
            item_turn_id = turn_id
            turn_scope = TurnScope.TURN_MEMBER if turn_id is not None else None
        elif tool_calls:
            semantic_kind = SemanticKind.TOOL_CALL
            payload_kind = PayloadKind.TOOL_CALL
            payload = {
                "tool_calls": [dict(tool_calls[-1])]
            }
            item_turn_id = turn_id
            turn_scope = TurnScope.TURN_MEMBER if turn_id is not None else None
        else:
            semantic_kind = SemanticKind.ASSISTANT_OUTPUT
            payload_kind = PayloadKind.TEXT if isinstance(content, str) else PayloadKind.STRUCTURED_CONTENT
            payload = content
            item_turn_id = turn_id
            turn_scope = TurnScope.TURN_MEMBER if turn_id is not None else None
        invocation_id = execution_id if execution_id is not None else turn_id
        producer_kind = (
            "user"
            if semantic_kind == SemanticKind.USER_INPUT
            else "runtime"
            if internal
            else "provider"
        )
        primary = CanonicalItemRecord.create(
            item_sequence=item_sequence,
            item_id=canonical_items[-1].item_id if canonical_items else f"item-{message_id}",
            semantic_kind=semantic_kind,
            payload_kind=payload_kind,
            status=item_status,
            producer_ref={
                "producer_kind": producer_kind,
                "producer_id": message_id,
                **(
                    {"invocation_id": invocation_id}
                    if invocation_id is not None
                    else {}
                ),
            },
            payload=payload,
            created_at=timestamp,
            extensions=extensions,
            projection_identity=identity,
            source_manifest=ItemSourceManifest(
                response_metadata["context_revision"], "public", "public"
            )
            if response_metadata.get("context_revision") is not None
            else None,
            provenance_relations=relations,
            turn_id=item_turn_id,
            turn_scope=turn_scope,
            message_group_id=canonical_items[-1].message_group_id if canonical_items else f"message-{message_id}",
            wire_role=role,
        )
        group = expand_message(primary, data_mapping.get("content", ""), tool_calls=tool_calls,
                               invalid_tool_calls=data_mapping.get("invalid_tool_calls") or [])
        if canonical_items and len(group) == len(canonical_items):
            # 坐标相同就复用已构造的候选；无变化的 replace 仍会重新校验、摘要整份正文。
            group = tuple(
                item if (item.item_id, item.message_group_id) == (stored.item_id, stored.message_group_id)
                else replace(item, item_id=stored.item_id, message_group_id=stored.message_group_id)
                for item, stored in zip(group, canonical_items, strict=True)
            )
        return restore_group_manifests(group, response_metadata)

    def project_message(
        self,
        items: Sequence[CanonicalItemRecord],
    ) -> dict[str, object]:
        item = validate_group(items)
        message_id = message_projection_id(item)
        if item.semantic_kind == SemanticKind.USER_INPUT:
            message: BaseMessage = HumanMessage(
                content=_message_content_value(
                    item.payload.get("content", item.payload)
                    if isinstance(item.payload, Mapping)
                    and "attachments" in item.payload
                    else item.payload
                ),
                id=message_id,
            )
        elif item.semantic_kind == SemanticKind.COMPACTION_SUMMARY:
            message = project_compaction_summary(item)
        elif item.semantic_kind in {SemanticKind.RUNTIME_NOTICE, SemanticKind.TASK_INPUT}:
            message = project_runtime_notice(item).model_copy(update={"id": message_id})
        elif item.semantic_kind == SemanticKind.TOOL_RESULT:
            message = project_tool_result(item).model_copy(update={"id": message_id})
        else:
            message = project_summary_source(items).model_copy(update={"id": message_id})
        projected = self.to_dict(message)
        data = projected.get("data")
        if not isinstance(data, Mapping):
            raise TypeError(f"message projection data 必须是 object: {item.item_id}")
        response = data.get("response_metadata")
        merged = dict(response) if isinstance(response, Mapping) else {}
        merged.update(project_annotations(item))
        if item.semantic_kind in {SemanticKind.RUNTIME_NOTICE, SemanticKind.TASK_INPUT}:
            merged["internal"] = True
            merged["message_metadata"] = {
                **merged.get("message_metadata", {}),
                "internal": True,
            }
        if item.source_manifest is not None:
            merged["context_revision"] = item.source_manifest.source_revision
        if item.projection_identity is not None:
            identity = item.projection_identity
            if identity.completion_reason is not None:
                merged["completion_reason"] = identity.completion_reason
            if identity.phase is not None:
                merged["phase"] = identity.phase
            if identity.model_call_id is not None:
                merged["model_call_id"] = identity.model_call_id
            if identity.content_part_refs:
                merged["content_part_refs"] = [
                    ref.to_dict() for ref in identity.content_part_refs
                ]
        merged["provenance_relations"] = [
            relation.to_dict() for relation in item.provenance_relations
        ]
        manifests = []
        for member in items:
            manifest = {"item_id": member.item_id, **member.projection_manifest()}
            if (
                member.semantic_kind in TOOL_BINDING_KEYS
                and isinstance(member.payload, Mapping)
                and "tool_calls" not in member.payload
            ):
                # 保留调用/结果 carrier 的生命周期 ID，不复制 name/args/content 正文。
                manifest[TOOL_BINDING_FIELD] = {
                    key: member.payload[key] for key in TOOL_BINDING_KEYS[member.semantic_kind] if key in member.payload
                }
            manifests.append(manifest)
        merged[CANONICAL_GROUP_FIELD] = manifests
        if isinstance(item.payload, Mapping) and isinstance(
            item.payload.get("attachments"), list
        ):
            merged["attachments"] = [
                dict(attachment) for attachment in item.payload["attachments"]
            ]
        if merged:
            projected["data"] = {**data, "response_metadata": merged}
        return projected

    def visible_text(self, message: Mapping[str, object]) -> str:
        data = message.get("data")
        content = data.get("content") if isinstance(data, Mapping) else None
        return (provider_visible_text(content) or _stringify_content(content))[
            : 64 * 1024
        ]

    def reasoning_rows(self, items: Sequence[CanonicalItemRecord]) -> list[dict[str, object]]:
        return [
            canonical_reasoning_projection(item)
            for item in items if item.semantic_kind == SemanticKind.REASONING
        ]

    def from_dict(self, value: object) -> object:
        if not isinstance(value, dict):
            raise TypeError("rollout message 必须是对象")
        return messages_from_dict([value])[0]


__all__ = ["LangChainMessageCodec", "MessageCodec"]
