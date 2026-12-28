"""主 Agent 给用户留存问题；回答始终经普通 Composer 发送。"""

from __future__ import annotations

import asyncio
import logging

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.user_question import (
    UserQuestionPageDTO,
    UserQuestionSummaryDTO,
)
from app.services.business.session_service import SessionService
from app.services.infrastructure.events.event_channel_service import (
    EventChannel,
    EventChannelService,
    EventChannelSpec,
    channel_name,
)
from app.services.infrastructure.rollout_context.execution.user_questions import (
    UserQuestionStore,
)
from app.services.infrastructure.workspace_state_store import WorkspaceActivityService


class UserQuestionService:
    def __init__(self, *, sessions: SessionService, store: UserQuestionStore, events: EventChannelService,
                 activity: WorkspaceActivityService) -> None:
        self.sessions = sessions
        self.store = store
        self.events = events
        self.activity = activity

    def channel(self, session_id: str, thread_id: str) -> EventChannel:
        return self.events.ensure_channel(EventChannelSpec(
            name=channel_name("user.questions", f"{session_id}:{thread_id}"), overflow_policy="gap", max_queue_size=8,
        ))

    async def assert_main_agent(self, session_id: str, thread_id: str) -> None:
        # 身份来自后端 catalog，模型不能通过参数指定接收者或假冒主 Agent。
        if thread_id != await self.sessions.resolve_main_thread(session_id):
            raise ValueError("仅主 Agent 可以给用户留言；子 Agent 请经父 Agent 转达")

    async def summary(self, session_id: str, thread_id: str) -> UserQuestionSummaryDTO:
        async with self.sessions.session_read_admission(session_id):
            await self.sessions.resolve_thread(session_id, thread_id)
            return await run_sync_shielded(self.store.summary, session_id, thread_id)

    async def page(self, session_id: str, thread_id: str, *, before: int | None, limit: int) -> UserQuestionPageDTO:
        async with self.sessions.session_read_admission(session_id):
            await self.sessions.resolve_thread(session_id, thread_id)
            return await run_sync_shielded(self.store.page, session_id, thread_id, before=before, limit=limit)

    async def create(self, session_id: str, thread_id: str, *, question_id: str, markdown: str,
                     model_call_id: str, turn_id: str | None) -> str:
        if not markdown.strip() or len(markdown.encode("utf-8")) > 64 * 1024:
            raise ValueError("留言须为非空 Markdown，且不超过 64 KiB")

        async def save_and_notify() -> None:
            created = await asyncio.to_thread(self.store.create, session_id, thread_id,
                question_id=question_id, markdown=markdown, model_call_id=model_call_id, turn_id=turn_id)
            if created:
                self._publish(session_id, thread_id, True)
                # 留言已提交。通知故障不能让模型误以为需要重新提问。
                try:
                    self.activity.append(event_id=f"question:{session_id}:{thread_id}:{question_id}",
                        session_id=session_id, thread_id=thread_id, status="question_created", summary="Agent 有新留言")
                except Exception:
                    logging.getLogger(__name__).exception("留言已保存，工作区活动发布失败: question_id=%s", question_id)

        async with self.sessions.session_write_admission(session_id):
            await self.assert_main_agent(session_id, thread_id)
            # 写入期间收到打断也要完成提交后的通知，再释放会话。
            await run_cleanup_shielded(save_and_notify, propagate_cancel=True)
            return question_id

    async def delete(self, session_id: str, thread_id: str, question_id: str | None = None) -> UserQuestionSummaryDTO:
        async with self.sessions.session_write_admission(session_id, thread_id=thread_id):
            await self.sessions.resolve_thread(session_id, thread_id)
            try:
                summary = await run_sync_shielded(self.store.delete, session_id, thread_id, question_id)
            except asyncio.CancelledError:
                self._publish(session_id, thread_id, True)
                raise
            self._publish(session_id, thread_id, summary)
            return summary

    def _publish(self, session_id: str, thread_id: str, event: UserQuestionSummaryDTO | bool) -> None:
        channel = self.events.find_channel(channel_name("user.questions", f"{session_id}:{thread_id}"))
        if channel is not None:
            channel.publish(event)
