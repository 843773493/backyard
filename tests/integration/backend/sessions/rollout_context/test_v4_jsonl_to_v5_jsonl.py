"""压缩大原文在格式转换后仍按原页读取，跨过 32 KiB 边界后不留切片。"""

import sqlite3
from dataclasses import replace

import pytest

from app.domain.itemized.hashing import content_hash, payload_content_length
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.catalog.history_text_ranges import (
    INLINE_HISTORY_ITEM_BYTES,
    history_line_locators,
)
from app.services.infrastructure.rollout_context.storage.migrations.v4_jsonl_to_v5_jsonl import (
    read_v4_item,
)
from app.services.infrastructure.rollout_context.storage.migrations.views.v4_jsonl_to_v5_jsonl import (
    rebase_history_lines,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_line,
)
from app.services.mapping.itemized.canonical_langchain import project_compaction_summary
from app.services.mapping.itemized.history import compaction_history_fields
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414
)


def test_v4_summary_preserves_original_wrapper_without_inferring_output_order():
    frozen = "历史包装\r\n<summary>原始 &amp; 不可替换</summary>\n"
    payload = {"summary_id": "first", "view_revision": "checkpoint", "summary": frozen}
    envelope = {
        "format_version": 4, "record_type": "item", "item_id": "item-summary-first", "item_sequence": 4,
        "created_at": "2026-12-01T00:00:00Z", "semantic_kind": "compaction_summary",
        "status": "completed", "wire_role": "user", "payload_kind": "summary", "payload": payload,
        "producer_ref": {"producer_kind": "runtime", "producer_id": "checkpoint"}, "extensions": {},
        "projection_identity": {"projection_message_id": "first", "content_part_refs": []},
        "provenance_relations": [
            {"relation": "derived_from", "target_kind": "canonical_item", "target_id": key,
             "target_session_id": "session", "target_thread_id": "thread"}
            for key in ("output-b", "prior-summary", "output-a")
        ],
    }

    def read():
        digest = content_hash("summary", payload)
        return read_v4_item(
            canonical_json_line({**envelope, "content_hash": digest}), sequence=4, item_id=envelope["item_id"],
            catalog_hash=digest, payload_length=payload_content_length("summary", payload),
            source_revision=f"canonical:{envelope['item_id']}:{digest}",
        )

    converted = read()
    reopened = CanonicalItemRecord.from_dict(converted.to_dict())
    assert project_compaction_summary(reopened).content == frozen
    assert [relation.target_id for relation in reopened.provenance_relations] == ["output-b", "prior-summary", "output-a"]
    payload["summary"] = {"output_refs": []}
    with pytest.raises(ValueError, match="内联正文"):
        read()


@pytest.mark.parametrize("extra", [0, 1])
def test_rebase_large_history_preserves_line_numbers_and_rejects_changed_locators(registry_db, extra):
    saver, session, connection, _ = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    original, = saver.read_canonical_items(session, thread)
    base = replace(original, payload="索引边界")
    remaining = INLINE_HISTORY_ITEM_BYTES + extra - len(canonical_json_line(base.to_dict()))
    item = replace(base, payload=base.payload + "x" * remaining)
    encoded = canonical_json_line(item.to_dict())
    raw = canonical_json_line({
        **item.to_dict(), "format_version": 4, "content_hash": content_hash(item.payload_kind, item.payload),
    })
    assert len(raw) > INLINE_HISTORY_ITEM_BYTES and len(encoded) == INLINE_HISTORY_ITEM_BYTES + extra
    header = f"[{item.semantic_kind} {item.item_id}]"
    before = history_line_locators(raw, compaction_history_fields(item), header=header)
    # 为旧格式输入登记控制序号，普通 checkpoint 不再产生独立控制事件。
    sequence = saver._storage.storage._insert_control(
        connection, "checkpoint_created", "checkpoint", "v4-compaction", None, None, "v4-compaction",
        {"message_count": 1, "context_append_only": False}, "v4-history", item.created_at,
    )
    connection.execute(
        "INSERT INTO compaction_history_range_index(checkpoint_ns,line_start,line_count,adopted_control_sequence,"
        "source_session_id,source_thread_id,item_sequence) VALUES ('',17,?,?,?,?,?)",
        (len(before), sequence, session, thread, item.item_sequence),
    )
    connection.executemany(
        "INSERT INTO compaction_history_lines VALUES ('',17,?,?,?,?,?,?,?)",
        ((index, *locator) for index, locator in enumerate(before)),
    )
    connection.row_factory = sqlite3.Row
    connection.execute("SAVEPOINT altered")
    connection.execute("UPDATE compaction_history_lines SET source_offset=source_offset+1")
    with pytest.raises(ValueError, match="原文行坐标不一致"):
        rebase_history_lines(connection, item, raw, encoded)
    connection.execute("ROLLBACK TO altered")
    rebase_history_lines(connection, item, raw, encoded)
    assert tuple(connection.execute(
        "SELECT item_id,item_sequence,line_start,line_count FROM compaction_history_ranges",
    ).fetchone()) == (item.item_id, item.item_sequence, 17, len(before))
    lines = list(map(tuple, connection.execute(
        "SELECT prefix,source_offset,source_length,source_hash,quoted,literal FROM compaction_history_lines "
        "ORDER BY line_ordinal",
    )))
    if extra:
        assert lines == history_line_locators(encoded, compaction_history_fields(item), header=header)
        assert lines != before
    else:
        assert not lines
