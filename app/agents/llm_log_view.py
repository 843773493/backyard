"""请求诊断只切取可展示的本地字段，不持有模型、工具、异常或 Graph。"""

from __future__ import annotations

import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import orjson
from backyard_plugin_sdk.failures import redact_failure_text
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from app.core.bounded_json import encode_bounded_json_value
from app.domain.itemized.hashing import freeze_item_value
from app.domain.itemized.identity.model_source import ModelSource

MAX_SECTION_BYTES = 256 * 1024
_TRUNCATED = "...[Backyard 已截断]"
_MEDIA = {"image", "image_url", "input_image", "output_image", "audio", "input_audio", "video", "file"}
_MESSAGE_DEFAULTS = {
    "id": None, "name": None, "tool_call_id": None, "tool_calls": (), "invalid_tool_calls": (),
    "status": None, "additional_kwargs": {}, "response_metadata": {}, "usage_metadata": None,
}
_EMPTY_ARRAY = freeze_item_value([])
_RESPONSE_LABELS = (
    "model_call_id", "model_name", "model_provider", "provider_id", "custom_llm_provider",
    "id", "model", "status", "finish_reason", "system_fingerprint",
)


def _additional_fields(message: BaseMessage) -> Iterator[tuple[str, Any]]:
    fields = vars(message)
    for key, default in _MESSAGE_DEFAULTS.items():
        # AIMessage 已把工具调用归一到正式字段。原始工具帧可能混入请求回显和鉴权头。
        if key == "additional_kwargs" and isinstance(message, AIMessage):
            continue
        value = fields.get(key)
        if value is not None and (default is None or value):
            yield key, value


@lru_cache(maxsize=128)
def _bound_properties(schema: type[BaseModel]) -> tuple[object, int, bool]:
    # 公开模型按工具绑定失效。只冻结一次有界展示值及其占用，不保留运行工具或闭包。
    view = LogView(32 * 1024)
    args = view.take(schema.model_json_schema().get("properties", {}))
    return freeze_item_value(args), view.retained, view.truncated


@dataclass(frozen=True, slots=True)
class _Message:
    kind: str
    content: object
    extra: dict[str, object] | None
    payload_size: int

    @property
    def retained(self) -> int:
        return self.payload_size + sys.getsizeof(self) + sys.getsizeof(self.payload_size)

    def matches(self, message: BaseMessage) -> bool:
        # 仅共享相同的不可变叶值。可变容器已与调用方分离，不能只按消息 ID 复用。
        if self.kind != message.type or self.content is not message.content:
            return False
        count = 0
        for key, value in _additional_fields(message):
            if self.extra is None or self.extra.get(key) is not value:
                return False
            count += 1
        return count == (len(self.extra) if self.extra else 0)

    def display(self) -> dict[str, object]:
        return {"type": self.kind, "content": self.content, **_MESSAGE_DEFAULTS, **(self.extra or {})}


@dataclass(frozen=True, slots=True)
class _BoundTool:
    name: str
    description: str
    schema: type[BaseModel]


class LogView:
    """只转移私有容器和不可变叶值，按持有内存限制遍历，编码另由日志写入者负责。"""

    def __init__(self, size: int) -> None:
        self.remaining = min(size, MAX_SECTION_BYTES)
        self.retained = 0
        self.truncated = False

    def _message(self, message: BaseMessage, previous: _Message | None = None) -> _Message:
        if previous is not None and previous.retained <= self.remaining and previous.matches(message):
            self.remaining -= previous.retained
            self.retained += previous.retained
            return previous
        # 保留不可变正文引用。只隔离确有值的附加字段，不为每条历史构造展示字典。
        before, remaining = self.retained, self.remaining
        kind, content = self.take(message.type), self.take(message.content)
        extra = None
        for key, value in _additional_fields(message):
            if self.remaining < 128:
                self.truncated = True
                break
            # SDK 会把请求和鉴权头混入消息附加字段，不能经本地视图重新采集。
            # 用量由标准 usage_metadata 和上游尝试的安全计数提供。
            if key == "response_metadata":
                metadata: dict[str, object] = {
                    name: redact_failure_text(label) for name in _RESPONSE_LABELS
                    if isinstance(label := value.get(name), str) and len(label) <= 256
                }
                source = ModelSource.validated_fields(value.get("model_source"))
                if source is not None:
                    metadata["model_source"] = source
                value = metadata
            if not value and _MESSAGE_DEFAULTS[key] is not None:
                continue
            if extra is None:
                extra = {}
            extra[key] = self.take(value)
        result = _Message(kind, content, extra, self.retained - before + (sys.getsizeof(extra) if extra else 0))
        self.retained = before + result.retained
        self.remaining = remaining - result.retained
        return result

    def request(
        self, fields: dict[str, Any], messages: Sequence[BaseMessage], system: BaseMessage | None,
        tools: Sequence[BaseTool | dict[str, Any]], *, previous: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = self.section(fields)
        prior = previous or {}
        old = prior.get("messages", {})
        history = {}
        for index in reversed(range(len(messages))):
            if self.remaining < 128:
                self.truncated = True
                break
            history[index] = self._message(messages[index], old.get(index))
            self.retained += sys.getsizeof(index)
        self.retained += sys.getsizeof(history)
        result["messages"] = history
        if self.remaining >= 128:
            result["system_message"] = self._message(system, prior.get("system_message")) if system is not None else None
        elif system is not None:
            self.truncated = True
        if self.remaining >= 128:
            result["tools"] = self.take(tools or None)
        elif tools:
            self.truncated = True
        if self.truncated:
            result["__backyard_truncated__"] = True
        return result

    def take(self, value: Any) -> Any:
        if self.remaining < 128:
            self.truncated = True
            return _TRUNCATED
        # 上游资源引用大多是字符串，叶值不必逐项探测 SDK 模型和容器类型。
        if (is_text := isinstance(value, str)) or type(value) in (int, float, bool, type(None)):
            size = sys.getsizeof(value)
            if is_text and value.startswith("data:") and ";base64," in value[:128]:
                value = "[媒体数据已省略]"
                size = sys.getsizeof(value)
            elif is_text and size > self.remaining:
                value = value[:max(0, (self.remaining - 128) // 4)] + _TRUNCATED
                self.truncated = True
                size = sys.getsizeof(value)
            self.remaining -= size
            self.retained += size
            return value
        if type(value) in (list, tuple):
            # 资源导航常带空集合。共享冻结空值，额度仍逐项计算。
            if not value:
                self.remaining -= 64
                self.retained += sys.getsizeof(_EMPTY_ARRAY)
                return _EMPTY_ARRAY
        elif type(value) is not dict and isinstance(value, BaseModel):
            if isinstance(value, BaseMessage):
                message = self._message(value).display()
                self.retained += sys.getsizeof(message)
                return message
            if isinstance(value, BaseTool):
                schema = value.tool_call_schema
                if isinstance(schema, dict):
                    # 字典参数可被调用方原地修改，不能跨调用共享。
                    return self.take({"type": "tool", "name": value.name, "description": value.description,
                                      "args": schema.get("properties", {})})
                tool = _BoundTool(self.take(value.name), self.take(value.description), schema)
                size = sys.getsizeof(tool) + sys.getsizeof(schema)
                self.remaining -= size
                self.retained += size
                return tool
            value = vars(value)
        if type(value) is dict or isinstance(value, Mapping):
            if isinstance(value.get("type"), str) and value["type"] in _MEDIA:
                value = {key: value[key] for key in ("type", "mime_type", "media_type", "width", "height", "size_bytes")
                         if isinstance(value.get(key), (str, int))}
            result: dict[str, Any] = {}
            self.remaining -= 64
            for key, child in value.items():
                if self.remaining < 128 or not isinstance(key, str) or len(key) > 512:
                    self.truncated = True
                    break
                self.remaining -= 8 + len(key)
                self.retained += sys.getsizeof(key)
                result[key] = self.take(child)
            self.retained += sys.getsizeof(result)
            return result
        if isinstance(value, (tuple, list)):
            items = []
            self.remaining -= 64
            for item in value:
                if self.remaining < 128:
                    self.truncated = True
                    break
                items.append(self.take(item))
            self.retained += sys.getsizeof(items)
            return items
        raise TypeError(f"不支持的日志字段类型: {type(value).__name__}")

    def section(self, fields: dict[str, Any]) -> dict[str, Any]:
        result = self.take(fields)
        if self.truncated:
            return {**result, "__backyard_truncated__": True} if isinstance(result, dict) else {"__backyard_truncated__": True}
        return result


def _display_request(request: dict[str, Any], budget: int) -> dict[str, Any]:
    result = dict(request)
    # 发布前再次按现额度从最近消息截取，热降额后不能先展开旧额度内的整段历史。
    if "messages" in request:
        messages = []
        for message in request["messages"].values():
            if budget < 128:
                result["__backyard_truncated__"] = True
                break
            messages.append(message.display())
            budget -= message.retained
        messages.reverse()
        result["messages"] = messages
    if system := request.get("system_message"):
        if budget >= 128:
            result["system_message"] = system.display()
            budget -= system.retained
        else:
            result.pop("system_message")
            result["__backyard_truncated__"] = True
    if tools := request.get("tools"):
        definitions = []
        for tool in tools:
            if not isinstance(tool, _BoundTool):
                definitions.append(tool)
                continue
            if budget < 128:
                result["__backyard_truncated__"] = True
                break
            args, size, truncated = _bound_properties(tool.schema)
            budget -= size
            if truncated or budget < 0:
                result["__backyard_truncated__"] = True
            definitions.append({"type": "tool", "name": tool.name, "description": tool.description,
                                **({"args": args} if budget >= 0 else {})})
        result["tools"] = definitions
    return result


def encode_log(header: dict[str, Any], sections: dict[str, dict[str, Any]], maximum: int) -> bytes | None:
    prefix = orjson.dumps(header)[:-1]
    available = maximum - len(prefix) - 1 - sum(len(key) + 4 for key in sections)
    if available < 128 * len(sections):
        return None
    per_section = min(MAX_SECTION_BYTES, available // len(sections))
    if "request" in sections:
        sections = {**sections, "request": _display_request(sections["request"], per_section)}
    return b"".join((
        prefix,
        *(f',"{key}":'.encode() + encode_bounded_json_value(value, max_bytes=per_section)
          for key, value in sections.items()),
        b"}",
    ))
