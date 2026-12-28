"""固定的 checkpoint 消息不能被其他归属或不同正文替代。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import CanonicalItemRecord
from app.prompting.factory import PromptSection, internal_message_factory
from app.services.infrastructure.rollout_context.checkpoint.codec import groups
from app.services.infrastructure.rollout_context.checkpoint.codec.pending_messages import (
    reference_message_write,
    restore_message_write,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.message_commit.prepare import (
    prepare_messages,
)
from app.services.infrastructure.rollout_context.checkpoint.message_commit.revisions import (
    resolve_message_group,
)

SESSION_ID = "session-admission-conflict"
THREAD_ID = "thread-admission-conflict"


def test_message_value_keeps_json_array_and_number_semantics() -> None:
    # 两种大整数均能被现有 JCS 接纳，序列化后表示同一个数字。
    left = {"args": [True, 1, 1_000_000_000_000_000_128], "text": "原件"}
    right = {"text": "原件", "args": (True, 1.0, 1_000_000_000_000_000_100)}
    assert groups.same_message_value(left, right) and groups.same_message_value(right, left)
    assert not groups.same_message_value(left, {**right, "args": (True, True, right["args"][2])})
    assert not groups.same_message_value({"a": None}, {"b": None})


@pytest.mark.parametrize("original,changed", [
    (AIMessage(content="相同长度"), AIMessage(content="替换正文")),
    (AIMessage(content="", tool_calls=[{"id": "call", "name": "tool", "args": {"enabled": True}}]),
     AIMessage(content="", tool_calls=[{"id": "call", "name": "tool", "args": {"enabled": 1}}])),
])
def test_frozen_message_rejects_changed_body_without_exposing_the_content(original, changed, monkeypatch) -> None:
    codec = LangChainMessageCodec()
    identity = {
        "message_id": "same-id", "turn_id": "turn", "execution_id": "execution",
        "model_call_id": "model", "timestamp": "2026-12-26T00:00:00+00:00",
    }
    group = codec.items_for_message(original, item_sequence=1, **identity)

    def reject_body_encoding(value):
        pytest.fail("普通消息重试不能为比较正文而再次编码")

    monkeypatch.setattr(groups, "canonical_json_bytes", reject_body_encoding)
    with closing(sqlite3.connect(":memory:")) as connection:
        def resolve(message):
            return resolve_message_group(
                connection, codec=codec, message=message,
                stored_group=group, explicit_anchor=group[-1].item_id, next_item_sequence=2,
                allow_revisions=False, **identity,
            )

        assert resolve(original) == (group, None, False)
        with pytest.raises(ValueError, match="canonical item 与 message projection 内容不一致") as error:
            resolve(changed)
        assert "相同长度" not in str(error.value) and "替换正文" not in str(error.value)
        assert connection.total_changes == 0


def test_pending_reference_cannot_equate_boolean_and_numeric_tool_arguments() -> None:
    original = AIMessage(id="tool-message", content="", tool_calls=[
        {"id": "call", "name": "tool", "args": {"enabled": True}},
    ])
    changed = original.model_copy(deep=True)
    changed.tool_calls[0]["args"]["enabled"] = 1
    codec = LangChainMessageCodec()
    canonical = codec.to_dict(original)

    def locate(_message):
        return {"item_id": "item-tool-message"}, canonical

    assert reference_message_write(changed, locate) is None
    reference = reference_message_write(original, locate)
    assert reference is not None
    reference["patch"]["changes"]["data"] = {"value": codec.to_dict(changed)["data"]}
    with pytest.raises(ValueError, match="不得改写 canonical 正文"):
        restore_message_write(reference, lambda _reference: canonical)


def _unexpected_read_item(*args: object, **kwargs: object) -> CanonicalItemRecord:
    raise AssertionError("新消息不能读取既有 canonical item")


def test_user_turn_admission_rejects_internal_human_message(tmp_path: Path) -> None:
    prompt = internal_message_factory.build(
        kind="generated_session_result",
        control="汇报已完成的内部子任务。",
        sections=(
            PromptSection("control_context", {"generated_session_id": "child-session"}),
            PromptSection("generated_session_result", "子任务结果正文。"),
        ),
        display_content="内部子任务已完成。",
    )
    message = HumanMessage(
        content=prompt.content,
        id="internal-notice-under-user-admission",
        response_metadata=prompt.metadata,
    )
    admission = ExecutionAdmission(
        session_id=SESSION_ID,
        thread_id=THREAD_ID,
        execution_id="execution-user-conflict",
        job_id="job-user-conflict",
        admission_idempotency_key="admission-user-conflict",
        execution_origin="turn",
        turn_id="turn-user-conflict",
    )
    owner = MutationIntentOwner(session_id=SESSION_ID, thread_id=THREAD_ID)
    jsonl = tmp_path / "messages.jsonl"
    jsonl.write_bytes(b"")

    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            "CREATE TABLE messages ("
            "message_id TEXT, message_sequence INTEGER, turn_id TEXT, execution_id TEXT, "
            "jsonl_offset INTEGER, jsonl_length INTEGER);"
            "CREATE TABLE item_catalog ("
            "item_id TEXT, jsonl_offset INTEGER, jsonl_length INTEGER, "
            "turn_id TEXT, execution_id TEXT);"
        )
        with (
            session_thread_owner_scope(owner, langgraph_thread_id=THREAD_ID),
            execution_admission_scope(admission, langgraph_thread_id=THREAD_ID),
            pytest.raises(
                RuntimeError,
                match="Turn execution admission 不得写入无 canonical 根的 internal HumanMessage",
            ),
        ):
            prepare_messages(
                connection=connection,
                jsonl=jsonl,
                codec=LangChainMessageCodec(),
                read_item=_unexpected_read_item,
                thread_id=THREAD_ID,
                messages=[message],
                last_message_sequence=0,
                next_item_sequence=1,
            )

        assert connection.execute("SELECT * FROM messages").fetchall() == []
        assert connection.execute("SELECT * FROM item_catalog").fetchall() == []
    assert jsonl.read_bytes() == b""
