"""当前 canonical Item 的 JSONL/SQLite 原子提交协调器。

该模块只负责 item-bearing commit 的跨文件 durability barrier。SQLite schema、
projection 生成和 session 业务状态仍由上层 storage owner 注入，避免把事务
细节复制到 checkpoint、migration 或 projector 中。
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from app.core.sqlite_state import utc_now_text as _now
from app.domain.itemized.enums import CommitKind, CommitMode, ControlOutcome
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.guards import (
    JsonlPrefix,
    register_jsonl_guard,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_line,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text as _json,
)

# 闭合枚举只在加载时展开一次，避免完整审计为每条历史 commit 重建集合。
# 这里只复用固定合同；数据库里的 kind/mode/outcome 及其组合仍逐条重新校验。
_COMMIT_KIND_VALUES = frozenset(value.value for value in CommitKind)
_COMMIT_MODE_VALUES = frozenset(value.value for value in CommitMode)
_CONTROL_OUTCOME_VALUES = frozenset(value.value for value in ControlOutcome)


class CanonicalItemWriter(Protocol):
    """写入不可变源 item；commit_recorded_at 是本次提交记录时刻。"""

    def __call__(
        self,
        connection: sqlite3.Connection,
        item: CanonicalItemRecord,
        *,
        commit_id: int,
        jsonl_offset: int,
        jsonl_bytes: bytes,
        commit_recorded_at: str,
    ) -> None: ...


def validate_commit_contract(
    *,
    commit_kind: str,
    commit_mode: str,
    item_count: int,
    outcome: str | None,
) -> None:
    """冻结 commit kind/mode 与 item/outcome 的组合。"""
    if not isinstance(commit_kind, str) or not commit_kind:
        raise ItemSchemaError("storage commit kind 必须是非空字符串")
    if not isinstance(commit_mode, str) or not commit_mode:
        raise ItemSchemaError("storage commit mode 必须是非空字符串")
    if (
        not isinstance(item_count, int)
        or isinstance(item_count, bool)
        or item_count < 0
    ):
        raise ItemSchemaError("storage commit item_count 必须是非负整数")
    if outcome is not None and not isinstance(outcome, str):
        raise ItemSchemaError("storage commit outcome 必须是字符串或 null")
    if commit_kind not in _COMMIT_KIND_VALUES:
        raise ItemSchemaError(f"未知 storage commit kind: {commit_kind}")
    if commit_mode not in _COMMIT_MODE_VALUES:
        raise ItemSchemaError(f"未知 storage commit mode: {commit_mode}")
    if commit_mode == CommitMode.ITEM_BEARING.value and item_count <= 0:
        raise ItemSchemaError("item-bearing commit 必须包含 canonical item")
    if commit_mode == CommitMode.METADATA_ONLY.value and item_count != 0:
        raise ItemSchemaError("metadata-only commit 不得包含 canonical item")
    if outcome is not None and outcome not in _CONTROL_OUTCOME_VALUES:
        raise ItemSchemaError(f"未知 storage commit outcome: {outcome}")
    if commit_kind == CommitKind.COMPOSER_RECEIVED.value and (commit_mode != CommitMode.METADATA_ONLY.value or outcome is not None):
        raise ItemSchemaError("composer_received 必须只有接收元数据，不得伪造 Item 或终态")
    if commit_kind == CommitKind.ACCEPTANCE.value and commit_mode != CommitMode.ITEM_BEARING.value:
        raise ItemSchemaError("acceptance commit 必须是 item-bearing")
    if commit_kind == CommitKind.EXECUTION_ADMISSION.value and (
        outcome is not None or item_count not in {0, 1}
    ):
        raise ItemSchemaError("execution_admission 只允许一个 notice 或零 item seed/reference，不得伪造终态")
    if commit_kind == CommitKind.ASSEMBLY_SEALED.value and commit_mode != CommitMode.METADATA_ONLY.value:
        raise ItemSchemaError("assembly_sealed commit 必须是 metadata-only")
    if commit_kind == CommitKind.ITEM_CONVERGENCE.value and commit_mode != CommitMode.ITEM_BEARING.value:
        raise ItemSchemaError("item_convergence commit 必须是 item-bearing")
    if commit_kind == CommitKind.TERMINAL_CONVERGENCE.value and not outcome:
        raise ItemSchemaError("terminal_convergence commit 必须包含 outcome")
    if (
        commit_kind == CommitKind.TERMINAL_CONVERGENCE.value
        and outcome == ControlOutcome.COMPLETED_EMPTY.value
        and commit_mode != CommitMode.METADATA_ONLY.value
    ):
        raise ItemSchemaError("completed_empty terminal convergence 必须是 metadata-only")


STORED_COMMIT_COLUMNS = ",".join(
    "commit_record." + column for column in (
        "commit_id", "jsonl_start_offset", "jsonl_end_offset", "jsonl_record_count",
        "status", "commit_kind", "commit_mode", "outcome", "metadata_json", "created_at",
    )
) + " "


def validate_stored_commit(
    commit: Sequence[object], *, validated_metadata: set[str] | None = None,
) -> tuple[int, int, int, int]:
    """读取与恢复共用单条提交合同；不在普通读取中遍历整条历史链。"""
    commit_id = strict_non_negative_int(
        commit[0], field="storage_commits.commit_id"
    )
    start = strict_non_negative_int(
        commit[1], field=f"storage commit jsonl_start_offset: {commit_id}"
    )
    end = strict_non_negative_int(
        commit[2], field=f"storage commit jsonl_end_offset: {commit_id}"
    )
    record_count = strict_non_negative_int(
        commit[3], field=f"storage commit jsonl_record_count: {commit_id}"
    )
    status = strict_text(commit[4], field=f"storage commit status: {commit_id}")
    if status != "committed":
        raise RuntimeError(f"storage commit 未收敛: commit_id={commit_id}")
    commit_kind = strict_text(
        commit[5], field=f"storage commit kind: {commit_id}"
    )
    commit_mode = strict_text(
        commit[6], field=f"storage commit mode: {commit_id}"
    )
    if commit_kind not in _COMMIT_KIND_VALUES:
        raise RuntimeError(
            f"storage commit kind 非法: commit_id={commit_id}, kind={commit_kind}"
        )
    if commit_mode not in _COMMIT_MODE_VALUES:
        raise RuntimeError(
            f"storage commit mode 非法: commit_id={commit_id}, mode={commit_mode}"
        )
    outcome = commit[7]
    if outcome is not None and not isinstance(outcome, str):
        raise RuntimeError(
            f"storage commit outcome 必须是字符串或 null: commit_id={commit_id}"
        )
    try:
        validate_commit_contract(
            commit_kind=commit_kind,
            commit_mode=commit_mode,
            item_count=record_count,
            outcome=outcome,
        )
    except (ItemSchemaError, TypeError, ValueError) as error:
        raise RuntimeError(
            f"storage commit contract 非法: commit_id={commit_id}: {error}"
        ) from error
    metadata_json = commit[8]
    if not isinstance(metadata_json, str) or not metadata_json:
        raise RuntimeError(
            f"storage commit metadata_json 必须是非空字符串: commit_id={commit_id}"
        )
    # 仅在本次完整校验内复用相同字节的纯解析结果；每条 commit 的合同和边界仍独立校验。
    if validated_metadata is None or metadata_json not in validated_metadata:
        try:
            metadata_value = json.loads(metadata_json)
        except (TypeError, json.JSONDecodeError) as error:
            raise RuntimeError(
                f"storage commit metadata_json 非法: commit_id={commit_id}"
            ) from error
        if not isinstance(metadata_value, Mapping) or _json(metadata_value) != metadata_json:
            raise RuntimeError(
                "storage commit metadata_json 不是 RFC 8785 JCS object: "
                f"commit_id={commit_id}"
            )
        if "physical_record_count" in metadata_value or "compacted" in metadata_value:
            raise RuntimeError(
                "immutable JSONL 不允许已提交记录被物理压缩或重写: "
                f"commit_id={commit_id}"
            )
        if validated_metadata is not None:
            validated_metadata.add(metadata_json)
    if end < start:
        raise RuntimeError(
            f"storage commit JSONL offset 链断裂: commit_id={commit_id}, start={start}, end={end}"
        )
    strict_text(commit[9], field=f"storage commit timestamp: {commit_id}")
    if commit_mode == CommitMode.METADATA_ONLY.value and (
        start != end or record_count != 0
    ):
        raise RuntimeError(
            f"metadata-only commit 不得推进 JSONL offset: commit_id={commit_id}"
        )
    if commit_mode == CommitMode.ITEM_BEARING.value and record_count <= 0:
        raise RuntimeError(
            f"item-bearing commit 必须包含 item: commit_id={commit_id}"
        )
    return commit_id, start, end, record_count


def default_idempotency_key(
    *,
    commit_kind: str,
    subject_id: str | None,
    outcome: str | None,
    metadata: Mapping[str, object],
) -> str:
    """在 transaction owner 内按 JCS metadata 生成稳定幂等键。"""
    from app.domain.itemized.hashing import sha256_jcs

    return (
        f"{commit_kind}:{subject_id or ''}:{outcome or ''}:"
        f"{sha256_jcs(dict(metadata))}"
    )


def _required_text(value: object, *, field: str) -> str:
    """读取提交账本中的必填文本，不把 SQLite 值强转成字符串。"""
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"{field} 必须是非空字符串")
    return value


def _optional_text(value: object, *, field: str) -> str | None:
    if value is None:
        return None
    return _required_text(value, field=field)


def _non_negative_int(value: object, *, field: str) -> int:
    """读取提交账本中的整数，明确拒绝 bool 和负数。"""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RuntimeError(f"{field} 必须是非负整数")
    return value


def _canonical_metadata_text(value: object, *, field: str) -> str:
    """验证持久化 metadata 是 canonical JSON object，而不是可被兜底的垃圾值。"""
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"{field} 必须是非空 JSON object 字符串")
    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError) as error:
        raise RuntimeError(f"{field} 不是合法 JSON object") from error
    if not isinstance(decoded, dict) or _json(decoded) != value:
        raise RuntimeError(f"{field} 不是 RFC 8785 JCS object")
    return value




def strict_non_negative_int(value: object, *, field: str) -> int:
    """向其它 durable owner 暴露统一的 SQLite 非负整数读取合同。"""
    return _non_negative_int(value, field=field)


def strict_optional_non_negative_int(value: object, *, field: str) -> int | None:
    """读取允许 NULL 的 SQLite 非负整数列。"""
    if value is None:
        return None
    return _non_negative_int(value, field=field)


def strict_text(value: object, *, field: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        suffix = "字符串" if allow_empty else "非空字符串"
        raise RuntimeError(f"{field} 必须是{suffix}")
    return value


def strict_optional_text(value: object, *, field: str) -> str | None:
    if value is None:
        return None
    return strict_text(value, field=field)


def validate_commit_boundary(
    connection: sqlite3.Connection, jsonl_size: int, *, database: Literal["main", "frozen"] = "main",
    allow_damaged_locator: bool = False,
) -> int:
    """普通读写共用末尾提交边界；未消费旧历史由恢复或显式全检报告。"""
    # 用各自的主键末行验证三个独立水位。不能从 meta 给出的 ID 开始查，
    # 否则会漏掉超出已公布边界的行。只取前一提交的末偏移，不加载它的正文。
    row = connection.execute(
        "SELECT m.committed_jsonl_offset,m.last_commit_id,m.last_item_sequence,"
        "i.item_sequence,i.jsonl_offset,i.jsonl_length,c.jsonl_start_offset,"
        f"(SELECT COALESCE(jsonl_end_offset,-1) FROM {database}.storage_commits "
        "ORDER BY commit_id DESC LIMIT 1 OFFSET 1),"
        + STORED_COMMIT_COLUMNS
        + f"FROM {database}.database_meta m "
        f"LEFT JOIN {database}.storage_commits commit_record ON commit_record.commit_id="
        f"(SELECT MAX(commit_id) FROM {database}.storage_commits) "
        f"LEFT JOIN {database}.item_catalog i ON i.item_sequence=(SELECT MAX(item_sequence) FROM {database}.item_catalog) "
        f"LEFT JOIN {database}.storage_commits c ON c.commit_id=i.commit_id AND c.status='committed' "
        "AND c.jsonl_record_count>0 AND c.jsonl_start_offset<c.jsonl_end_offset "
        "AND c.jsonl_end_offset=m.committed_jsonl_offset WHERE m.singleton_id=1"
    ).fetchone()
    if row is None:
        raise RuntimeError("database_meta 缺少 committed_jsonl_offset")
    meta = row[:3]
    item = row[3:7] if row[3] is not None else None
    previous, commit = row[7], row[8:]
    offset = strict_non_negative_int(meta[0], field="database_meta.committed_jsonl_offset")
    last_commit_id = strict_optional_non_negative_int(meta[1], field="database_meta.last_commit_id")
    last_sequence = strict_non_negative_int(meta[2], field="database_meta.last_item_sequence")
    if commit[0] is not None:
        commit_id, start, end, _count = validate_stored_commit(commit)
        if commit_id != last_commit_id:
            raise RuntimeError("database_meta.last_commit_id 与 storage_commits 不一致")
        previous_end = strict_non_negative_int(
            previous, field="storage commit jsonl_end_offset",
        ) if previous is not None else 0
        if start != previous_end or end != offset:
            raise RuntimeError("database_meta.committed_jsonl_offset 与末尾 storage commit 的 JSONL offset 链断裂")
    elif last_commit_id is not None or offset != 0:
        raise RuntimeError("database_meta.last_commit_id 或 committed_jsonl_offset 指向不存在的 storage commit")
    if (item is None and (offset or last_sequence)) or (item is not None and item[0] != last_sequence):
        raise RuntimeError("database_meta 与 item catalog 末尾边界不一致")
    # 只读快照仍可按末条所属提交验证其实际坐标。写入和迁移必须先取得一致定位。
    if item is not None:
        _, at, length, commit_start = item
        locator_ok = type(at) is int and type(length) is int and at >= 0 and length > 0 and at + length == offset
        commit_ok = type(commit_start) is int and commit_start >= 0
        if allow_damaged_locator:
            valid = locator_ok or commit_ok
        else:
            valid = locator_ok and commit_ok and at >= commit_start
        if not valid:
            raise RuntimeError("database_meta 与 item catalog 末尾边界不一致")
    if jsonl_size < offset:
        raise RuntimeError("recovery_required: rollout.jsonl 小于 SQLite 已提交偏移")
    return offset


@dataclass(frozen=True, slots=True)
class CommittedStorageCommit:
    """已提交幂等记录的严格投影，供所有 terminal caller 复用。"""

    commit_id: int
    commit_kind: str
    commit_mode: str
    outcome: str | None
    metadata_json: str
    record_count: int
    offset_before: int
    offset_after: int


def _decode_committed_storage_commit(
    row: Sequence[object],
) -> CommittedStorageCommit:
    """把 storage_commits 行解析成不可变的已提交 commit 投影。"""
    existing_id = _non_negative_int(row[0], field="storage_commits.commit_id")
    stored_kind = _required_text(row[1], field="storage_commits.commit_kind")
    stored_mode = _required_text(row[2], field="storage_commits.commit_mode")
    stored_outcome = _optional_text(row[3], field="storage_commits.outcome")
    stored_metadata = _canonical_metadata_text(
        row[4], field="storage_commits.metadata_json"
    )
    stored_record_count = _non_negative_int(
        row[5], field="storage_commits.jsonl_record_count"
    )
    stored_offset_before = _non_negative_int(
        row[6], field="storage_commits.jsonl_start_offset"
    )
    stored_offset_after = _non_negative_int(
        row[7], field="storage_commits.jsonl_end_offset"
    )
    stored_status = _required_text(row[8], field="storage_commits.status")
    if stored_status != "committed":
        raise RuntimeError(
            "storage commit 尚未 committed，禁止把 prepared 状态当作成功: "
            f"commit_id={existing_id}, status={stored_status}"
        )
    if stored_offset_after < stored_offset_before:
        raise RuntimeError(
            f"storage commit JSONL offset 链断裂: commit_id={existing_id}"
        )
    if stored_record_count == 0 and stored_offset_after != stored_offset_before:
        raise RuntimeError(
            "metadata-only storage commit 不得推进 JSONL offset: "
            f"commit_id={existing_id}"
        )
    validate_commit_contract(
        commit_kind=stored_kind,
        commit_mode=stored_mode,
        item_count=stored_record_count,
        outcome=stored_outcome,
    )
    return CommittedStorageCommit(
        commit_id=existing_id,
        commit_kind=stored_kind,
        commit_mode=stored_mode,
        outcome=stored_outcome,
        metadata_json=stored_metadata,
        record_count=stored_record_count,
        offset_before=stored_offset_before,
        offset_after=stored_offset_after,
    )


def load_committed_storage_commit(
    connection: sqlite3.Connection,
    *,
    commit_id: int,
) -> CommittedStorageCommit:
    """严格读取任意已提交 commit，供 checkpoint 指针做引用校验。"""
    if not isinstance(commit_id, int) or isinstance(commit_id, bool) or commit_id < 0:
        raise RuntimeError("storage_commits.commit_id 必须是非负整数")
    row = connection.execute(
        "SELECT commit_id, commit_kind, commit_mode, outcome, metadata_json, "
        "jsonl_record_count, jsonl_start_offset, jsonl_end_offset, status "
        "FROM storage_commits WHERE commit_id = ?",
        (commit_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"checkpoint 引用了不存在的 storage commit: {commit_id}")
    return _decode_committed_storage_commit(row)


def _commit_key_value(key: str | None, subject: str | None, outcome: str | None) -> str | int | bytes | None:
    # 键由已有事实完整构成时只保存编码；调用方提供的其他键仍原样保存。
    if subject is not None:
        if key == f"assembly:{subject}":
            return 1
        if key == f"checkpoint-view:{subject}":
            return 2
        if outcome is not None and key == f"internal-terminal:{subject}:{outcome}":
            return 3
    prefix = "items:sha256:jcs:v1:"
    if key is not None and key.startswith(prefix):
        digest = key[len(prefix):]
        if len(digest) == 64 and all(character in "0123456789abcdef" for character in digest):
            return bytes.fromhex(digest)
    return key


def load_committed_idempotency_commit(
    connection: sqlite3.Connection,
    *,
    commit_kind: str,
    subject_id: str | None,
    idempotency_key: str,
    commit_mode: str,
    outcome: str | None,
    metadata: Mapping[str, object],
    item_count: int,
) -> CommittedStorageCommit | None:
    """严格读取一个幂等 commit，拒绝把损坏账本当作成功重放。"""
    row = connection.execute(
        "SELECT commit_id, commit_kind, commit_mode, outcome, metadata_json, "
        "jsonl_record_count, jsonl_start_offset, jsonl_end_offset, status "
        "FROM storage_commits WHERE commit_kind = ? "
        # IS 保留 NULL subject 的幂等语义；键还原后仍核对原提交的 outcome。
        "AND subject_id IS ? "
        "AND idempotency_value IN (?,3) AND idempotency_key = ? ORDER BY commit_id LIMIT 1",
        (commit_kind, subject_id, _commit_key_value(idempotency_key, subject_id, outcome), idempotency_key),
    ).fetchone()
    if row is None:
        return None

    existing_commit = _decode_committed_storage_commit(row)
    if existing_commit.commit_kind != commit_kind:
        raise RuntimeError(
            "storage commit 幂等记录 commit_kind 与查询条件不一致: "
            f"commit_id={existing_commit.commit_id}"
        )
    requested_metadata = _json(dict(metadata))
    if (
        existing_commit.commit_mode != commit_mode
        or existing_commit.outcome != outcome
        or existing_commit.metadata_json != requested_metadata
    ):
        raise ValueError("storage commit 幂等键冲突：mode/outcome/metadata 不一致")
    if existing_commit.record_count != item_count:
        raise ValueError("storage commit 幂等键冲突：item 数量不一致")
    return existing_commit


def read_committed_item_identities(
    connection: sqlite3.Connection,
    *,
    commit_id: int,
) -> tuple[tuple[str, int], ...]:
    """严格读取 commit 绑定的 canonical item identity。"""
    return tuple(
        (
            _required_text(row[0], field="item_catalog.item_id"),
            _non_negative_int(row[1], field="item_catalog.item_sequence"),
        )
        for row in connection.execute(
            "SELECT item_id, item_sequence FROM item_catalog "
            "WHERE commit_id = ? ORDER BY item_sequence",
            (commit_id,),
        ).fetchall()
    )


def validate_committed_item_replay(
    connection: sqlite3.Connection,
    jsonl_path: Path,
    *,
    commit: CommittedStorageCommit,
    items: Sequence[CanonicalItemRecord],
    compare_sequence: bool = True,
) -> None:
    """只有实际重放才核对原字节。终态序号由首次提交分配，创建时间也沿用原值。"""
    rows = connection.execute(
        "SELECT item_id,item_sequence,created_at,jsonl_offset,jsonl_length FROM item_catalog "
        "WHERE commit_id=? ORDER BY item_sequence", (commit.commit_id,),
    ).fetchall()
    if len(rows) != len(items) or len(rows) != commit.record_count:
        raise ValueError("storage commit 幂等键冲突：item 数量不一致")
    if not items:
        return
    offset = commit.offset_before
    with jsonl_path.open("rb") as stream:
        stream.seek(offset)
        for item, (item_id, sequence, created_at, start, length) in zip(items, rows, strict=True):
            if start != offset or length <= 0 or start + length > commit.offset_after:
                raise RuntimeError(f"storage commit 重放时 item 边界不一致: {item_id}")
            envelope = item.to_dict()
            if not compare_sequence:
                envelope["item_sequence"] = sequence
            envelope["created_at"] = created_at
            if (item_id != item.item_id or sequence != envelope["item_sequence"]
                    or stream.read(length) != canonical_json_line(envelope)):
                raise ValueError("storage commit 幂等键冲突：item identity/content/sequence 不一致")
            offset += length
    if offset != commit.offset_after:
        raise RuntimeError(f"storage commit 重放时 JSONL 范围不一致: {commit.commit_id}")


class ItemCommitCoordinator:
    """执行一批已经校验的 immutable item commit。"""

    def __init__(
        self,
        *,
        jsonl_path: Path,
        canonical_writer: CanonicalItemWriter,
        observed_prefix: JsonlPrefix | None = None,
    ) -> None:
        self._jsonl_path = jsonl_path
        self._canonical_writer = canonical_writer
        self._observed_prefix = observed_prefix

    def append(
        self,
        connection: sqlite3.Connection,
        items: Sequence[CanonicalItemRecord],
        *,
        commit_kind: str,
        commit_mode: str | None = None,
        outcome: str | None = None,
        metadata: Mapping[str, object] | None = None,
        subject_id: str | None = None,
        idempotency_key: str | None = None,
        begin_transaction: bool = True,
        timestamp: str | None = None,
    ) -> tuple[int, int]:
        if commit_mode is None:
            commit_mode = (
                CommitMode.ITEM_BEARING.value
                if items
                else CommitMode.METADATA_ONLY.value
            )
        validate_commit_contract(
            commit_kind=commit_kind,
            commit_mode=commit_mode,
            item_count=len(items),
            outcome=outcome,
        )
        if timestamp is not None:
            _required_text(timestamp, field="storage_commits.created_at")
        if metadata is None:
            commit_metadata: dict[str, object] = {}
        elif isinstance(metadata, Mapping):
            commit_metadata = dict(metadata)
        else:
            raise TypeError("storage commit metadata 必须是 object")
        # 在 JSONL 追加前完成 metadata 校验，并复用编码结果写账本，避免重复编码正文。
        metadata_json = _json(commit_metadata)
        if subject_id is not None and (
            not isinstance(subject_id, str) or not subject_id
        ):
            raise TypeError("storage commit subject_id 必须是非空字符串或 null")
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str) or not idempotency_key
        ):
            raise TypeError(
                "storage commit idempotency_key 必须是非空字符串或 null"
            )
        if idempotency_key is None:
            idempotency_key = default_idempotency_key(
                commit_kind=commit_kind,
                subject_id=subject_id,
                outcome=outcome,
                metadata=commit_metadata,
            )

        existing_commit = load_committed_idempotency_commit(
            connection,
            commit_kind=commit_kind,
            subject_id=subject_id,
            idempotency_key=idempotency_key,
            commit_mode=commit_mode,
            outcome=outcome,
            metadata=commit_metadata,
            item_count=len(items),
        )
        if existing_commit is not None:
            validate_committed_item_replay(
                connection, self._jsonl_path, commit=existing_commit, items=items,
            )
            return existing_commit.commit_id, existing_commit.offset_after

        meta = connection.execute(
            "SELECT last_item_sequence, committed_jsonl_offset FROM database_meta "
            "WHERE singleton_id = 1"
        ).fetchone()
        if meta is None:
            raise RuntimeError("rollout database_meta 缺失")
        last_item_sequence = _non_negative_int(
            meta[0], field="database_meta.last_item_sequence"
        )
        current_offset = _non_negative_int(
            meta[1], field="database_meta.committed_jsonl_offset"
        )
        before = self._jsonl_path.stat()
        original_file_size = before.st_size
        if current_offset != original_file_size:
            raise RuntimeError("rollout JSONL 与 database_meta committed offset 不一致")
        prepared: list[tuple[CanonicalItemRecord, bytes, int]] = []
        offset = current_offset
        batch_ids: set[str] = set()
        for item in items:
            if not isinstance(item, CanonicalItemRecord):
                raise ItemSchemaError("写入需要已接纳的 CanonicalItemRecord")
            if item.item_id in batch_ids:
                raise ItemSchemaError(f"同批 canonical item_id 重复: {item.item_id}")
            batch_ids.add(item.item_id)
            expected_sequence = last_item_sequence + len(prepared) + 1
            if item.item_sequence != expected_sequence:
                raise ValueError(
                    "item_sequence 必须从 last_item_sequence 连续递增: "
                    f"expected={expected_sequence}, got={item.item_sequence}"
                )
            existing = connection.execute(
                "SELECT 1 FROM item_catalog WHERE item_id = ?",
                (item.item_id,),
            ).fetchone()
            if existing is not None:
                raise ItemSchemaError(f"canonical item_id 已存在，内容不可变: {item.item_id}")
            # rollout.jsonl 只保存 CanonicalItemRecord；LangChain message 是
            # 可重建 projection，不能作为第二份 payload/identity 事实随 item
            # 写入。旧 envelope 不在当前 runtime 中降级读取，必须经过显式迁移。
            raw = canonical_json_line(item.to_dict())
            prepared.append((item, raw, offset))
            offset += len(raw)

        transaction_started = False
        try:
            if begin_transaction:
                connection.execute("BEGIN IMMEDIATE")
                transaction_started = True
            else:
                if not connection.in_transaction:
                    raise RuntimeError(
                        "begin_transaction=False 要求调用方已开启同一 SQLite 事务"
                    )
            register_jsonl_guard(
                connection,
                self._jsonl_path,
                original_size=original_file_size,
            )
            if prepared:
                with self._jsonl_path.open("ab") as stream:
                    for _item, raw, _item_offset in prepared:
                        stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                if self._observed_prefix is not None:
                    self._observed_prefix.appended(before, self._jsonl_path, offset)
            timestamp = _now() if timestamp is None else timestamp
            commit_cursor = connection.execute(
                "INSERT INTO storage_commits(jsonl_start_offset, jsonl_end_offset, "
                "status, created_at, commit_kind, commit_mode, jsonl_record_count, "
                "subject_id, idempotency_value, outcome, metadata_json) VALUES "
                "(?, ?, 'prepared', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    current_offset,
                    offset,
                    timestamp,
                    commit_kind,
                    commit_mode,
                    len(prepared),
                    subject_id,
                    _commit_key_value(idempotency_key, subject_id, outcome),
                    outcome,
                    metadata_json,
                ),
            )
            commit_id = _non_negative_int(
                commit_cursor.lastrowid, field="storage_commits.commit_id"
            )
            for item, raw, item_offset in prepared:
                self._canonical_writer(
                    connection,
                    item,
                    commit_id=commit_id,
                    jsonl_offset=item_offset,
                    jsonl_bytes=raw,
                    commit_recorded_at=timestamp,
                )
            committed_cursor = connection.execute(
                "UPDATE storage_commits SET status = 'committed' WHERE commit_id = ?",
                (commit_id,),
            )
            if committed_cursor.rowcount != 1:
                raise RuntimeError(
                    "storage commit 收敛更新行数异常: "
                    f"commit_id={commit_id}, rowcount={committed_cursor.rowcount}"
                )
            meta_cursor = connection.execute(
                "UPDATE database_meta SET last_commit_id = ?, committed_jsonl_offset = ?, "
                "last_item_sequence = ?, updated_at = ? WHERE singleton_id = 1",
                (commit_id, offset, last_item_sequence + len(prepared), timestamp),
            )
            if meta_cursor.rowcount != 1:
                raise RuntimeError(
                    "database_meta 收敛更新行数异常: "
                    f"commit_id={commit_id}, rowcount={meta_cursor.rowcount}"
                )
            return commit_id, offset
        except BaseException:
            if transaction_started:
                connection.rollback()
            if transaction_started and self._jsonl_path.stat().st_size > original_file_size:
                with self._jsonl_path.open("r+b") as stream:
                    stream.truncate(original_file_size)
                    stream.flush()
                    os.fsync(stream.fileno())
            raise


__all__ = [
    "CanonicalItemWriter",
    "CommittedStorageCommit",
    "ItemCommitCoordinator",
    "load_committed_idempotency_commit",
    "load_committed_storage_commit",
    "read_committed_item_identities",
    "strict_non_negative_int",
    "strict_optional_non_negative_int",
    "strict_optional_text",
    "strict_text",
    "validate_commit_boundary",
    "validate_commit_contract",
    "validate_committed_item_replay",
]
