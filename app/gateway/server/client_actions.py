"""入口 Gateway 的临时客户端。通道密钥只允许原窗口回执，断线不转投。"""

import asyncio
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from app.protocol.event_stream import encode_event
from app.schemas.gateway.client_actions import (
    ClientActionDispatchDTO,
    ClientActionReadyDTO,
    ClientActionReplyDTO,
    ClientActionRequestDTO,
    ClientWindowDTO,
)

MACHINE_REPLY_TIMEOUT_SECONDS = 10


@dataclass
class _Pending:
    result: asyncio.Future[dict]
    started: bool = False

    def unavailable(self) -> dict:
        return {"state": "unknown" if self.started else "unavailable"}


@dataclass
class _Window:
    description: ClientWindowDTO
    reference: str = field(default_factory=lambda: secrets.token_hex(16))
    events: asyncio.Queue[ClientActionRequestDTO] = field(default_factory=lambda: asyncio.Queue(16))
    pending: dict[str, _Pending] = field(default_factory=dict)


class ClientActions:
    def __init__(self) -> None:
        self._windows: dict[str, _Window] = {}

    async def subscribe(self, description: ClientWindowDTO) -> AsyncIterator[str]:
        key = secrets.token_hex(32)
        window = self._windows[key] = _Window(description)
        try:
            yield encode_event("ready", ClientActionReadyDTO(channel=key))
            while True:
                action = await window.events.get()
                if action.action_id in window.pending:
                    yield encode_event("action", action)
        finally:
            del self._windows[key]
            for pending in window.pending.values():
                if not pending.result.done():
                    pending.result.set_result(pending.unavailable())

    def reply(self, reply: ClientActionReplyDTO) -> None:
        window = self._windows.get(reply.channel)
        pending = window.pending.get(reply.action_id) if window else None
        if not pending or pending.result.done():
            raise PermissionError("客户端动作已失效")
        if reply.phase == "begin":
            if pending.started or reply.result:
                raise PermissionError("客户端动作已开始或开始回执无效")
            pending.started = True
        else:
            if not pending.started and reply.result.get("state") in ("applied", "not_effective"):
                raise PermissionError("写入回执缺少原窗口开始确认")
            pending.result.set_result(reply.result)

    async def dispatch(self, command: ClientActionDispatchDTO) -> dict:
        windows = [w for w in self._windows.values() if command.kind in w.description.capabilities
                   and (command.client_ref is None or w.reference == command.client_ref)]
        target = command.payload.get("client_target")
        if target in ("web", "electron"):
            windows = [w for w in windows if w.description.host == target]
        listing = command.payload.get("action") == "list_clients"
        # 目前没有可信的当次发起窗口绑定。即便只剩一个候选也不据此推断。
        if listing or target == "current" or len(windows) != 1:
            return {"state": "listed" if listing else "ambiguous" if windows else "unavailable",
                    "clients": [{"client_ref": w.reference, **w.description.model_dump()} for w in windows[:32]],
                    "total": len(windows)}
        window, = windows
        if window.events.full() or len(window.pending) >= 16:
            return {"state": "busy"}
        action_id = secrets.token_hex(16)
        request = ClientActionRequestDTO(action_id=action_id, operation_id=command.operation_id,
                                         kind=command.kind, payload={k: v for k, v in command.payload.items() if k != "client_target"})
        pending = window.pending[action_id] = _Pending(asyncio.get_running_loop().create_future())
        window.events.put_nowait(request)
        try:
            async with asyncio.timeout(MACHINE_REPLY_TIMEOUT_SECONDS):
                result = await pending.result
        except TimeoutError:
            result = pending.unavailable()
        finally:
            del window.pending[action_id]
        return {**result, "client_ref": window.reference}
