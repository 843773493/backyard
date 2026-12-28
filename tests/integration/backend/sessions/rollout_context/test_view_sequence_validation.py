"""真实 checkpoint 只物化目标 membership；完整审计检查历史父边。"""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import empty_checkpoint

from app.core.sqlite_state import utc_now_text
from tests.integration.backend.sessions.rollout_context.test_context_epoch_transition import (
    epoch_case as epoch_case,  # noqa: PLC0414 - 按当前测试文件隔离真实存储
)
from tests.integration.backend.sessions.rollout_context.test_context_epoch_transition import (
    epoch_db as epoch_db,  # noqa: PLC0414 - 注入真实 SQLite/JSONL owner
)


def _put_counter(case, step):
    checkpoint = empty_checkpoint()
    checkpoint["id"] = f"range-counter-{step}"
    checkpoint["channel_values"] = {"counter": step}
    checkpoint["channel_versions"] = {"counter": str(step)}
    checkpoint["updated_channels"] = ["counter"]
    with case.scope():
        case.config = case.saver.put(
            case.config, checkpoint, {"source": "loop", "step": step}, checkpoint["channel_versions"],
        )


def test_saver_restores_only_target_membership_as_checkpoint_chain_grows(epoch_case):
    case = epoch_case
    messages = [case.user, *(AIMessage(id=f"range-message-{index}", content=f"冻结消息 {index}") for index in range(32))]
    case.checkpoint("range-messages", messages=messages)
    with case.scope():
        original_messages = case.saver.get_tuple(case.config).checkpoint["channel_values"]["messages"]
    storage = case.saver._storage.storage
    canonical = storage.jsonl_path(case.owner.session_id, thread_id=case.owner.thread_id)
    original_bytes = canonical.read_bytes()
    for step in range(1, 25):
        _put_counter(case, step)
        if step not in (4, 24):
            continue
        with case.scope():
            restored = case.saver.get_tuple(case.config)
        assert restored.checkpoint["channel_values"]["messages"] == original_messages
        assert restored.checkpoint["channel_values"]["counter"] == step
    assert canonical.read_bytes() == original_bytes


@pytest.fixture
def ancestry_case(epoch_case):
    case = epoch_case
    # 只改计数器会复用父选集。先实际追加一条消息，确保能破坏独立的父边。
    case.checkpoint("with-answer", messages=[case.user, AIMessage(id="answer", content="新消息")])
    view = case.connection.execute(
        "SELECT context_view_id FROM checkpoint_channels WHERE checkpoint_id=? AND channel_name='messages'",
        (case.config["configurable"]["checkpoint_id"],),
    ).fetchone()[0]
    parent = case.connection.execute("SELECT parent_view_id FROM context_views WHERE view_id=?", (view,)).fetchone()[0]
    assert parent is not None
    return case, view, parent


@pytest.mark.parametrize("missing_parent", [False, True])
def test_saver_defers_ancestor_corruption_to_full_validation(ancestry_case, missing_parent):
    case, view, parent = ancestry_case
    with case.scope():
        original_checkpoint = case.saver.get_tuple(case.config).checkpoint
    storage = case.saver._storage.storage
    canonical = storage.jsonl_path(case.owner.session_id, thread_id=case.owner.thread_id)
    original_bytes = canonical.read_bytes()
    with case.connection:
        case.connection.execute(
            "UPDATE context_views SET parent_view_id=? WHERE view_id=?",
            ("missing-view" if missing_parent else view, parent),
        )
    original_database = tuple(case.connection.iterdump())
    with case.scope():
        assert case.saver.get_tuple(case.config).checkpoint == original_checkpoint
    with pytest.raises(RuntimeError, match="context view parent 非法或成环"):
        storage.validate_index(case.owner.session_id, case.owner.thread_id)
    assert canonical.read_bytes() == original_bytes
    assert tuple(case.connection.iterdump()) == original_database


def test_deep_owner_created_view_chain_does_not_recurse_in_python(epoch_case):
    case = epoch_case
    storage = case.saver._storage.storage
    branch = case.connection.execute("SELECT branch_id FROM context_views WHERE view_id=?", (case.active_view(),)).fetchone()[0]
    view = None
    views = set()
    with case.connection:
        for _ in range(1024):
            view = storage._create_view(
                case.connection, branch, view, (), utc_now_text(), view_kind="checkpoint_messages",
                ordered_context_item_ids=(),
            )
            views.add(view)
    assert len(views) == 1024
    assert case.saver._storage.checkpoints.materialize_messages(
        case.owner.session_id, case.owner.thread_id, "", 0, context_ranges=((view, 0, 0),),
    ) == []
    with storage.validate_index(case.owner.session_id, case.owner.thread_id):
        pass


def test_full_checkpoint_restores_all_messages_as_history_grows(epoch_case):
    case = epoch_case
    messages = [case.user]
    for step in range(1, 13):
        messages.extend(AIMessage(id=f"full-{step}-{index}", content=f"消息 {step}-{index}") for index in range(8))
        case.checkpoint(f"full-{step}", messages=messages)
        if step not in (4, 12):
            continue
        # 经真实 Saver 入口重复读取，冻结 membership 必须保留完整消息及顺序。
        for _ in range(2):
            with case.scope():
                restored = case.saver.get_tuple(case.config)
            assert [(message.id, message.content) for message in restored.checkpoint["channel_values"]["messages"]] == [
                (message.id, message.content) for message in messages
            ]
    with case.saver._storage.storage.validate_index(case.owner.session_id, case.owner.thread_id):
        pass
