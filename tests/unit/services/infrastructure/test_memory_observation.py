"""个人记忆的内部流协议和两跳共用的排序、续期规则。"""

import json
from dataclasses import replace

import pytest

from app.domain.itemized.hashing import sha256_jcs
from app.services.infrastructure.agent_memory.observation import MemoryEvent
from app.services.infrastructure.agent_memory.store import MemoryView, PublishedMemory
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    SOURCE_STALL_SECONDS,
    PersonalCursor,
    PersonalTarget,
)


@pytest.fixture
def snapshot():
    return MemoryEvent(
        gateway_id="gateway_" + "a" * 32, generation="1" * 32, sequence=3, kind="snapshot",
        target=PersonalTarget(gateway_id="gateway_" + "b" * 32, connection_id="rgw_a"),
        view=MemoryView.from_entries((
            PublishedMemory("c" * 32, "用户约定", 1), PublishedMemory(sha256_jcs("派生"), "派生记忆", 2),
        )), valid_for_seconds=SOURCE_STALL_SECONDS,
    )


def test_advance_and_rebind_follow_sequence_not_content_or_arrival(snapshot):
    cursor = PersonalCursor(snapshot.gateway_id)
    assert cursor.current(0) is None
    assert MemoryEvent.from_line(snapshot.encoded().encode()) == snapshot
    assert cursor.accept(snapshot, 1)
    later = snapshot.model_copy(update={
        "sequence": 8, "generation": "2" * 32, "target": PersonalTarget(gateway_id=snapshot.gateway_id),
        "view": MemoryView.from_entries(()),
    })
    assert cursor.accept(later, 2)
    assert not cursor.accept(snapshot, 3)
    assert not cursor.accept(later, 4)
    assert cursor.expires == 2 + SOURCE_STALL_SECONDS
    assert cursor.current(4) == (later.view, later.target)
    with pytest.raises(ValueError, match="冲突"):
        cursor.accept(snapshot.model_copy(update={"sequence": later.sequence}), 5)
    with pytest.raises(ValueError, match="不属于"):
        cursor.accept(snapshot.model_copy(update={"gateway_id": snapshot.target.gateway_id}), 5)
    unavailable = later.model_copy(update={
        "kind": "unavailable", "sequence": 9, "view": None, "target": None, "valid_for_seconds": 0,
    })
    assert cursor.accept(unavailable, 6)
    assert cursor.current(6) is None and not cursor.accept(later, 7)
    assert not cursor.accept(unavailable, 7)
    with pytest.raises(ValueError, match="冲突"):
        cursor.accept(later.model_copy(update={"sequence": 9}), 7)
    assert cursor.accept(later.model_copy(update={"sequence": 10}), 8)
    cursor.reset()
    assert cursor.current(9) is None and cursor.accept(snapshot, 9)


def test_only_matching_live_heartbeat_renews_remaining_time(snapshot):
    cursor = PersonalCursor(snapshot.gateway_id)
    beat = snapshot.model_copy(update={"kind": "heartbeat", "view": None, "valid_for_seconds": 2.5})
    with pytest.raises(ValueError, match="心跳"):
        cursor.accept(beat, 0)
    assert cursor.accept(snapshot, 1)
    for changed in ({"sequence": 4}, {"generation": "3" * 32}, {"target": PersonalTarget(gateway_id=snapshot.gateway_id)}):
        with pytest.raises(ValueError, match="心跳"):
            cursor.accept(beat.model_copy(update=changed), 2)
    assert cursor.accept(beat, 14)
    assert cursor.current(16) == (snapshot.view, snapshot.target)
    assert cursor.current(16.5) is None
    with pytest.raises(ValueError, match="心跳"):
        cursor.accept(beat, 16.5)
    assert not cursor.accept(snapshot, 17) and cursor.current(17) is None


def test_reject_invalid_or_unbounded_publication(snapshot):
    entry, other = snapshot.view.entries
    for entries in (
        (other, entry), (entry, entry), (replace(entry, memory_id="bad/id"),), (replace(entry, version=0),),
        (replace(entry, text="长" * 683),), tuple(PublishedMemory(f"{i:032x}", "记忆", 1) for i in range(33)),
        tuple(PublishedMemory(f"{i:032x}", "a" * 2048, 1) for i in range(8)),
    ):
        event = snapshot.model_copy(update={"view": MemoryView.from_entries(entries)})
        with pytest.raises(ValueError):
            MemoryEvent.from_line(event.encoded().encode())
    for patch in ({"kind": "heartbeat"}, {"kind": "unavailable"}, {"valid_for_seconds": 0},
                  {"valid_for_seconds": SOURCE_STALL_SECONDS + 1}, {"view": None}):
        with pytest.raises(ValueError):
            MemoryEvent.from_line(snapshot.model_copy(update=patch).encoded().encode())
    wire = json.loads(snapshot.encoded())
    wire["data"]["view"]["entries"][0]["version"] = True
    with pytest.raises(ValueError):
        MemoryEvent.from_line(json.dumps(wire).encode())
    wire["data"]["view"]["entries"][0].update(version=1, text="篡改")
    with pytest.raises(ValueError, match="内容修订"):
        MemoryEvent.from_line(json.dumps(wire).encode())
