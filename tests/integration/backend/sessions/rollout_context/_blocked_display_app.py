"""只在受控后端拦住真实消息发布；工作区、工具和回放传输沿原入口执行。"""

# isort: off
from tests.support.e2e_control.tool_timing_backend_app import app

from app import container
from app.core.phase_observer import observe_phase, observe_phase_sync
from app.services.infrastructure.message_stream_store import MessageStreamStore, MessageStreamWriter
# isort: on

__all__ = ["app"]
_commit = MessageStreamWriter.commit
_emit = MessageStreamWriter.emit


async def _accept(self, event_type, payload, **kwargs):
    if event_type != "block.delta":
        return await _emit(self, event_type, payload, **kwargs)
    await observe_phase(self.session_id, "test.display.before_accept")
    receipt = await _emit(self, event_type, payload, **kwargs)
    # 暂停生产者，保证展示发布时正文块还没有结束。
    await observe_phase(self.session_id, "test.display.accepted")
    return receipt


async def _publish(self, event_type, *args, **kwargs):
    if event_type == "model.started":
        await observe_phase(kwargs["model_call_id"], "test.display.before_commit")
    if event_type == "block.delta":
        await observe_phase(self.session_id, "test.display.before_delta")
    event = await _commit(self, event_type, *args, **kwargs)
    if event_type == "block.delta":
        await observe_phase(self.session_id, "test.display.after_delta")
    if event_type in {"model.started", "tool.completed"}:
        await observe_phase(event["model_call_id"], "test.display.committed", details={
            "seq": event["event_seq"], "type": event_type,
        })
    return event


MessageStreamWriter.commit = _publish
MessageStreamWriter.emit = _accept


class _ObservedStreamStore(MessageStreamStore):
    async def mirror_terminal_result(self, turn_stream_id, admission, terminal, *, display_gap=False):
        if terminal.outcome == "completed":
            await observe_phase(admission.session_id, "test.display.before_terminal", details={
                "commit": terminal.commit_id, "execution": admission.execution_id,
            })
        return await super().mirror_terminal_result(turn_stream_id, admission, terminal, display_gap=display_gap)

    def _settle_stream(self, activities, stream_id, admission, terminal):
        # 此时终态已唤醒订阅者，历史交接尚未登记。
        observe_phase_sync(admission.session_id, "test.display.before_settle")
        super()._settle_stream(activities, stream_id, admission, terminal)
        observe_phase_sync(admission.session_id, "test.display.after_settle")


container.MessageStreamStore = _ObservedStreamStore
