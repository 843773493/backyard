"""canonical catalog 写入与按 SQLite locator 读取。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from app.abstractions.turn_terminal_status import (
    ToolResultCompletion,
    ToolResultRecovery,
)
from app.core.sqlite_state import utc_now_text as _now
from app.core.tool_activity import retained_ui
from app.domain.itemized.enums import (
    CommitKind,
    SemanticKind,
)
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.hashing import (
    sha256_jcs,
)
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ItemProjectionManifest,
    ProjectionGroup,
    ToolExecutionEvidence,
)
from app.domain.itemized.identity.tool_call_identity import (
    provider_tool_call_id,
    scoped_tool_call_id,
)
from app.domain.itemized.records import CanonicalItemRecord
from app.schemas.internal_v2.message_stream import TranscriptHistoryVersionDTO
from app.services.infrastructure.rollout_context.storage.catalog.tool_result_identity import (
    _same_tool_result_payload,
    _select_existing_tool_result,
    _strict_db_optional_text,
    _strict_db_text,
    _tool_result_identity,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text as _json,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_text,
)
from app.services.infrastructure.tool_output_store import store_program_calls

PrecedingWrites = Callable[[sqlite3.Connection], None]


def declared_tool_name(
    admission: ExecutionAdmission, model_call_id: str, tool_call_id: str, declaration_items: Sequence[CanonicalItemRecord],
) -> str:
    """从原调用声明解析真实工具名，不能信任审批覆盖或完成事件的展示名。"""
    provider_id = provider_tool_call_id(ItemProjectionIdentity(model_call_id=model_call_id), tool_call_id)
    names: set[str] = set()
    for item in declaration_items:
        calls = item.payload.get("tool_calls")
        calls = calls if isinstance(calls, list) else [{"id": item.payload.get("tool_call_id"), "name": item.payload.get("name")}]
        for call in calls:
            if not isinstance(call, Mapping) or not isinstance(call.get("id"), str):
                raise TypeError("原工具声明缺少真实 call identity")
            if provider_tool_call_id(item.projection_identity, call["id"]) != provider_id:
                continue
            if item.turn_id != admission.turn_id or item.status != "completed":
                raise RuntimeError("工具终态与原声明的 execution/Turn/status 不一致")
            names.add(strict_text(call.get("name"), field="tool_call.name"))
    if len(names) != 1:
        raise RuntimeError("工具终态缺少唯一原 ModelCall 的完整工具声明")
    return names.pop()


def freeze_tool_result(
    admission: ExecutionAdmission, completion: ToolResultCompletion, tool_name: str, *, created_at: str | None = None,
) -> CanonicalItemRecord:
    """实时接纳和冷恢复使用相同的真实 attempt 载体。"""
    ui = retained_ui(completion.ui)
    return CanonicalItemRecord.create(
        item_sequence=1, item_id=completion.item_id,
        semantic_kind="tool_result", payload_kind="tool_result", status="completed",
        producer_ref={"producer_kind": "tool", "producer_id": completion.tool_attempt_id, "invocation_id": completion.model_call_id},
        payload={
            "tool_call_id": completion.tool_call_id,
            "tool_invocation_id": completion.tool_invocation_id,
            "tool_attempt_id": completion.tool_attempt_id,
            "result_id": completion.tool_attempt_id, "name": tool_name,
            "content": completion.content, "tool_outcome": completion.tool_outcome,
            "execution_confirmed": completion.tool_outcome != "unknown",
            **({"tool_ui": ui} if ui else {}),
            **({"artifact": completion.artifact} if completion.artifact is not None else {}),
            **({"tool_execution": completion.tool_execution.to_dict()}
               if completion.tool_execution is not None else {}),
        },
        projection_identity=ItemProjectionIdentity(model_call_id=completion.model_call_id), turn_id=admission.turn_id,
        turn_scope="turn_member" if admission.turn_id is not None else None,
        message_group_id=f"message-{completion.tool_attempt_id}", wire_role="tool",
        created_at=created_at,
    )


@dataclass(frozen=True, slots=True)
class _HistoryCoordinate:
    """从索引核对未交接范围，不打开正文。"""

    item_id: str
    semantic_kind: str
    status: str
    tool_call_id: str | None
    projection_identity: ItemProjectionIdentity | None
    projection_group: ProjectionGroup | None
    tool_execution: ToolExecutionEvidence | None
    producer_ref: Mapping[str, object]
    has_read_file_image: bool


@dataclass(slots=True)
class TranscriptCommit:
    """仅在这一批的写入成功后，向展示队列交接同一视图的水位和成员。"""

    version: TranscriptHistoryVersionDTO | None = None
    view_id: str | None = None
    selected: frozenset[str] = frozenset()

    @staticmethod
    def anchor_candidates(
        items: Sequence[CanonicalItemRecord | _HistoryCoordinate], blocks: Sequence[tuple[str, str, int, str]] = (),
    ) -> dict[str, tuple[str, dict[str, object]]]:
        """等待提交时只保留定位字段，不让展示队列持有正文或图片。"""
        candidates: dict[str, tuple[str, dict[str, object]]] = {}
        block_ids: dict[tuple[object, ...], int] = {}
        # 采用整个 AIMessage 时，原 part 身份位于消息组末项。只在本次闭合的同一请求内匹配。
        coordinates: dict[tuple[str, bool], list[tuple[str, int]]] = {}
        for model, block, index, carrier in blocks:
            if carrier not in {"text", "output_text", "reasoning", "reasoning_content", "reasoning_items",
                               "thinking", "redacted_thinking", "reasoning_summary"}:
                continue
            coordinates.setdefault((model, carrier not in {"text", "output_text"}), []).append((block, index))
        calls_with_tools = {identity.model_call_id for item in items
                            if item.semantic_kind == "tool_call" and item.status == "completed"
                            and (identity := item.projection_identity) is not None}
        for position, item in enumerate(items):
            identity = item.projection_identity
            if (call_id := item.tool_call_id) is not None:
                if item.status != "completed":
                    continue
                # 模型请求也可能保留同一结果的 ToolMessage。它没有 attempt 身份，
                # 不能作为执行交接依据，也不能覆盖原工具结果的精确定位。
                if (item.semantic_kind == "tool_result" and item.tool_execution is None
                        and identity is not None and identity.projection_message_id is not None):
                    continue
                if identity is not None and identity.model_call_id is not None:
                    call_id = scoped_tool_call_id(identity.model_call_id, provider_tool_call_id(identity, call_id))
                attempt = None
                if item.semantic_kind == "tool_result":
                    if item.tool_execution is not None:
                        attempt = item.tool_execution.tool_attempt_id
                    elif (identity is not None and identity.model_call_id and item.producer_ref.get("producer_kind") == "tool"
                          and item.producer_ref.get("invocation_id") == identity.model_call_id):
                        # 启动前拒绝有原结果身份，但没有执行耗时证据。沿同一结果生产者交接。
                        attempt = item.producer_ref["producer_id"]
                candidates[item.item_id] = ("tool.items_committed", {
                    "item_id": item.item_id, "tool_call_id": call_id,
                    "is_result": item.semantic_kind == "tool_result",
                    **({"tool_attempt_id": attempt} if attempt else {}),
                    **({"carrier_type": "image"} if item.has_read_file_image else {}),
                })
            elif (identity is not None and identity.model_call_id is not None
                  and (item.semantic_kind == "reasoning" or item.semantic_kind == "assistant_output"
                       and (item.status != "completed" or identity.model_call_id in calls_with_tools))):
                # 同批工具声明确认这是过程输出。其它可能成为最终回复的正文等 Turn 终态交接。
                model = identity.model_call_id
                block, index = identity.block_id, identity.block_index
                if block is None:
                    choices = coordinates.get((model, item.semantic_kind == "reasoning"), ())
                    if not choices:
                        continue
                    group = item.projection_group
                    ordinal = group.ordinal if group else 0
                    end = position + group.size - ordinal - 1 if group else position
                    if end >= len(items) or not (last := items[end].projection_identity) or last.model_call_id != model:
                        continue
                    ref = next((part for part in last.content_part_refs if part.index == ordinal), None)
                    carrier = identity.reasoning_carrier
                    provider_id = carrier.id if carrier and carrier.id else ref.id if ref else None
                    provider_index = carrier.index if carrier and carrier.index is not None else ref.index if ref else None
                    if provider_id is not None or provider_index is not None:
                        choices = [(key, i) for key, i in choices
                                   if (provider_id is None or key == f"{model}:block:{provider_id}")
                                   and (provider_index is None or provider_index == i)]
                    if len(choices) != 1:
                        continue
                    block, index = choices[0]
                key = (model, block, index)
                block_ids[key] = block_ids.get(key, 0) + 1
                candidates[item.item_id] = ("block.items_committed", {
                    "item_id": item.item_id, "block_id": block, "model_call_id": model, "block_index": index,
                })
        if block_ids:
            return {key: (event, item) for key, (event, item) in candidates.items()
                    if event != "block.items_committed" or block_ids[item["model_call_id"], item["block_id"], item["block_index"]] == 1}
        return candidates

    @staticmethod
    def pending_coordinates(
        connection: sqlite3.Connection, pending: Mapping[str, object],
    ) -> dict[str, tuple[str, dict[str, object]]]:
        """仅在交付缺口按未结 ModelCall 批量定位，适用于声明和结果分处不同提交的情况。"""
        rows = connection.execute(
            "SELECT item.item_id,item.semantic_kind,item.status,item.tool_call_id,item.projection_manifest_json,"
            "item.producer_ref_json,preview.phase FROM json_each(?) scope CROSS JOIN item_catalog item INDEXED BY item_catalog_model_tool_index "
            "ON json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id')=scope.value "
            "LEFT JOIN item_projections preview USING(item_sequence) "
            "WHERE item.execution_id=? AND item.turn_id IS ? "
            "AND item.semantic_kind IN ('tool_call','tool_result','reasoning','assistant_output') "
            "ORDER BY item.item_sequence",
            (json.dumps(pending["models"]), pending["execution_id"], pending["turn_id"]),
        )
        items = []
        for item_id, kind, status, call, raw, producer, phase in rows:
            manifest = ItemProjectionManifest.from_dict(json.loads(raw))
            items.append(_HistoryCoordinate(
                item_id, kind, status, call, manifest.projection_identity, manifest.projection_group,
                manifest.tool_execution, json.loads(producer), phase == "tool_result_image",
            ))
        return TranscriptCommit.anchor_candidates(items, pending["blocks"])

    @staticmethod
    def selected_items(
        connection: sqlite3.Connection, view_id: str | None, item_ids: Sequence[str],
    ) -> frozenset[str]:
        return frozenset(row[0] for row in connection.execute(
            "SELECT requested.value FROM json_each(?) requested "
            "CROSS JOIN context_membership_item_ids item ON item.item_id=requested.value "
            "CROSS JOIN context_view_item_blocks ref USING(block_id) "
            "WHERE ref.view_id=? AND item.visible=1",
            (json.dumps(item_ids), view_id),
        ))


class CanonicalItemCommitMixin:
    def commit_tool_result(
        self, admission: ExecutionAdmission, completion: ToolResultCompletion,
        *, recovery: ToolResultRecovery | None = None, checkpoint_ns: str = "",
    ) -> CanonicalItemRecord | None:
        """实时与冷恢复共用原 admission/attempt 的唯一 canonical 工具终态写入。"""
        session_id, thread_id = admission.session_id, admission.thread_id
        if recovery not in {None, "observation", "restart"} or recovery and completion.tool_outcome != "unknown":
            raise ValueError("冷恢复只允许提交明确未知的工具终态通知")
        identity = ItemProjectionIdentity(model_call_id=completion.model_call_id)
        provider_id = provider_tool_call_id(identity, completion.tool_call_id)
        # 原 Job 的准入由调用方先定位。独占写锁内复核后，声明、重试、发布与回读共用同一连接。
        with self._storage.write_connection(session_id, thread_id, checkpoint_ns) as connection:
            if self.execution_admission(
                session_id, thread_id=thread_id, execution_id=admission.execution_id,
                checkpoint_ns=checkpoint_ns, writer_connection=connection,
            ) != admission:
                raise RuntimeError("工具终态的原 execution admission 已漂移")
            model_owner = connection.execute(
                "SELECT execution_id FROM model_calls WHERE session_id=? AND thread_id=? AND model_call_id=?",
                (session_id, thread_id, completion.model_call_id),
            ).fetchone()
            # 先按调用索引取得 locator，再恢复声明原序，避免为排序遍历全部历史工具调用。
            declarations = connection.execute(
                "SELECT item_id,execution_id,turn_id FROM item_catalog WHERE item_sequence IN ("
                "SELECT item_sequence FROM item_catalog WHERE semantic_kind='tool_call' "
                "AND json_extract(projection_manifest_json,'$.projection_identity.model_call_id')=?) ORDER BY item_sequence",
                (completion.model_call_id,),
            ).fetchall()
            scoped_id = scoped_tool_call_id(completion.model_call_id, provider_id)
            previous = connection.execute(
                "SELECT item_id,execution_id FROM item_catalog WHERE item_id=? OR "
                "(semantic_kind='tool_result' AND tool_call_id IN (?,?) "
                "AND json_extract(projection_manifest_json,'$.projection_identity.model_call_id')=?) "
                "ORDER BY item_sequence",
                (completion.item_id, provider_id, scoped_id, completion.model_call_id),
            ).fetchall()
            # 工具开始身份先于普通尝试落盘。强退可能丢掉整组，也可能只提交了模型登记。
            # 没有可对账的声明或结果时，由失联终态报告未知，不凭展示证据补建调用。
            evidence = completion.tool_execution
            if (recovery == "restart" and not declarations and not previous
                    and model_owner in (None, (admission.execution_id,)) and completion.tool_call_id == scoped_id
                    and evidence is not None and evidence.outcome == "outcome_unknown"
                    and (evidence.session_id, evidence.thread_id) == (session_id, thread_id)):
                return None
            if model_owner != (admission.execution_id,):
                raise RuntimeError("工具终态的 ModelCall 不属于原 execution")
            declaration_items = self._storage.read_items(
                session_id, thread_id, checkpoint_ns=checkpoint_ns,
                item_ids=tuple(row[0] for row in declarations), connection=connection,
            ) if declarations else ()
            if any(row[1:] != (admission.execution_id, admission.turn_id) for row in declarations):
                raise RuntimeError("工具声明与原 execution/Turn 不一致")
            tool_name = declared_tool_name(admission, completion.model_call_id, completion.tool_call_id, declaration_items)
            previous_items = self._storage.read_items(
                session_id, thread_id, checkpoint_ns=checkpoint_ns,
                item_ids=tuple(row[0] for row in previous), connection=connection,
            ) if previous else ()
            existing = None
            request_carriers = []
            for row, item in zip(previous, previous_items, strict=True):
                if row[1] != admission.execution_id or item.turn_id != admission.turn_id:
                    raise RuntimeError("工具结果 carrier 与原 execution/Turn 不一致")
                if item.item_id != completion.item_id:
                    projection = item.projection_identity
                    message_id = projection.projection_message_id if projection is not None else None
                    if (
                        item.semantic_kind == "tool_result" and item.status == "completed"
                        and message_id is not None and projection.model_call_id == completion.model_call_id
                        and item.item_id == f"item-{message_id}"
                        and item.message_group_id == f"message-{message_id}"
                        and item.producer_ref == {"producer_kind": "provider", "producer_id": message_id, "invocation_id": admission.execution_id}
                        and isinstance(item.payload, Mapping)
                        and item.payload.get("result_id") == message_id
                        and "tool_attempt_id" not in item.payload and "tool_invocation_id" not in item.payload
                    ):
                        request_carriers.append(item)
                        continue
                    # projection 消息不是 attempt；真实 attempt carrier 必须精确同 A。
                    raise RuntimeError(
                        "同一 tool_call_id 已绑定其他工具终态 attempt: "
                        f"tool_call_id={completion.tool_call_id}, attempt={completion.tool_attempt_id}"
                    )
                existing = item
                expected_identity = {
                    "tool_call_id": completion.tool_call_id,
                    "tool_invocation_id": completion.tool_invocation_id,
                    "tool_attempt_id": completion.tool_attempt_id,
                    "result_id": completion.tool_attempt_id,
                    "name": tool_name,
                }
                if (existing.semantic_kind != "tool_result" or existing.status != "completed"
                        or existing.turn_id != admission.turn_id or existing.projection_identity != identity
                        or existing.producer_ref != {"producer_kind": "tool", "producer_id": completion.tool_attempt_id, "invocation_id": completion.model_call_id}
                        or not isinstance(existing.payload, Mapping)
                        or any(existing.payload.get(key) != value for key, value in expected_identity.items())):
                    raise RuntimeError("已提交工具终态与原 attempt 身份冲突")
            if len(request_carriers) > 1:
                raise RuntimeError("同一工具调用存在多个 request result carrier，拒绝猜测恢复")
            carrier = request_carriers[0] if request_carriers else None
            if recovery and existing is not None:
                if carrier is not None and not _same_tool_result_payload(existing, carrier):
                    raise ItemSchemaError("同一 tool_call_id 的 tool_result 正文发生变化")
                # canonical 已提交而消息流未镜像时，保留真实四态，不改写成未知。
                return existing
            if recovery and carrier is not None:
                payload = carrier.payload
                outcome = payload.get("tool_outcome")
                if outcome not in {"success", "failure", "cancelled", "unknown"} or payload.get("execution_confirmed") is not (outcome != "unknown"):
                    raise RuntimeError("request result carrier 缺少明确工具结局/执行确认")
                completion = replace(completion, content=payload["content"], artifact=payload.get("artifact"), tool_outcome=outcome)
            if completion.program_calls is not None:
                if tool_name != "run_code":
                    raise RuntimeError("编排明细不属于普通工具")
                calls = store_program_calls(
                    self._storage.root(session_id, checkpoint_ns, thread_id=thread_id),
                    completion.tool_attempt_id, completion.program_calls, publication=(self._storage.sessions_dir, admission),
                )
                completion = replace(completion, artifact={**(completion.artifact or {}), "calls": calls})
            result_item = freeze_tool_result(
                admission, completion, tool_name, created_at=existing.created_at if existing is not None else None,
            )
            if carrier is not None and not _same_tool_result_payload(result_item, carrier):
                raise ItemSchemaError("同一 tool_call_id 的 tool_result 正文发生变化")
            connection.execute("BEGIN IMMEDIATE")
            self._append_items_connection(
                connection, session_id, thread_id, (result_item,), execution_id=admission.execution_id,
                checkpoint_ns=checkpoint_ns, commit_kind=CommitKind.ITEM_CONVERGENCE, context_selected=True,
            )
            self._storage._commit_connection(connection)
            return self._storage.read_items(
                session_id, thread_id, checkpoint_ns=checkpoint_ns,
                item_ids=(completion.item_id,), connection=connection,
            )[0]

    def append_item(
        self,
        session_id: str,
        thread_id: str,
        item: CanonicalItemRecord,
        *,
        execution_id: str,
        checkpoint_ns: str = "",
        commit_kind: str = CommitKind.ITEM_CONVERGENCE,
    ) -> int:
        """追加一个 immutable canonical item，并返回 storage commit id。"""
        return self.append_items(
            session_id,
            thread_id,
            (item,),
            execution_id=execution_id,
            checkpoint_ns=checkpoint_ns,
            commit_kind=commit_kind,
        )[0]

    def append_items(
        self,
        session_id: str,
        thread_id: str,
        items: Sequence[CanonicalItemRecord],
        *,
        execution_id: str,
        checkpoint_ns: str = "",
        commit_kind: str = CommitKind.ITEM_CONVERGENCE,
        context_selected: bool = True,
        transcript: TranscriptCommit | None = None,
        preceding_writes: PrecedingWrites | None = None,
    ) -> tuple[int, ...]:
        """原子追加一组 canonical item，并为流式 block 分配连续序号。

        provider block 的 item identity 在内存中先确定，物理 ``item_sequence``
        则由 session owner 在提交时分配。这样同一 model call 的多个 block
        能落在一个 item-bearing commit 中，重试同一批 identity 时保持幂等，
        同时不允许调用方伪造或跳过 session 的全局序号。
        """
        if not items:
            raise ValueError("append_items 至少需要一个 canonical item")
        execution_id = strict_text(execution_id, field="execution_id")
        with self._storage.write_connection(session_id, thread_id, checkpoint_ns, append_only=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if preceding_writes is not None:
                preceding_writes(connection)
            commits = self._append_items_connection(
                connection, session_id, thread_id, items, execution_id=execution_id,
                checkpoint_ns=checkpoint_ns, commit_kind=commit_kind, context_selected=context_selected,
            )

            self._storage._commit_connection(connection)
            if transcript is not None:
                # 仍持原 Thread 写锁。即使幂等复用或 Fork 导致切换视图，也按实际成员交接。
                branch_id, epoch = self._storage._namespace_state(connection, checkpoint_ns)
                view_id = self._storage._active_context_view_id(connection, checkpoint_ns, branch_id)
                revision, = connection.execute(
                    "SELECT history_view_revision FROM database_meta WHERE singleton_id=1"
                ).fetchone()
                transcript.view_id = view_id
                transcript.selected = TranscriptCommit.selected_items(
                    connection, view_id, tuple(item.item_id for item in items),
                )
                transcript.version = TranscriptHistoryVersionDTO(projection_epoch=epoch, history_view_revision=revision)
            return commits

    def _append_items_connection(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str,
        items: Sequence[CanonicalItemRecord], *, execution_id: str, checkpoint_ns: str,
        commit_kind: str, context_selected: bool,
    ) -> tuple[int, ...]:
        admission_row = connection.execute(
            "SELECT turn_id, execution_origin FROM executions "
            "WHERE session_id = ? AND thread_id = ? AND execution_id = ?",
            (session_id, thread_id, execution_id),
        ).fetchone()
        if admission_row is None:
            raise RuntimeError(
                "canonical append 缺少当前 SessionThread 的 durable execution admission: "
                f"session_id={session_id}, thread_id={thread_id}, "
                f"execution_id={execution_id}"
            )
        admitted_turn_id = _strict_db_optional_text(
            admission_row[0], field="executions.turn_id"
        )
        execution_origin = _strict_db_text(
            admission_row[1], field="executions.execution_origin"
        )
        if execution_origin not in {"turn", "internal"}:
            raise RuntimeError(
                f"canonical append execution_origin 非法: {execution_origin!r}"
            )
        if execution_origin == "turn" and admitted_turn_id is None:
            raise RuntimeError("user_turn append admission 缺少真实 Turn")
        if execution_origin == "internal" and admitted_turn_id is not None:
            raise RuntimeError("internal append admission 不得绑定 Turn")
        if any(item.turn_id != admitted_turn_id for item in items):
            raise RuntimeError(
                "canonical append item Turn attribution 与 durable execution admission 不一致: "
                f"execution_id={execution_id}"
            )
        existing_commit_ids: list[int] = []
        resolved_item_ids: list[str] = []
        pending: list[CanonicalItemRecord] = []
        for item in items:
            existing = connection.execute(
                "SELECT commit_id, execution_id FROM item_catalog "
                "WHERE item_id = ?",
                (item.item_id,),
            ).fetchone()
            if existing is None:
                if item.semantic_kind == SemanticKind.TOOL_RESULT:
                    existing_result = _select_existing_tool_result(
                        connection, item
                    )
                    if existing_result is not None:
                        result_item_id = _strict_db_text(
                            existing_result[0],
                            field="item_catalog.item_id",
                        )
                        result_commit_id = strict_non_negative_int(
                            existing_result[1],
                            field="item_catalog.commit_id",
                        )
                        # 复用统一的定点读取与完整性校验，不能为一条结果加载整个 JSONL。
                        existing_item = self._storage._read_canonical_item_from_catalog(
                            connection, session_id=session_id, thread_id=thread_id,
                            checkpoint_ns=checkpoint_ns, item_id=result_item_id,
                        )
                        if not _same_tool_result_payload(existing_item, item):
                            identity = _tool_result_identity(item)
                            raise ItemSchemaError(
                                "同一 tool_call_id 的 tool_result 正文发生变化: "
                                f"{identity[0] if identity is not None else 'unknown'}"
                            )
                        # request 的投影 P 与实际 attempt A 必须分别持久化；
                        # 两种到达顺序都不能让正文复用吞掉另一类身份。
                        incoming_is_request_carrier = isinstance(
                            (
                                item.projection_identity.projection_message_id
                                if item.projection_identity is not None
                                else None
                            ),
                            str,
                        )
                        existing_is_request_carrier = isinstance(
                            (
                                existing_item.projection_identity.projection_message_id
                                if existing_item.projection_identity is not None
                                else None
                            ),
                            str,
                        )
                        if incoming_is_request_carrier != existing_is_request_carrier:
                            pending.append(item)
                            continue
                        existing_commit_ids.append(result_commit_id)
                        resolved_item_ids.append(result_item_id)
                        continue
                pending.append(item)
                continue
            stored = self._storage._read_canonical_item_from_catalog(
                connection, session_id=session_id, thread_id=thread_id,
                checkpoint_ns=checkpoint_ns, item_id=item.item_id,
            )
            if _json(stored.to_dict()) != _json(replace(item, item_sequence=stored.item_sequence).to_dict()):
                raise ItemSchemaError(
                    "canonical item_id immutable identity/status/payload 冲突: "
                    f"{item.item_id}"
                )
            if existing[0] is None:
                raise RuntimeError(
                    f"canonical item 缺少所属 commit: {item.item_id}"
                )
            stored_execution_id = _strict_db_optional_text(
                existing[1],
                field=f"item_catalog.execution_id:{item.item_id}",
            )
            if stored_execution_id is None:
                raise RuntimeError(
                    "既有 canonical item 缺少 execution attribution: "
                    f"{item.item_id}"
                )
            existing_commit_ids.append(
                strict_non_negative_int(
                    existing[0], field="item_catalog.commit_id"
                )
            )
            resolved_item_ids.append(item.item_id)
        if not pending:
            # 幂等正文仍可能首次发布终态membership，与普通append保持同一事务边界。
            self._storage._append_context_view_items(
                connection,
                checkpoint_ns=checkpoint_ns,
                item_ids=resolved_item_ids,
                source_kind="display_only" if execution_origin == "internal" else "canonical",
                context_selected=context_selected,
            )
            return tuple(dict.fromkeys(existing_commit_ids))
        last_sequence_row = connection.execute(
            "SELECT last_item_sequence FROM database_meta WHERE singleton_id = 1"
        ).fetchone()
        if last_sequence_row is None:
            raise RuntimeError("rollout database_meta 缺少 last_item_sequence")
        last_sequence = strict_non_negative_int(
            last_sequence_row[0], field="database_meta.last_item_sequence"
        )
        pending = [
            replace(item, item_sequence=last_sequence + index + 1)
            for index, item in enumerate(pending)
        ]
        commit_id, _offset = self._storage._append_records_transaction(
            connection,
            thread_id,
            checkpoint_ns,
            pending,
            session_id=session_id,
            commit_kind=commit_kind,
            subject_id=pending[0].item_id,
            idempotency_key="items:"
            + sha256_jcs([item.item_id for item in pending]),
            begin_transaction=False,
        )
        message_meta = connection.execute(
            "SELECT last_message_sequence FROM database_meta WHERE singleton_id = 1"
        ).fetchone()
        if message_meta is None:
            raise RuntimeError("canonical append 缺少 message sequence 元数据")
        previous_message_sequence = strict_non_negative_int(
            message_meta[0], field="database_meta.last_message_sequence"
        )
        next_message_sequence = previous_message_sequence + 1
        new_message_sequences: list[int] = []
        branch_id, _projection_epoch = self._storage._namespace_state(connection, checkpoint_ns)
        timestamp = _now()
        for item in pending:
            self._storage._bind_canonical_item_execution(
                connection,
                item_id=item.item_id,
                execution_id=execution_id,
            )
            # 只协调现有 projection owner；canonical append 与真实配对索引
            # 同事务发布，避免下一 prepare 只看见旧 checkpoint 的消息范围。
            materialized = self._context.checkpoints._materialize_canonical_message_projection(
                connection, item, thread_id=thread_id, session_id=session_id,
                checkpoint_ns=checkpoint_ns, commit_id=commit_id,
                message_sequence=next_message_sequence, timestamp=timestamp,
            )
            if materialized is None:
                continue
            sequence, message_id, role = materialized
            if sequence > previous_message_sequence:
                new_message_sequences.append(sequence)
                next_message_sequence = sequence + 1
                if item.turn_id is not None:
                    self._storage._upsert_turn(
                        connection, item.turn_id, sequence, message_id, role,
                        branch_id, timestamp,
                    )
        if new_message_sequences or (execution_origin == "internal" and pending):
            meta_update = connection.execute(
                "UPDATE database_meta SET last_message_sequence = ?, "
                "history_view_revision = history_view_revision + 1, updated_at = ? "
                "WHERE singleton_id = 1",
                (new_message_sequences[-1] if new_message_sequences else previous_message_sequence, timestamp),
            )
            if meta_update.rowcount != 1:
                raise RuntimeError("canonical append message sequence 元数据更新失败")
        # canonical sink 可能在 LangGraph 创建下一条 checkpoint view
        # 之前提交（尤其是 tool_result）。当前 active view 的 item
        # membership 必须在同一 SQLite 事务内立即可见，否则下一次
        # provider assembly 会看到 tool_call 却看不到对应 result。
        self._storage._append_context_view_items(
            connection,
            checkpoint_ns=checkpoint_ns,
            item_ids=(item.item_id for item in pending),
            source_kind="display_only" if execution_origin == "internal" else "canonical",
            context_selected=context_selected,
        )
        return tuple(dict.fromkeys((*existing_commit_ids, commit_id)))

    def append_request_groups(
        self, session_id: str, thread_id: str, *,
        groups: Sequence[Sequence[CanonicalItemRecord]], execution_id: str,
        checkpoint_ns: str = "",
    ) -> tuple[str, ...]:
        """完整 typed group 统一提交；已提交的部分成员必须显式拒绝。"""
        if not groups:
            return ()
        candidates = tuple(item for group in groups for item in group)
        with self._storage._lock(thread_id, checkpoint_ns, session_id=session_id):
            with self._storage._connect(thread_id, checkpoint_ns, session_id=session_id, read_only=True) as connection:
                for item in candidates:
                    if connection.execute("SELECT item_id FROM item_catalog WHERE item_id=?", (item.item_id,)).fetchone() is not None:
                        raise RuntimeError(f"canonical message group 仅有部分已提交成员: {item.item_id}")
            self.append_items(session_id, thread_id, candidates, execution_id=execution_id,
                              checkpoint_ns=checkpoint_ns, commit_kind=CommitKind.ITEM_CONVERGENCE)
        return tuple(item.item_id for item in candidates)
