"""Delta 恢复与 fork 共用的精确父链依赖。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from functools import lru_cache


def delta_recovery_channels(connection: sqlite3.Connection, checkpoint_id: str) -> tuple[str, ...]:
    """官方计数标识省略正文的Delta；已消费的EphemeralValue不依赖父链。"""
    return tuple(row[0] for row in connection.execute(
        "SELECT channel.channel_name FROM checkpoint_channels channel "
        "JOIN checkpoints checkpoint USING(checkpoint_id) WHERE checkpoint_id=? AND "
        "(channel.value_state='delta' OR (channel.value_state='absent' AND channel.channel_version IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM json_each(checkpoint.metadata_json,'$.counters_since_delta_snapshot') counter "
        "WHERE counter.key=channel.channel_name)))", (checkpoint_id,),
    ))


class DeltaHistoryReader:
    """同一读事务内复用原 checkpoint header 与 channel 事实。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self._step = lru_cache(maxsize=1024)(self._read_step)

    def _read_step(self, checkpoint_ns: str, cursor: str):
        checkpoint = self.connection.execute(
            "SELECT parent_checkpoint_id FROM checkpoints "
            "WHERE checkpoint_id=? AND checkpoint_ns=? AND status='active'",
            (cursor, checkpoint_ns),
        ).fetchone()
        if checkpoint is None:
            raise RuntimeError(f"checkpoint parent lineage 缺少已引用的祖先: {cursor}")
        rows = {row[0]: row[1:] for row in self.connection.execute(
            "SELECT channel_name,value_state,channel_version FROM checkpoint_channels WHERE checkpoint_id=?",
            (cursor,),
        )}
        return checkpoint[0], rows

    def path(
        self, checkpoint_id: str, *, checkpoint_ns: str, channels: Sequence[str],
    ) -> tuple[str, ...]:
        """返回目标之前、直到各通道基准的祖先；目标 pending 不在其中。"""
        return tuple(self._ancestors(checkpoint_id, checkpoint_ns, channels))

    def validate_retained_checkpoints(self) -> None:
        """在同一回收事务中复用已核验的祖先及其所需通道。"""
        verified: set[tuple[str, str, frozenset[str]]] = set()
        for checkpoint_id, namespace in self.connection.execute(
            "SELECT checkpoint_id,checkpoint_ns FROM checkpoints",
        ):
            channels = delta_recovery_channels(self.connection, checkpoint_id)
            for _ in self._ancestors(checkpoint_id, namespace, channels, verified):
                pass

    def _ancestors(
        self, checkpoint_id: str, checkpoint_ns: str, channels: Sequence[str],
        verified: set[tuple[str, str, frozenset[str]]] | None = None,
    ) -> Iterator[str]:
        remaining = frozenset(channels)
        visited: set[str] = set()
        checked: list[tuple[str, str, frozenset[str]]] = []
        cursor: str | None = checkpoint_id
        while cursor is not None and remaining:
            if cursor in visited:
                raise RuntimeError(f"checkpoint parent lineage 存在循环: {cursor}")
            visited.add(cursor)
            if verified is not None and cursor != checkpoint_id:
                proof = (checkpoint_ns, cursor, remaining)
                if proof in verified:
                    break
                checked.append(proof)
            parent, rows = self._step(checkpoint_ns, cursor)
            if "messages" in remaining and "messages" not in rows:
                raise RuntimeError(f"checkpoint 缺少 messages channel: {cursor}")
            if cursor != checkpoint_id:
                yield cursor
                remaining = remaining.difference(
                    name for name, (state, _version) in rows.items()
                    if state in ({"view", "snapshot"} if name == "messages" else {"present"})
                )
            if parent is None and "messages" in remaining:
                state, version = rows["messages"]
                if version is not None and state == "delta":
                    raise RuntimeError(f"messages Delta 缺少基准且根 checkpoint 仍有消息版本: {cursor}")
            cursor = parent
        if verified is not None:
            verified.update(checked)


def delta_history_path(
    connection: sqlite3.Connection, checkpoint_id: str, *,
    checkpoint_ns: str, channels: Sequence[str],
) -> tuple[str, ...]:
    return DeltaHistoryReader(connection).path(checkpoint_id, checkpoint_ns=checkpoint_ns, channels=channels)
