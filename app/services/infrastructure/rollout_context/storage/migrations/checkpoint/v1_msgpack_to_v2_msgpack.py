"""仅在候选事务内改写已发布的消息引用；原 pending 输入指纹保持不变。"""

import sqlite3
from collections.abc import Mapping
from hashlib import sha256

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from app.services.infrastructure.rollout_context.checkpoint.codec.pending_messages import (
    MESSAGE_REFERENCE_SERIALIZER,
    visit_message_write_references,
)
from app.services.infrastructure.rollout_context.checkpoint.durable.message_writes import (
    frozen_message_group,
    validate_message_reference,
    validate_pending_write,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
)

_V1_PREFIX = "canonical_message_write_v1:"


def migrate_pending_message_references(connection: sqlite3.Connection) -> None:
    owner = current_scope(connection)
    serde = JsonPlusSerializer()

    def migrate_group(reference: Mapping[str, object]) -> None:
        if not isinstance(reference, dict) or not isinstance(reference.get("group"), list):
            raise TypeError("pending message 引用缺少 group")
        coordinates = []
        for item_id, digest in reference["group"]:
            row = connection.execute(
                "SELECT item_sequence FROM item_catalog WHERE item_id=? AND content_hash=?", (item_id, digest),
            ).fetchone()
            if row is None:
                raise ValueError(f"pending message 原引用正文摘要不符: {item_id}")
            coordinates.append([item_id, row[0]])
        reference["group"] = coordinates
        frozen_message_group(connection, reference, owner=owner, checkpoint_ns=namespace)

    rows = connection.execute(
        "SELECT pending.rowid,checkpoint.checkpoint_ns,pending.task_id,pending.task_path,pending.write_index,"
        "pending.channel,pending.serializer_name,pending.value_blob,pending.value_length,pending.value_hash,"
        "pending.status,pending.created_at FROM pending_writes pending "
        "LEFT JOIN checkpoints checkpoint USING(checkpoint_id) WHERE pending.channel='messages' "
        "AND pending.serializer_name GLOB 'canonical_message_write_*' ORDER BY pending.rowid",
    )
    for rowid, namespace, *fields in rows:
        serializer, blob = validate_pending_write(tuple(fields))[4:6]
        if namespace is None or not serializer.startswith(_V1_PREFIX):
            raise ValueError(f"pending message 引用版本或所属 Checkpoint 无法核实: {rowid}")
        value = validate_message_reference(serde.loads_typed((serializer.removeprefix(_V1_PREFIX), blob)))
        visit_message_write_references(value["write"], migrate_group)
        kind, encoded = serde.dumps_typed(value)
        connection.execute(
            "UPDATE pending_writes SET serializer_name=?,value_blob=?,value_length=?,value_hash=? WHERE rowid=?",
            (MESSAGE_REFERENCE_SERIALIZER + kind, encoded, len(encoded), sha256(encoded).hexdigest(), rowid),
        )
