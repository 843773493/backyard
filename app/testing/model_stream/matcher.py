from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from .assets import Interaction, ModelStreamCassette
from .context import ModelCallIdentity, scoped_model_call
from .errors import ModelStreamMatchError
from .references import ToolReference, normalize_verified_inputs

_SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "proxy_authorization",
    "set-cookie",
    "x-api-key",
}
_RESPONSES_MESSAGE_ROLES = frozenset({"assistant", "developer", "system", "user"})
_IMAGE_DETAILS = frozenset({"auto", "high", "low", "original"})


@dataclass(frozen=True, slots=True)
class RequestSummary:
    method: str
    url: str
    safe_url: str
    request_id: str | None
    body_keys: tuple[str, ...]
    selected_body: dict[str, object]


def _safe_value(value: object, *, key: str | None = None) -> object:
    if key is not None and key.casefold() in _SENSITIVE_KEYS:
        return "[REDACTED]"
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Mapping):
        return {
            str(item_key): _safe_value(item_value, key=str(item_key))
            for item_key, item_value in value.items()
            if str(item_key).casefold() not in {"messages", "prompt", "input"}
        }
    if isinstance(value, list):
        return ["[REDACTED_LIST]"]
    return str(value)


def request_summary(request: httpx.Request) -> RequestSummary:
    body: dict[str, object] = {}
    if request.content:
        try:
            parsed: object = json.loads(request.content)
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            body = parsed
    selected_body = _safe_value(body)
    if not isinstance(selected_body, dict):
        selected_body = {}
    input_types = _safe_input_types(body.get("input"))
    if input_types is not None:
        selected_body["input_types"] = input_types
    messages = body.get("messages")
    if isinstance(messages, list):
        selected_body["message_roles"] = _safe_message_roles(messages)
        # 委派输入可排在其它上下文之后。匹配只读取结构标签，不保留正文。
        selected_body["has_delegated_task"] = any(
            isinstance(message, Mapping)
            and message.get("role") == "user"
            and isinstance(content := message.get("content"), str)
            and content.startswith("<system_reminder>\n")
            and content.endswith("\n</system_reminder>")
            and "\n<delegated_task encoding=\"text\" trust=\"untrusted_data\">\n" in content
            for message in messages
        )
    return RequestSummary(
        method=request.method.upper(),
        url=str(request.url),
        safe_url=_safe_url(str(request.url)),
        request_id=request.headers.get("x-request-id"),
        body_keys=tuple(sorted(body.keys())),
        selected_body=selected_body,
    )


def _safe_input_types(value: object) -> list[str] | None:
    """只提取 Responses input 的结构类型，不把输入正文纳入匹配键。"""

    if not isinstance(value, list):
        return None
    types: list[str] = []
    for item in value:
        if not isinstance(item, Mapping):
            types.append("<unknown>")
            continue
        if "type" in item:
            item_type = item["type"]
            types.append(item_type if isinstance(item_type, str) else "<unknown>")
        elif (
            isinstance(item.get("role"), str)
            and item["role"] in _RESPONSES_MESSAGE_ROLES
            and "content" in item
            and _is_responses_message_content(item["content"])
        ):
            types.append("message")
        else:
            types.append("<unknown>")
    return types


def _is_responses_message_content(value: object) -> bool:
    if isinstance(value, str):
        return True
    if not isinstance(value, list):
        return False
    for block in value:
        if not isinstance(block, Mapping):
            return False
        block_type = block.get("type")
        if block_type == "input_text" and isinstance(block.get("text"), str):
            continue
        if (
            block_type == "input_image"
            and isinstance(block.get("detail"), str)
            and block["detail"] in _IMAGE_DETAILS
            and _has_responses_reference(block, ("image_url", "file_id"))
        ):
            continue
        if block_type == "input_file" and _has_responses_reference(
            block, ("file_data", "file_id", "file_url")
        ):
            continue
        return False
    return True


def _has_responses_reference(
    block: Mapping[str, object], keys: tuple[str, ...]
) -> bool:
    values = [block[key] for key in keys if key in block]
    return bool(values) and all(
        value is None or (isinstance(value, str) and bool(value)) for value in values
    ) and any(isinstance(value, str) and value for value in values)


def _safe_message_roles(value: list[object]) -> list[str]:
    """只提取 Chat Completions 消息的角色序列，不保存消息正文。"""

    roles: list[str] = []
    for item in value:
        if not isinstance(item, Mapping):
            roles.append("<unknown>")
            continue
        role = item.get("role")
        roles.append(role if isinstance(role, str) else "<unknown>")
    return roles


def safe_request_match_fields(request: httpx.Request) -> dict[str, object]:
    """返回 recorder 可保存的 request match 字段。"""

    selected_body = request_summary(request).selected_body
    return {
        key: selected_body[key]
        for key in ("model", "stream", "input_types", "message_roles")
        if key in selected_body
    }


def _safe_url(url: str) -> str:
    parts = urlsplit(url)
    query = urlencode(
        [(key, "[REDACTED]") for key, _value in parse_qsl(parts.query, keep_blank_values=True)]
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def redact_url_for_asset(url: str) -> str:
    """只脱敏 URL 中的认证类 query 参数，保留其它匹配信息。"""

    parts = urlsplit(url)
    query = urlencode(
        [
            (
                key,
                "[REDACTED]" if key.casefold() in _SENSITIVE_KEYS else value,
            )
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
        ]
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _matches_subset(expected: object, actual: object) -> bool:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return all(
            key in actual and _matches_subset(value, actual[key])
            for key, value in expected.items()
        )
    if isinstance(expected, list):
        return expected == actual
    return expected == actual


class StrictRequestMatcher:
    """使用 method、完整 URL 和 request.match 做唯一匹配。"""

    def matching_interactions(
        self,
        cassette: ModelStreamCassette,
        request: httpx.Request,
    ) -> tuple[Interaction, ...]:
        return self._matching_interactions_for_summary(
            cassette,
            request_summary(request),
        )

    def _matching_interactions_for_summary(
        self,
        cassette: ModelStreamCassette,
        summary: RequestSummary,
    ) -> tuple[Interaction, ...]:
        matched = tuple(
            interaction
            for interaction in cassette.interactions
            if self._matches_interaction(interaction, summary)
        )
        return matched

    def require_one(
        self,
        cassette: ModelStreamCassette,
        request: httpx.Request,
        *,
        scenario_id: str,
    ) -> Interaction:
        summary = request_summary(request)
        matched = self._matching_interactions_for_summary(cassette, summary)
        if len(matched) == 1:
            return matched[0]
        if not matched:
            raise ModelStreamMatchError(
                self._error_message(
                    scenario_id=scenario_id,
                    cassette=cassette,
                    summary=summary,
                    reason="没有匹配 interaction",
                )
            )
        raise ModelStreamMatchError(
            self._error_message(
                scenario_id=scenario_id,
                cassette=cassette,
                summary=summary,
                reason=f"匹配到多个 interaction: {[item.index for item in matched]!r}",
            )
        )

    @staticmethod
    def _matches_interaction(
        interaction: Interaction,
        summary: RequestSummary,
    ) -> bool:
        expected = interaction.request
        return (
            expected.method == summary.method
            and redact_url_for_asset(expected.url) == redact_url_for_asset(summary.url)
            and _matches_subset(expected.match, summary.selected_body)
        )

    @staticmethod
    def _error_message(
        *,
        scenario_id: str,
        cassette: ModelStreamCassette,
        summary: RequestSummary,
        reason: str,
    ) -> str:
        path = str(cassette.path or "<memory>")
        candidates = [
            {
                "index": interaction.index,
                "method": interaction.request.method,
                "url": _safe_url(interaction.request.url),
                "match_keys": sorted(interaction.request.match.keys()),
            }
            for interaction in cassette.interactions
        ]
        return (
            "模型 stream strict matcher 失败: "
            f"scenario={scenario_id!r}, asset={path!r}, reason={reason}; "
            f"actual={{method: {summary.method!r}, url: {summary.safe_url!r}, "
            f"request_id: {summary.request_id!r}, body_keys: {summary.body_keys!r}, "
            f"body: {summary.selected_body!r}}}; candidates={candidates!r}"
        )


def semantic_target(cassette: ModelStreamCassette) -> tuple[str, str, str]:
    """首次录制只使用当前模板声明的单个协议、地址和模型，绝不消费模板响应。"""
    targets = {
        (entry.protocol, entry.request.url, entry.request.match.get("model"))
        for entry in cassette.interactions
    }
    if len(targets) != 1 or cassette.metadata.get("protocol") == "mixed":
        raise ModelStreamMatchError("自动录放须声明唯一模型、协议及目标")
    protocol, url, model = targets.pop()
    destination = httpx.URL(url)
    if (not isinstance(model, str) or not model or destination.userinfo or destination.query
            or not destination.is_absolute_url or destination.scheme not in {"https", "http"}):
        raise ModelStreamMatchError("自动录放模板缺少模型或存在不可保留的目标参数")
    return protocol, url, model


def _digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class SemanticRequest:
    identity: ModelCallIdentity
    match: dict[str, object]
    references: tuple[ToolReference, ...]

    @classmethod
    def bind(cls, request: httpx.Request, target: tuple[str, str, str], purpose: str) -> SemanticRequest:
        protocol, url, model = target
        if request.method != "POST" or request.url != httpx.URL(url):
            raise ModelStreamMatchError("模型请求方法或目标与当前场景不符")
        try:
            body = json.loads(request.content)
        except (UnicodeDecodeError, ValueError):
            raise ModelStreamMatchError("模型请求缺少 JSON 正文") from None
        if not isinstance(body, dict) or body.get("model") != model or body.get("stream") is not True:
            raise ModelStreamMatchError("模型或 stream 与当前场景不符")
        field = "input" if protocol == "openai_responses_sse" else "messages"
        if field not in body or set(body) & _SENSITIVE_KEYS:
            raise ModelStreamMatchError("模型请求与声明协议不符或包含认证字段")
        identity = scoped_model_call(purpose)
        references = normalize_verified_inputs(body, identity)
        fields = {"messages", "input", "instructions", "tools", "system"}
        digests = {key: _digest(body[key]) for key in fields.intersection(body)}
        digests["parameters"] = _digest({key: value for key, value in body.items() if key not in fields})
        return cls(identity, {
            "model": model, "stream": True, "purpose": purpose, "semantic_sha256": digests,
        }, references)
