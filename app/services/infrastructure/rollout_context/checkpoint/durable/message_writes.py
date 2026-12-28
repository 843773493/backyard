"""校验持久化的 pending 写入，并在发布事务内将暂存消息转为精确 canonical 引用。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from functools import cached_property
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from langchain_core.messages import BaseMessage
from langgraph.checkpoint.base import WRITES_IDX_MAP

from app.core.hashing import sha256_hex
from app.domain.itemized.identity.item_projection import ProjectionGroup
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    canonical_message_anchor,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.pending_messages import (
    MESSAGE_REFERENCE_PREFIX,
    MESSAGE_REFERENCE_SERIALIZER,
    reference_message_write,
    restore_message_write,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.message_groups import (
    find_message_locator,
    read_message_group,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.checkpoint.message_commit.prepare import (
        PreparedMessage,
    )
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


def validate_pending_write(
    row: tuple[object, ...],
) -> tuple[str, str, int, str, str, bytes, int, str, str, str]:
    """严格解码 pending_writes，防止复制或读取时吞掉损坏行。"""
    if len(row) != 10:
        raise RuntimeError(f"pending_writes 行字段数非法: {len(row)}")
    (
        task_id,
        task_path,
        write_index,
        channel,
        serializer,
        value_blob,
        value_length,
        value_hash,
        status,
        created_at,
    ) = row
    task_id = strict_text(task_id, field="pending_writes.task_id")
    task_path = strict_text(task_path, field="pending_writes.task_path")
    channel = strict_text(channel, field="pending_writes.channel")
    if not isinstance(write_index, int) or isinstance(write_index, bool):
        raise TypeError("pending_writes.write_index 必须是整数")
    if write_index < 0 and WRITES_IDX_MAP.get(channel) != write_index:
        raise ValueError("pending_writes 负索引必须匹配 LangGraph 控制通道")
    serializer = strict_text(serializer, field="pending_writes.serializer_name")
    if not isinstance(value_blob, (bytes, bytearray)):
        raise TypeError("pending_writes.value_blob 必须是 bytes")
    value_blob = bytes(value_blob)
    value_length = strict_non_negative_int(
        value_length, field="pending_writes.value_length"
    )
    if value_length != len(value_blob):
        raise RuntimeError(
            "pending_writes.value_length 与 value_blob 长度不一致: "
            f"task={task_id}, path={task_path}, index={write_index}"
        )
    value_hash = strict_text(value_hash, field="pending_writes.value_hash")
    if value_hash != sha256_hex(value_blob):
        raise RuntimeError(
            "pending_writes.value_hash 与 value_blob 不一致: "
            f"task={task_id}, path={task_path}, index={write_index}"
        )
    status = strict_text(status, field="pending_writes.status")
    if status != "pending":
        raise RuntimeError(f"pending_writes.status 非法: {status}")
    created_at = strict_text(created_at, field="pending_writes.created_at")
    return (
        task_id,
        task_path,
        write_index,
        channel,
        serializer,
        value_blob,
        value_length,
        value_hash,
        status,
        created_at,
    )


def _locator(connection: sqlite3.Connection, owner: tuple[str, str], item_id: str, checkpoint_ns: str) -> tuple:
    row = connection.execute(
        "SELECT item.jsonl_offset,item.jsonl_length,execution.session_id,execution.thread_id,message.message_id,"
        "item.message_group_id,item.item_sequence,json_extract(item.projection_manifest_json,'$.projection_group'),"
        "(SELECT checkpoint_ns FROM checkpoints WHERE commit_id=message.commit_id LIMIT 1),"
        "(SELECT ns.checkpoint_ns FROM turn_records t JOIN checkpoint_namespace_state ns "
        "ON ns.active_branch_id=t.source_branch_id WHERE t.turn_id=message.turn_id) "
        "FROM item_catalog item JOIN executions execution ON execution.execution_id=item.execution_id "
        "JOIN messages message ON message.jsonl_offset=item.jsonl_offset AND message.jsonl_length=item.jsonl_length "
        "WHERE item.item_id=?", (item_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"pending message canonical 引用缺失: {item_id}")
    require_historical_scope(connection, row[2], row[3], current_owner=owner)
    if any(namespace is not None and namespace != checkpoint_ns for namespace in row[8:]):
        raise ValueError(f"pending message canonical namespace 不一致: {item_id}")
    return row[:8]


def _verify_reference(reference: Mapping[str, object], actual: Mapping[str, object]) -> None:
    # Python 中 True、1.0 与 1 比较相等，只有原始整数才是有效的序号。
    if reference != actual or any(type(sequence) is not int for _, sequence in reference["group"]):
        raise ValueError(f"pending message canonical owner/namespace/序号不一致: {actual['item_id']}")


def frozen_message_group(
    connection: sqlite3.Connection, reference: Mapping[str, object], *,
    owner: tuple[str, str], checkpoint_ns: str,
) -> tuple[tuple[str, int], ...]:
    """按原消息坐标核对每个引用；正文由捕获选集按 locator 统一读校验。"""
    item_id = reference.get("item_id")
    if not isinstance(item_id, str):
        raise TypeError("pending message canonical 引用缺少 item_id")
    _, _, session, thread, message_id, group_id, sequence, manifest = _locator(connection, owner, item_id, checkpoint_ns)
    group = ((item_id, sequence),)
    if manifest is not None:
        size = ProjectionGroup.from_dict(json.loads(manifest)).size
        group = tuple(connection.execute(
            "SELECT item_id,item_sequence FROM item_catalog WHERE message_group_id=? ORDER BY item_sequence",
            (group_id,),
        ))
        if len(group) != size or group[-1][0] != item_id:
            raise ValueError(f"pending message canonical group 边界不一致: {item_id}")
    actual = {"session_id": session, "thread_id": thread, "checkpoint_ns": checkpoint_ns,
              "item_id": item_id, "message_id": message_id, "group": [list(item) for item in group]}
    _verify_reference(reference, actual)
    return group


class PendingMessageReferences:
    """只读本地 canonical；引用保留历史 owner，不按消息 ID 猜测最新版本。"""

    def __init__(self, storage: RolloutStorage, connection: sqlite3.Connection, *, session_id: str, thread_id: str, checkpoint_ns: str):
        self.storage = storage
        self.connection = connection
        self.owner = (session_id, thread_id)
        self.checkpoint_ns = checkpoint_ns

    @cached_property
    def jsonl_path(self) -> Path:
        session_id, thread_id = self.owner
        return self.storage.jsonl_path(session_id, self.checkpoint_ns, thread_id=thread_id)

    def _canonical(self, source: str | PreparedMessage) -> tuple[dict[str, object], Mapping[str, object]]:
        # 本事务已经核验过的组可复用原投影。独立写入与冷读仍按 locator 读盘校验。
        item_id = source if isinstance(source, str) else source[6][-1].item_id
        row = _locator(self.connection, self.owner, item_id, self.checkpoint_ns)
        if isinstance(source, str):
            with self.jsonl_path.open("rb") as stream:
                group = read_message_group(
                    self.connection, stream, offset=row[0], length=row[1], read_item=self.storage._read_item_at,
                )
            projected = self.storage._codec().project_message(group)
        else:
            projected, group = source[4], source[6]
        reference = {
            "session_id": row[2], "thread_id": row[3], "checkpoint_ns": self.checkpoint_ns,
            "item_id": item_id, "message_id": row[4],
            "group": [[item.item_id, item.item_sequence] for item in group],
        }
        return reference, projected

    def locate(self, message: BaseMessage, *, sources: Mapping[str, str | PreparedMessage]) -> tuple[dict[str, object], Mapping[str, object]] | None:
        anchor = canonical_message_anchor(message)
        if message.id in sources:
            source = sources[message.id]
            if anchor is None or anchor == (source if isinstance(source, str) else source[6][-1].item_id):
                return self._canonical(source)
            # 同一 logical ID 可以有多个版本。显式坐标始终指向原版。
        # 只需确认存在第二个版本；找到后即停，不统计同一 logical ID 的全部历史版本。
        if anchor is None and self.connection.execute(
            "SELECT 1 FROM messages WHERE message_id=? LIMIT 1 OFFSET 1", (message.id,),
        ).fetchone() is not None:
            # 原写入暂存到其 checkpoint 的正式发布事务取得版本坐标；不猜正文或 latest。
            return None
        locator = find_message_locator(
            self.connection, message.id, item_id=anchor,
        )
        if locator is None:
            return None
        row = self.connection.execute(
            "SELECT item_id FROM item_catalog WHERE jsonl_offset=? AND jsonl_length=?", locator[3:5],
        ).fetchone()
        return self._canonical(row[0])

    def encode_reference(
        self, original: tuple[str, bytes, int, str], sources: Mapping[str, str | PreparedMessage],
    ) -> tuple[str, bytes, int, str] | None:
        serializer, blob, length, digest = original
        # 保持官方序列化的容器语义（例如普通 tuple 重开后是 list）。
        value = self.storage.decode_value((serializer, blob))
        descriptor = reference_message_write(value, lambda message: self.locate(message, sources=sources))
        if descriptor is None:
            return None
        name, encoded, size, checksum = self.storage._encode({
            "original": {"serializer": serializer, "length": length, "hash": digest},
            "write": descriptor,
        })
        return MESSAGE_REFERENCE_SERIALIZER + name, encoded, size, checksum

    def read(self, reference: Mapping[str, object]) -> Mapping[str, object]:
        if not isinstance(reference.get("item_id"), str):
            raise TypeError("pending message canonical 引用缺少 item_id")
        actual, message = self._canonical(reference["item_id"])
        _verify_reference(reference, actual)
        return message

    def restore(self, serializer: str, blob: bytes) -> object:
        value = decode_message_reference(self.storage, serializer, blob)
        return restore_message_write(value["write"], self.read)


class PendingMessageBatch:
    """只在当前同步事务中暂留消息槽。即使同槽重试也逐次交给原插入逻辑核对。"""

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        self.slots: dict[
            tuple[str, str, str, str], list[Callable[[Mapping[str, str | PreparedMessage]], None]]
        ] = {}

    def apply(self, operation: Callable[..., object]) -> None:
        token = _batch.set(self)
        try:
            operation(writer_connection=self.connection)
        finally:
            _batch.reset(token)

    def finish(self) -> None:
        # 到原提交边界即结清。没有一起发布的正文只允许引用已经落盘的版本。
        for slots in self.slots.values():
            for insert in slots:
                insert({})


_batch: ContextVar[PendingMessageBatch | None] = ContextVar("pending_message_batch", default=None)


def insert_message_write(
    references: PendingMessageReferences, checkpoint_id: str,
    insert: Callable[[Mapping[str, str | PreparedMessage]], None],
) -> None:
    batch = _batch.get()
    if batch is None or batch.connection is not references.connection:
        insert({})
        return
    key = (*references.owner, references.checkpoint_ns, checkpoint_id)
    batch.slots.setdefault(key, []).append(insert)


def publish_message_write_references(
    references: PendingMessageReferences, *,
    parent_checkpoint_id: str,
    sources: Mapping[str, str | PreparedMessage],
) -> None:
    """JSONL/catalog 已在当前事务准备完毕；失败时引用与正文共同回滚。"""
    connection = references.connection
    if not connection.in_transaction:
        raise RuntimeError("pending message 引用发布必须属于 checkpoint 原事务")
    # 本次提交只消费声明的父 checkpoint 写入；旧分支的暂存正文仍原样保留，
    # 不能在每次提交中全表扫描、解码并顺便校验未消费的历史 pending。
    rows = connection.execute(
        "SELECT task_id,task_path,write_index,channel,serializer_name,value_blob,"
        "value_length,value_hash,status,created_at FROM pending_writes "
        "WHERE checkpoint_id=? AND channel='messages' AND substr(serializer_name,1,?)<>?",
        (parent_checkpoint_id, len(MESSAGE_REFERENCE_SERIALIZER), MESSAGE_REFERENCE_SERIALIZER),
    ).fetchall()
    for row in rows:
        validated = validate_pending_write(row)
        encoded = references.encode_reference(validated[4:8], sources)
        if encoded is None:
            continue
        connection.execute(
            "UPDATE pending_writes SET serializer_name=?,value_blob=?,value_length=?,value_hash=? "
            "WHERE checkpoint_id=? AND task_id=? AND task_path=? AND write_index=?",
            (*encoded, parent_checkpoint_id, *row[:3]),
        )
    batch = _batch.get()
    if batch is not None and batch.connection is connection:
        key = (*references.owner, references.checkpoint_ns, parent_checkpoint_id)
        for insert in batch.slots.pop(key, ()):
            insert(sources)


def decode_message_reference(storage: RolloutStorage, serializer: str, blob: bytes) -> dict[str, object]:
    if not serializer.startswith(MESSAGE_REFERENCE_SERIALIZER) or not serializer[len(MESSAGE_REFERENCE_SERIALIZER):]:
        raise ValueError("pending message 引用 serializer 非法")
    return validate_message_reference(storage.decode_value((serializer[len(MESSAGE_REFERENCE_SERIALIZER):], blob)))


def validate_message_reference(value: object) -> dict[str, object]:
    """当前读取与离线迁移共享原写入指纹和引用信封校验。"""
    if not isinstance(value, dict) or set(value) != {"original", "write"} or not isinstance(value["write"], dict):
        raise ValueError("pending message 引用 envelope 非法")
    original = value["original"]
    if (not isinstance(original, dict) or set(original) != {"serializer", "length", "hash"}
            or not isinstance(original["serializer"], str) or not original["serializer"]
            or original["serializer"].startswith(MESSAGE_REFERENCE_PREFIX)
            or type(original["length"]) is not int or original["length"] < 0
            or not isinstance(original["hash"], str) or len(original["hash"]) != sha256().digest_size * 2
            or any(character not in "0123456789abcdef" for character in original["hash"])):
        raise ValueError("pending message 原写入 fingerprint 非法")
    return value


def original_write_fingerprint(serializer: str, blob: bytes, length: int, digest: str, *, storage: RolloutStorage) -> tuple[str, int, str]:
    if not serializer.startswith(MESSAGE_REFERENCE_SERIALIZER):
        return serializer, length, digest
    original = decode_message_reference(storage, serializer, blob)["original"]
    return original["serializer"], original["length"], original["hash"]
