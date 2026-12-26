"""单次通话的委派水位与 Thread 输入回执。"""

from __future__ import annotations

import asyncio
import json
import re
from hashlib import sha256
from typing import TYPE_CHECKING

from backyard_plugin_sdk.failures import redact_failure_text
from websockets.asyncio.client import ClientConnection

from app.core.job_event_bus import EventType
from app.core.shielded_cleanup import run_sync_shielded
from app.runtime.voice_live import append
from app.schemas.event import Event
from app.schemas.internal_v2.message import (
    ComposerInputAccepted,
    MessageCreateRequest,
    MessageRunRequest,
    RunOptions,
)
from app.schemas.voice_calls import VoiceCallRequest
from app.services.orchestration.session_messages import ComposerInputNotReceived

if TYPE_CHECKING:
    from app.services.orchestration.voice_calls import VoiceCalls

# 只允许明确指示；确认词不能在语音通道中充当审批。
_AMBIGUOUS = re.compile(
    r"(?:嗯+|好的?|是的?|可以|确认|同意|批准|允许|继续|那[个样]|这[个样]|照做|做吧|做一下|"
    r"(?:帮我|请)?(?:处理|修改|执行|做|看|检查)(?:一下)?(?:这个|那个|它)?(?:吧|就好)?|"
    r"你好|谢谢|ok(?:ay)?|yes|no|approve|do (?:it|that)|go ahead|thanks?)", re.IGNORECASE,
)
_ROLES = {"session.input_transcript.delta": "用户", "session.output_transcript.delta": "语音助手"}
_TERMINAL = {EventType.JOB_COMPLETED, EventType.JOB_CANCELLED, EventType.JOB_FAILED}
_CLARIFY = "请重新说明具体任务和目标。工具审批请在原会话操作。"


class Transcript:
    """按委派时间切分最近两分钟、最多 16 KiB 的完整交接上下文。"""

    def __init__(self) -> None:
        self.parts: dict[str, tuple[int, int, str, str]] = {}
        self.size = 0
        self.floor = -1
        self.missing = False

    def add(self, event: dict) -> None:
        key = event["event_id"]
        start, end, delta = event["start_ms"], event["end_ms"], event["delta"]
        if key in self.parts or start < self.floor or end <= self.floor or not delta:
            return
        if not 0 <= start <= end or len(key) > 256:
            raise ValueError("转写时间或身份无效")
        if len(self.parts) >= 4096 or self.size + len(delta.encode()) > 16384:
            self.missing = True
            return
        self.size += len(delta.encode())
        self.parts[key] = (start, end, _ROLES[event["type"]], delta)

    def freeze(self, offset: int) -> str | None:
        if offset <= self.floor:
            return None
        rows: list[dict[str, str]] = []
        invalid = self.missing
        for start, end, role, text in self.parts.values():
            if start >= offset:
                continue
            if start < offset - 120000 or end > offset:
                invalid = True
                break
            if not rows or rows[-1]["角色"] != role:
                rows.append({"角色": role, "文字": ""})
            rows[-1]["文字"] += text
        if invalid:
            self.consume(offset)
            return None
        if not rows or rows[-1]["角色"] != "用户":
            return None
        task = rows[-1]["文字"].strip(" \n\t,.!?。，！？")
        if len(task) < 2 or _AMBIGUOUS.fullmatch(task) or not any(c.isalnum() for c in task):
            return None
        return ("外部语音委派。仅执行最后一段用户明确提出的任务，前文和助手发言只作背景。"
                "有歧义请先询问，语音不能批准工具。\n" + json.dumps(rows, ensure_ascii=False))

    def consume(self, offset: int) -> None:
        self.floor = offset
        self.missing = False
        self.parts = {key: part for key, part in self.parts.items() if part[0] >= offset}
        self.size = sum(len(part[3].encode()) for part in self.parts.values())


class Delegations:
    def __init__(self, owner: VoiceCalls, call_id: str, target: VoiceCallRequest, socket: ClientConnection) -> None:
        self.owner = owner
        self.call_id = call_id
        self.target = (target.session_id, target.thread_id)
        self.socket = socket
        self.transcript = Transcript()
        self.seen: set[str] = set()
        self.pending: dict[str, str] = {}
        self.reported: set[str] = set()
        self.awaiting_ack: dict[str, str] = {}
        self.changed = asyncio.Event()
        self.lock = asyncio.Lock()
        self.unknown: tuple[str, int] | None = None

    async def on_job(self, event: Event) -> None:
        if (event.type in _TERMINAL | {EventType.JOB_STARTED, EventType.STATUS_CHANGE}
                and event.payload.session_id == self.target[0] and self.pending):
            self.changed.set()

    async def receive(self, event: dict) -> None:
        kind = event["type"]
        if kind in _ROLES:
            self.transcript.add(event)
            return
        if kind == "session.commentary.appended":
            # 只确认服务端已接收播报请求。媒体是否实际播放由客户端核验。
            self.awaiting_ack.pop(event.get("client_event_id"), None)
            return
        if kind != "session.delegation.created":
            return
        did = event["delegation"]["id"]
        if did in self.seen:
            if did in self.pending:
                self.changed.set()
            return
        if not did or len(did) > 256 or len(self.seen) >= 256:
            raise ValueError("通话委派身份无效或已超过本次通话上限")
        self.seen.add(did)
        offset = event["offset_ms"]
        if self.unknown or len(self.pending) >= 4:
            await append(self.socket, did, "仍有待核实的委派，请稍后再试。", speak=True)
            return
        content = self.transcript.freeze(offset)
        if not content:
            await append(self.socket, did, _CLARIFY, speak=True)
            return
        await append(self.socket, did, "正在核对原会话是否接收，请等待回执。", speak=False)
        operation = "voice:" + sha256(f"{self.call_id}:{did}".encode()).hexdigest()
        request = MessageRunRequest(
            message=MessageCreateRequest(content=content, metadata={"voice_source": {
                "call_id": self.call_id, "delegation_id": did,
            }}),
            operation_id=operation, run=RunOptions(delivery="start_or_steer_turn"),
        )
        self.pending[did] = operation
        self.unknown = (did, offset)
        try:
            receipt = await self.owner.messages.submit_user_message(
                self.target[0], request, thread_id=self.target[1],
            )
        except Exception:  # noqa: BLE001 - 任何失去提交回执的异常都必须按原身份对账。
            # 请求丢响应时只查询原操作，禁止重复提交。
            receipt = (await self.owner.messages.message_submission(*self.target, operation)).accepted
        if isinstance(receipt, ComposerInputNotReceived):
            del self.pending[did]
            self.unknown = None
            await append(self.socket, did, "原会话未接收，请检查会话状态后重新说明。", speak=True)
        elif receipt is None:
            await append(self.socket, did, "接收状态未知，请在原会话核实。", speak=True)
        else:
            await self.settle(did, receipt)

    async def settle(self, did: str, receipt: ComposerInputAccepted) -> None:
        if (receipt.operation_id != self.pending[did]
                or (receipt.session_id, receipt.thread_id) != self.target):
            raise ValueError("语音委派回执与原目标不符")
        if self.unknown and self.unknown[0] == did:
            self.transcript.consume(self.unknown[1])
            self.unknown = None
            paused = self.owner.jobs.advancement_paused(*self.target)
            await append(self.socket, did, "已接收，原会话暂停中。" if paused else "已接收，等待执行结果。", speak=False)
        if receipt.disposition in {"withdrawn", "not_applied"}:
            del self.pending[did]
            await append(self.socket, did, "该委派未被采用。", speak=True)
            return
        if not receipt.execution_id or receipt.execution_outcome in (None, "unknown"):
            return
        del self.pending[did]
        if receipt.execution_id in self.reported:
            status = "等待服务端确认" if receipt.execution_id in self.awaiting_ack.values() else "服务端已接收"
            await append(self.socket, did, f"该输入共用同一次执行，结果播报请求{status}。", speak=False)
            return
        self.reported.add(receipt.execution_id)
        if receipt.execution_outcome == "completed":
            text, _ = await run_sync_shielded(
                self.owner.saver.execution_output, *self.target, receipt.execution_id, final_only=True,
            )
            public = redact_failure_text(text).strip()
            result = public or "执行结束，没有可播报的正文。"
        else:
            result = f"原会话执行已结束，状态为 {receipt.execution_outcome}。请在原会话查看。"
        # 每条最多 500 tokens。按 UTF-8 字节保守限制，并保持单次播报。
        if len(result.encode()) > 500:
            result = result.encode()[:450].decode(errors="ignore") + "…完整结果请查看原会话。"
        event_id = await append(self.socket, did, result, speak=True)
        self.awaiting_ack[event_id] = receipt.execution_id

    async def observe(self) -> None:
        while True:
            await self.changed.wait()
            self.changed.clear()
            async with self.lock:
                for did, operation in tuple(self.pending.items()):
                    result = await self.owner.messages.message_submission(*self.target, operation)
                    if result.accepted:
                        await self.settle(did, result.accepted)
