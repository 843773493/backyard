"""按工作区持有通话。挂断只释放媒体控制连接与观察，不停止 Thread。"""

import asyncio
import json
import logging
from uuid import uuid4

from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.abstractions.job_event_bus import JobEventBusProtocol
from app.abstractions.job_service import JobServiceProtocol
from app.runtime.voice_live import VOICES, append, attach
from app.schemas.voice_calls import VoiceAnswer, VoiceCallRequest, VoicePreview
from app.services.business.session_service import SessionService
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.session_messages import SessionMessageOrchestrator
from app.services.orchestration.voice_delegation import Delegations

logger = logging.getLogger(__name__)


class VoiceCalls:
    def __init__(
        self, config: ConfigService, sessions: SessionService, messages: SessionMessageOrchestrator,
        saver: RolloutCheckpointSaver, events: JobEventBusProtocol, jobs: JobServiceProtocol,
    ) -> None:
        self.config = config
        self.sessions = sessions
        self.messages = messages
        self.saver = saver
        self.events = events
        self.jobs = jobs
        self.scope = LifetimeScope("voice")
        self.calls: dict[str, asyncio.Future[object]] = {}

    def voices(self) -> list[str]:
        self.config.get_voice_model("realtime")
        return list(VOICES)

    async def open(self, offer: VoicePreview) -> VoiceAnswer:
        if isinstance(offer, VoiceCallRequest):
            await self.sessions.resolve_thread(offer.session_id, offer.thread_id)
        if len(self.calls) >= 8:
            raise ValueError("工作区通话数量已达上限，请先挂断其它通话")
        call_id = uuid4().hex
        ready = asyncio.get_running_loop().create_future()
        task = self.scope.start_task(lambda: self._run(call_id, offer, ready), label=call_id)
        self.calls[call_id] = task

        def done(_: asyncio.Future) -> None:
            self.calls.pop(call_id, None)
            if not ready.done():
                ready.cancel()

        task.add_done_callback(done)
        try:
            async with asyncio.timeout(30):
                return await ready
        except BaseException:
            await self.hang_up(call_id)
            raise

    async def _run(self, call_id: str, offer: VoicePreview, ready: asyncio.Future) -> None:
        try:
            model = await self.config.prepare_voice_model("realtime")
            async with attach(model, offer) as (answer, sid, socket):
                handler = Delegations(self, call_id, offer, socket) if isinstance(offer, VoiceCallRequest) else None
                if handler:
                    await self.events.register_durable_listener(handler.on_job)
                try:
                    if ready.cancelled():
                        return
                    ready.set_result(VoiceAnswer(call_id=call_id, sdp=answer))
                    async with asyncio.timeout(3600 if handler else 30), asyncio.TaskGroup() as group:
                        observer = group.create_task(handler.observe()) if handler else None
                        # WebRTC 可能要到浏览器应用 answer 后才开始。未接通时不接受委派。
                        async with asyncio.timeout(20):
                            started = json.loads(await anext(aiter(socket)))
                        if started["type"] != "session.started" or started["session"]["id"] != sid:
                            raise ConnectionError("通话服务端附接身份不符")
                        if not handler:
                            await append(socket, None, "你好，这是你选择的通话音色。", speak=True)
                        async for raw in socket:
                            event = json.loads(raw)
                            if event["type"] == "session.closed":
                                break
                            if event["type"] == "error":
                                raise ConnectionError("通话服务报告协议错误")
                            if handler:
                                async with handler.lock:
                                    await handler.receive(event)
                        if observer:
                            observer.cancel()
                finally:
                    if handler:
                        await self.events.unregister_durable_listener(handler.on_job)
        except Exception as error:  # noqa: BLE001 - 建连异常原样交回，存活期异常只输出脱敏分类。
            if not ready.done():
                ready.set_exception(error)
            else:
                # 协议错误正文及异常栈可能带有转写、协商信息或认证头。
                logger.warning("语音会话结束，原因类别 %s", type(error).__name__)

    async def hang_up(self, call_id: str) -> None:
        if task := self.calls.pop(call_id, None):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self) -> None:
        await self.scope.close()
