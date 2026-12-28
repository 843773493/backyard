"""rollout checkpoint typed value 与当前格式闸门 owner。

本模块只负责序列化端口、格式版本和 reasoning projection schema 检查；它不
构造 LangChain 对象，typed serializer 由 checkpoint 组装层注入。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping

from app.core.hashing import sha256_hex as _hash_bytes
from app.domain.itemized.errors import FormatDispatchError
from app.services.infrastructure.rollout_context.storage.format_dispatch import (
    require_current_rollout_format,
)


def canonical_json_text(value: object) -> str:
    """以 RFC 8785 JCS 返回无空白 UTF-8 文本。"""
    from app.domain.itemized.hashing import canonical_json_bytes

    return canonical_json_bytes(value).decode("utf-8")


def canonical_json_line(value: object) -> bytes:
    """编码一条不可变 JSONL 记录，并保留唯一换行符。"""
    from app.domain.itemized.hashing import canonical_json_bytes

    return canonical_json_bytes(value) + b"\n"


def _strict_non_negative_int(value: object, *, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RuntimeError(f"{field} 必须是非负整数")
    return value


def _strict_text(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"{field} 必须是非空字符串")
    return value


class RolloutSerializationMixin:
    """typed checkpoint value 与现行运行时格式分派 的唯一 owner。"""

    def _encode(self, value: object) -> tuple[str, bytes, int, str]:
        serde = self._serde
        if serde is None:
            raise RuntimeError(
                "RolloutStorage 未注入 SerializerPort；typed checkpoint value 只能由 checkpoint 组装层序列化"
            )
        serializer, blob = serde.dumps_typed(value)
        return serializer, blob, len(blob), _hash_bytes(blob)

    @staticmethod
    def _validate_reasoning_projection_connection(
        connection: sqlite3.Connection,
    ) -> None:
        columns = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM pragma_table_info('reasoning_blocks')"
            )
        }
        if {"block_index", "block_kind", "message_sequence"} & columns:
            raise RuntimeError(
                "rollout SQLite 使用已移除的 reasoning_blocks 旧 schema；"
                "原型阶段不提供兼容迁移，请重新生成该 rollout"
            )
        required = {
            "item_id",
            "kind",
            "carrier_type",
            "reasoning_text",
            "summary_text",
            "reasoning_truncated",
            "summary_truncated",
            "signature_present",
            "encrypted_length",
            "encrypted_hash",
            "projection_version",
        }
        if not required.issubset(columns):
            raise RuntimeError(
                "rollout SQLite reasoning_blocks schema 不完整: "
                f"missing={sorted(required - columns)}"
            )

    def decode_value(self, value: Mapping[str, object] | tuple[str, bytes]) -> object:
        serde = self._serde
        if serde is None:
            raise RuntimeError(
                "RolloutStorage 未注入 SerializerPort；typed checkpoint value 只能由 checkpoint 组装层反序列化"
            )
        if isinstance(value, tuple):
            serializer, blob = value
        else:
            serializer = value.get("serializer_name")
            blob = value.get("value_blob")
        if not isinstance(serializer, str) or not isinstance(blob, (bytes, bytearray)):
            raise TypeError("SQLite serialized value 结构非法")
        return serde.loads_typed((serializer, bytes(blob)))

    @staticmethod
    def _rollout_format(connection: sqlite3.Connection) -> int:
        try:
            row = connection.execute(
                "SELECT rollout_format_version FROM database_meta WHERE singleton_id = 1"
            ).fetchone()
        except sqlite3.OperationalError as error:
            if str(error) not in {"no such table: database_meta", "no such column: rollout_format_version"}:
                raise
            raise FormatDispatchError(
                "unsupported_legacy_rollout: 缺少 rollout_format_version；原件保留"
            ) from error
        if row is None:
            raise RuntimeError("rollout database_meta 缺失")
        return _strict_non_negative_int(
            row[0], field="database_meta.rollout_format_version"
        )

    @classmethod
    def _require_current_rollout_format(cls, connection: sqlite3.Connection) -> None:
        """runtime/history/provider/checkpoint 只接受当前 canonical 格式。"""
        rollout_format = cls._rollout_format(connection)
        require_current_rollout_format(rollout_format)

    @classmethod
    def _require_rollout_readable(
        cls,
        connection: sqlite3.Connection,
    ) -> None:
        """拒绝读取尚未完成发布的 target。"""
        cls._require_current_rollout_format(connection)
        row = connection.execute(
            "SELECT database_state FROM database_meta WHERE singleton_id = 1"
        ).fetchone()
        if row is None:
            raise RuntimeError("rollout database_meta 缺失，无法判断读取状态")
        database_state = _strict_text(row[0], field="database_meta.database_state")
        if database_state == "migrating":
            raise RuntimeError(
                "rollout target 在发布完成前不可读取；请完成原发布流程后重新打开"
            )


__all__ = [
    "RolloutSerializationMixin",
    "canonical_json_line",
    "canonical_json_text",
]


def json_mapping(value: object, *, field: str) -> Mapping[str, object]:
    if not isinstance(value, str):
        raise TypeError(f"fork manifest {field} 必须是 JSON 文本")
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"fork manifest {field} JSON 非法") from error
    if not isinstance(parsed, Mapping):
        raise TypeError(f"fork manifest {field} 必须是 object")
    return parsed
