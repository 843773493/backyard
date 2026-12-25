"""执行队列输入携带并校验 Composer 本次发送的思考强度。"""

from __future__ import annotations

import pytest

from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import ExecutionQueueInput


def _input(**overrides: object) -> ExecutionQueueInput:
    return ExecutionQueueInput(
        execution_binding=TurnExecutionIdentity("job_1", "turn_1", "admit_1"),
        message_id="msg_1", agent_id="agent", model_plan_id="plan",
        queue_dispatch_policy="after_execution", gateway_id=None, request_id=None,
        created_at="2026-12-11T00:00:00+00:00", **overrides,
    )


def test_reasoning_effort_round_trips_through_queue_input_json():
    from dataclasses import asdict

    original = _input(reasoning_effort="xhigh")
    restored = ExecutionQueueInput.from_frozen_record(asdict(original))
    assert restored.reasoning_effort == "xhigh"
    assert _input().reasoning_effort is None


def test_reasoning_effort_rejects_unknown_level():
    with pytest.raises(ValueError, match="reasoning_effort"):
        _input(reasoning_effort="turbo")
