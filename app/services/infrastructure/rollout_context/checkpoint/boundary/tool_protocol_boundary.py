"""tool protocol 边界闭合 validator（唯一公共实现）。

rewind/history_replay/compaction 等 durable context boundary 都经由
create_context_boundary 计算目标 view 的可见 message 前缀。本模块在该
前缀上复用 canonical tool_calls 配对索引验证 closure：assistant
tool-call group 与各自匹配的 terminal tool result 必须整体位于边界同侧。
不解析消息正文、不猜测物理 offset、不合成 result、不借 source 闭合。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property

from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ItemProjectionManifest,
)
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    interrupted_tool_receipt,
)

CONFLICT_CODE = "tool-protocol-boundary-conflict"

_QUERY_CHUNK_SIZE = 500
_ToolPairKey = tuple[str | None, str, str | None, str, bool]
ToolResultBinding = tuple[int, str, int]


@dataclass(frozen=True, slots=True)
class MissingToolResult:
    assistant_sequence: int
    stored_call_id: str
    call_item_id: str


def frozen_missing_tool_item_ids(connection: sqlite3.Connection, item_ids: Sequence[str]) -> frozenset[str]:
    """只读取本次工具声明选集已有的冻结关系。"""
    if not item_ids:
        return frozenset()
    return frozenset(row[0] for row in connection.execute(
        "SELECT call.fork_missing_result_item_id FROM json_each(?) selected "
        "CROSS JOIN tool_calls call ON call.fork_missing_result_item_id=selected.value",
        (json.dumps(item_ids),),
    ))


@dataclass(frozen=True, slots=True)
class ToolProtocolSafeAnchor:
    """不含正文的安全 anchor 候选。

    cutoff_index 是 source view 有序 message sequence 上的前缀切点；
    cutoff_message_sequence 是该前缀内最后一条可见 message 的序号。
    """

    cutoff_index: int
    cutoff_message_sequence: int | None


class ToolProtocolBoundaryConflict(RuntimeError):
    """boundary 切入 assistant tool-call group 与 terminal result 之间。

    携带闭合错误码与可重选的安全 anchor 候选；不携带任何消息正文。
    """

    def __init__(
        self,
        message: str,
        *,
        safe_anchors: tuple[ToolProtocolSafeAnchor, ...],
        integrity_failure: bool = False,
        missing_results: tuple[MissingToolResult, ...] = (),
        result_bindings: tuple[ToolResultBinding, ...] = (),
    ) -> None:
        super().__init__(message)
        self.code = CONFLICT_CODE
        self.safe_anchors = safe_anchors
        self.integrity_failure = integrity_failure
        self.missing_results = missing_results
        self.result_bindings = result_bindings


@dataclass(frozen=True, slots=True)
class _ToolCarrier:
    message_id: str
    turn_id: str | None
    execution_id: str
    role: str
    status: str
    tool_call_id: str | None
    identity: ItemProjectionIdentity | None

    @property
    def checkpoint(self) -> bool:
        return self.identity is not None and self.identity.projection_message_id is not None

    @property
    def bound_message(self) -> bool:
        identity = self.identity
        return identity is None or identity.projection_message_id in {None, self.message_id}


def _tool_carriers(
    connection: sqlite3.Connection, sequences: Sequence[int],
) -> dict[int, _ToolCarrier]:
    carriers: dict[int, _ToolCarrier] = {}
    for offset in range(0, len(sequences), _QUERY_CHUNK_SIZE):
        chunk = sequences[offset : offset + _QUERY_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        rows = connection.execute(
            "SELECT message.message_sequence, message.message_id, message.turn_id, "
            "message.execution_id, message.role, item.status, item.tool_call_id, "
            "item.projection_manifest_json FROM messages AS message JOIN item_catalog AS item "
            "ON item.jsonl_offset = message.jsonl_offset AND item.jsonl_length = message.jsonl_length "
            f"WHERE message.message_sequence IN ({placeholders}) "
            "AND (message.role = 'tool' OR EXISTS (SELECT 1 FROM tool_calls AS call "
            "WHERE call.assistant_message_sequence = message.message_sequence))",
            tuple(chunk),
        ).fetchall()
        for sequence, message_id, turn_id, execution_id, role, status, call_id, manifest in rows:
            identity = ItemProjectionManifest.from_dict(json.loads(manifest)).projection_identity
            carriers[sequence] = _ToolCarrier(
                message_id, turn_id, execution_id, role, status, call_id,
                identity,
            )
    return carriers


def read_selected_tool_carriers(
    connection: sqlite3.Connection, selection_sql: str, selection_params: tuple[object, ...],
) -> tuple[tuple[int, ...], dict[int, dict[str, str]]]:
    """按实际选中 Item 取载体；selection_sql 由 owner 提供 item_id 和 context_ordinal。"""
    members = connection.execute(
        f"WITH selected AS ({selection_sql}) "
        "SELECT message.message_sequence,member.item_id,item.semantic_kind,item.tool_call_id,"
        "item.turn_id,item.execution_id,"
        "json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id'),"
        "CASE WHEN item.semantic_kind IN ('tool_call','tool_result') THEN "
        "item.status='completed' AND message.role=CASE item.semantic_kind "
        "WHEN 'tool_call' THEN 'assistant' ELSE 'tool' END "
        "AND item.execution_id=message.execution_id AND item.turn_id IS message.turn_id AND "
        "json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') IS "
        "json_extract(carrier.projection_manifest_json,'$.projection_identity.model_call_id') ELSE 1 END "
        "FROM selected member "
        "JOIN item_catalog item ON item.item_id=member.item_id "
        "LEFT JOIN item_catalog carrier ON carrier.item_id=CASE WHEN "
        "json_type(item.projection_manifest_json,'$.projection_group')='object' "
        "THEN (SELECT tail.item_id FROM item_catalog tail "
        "WHERE tail.message_group_id=item.message_group_id "
        "AND json_extract(tail.projection_manifest_json,'$.projection_group.ordinal')="
        "json_extract(tail.projection_manifest_json,'$.projection_group.size')-1) ELSE item.item_id END "
        "LEFT JOIN messages message ON message.jsonl_offset=carrier.jsonl_offset "
        "AND message.jsonl_length=carrier.jsonl_length "
        "WHERE message.message_sequence IS NOT NULL OR item.semantic_kind IN ('tool_call','tool_result') "
        "ORDER BY member.context_ordinal",
        selection_params,
    )
    carrier_sequences: dict[int, None] = {}
    declarations: dict[int, dict[str, str]] = {}
    first_tool_members: dict[tuple[str | None, str, str | None, str], str] = {}
    for sequence, item_id, kind, call_id, turn_id, execution_id, model_call_id, valid_carrier in members:
        if sequence is None or not valid_carrier or (kind in {"tool_call", "tool_result"} and not call_id):
            raise ToolProtocolBoundaryConflict(
                "tool-protocol-boundary-conflict: 工具成员身份或顺序不一致",
                safe_anchors=(), integrity_failure=True,
            )
        carrier_sequences[sequence] = None
        if kind not in {"tool_call", "tool_result"}:
            continue
        identity = ItemProjectionIdentity(model_call_id=model_call_id)
        provider_id = provider_tool_call_id(identity, call_id)
        # 同组正文可能早于工具声明。以 canonical 成员顺序校验，
        # 保留已有真实声明之后提交的另一种载体。
        first_kind = first_tool_members.setdefault((turn_id, execution_id, model_call_id, provider_id), kind)
        if kind == "tool_call":
            if first_kind == "tool_result":
                raise ToolProtocolBoundaryConflict(
                    "tool-protocol-boundary-conflict: 工具调用与结果的身份或顺序不一致",
                    safe_anchors=(), integrity_failure=True,
                )
            selected = declarations.setdefault(sequence, {})
            if provider_id in selected:
                raise ToolProtocolBoundaryConflict(
                    "tool-protocol-boundary-conflict: 同一工具消息重复声明调用",
                    safe_anchors=(), integrity_failure=True,
                )
            selected[provider_id] = item_id
    return tuple(carrier_sequences), declarations


def _same_tool_pair(call: _ToolCarrier, result: _ToolCarrier, call_id: str) -> bool:
    return (
        call.role == "assistant" and result.role == "tool"
        and result.status == "completed" and result.tool_call_id is not None
        and call.bound_message and result.bound_message
        and call.turn_id == result.turn_id and call.execution_id == result.execution_id
        and (call.identity.model_call_id if call.identity is not None else None)
        == (result.identity.model_call_id if result.identity is not None else None)
        and provider_tool_call_id(call.identity, call_id)
        == provider_tool_call_id(result.identity, result.tool_call_id)
    )


def history_tool_receipts(
    connection: sqlite3.Connection, missing: Sequence[MissingToolResult], damaged: set[str],
) -> dict[str, dict[str, str]]:
    """仅对原配对索引已结清、身份明确且正文确属本次缺口的结果提供请求证据。"""
    receipts = {}
    for declaration in missing:
        row = connection.execute(
            "SELECT call.result_message_sequence,item.item_id,item.projection_manifest_json,call.status "
            "FROM tool_calls call LEFT JOIN messages result ON result.message_sequence=call.result_message_sequence "
            "LEFT JOIN item_catalog item ON item.jsonl_offset=result.jsonl_offset AND item.jsonl_length=result.jsonl_length "
            "AND item.execution_id=result.execution_id AND item.turn_id IS result.turn_id "
            "AND item.semantic_kind='tool_result' "
            "WHERE call.assistant_message_sequence=? AND call.tool_call_id=? "
            "AND call.fork_missing_result_item_id IS NULL",
            (declaration.assistant_sequence, declaration.stored_call_id),
        ).fetchone()
        if row is None:
            continue
        result_sequence, result_id, manifest, status = row
        if result_sequence is None:
            if status == "pending" and (receipt := interrupted_tool_receipt(connection, declaration.call_item_id)):
                receipts[declaration.call_item_id] = receipt
            continue
        if result_id not in damaged or result_sequence <= declaration.assistant_sequence:
            continue
        carriers = _tool_carriers(connection, (declaration.assistant_sequence, result_sequence))
        if not _same_tool_pair(carriers[declaration.assistant_sequence], carriers[result_sequence], declaration.stored_call_id):
            continue
        evidence = ItemProjectionManifest.from_dict(json.loads(manifest))
        if status not in {"success", "error"} or evidence.tool_execution is not None and evidence.tool_execution.status == "running":
            continue
        # 纯文本结果没有结构化的 tool_outcome，成功必须同时有原配对与同一调用的执行确认。
        text = evidence.tool_result_evidence
        if text is not None and (not text.execution_confirmed or text.tool_call_id != carriers[result_sequence].tool_call_id):
            raise RuntimeError("history-unavailable: 纯文本结果与原操作凭据不一致")
        outcome = evidence.tool_outcome or ("success" if text is not None else "unknown")
        if (status == "success") != (outcome == "success"):
            raise RuntimeError("history-unavailable: 工具回执与原操作结局不一致")
        receipts[declaration.call_item_id] = {
            "call_item_id": declaration.call_item_id, "result_item_id": result_id, "outcome": outcome,
        }
    return receipts


def _cutoff_conflicts(
    connection: sqlite3.Connection,
    ordered_sequences: Sequence[int],
    position: dict[int, int],
    selected_declarations: Mapping[int, Mapping[str, str]] | None,
) -> tuple[set[int], int, tuple[MissingToolResult, ...], tuple[ToolResultBinding, ...]]:
    """从配对索引计算所有会拆散 call/result 的前缀切点。

    配对仍只来自 tool_calls；canonical locator 证明 carrier 身份并捕获
    没有配对行的结果。隐藏的跨 sink 镜像只有在实际 carrier 的唯一声明
    已选中时才可忽略，不向 view 补回任何声明。
    """
    total = len(ordered_sequences)
    invalid_from = total + 1
    # 并行工具共享 assistant，禁用区间会大量重叠；只登记起止再累加，
    # 不为每个配对重走全部切点，计算量保持为消息数与配对数之和。
    coverage_changes = [0] * (total + 2)

    def mark_unsafe(start: int, stop: int) -> None:
        coverage_changes[start] += 1
        coverage_changes[stop] -= 1

    rows: set[tuple[str, int, int | None, str | None]] = set()
    for offset in range(0, total, _QUERY_CHUNK_SIZE):
        chunk = ordered_sequences[offset : offset + _QUERY_CHUNK_SIZE]
        placeholders = ",".join("(?)" for _ in chunk)
        rows.update(
            connection.execute(
                f"WITH selected(sequence) AS (VALUES {placeholders}) "
                "SELECT tool_call_id, assistant_message_sequence, result_message_sequence, fork_missing_result_item_id "
                "FROM tool_calls WHERE assistant_message_sequence IN (SELECT sequence FROM selected) "
                "OR result_message_sequence IN (SELECT sequence FROM selected)",
                tuple(chunk),
            ).fetchall()
        )
    carrier_sequences = set(ordered_sequences)
    for _call_id, assistant_sequence, _result_sequence, _fork_missing_result_item_id in rows:
        # 可见结果可能来自另一载体的已折叠声明，只读取它实际指向的声明。
        # 可见调用的后续结果若在选集外，其载体不参与本次边界。
        carrier_sequences.add(assistant_sequence)
    carriers = _tool_carriers(connection, sorted(carrier_sequences))
    indexed_results = {result_sequence for _, _, result_sequence, _ in rows} if selected_declarations is not None else ()
    if selected_declarations is not None:
        # 一条 checkpoint 消息可以承载多项工具声明。Fork 只校验真实选中的
        # canonical 成员，不能因为借用了载体坐标就把后面的声明算进前缀。
        witnessed: dict[int, set[str]] = {}
        selected_rows = set()
        for row in rows:
            call_id, sequence, _result, _fork_missing_result_item_id = row
            if sequence not in position:
                selected_rows.add(row)
                continue
            call = carriers.get(sequence)
            identity = call.identity if call is not None else None
            raw_id = provider_tool_call_id(identity, call_id)
            if raw_id in selected_declarations.get(sequence, ()):
                selected_rows.add(row)
                witnessed.setdefault(sequence, set()).add(raw_id)
        for sequence, expected in selected_declarations.items():
            if expected.keys() != witnessed.get(sequence):
                invalid_from = min(invalid_from, position[sequence] + 1)
        rows = selected_rows
    unique_assistant_sequence_by_result: dict[int, int | None] = {}
    visible_results: set[int] = set()
    closed_carrier_pairs: dict[_ToolPairKey, tuple[int, int] | None] = {}
    first_declaration: dict[_ToolPairKey, int] = {}
    missing_results: dict[str, MissingToolResult] = {}
    missing_without_model_call = False

    def pair_identity(call: _ToolCarrier, call_id: str) -> _ToolPairKey | None:
        identity = call.identity
        if identity is None or identity.model_call_id is None:
            # 精确 Fork 不得把同一执行内无法消歧的重复声明冻结为多个缺失结果。
            # 无 ModelCall 的记录不能用于跨载体归并。
            if selected_declarations is not None:
                return call.turn_id, call.execution_id, None, call_id, call.checkpoint
            return None
        return (call.turn_id, call.execution_id, identity.model_call_id,
                provider_tool_call_id(identity, call_id), call.checkpoint)

    prior_results: dict[_ToolPairKey, int] = {}
    retargeted: list[ToolResultBinding] = []
    if selected_declarations is not None:
        for sequence in ordered_sequences:
            result = carriers.get(sequence)
            if (sequence in indexed_results or result is None or result.role != "tool"
                    or result.tool_call_id is None or result.status != "completed" or not result.bound_message):
                continue
            key = pair_identity(result, result.tool_call_id)
            if key is not None and key[2] is not None:
                prior_results.setdefault(key, sequence)

    for call_id, assistant_sequence, result_sequence, _fork_missing_result_item_id in rows:
        call = carriers.get(assistant_sequence)
        call_index = position.get(assistant_sequence)
        if call_index is not None and (
            call is None or call.role != "assistant" or not call.bound_message
            or (selected_declarations is None and call.status != "completed")
        ):
            # 主动分支只能向前跳过合法的未闭合调用，不能掩盖声明自身的损坏。
            invalid_from = min(invalid_from, call_index + 1)
        key = pair_identity(call, call_id) if call is not None and call.bound_message else None
        if key is not None and call_index is not None:
            # 同一载体重复声明属于选集损坏，即使两条声明都还没有可见结果。
            # 只从第二条声明进入前缀时起拒绝；同一调用的另一种载体仍可等价归并。
            previous = first_declaration.get(key)
            if previous is not None:
                invalid_from = min(invalid_from, max(previous, call_index) + 1)
            first_declaration[key] = call_index if previous is None else min(previous, call_index)
        if result_sequence not in position:
            continue
        result = carriers.get(result_sequence)
        if call is None or result is None or not _same_tool_pair(call, result, call_id):
            continue
        if call.checkpoint == result.checkpoint:
            # None 表示同一 result 已对应多条 assistant call。
            if result_sequence in unique_assistant_sequence_by_result:
                unique_assistant_sequence_by_result[result_sequence] = None
            else:
                unique_assistant_sequence_by_result[result_sequence] = assistant_sequence
        if call_index is not None:
            visible_results.add(result_sequence)
            if (key is not None and key[2] is not None
                    and call.checkpoint == result.checkpoint and call_index < position[result_sequence]):
                pair = (assistant_sequence, result_sequence)
                closed_carrier_pairs[key] = (
                    pair if key not in closed_carrier_pairs
                    or closed_carrier_pairs[key] == pair else None
                )

    if selected_declarations is not None:
        for call_id, assistant_sequence, result_sequence, _fork_missing_result_item_id in rows:
            if (
                assistant_sequence in position or result_sequence not in position
                or unique_assistant_sequence_by_result.get(result_sequence) != assistant_sequence
            ):
                continue
            call = carriers.get(assistant_sequence)
            result = carriers.get(result_sequence)
            if call is None or result is None or call.checkpoint != result.checkpoint:
                continue
            key = pair_identity(call, call_id)
            if key is None or key[2] is None or not _same_tool_pair(call, result, call_id):
                continue
            selected = first_declaration.get((*key[:-1], not key[-1]))
            if selected is not None and selected < position[result_sequence]:
                # 索引可能在后到的 checkpoint 结果提交时更新。仍以选集内
                # 已提交的同一调用声明和真实结果为准，不读取截点外的载体。
                pair = (ordered_sequences[selected], result_sequence)
                closed_carrier_pairs[key] = (
                    pair if key not in closed_carrier_pairs
                    or closed_carrier_pairs[key] == pair else None
                )

    for call_id, assistant_sequence, result_sequence, fork_missing_result_item_id in rows:
        call = carriers.get(assistant_sequence)
        result = carriers.get(result_sequence) if result_sequence is not None else None
        paired = call is not None and result is not None and _same_tool_pair(call, result, call_id)
        key = pair_identity(call, call_id) if call is not None and call.bound_message else None
        replacement = closed_carrier_pairs.get((*key[:-1], not key[-1])) if key is not None else None
        if assistant_sequence not in position:
            selected_pair = closed_carrier_pairs.get(key) if selected_declarations is not None else None
            if selected_pair is not None and selected_pair[1] == result_sequence and paired:
                visible_results.add(result_sequence)
                continue
            if replacement is not None and paired and call.checkpoint == result.checkpoint:
                # 两个 sink 各有真实结果；已选完整配对可替代隐藏声明的
                # 同归属 shadow，但不能从 backing 补回缺少的调用或结果。
                visible_results.add(result_sequence)
                if position[result_sequence] < position[replacement[1]]:
                    mark_unsafe(position[result_sequence] + 1, position[replacement[1]] + 1)
                continue
            unique_assistant_sequence = unique_assistant_sequence_by_result.get(
                result_sequence
            )
            if (
                paired and call is not None and result is not None
                and call.checkpoint != result.checkpoint
                and result.identity is not None and result.identity.model_call_id is not None
                and unique_assistant_sequence is not None
                and unique_assistant_sequence in position
            ):
                # 首个 terminal 可闭合两个待完成 sink；只按已选中的真实
                # carrier 配对检查，不能让隐藏镜像制造第二个未闭合工具组。
                continue
            # 可见 result 的声明被压缩或截去时，不能借 backing 补回可见 call。
            invalid_from = min(invalid_from, position[result_sequence] + 1)
            continue
        call_index = position[assistant_sequence]
        result_index = position.get(result_sequence, total)
        if fork_missing_result_item_id is not None:
            if (result_sequence is not None or key is None or key[2] is None
                    or call.identity is None or call.identity.model_call_id is None
                    or selected_declarations is not None
                    and selected_declarations[assistant_sequence][key[3]] != fork_missing_result_item_id):
                invalid_from = min(invalid_from, call_index + 1)
            continue
        if result_index < total and (not paired or result_index <= call_index):
            # 身份错配或 result 早于 call 都属于损坏的配对投影。
            invalid_from = min(invalid_from, result_index + 1)
            if call_index < result_index:
                mark_unsafe(call_index + 1, result_index + 1)
            continue
        # 两个 sink 的真实结果可以错位提交。只有同选集内身份明确且已
        # 闭合的另一载体可以结束未闭合区间，不能借截点外的结果补齐。
        if replacement is not None:
            replacement_result = position[replacement[1]]
            if replacement_result > call_index:
                result_index = min(result_index, replacement_result)
        if key is not None and result_sequence is not None:
            prior_sequence = prior_results.get((*key[:-1], not key[-1]))
            if (prior_sequence is not None and position[prior_sequence] > call_index
                    and _same_tool_pair(call, carriers[prior_sequence], call_id)):
                # 同类结果到达后配对索引会改指新载体。精确 Fork 仍可选用
                # 已在截点内提交的异类载体，不展开新指向的截点外结果。
                visible_results.add(prior_sequence)
                if result_index == total:
                    retargeted.append((assistant_sequence, call_id, prior_sequence))
                result_index = min(result_index, position[prior_sequence])
        if selected_declarations is not None and result_index == total and call is not None:
            if key is None or key[2] is None:
                # 导入的旧声明可以和原结果闭合，但没有 ModelCall 时不能冻结缺失关系。
                missing_without_model_call = True
            else:
                item_id = selected_declarations[assistant_sequence][key[3]]
                missing_results[item_id] = MissingToolResult(assistant_sequence, call_id, item_id)
        mark_unsafe(call_index + 1, result_index + 1)
    for sequence in ordered_sequences:
        carrier = carriers.get(sequence)
        if carrier is None or carrier.role != "tool" or sequence in visible_results:
            continue
        # 配对索引只指向一个终态载体。只有选集内已闭合的同次调用才能解释另一载体。
        key = pair_identity(carrier, carrier.tool_call_id) if carrier.tool_call_id is not None else None
        pair = closed_carrier_pairs.get((*key[:-1], not key[-1])) if key is not None else None
        if pair is not None and position[pair[0]] < position[sequence] and _same_tool_pair(carriers[pair[0]], carrier, key[3]):
            if position[sequence] < position[pair[1]]:
                mark_unsafe(position[sequence] + 1, position[pair[1]] + 1)
            continue
        invalid_from = min(invalid_from, position[sequence] + 1)
    unsafe: set[int] = set()
    coverage = 0
    for index in range(total + 1):
        coverage += coverage_changes[index]
        if coverage or index >= invalid_from:
            unsafe.add(index)
    # 同次选点必须能解释全部缺失，不能把局部证据当成整个前缀可冻结。
    ordered_missing = () if missing_without_model_call else tuple(
        missing_results[item_id] for calls in (selected_declarations or {}).values()
        for item_id in calls.values() if item_id in missing_results
    )
    return unsafe, invalid_from, ordered_missing, tuple(sorted(retargeted))


def _safe_anchor(
    ordered_sequences: Sequence[int],
    cutoff_index: int,
) -> ToolProtocolSafeAnchor:
    last_sequence = ordered_sequences[cutoff_index - 1] if cutoff_index else None
    return ToolProtocolSafeAnchor(
        cutoff_index=cutoff_index,
        cutoff_message_sequence=last_sequence,
    )


class ToolProtocolBoundary:
    """同一冻结选集的闭合事实；只在当前操作内复用，不跨事务保存。"""

    def __init__(
        self, connection: sqlite3.Connection, source_sequences: Sequence[int], *,
        selected_declarations: Mapping[int, Mapping[str, str]] | None = None,
    ) -> None:
        self._connection = connection
        self._ordered = list(dict.fromkeys(source_sequences))
        self._selected_declarations = selected_declarations

    @cached_property
    def _conflicts(self) -> tuple[set[int], int, tuple[MissingToolResult, ...], tuple[ToolResultBinding, ...]]:
        position = {sequence: index for index, sequence in enumerate(self._ordered)}
        return _cutoff_conflicts(self._connection, self._ordered, position, self._selected_declarations)

    def is_safe(self, cutoff_index: int) -> bool:
        """批量筛选共用一次配对读取；无效切点仍先于持久化分析报错。"""
        if type(cutoff_index) is not int:
            raise TypeError("tool protocol boundary cutoff_index 必须是 int")
        if cutoff_index < 0 or cutoff_index > len(self._ordered):
            raise ValueError(
                "tool protocol boundary cutoff_index 超出 source view 范围: "
                f"cutoff_index={cutoff_index}, view_size={len(self._ordered)}"
            )
        return cutoff_index not in self._conflicts[0]

    def validate(self, cutoff_index: int) -> tuple[ToolResultBinding, ...]:
        """创建目标 view/branch 前验证，冲突时保留旧状态和精确安全候选。"""
        if self.is_safe(cutoff_index):
            return self._conflicts[3] if cutoff_index == len(self._ordered) else ()
        unsafe, invalid_from, missing_results, result_bindings = self._conflicts
        if cutoff_index >= invalid_from:
            raise ToolProtocolBoundaryConflict(
                f"{CONFLICT_CODE}: 工具调用与结果的身份或顺序不一致: cutoff_index={cutoff_index}",
                safe_anchors=(), integrity_failure=True,
            )
        below = max(
            (index for index in range(cutoff_index) if index not in unsafe),
            default=None,
        )
        above = min(
            (index for index in range(cutoff_index + 1, len(self._ordered) + 1)
             if index not in unsafe),
            default=None,
        )
        raise ToolProtocolBoundaryConflict(
            f"{CONFLICT_CODE}: 目标前缀未包含完整且有序的 assistant tool-call group 与匹配 "
            f"terminal result: cutoff_index={cutoff_index}, "
            f"source_view_size={len(self._ordered)}",
            safe_anchors=tuple(
                _safe_anchor(self._ordered, index)
                for index in (below, above) if index is not None
            ),
            missing_results=missing_results if cutoff_index == len(self._ordered) else (),
            result_bindings=result_bindings if cutoff_index == len(self._ordered) else (),
        )


__all__ = [
    "CONFLICT_CODE",
    "ToolProtocolBoundary",
    "ToolProtocolBoundaryConflict",
    "ToolProtocolSafeAnchor",
]
