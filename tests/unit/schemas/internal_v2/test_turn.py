from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.schemas.internal_v2.common import JobStatus
from app.schemas.internal_v2.turn import (
    InternalExecutionHistoryDTO,
    TurnBaseDTO,
    TurnCursorDTO,
    TurnDetailBatchRequest,
    TurnDetailDTO,
    TurnHistoryLoadRequest,
    TurnHistoryPageDTO,
    TurnSummaryDTO,
    TurnThinkingBlockDTO,
    TurnUserMessageSummaryDTO,
)


@pytest.mark.parametrize("conflict", [
    {"turn_ids": ["turn_1"]}, {"tool_call_ids": ["call_1"]},
    {"anchor_turn_id": "turn_1"}, {"turns": 1},
    {"before_turns": 0}, {"after_turns": 1},
    {"direction": "head"}, {"direction": "after"}, {"direction": "around"},
    {"direction": "older"}, {"include": ["text"]}, {"include": []},
])
def test_execution_report_rejects_mixed_selectors_and_non_internal_include(conflict: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="execution_id"):
        TurnHistoryLoadRequest.model_validate({"execution_id": "report_1", **conflict})


def _turn_fields() -> dict[str, object]:
    now = datetime.now(UTC)
    return {
        "turn_id": "turn_1",
        "job_id": "job_1",
        "session_id": "session_1",
        "ordinal": 1,
        "root_logical_item_ordinal": 0,
        "source_view_id": "view_1",
        "source_view_revision": 1,
        "revision": 1,
        "status": JobStatus.completed,
        "source_message_ids": ["message_1"],
        "merged_job_ids": [],
        "created_at": now,
        "updated_at": now,
    }


def test_turn_summary_has_stable_job_identity() -> None:
    summary = TurnSummaryDTO.model_validate(_turn_fields())

    assert summary.turn_id == "turn_1"
    assert summary.job_id == "job_1"
    assert summary.items_view == "summary"


def test_turn_rejects_aliased_turn_and_job_identity() -> None:
    values = _turn_fields()
    values["turn_id"] = values["job_id"]

    with pytest.raises(ValidationError, match="Turn ID 与实际执行 Job ID 必须独立"):
        TurnBaseDTO.model_validate(values)


@pytest.mark.parametrize("field", ["turn_id", "job_id"])
@pytest.mark.parametrize("value", ["", " "])
def test_turn_rejects_empty_identity(field: str, value: str) -> None:
    values = {**_turn_fields(), field: value}
    with pytest.raises(ValidationError):
        TurnBaseDTO.model_validate(values)


def test_turn_detail_batch_is_bounded_and_unique() -> None:
    with pytest.raises(ValidationError):
        TurnDetailBatchRequest(turn_ids=[f"job_{index}" for index in range(5)])
    with pytest.raises(ValidationError, match="turn_ids 不能重复"):
        TurnDetailBatchRequest(turn_ids=["job_1", "job_1"])


def test_turn_cursor_freezes_owner_and_both_ordinal_lanes() -> None:
    cursor = TurnCursorDTO(
        session_id="session_1",
        thread_id="thread_1",
        checkpoint_ns="",
        rollout_id="rollout_1",
        projection_epoch=2,
        view_id="view_1",
        history_view_revision=0,
        turn_read_upper_bound=3,
        logical_item_read_upper_bound=0,
        direction="before",
        query_mode="linear",
        effective_include=("internal",),
        turn_ordinal=2,
        logical_item_ordinal=0,
    )

    assert cursor.direction == "before"
    assert cursor.version == 3
    assert cursor.turn_ordinal == 2
    assert cursor.logical_item_ordinal == 0


def test_turn_summary_rejects_unbounded_preview_and_lists() -> None:
    fields = _turn_fields()
    fields.update(
        {
            "response_preview": "x" * 1001,
            "source_message_ids": [f"message_{index}" for index in range(33)],
        }
    )

    with pytest.raises(ValidationError):
        TurnSummaryDTO.model_validate(fields)


def test_turn_details_preserve_more_than_32_thinking_blocks() -> None:
    fields = _turn_fields()
    blocks = [
        TurnThinkingBlockDTO(kind="summary", text=f"block-{index}")
        for index in range(33)
    ]

    summary = TurnSummaryDTO.model_validate({**fields, "thinking_blocks": blocks})
    detail = TurnDetailDTO.model_validate({**fields, "thinking_blocks": blocks})

    assert len(summary.thinking_blocks) == 33
    assert len(detail.thinking_blocks) == 33


def test_user_message_summary_has_no_content_metadata_or_data_url() -> None:
    message = TurnUserMessageSummaryDTO(
        message_id="message_1",
        preview="x" * 500,
        content_truncated=True,
        attachment_count=1,
        created_at=datetime.now(UTC),
    )

    payload = message.model_dump(mode="json")
    assert "content" not in payload
    assert "metadata" not in payload
    assert "attachments" not in payload
    assert "data_url" not in str(payload)
