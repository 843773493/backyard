"""以 typed DetailRef 为唯一物理身份的 context detail store。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.core.filesystem import validate_portable_path_component
from app.core.identifier import create_uuid_hex
from app.core.path_utils import get_session_path_resolver
from app.core.sqlite_state import sqlite_file_uri
from app.domain.itemized.hashing import canonical_json_bytes_and_hash
from app.domain.itemized.identity.detail_ref import DetailRef
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_key,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    RESOURCE_BODY_OWNER,
    DetailRecord,
    DetailUnavailableError,
    _manifest_bool,
    _manifest_non_negative_int,
    _manifest_string,
    detail_relative_path,
    expiry_time,
    resource_body_detail_id,
)
from app.services.infrastructure.rollout_context.runtime.detail_payload import (
    build_detail_payload,
    parse_detail_payload,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
    _RolloutSQLiteConnection,
)


@dataclass(frozen=True, slots=True)
class PreparedDetail:
    """只在本次 seal 内流转的冻结正文，不代表已发布的 durable detail。"""

    record: DetailRecord
    raw: bytes


class ContextPlanDetailStore:
    """正文从当前 Thread 的 SQLite 读取，冻结值由写入方在自己的事务中登记。"""

    def __init__(self, sessions_dir: str | Path) -> None:
        self.sessions_dir = Path(sessions_dir).resolve()
        self._resolver = get_session_path_resolver(self.sessions_dir)

    def prepare(
        self,
        *,
        session_id: str,
        thread_id: str,
        assembly_id: str,
        detail_kind: str,
        retention_class: str,
        visibility: str,
        detail: object,
        required: bool = False,
        sensitive: bool = False,
        protection: str | None = None,
        retention_days: int = 30,
        checkpoint_ns: str = "",
        source_revision: str | None = None,
        source_ordinal: int | None = None,
    ) -> PreparedDetail:
        """冻结唯一精确正文与完整 manifest；sensitive 只控制访问，不改变持久化。"""
        validate_portable_path_component(assembly_id)
        _manifest_bool(required, field="required")
        _manifest_bool(sensitive, field="sensitive")
        _manifest_non_negative_int(retention_days, field="retention_days")
        _manifest_string(detail_kind, field="detail_kind")
        _manifest_string(retention_class, field="retention_class")
        _manifest_string(visibility, field="visibility")
        if visibility not in {"public", "internal", "private"}:
            raise DetailUnavailableError("detail manifest visibility 非法")
        if not isinstance(checkpoint_ns, str):
            raise DetailUnavailableError("detail manifest checkpoint_ns 非法")
        if protection is not None and (
            not isinstance(protection, str)
            or protection not in {"public", "redacted", "protected"}
        ):
            raise ValueError("未知 detail protection")
        if not sensitive and protection not in {None, "public"}:
            raise ValueError("非敏感 detail 不能声明 redacted/protected protection")
        if sensitive and protection == "public":
            raise ValueError("敏感 detail 不能声明 public protection")
        effective_protection = protection or ("protected" if sensitive else "public")
        created_at = datetime.now(UTC)
        expires_at = (created_at + timedelta(days=retention_days)).isoformat()
        canonical_detail_bytes, original_hash = canonical_json_bytes_and_hash(detail)
        shared_body = assembly_id == RESOURCE_BODY_OWNER
        if source_ordinal is not None:
            if shared_body or detail_kind != "request_source":
                raise ValueError("只有请求来源详情可以按来源顺序绑定")
            _manifest_non_negative_int(source_ordinal, field="source_ordinal")
            # DetailRef 已限定到本次 assembly。省略成员保留原位，不为每个来源再分配全局身份。
            detail_id = f"source-{source_ordinal}"
        elif shared_body:
            detail_id = resource_body_detail_id(checkpoint_ns, original_hash)
        else:
            detail_id = "detail-" + create_uuid_hex()
        ref = DetailRef(session_id, thread_id, assembly_id, detail_id)
        original_length = len(canonical_detail_bytes)
        # source_revision 的业务语义不随 typed identity 迁移改变。
        effective_revision = (
            original_hash if source_revision is None else source_revision
        )
        _manifest_string(effective_revision, field="source_revision")
        raw, record = build_detail_payload(
            detail_ref=ref,
            detail_kind=detail_kind,
            retention_class=retention_class,
            visibility=visibility,
            stored_detail_bytes=canonical_detail_bytes,
            source_revision=effective_revision,
            length=original_length,
            detail_content_hash=original_hash,
            required=required,
            sensitive=sensitive,
            protection=effective_protection,
            created_at=created_at.isoformat(),
            expires_at=None if shared_body else expires_at,
            checkpoint_ns=checkpoint_ns,
        )
        return PreparedDetail(record, raw)

    def read(
        self,
        *,
        session_id: str,
        thread_id: str,
        record: DetailRecord,
        include_sensitive: bool = False,
        snapshot: RolloutReadSnapshot | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> dict[str, object]:
        if snapshot is not None and snapshot.checkpoint_ns != record.checkpoint_ns:
            raise ValueError("read snapshot 与 detail namespace 不一致")
        return self._read_detail(
            record, include_sensitive=include_sensitive,
            read_raw=lambda: self._read_payload(
                record.detail_ref, session_id=session_id, thread_id=thread_id, snapshot=snapshot, connection=connection,
            ),
        )

    def _read_payload(
        self, ref: DetailRef, *, session_id: str, thread_id: str,
        snapshot: RolloutReadSnapshot | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> bytes:
        if snapshot is not None:
            if connection is not None:
                raise ValueError("读取不能同时指定 snapshot 和 connection")
            if snapshot.closed:
                raise RuntimeError("rollout read snapshot 已关闭")
            if (snapshot.session_id, snapshot.thread_id) != (session_id, thread_id):
                raise ValueError("read snapshot 与 detail 目标 owner 不一致")
            if snapshot.sessions_root != self.sessions_dir:
                raise ValueError("read snapshot 与 detail 工作区不一致")
            connection = snapshot.connection
        elif connection is not None and (
            not isinstance(connection, _RolloutSQLiteConnection) or connection.sessions_root != self.sessions_dir
        ):
            raise ValueError("connection 与 detail 工作区不一致")
        if connection is None:
            node = self._resolver.resolve_thread_node(session_id, thread_id)
            reader = closing(sqlite3.connect(sqlite_file_uri(node / "rollout/index.sqlite") + "?mode=ro", uri=True))
        else:
            reader = nullcontext(connection)
        with reader as current:
            require_historical_scope(current, ref.session_id, ref.thread_id, current_owner=(session_id, thread_id))
            return read_detail_payload(current, ref)

    def read_prepared(
        self, prepared: PreparedDetail, *, include_sensitive: bool = False
    ) -> dict[str, object]:
        """投影只读取显式准备值；校验算法与已提交 detail 完全相同。"""
        return self._read_detail(
            prepared.record, include_sensitive=include_sensitive, read_raw=lambda: prepared.raw,
        )

    def _read_detail(
        self, record: DetailRecord, *, include_sensitive: bool, read_raw: Callable[[], bytes],
    ) -> dict[str, object]:
        _manifest_bool(include_sensitive, field="include_sensitive")
        if record.status != "available" or record.availability != "available":
            raise DetailUnavailableError(f"assembly detail 不可用: {record.detail_ref}")
        expires = expiry_time(record.expires_at)
        # 必需的请求回放及压缩输入／结果由原引用保护和 GC 决定何时删除。
        # 保留期届满只使其成为 GC 候选，不能让仍被保留的历史突然无法读取。
        required_replay = record.required and record.retention_class in {"request_replay", "compaction_candidate"}
        if expires is not None and expires <= datetime.now(UTC) and not required_replay:
            raise DetailUnavailableError(f"assembly detail 已过期: {record.detail_ref}")
        if record.sensitive and not include_sensitive:
            raise PermissionError(f"detail 受保护，未授权读取: {record.detail_ref}")
        value, manifest_record = parse_detail_payload(
            read_raw(), detail_ref=record.detail_ref,
        )
        if manifest_record != record:
            raise DetailUnavailableError(
                f"assembly detail manifest/hash 不匹配: {record.detail_ref}"
            )
        return value


def read_detail_payload(connection: sqlite3.Connection, ref: DetailRef) -> bytes:
    row = connection.execute(
        "SELECT payload FROM context_plan_details WHERE detail_ref=? AND availability='available'",
        (detail_ref_key(ref),),
    ).fetchone()
    if row is None or not isinstance(row[0], bytes):
        raise DetailUnavailableError(f"assembly detail 正文缺失: {ref}")
    return row[0]


__all__ = [
    "ContextPlanDetailStore",
    "DetailRecord",
    "DetailUnavailableError",
    "PreparedDetail",
    "detail_relative_path",
]
