"""每次语音测试只绑定一个明确用途。媒体、协商、身份和未接收分片不出进程。"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from email.parser import BytesParser
from email.policy import default
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
from websockets.asyncio.client import connect

from app.core.filesystem import atomic_write
from app.testing.model_stream.context import ModelCallIdentity

_ENDPOINT = "https://api.openai.com/v1"
_OPERATIONS = {"transcription": "/audio/transcriptions", "call": "/live/sessions"}
_DELEGATE = "session.delegation.created"
_INPUT = "session.input_transcript.delta"
_OUTPUT = "session.output_transcript.delta"
_COMMENT = "session.commentary.append"


def append_confirmation(event: dict) -> dict:
    """手写服务和录制回放都只确认本次连接实际收到的追加事件。"""
    if event["type"] not in {"session.thinking.append", _COMMENT} or not event["event_id"]:
        raise ValueError("通话回传事件类型或事件身份无效")
    return {"type": event["type"] + "ed", "client_event_id": event["event_id"]}


def digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def transcription_key(content_type: str, body: bytes, audio_sha256: str | None) -> str:
    """按字段及实际文件字节比较，请求自身随机生成的 boundary 不参与。"""
    message = BytesParser(policy=default).parsebytes(b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body)
    values = {}
    for part in message.iter_parts():
        key = part.get_param("name", header="content-disposition")
        if not key or key in values:
            raise ValueError("听写字段缺失或重复")
        data = part.get_payload(decode=True)
        if key == "file":
            fingerprint = sha256(data).hexdigest()
            if audio_sha256 is not None and audio_sha256 != fingerprint:
                raise ValueError("合成听写音频不一致")
            values[key] = [part.get_filename(), part.get_content_type(), fingerprint]
        else:
            values[key] = data.decode()
    if values.get("model") != "gpt-transcribe" or "file" not in values:
        raise ValueError("听写模型或文件不符合声明")
    return digest(values)


def call_key(body: bytes) -> str:
    offer = json.loads(body)
    session = offer["session"]
    if (set(offer) != {"session", "transport"} or offer["transport"].get("type") != "webrtc"
            or session.get("model") != "gpt-live-1.2" or session.get("delegation") != {"type": "client"}):
        raise ValueError("通话模型、媒体或委派能力不符合声明")
    return digest(session)


def _words(value: str) -> list[str]:
    return re.findall(r"\w+", value.casefold().replace("voice.txt", "voice dot text"))


class VoiceCall:
    """收录已接收的一次任务，所有重复身份按本通话的局部序号存储。"""

    def __init__(self, phrase: str, answer: str, *, tool_model: bool = False):
        self.tool_model = tool_model
        self.phrase = phrase
        self.answer = answer
        self.model_reply: tuple[ModelCallIdentity, str] | None = None
        self.frames: list[dict] = []
        self.accepted: set[str] = set()
        self.public: str | None = None
        self.confirmed = False
        self.closed = False
        self.sent: list[tuple[str, str]] = []

    def expected_reply(self) -> str | None:
        if self.tool_model:
            return self.model_reply[1] if self.model_reply else None
        return self.answer

    def receive(self, event: dict) -> None:
        kind = event["type"]
        if kind in {_INPUT, _OUTPUT, _DELEGATE}:
            self.frames.append(event)
        elif kind == _COMMENT + "ed" and self.public and event.get("client_event_id") == self.public:
            self.confirmed = True

    def send(self, event: dict) -> None:
        kind = event["type"]
        if kind == "session.close":
            self.closed = True
            return
        self.sent.append((kind, event["delegation_id"]))
        if kind == _COMMENT and event.get("content") and event["content"] == self.expected_reply():
            self.public = event["event_id"]

    def capture(self) -> list[dict]:
        if len(self.accepted) != 1 or not self.closed or not self.confirmed:
            raise ValueError("缺少任务接收、同通话公开回传确认或挂断")
        did, = self.accepted
        if ((not self.tool_model and len(self.sent) != 3) or not self.sent or self.sent[-1] != (_COMMENT, did)
                or any(item != ("session.thinking.append", did) for item in self.sent[:-1])):
            raise ValueError("实际委派或播报顺序不符")
        delegation = next(frame for frame in self.frames if frame["type"] == _DELEGATE)
        offset = delegation["offset_ms"]
        identities: dict[str, int] = {}
        unique: list[dict] = []
        saved: list[dict] = []
        parts: list[str] = []
        delegated = False
        for frame in self.frames:
            kind = frame["type"]
            if kind == _DELEGATE:
                if frame["delegation"]["id"] != did or frame["offset_ms"] != offset:
                    raise ValueError("出现未声明的委派")
                saved.append({"type": kind, "offset_ms": offset})
                delegated = True
            elif not delegated and frame["start_ms"] < offset:
                key = frame["event_id"]
                if not (0 <= frame["start_ms"] <= frame["end_ms"] <= offset):
                    raise ValueError("未完整接收的转写分片不可录制")
                index = identities.setdefault(key, len(identities))
                piece = {"type": kind, "event": index, "start_ms": frame["start_ms"],
                         "end_ms": frame["end_ms"], "delta": frame["delta"]}
                if index == len(unique):
                    unique.append(piece)
                    parts.append(frame["delta"])
                elif piece != unique[index]:
                    raise ValueError("重复转写事件内容冲突")
                saved.append(piece)
        if (not re.fullmatch(r"[\w .,?!'’。，、！？\n-]+", "".join(parts))
                or _words("".join(parts)) != _words(self.phrase)):
            raise ValueError("已接收转写不是声明的合成任务")
        return saved


class ReplaySocket:
    """新建双向连接。仅收到本次公开播报后，才用它的事件身份确认。"""

    def __init__(self, sid: str, frames: list[dict], expected_reply: Callable[[], str | None]):
        self.did = uuid4().hex
        self.expected_reply = expected_reply
        self.input = asyncio.Queue()
        self.input.put_nowait({"type": "session.started", "session": {"id": sid}})
        identities: dict[int, str] = {}
        for frame in frames:
            if frame["type"] == _DELEGATE:
                event = {**frame, "delegation": {"id": self.did}}
            else:
                event = frame.copy()
                event["event_id"] = identities.setdefault(event.pop("event"), uuid4().hex)
            self.input.put_nowait(event)

    def __aiter__(self):
        return self

    async def __anext__(self):
        return json.dumps(await self.input.get())

    async def send(self, raw):
        event = json.loads(raw)
        if event["type"] == "session.close":
            return
        if event["delegation_id"] != self.did or (
            event["type"] == _COMMENT and (not event["content"] or event["content"] != self.expected_reply())
        ):
            raise ValueError("委派身份或本次公开播报内容不符")
        self.input.put_nowait(append_confirmation(event))

    async def close(self):
        self.input = asyncio.Queue()


class _NoRedirect(connect):
    def process_redirect(self, exc):
        return exc


class VoiceExchange:
    """只装入显式语音测试 ASGI 组合，原 SDK、代理、解析器和委派流程照常运行。"""

    def __init__(self, *, mode: str, operation: str, artifacts: str, phrase: str, answer: str,
                 audio_sha256: str | None, asset: dict | None, tool_model: bool = False):
        if mode not in {"live", "record", "replay"} or (mode == "replay") != (asset is not None):
            raise ValueError("语音依赖模式或资产不匹配")
        self.mode = mode
        self.operation = operation
        self.url = _ENDPOINT + _OPERATIONS[operation]
        self.root = Path(artifacts)
        self.call = VoiceCall(phrase, answer, tool_model=tool_model)
        self.audio_sha256 = audio_sha256
        self.asset = asset
        self.sid = None
        self.key = None
        self.receipt = {"schema_version": 1, "historical_usage": asset.get("usage") if asset else None,
                        "dependency": "voice", "mode": mode, "operation": operation, "sent": 0, "denied": 0,
                        "usage": None, "steps": [], "accepted": False}
        self.save()

    def save(self):
        atomic_write(self.root / "voice-receipt.json", json.dumps(self.receipt).encode())

    def require(self, allowed: bool):
        if not allowed:
            self.receipt["accepted"] = False
            self.receipt["denied"] += 1
            self.save()
            raise ValueError("语音请求目标、用途、步骤或录制摘要不符")

    def begin(self, kind: str):
        self.receipt["steps"].append(kind)
        if self.mode != "replay":
            self.receipt["sent"] += 1
        self.save()

    def complete(self):
        try:
            self._capture()
        except (OSError, ValueError, KeyError, TypeError, StopIteration) as error:
            # 录制失败单独结算，不能把落盘错误作为上游故障交给 SDK 重试。
            self.receipt.update(accepted=False, error=type(error).__name__)
            self.save()

    def _capture(self):
        if self.operation == "call":
            frames = self.call.capture()
            if self.call.tool_model and not self.receipt.get("model_call_id"):
                raise ValueError("缺少原会话已结算的模型调用")
            if self.asset is not None:
                self.require(frames == self.asset["frames"])
        else:
            frames = []
        if self.mode == "record":
            payload = json.dumps({
                "schema_version": 1, "request": self.key, "frames": frames, "usage": self.receipt["usage"],
            }, ensure_ascii=False).encode()
            atomic_write(self.root / "voice-asset.json", payload)
            self.receipt["asset_sha256"] = sha256(payload).hexdigest()
        self.receipt["accepted"] = not self.receipt["denied"]
        self.save()

    def http_client(self):
        exchange = self

        class Client(httpx.AsyncClient):
            async def send(self, request, **kwargs):
                exchange.require(request.method == "POST" and str(request.url) == exchange.url)
                body = await request.aread()
                exchange.require(not exchange.receipt["steps"])
                calling = exchange.operation == "call"
                key = call_key(body) if calling else transcription_key(request.headers["content-type"], body, exchange.audio_sha256)
                exchange.key = key
                if exchange.asset is not None:
                    exchange.require(exchange.asset["request"] == key)
                exchange.begin("https")
                if exchange.asset is not None:
                    data = ({"session": {"id": uuid4().hex}, "transport": {"type": "webrtc", "sdp": "test-answer"}}
                            if calling else {"text": exchange.call.phrase})
                    response = httpx.Response(200, request=request, json=data)
                else:
                    kwargs["follow_redirects"] = False
                    response = await super().send(request, **kwargs)
                    if not response.is_success:
                        exchange.receipt["http_status"] = response.status_code
                        exchange.save()
                        return response
                    await response.aread()
                    data = response.json()
                    usage = data.get("usage")
                    if isinstance(usage, dict):
                        exchange.receipt["usage"] = {k: v for k, v in usage.items() if type(v) is int
                            and k in {"input_tokens", "output_tokens", "total_tokens", "seconds"}} or None
                if calling:
                    exchange.sid = data["session"]["id"]
                elif exchange.mode != "record" or data["text"] == exchange.call.phrase:
                    # 听写草稿不落盘。仅原样认出已知短句时可重建相同的协议响应。
                    exchange.complete()
                return response

        return Client

    async def connect(self, url: str, **options):
        self.require(self.operation == "call" and bool(self.sid) and self.receipt["steps"] == ["https"]
                     and url == self.url.replace("https:", "wss:") + f"/{self.sid}/attach")
        self.begin("wss")
        socket = (ReplaySocket(self.sid, self.asset["frames"], self.call.expected_reply) if self.asset is not None
                  else await _NoRedirect(url, **options))
        exchange = self
        messages = aiter(socket)

        class Observed:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raw = await anext(messages)
                exchange.call.receive(json.loads(raw))
                if exchange.call.confirmed and not exchange.receipt.get("confirmed"):
                    exchange.receipt["confirmed"] = True
                    exchange.save()
                return raw

            async def send(self, raw):
                await socket.send(raw)
                exchange.call.send(json.loads(raw))

            async def close(self):
                await socket.close()
                exchange.complete()

        return Observed()

    def bind(self):
        from app.runtime import voice_live, voice_transcription
        from app.services.orchestration import voice_calls

        exchange = self

        class ObservedDelegations(voice_calls.Delegations):
            async def settle(self, did, receipt):
                await super().settle(did, receipt)
                exchange.call.accepted.add(did)
                if exchange.call.model_reply and receipt.execution_outcome == "completed":
                    identity, reply = exchange.call.model_reply
                    if (identity.session_id, identity.thread_id) != self.target:
                        return
                    exchange.receipt.update(model_call_id=identity.model_call_id, public_sha256=digest(reply),
                                            turn_id=receipt.turn_id,
                                            execution_id=receipt.execution_id, operation_id=receipt.operation_id)
                    exchange.save()

        voice_calls.Delegations = ObservedDelegations
        voice_live.httpx = voice_transcription.httpx = SimpleNamespace(**(vars(httpx) | {"AsyncClient": self.http_client()}))
        voice_live.connect = self.connect
