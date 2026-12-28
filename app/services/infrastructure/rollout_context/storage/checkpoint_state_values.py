"""checkpoint 的不可变状态版本；引用和候选值在同一 SQLite 事务内核对。"""

from __future__ import annotations

import sqlite3
import struct
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from typing import TYPE_CHECKING

from pydantic import BaseModel

from app.core.hashing import sha256_hex
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


def collect_unreferenced_checkpoint_state_values(
    connection: sqlite3.Connection, *, candidates: AbstractSet[int] | None = None,
) -> int:
    """按通道绑定的 value_id 索引回收无引用值，无须解析历史视图。"""
    if candidates is not None and not candidates:
        return 0
    scope = "state.value_id IN (SELECT value FROM json_each(?)) AND " if candidates is not None else ""
    parameters = () if candidates is None else (canonical_json_text(sorted(candidates)),)
    return connection.execute(
        f"DELETE FROM checkpoint_state_values AS state WHERE {scope}NOT EXISTS ("
        "SELECT 1 FROM checkpoint_channel_bindings binding WHERE binding.value_id=state.value_id)",
        parameters,
    ).rowcount


class MissingCheckpointState(RuntimeError):
    """引用仍在，但被引用的非消息正文已丢失。"""


def read_state_value(
    connection: sqlite3.Connection, value_id: object, *, channel: str,
    version: str, checkpoint_ns: str, session_id: str, thread_id: str,
) -> tuple[str, bytes]:
    row = connection.execute(
        "SELECT session_id,thread_id,checkpoint_ns,channel_name,channel_version,"
        "serializer_name,value_blob,value_length,value_hash FROM checkpoint_state_values WHERE value_id=?",
        (value_id,),
    ).fetchone()
    require_historical_scope(connection, session_id, thread_id)
    return _checked_value(row, value_id, session_id, thread_id, checkpoint_ns, channel, version)


def _checked_value(
    row: tuple | None, value_id: object, session_id: str, thread_id: str,
    checkpoint_ns: str, channel: str, version: str,
) -> tuple[str, bytes]:
    if type(value_id) is not int or value_id <= 0:
        raise RuntimeError(f"checkpoint channel 版本引用非法: {channel}/{version}/{value_id}")
    if row is None or row[0] is None:
        raise MissingCheckpointState(f"checkpoint channel 版本正文缺失: {channel}/{version}/{value_id}")
    if row[:5] != (session_id, thread_id, checkpoint_ns, channel, version):
        raise RuntimeError(f"checkpoint channel 版本引用不匹配: {channel}/{version}/{value_id}")
    serializer, blob, length, digest = row[5:]
    if (not isinstance(serializer, str) or not serializer or not isinstance(blob, bytes)
            or type(length) is not int or length != len(blob) or sha256_hex(blob) != digest):
        raise RuntimeError(f"checkpoint channel BLOB 校验失败: {channel}/{version}/{value_id}")
    return serializer, blob


def require_checkpoint_state_values(
    connection: sqlite3.Connection, *, checkpoint_id: str | None = None,
    channels: frozenset[str] | None = None,
) -> frozenset[str]:
    """核对冻结引用；整份精简制品按相同引用去重，单个 seed 按主键定位。"""
    condition = "" if checkpoint_id is None else "AND channel.checkpoint_id=?"
    parameters = () if checkpoint_id is None else (checkpoint_id,)
    present: set[str] = set()
    for value, session, thread, namespace, channel, version, kind, state, view in connection.execute(
        "SELECT DISTINCT channel.value_id,channel.value_session_id,channel.value_thread_id,"
        "checkpoint.checkpoint_ns,channel.channel_name,channel.channel_version,channel.storage_kind,"
        "channel.value_state,channel.context_view_id "
        "FROM checkpoint_channels channel JOIN checkpoints checkpoint USING(checkpoint_id) "
        "WHERE channel.channel_name<>'messages' " + condition,
        parameters,
    ):
        if channels is not None and channel not in channels:
            continue
        if kind == "sqlite_value" and state == "absent" and (value, session, thread, view) == (None,) * 4:
            continue
        if kind != "sqlite_value" or state != "present" or view is not None:
            raise RuntimeError(f"checkpoint channel BLOB 校验失败: {channel}/{version}")
        read_state_value(connection, value, channel=channel, version=version,
                         checkpoint_ns=namespace, session_id=session, thread_id=thread)
        if channels is not None:
            present.add(channel)
    return frozenset(present)


def _builtin_equal(left: object, right: object) -> bool | None:
    """只对精确内置类型作结构比较；不信任扩展类型可能自定义的 __eq__。"""
    if type(left) is not type(right):
        return None
    if type(left) in (str, bytes, int, bool, type(None)):
        return left == right
    if type(left) is float:
        return struct.pack("!d", left) == struct.pack("!d", right)
    if isinstance(left, BaseModel):
        model = type(left)
        decorators = model.__pydantic_decorators__
        if (model.model_dump is not BaseModel.model_dump or decorators.field_serializers
                or decorators.model_serializers or decorators.computed_fields):
            return None
        # 官方 JsonPlus 以类身份和 model_dump() 编码普通 Pydantic 模型。
        # 完整字段与 extra 相等即可沿用；不调用用户 __eq__，也不重新生成大 dump。
        fields = _builtin_equal(left.__dict__, right.__dict__)
        extras = _builtin_equal(left.__pydantic_extra__, right.__pydantic_extra__)
        return True if fields is True and extras is True else None
    if type(left) is dict:
        if any(type(key) is not str for key in left) or any(type(key) is not str for key in right):
            return None
        if tuple(left) != tuple(right):
            return False
        pairs = ((left[key], right[key]) for key in left)
    elif type(left) in (list, tuple):
        if len(left) != len(right):
            return False
        pairs = zip(left, right, strict=True)
    else:
        return None
    unknown = False
    for first, second in pairs:
        equal = _builtin_equal(first, second)
        if equal is False:
            return False
        unknown |= equal is None
    return None if unknown else True


def inherit_state_values(
    storage: RolloutStorage, connection: sqlite3.Connection, *, parent_checkpoint_id: str,
    checkpoint_ns: str, versions: Mapping[str, str], values: Mapping[str, object],
) -> dict[str, tuple[int, str, str]]:
    """只读父检查点上同名同版本的候选，逐行核对并释放正文，只保留绑定。"""
    rows = connection.execute(
        "SELECT b.channel_name,b.channel_version,b.value_id,b.value_session_id,b.value_thread_id,"
        "v.session_id,v.thread_id,v.checkpoint_ns,v.channel_name,v.channel_version,"
        "v.serializer_name,v.value_blob,v.value_length,v.value_hash "
        "FROM checkpoints c CROSS JOIN json_each(?) requested "
        "CROSS JOIN checkpoint_channel_bindings b ON b.checkpoint_sequence=c.control_sequence "
        "AND b.channel_name=requested.key AND b.channel_version=requested.value "
        "LEFT JOIN checkpoint_state_values v ON v.value_id=b.value_id "
        "WHERE c.checkpoint_id=? AND c.checkpoint_ns=? AND b.value_state='present'",
        (canonical_json_text(versions), parent_checkpoint_id, checkpoint_ns),
    )
    checked = set()
    inherited = {}
    for row in rows:
        channel, version, value_id, session, thread = row[:5]
        if (session, thread) not in checked:
            require_historical_scope(connection, session, thread)
            checked.add((session, thread))
        frozen = _checked_value(row[5:], value_id, session, thread, checkpoint_ns, channel, version)
        equal = _builtin_equal(values[channel], storage.decode_value(frozen))
        # 扩展类型的 __eq__ 不能作为持久化证据，按原 serializer 比较字节。
        if equal is None:
            equal = storage._encode(values[channel])[:2] == frozen
        if not equal:
            raise ValueError(f"checkpoint channel 同版本异内容: {session}/{thread}/{checkpoint_ns}/{channel}/{version}")
        inherited[channel] = value_id, session, thread
    return inherited


def persist_state_value(
    storage: RolloutStorage, connection: sqlite3.Connection, *, session_id: str,
    thread_id: str, checkpoint_ns: str, channel: str, version: str,
    candidate: object,
) -> tuple[int, str, str]:
    """未继承的候选始终核对冻结正文，拒绝版本碰撞。"""
    existing = connection.execute(
        "SELECT value_id,session_id,thread_id FROM checkpoint_state_values WHERE session_id=? AND thread_id=? "
        "AND checkpoint_ns=? AND channel_name=? AND channel_version=?",
        (session_id, thread_id, checkpoint_ns, channel, version),
    ).fetchone()
    serializer, blob, length, digest = storage._encode(candidate)
    if existing is not None:
        frozen = read_state_value(connection, existing[0], channel=channel, version=version, checkpoint_ns=checkpoint_ns,
                                  session_id=existing[1], thread_id=existing[2])
        if frozen != (serializer, blob):
            raise ValueError(f"checkpoint channel 同版本异内容: {session_id}/{thread_id}/{checkpoint_ns}/{channel}/{version}")
        return existing
    # 正文丢失时，SQLite 自动分配的 rowid 仍可能被旧 checkpoint 引用。
    result = connection.execute(
        "INSERT INTO checkpoint_state_values(value_id,session_id,thread_id,checkpoint_ns,channel_name,channel_version,"
        "serializer_name,value_blob,value_length,value_hash) VALUES ("
        "max(coalesce((SELECT max(value_id) FROM checkpoint_state_values),0),"
        "coalesce((SELECT max(value_id) FROM checkpoint_channel_bindings WHERE value_id IS NOT NULL),0))+1,?,?,?,?,?,?,?,?,?)",
        (session_id, thread_id, checkpoint_ns, channel, version, serializer, blob, length, digest),
    )
    return result.lastrowid, session_id, thread_id
