"""仅在已登记来源的私有候选中验证 v4 原件并迁移已提交坐标。"""

import json
import os
import sqlite3
from pathlib import Path

from app.core.sqlite_state import load_sql
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    content_hash,
)
from app.domain.itemized.records import CanonicalItemRecord, requires_item_hash
from app.services.infrastructure.rollout_context.storage.catalog.integrity import (
    validate_catalog_projection,
)
from app.services.infrastructure.rollout_context.storage.migrations.views.v4_jsonl_to_v5_jsonl import (
    rebase_history_lines,
)
from app.services.infrastructure.rollout_context.storage.schema_upgrade import (
    execute_atomic_schema_sql,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_line,
)


def convert_v4_envelope(envelope: dict) -> CanonicalItemRecord:
    """核验 v4 的全正文哈希。历史压缩摘要保留当时的完整包装，不推测派生输出顺序。"""
    if (envelope.get("format_version") != 4 or envelope.get("record_type") != "item"
            or envelope.get("content_hash") != content_hash(envelope["payload_kind"], envelope["payload"])):
        raise ValueError(f"v4 canonical Item 版本或正文摘要不符: {envelope.get('item_id')}")
    if envelope["semantic_kind"] == "compaction_summary" and not (
        isinstance(envelope["payload"], dict) and isinstance(envelope["payload"].get("summary"), str)
    ):
        raise ValueError("v4 压缩摘要缺少冻结的内联正文")
    envelope["format_version"] = 5
    if not requires_item_hash(envelope["semantic_kind"], envelope["payload"]):
        del envelope["content_hash"]
    return CanonicalItemRecord.from_dict(envelope)


def read_v4_item(
    raw: bytes, *, sequence: int, item_id: str, catalog_hash: str, payload_length: int, source_revision: str,
) -> CanonicalItemRecord:
    envelope = json.loads(raw)
    if (not isinstance(envelope, dict) or raw != canonical_json_bytes(envelope) + b"\n"
            or envelope.get("item_sequence") != sequence or envelope.get("item_id") != item_id
            or envelope.get("content_hash") != catalog_hash):
        raise ValueError(f"v4 canonical Item 与目录身份或摘要不符: {item_id}")
    item = convert_v4_envelope(envelope)
    if (source_revision != (item.source_revision or f"canonical:{item_id}:{catalog_hash}")
            or payload_length != item.payload_length):
        raise ValueError(f"v4 canonical Item 与目录来源或长度不符: {item_id}")
    return item


# backyard.migrations:rollout.canonical-jsonl:4:5
# backyard.plan:rollout-storage
def convert_canonical_v4(connection: sqlite3.Connection, source: Path, destination: Path) -> None:
    """逐行转写，临时映射仅留在候选事务；非行边界的引用由非空约束拒绝。"""
    meta = connection.execute(
        "SELECT rollout_format_version,committed_jsonl_offset FROM database_meta WHERE singleton_id=1",
    ).fetchone()
    if meta is None or meta[0] != 4 or meta[1] > source.stat().st_size:
        raise ValueError(f"v4 rollout 版本或已提交边界不符，保留原件: {source}")
    connection.execute(load_sql(__package__, "v4_jsonl_to_v5_jsonl.sql"))
    rows = connection.execute(
        "SELECT item_sequence,item_id,jsonl_offset,jsonl_length,content_hash,payload_length,source_revision,"
        "projection_manifest_json,tool_call_id FROM item_catalog ORDER BY item_sequence",
    )
    with source.open("rb") as original, destination.open("xb") as candidate:
        for sequence, item_id, offset, length, digest, payload_length, revision, projection, tool_call_id in rows:
            if offset != original.tell() or length <= 0 or offset + length > meta[1]:
                raise ValueError(f"v4 canonical Item 偏移或长度不符: {item_id}")
            raw = original.read(length)
            item = read_v4_item(
                raw, sequence=sequence, item_id=item_id, catalog_hash=digest,
                payload_length=payload_length, source_revision=revision,
            )
            validate_catalog_projection(
                item, connection=connection, projection_manifest_json=projection, tool_call_id=tool_call_id,
                relation_rows=connection.execute(
                    "SELECT relation_ordinal,relation,target_ref FROM canonical_item_relation_targets "
                    "WHERE item_sequence=? ORDER BY relation_ordinal", (sequence,),
                ).fetchall(),
            )
            encoded = canonical_json_line(item.to_dict())
            rebase_history_lines(connection, item, raw, encoded)
            connection.execute(
                "INSERT INTO rollout_offsets VALUES (?,?,?,?,?)",
                (offset, length, candidate.tell(), len(encoded), item.content_hash),
            )
            candidate.write(encoded)
        if original.tell() != meta[1]:
            raise ValueError(f"v4 rollout 目录没有覆盖全部提交范围: {source}")
        connection.execute("INSERT INTO rollout_offsets VALUES (?,0,?,0,NULL)", (meta[1], candidate.tell()))
        candidate.flush()
        os.fsync(candidate.fileno())
    execute_atomic_schema_sql(connection, load_sql(__package__, "v87_sqlite_to_v88_sqlite_offsets.sql"))
