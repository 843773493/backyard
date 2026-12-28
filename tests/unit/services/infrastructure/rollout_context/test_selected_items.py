"""试算窗口只观察本次选中的顺序与切点。"""

import pytest

from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
    SelectedItems,
)


def test_selected_items_keep_order_across_append_and_branch() -> None:
    first, second, third, alternative = (
        CanonicalItemRecord.create(
            item_id=f"item-{i}", item_sequence=i, semantic_kind="assistant_output",
            payload_kind="text", status="completed", payload=str(i),
            producer_ref={"producer_kind": "provider", "producer_id": "model"},
            turn_id="turn", turn_scope="turn_member", message_group_id=f"group-{i}",
            wire_role="assistant",
        )
        for i in range(1, 5)
    )
    rows = [second, first]
    trial = SelectedItems(rows, (alternative,), last_input=None)
    assert trial.extends(rows)
    assert not trial.extends(rows.copy())

    rows.append(third)
    current = SelectedItems(rows, (), last_input=None)
    assert current.extends(rows) and not trial.extends(rows)
    assert tuple(current) == (second, first, third)
    assert tuple(trial) == (second, first, alternative)
    assert trial[-1] is alternative
    assert trial[1:] == (first, alternative)
    assert trial[::-1] == (alternative, first, second)
    with pytest.raises(IndexError):
        trial[3]
