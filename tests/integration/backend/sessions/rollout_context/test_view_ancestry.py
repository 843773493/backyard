"""真实 view owner 的父链与 jump 不扫描无关分支，损坏仍明确失败。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from app.core.sqlite_state import utc_now_text
from app.services.infrastructure.rollout_context.storage.catalog.turn_coordinates import (
    freeze_turn_coordinates,
    update_turn_coordinate,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_ancestry import (
    is_view_ancestor,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_membership import (
    ViewCatalog,
)
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.rollout_context.test_context_epoch_transition import (
    epoch_case as epoch_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_context_epoch_transition import (
    epoch_db as epoch_db,  # noqa: PLC0414
)


def test_view_ancestry_work_is_independent_of_unrelated_views(epoch_case, monkeypatch, request):
    case = epoch_case
    storage = case.saver._storage.storage
    parent = case.active_view()
    branch = case.connection.execute(
        "SELECT branch_id FROM context_views WHERE view_id=?", (parent,),
    ).fetchone()[0]
    canonical = storage.jsonl_path(case.owner.session_id, thread_id=case.owner.thread_id)
    original_bytes = canonical.read_bytes()
    original_parent = case.connection.execute("SELECT * FROM context_views WHERE view_id=?", (parent,)).fetchone()
    with case.scope():
        original_messages = case.saver.get_tuple(case.config).checkpoint["channel_values"]["messages"]
    measurements = []
    steps = 0

    def progress():
        nonlocal steps
        steps += 1
        return 0

    connect = storage._connect

    def observe(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_progress_handler(progress, 1)
        return connection

    previous = 0
    for count in (64, 2048):
        # 通过实际 owner 创建空历史分支，保持目标祖先链和 canonical 历史不变。
        with case.connection:
            for _ in range(count - previous):
                storage._create_view(case.connection, branch, None, (), utc_now_text(), view_kind="history_replay")
        previous = count
        measurement = {"unrelated_views": count}
        with monkeypatch.context() as patch, case.scope():
            patch.setattr(storage, "_connect", observe)
            steps = 0
            case.saver._storage.checkpoints.validate_context_view_chain(case.owner.thread_id, "", parent)
            measurement["validation_steps"] = steps
        for kind in ("active", "history_replay"):
            with case.connection:
                case.connection.set_progress_handler(progress, 1)
                steps = 0
                try:
                    child = storage._create_view(
                        case.connection, branch, parent, (), utc_now_text(), view_kind=kind,
                    )
                finally:
                    case.connection.set_progress_handler(None, 0)
                measurement[kind + "_steps"] = steps
            assert case.connection.execute(
                "SELECT lineage_depth FROM context_views WHERE view_id=?", (child,),
            ).fetchone()[0] == case.connection.execute(
                "SELECT lineage_depth+1 FROM context_views WHERE view_id=?", (parent,),
            ).fetchone()[0]
            assert is_view_ancestor(case.connection, parent, child)
        measurements.append(measurement)

    assert canonical.read_bytes() == original_bytes
    assert case.connection.execute("SELECT * FROM context_views WHERE view_id=?", (parent,)).fetchone() == original_parent
    with case.scope():
        restored = case.saver.get_tuple(case.config)
    assert restored.checkpoint["channel_values"]["messages"] == original_messages
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    (context.artifacts_dir / "ancestry-work.json").write_text(json.dumps(measurements, indent=2), encoding="utf-8")
    print(f"view ancestry work: {measurements}")
    for key in ("validation_steps", "active_steps", "history_replay_steps"):
        assert measurements[1][key] <= measurements[0][key] + 200, measurements


def test_turn_coordinates_share_frozen_views_and_split_on_write(epoch_case):
    case = epoch_case
    connection = case.connection
    storage = case.saver._storage.storage
    parent = case.active_view()
    branch, frozen_set = connection.execute(
        "SELECT branch_id,turn_set_sequence FROM context_views WHERE view_id=?", (parent,),
    ).fetchone()
    turns = connection.execute(
        "SELECT turn_id,logical_turn_ordinal,user_message_sequence,final_message_sequence,root_input_item_id "
        "FROM context_view_turns WHERE view_id=? ORDER BY logical_turn_ordinal", (parent,),
    ).fetchall()
    assert turns and frozen_set is not None
    turn_id, _, user_sequence, final_sequence, root_item_id = turns[-1]
    replacement_final = user_sequence if final_sequence is None else None
    assert replacement_final != final_sequence
    now = utc_now_text()
    with connection:
        active = storage._create_view(connection, branch, parent, (), now, view_kind="active")
        assert connection.execute(
            "SELECT turn_set_sequence FROM context_views WHERE view_id=?", (active,),
        ).fetchone() == (frozen_set,)
        update_turn_coordinate(connection, active, turn_id, user_sequence, replacement_final, root_item_id)
        assert dict(connection.execute(
            "SELECT view_id,final_message_sequence FROM context_view_turns "
            "WHERE turn_id=? AND view_id IN (?,?)", (turn_id, parent, active),
        )) == {parent: final_sequence, active: replacement_final}
        first, second = (
            storage._create_view(connection, branch, None, (), now, view_kind="history_replay")
            for _ in range(2)
        )
        freeze_turn_coordinates(connection, first, turns)
        freeze_turn_coordinates(connection, second, turns)
        assert connection.execute(
            "SELECT COUNT(DISTINCT turn_set_sequence) FROM context_views WHERE view_id IN (?,?)", (first, second),
        ).fetchone() == (1,)


def test_shared_turn_catalog_keeps_completeness_local_to_each_view(epoch_case):
    case = epoch_case
    storage = case.saver._storage.storage
    connection = case.connection
    parent = case.active_view()
    branch, = connection.execute("SELECT branch_id FROM context_views WHERE view_id=?", (parent,)).fetchone()
    selected = storage._view_message_sequences_from_connection(connection, parent)
    case.checkpoint("later", messages=[case.user, AIMessage(id="sibling", content="另一分支")])
    # 相同的用户消息对冻结父视图是完整的，独立选集则缺少后来写入的消息。
    catalog = ViewCatalog()
    with connection:
        inherited = storage._create_view(
            connection, branch, parent, (), utc_now_text(), view_kind="checkpoint", catalog=catalog,
        )
        independent = storage._create_view(
            connection, branch, None, selected, utc_now_text(), view_kind="checkpoint_messages", catalog=catalog,
        )
        assert dict(connection.execute(
            "SELECT view_id,logical_turn_count FROM context_views WHERE view_id IN (?,?,?)",
            (parent, inherited, independent),
        )) == {parent: 1, inherited: 1, independent: 0}


def test_view_skips_bound_long_parent_chain_queries(epoch_case):
    case = epoch_case
    storage = case.saver._storage.storage
    branch = case.connection.execute("SELECT branch_id FROM context_views WHERE view_id=?", (case.active_view(),)).fetchone()[0]
    now = utc_now_text()
    with case.connection:
        chain = []
        for _ in range(2049):
            chain.append(storage._create_view(
                case.connection, branch, chain[-1] if chain else None, (), now, view_kind="history_replay",
            ))
        other_branch = storage._create_view(
            case.connection, branch, chain[0], (), now, view_kind="history_replay",
        )
    for size in (32, 256, 2048):
        for depth in (0, 1, 2, size // 2 - 1, size // 2 + 1, size - 1, size):
            queries = []
            case.connection.set_trace_callback(queries.append)
            try:
                assert is_view_ancestor(case.connection, chain[depth], chain[size])
                assert not is_view_ancestor(case.connection, other_branch, chain[size])
            finally:
                case.connection.set_trace_callback(None)
            assert len(queries) <= 6 * size.bit_length(), (size, depth, len(queries))
    with case.scope():
        case.saver._storage.checkpoints.validate_context_view_chain(case.owner.thread_id, "", chain[-1])


@pytest.mark.parametrize("corruption,error", [
    ("cycle", "父链成环"),
    ("missing_parent", "引用不存在的 parent"),
    ("wrong_jump", "jump 非法"),
    ("wrong_depth", "jump 非法"),
])
def test_view_ancestry_corruption_fails_without_rewriting_history(epoch_case, corruption, error):
    case = epoch_case
    storage = case.saver._storage.storage
    view = case.active_view()
    canonical = storage.jsonl_path(case.owner.session_id, thread_id=case.owner.thread_id)
    original_bytes = canonical.read_bytes()
    assert case.connection.execute("SELECT parent_view_id FROM context_views WHERE view_id=?", (view,)).fetchone()[0]
    with case.connection:
        if corruption in {"cycle", "missing_parent"}:
            case.connection.execute(
                "UPDATE context_views SET parent_view_id=? WHERE view_id=?",
                (view if corruption == "cycle" else "missing-parent", view),
            )
        elif corruption == "wrong_jump":
            case.connection.execute(
                "UPDATE context_views SET lineage_skip_sequence=creation_sequence WHERE view_id=?", (view,),
            )
        else:
            case.connection.execute(
                "UPDATE context_views SET lineage_depth=1000000000 WHERE view_id=?", (view,),
            )
    original_database = tuple(case.connection.iterdump())
    with case.scope(), pytest.raises(RuntimeError, match=error):
        case.saver._storage.checkpoints.validate_context_view_chain(case.owner.thread_id, "", view)
    assert canonical.read_bytes() == original_bytes
    assert tuple(case.connection.iterdump()) == original_database
