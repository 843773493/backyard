"""准备消息和 canonical group，写入动作仍由同一 checkpoint 事务完成。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from app.core.execution_admission_context import require_current_execution_admission
from app.domain.itemized.enums import PayloadKind
from app.domain.itemized.identity.item_projection import ProjectionGroup
from app.domain.itemized.records import (
    CanonicalItemRecord,
    RuntimeNoticePayload,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    canonical_message_anchor,
)
from app.services.infrastructure.rollout_context.checkpoint.message_commit.revisions import (
    resolve_message_group,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.message_groups import (
    find_message_locator,
    read_message_group,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_membership import (
    InputAppend,
    ViewCatalog,
)
from app.services.infrastructure.rollout_context.storage.primitives import MessageCodec
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)
from app.services.infrastructure.rollout_context.storage.transaction import strict_text

PreparedMessage = tuple[
    int,
    str,
    str | None,
    str,
    dict[str, object],
    str,
    tuple[CanonicalItemRecord, ...],
    str,
]


@dataclass(frozen=True, slots=True)
class MessageDelta:
    """同一活动图复用的父消息，以及已在接纳时冻结的新增工具组。"""

    prefix: int
    groups: Mapping[str, tuple[CanonicalItemRecord, ...]]
    verified_append: bool = False
    root: InputAppend | None = None


@dataclass
class MessageBatch:
    next_item_sequence: int
    last_message_sequence: int
    inherited_catalog: ViewCatalog | None = None
    prepared: list[PreparedMessage] = field(default_factory=list)
    visible_sequences: list[int] = field(default_factory=list)
    item_ids: list[str] = field(default_factory=list)
    display_only_item_ids: list[str] = field(default_factory=list)
    message_sources: dict[str, str | PreparedMessage] = field(default_factory=dict)

    def extends_turn(self, turn_id: str, stream: tuple[tuple[str, int | None], ...], *, incomplete: bool) -> bool:
        # 完整 Turn 要求图采用整个 stream 增量。已有旧缺口时，图可以只采用
        # 末尾同序的组，或完全独立地追加新消息；两者都不会补回缺口。
        if incomplete and stream:
            stream = () if self.prepared else stream[-len(self.item_ids):]
        if stream:
            return (not self.prepared and self.item_ids == [item for item, _ in stream]
                    and self.visible_sequences == [seq for _, seq in stream if seq is not None])
        return len(self.prepared) == len(self.visible_sequences) and all(
            row[2] == turn_id and row[3] in {"assistant", "tool"}
            and all(item.turn_scope == "turn_member" for item in row[6]) for row in self.prepared
        )


def inherit_message_selection(
    connection: sqlite3.Connection, *, sequences: list[int], history_view_id: str,
    next_item_sequence: int, last_message_sequence: int, owner: tuple[str, str],
) -> MessageBatch:
    """继承冻结引用，只消费 catalog 归属和组成员，不重新还原旧正文。"""
    catalog = ViewCatalog()
    batch = MessageBatch(next_item_sequence, last_message_sequence, inherited_catalog=catalog, visible_sequences=sequences)
    # stream items 可以共享模型调用的语义组；只有显式 projection_group 才声明完整消息组。
    # 限定父视图的展示集合，避免对每个成员重新展开 view 的目录和页表。
    rows = connection.execute(
        "SELECT message.message_sequence,message.message_id,message.turn_id,message.execution_id,"
        "json_extract(anchor.projection_manifest_json,'$.projection_group'),member.item_id,member.turn_id,member.execution_id,"
        "execution.session_id,execution.thread_id,anchor.item_id,member.item_sequence,member.semantic_kind,member.turn_scope,"
        "steer.status,member.item_id IN (SELECT item_id FROM context_view_items "
        "WHERE view_id=? AND visible=1 AND source_kind='display_only') "
        "FROM json_each(?) selected JOIN messages message ON message.message_sequence=selected.value "
        "LEFT JOIN item_catalog anchor ON anchor.jsonl_offset=message.jsonl_offset AND anchor.jsonl_length=message.jsonl_length "
        "LEFT JOIN item_catalog member ON member.item_id=anchor.item_id OR ("
        "json_extract(anchor.projection_manifest_json,'$.projection_group') IS NOT NULL "
        "AND anchor.message_group_id IS NOT NULL AND member.message_group_id=anchor.message_group_id) "
        "LEFT JOIN executions execution ON execution.execution_id=member.execution_id "
        "LEFT JOIN execution_steers steer ON steer.item_id=member.item_id "
        "ORDER BY selected.key,member.item_sequence",
        (history_view_id, canonical_json_text(sequences)),
    )
    remaining: dict[int, int] = {}
    message_ids: set[str] = set()
    scopes: set[tuple[str, str]] = set()
    for (sequence, message_id, turn_id, execution_id, group_json, item_id, item_turn, item_execution,
         session, thread, anchor_id, item_sequence, kind, turn_scope, steer_status, display_only) in rows:
        if item_id is None or item_turn != turn_id or item_execution != execution_id or not execution_id:
            raise RuntimeError(f"继承消息组的 catalog 归属不一致: {message_id}/{item_id}")
        scope = (strict_text(session, field="executions.session_id"), strict_text(thread, field="executions.thread_id"))
        if scope not in scopes:
            require_historical_scope(connection, *scope, current_owner=owner)
            scopes.add(scope)
        if sequence not in remaining:
            # catalog 约束组声明为对象或 null。继承只解码本次使用的组坐标。
            remaining[sequence] = 1 if group_json is None else ProjectionGroup.from_dict(json.loads(group_json)).size
            message_ids.add(strict_text(message_id, field="messages.message_id"))
            catalog.messages[sequence] = (turn_id, strict_text(anchor_id, field="item_catalog.item_id"))
        elif catalog.messages[sequence][1] != anchor_id:
            raise RuntimeError(f"message projection 对应多个 canonical item: {message_id}")
        catalog.items[item_id] = (item_sequence, kind, item_turn, turn_scope, item_execution, steer_status)
        remaining[sequence] -= 1
        batch.item_ids.append(strict_text(item_id, field="item_catalog.item_id"))
        # display_only 是否进入展示历史沿父 checkpoint 的冻结 membership，
        # 不能仅凭 Turn-less 消息把隐藏通知重新发布成展示项。
        if display_only:
            batch.display_only_item_ids.append(item_id)
    if len(remaining) != len(sequences) or any(remaining.values()):
        raise RuntimeError("继承消息 selection 缺少完整 canonical group")
    if len(message_ids) != len(remaining):
        raise ValueError("一个 checkpoint 不能重复引用同一个 canonical message_id")
    return batch


def prepare_messages(
    *,
    connection: sqlite3.Connection,
    jsonl: Path,
    codec: MessageCodec,
    read_item: Callable[..., CanonicalItemRecord],
    thread_id: str,
    messages: Sequence[object],
    last_message_sequence: int,
    next_item_sequence: int,
    read_locator_sequences: Callable[[], Sequence[int]] | None = None,
    allow_revisions: bool = False,
    delta: MessageDelta | None = None,
    inherit_prefix: int = 0,
    parent_history: str | None = None,
    owner: tuple[str, str] | None = None,
) -> MessageBatch:
    batch = MessageBatch(next_item_sequence, last_message_sequence)
    locator_sequences: Sequence[int] | None = None
    start = inherit_prefix
    if not start and delta and delta.prefix and owner and parent_history and read_locator_sequences:
        locator_sequences = read_locator_sequences()
        read_locator_sequences = None
        # 冷启动可能读入视图外的新消息。只对同一写入窗口已接纳、无替换的追加复用父组。
        if delta.verified_append and len(locator_sequences) == delta.prefix:
            start = delta.prefix
        elif not delta.verified_append:
            # 新执行可能补入已接收的根，或仅替换最后一条消息。核对冻结父视图的
            # 精确 anchor 后继承公共前缀，同 ID 的另一版本不能借用旧引用。
            candidates = locator_sequences[:delta.prefix]
            rows = connection.execute(
                "SELECT selected.key, message.message_id, item.item_id FROM json_each(?) selected "
                "CROSS JOIN messages message ON message.message_sequence=selected.value "
                "CROSS JOIN item_catalog item USING(jsonl_offset,jsonl_length) ORDER BY selected.key",
                (canonical_json_text(candidates),),
            )
            for index, message_id, item_id in rows:
                if (index != start or message_id != codec.message_id(messages[index], index)
                        or canonical_message_anchor(messages[index]) != item_id):
                    break
                start += 1
        if start:
            batch = inherit_message_selection(
                connection, sequences=list(locator_sequences[:start]), history_view_id=parent_history,
                next_item_sequence=next_item_sequence, last_message_sequence=last_message_sequence, owner=owner,
            )
    offset = start if delta and delta.verified_append else 0
    canonical_message_ids = [codec.message_id(messages[i], i) for i in range(offset, len(messages))]
    if len(set(canonical_message_ids)) != len(canonical_message_ids):
        raise ValueError("一个 checkpoint 不能重复引用同一个 canonical message_id")
    resolve_model_call = codec.tool_message_model_call_resolver(messages)
    with jsonl.open("rb") as stream:
        for index in range(start, len(messages)):
            canonical_message_id, message = canonical_message_ids[index - offset], messages[index]
            explicit_anchor = canonical_message_anchor(message)
            # 有精确 anchor 时直接定位；否则找到第二个版本即足以判定需要 view 消歧。
            multiple_versions = explicit_anchor is None and connection.execute(
                "SELECT 1 FROM messages WHERE message_id=? LIMIT 1 OFFSET 1", (canonical_message_id,),
            ).fetchone() is not None
            # 只有裸 logical ID 的多版本定位才消费父 view；同批消歧共用这次读取。
            if multiple_versions and read_locator_sequences is not None:
                locator_sequences = read_locator_sequences()
                read_locator_sequences = None
            message_locator = find_message_locator(
                connection, canonical_message_id, item_id=explicit_anchor,
                sequences=locator_sequences if multiple_versions else None,
            )
            message_item_group = (
                read_message_group(
                    connection,
                    stream,
                    offset=message_locator[3],
                    length=message_locator[4],
                    read_item=read_item,
                )
                if message_locator is not None
                else ()
            )
            message_role = codec.message_role(message)
            if message_locator is not None:
                stored_turn_ids = {item.turn_id for item in message_item_group}
                if len(stored_turn_ids) != 1:
                    raise RuntimeError(
                        f"canonical message group Turn identity 不一致: {canonical_message_id}"
                    )
                stored_turn_id = next(iter(stored_turn_ids))
                stored_execution_id = message_locator[2]
                if not isinstance(stored_execution_id, str) or not stored_execution_id:
                    raise RuntimeError(
                        f"canonical item 缺少 execution attribution: {message_item_group[-1].item_id}"
                    )
                # 末尾 anchor 的归属已由 locator 核对；这里只查询其余成员，不重复读取 anchor。
                stored_execution_ids = {stored_execution_id}
                for item in message_item_group[:-1]:
                    canonical_item_id = item.item_id
                    execution_row = connection.execute(
                        "SELECT execution_id FROM item_catalog WHERE item_id = ?",
                        (canonical_item_id,),
                    ).fetchone()
                    if (
                        execution_row is None
                        or not isinstance(execution_row[0], str)
                        or not execution_row[0]
                    ):
                        raise RuntimeError(
                            f"canonical item 缺少 execution attribution: {canonical_item_id}"
                        )
                    stored_execution_ids.add(execution_row[0])
                if len(stored_execution_ids) != 1:
                    raise RuntimeError(
                        f"canonical message group execution identity 不一致: {canonical_message_id}"
                    )
                if message_locator[1] != stored_turn_id:
                    raise RuntimeError(
                        "canonical item 与 message-root catalog attribution 不一致: "
                        f"{canonical_message_id}"
                    )
                turn_id = stored_turn_id
                execution_id = stored_execution_id
            else:
                admission = require_current_execution_admission(
                    langgraph_thread_id=thread_id
                )
                execution_id = admission.execution_id
                if admission.execution_origin == "turn":
                    if admission.turn_id is None:
                        raise RuntimeError(
                            "Turn execution admission 缺少 accepted turn_id"
                        )
                    if message_role == "user" and codec.is_internal(message):
                        raise RuntimeError(
                            "Turn execution admission 不得写入无 canonical 根的 internal HumanMessage"
                        )
                    turn_id = admission.turn_id
                elif admission.execution_origin == "internal":
                    if admission.turn_id is not None:
                        raise RuntimeError(
                            "internal execution admission 不得绑定 turn_id"
                        )
                    turn_id = None
                else:
                    raise RuntimeError(
                        "未知 execution admission origin: "
                        f"{admission.execution_origin!r}"
                    )
            model_call_id = (
                resolve_model_call(index)
                if message_role == "tool"
                else codec.model_call_id(message)
                if message_role == "assistant"
                else None
            )
            frozen = delta.groups.get(canonical_message_id) if delta is not None else None
            if frozen and not message_item_group:
                if any(item.turn_id != turn_id or item.projection_identity.model_call_id != model_call_id
                       for item in frozen):
                    raise RuntimeError(f"活动图冻结组归属不一致: {canonical_message_id}")
                # 其他真实输入可独立受理，物理序号只由持锁的 writer 分配。
                group = tuple(replace(item, item_sequence=batch.next_item_sequence + ordinal)
                              for ordinal, item in enumerate(frozen))
                projected, created = codec.project_message(group), True
            else:
                group, projected, created = resolve_message_group(
                    connection, codec=codec, message=message,
                    explicit_anchor=explicit_anchor, stored_group=message_item_group,
                    message_id=canonical_message_id, turn_id=turn_id, execution_id=execution_id,
                    model_call_id=model_call_id, next_item_sequence=batch.next_item_sequence,
                    timestamp=datetime.now(UTC).isoformat(), allow_revisions=allow_revisions,
                )
            batch.item_ids.extend(item.item_id for item in group)
            for item in group:
                if item.turn_id is not None:
                    continue
                if item.semantic_kind == "runtime_notice":
                    if (
                        item.payload_kind != PayloadKind.STRUCTURED_CONTENT
                        or not isinstance(item.payload, Mapping)
                        or not set(item.payload) & {"prompt", "display_part"}
                    ):
                        continue
                    if RuntimeNoticePayload.from_dict(item.payload).display_part is None:
                        continue
                if item.turn_scope is None or item.semantic_kind == "runtime_notice":
                    batch.display_only_item_ids.append(item.item_id)
            if created:
                batch.last_message_sequence += 1
                batch.next_item_sequence += len(group)
                sequence = batch.last_message_sequence
            else:
                sequence = message_locator[0]
            batch.visible_sequences.append(sequence)
            # 只借用本事务已校验的增量尾部。全量重建仍仅保存历史坐标，避免持有整段旧正文。
            if not created and not (delta and delta.verified_append and index >= delta.prefix and projected is not None):
                batch.message_sources[canonical_message_id] = group[-1].item_id
                continue
            assert projected is not None
            source = (
                sequence, canonical_message_id, turn_id, message_role, projected,
                "internal" if codec.is_internal(message) else "visible", group, execution_id,
            )
            batch.message_sources[canonical_message_id] = source
            if created:
                batch.prepared.append(source)
    return batch
