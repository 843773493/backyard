"""JSONC 来源的脱敏往返；只替换秘密字符串 token，保留其余原始字节。"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import cast

from backyard_plugin_sdk.failures import PUBLIC_ERROR_BYTES, PublicError, public_error
from commentjson.commentjson import parser
from jsonpointer import resolve_pointer
from lark import Token, Tree
from pydantic import ValidationError

from app.core.config_sources import StableConfigFile, parse_stable_config_file
from app.schemas.config_nodes import ConfigNodeInspectionDTO
from app.schemas.internal_v2.mcp import McpPrivateHeaderRefDTO
from app.services.infrastructure.config.state import (
    normalize_secret_reference,
    redact_config_string,
)
from configs.inheritance import ConfigGraph
from configs.inheritance.resolver import ConfigNodeValidationError
from configs.inheritance.values import ResolvedNode, thaw

_MASK_PREFIX = "backyard-redacted:"


def source_validation_error_detail(error: Exception) -> PublicError | str:
    """来源编辑只交付 owner 核定的问题，不猜测合并路径的文档坐标。"""
    if not isinstance(error, ConfigNodeValidationError):
        return str(error)
    details: dict[str, object] = {"issues": error.issues}
    issue_bytes = len(json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    # owner URI 已经通过 ASCII grammar；预算放不下时省略，不能裁出另一个地址。
    if len(error.source_uri) <= PUBLIC_ERROR_BYTES - 1024 - issue_bytes - 32:
        details["source_uri"] = error.source_uri
    else:
        details["truncated"] = True
    reserved = len(json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    result = public_error(error, max_bytes=PUBLIC_ERROR_BYTES - reserved)
    # 原生 cause 留在服务端诊断，避免重复公开未经 owner 判定的合并路径。
    result["details"].pop("cause", None)
    result["details"].update(details)
    return result


def inspect_config_nodes(graph: ConfigGraph, nodes: Iterable[ResolvedNode]) -> list[ConfigNodeInspectionDTO]:
    """Settings 与 Model 共用原配置图的节点、父边和可重开引用。"""
    return [ConfigNodeInspectionDTO(
        node_id=node.node_id, parent_id=node.parent.node_id if node.parent is not None else None,
        source_key=graph.source_keys[node.origins.origin.source_uri],
        source_uri=node.origins.origin.source_uri or None,
        definition_path=node.location.pointer, reference=graph.node_reference(node),
    ) for node in nodes]


def parse_source_text(text: str) -> dict[str, object]:
    # 解析异常的正文隔离与现有文件入口共用；虚拟位置不进入公开结果。
    payload = parse_stable_config_file(StableConfigFile(
        path=Path.cwd(), presence="present", raw_bytes=text.encode("utf-8"), digest=None,
    ))
    if payload is None:
        raise RuntimeError("来源正文解析未返回对象")
    return payload


def set_source_value(text: str, path: tuple[str, ...], value: object) -> str:
    return _edit_source_member(text, path, value, remove=False)


def remove_source_value(text: str, path: tuple[str, ...]) -> str:
    return _edit_source_member(text, path, None, remove=True)


def _edit_source_member(text: str, path: tuple[str, ...], value: object, *, remove: bool) -> str:
    """校验 JSONC 后按同一 lexer 的位置编辑成员，保留其余注释、格式与秘密占位。"""
    parse_source_text(text)
    if not path:
        raise ValueError("来源编辑必须指定成员路径")
    tokens = list(parser.lex(text))
    closing: dict[int, int] = {}
    stack: list[int] = []
    for index, token in enumerate(tokens):
        if token.type in {"LBRACE", "LSQB"}:
            stack.append(index)
        elif token.type in {"RBRACE", "RSQB"}:
            closing[stack.pop()] = index
    opening = 0
    newline = "\r\n" if "\r\n" in text else "\n"
    for depth, part in enumerate(path):
        if tokens[opening].type != "LBRACE":
            raise ValueError("来源编辑的祖先成员必须是对象")
        # 语法已校验。每个键后依次为冒号、值和分隔符，容器值直接跳到配对的闭括号。
        match = None
        index = opening + 1
        while index < closing[opening]:
            if json.loads(str(tokens[index])) == part:
                if match is not None:
                    raise ValueError("来源编辑路径存在重复成员，不能猜测目标")
                match = index
            index = closing.get(index + 2, index + 2) + 2
        position = tokens[opening].pos_in_stream
        prefix = text[text.rfind("\n", 0, position) + 1:position]
        indent = prefix[:len(prefix) - len(prefix.lstrip(" \t"))]
        if match is None:
            if remove:
                raise ValueError("当前来源没有该成员，无法清除覆盖")
            nested = value
            for key in reversed(path[depth + 1:]):
                nested = {key: nested}
            fragment = json.dumps({part: nested}, ensure_ascii=False, indent=2)[1:-1]
            fragment = fragment.replace("\n", newline + indent)
            start = tokens[opening].pos_in_stream + 1
            return text[:start] + fragment.rstrip() + ("," if closing[opening] > opening + 1 else "") + newline + indent + text[start:]
        key_token = tokens[match]
        opening = match + 2
        if depth == len(path) - 1:
            end = tokens[closing.get(opening, opening)]
            if remove:
                # 仅移除成员和相邻的一个逗号，保留前后注释。
                before = tokens[opening - 3]
                after = tokens[closing.get(opening, opening) + 1]
                edits = [(key_token.pos_in_stream, end.pos_in_stream + len(end), "")]
                comma = after if str(after) == "," else before
                if str(comma) == ",":
                    edits.append((comma.pos_in_stream, comma.pos_in_stream + 1, ""))
                return _replace_tokens(text, edits)
            start = tokens[opening].pos_in_stream
            position = key_token.pos_in_stream
            prefix = text[text.rfind("\n", 0, position) + 1:position]
            indent = prefix[:len(prefix) - len(prefix.lstrip(" \t"))]
            replacement = json.dumps(value, ensure_ascii=False, indent=2).replace("\n", newline + indent)
            return text[:start] + replacement + text[end.pos_in_stream + len(end):]
    raise RuntimeError("来源成员编辑未取得目标")


def _strings(node: Tree, path: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], Token]]:
    if node.data == "string":
        yield path, node.children[0]
    elif node.data == "object":
        for pair in node.children:
            if isinstance(pair, Tree):
                key, value = pair.children
                yield from _strings(value, (*path, json.loads(str(key.children[0]))))
    elif node.data == "array":
        for index, item in enumerate(child for child in node.children if isinstance(child, Tree)):
            yield from _strings(item, (*path, str(index)))


def _secret(path: tuple[str, ...], value: str) -> bool:
    if not path:
        return False
    model_key = path[-3:] == ("settings", "model_options", "api_key")
    # 模型来源保留公开引用；真实值只在执行凭据作用域展开。
    if model_key and (not value or normalize_secret_reference(value).startswith(("env:", "secret:"))):
        return False
    if redact_config_string(path[-1], value) != value:
        return True
    logical = path[2:] if path[:2] in {("settings", "workspace"), ("settings", "gateway")} else path
    return ((len(logical) >= 5 and logical[:2] == ("mcp", "servers") and logical[3] in {"env", "headers"})
            or path[-4:-1] == ("model_options", "request_options", "default_headers"))


def redact_source_payload(value: object, path: tuple[str, ...] = ()) -> object:
    if isinstance(value, str):
        if _secret(path, value):
            return _MASK_PREFIX + "/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in path)
        return value
    if isinstance(value, Mapping):
        logical = path[2:] if path[:2] in {("settings", "workspace"), ("settings", "gateway")} else path
        if len(logical) == 5 and logical[:2] == ("mcp", "servers") and logical[3] == "headers":
            try:
                reference = McpPrivateHeaderRefDTO.model_validate(value)
            except ValidationError:
                pass  # 非引用对象继续逐叶脱敏，不能借对象外形公开任意秘密。
            else:
                return reference.model_dump(mode="json")
        return {str(key): redact_source_payload(item, (*path, str(key))) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_source_payload(item, (*path, str(index))) for index, item in enumerate(value)]
    return value


def copy_model_profile(graph: ConfigGraph, node: ResolvedNode, config_ref: str, source_key: str) -> dict[str, object]:
    """复制该节点的显式选项，并保留可在目标草稿解析的原父边。"""
    if config_ref.startswith("context:"):
        return {"extends": config_ref, "settings": {}}
    settings = {key: thaw(value) for key, value in graph.local_settings(node).items()
                if key in {"network", "model_options"}}
    if redact_source_payload(settings, ("settings",)) != settings:
        raise ValueError("此节点包含隐藏的字面凭据，请先改用命名密钥或环境变量引用再复制")
    if node.parent is None:
        return {"settings": settings}
    uri = node.origins.origin.source_uri
    parent_ref = resolve_pointer(graph.source_documents[uri], node.location.pointer).get("extends")
    if not isinstance(parent_ref, str) or (
        not parent_ref.startswith("context:") and graph.source_keys[uri] != source_key
    ):
        parent_ref = graph.node_reference(node.parent)
    return {"extends": parent_ref, "settings": settings}


def _replace_tokens(text: str, replacements: list[tuple[int, int, str]]) -> str:
    for start, end, replacement in sorted(replacements, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def _at_path(payload: object, path: tuple[str, ...]) -> object:
    for part in path:
        if isinstance(payload, list):
            payload = payload[int(part)]
        else:
            payload = cast(dict[str, object], payload)[part]
    return payload


def redact_source_text(text: str, *, payload: dict[str, object] | None = None) -> str:
    """调用方可复用同次稳定读取的解析值；仍逐 token 处理被重复键覆盖的秘密。"""
    original = parse_source_text(text) if payload is None else payload
    redacted = redact_source_payload(original)
    replacements = []
    for path, token in _strings(parser.parse(text)):
        value = json.loads(str(token))
        replacement_value = _at_path(redacted, path)
        if replacement_value != value:
            replacement = json.dumps(replacement_value, ensure_ascii=False)
            replacements.append((token.pos_in_stream, token.pos_in_stream + len(token), replacement))
    return _replace_tokens(text, replacements)


def is_source_placeholder(value: str) -> bool:
    return value.startswith(_MASK_PREFIX)


def restore_source_text(text: str, original: str) -> str:
    """秘密只在原路径及所属连接绑定中还原；模型密钥引用按原文保存。"""
    incoming, previous = parse_source_text(text), parse_source_text(original)
    # 没有占位时无需定位两份原始 token。Unicode 转义可能拼出占位，仍逐个检查（含重复键）。
    if _MASK_PREFIX not in text and "\\u" not in text:
        return text
    redacted_previous = redact_source_payload(previous)
    originals = {path: (json.loads(str(token)), str(token)) for path, token in _strings(parser.parse(original))}
    replacements = []
    for path, token in _strings(parser.parse(text)):
        value = json.loads(str(token))
        if not _secret(path, value) or not is_source_placeholder(value):
            continue
        old = originals.get(path)
        if old is None or _at_path(redacted_previous, path) != value:
            raise ValueError("秘密脱敏占位不属于当前来源路径，必须重新读取原目标")
        # 原路径上的秘密仍须核对连接身份，不能挪给另一目标。
        left: object = previous
        right: object = incoming
        for part in (*path[:-1], None):
            if isinstance(left, dict) and isinstance(right, dict):
                for identity in ("id", "url", "endpoint", "command", "transport"):
                    if left.get(identity) != right.get(identity):
                        raise ValueError("秘密所属对象或地址已改变，不能沿用原脱敏占位")
                if part is not None:
                    left, right = left[part], right[part]
            elif isinstance(left, list) and isinstance(right, list) and part is not None:
                left, right = cast(list[object], left)[int(part)], cast(list[object], right)[int(part)]
            else:
                raise ValueError("秘密所属对象结构已改变，不能沿用原脱敏占位")
        replacements.append((token.pos_in_stream, token.pos_in_stream + len(token), old[1]))
    return _replace_tokens(text, replacements)
