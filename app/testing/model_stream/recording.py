"""自动录放只持有本次尝试和安全收据。缓存发布由外层测试在业务结算后决定。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from threading import Lock

import httpx

from .assets import ModelStreamCassette, ReplaySpec, StreamFrame
from .errors import ModelStreamAssetError, ModelStreamMatchError
from .matcher import SemanticRequest, semantic_target
from .references import bind_tool_arguments, reference_digests

_PRIVATE = re.compile(
    r"(?i)\b(?:authorization|api[_-]?key|access_token|refresh_token|cookie|password|secret|"
    r"encrypted_content|reasoning_content|reasoning_details|thinking|signature|redacted_thinking|"
    r"audio|sdp|private_key)\b[\\\"']*\s*[:=]|\bbearer\s+\S+|\bsk-[\w-]+|"
    r"data:(?:image|audio|video)/|-----BEGIN [A-Z ]*PRIVATE KEY"
)


def validate_capture(request: httpx.Request, frames: tuple[StreamFrame, ...]) -> None:
    """校验后才可写入临时文件。额外核对分帧文本，拒绝跨帧回显的认证值。"""
    secrets = [
        value.removeprefix("Bearer ") for key, value in request.headers.multi_items()
        if key in {"authorization", "x-api-key", "cookie", "proxy-authorization"} and value
    ]
    text: list[str] = []

    def visit(value: object) -> None:
        if isinstance(value, str):
            if _PRIVATE.search(value):
                raise ModelStreamAssetError("响应含禁止保留的字段或正文")
            text.append(value)
        elif isinstance(value, dict):
            if value.get("type") in {"reasoning", "thinking", "redacted_thinking", "thinking_delta", "signature_delta"}:
                raise ModelStreamAssetError("响应含私有推理")
            for name, item in value.items():
                if _PRIVATE.search(name + ":") or (name == "reasoning" and item):
                    raise ModelStreamAssetError("响应含不可录制的字段")
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    for frame in frames:
        if frame.kind == "data" and not isinstance(frame.payload, dict):
            raise ModelStreamAssetError("响应含不可核实的流正文")
        visit(frame.event)
        visit(frame.payload)
    for joined in ("".join(text), "".join(
        value for frame in frames for value in _content_fragments(frame.payload)
    )):
        if _PRIVATE.search(joined) or any(secret and secret in joined for secret in secrets):
            raise ModelStreamAssetError("响应包含不可保留的认证或媒体数据")


def _content_fragments(value: object):
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(child, str) and key in {"delta", "text", "arguments", "partial_json", "content"}:
                yield child
            else:
                yield from _content_fragments(child)
    elif isinstance(value, list):
        for child in value:
            yield from _content_fragments(child)


def reported_usage(frames: tuple[StreamFrame, ...]) -> dict[str, int] | None:
    tokens = {}
    for frame in frames:
        data = frame.payload
        if isinstance(data, dict):
            for container in (data, data.get("message"), data.get("response")):
                if isinstance(container, dict) and isinstance(usage := container.get("usage"), dict):
                    tokens.update({key: value for key, value in usage.items()
                                   if key in {"prompt_tokens", "completion_tokens", "total_tokens",
                                              "input_tokens", "output_tokens"} and type(value) is int})
    return tokens or None


@dataclass
class Attempt:
    request: SemanticRequest
    replay: ReplaySpec
    receipt: dict[str, object]

    def match(self, frames: tuple[StreamFrame, ...]) -> dict[str, object]:
        refs = self.request.references
        digests = reference_digests(refs)
        bind_tool_arguments(frames, refs, digests)
        return {**self.request.match, "references": digests}


def validate_recording(cassette: ModelStreamCassette) -> None:
    if cassette.metadata["source"] != "recorded":
        raise ModelStreamMatchError("自动回放需要已完成的录制")
    steps = {}
    for entry in cassette.interactions:
        if (not entry.identity or not entry.replay or entry.replay.sequence_id != entry.identity.thread_id
                or not isinstance(entry.request.match.get("semantic_sha256"), dict)
                or not isinstance(entry.request.match.get("references"), list)):
            raise ModelStreamMatchError("录制缺少必要调用身份或摘要")
        sequence = entry.replay.sequence_id
        if entry.replay.step != steps.get(sequence, 0):
            raise ModelStreamMatchError("录制步骤缺失或顺序不一致")
        steps[sequence] = entry.replay.step + 1


class RecordSession:
    def __init__(self, cassette: ModelStreamCassette, mode: str, purpose: str):
        self.target = semantic_target(cassette)
        self.purpose = purpose
        self.mode = "live" if mode == "off" else mode
        self.attempts: list[dict[str, object]] = []
        self.denied = 0
        self._lock = Lock()
        if mode == "replay":
            validate_recording(cassette)

    def start(self, request: httpx.Request) -> Attempt:
        try:
            bound = SemanticRequest.bind(request, self.target, self.purpose)
        except Exception:
            with self._lock:
                self.denied += 1
            raise
        identity = bound.identity
        with self._lock:
            step = sum(row["thread_id"] == identity.thread_id for row in self.attempts)
            attempt = 1 + sum(row["model_call_id"] == identity.model_call_id for row in self.attempts)
            row = {**identity.to_dict(), "purpose": self.purpose, "attempt": attempt, "asset": None,
                   "status": "pending", "usage": None}
            self.attempts.append(row)
        return Attempt(bound, ReplaySpec(identity.thread_id, step), row)

    def receipt(self, remaining: int) -> dict[str, object]:
        complete = bool(self.attempts) and not self.denied and not remaining and all(
            row["status"] == "complete" and (self.mode != "record" or row["attempt"] == 1)
            for row in self.attempts
        )
        return {
            "schema_version": 1, "dependency": "model", "mode": self.mode, "accepted": complete,
            "sent": 0 if self.mode == "replay" else len(self.attempts),
            "denied": self.denied, "remaining": remaining, "attempts": self.attempts,
        }


def diagnostic_request(request: httpx.Request, body: dict[str, object]) -> dict[str, object]:
    """精确手写场景可检查普通合成输入，命中敏感字段时不写正文。"""
    secrets = [value.removeprefix("Bearer ") for key, value in request.headers.multi_items()
               if key in {"authorization", "x-api-key", "cookie", "proxy-authorization"} and value]
    # 手写资产中的合成推理、图片是协议断言输入，自动录制的禁止留存检查独立于此处。
    if re.search(rb'(?i)\bbearer\s+\S+|\bsk-[\w-]+|"(?:api[_-]?key|access_token|password|authorization)"\s*:\s*"',
                 request.content) or any(
        secret and secret.encode() in request.content for secret in secrets
    ):
        return {"redacted": True}
    return body
