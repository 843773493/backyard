"""工作区内的临时执行端。通道、消息绑定与机器回执均不跨断线或 Job 恢复。"""
from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from app.core.execution_admission_context import require_current_execution_admission
from app.core.execution_identity import require_current_gateway_id
from app.protocol.event_stream import encode_event
from app.schemas.internal_v2.message import (
    ClientActionReadyDTO,
    ClientActionReplyDTO,
    ClientActionRequestDTO,
)

MACHINE_REPLY_TIMEOUT_SECONDS = 3
# 安装与启用会完成包校验、配置提交和实际状态回读，仍只允许等待原窗口的机器回执。
PACKAGE_REPLY_TIMEOUT_SECONDS = 15


@dataclass
class _Pending:
    result: asyncio.Future[dict]
    started: bool = False

    def unavailable(self) -> dict:
        return {"state": "unknown" if self.started else "unavailable"}


@dataclass
class _Channel:
    gateway: str
    events: asyncio.Queue[ClientActionRequestDTO] = field(default_factory=lambda: asyncio.Queue(16))
    pending: dict[str, _Pending] = field(default_factory=dict)
    messages: dict[tuple[str, str, str], str] = field(default_factory=dict)
    closed: bool = False


@dataclass(frozen=True)
class _Origin:
    channel: _Channel
    operation_id: str
    session_id: str
    thread_id: str
    job_id: str


_origin: ContextVar[_Origin | None] = ContextVar("composer_origin", default=None)


class ClientActions:
    def __init__(self) -> None:
        self._channels: dict[str, _Channel] = {}

    async def subscribe(self) -> AsyncIterator[str]:
        key = secrets.token_hex(32)
        channel = self._channels[key] = _Channel(require_current_gateway_id("客户端订阅"))
        try:
            yield encode_event("ready", ClientActionReadyDTO(channel=key))
            while True:
                action = await channel.events.get()
                if action.action_id in channel.pending:
                    yield encode_event("action", action)
        finally:
            del self._channels[key]
            channel.closed = True
            channel.messages.clear()
            for pending in channel.pending.values():
                if not pending.result.done():
                    pending.result.set_result(pending.unavailable())

    def bind(self, key: str, session_id: str, thread_id: str, message_id: str, operation_id: str) -> None:
        channel = self._channels.get(key)
        if channel is None or channel.gateway != require_current_gateway_id("客户端绑定"):
            raise PermissionError("发起窗口已断开或不属于当前 Gateway")
        # 从未提升为独立 Job 的引导、撤回输入也只在原窗口中有限保留。
        if len(channel.messages) >= 256:
            del channel.messages[next(iter(channel.messages))]
        channel.messages[session_id, thread_id, message_id] = operation_id

    @contextmanager
    def execution(self, session_id: str, thread_id: str, message_id: str, job_id: str) -> Iterator[None]:
        origin = None
        for channel in self._channels.values():
            operation_id = channel.messages.pop((session_id, thread_id, message_id), None)
            if operation_id is not None:
                origin = _Origin(channel, operation_id, session_id, thread_id, job_id)
                break
        token = _origin.set(origin)
        try:
            yield
        finally:
            _origin.reset(token)

    def reply(self, reply: ClientActionReplyDTO) -> None:
        channel = self._channels.get(reply.channel)
        pending = channel.pending.get(reply.action_id) if channel else None
        if (not channel or channel.gateway != require_current_gateway_id("客户端回执")
                or not pending or pending.result.done()):
            raise PermissionError("客户端动作已失效")
        if reply.phase == "begin":
            if pending.started or reply.result:
                raise PermissionError("客户端动作已开始或开始回执无效")
            pending.started = True
        else:
            if not pending.started and reply.result.get("state") in ("applied", "not_effective"):
                raise PermissionError("写入回执缺少原窗口开始确认")
            pending.result.set_result(reply.result)


def _current_origin() -> _Origin | None:
    origin = _origin.get()
    if not origin or origin.channel.closed:
        return None
    admission = require_current_execution_admission()
    channel = origin.channel
    if (admission.execution_origin != "turn" or channel.gateway != require_current_gateway_id("客户端动作")
            or (admission.session_id, admission.thread_id, admission.job_id)
            != (origin.session_id, origin.thread_id, origin.job_id)):
        raise PermissionError("当前执行未绑定发起窗口")
    return origin


def client_action_required(reason: str, entry: str) -> dict:
    """用户只能从原入口另行办理，不向任何窗口投递待选内容。"""
    if _current_origin() is None:
        return {"state": "unavailable", "reason": f"发起窗口不可用，{reason}", "entry": entry}
    return {"state": "user_action_required", "reason": reason, "entry": entry}


async def request_client_action(kind: str, payload: dict) -> dict:
    if kind != "workbench_settings":
        raise ValueError("未登记的客户端机器动作")
    origin = _current_origin()
    if origin is None:
        return {"state": "unavailable"}
    channel = origin.channel
    if channel.events.full() or len(channel.pending) >= 16:
        return {"state": "busy"}
    action_id = secrets.token_hex(16)
    request = ClientActionRequestDTO(action_id=action_id, operation_id=origin.operation_id,
                                     session_id=origin.session_id, thread_id=origin.thread_id, kind=kind, payload=payload)
    pending = channel.pending[action_id] = _Pending(asyncio.get_running_loop().create_future())
    channel.events.put_nowait(request)
    try:
        timeout = PACKAGE_REPLY_TIMEOUT_SECONDS if payload.get("action") in ("install_package", "enable_plugin") else MACHINE_REPLY_TIMEOUT_SECONDS
        async with asyncio.timeout(timeout):
            return await pending.result
    except TimeoutError:
        return pending.unavailable()
    finally:
        del channel.pending[action_id]
