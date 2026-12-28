"""消息流编排单测共用符合真实端口合同的 writer 与结果通知。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
def stream_writer():
    """保留调用 spy，同时遵守 writer.emit 返回已分配的身份的合同。"""
    def create(*, turn_stream_id: str = "stream_test") -> SimpleNamespace:
        sequence = 0

        async def emit(event_type, payload, *, on_committed=None, **identity):
            nonlocal sequence
            sequence += 1
            if on_committed is not None:
                await on_committed(event_type, payload)
            return {
                "type": event_type, "payload": payload, **identity,
                "session_id": "ses_test", "thread_id": "thr_stream",
                "turn_stream_id": turn_stream_id, "event_seq": sequence,
                "event_id": f"event-{sequence}", "emitted_at": datetime.now(UTC).isoformat(),
            }

        async def observe(operation, _payload):
            await operation()

        return SimpleNamespace(
            emit=AsyncMock(side_effect=emit), turn_stream_id=turn_stream_id,
            begin_delivery=AsyncMock(), finish_delivery=AsyncMock(),
            confirm_tool_results=Mock(),
            observe=observe,
        )

    return create


@pytest.fixture
def tool_result_sink() -> AsyncMock:
    """只镜像终态通知；真实 canonical 序列化仍由 Saver 集成测试覆盖。"""
    return AsyncMock(wraps=lambda completion: SimpleNamespace(
        tool_execution=completion.tool_execution,
        payload={"content": completion.content, "tool_outcome": completion.tool_outcome},
    ))
