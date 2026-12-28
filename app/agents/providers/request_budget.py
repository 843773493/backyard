"""估算最终 wire 的实际输入；不重新组装消息、不读取媒体或调用 Provider。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from langchain_core.messages import SystemMessage
from langchain_core.messages.utils import count_tokens_approximately

from app.agents.provider_api_mode import ApiProtocol
from app.agents.providers.request_parameters import output_token_reservation
from app.domain.context_compaction import (
    InputTokenEstimate,
    ModelCapacity,
    estimate_utf8_text_tokens,
)
from app.domain.itemized.hashing import sha256_jcs

if TYPE_CHECKING:
    from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
    from app.domain.itemized.epoch.prefix_epoch import ParentAssemblyRef

# 三种协议实际携带模型输入的字段；model、stream、输出长度等不是输入正文。
_INPUT_FIELDS = frozenset({
    "messages", "input", "instructions", "system", "tools", "tool_choice",
    "response_format", "output_format", "text",
})
_OPAQUE_BLOCKS = frozenset({
    "image", "image_url", "input_image", "input_audio", "audio", "video",
    "input_video", "file", "input_file", "item_reference",
    "redacted_thinking",
})


def sealed_canonical_token_evidence(
    snapshot: ContextAssemblySnapshot, *, excluded_item_ids: frozenset[str],
    previous_prefix: tuple[ParentAssemblyRef, int] | None = None,
) -> dict[str, int] | None:
    """从既有 seal 提取可比较的 canonical 投影及文本估算，不读历史正文。

    身份保留 Provider profile、来源 Item 及实际封存投影，忽略采用后会改变的
    ordinal。数值沿用已持久化的压缩收益估算口径。
    无 seal、不可解释投影或媒体未知时整体报告 unknown，不能把未知当零。
    """
    binding = snapshot.seal_binding
    if binding is None:
        return None
    evidence: dict[str, int] = {}
    prefix = binding.prefix
    # 仅跳过本任务已经计量且由 seal 确认逐字节继承的前缀；换代、断链与采用后重新观察。
    start = 0
    if previous_prefix is not None:
        previous, count = previous_prefix
        if previous in (prefix.parent, prefix.state.parent):
            start = count
    for frame in prefix.state.frames[start:]:
        if any(ref.ref_type != "canonical_item" for ref in frame.item_refs):
            continue
        content = frame.content
        if not isinstance(content, Mapping):
            return None
        item_ids = content.get("item_ids")
        message = content.get("message")
        if not isinstance(item_ids, list) or not all(isinstance(item, str) for item in item_ids):
            return None
        if excluded_item_ids.intersection(item_ids):
            continue
        data = message.get("data") if isinstance(message, Mapping) else None
        if not isinstance(data, Mapping):
            return None
        rendered, unknown = _render_visible_input({"messages": [{
            "role": frame.role,
            **{key: data[key] for key in ("content", "tool_calls", "tool_call_id", "name") if key in data},
        }]})
        if unknown:
            return None
        projection_hash = sha256_jcs({
            "schema": "compaction-canonical-projection:v1",
            "provider_profile": frame.provider_profile,
            "role": frame.role,
            "payload_kind": frame.payload_kind,
            "content": content,
        })
        # 历史压缩收益的诊断口径已持久化，保持其字符估算定义。
        evidence[projection_hash] = count_tokens_approximately([SystemMessage(content=rendered)])
    return evidence


def request_capacity(
    profile: Mapping[str, object], parameters: Mapping[str, object], *,
    protocol: ApiProtocol, summary: bool = False,
) -> ModelCapacity:
    """请求输出参数和摘要内部规划分开；未知上限不能由上下文窗口推导。"""
    reservation = output_token_reservation(parameters, protocol=protocol)
    if summary and reservation is None:
        hard_limit = profile.get("max_output_tokens")
        if type(hard_limit) is int and hard_limit > 0:
            reservation = min(16384, hard_limit)
    return ModelCapacity(
        max_input_tokens=profile.get("max_input_tokens"), context_window=profile.get("context_window"),
        output_reservation_tokens=reservation,
    )


def _render_visible_input(
    wire_request: Mapping[str, object],
) -> tuple[str, tuple[str, ...]]:
    """保留工具参数和 schema；媒体与加密载荷不参与文本计数。"""
    unknown: set[str] = set()

    def visible(value: object) -> object:
        if isinstance(value, list):
            return [visible(item) for item in value]
        if not isinstance(value, Mapping):
            return value
        kind = value.get("type")
        if kind == "document":
            source = value.get("source")
            if isinstance(source, Mapping) and source.get("type") in {"text", "content"}:
                # Anthropic 的文本／内容文档已经在最终正文中；嵌套图片仍单独标未知。
                return {**value, "source": {key: visible(item) if key == "content" else item
                                           for key, item in source.items()}}
            unknown.add("document")
            # PDF／远端文档正文未知，标题和 context 仍是真实可见输入。
            return {key: item for key, item in value.items() if key != "source"}
        if isinstance(kind, str) and kind in _OPAQUE_BLOCKS:
            unknown.add(kind)
            return None
        # Responses reasoning 可同时带可见摘要与不可解释的加密载荷。
        if kind == "reasoning" and value.get("encrypted_content"):
            unknown.add("encrypted_reasoning")
        # thinking 签名只用于验真；加密载荷不能按编码字符估算语义 token。
        excluded = {"encrypted_content"} if kind == "reasoning" else {"signature"} if kind == "thinking" else set()
        # 只递归协议正文，不把工具参数／schema 中恰好名为 type 的业务值当媒体。
        return {key: visible(item) if key in {"content", "summary", "output"} else item
                for key, item in value.items() if key not in excluded}

    body = {key: (visible(value) if key in {"messages", "input", "system"} else value)
            for key, value in wire_request.items() if key in _INPUT_FIELDS}
    output_config = wire_request.get("output_config")
    if isinstance(output_config, Mapping) and "format" in output_config:
        body["output_config"] = {"format": output_config["format"]}
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")), tuple(sorted(unknown))


@dataclass(frozen=True, slots=True)
class ProjectedInputSize:
    """只记录冻结历史和工具数组括号内的字节数，不持有任何请求正文。"""

    history: int
    tools: int
    unknown: tuple[str, ...]

    @classmethod
    def measure(
        cls, wire: Mapping[str, object], *, field: str, offset: int,
        previous: ProjectedInputSize | None, start: int,
    ) -> tuple[ProjectedInputSize, InputTokenEstimate]:
        items = wire[field]
        assert isinstance(items, list)
        # 沿用完整估算的可见性规则。分段时先累计精确 UTF-8 字节，最后只向上取整一次。
        tail = items[offset + start:]
        rendered, unknown = _render_visible_input({"input": tail})
        history = len(rendered.encode()) - len(b'{"input":[]}')
        envelope = dict(wire)
        envelope[field] = items[:offset]
        if previous is not None:
            history += previous.history + int(bool(start and tail))
            unknown = tuple(sorted(set(unknown).union(previous.unknown)))
        tools = 0
        if "tools" in wire:
            envelope["tools"] = []
            if previous is not None:
                tools = previous.tools
            else:
                definitions, _ = _render_visible_input({"tools": wire["tools"]})
                tools = len(definitions.encode()) - len(b'{"tools":[]}')
        current, other = _render_visible_input(envelope)
        extra = history + tools + int(bool(offset and history))
        return cls(history, tools, unknown), InputTokenEstimate(
            known_tokens=estimate_utf8_text_tokens(current, additional_bytes=extra),
            unknown_parts=tuple(sorted(set(unknown).union(other))), source="utf8-approximate-final-wire:v1",
        )


def estimate_wire_input(wire_request: Mapping[str, object]) -> InputTokenEstimate:
    """按 UTF-8 字节估算最终输入，包含少量 JSON 结构开销。"""
    rendered, unknown = _render_visible_input(wire_request)
    return InputTokenEstimate(
        known_tokens=estimate_utf8_text_tokens(rendered),
        unknown_parts=unknown, source="utf8-approximate-final-wire:v1",
    )


def estimate_wire_input_suffix(
    wire_suffix: dict[str, object], *, input_tokens: int,
) -> InputTokenEstimate:
    """封存前缀已有 Provider 计数，只估算待追加的数组元素。"""
    estimate = estimate_wire_input(wire_suffix)
    empty = estimate_wire_input({field: [] for field in wire_suffix})
    return InputTokenEstimate(
        known_tokens=input_tokens + estimate.known_tokens - empty.known_tokens,
        unknown_parts=estimate.unknown_parts, source="provider-input+utf8-suffix:v1",
    )
