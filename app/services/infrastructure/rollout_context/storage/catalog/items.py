"""canonical catalog 写入与按 SQLite locator 读取。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING, BinaryIO

from app.core.sqlite_state import utc_now_text as _now
from app.domain.itemized.enums import (
    CommitKind,
    CommitMode,
    ControlOutcome,
    SemanticKind,
)
from app.domain.itemized.identity.refs import ContextRef, ref_identity
from app.domain.itemized.records import (
    CanonicalItemRecord,
    RuntimeNoticePayload,
    task_input_notice,
)
from app.domain.itemized.runtime import ProvenanceEdge
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    check_resource_target,
)
from app.services.infrastructure.resource_platform.virtual_resources.values import (
    ResourceTargetAction,
    ResourceTargetContext,
    ResourceTargetFacts,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
    read_local_scopes,
)
from app.services.infrastructure.rollout_context.storage.catalog.integrity import (
    encode_item_projection,
)
from app.services.infrastructure.rollout_context.storage.catalog.item_reader import (
    CATALOG_READ_COLUMNS,
    CATALOG_READ_JOINS,
    validate_catalog_read_boundary,
)
from app.services.infrastructure.rollout_context.storage.catalog.item_recovery import (
    AvailableItems,
    DerivedRepair,
    ItemReadGap,
    read_catalog_entry,
    repair_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.message_groups import (
    find_message_locator,
    read_message_group,
)
from app.services.infrastructure.rollout_context.storage.catalog.message_revisions import (
    validate_message_revision_source,
)
from app.services.infrastructure.rollout_context.storage.catalog.projections import (
    item_preview,
)
from app.services.infrastructure.rollout_context.storage.catalog.tool_result_identity import (
    _strict_db_optional_text,
    _strict_db_text,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RequestMessageGroup,
    RolloutNotMaterializedError,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text as _json,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_text,
    strict_text,
)
from app.services.infrastructure.tool_output_store import (
    HistoricalToolOutput,
    program_dependencies,
)

FrozenForkItem = tuple[CanonicalItemRecord, tuple[str, str]]

if TYPE_CHECKING:
    from app.domain.session_catalog import SharedForkSegment
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutReadSnapshot,
    )


class RolloutItemsMixin:
    """只负责 canonical item 的 JSONL/catalog transaction 与定位读取。"""

    @staticmethod
    def find_runtime_state_item_id(connection: sqlite3.Connection, source_id: str, revision: str) -> str | None:
        row = connection.execute(
            "SELECT item_id FROM item_catalog WHERE source_revision=? "
            "AND json_extract(producer_ref_json,'$.producer_id')=? AND item_id GLOB 'item-rstate_*' "
            "ORDER BY item_sequence LIMIT 1", (revision, source_id),
        ).fetchone()
        return row[0] if row is not None else None

    @staticmethod
    def _require_canonical_model_call(
        connection: sqlite3.Connection, *, item_id: str, model_call_id: str,
    ) -> str:
        """正文 producer 必须绑定同一历史 execution 的真实 ModelCall 与 assembly。"""
        row = connection.execute(
            "SELECT call.assembly_id,execution.session_id,execution.thread_id,execution.execution_id,"
            "call.session_id,call.thread_id,call.execution_id,"
            "assembly.session_id,assembly.thread_id,assembly.execution_id "
            "FROM item_catalog item LEFT JOIN executions execution ON execution.execution_id=item.execution_id "
            "LEFT JOIN model_calls call ON call.model_call_id=? "
            "LEFT JOIN context_assemblies assembly ON assembly.assembly_id=call.assembly_id "
            "WHERE item.item_id=?", (model_call_id, item_id),
        ).fetchone()
        if row is None or row[4] is None:
            raise ValueError(f"source-mismatch: canonical item 的 ModelCall 缺失: {item_id}/{model_call_id}")
        if not isinstance(row[0], str) or not row[0] or row[7] is None:
            raise ValueError(f"source-mismatch: canonical item 的 ModelCall assembly 缺失: {item_id}/{model_call_id}")
        if row[1] is None or row[1:4] != row[4:7] or row[4:7] != row[7:10]:
            raise ValueError(f"source-mismatch: canonical item 的 ModelCall/assembly 历史 execution 不一致: {item_id}/{model_call_id}")
        return row[0]

    @staticmethod
    def check_fork_canonical_snapshot(
        connection: sqlite3.Connection, source: ResourceTargetFacts, target: ResourceTargetContext,
        *, choice: ResourceTargetAction | None,
    ) -> None:
        """正文共用一次快照决策；来源 ModelCall 仍须在发布前按原归属闭合。"""
        if (connection.execute("SELECT 1 FROM item_catalog LIMIT 1").fetchone() is not None
                and check_resource_target(source, target, choice=choice).action != "copy_snapshot"):
            raise ValueError("canonical 正文 owner 只支持冻结快照导入")
        invalid = connection.execute(
            "SELECT item.item_id, json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
            "FROM item_catalog item "
            "LEFT JOIN executions execution ON execution.execution_id=item.execution_id "
            "LEFT JOIN model_calls call ON call.model_call_id="
            "json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
            "LEFT JOIN context_assemblies assembly ON assembly.assembly_id=call.assembly_id "
            "WHERE json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') IS NOT NULL "
            "AND (execution.session_id IS NULL OR call.session_id IS NULL OR assembly.session_id IS NULL "
            "OR typeof(call.assembly_id)<>'text' OR call.assembly_id='' "
            "OR (execution.session_id,execution.thread_id,execution.execution_id) "
            "IS NOT (call.session_id,call.thread_id,call.execution_id) "
            "OR (call.session_id,call.thread_id,call.execution_id) "
            "IS NOT (assembly.session_id,assembly.thread_id,assembly.execution_id)) LIMIT 1",
        ).fetchone()
        if invalid is not None:
            raise ValueError(
                f"source-mismatch: canonical item 的 ModelCall/assembly 缺失或历史 execution 不一致: "
                f"{invalid[0]}/{invalid[1]}"
            )

    def committed_tool_result_id(
        self, session_id: str, thread_id: str, model_call_id: str, tool_call_id: str,
    ) -> str | None:
        """只读精确 attempt 的提交 locator；请求投影不是第二个执行结果。"""
        with self._lock(thread_id, "", session_id=session_id), self._connect(
            thread_id, session_id=session_id, read_only=True,
        ) as connection:
            connection.execute("BEGIN")
            self._validate_schema_state(connection)
            self._require_current_rollout_format(connection)
            owner = connection.execute(
                "SELECT session_id,thread_id,database_state,committed_jsonl_offset "
                "FROM database_meta WHERE singleton_id=1"
            ).fetchone()
            if owner is None or owner[:2] != (session_id, thread_id) or owner[2] != "active":
                raise RuntimeError("邮箱恢复的 canonical rollout owner/state 不一致")
            committed_offset = strict_non_negative_int(owner[3], field="database_meta.committed_jsonl_offset")
            if self.jsonl_path(session_id, thread_id=thread_id).stat().st_size < committed_offset:
                raise RuntimeError("邮箱恢复的 canonical JSONL 小于已提交边界")
            rows = connection.execute(
                "SELECT item_id,jsonl_offset,jsonl_length,commit_id FROM item_catalog "
                "INDEXED BY item_catalog_background_result_identity WHERE semantic_kind='tool_result' "
                "AND status='completed' AND tool_call_id IN (?,?) "
                "AND json_extract(projection_manifest_json,'$.projection_identity.model_call_id')=? "
                "AND json_extract(projection_manifest_json,'$.projection_identity.projection_message_id') IS NULL LIMIT 2",
                (tool_call_id, f"{model_call_id}:tool-call:{tool_call_id}", model_call_id),
            ).fetchall()
            if len(rows) > 1:
                raise RuntimeError("邮箱消费的 canonical ToolResult identity 歧义")
            if rows:
                item_id, offset, length, commit_id = rows[0]
                commit = connection.execute(
                    "SELECT status,jsonl_start_offset,jsonl_end_offset FROM storage_commits WHERE commit_id=?",
                    (commit_id,),
                ).fetchone()
                if commit is None or commit[0] != "committed" or not (
                    0 <= commit[1] <= offset < offset + length <= commit[2] <= committed_offset
                ):
                    raise RuntimeError("邮箱恢复的 canonical ToolResult 缺少真实提交边界")
                return str(item_id)
            return None

    def _insert_canonical_item(
        self,
        connection: sqlite3.Connection,
        item: CanonicalItemRecord,
        *,
        commit_id: int,
        jsonl_offset: int,
        jsonl_bytes: bytes,
        commit_recorded_at: str,
    ) -> None:
        """写入唯一 canonical catalog，并生成对应 item projection。"""
        # 提交事务在追加 JSONL 前已完整校验 item；这里只提取镜像字段，不重复编码正文。
        if item.projection_group is None or item.projection_group.ordinal == item.projection_group.size - 1:
            validate_message_revision_source(connection, item)
        if (
            not isinstance(commit_id, int)
            or isinstance(commit_id, bool)
            or commit_id < 0
        ):
            raise RuntimeError("item_catalog.commit_id 必须是非负整数")
        if (
            not isinstance(jsonl_offset, int)
            or isinstance(jsonl_offset, bool)
            or jsonl_offset < 0
        ):
            raise RuntimeError("item_catalog.jsonl_offset 必须是非负整数")
        jsonl_length = len(jsonl_bytes)
        if jsonl_length == 0:
            raise RuntimeError("item_catalog.jsonl_length 必须是正整数")
        # 正文长度与唯一 canonical locator 在本次提交中登记。
        connection.execute(
            "INSERT INTO item_catalog(item_sequence, item_id, semantic_kind, "
            "payload_kind, status, turn_id, turn_scope, message_group_id, "
            "wire_role, producer_ref_json, payload_length, source_revision, "
            "jsonl_offset, jsonl_length, commit_id, "
            "searchable, created_at, projection_manifest_json, tool_call_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item.item_sequence,
                item.item_id,
                item.semantic_kind,
                item.payload_kind,
                item.status,
                item.turn_id,
                item.turn_scope,
                item.message_group_id,
                item.wire_role,
                _json(item.producer_ref),
                item.payload_length,
                item.source_revision,
                jsonl_offset,
                jsonl_length,
                commit_id,
                int(
                    item.semantic_kind
                    in {SemanticKind.USER_INPUT, SemanticKind.ASSISTANT_OUTPUT}
                ),
                item.created_at,
                encode_item_projection(item),
                item.tool_call_id,
            ),
        )
        self._insert_item_projection(connection, item, commit_recorded_at, item_preview(item, jsonl_length))
        self._insert_canonical_relations(connection, item)
        if item.semantic_kind == SemanticKind.TOOL_RESULT:
            for ordinal, ref in enumerate(program_dependencies(item.payload)):
                connection.execute(
                    "INSERT INTO item_resource_references VALUES (?, ?, 'program_output', ?)",
                    (item.item_id, ordinal, f"{ref.uri}#{ref.byte_count}:{ref.sha256}"),
                )
            output = HistoricalToolOutput.from_payload(item.payload)
            if output is not None:
                connection.execute(
                    "INSERT INTO item_tool_output_refs VALUES (?,?,?,?)",
                    (item.item_id, output.uri, output.byte_count, output.sha256),
                )
        payload = task_input_notice(item.payload) if item.semantic_kind == SemanticKind.TASK_INPUT else item.payload
        if item.semantic_kind in {SemanticKind.USER_INPUT, SemanticKind.RUNTIME_NOTICE, SemanticKind.TASK_INPUT} and isinstance(payload, Mapping):
            # 用户与内部消息的 typed 附件槽在首次 canonical 提交时统一登记。
            # 同一附件的多次使用分别归各 item，不借用 blob owner 的单 item_ref。
            attachments = payload.get("attachments", [])
            if item.semantic_kind != SemanticKind.USER_INPUT and set(payload) & {"prompt", "display_part"}:
                attachments = list(RuntimeNoticePayload.from_dict(payload).attachments)
            if not isinstance(attachments, list):
                raise TypeError("canonical attachments 必须是 typed list")
            for ordinal, attachment in enumerate(attachments):
                if not isinstance(attachment, Mapping):
                    raise TypeError("canonical attachment 必须是 typed mapping")
                file_id = strict_text(attachment.get("file_id"), field="canonical.attachment.file_id")
                connection.execute(
                    "INSERT INTO item_resource_references VALUES (?, ?, 'attachment', ?)",
                    (item.item_id, ordinal, file_id),
                )

    def _insert_canonical_relations(
        self,
        connection: sqlite3.Connection,
        item: CanonicalItemRecord,
    ) -> None:
        """关系表只是 canonical tuple 的有序派生索引，不能独立发布关系。"""
        owners: dict[tuple[str | None, str | None], int] = {}
        rows = []
        for ordinal, relation in enumerate(item.provenance_relations):
            target = relation.to_dict()
            del target["relation"]
            owner = {key: target.pop(key) for key in ("target_session_id", "target_thread_id") if key in target}
            scope = (relation.target_session_id, relation.target_thread_id)
            if owner and scope not in owners:
                identity = _json(owner)
                connection.execute(
                    "INSERT INTO canonical_relation_owners(owner_json) VALUES (?) ON CONFLICT(owner_json) DO NOTHING",
                    (identity,),
                )
                owners[scope], = connection.execute(
                    "SELECT owner_id FROM canonical_relation_owners WHERE owner_json=?", (identity,),
                ).fetchone()
            rows.append((item.item_sequence, ordinal, relation.relation, _json(target), owners.get(scope)))
        connection.executemany("INSERT INTO canonical_item_relations VALUES (?,?,?,?,?)", rows)



    def read_request_groups(
        self, session_id: str, thread_id: str, *, turn_id: str | None,
        execution_id: str, message_locators: Sequence[tuple[str, str | None]], checkpoint_ns: str = "",
        writer_connection: sqlite3.Connection | None = None,
    ) -> tuple[RequestMessageGroup, ...]:
        """读取请求 group 的 canonical locator 和 admission；不解析消息协议。"""
        session_id = strict_text(session_id, field="session_id")
        execution_id = strict_text(execution_id, field="execution_id")
        if turn_id is not None:
            turn_id = strict_text(turn_id, field="turn_id")
        groups: list[RequestMessageGroup] = []
        with self.read_connection(session_id, thread_id, checkpoint_ns, connection=writer_connection) as connection:
            admission = connection.execute(
                "SELECT turn_id,execution_origin FROM executions "
                "WHERE session_id=? AND thread_id=? AND execution_id=?",
                (session_id, thread_id, execution_id),
            ).fetchone()
            if admission is None:
                raise RuntimeError(
                    "request item canonicalization 缺少当前 SessionThread 的 durable execution admission: "
                    f"session_id={session_id}, thread_id={thread_id}, execution_id={execution_id}"
                )
            admitted_turn_id = _strict_db_optional_text(admission[0], field="executions.turn_id")
            origin = _strict_db_text(admission[1], field="executions.execution_origin")
            if turn_id != admitted_turn_id:
                raise RuntimeError(f"request item Turn 与 durable execution admission 不一致: execution_id={execution_id}")
            if origin == "turn" and turn_id is None:
                raise RuntimeError("user_turn request item admission 缺少真实 Turn")
            if origin == "internal" and turn_id is not None:
                raise RuntimeError("internal request item admission 必须 Turn-less")
            if not message_locators:
                return ()
            # 同一批请求共用提交与历史授权的校验结果；每个成员仍读取实际正文并核对边界和投影。
            read_item = partial(self._read_item_at, validated_commits=set(), validated_scopes=set())
            with self.jsonl_path(session_id, checkpoint_ns, thread_id=thread_id).open("rb") as stream:
                for message_id, item_id in message_locators:
                    locator = find_message_locator(connection, message_id, item_id=item_id)
                    attribution = locator[1:3] if locator is not None else (turn_id, execution_id)
                    if not isinstance(attribution[1], str) or not attribution[1]:
                        raise RuntimeError(f"request message 缺少 canonical execution attribution: {message_id}")
                    items = tuple(read_message_group(
                        connection, stream, offset=locator[3], length=locator[4], read_item=read_item,
                    )) if locator is not None else ()
                    groups.append(RequestMessageGroup(message_id, attribution[0], attribution[1], items))
        return tuple(groups)


    def append_control_commit(
        self,
        session_id: str,
        thread_id: str,
        *,
        outcome: str,
        checkpoint_ns: str = "",
        commit_kind: str = CommitKind.TERMINAL_CONVERGENCE,
        metadata: Mapping[str, object] | None = None,
        subject_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> int:
        """记录没有 JSONL item 的 control/terminal outcome。"""
        if outcome not in {value.value for value in ControlOutcome}:
            raise ValueError(f"未知 control outcome: {outcome}")
        with self.write_connection(session_id, thread_id, checkpoint_ns) as connection:
            commit_id, _offset = self._append_records_transaction(
                connection,
                thread_id,
                checkpoint_ns,
                (),
                session_id=session_id,
                commit_kind=commit_kind,
                commit_mode=CommitMode.METADATA_ONLY.value,
                outcome=outcome,
                metadata=metadata,
                subject_id=subject_id,
                idempotency_key=idempotency_key,
            )
            self._commit_connection(connection)
            return commit_id

    def read_ref_items(
        self,
        session_id: str,
        thread_id: str,
        *,
        refs: Iterable[ContextRef],
        checkpoint_ns: str = "",
        snapshot: RolloutReadSnapshot | None = None,
    ) -> dict[tuple[str, str, str], CanonicalItemRecord]:
        """按 ref 的精确线程读取，目标 ref 可解析至已发布 Fork 冻结段。

        read_items 仍是单物理 rollout 的 locator 原语；ContextRef 消费者
        只能从这里取得带身份的 registry，不能先压成一组裸 item ID。
        """
        references = tuple(refs)
        if any(not isinstance(ref, ContextRef) or ref.ref_type != "canonical_item" for ref in references):
            raise TypeError("canonical ref reader 只接受 canonical ContextRef")
        with (
            self.open_read_snapshot(session_id, thread_id, checkpoint_ns)
            if snapshot is None else nullcontext(snapshot)
        ) as read:
            if (read.session_id, read.thread_id, read.checkpoint_ns) != (session_id, thread_id, checkpoint_ns):
                raise ValueError("read snapshot 与目标 rollout 不一致")
            connection = read.connection
            owner = current_scope(connection)
            if owner != (session_id, thread_id):
                raise ValueError("source-mismatch: canonical ref reader 物理 owner 不一致")
            groups: dict[tuple[str, str], list[ContextRef]] = {}
            for ref in references:
                groups.setdefault((ref.session_id, ref.thread_id), []).append(ref)
            result: dict[tuple[str, str, str], CanonicalItemRecord] = {}
            for scope, group in groups.items():
                # 独立副本的 binding 只授权目标本地已捕获的正文。
                # 只核实际引用的冻结来源，当前 owner 不遍历无关的历史 binding。
                local = scope == owner or scope in read_local_scopes(
                    connection, historical_scope_key=scope,
                )
                item_ids = dict.fromkeys(ref.ref_id for ref in group)
                target_context = local and not checkpoint_ns
                items = self.read_items(
                    *(owner if local else scope), checkpoint_ns=checkpoint_ns,
                    item_ids=item_ids,
                    snapshot=read if local else None,
                    require_all=not target_context,
                )
                by_id = {item.item_id: item for item in items}
                if target_context and len(by_id) != len(item_ids):
                    missing = tuple(item_id for item_id in item_ids if item_id not in by_id)
                    by_id.update({
                        item_id: item for item_id, (item, _) in
                        self.read_shared_fork_items(session_id, thread_id, missing).items()
                    })
                for ref in group:
                    result[ref_identity(ref)] = by_id[ref.ref_id]
            return result

    @staticmethod
    def shared_fork_members(
        snapshot: RolloutReadSnapshot, segment: SharedForkSegment, item_ids: set[str] | None,
    ) -> list[tuple[str, str, str]]:
        scope_sql = "" if item_ids is None else "AND member.item_id IN (SELECT value FROM json_each(?)) "
        scope_params = () if item_ids is None else (_json(sorted(item_ids)),)
        return snapshot.connection.execute(
            "SELECT member.item_id,COALESCE(execution.session_id,?),COALESCE(execution.thread_id,?) "
            "FROM context_view_items member JOIN item_catalog item USING(item_id) "
            "LEFT JOIN executions execution ON execution.execution_id=item.execution_id "
            "WHERE member.view_id=? AND member.visible=1 AND member.source_kind='canonical' "
            "AND member.context_selected=1 AND member.context_ordinal<=? AND item.commit_id<=? "
            + scope_sql + "ORDER BY member.context_ordinal",
            (snapshot.session_id, segment.thread_id, segment.view_id,
             segment.context_cutoff, segment.commit_cutoff, *scope_params),
        ).fetchall()

    def shared_fork_context_ids(self, session_id: str, thread_id: str, *, item_ids: set[str]) -> tuple[str, ...]:
        """封存位置只核对指定成员的冻结顺序。"""
        ids: list[str] = []
        for segment in self.fork_history_segments(session_id, thread_id):
            with self.open_frozen_fork_snapshot(session_id, segment) as (source, _head):
                ids.extend(row[0] for row in self.shared_fork_members(source, segment, item_ids))
        return tuple(ids)

    def read_shared_fork_items(
        self, session_id: str, thread_id: str, item_ids: tuple[str, ...] | None = None,
    ) -> dict[str, FrozenForkItem]:
        """在每段的同一冻结快照中定位并读取正文，完整选集按上下文顺序返回。"""
        segments = self.fork_history_segments(session_id, thread_id)
        remaining = set(item_ids) if item_ids is not None else None
        items: dict[str, FrozenForkItem] = {}
        for segment in segments if remaining is None else reversed(segments):
            with self.open_frozen_fork_snapshot(session_id, segment) as (source, _head):
                owners = {item_id: (owner_session, owner_thread) for item_id, owner_session, owner_thread
                          in self.shared_fork_members(source, segment, remaining)}
                if not owners:
                    continue
                bodies = {item.item_id: item for item in self.read_items(
                    source.session_id, source.thread_id, item_ids=owners, snapshot=source,
                )}
                items.update((item_id, (bodies[item_id], owner)) for item_id, owner in owners.items())
                if remaining is not None:
                    remaining.difference_update(owners)
                    if not remaining:
                        break
        if remaining:
            raise KeyError("canonical item catalog 缺少请求的 item: " + ",".join(key for key in item_ids if key in remaining))
        return items

    def read_items(
        self,
        session_id: str,
        thread_id: str,
        *,
        checkpoint_ns: str = "",
        item_ids: Iterable[str] | None = None,
        snapshot: RolloutReadSnapshot | None = None,
        connection: sqlite3.Connection | None = None,
        require_all: bool = True,
        max_item_bytes: int | None = None,
    ) -> list[CanonicalItemRecord]:
        """精确读取不接受损坏或缺失的依赖。"""
        return self._read_catalog_items(
            session_id, thread_id, checkpoint_ns=checkpoint_ns, item_ids=item_ids,
            snapshot=snapshot, connection=connection, require_all=require_all,
            max_item_bytes=max_item_bytes, gaps=None,
        )

    def read_available_items(
        self, session_id: str, thread_id: str, *, item_ids: Iterable[str],
        checkpoint_ns: str = "", snapshot: RolloutReadSnapshot | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> AvailableItems:
        """仅消费调用方按可见视图选定的 ID。缺口和可用记录均沿用原选集顺序。"""
        values = tuple(dict.fromkeys(item_ids))
        gaps: list[ItemReadGap] = []
        items = self._read_catalog_items(
            session_id, thread_id, checkpoint_ns=checkpoint_ns, item_ids=values,
            snapshot=snapshot, connection=connection, require_all=False,
            max_item_bytes=None, gaps=gaps,
        )
        by_id = {item.item_id: item for item in items}
        by_gap = {gap.item_id: gap for gap in gaps}
        return AvailableItems(
            tuple(by_id[key] for key in values if key in by_id),
            tuple(by_gap.get(key) or ItemReadGap(key, None, "missing_catalog") for key in values if key not in by_id),
        )

    def _read_catalog_items(
        self, session_id: str, thread_id: str, *, checkpoint_ns: str, item_ids: Iterable[str] | None,
        snapshot: RolloutReadSnapshot | None, connection: sqlite3.Connection | None,
        require_all: bool, max_item_bytes: int | None, gaps: list[ItemReadGap] | None,
    ) -> list[CanonicalItemRecord]:
        """在一致的 rollout 读边界内读取已提交的 Item。

        普通读取持有 rollout 文件锁，writer 读取复用已持锁的事务连接，直到
        JSONL 正文完成校验；否则 compaction/backup 可能在 SQLite locator
        已读出后改写 JSONL，形成跨文件的半个快照。
        """
        values = tuple(dict.fromkeys(item_ids if item_ids is not None else ()))
        if any(not isinstance(item_id, str) or not item_id for item_id in values):
            raise TypeError("canonical item_ids 必须是非空字符串")
        try:
            with self.read_connection(
                session_id, thread_id, checkpoint_ns, snapshot=snapshot,
                connection=connection,
            ) as read_connection:
                # 快照入口已核格式和发布状态；借用 writer 事务仍须检查可读状态。
                if connection is not None:
                    self._require_rollout_readable(read_connection)
                # None 请求全部；显式空选集仍须过滤，不得读回全部历史。
                query = (
                    "SELECT item.item_sequence,item.item_id,item.payload_length,"
                    "item.source_revision,item.jsonl_offset,item.jsonl_length,item.projection_manifest_json,"
                    "item.tool_call_id," + CATALOG_READ_COLUMNS
                )
                if gaps is not None:
                    query += (
                        ",CASE WHEN turn.final_item_id=item.item_id THEN turn.updated_at END,"
                        "item.turn_id,item.execution_id,item.semantic_kind,item.payload_kind,item.status,"
                        "item.turn_scope,item.message_group_id,p.content,p.content_length,p.content_truncated,p.is_refusal,p.phase"
                    )
                query += CATALOG_READ_JOINS
                if gaps is not None:
                    query += "LEFT JOIN item_projections p ON p.item_sequence=item.item_sequence "

                where = f"WHERE item.item_id IN ({','.join('?' for _ in values)}) " if item_ids is not None else ""
                rows = read_connection.execute(
                    query + where + "ORDER BY item.item_sequence", values,
                ).fetchall()
                if values and require_all:
                    found_ids = {
                        _strict_db_text(row[1], field="item_catalog.item_id")
                        for row in rows
                    }
                    missing_ids = tuple(
                        item_id for item_id in values if item_id not in found_ids
                    )
                    if missing_ids:
                        raise KeyError(
                            "canonical item catalog 缺少请求的 item: "
                            + ",".join(missing_ids)
                        )
                relation_rows = read_connection.execute(
                    "SELECT item_sequence, relation_ordinal, relation, target_ref FROM canonical_item_relation_targets "
                    + ("WHERE item_sequence IN (SELECT value FROM json_each(?)) " if item_ids is not None else "")
                    + "ORDER BY item_sequence, relation_ordinal",
                    (_json([row[0] for row in rows]),) if item_ids is not None else (),
                ).fetchall()
                relations_by_item: dict[int, list[tuple[object, ...]]] = {}
                for owner, ordinal, relation, target in relation_rows:
                    relations_by_item.setdefault(owner, []).append(
                        (ordinal, relation, target)
                    )
                validated_commits: set[int] = set()
                validated_scopes: set[tuple[str, str]] = set()
                result: list[CanonicalItemRecord] = []
                # 快照已冻结并核验 thread locator；逐条搜索不再重复打开 catalog/control。
                path = snapshot.jsonl_path if snapshot is not None else self.jsonl_path(
                    session_id,
                    checkpoint_ns,
                    thread_id=thread_id,
                )
                repairs: list[DerivedRepair] = []
                locators: dict[int, dict[int, tuple[int, int]]] = {}
                with path.open("rb") as stream:
                    for sequence, item_id, payload_length, revision, offset, length, manifest, tool_call_id, *boundary in rows:
                        strict_non_negative_int(sequence, field="item_catalog.item_sequence")
                        strict_text(item_id, field="item_catalog.item_id")
                        preview = None
                        final_at = None
                        if gaps is not None:
                            preview = tuple(boundary[-5:])
                            final_at, turn_id, execution_id, *identity = boundary[-13:-5]
                            del boundary[-13:]
                            if (turn_id is not None and boundary[-5] is None
                                    or execution_id is not None and boundary[-7] is None):
                                raise ValueError(f"source-mismatch: Item 缺少 Turn 或 execution 归属: {item_id}")
                        if max_item_bytes is not None and length > max_item_bytes:
                            raise RuntimeError(f"item JSONL locator 超过投影读取上限: {item_id}")
                        # 可用读取先核对该提交本身和授权，只有派生坐标可以另行求证。
                        start = strict_non_negative_int(boundary[1], field="storage commit jsonl_start_offset")
                        end = strict_non_negative_int(boundary[2], field="storage commit jsonl_end_offset")
                        validate_catalog_read_boundary(
                            read_connection, boundary, item_id=item_id, offset=start, length=end-start,
                            validated_commits=validated_commits, validated_scopes=validated_scopes,
                        )
                        entry = read_catalog_entry(
                            read_connection, stream, item_id=item_id, sequence=sequence,
                            payload_length=payload_length, source_revision=revision, offset=offset, length=length,
                            manifest=manifest, tool_call_id=tool_call_id, relations=relations_by_item.get(sequence, ()),
                            max_item_bytes=max_item_bytes,
                            commit=boundary[:4], preview=preview, final_at=final_at, repairs=repairs, locators=locators,
                            identity=(turn_id, *identity) if gaps is not None else None,
                        )
                        if isinstance(entry, ItemReadGap):
                            assert gaps is not None
                            gaps.append(entry)
                        else:
                            result.append(entry)
                    if (repairs and connection is None and not (snapshot and snapshot.frozen_copy)
                            and self.fork_paths.source_snapshot(session_id) is None):
                        # 读锁固定 JSONL，SQLite 写事务串行化派生索引的原子替换。
                        scope = repair_scope(read_connection, checkpoint_ns)
                        observed = {row[1]: row for row in rows}
                        with self._connect(thread_id, checkpoint_ns, session_id=session_id) as writer:
                            writer.execute("BEGIN IMMEDIATE")
                            if repair_scope(writer, checkpoint_ns) != scope:
                                raise RuntimeError("recovery_required: 派生索引重建时提交范围或分支已变化")
                            for repair in repairs:
                                # 同一分支和水位内，归属、提交坐标或展示投影仍可能已被另一连接修改。
                                item_id = repair.item.item_id
                                current = writer.execute(query + "WHERE item.item_id=?", (item_id,)).fetchone()
                                original = observed[item_id]
                                if current != original:
                                    # 同一读快照可能再次遇到已按原证据修好的行；无需重复写入。
                                    if current == (
                                        *original[:4], repair.offset, repair.length, *original[6:-5],
                                        *(repair.preview if repair.preview is not None else original[-5:]),
                                    ):
                                        continue
                                    raise RuntimeError(f"recovery_required: 派生索引重建时记录已变化: {item_id}")
                                self._repair_derived_item(writer, stream, repair)
                return result
        except RolloutNotMaterializedError:
            if values:
                raise
            return []

    def _repair_derived_item(
        self, connection: sqlite3.Connection, stream: BinaryIO, repair: DerivedRepair,
    ) -> None:
        item, commit_id, offset, length, locator_changed, preview, final_at = repair
        row = connection.execute(
            "SELECT c.created_at FROM item_catalog i JOIN storage_commits c USING(commit_id) "
            "WHERE i.item_id=? AND i.item_sequence=? AND i.commit_id=?",
            (item.item_id, item.item_sequence, commit_id),
        ).fetchone()
        if row is None:
            raise RuntimeError(f"recovery_required: 派生索引重建时提交身份已变化: {item.item_id}")
        if locator_changed:
            connection.execute(
                "UPDATE item_catalog SET jsonl_offset=?,jsonl_length=? WHERE item_sequence=?",
                (offset, length, item.item_sequence),
            )
        restored = self._read_item_at(connection, stream, sequence=item.item_sequence, offset=offset, length=length)
        if restored != item:
            raise RuntimeError(f"recovery_required: 派生索引重建时正文已变化: {item.item_id}")
        if preview is not None:
            connection.execute("DELETE FROM item_projections WHERE item_sequence=?", (item.item_sequence,))
            self._insert_item_projection(connection, restored, final_at if final_at is not None else row[0], preview)

    @staticmethod
    def _bind_canonical_item_execution(
        connection: sqlite3.Connection,
        *,
        item_id: str,
        execution_id: str,
    ) -> None:
        """在同一 writer 事务内把 canonical item 绑定到确定的 execution。"""
        row = connection.execute(
            "SELECT execution_id FROM item_catalog WHERE item_id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError(f"canonical item 缺少 item_catalog: {item_id}")
        current_execution_id = strict_optional_text(
            row[0], field=f"item_catalog.execution_id:{item_id}"
        )
        if current_execution_id is not None:
            if current_execution_id != execution_id:
                raise RuntimeError(
                    "canonical item 已绑定不同 execution: "
                    f"item={item_id}, execution={current_execution_id}"
                )
            return
        cursor = connection.execute(
            "UPDATE item_catalog SET execution_id = ? "
            "WHERE item_id = ? AND execution_id IS NULL",
            (execution_id, item_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"canonical item execution 绑定失败: {item_id}")

    def register_provenance_edge(
        self,
        session_id: str,
        thread_id: str,
        edge: ProvenanceEdge,
        *,
        checkpoint_ns: str = "",
    ) -> None:
        session_id = strict_text(session_id, field="session_id")
        thread_id = strict_text(thread_id, field="thread_id")
        owner_thread_id = self.fork_paths.thread_identity(session_id, thread_id)
        checkpoint_ns = strict_text(
            checkpoint_ns, field="checkpoint_ns", allow_empty=True
        )
        with self.write_connection(session_id, owner_thread_id, checkpoint_ns) as connection:
            existing = connection.execute(
                "SELECT relation, source_ref, target_ref, attempt, supersedes_relation_id, replay_input FROM item_relations WHERE relation_id = ?",
                (edge.edge_id,),
            ).fetchone()
            expected = (
                edge.relation,
                edge.source_ref,
                edge.target_ref,
                edge.attempt,
                edge.supersedes_edge_id,
                int(edge.replay_input),
            )
            if existing is not None:
                if tuple(existing) == expected:
                    return
                raise ValueError("provenance edge identity 冲突")
            result = connection.execute(
                "INSERT INTO item_relations(relation_id, relation, source_ref, target_ref, attempt, supersedes_relation_id, replay_input, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (edge.edge_id, *expected, _now()),
            )
            if result.rowcount != 1:
                raise RuntimeError(f"provenance edge 写入失败: {edge.edge_id}")
            connection.commit()


__all__ = ["RolloutItemsMixin"]
