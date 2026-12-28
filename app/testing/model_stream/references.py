"""场景只声明本次调用中已验证的动态值。工具结果仍由真实业务执行。"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from .assets import StreamFrame
from .context import ModelCallIdentity
from .errors import ModelStreamMatchError


@dataclass(frozen=True, slots=True)
class ToolReference:
    result_call_id: str
    result_key: str
    tool: str
    argument: str | tuple[str, ...]
    value: str | int = field(repr=False)
    optional: bool = False


@dataclass(frozen=True, slots=True)
class _Inputs:
    identity: ModelCallIdentity
    references: tuple[ToolReference, ...]
    paths: Mapping[tuple[str | int, ...], str]


_INPUTS: ContextVar[_Inputs | None] = ContextVar("verified_model_inputs", default=None)


@contextmanager
def verified_model_inputs(
    identity: ModelCallIdentity, *, references: tuple[ToolReference, ...] = (),
    paths: Mapping[tuple[str | int, ...], str] | None = None,
) -> Iterator[None]:
    """装具按实际调用提供已核实的字段路径、运行值及工具结果关联。"""
    token = _INPUTS.set(_Inputs(identity, references, paths or {}))
    try:
        yield
    finally:
        _INPUTS.reset(token)


def _tool_results(body: dict) -> Iterator[tuple[str, dict, str]]:
    for item in body.get("messages", body.get("input", [])):
        if not isinstance(item, dict):
            continue
        if item.get("role") == "tool":
            yield item["tool_call_id"], item, "content"
        elif item.get("type") == "function_call_output":
            yield item["call_id"], item, "output"
        elif isinstance(item.get("content"), list):
            for part in item["content"]:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    yield part["tool_use_id"], part, "content"


def normalize_verified_inputs(body: dict, identity: ModelCallIdentity) -> tuple[ToolReference, ...]:
    inputs = _INPUTS.get()
    if inputs is None:
        return ()
    if inputs.identity != identity:
        raise ModelStreamMatchError("动态字段不属于本次模型调用")
    try:
        for path, value in inputs.paths.items():
            node = body
            for key in path[:-1]:
                node = node[key]
            if not value or node[path[-1]] != value:
                raise ModelStreamMatchError("运行字段与本次核实值不符")
            node[path[-1]] = {"verified_path": path}
        seen: set[str | int] = set()
        for ref in inputs.references:
            results = [(node, key) for call, node, key in _tool_results(body) if call == ref.result_call_id]
            if len(results) != 1 or ref.value == "" or ref.value in seen:
                raise ModelStreamMatchError("工具结果引用缺失或不唯一")
            seen.add(ref.value)
            node, key = results[0]
            result = json.loads(node[key])
            if result[ref.result_key] != ref.value:
                raise ModelStreamMatchError("工具结果引用与本次实际值不符")
            result[ref.result_key] = {"tool": ref.tool, "argument": ref.argument}
            node[key] = json.dumps(result, sort_keys=True, ensure_ascii=False)
    except (ValueError, KeyError, TypeError, IndexError):
        raise ModelStreamMatchError("无法核实运行字段或工具结果路径") from None
    return inputs.references


@dataclass
class _Arguments:
    name: str = ""
    fragments: list[tuple[dict, str]] = field(default_factory=list)
    finals: list[tuple[dict, str]] = field(default_factory=list)


def _arguments(frames: tuple[StreamFrame, ...]) -> dict[int, _Arguments]:
    calls: dict[int, _Arguments] = {}
    for frame in frames:
        data = frame.payload
        if not isinstance(data, dict):
            continue
        for choice in data.get("choices", []):
            for call in choice.get("delta", {}).get("tool_calls", []):
                if choice.get("index", 0) != 0:
                    raise ModelStreamMatchError("多个响应候选不能唯一绑定工具引用")
                args = calls.setdefault(call["index"], _Arguments())
                function = call.get("function", {})
                args.name += function.get("name", "")
                if "arguments" in function:
                    args.fragments.append((function, "arguments"))
        event = data.get("type")
        if event == "content_block_start" and data["content_block"]["type"] == "tool_use":
            calls[data["index"]] = _Arguments(data["content_block"]["name"])
        elif event == "content_block_delta" and data["delta"]["type"] == "input_json_delta":
            calls[data["index"]].fragments.append((data["delta"], "partial_json"))
        elif event == "response.output_item.added" and data["item"]["type"] == "function_call":
            calls[data["output_index"]] = _Arguments(data["item"]["name"])
        elif event == "response.function_call_arguments.delta":
            calls[data["output_index"]].fragments.append((data, "delta"))
        elif event == "response.function_call_arguments.done":
            calls[data["output_index"]].finals.append((data, "arguments"))
        elif event == "response.output_item.done" and data["item"]["type"] == "function_call":
            calls[data["output_index"]].finals.append((data["item"], "arguments"))
        elif event == "response.completed":
            for index, item in enumerate(data["response"]["output"]):
                if item["type"] == "function_call":
                    calls[index].finals.append((item, "arguments"))
    return calls


def _reference_digest(ref: ToolReference, value: str | int) -> str:
    if type(value) not in (str, int) or type(value) is not type(ref.value):
        raise ModelStreamMatchError("工具引用类型不匹配")
    encoded = json.dumps([ref.tool, ref.argument, ref.optional, value], ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _bind_argument(node: dict, path: tuple[str, ...], ref: ToolReference, digest: str) -> bool:
    """只进入声明的字段。扩展工具的参数对象可能封装在 JSON 字符串中。"""
    key = path[0]
    if not isinstance(node, dict):
        raise ModelStreamMatchError("工具参数路径缺少对象")
    if key not in node and ref.optional:
        return False
    old = node[key]
    if len(path) == 1:
        if _reference_digest(ref, old) != digest:
            raise ModelStreamMatchError("历史工具引用与已核实结果不一致")
        node[key] = ref.value
        return True
    nested = json.loads(old) if isinstance(old, str) else old
    changed = _bind_argument(nested, path[1:], ref, digest)
    if changed and isinstance(old, str):
        node[key] = json.dumps(nested, ensure_ascii=False, separators=(",", ":"))
    return changed


def reference_digests(references: tuple[ToolReference, ...]) -> list[str]:
    return [_reference_digest(ref, ref.value) for ref in references]


def bind_tool_arguments(
    frames: tuple[StreamFrame, ...], references: tuple[ToolReference, ...], recorded: object,
) -> tuple[StreamFrame, ...]:
    if not isinstance(recorded, list) or len(recorded) != len(references):
        raise ModelStreamMatchError("工具引用缺少本次核实映射")
    if not references:
        return frames
    result = copy.deepcopy(frames)
    try:
        calls = _arguments(result)
        for ref, digest in zip(references, recorded, strict=True):
            matches = [call for call in calls.values() if call.name == ref.tool]
            if not matches and ref.optional:
                continue
            call, = matches
            raw = "".join(node[key] for node, key in call.fragments)
            if any(node[key] != raw for node, key in call.finals):
                raise ModelStreamMatchError("工具参数增量与结束事件不一致")
            if any(frame.event == "response.completed" for frame in frames) and len(call.finals) != 3:
                raise ModelStreamMatchError("工具参数缺少结束事件")
            arguments = json.loads(raw)
            path = (ref.argument,) if isinstance(ref.argument, str) else ref.argument
            if not _bind_argument(arguments, path, ref, digest):
                continue
            encoded = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
            for node, key in call.finals:
                node[key] = encoded
            for index, (node, key) in enumerate(call.fragments):
                cut = len(node[key]) if index < len(call.fragments) - 1 else len(encoded)
                node[key], encoded = encoded[:cut], encoded[cut:]
    except (TypeError, IndexError, ValueError, KeyError):
        raise ModelStreamMatchError("工具参数无法唯一绑定或重编码") from None
    return result
