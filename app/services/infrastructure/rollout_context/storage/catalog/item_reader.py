"""v2 checkpoint message materialization and view-chain validation owner。

本模块只从已经提交的 item/catalog/view 读取并校验，不推断 v1 物理
邻接，也不把 LangChain message 作为持久化事实。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import BinaryIO, NamedTuple

from app.domain.itemized.compaction import (
    render_summary,
    summary_output_refs,
    summary_output_text,
)
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.session_catalog import SharedForkSegment
from app.services.infrastructure.rollout_context.storage.catalog.context_notices import (
    frozen_model_call_evidence,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.integrity import (
    read_catalog_body,
    validate_catalog_projection,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    STORED_COMMIT_COLUMNS,
    strict_non_negative_int,
    strict_optional_text,
    strict_text,
    validate_stored_commit,
)


class ItemInspectionMetadata(NamedTuple):
    item_id: str
    turn_id: str | None
    execution_id: str | None
    job_id: str | None
    model_call_id: str | None
    message_id: str | None
    semantic_kind: str
    byte_length: int
    turn_scope: str | None
    request_log_thread_id: str | None

# 与正文 locator 同次查询提交和 owner；按 item 主键选集做索引连接，不扫描未消费历史。
CATALOG_READ_COLUMNS = (
    STORED_COMMIT_COLUMNS
    + ",execution.session_id,execution.thread_id,turn.session_id,turn.thread_id,"
    "meta.session_id,meta.thread_id,meta.committed_jsonl_offset"
)
CATALOG_READ_CONTEXT_JOINS = (
    "LEFT JOIN storage_commits commit_record ON commit_record.commit_id=item.commit_id "
    "LEFT JOIN executions execution ON execution.execution_id=item.execution_id "
    "LEFT JOIN turn_records turn ON turn.turn_id=item.turn_id "
    "JOIN database_meta meta ON meta.singleton_id=1 "
)
CATALOG_READ_JOINS = " FROM item_catalog item " + CATALOG_READ_CONTEXT_JOINS


def validate_catalog_read_boundary(
    connection: sqlite3.Connection, boundary: Sequence[object], *,
    item_id: str, offset: int, length: int,
    validated_commits: set[int], validated_scopes: set[tuple[str, str]],
) -> None:
    """只核实际消费 item 的提交与历史授权；校验结果仅在本次读取内共用。"""
    (*commit, execution_session, execution_thread, turn_session, turn_thread,
     session_id, thread_id, committed_offset) = boundary
    commit_id = strict_non_negative_int(commit[0], field=f"item_catalog storage commit: {item_id}")
    if commit_id not in validated_commits:
        validate_stored_commit(commit)
        validated_commits.add(commit_id)
    start = strict_non_negative_int(commit[1], field="storage commit jsonl_start_offset")
    end = strict_non_negative_int(commit[2], field="storage commit jsonl_end_offset")
    committed = strict_non_negative_int(committed_offset, field="database_meta.committed_jsonl_offset")
    if not start <= offset < offset + length <= end <= committed:
        raise RuntimeError(f"storage commit 的 item catalog offset 不在已提交边界内: item_id={item_id}")
    execution_scope = (execution_session, execution_thread) if execution_session is not None else None
    turn_scope = (turn_session, turn_thread) if turn_session is not None else None
    if execution_scope is not None and turn_scope is not None and execution_scope != turn_scope:
        raise ValueError(f"source-mismatch: canonical item 的 Turn/execution 历史 owner 不一致: {item_id}")
    owner = (strict_text(session_id, field="database_meta.session_id"),
             strict_text(thread_id, field="database_meta.thread_id"))
    scope = execution_scope or turn_scope or owner
    item_owner = (strict_text(scope[0], field="item owner session_id"),
                  strict_text(scope[1], field="item owner thread_id"))
    if item_owner not in validated_scopes:
        require_historical_scope(connection, *item_owner, current_owner=owner)
        validated_scopes.add(item_owner)


def resolve_summary(
    connection: sqlite3.Connection, stream: BinaryIO, item: CanonicalItemRecord,
    *, length: int, max_item_bytes: int | None = None,
) -> CanonicalItemRecord:
    """从同一提交快照读取最终调用的完整输出。候选可已退役，不再读取任务状态。"""
    refs = summary_output_refs(item)
    if not refs:
        return item
    body = item.payload["summary"]
    rows = connection.execute(
        "SELECT output.item_id,output.jsonl_offset,output.jsonl_length,owner.session_id,owner.thread_id "
        "FROM item_catalog output JOIN executions owner ON owner.execution_id=output.execution_id "
        "JOIN model_calls call ON call.execution_id=owner.execution_id AND call.session_id=owner.session_id "
        "AND call.thread_id=owner.thread_id "
        "JOIN executions adopter ON adopter.session_id=owner.session_id AND adopter.thread_id=owner.thread_id "
        "JOIN item_catalog summary ON summary.item_sequence=? AND summary.execution_id=adopter.execution_id "
        "WHERE adopter.execution_id=? AND output.execution_id=? AND call.model_call_id=? AND owner.turn_id IS NULL "
        "AND owner.execution_origin='internal' AND owner.outcome='completed' "
        "AND owner.last_model_call_id=call.model_call_id AND call.outcome='completed' "
        "AND output.semantic_kind='assistant_output' AND output.status='completed' "
        "AND json_extract(output.projection_manifest_json,'$.projection_identity.model_call_id')=call.model_call_id "
        "ORDER BY output.item_sequence",
        (item.item_sequence, item.producer_ref["invocation_id"], body["execution_id"], body["model_call_id"]),
    ).fetchall()
    if len(rows) != len(refs):
        raise ValueError(f"source-mismatch: 正式摘要的派生输出不完整: {item.item_id}")
    if max_item_bytes is not None and length + sum(row[2] for row in rows) > max_item_bytes:
        raise ValueError(f"摘要及派生输出超过内容读取上限: {item.item_id}")
    parts = []
    for ref, (item_id, offset, size, session, thread) in zip(refs, rows, strict=True):
        if (item_id, session, thread) != (ref.ref_id, ref.session_id, ref.thread_id):
            raise ValueError(f"source-mismatch: 摘要输出顺序或 owner 不一致: {item.item_id}")
        output = RolloutCanonicalReadMixin._read_item_at(
            connection, stream, sequence=ref.item_sequence, offset=offset, length=size, expected_output=ref,
        )
        parts.append(summary_output_text(output))
    text = render_summary(body, "".join(parts))
    if max_item_bytes is not None and len(text.encode("utf-8")) > max_item_bytes:
        raise ValueError(f"摘要展开正文超过内容读取上限: {item.item_id}")
    return replace(item, resolved_summary=text)


class RolloutCanonicalReadMixin:
    @staticmethod
    def _read_item_at(
        connection: sqlite3.Connection,
        stream: BinaryIO,
        *,
        sequence: int | None = None,
        offset: int,
        length: int,
        validated_commits: set[int] | None = None,
        validated_scopes: set[tuple[str, str]] | None = None,
        capture_bytes: Callable[[bytes], object] | None = None,
        expected_output: ContextRef | None = None,
    ) -> CanonicalItemRecord:
        """从 catalog 指向的 JSONL line 读取并校验唯一 canonical item。

        ``messages`` 只是 LangGraph 的投影定位表。任何 history/checkpoint
        恢复都必须先通过它定位 item，再从 JSONL/catalog 校验身份、长度
        和不可变 envelope；envelope 不允许包含 message projection。
        """
        if sequence is not None:
            sequence = strict_non_negative_int(sequence, field="item sequence")
        offset = strict_non_negative_int(offset, field="item offset")
        length = strict_non_negative_int(length, field="item length")
        if length == 0:
            raise RuntimeError(
                f"item locator 非法: sequence={sequence}, offset={offset}, length={length}"
            )
        stream.seek(offset)
        raw = stream.read(length)
        if len(raw) != length:
            raise RuntimeError(f"item locator 超出 JSONL: sequence={sequence}")
        # 消息 locator 只有字节坐标；同次 catalog 查询解析 sequence，避免先定位再回查。
        predicate, parameters = (
            ("item.item_sequence=?", (sequence,)) if sequence is not None
            else ("item.jsonl_offset=? AND item.jsonl_length=? LIMIT 2", (offset, length))
        )
        rows = connection.execute(
            "SELECT item.item_id,item.jsonl_offset,item.jsonl_length,"
            "item.projection_manifest_json,item.tool_call_id,item.payload_length,item.source_revision,"
            + CATALOG_READ_COLUMNS + ",item.item_sequence" + CATALOG_READ_JOINS + "WHERE " + predicate,
            parameters,
        ).fetchall()
        if sequence is None and len(rows) != 1:
            raise RuntimeError("message locator 必须恰好指向一个 canonical item")
        if not rows:
            raise RuntimeError(f"item 缺少 item_catalog: sequence={sequence}")
        catalog = rows[0]
        if sequence is None:
            sequence = strict_non_negative_int(catalog[-1], field="item_catalog.item_sequence")
        item_id = strict_text(catalog[0], field="item_catalog.item_id")
        catalog_offset = strict_non_negative_int(
            catalog[1], field=f"item_catalog.jsonl_offset: {item_id}"
        )
        catalog_length = strict_non_negative_int(
            catalog[2], field=f"item_catalog.jsonl_length: {item_id}"
        )
        if catalog_length == 0:
            raise RuntimeError(
                f"item_catalog.jsonl_length 必须大于 0: {item_id}"
            )
        if catalog_offset != offset or catalog_length != length:
            raise RuntimeError(
                f"item catalog 与 JSONL locator 不一致: {item_id}"
            )
        validate_catalog_read_boundary(
            connection, catalog[7:-1], item_id=item_id, offset=offset, length=length,
            validated_commits=set() if validated_commits is None else validated_commits,
            validated_scopes=set() if validated_scopes is None else validated_scopes,
        )
        item = read_catalog_body(
            raw, sequence=sequence, item_id=item_id,
            payload_length=strict_non_negative_int(catalog[5], field="item_catalog.payload_length"),
            source_revision=strict_optional_text(catalog[6], field="item_catalog.source_revision"),
        )
        relations = connection.execute(
            "SELECT relation_ordinal,relation,target_ref FROM canonical_item_relation_targets "
            "WHERE item_sequence=? ORDER BY relation_ordinal", (item.item_sequence,),
        ).fetchall()
        validate_catalog_projection(
            item, connection=connection,
            projection_manifest_json=strict_text(catalog[3], field="item_catalog.projection_manifest_json"),
            tool_call_id=strict_optional_text(catalog[4], field="item_catalog.tool_call_id"),
            relation_rows=relations,
        )
        if capture_bytes is not None:
            capture_bytes(raw)
        if expected_output is not None:
            if ContextRef.canonical_item(
                item, session_id=expected_output.session_id, thread_id=expected_output.thread_id,
            ) != expected_output:
                raise ValueError(f"source-mismatch: 正式摘要输出与冻结引用不一致: {item.item_id}")
        elif item.semantic_kind == "compaction_summary":
            return resolve_summary(connection, stream, item, length=length)
        return item

    def _read_canonical_item_from_catalog(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        item_id: str,
    ) -> CanonicalItemRecord:
        """在同一写事务中恢复一个已提交 catalog item，供 projection 补齐。"""
        row = connection.execute(
            "SELECT item_sequence, jsonl_offset, jsonl_length "
            "FROM item_catalog WHERE item_id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError(f"canonical item 不存在: {item_id}")
        sequence = strict_non_negative_int(
            row[0], field="item_catalog.item_sequence"
        )
        offset = strict_non_negative_int(row[1], field="item_catalog.jsonl_offset")
        length = strict_non_negative_int(row[2], field="item_catalog.jsonl_length")
        if length == 0:
            raise RuntimeError(f"canonical item JSONL locator 长度非法: {item_id}")
        jsonl_path = self.jsonl_path(
            session_id,
            checkpoint_ns,
            thread_id=thread_id,
        )
        with jsonl_path.open("rb") as stream:
            item = self._read_item_at(
                connection, stream, sequence=sequence, offset=offset, length=length,
            )
        if item.item_id != item_id:
            raise RuntimeError(f"canonical item catalog 与 JSONL identity 冲突: {item_id}")
        return item


def inspect_item_metadata(connection: sqlite3.Connection, view_id: str, *, item_id: str | None,
                          message_id: str | None, frozen_segment: SharedForkSegment | None = None) -> ItemInspectionMetadata | None:
    """先由 ID 索引缩小到单个 Item，再核当前 view 成员；不读正文。"""
    # 内部提示的请求归属来自正式采纳它的派发，生成提示的执行可以是前一个 Turn。
    call_evidence = frozen_model_call_evidence("call") if frozen_segment is not None else ""
    row = connection.execute(
        "WITH scope AS (SELECT :view_id AS view_id, :context_cutoff AS context_cutoff), "
        "candidate AS (SELECT COALESCE(:item_id,(SELECT source.item_id FROM messages message "
        "JOIN item_catalog source ON source.jsonl_offset=message.jsonl_offset AND source.jsonl_length=message.jsonl_length "
        "WHERE message.message_id=:message_id ORDER BY source.item_sequence DESC LIMIT 1)) AS item_id),"
        "notice_call AS (SELECT call.model_call_id,call.execution_id FROM candidate "
        "JOIN item_catalog item ON item.item_id=candidate.item_id AND item.semantic_kind IN ('runtime_notice','task_input') "
        "JOIN context_assembly_explicit_selections selection ON selection.ref_type='canonical_item' AND selection.ref_id=item.item_id "
        "JOIN model_calls call ON call.assembly_id=selection.assembly_id "
        "JOIN executions owner ON owner.execution_id=call.execution_id "
        "WHERE selection.included=1 AND call.dispatch_state IN ('dispatched','completed','failed') "
        + call_evidence +
        "AND (item.semantic_kind='runtime_notice' OR owner.turn_id=item.turn_id) ORDER BY call.rowid LIMIT 1) "
        "SELECT item.item_id,COALESCE(execution.turn_id,item.turn_id),execution.execution_id,execution.job_id,"
        "COALESCE(json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id'),"
        "notice.model_call_id,CASE WHEN scope.context_cutoff IS NULL AND item.semantic_kind IN ('user_input','task_input') "
        "THEN execution.first_model_call_id END),"
        "COALESCE(json_extract(item.projection_manifest_json,'$.projection_identity.projection_message_id'),"
        "(SELECT message_id FROM messages WHERE jsonl_offset=item.jsonl_offset AND jsonl_length=item.jsonl_length LIMIT 1)),"
        "item.semantic_kind,item.jsonl_length,item.turn_scope,"
        "CASE WHEN execution.session_id=(SELECT session_id FROM database_meta WHERE singleton_id=1) "
        "THEN execution.thread_id END "
        "FROM candidate CROSS JOIN scope JOIN item_catalog item ON item.item_id=candidate.item_id "
        "LEFT JOIN notice_call notice ON 1=1 "
        "LEFT JOIN executions execution ON execution.execution_id=COALESCE(notice.execution_id,item.execution_id) "
        "WHERE (scope.context_cutoff IS NOT NULL OR item.semantic_kind NOT IN ('runtime_notice','task_input') "
        "OR notice.model_call_id IS NOT NULL) "
        "AND (:commit_cutoff IS NULL OR item.commit_id<=:commit_cutoff) "
        "AND EXISTS(SELECT 1 FROM context_view_items member WHERE member.view_id=scope.view_id "
        "AND member.item_id=item.item_id AND member.visible=1 "
        "AND ((scope.context_cutoff IS NOT NULL AND member.context_selected=1 AND member.context_ordinal<=scope.context_cutoff) "
        "OR (scope.context_cutoff IS NULL AND (member.source_kind='canonical' OR (((member.source_kind='display_only' AND item.turn_id IS NULL "
        "AND execution.execution_origin='internal') OR (item.semantic_kind='runtime_notice' AND notice.model_call_id IS NOT NULL)) "
        "AND NOT EXISTS (SELECT 1 FROM storage_commits admission "
        "WHERE admission.commit_kind='execution_admission' AND admission.subject_id=execution.execution_id "
        "AND admission.idempotency_key='internal-admission:'||execution.admission_idempotency_key "
        "AND json_extract(admission.metadata_json,'$.request_input.kind')='derived_reference'))))))",
        {
            "view_id": view_id, "item_id": item_id, "message_id": message_id,
            "context_cutoff": frozen_segment.context_cutoff if frozen_segment is not None else None,
            "commit_cutoff": frozen_segment.commit_cutoff if frozen_segment is not None else None,
            "checkpoint_id": frozen_segment.checkpoint_id if frozen_segment is not None else None,
        },
    ).fetchone()
    return ItemInspectionMetadata(*row) if row is not None else None
