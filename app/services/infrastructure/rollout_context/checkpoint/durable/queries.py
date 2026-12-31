"""v2 checkpoint/context query owner。

本模块只提供已提交 SQLite view/catalog 的查询，不扫描 v1、不生成 LangChain
message，也不拥有 checkpoint 写入事实。
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from langgraph.checkpoint.base import (
    Checkpoint,
    CheckpointMetadata,
    DeltaChannelHistory,
)
from langgraph.checkpoint.serde.types import _DeltaSnapshot
from langgraph.pregel._checkpoint import empty_checkpoint

from app.core.execution_admission_context import current_execution_admission
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.domain.itemized.enums import ControlOutcome
from app.domain.itemized.identity.item_projection import ItemProjectionManifest
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    ToolProtocolBoundary,
    ToolProtocolBoundaryConflict,
    history_tool_receipts,
    read_selected_tool_carriers,
)
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    has_execution_preparation,
    read_terminal_result,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    page_in_set_sql,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    dispatched_reminder_anchors,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_membership import (
    InputAppend,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_lineage import (
    CHECKPOINT_INDEX_COLUMNS,
    delta_history_path,
    require_checkpoint_messages_view,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_state_values import (
    read_state_value,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_non_negative_int,
    strict_optional_text,
    strict_text,
)
from app.services.mapping.itemized.carrier_dedup import select_item_carriers

if TYPE_CHECKING:
    from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
    from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
        ChannelRead,
        CommittedPrefix,
    )
    from app.services.infrastructure.rollout_context.storage.catalog.view_sequences import (
        ProviderPreflightPrefix,
    )
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutCheckpointIndex,
        RolloutReadSnapshot,
    )
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


def order_ambient_notices(items: tuple[CanonicalItemRecord, ...]) -> tuple[CanonicalItemRecord, ...]:
    """发布可与工具结果落盘交错，模型只能在同批结果结束后采用提醒。"""
    if not any(item.semantic_kind == "runtime_notice" and item.turn_scope == "ambient" for item in items):
        return items
    batch_ends = {
        item.projection_identity.model_call_id: index
        for index, item in enumerate(items)
        if item.semantic_kind == "tool_result" and item.projection_identity is not None
        and item.projection_identity.model_call_id is not None
    }
    if not batch_ends:
        return items
    ordered: list[CanonicalItemRecord] = []
    deferred: dict[int, list[CanonicalItemRecord]] = defaultdict(list)
    batch_end = -1
    for index, item in enumerate(items):
        if item.semantic_kind in {"assistant_output", "reasoning", "tool_call"} and item.projection_identity is not None:
            batch_end = max(batch_end, batch_ends.get(item.projection_identity.model_call_id, -1))
        if index < batch_end and item.semantic_kind == "runtime_notice" and item.turn_scope == "ambient":
            deferred[batch_end].append(item)
            continue
        ordered.append(item)
        ordered.extend(deferred.pop(index, ()))
    return tuple(ordered)


class RolloutCheckpointQueriesMixin:
    """checkpoint header、active view 和已提交 context query owner。"""

    if TYPE_CHECKING:
        _storage: RolloutStorage

        @staticmethod
        def _pending_context_epoch_row(connection: sqlite3.Connection, checkpoint_ns: str) -> tuple[object, ...] | None: ...

    def list_checkpoint_owners(self, *, session_id: str | None = None) -> tuple[MutationIntentOwner, ...]:
        """从 catalog 枚举 main/child；精确 Session 读取也覆盖删除排空期。"""
        resolver = self._storage._path_resolver
        session_ids = ([session_id] if session_id is not None else
                       [node.node_id for node in resolver.list_nodes(kind="session")])
        return tuple(owner for sid in session_ids for owner in self.session_thread_scope(sid)[1])

    def session_thread_scope(self, session_id: str) -> tuple[int, tuple[MutationIntentOwner, ...]]:
        resolver = self._storage._path_resolver
        main_thread_id = resolver.main_thread_id(session_id)
        control = SessionControlStore(resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME, read_only=True)
        try:
            base, thread_ids = control.queue_catalog_scope(main_thread_id)
        finally:
            control.close()
        return base, tuple(MutationIntentOwner(session_id, thread_id) for thread_id in thread_ids)

    def maintenance_thread_range(self, session_id: str, *, after: str, limit: int) -> tuple[tuple[str, bool], ...]:
        path = self._storage._path_resolver.resolve_session_control_path(session_id)
        control = SessionControlStore(path, read_only=True)
        try:
            return control.maintenance_thread_range(after=after, limit=limit)
        finally:
            control.close()

    @staticmethod
    def _preceding_terminal_tool_sequences(
        connection: sqlite3.Connection, *, session_id: str, thread_id: str,
        checkpoint_ns: str,
    ) -> list[int]:
        """新执行恢复前序终态工具组；同 Turn 的显式 resume 仍使用冻结 channel。"""
        admission = current_execution_admission(langgraph_thread_id=thread_id)
        if admission is None:
            return []
        outcomes = tuple(outcome.value for outcome in ControlOutcome)
        placeholders = ",".join("?" for _ in outcomes)
        # 一个视图同时约束工具声明和结果。先展开一次冻结成员，避免对每个结果
        # 再展开同一视图的范围、例外及分页索引。
        rows = connection.execute(
            "WITH selected AS MATERIALIZED ("
            "SELECT member.item_id,member.context_ordinal FROM checkpoint_namespace_state namespace "
            "JOIN branches branch ON branch.branch_id=namespace.active_branch_id "
            "JOIN context_view_items member ON member.view_id=branch.head_view_id "
            "WHERE namespace.checkpoint_ns=? AND member.visible=1 AND member.context_selected=1) "
            "SELECT call.assistant_message_sequence, message.message_sequence, "
            "execution.session_id, execution.thread_id, emitting_execution.session_id, emitting_execution.thread_id "
            "FROM tool_calls AS call "
            "JOIN messages AS message ON call.result_message_sequence=message.message_sequence "
            "JOIN item_catalog AS item ON message.jsonl_offset=item.jsonl_offset AND message.jsonl_length=item.jsonl_length "
            "JOIN selected AS member ON item.item_id=member.item_id "
            "JOIN executions AS execution ON execution.execution_id=item.execution_id "
            "JOIN messages AS emitting ON emitting.message_sequence=call.assistant_message_sequence "
            "JOIN item_catalog AS emitting_item ON emitting_item.jsonl_offset=emitting.jsonl_offset AND emitting_item.jsonl_length=emitting.jsonl_length "
            "LEFT JOIN executions AS emitting_execution ON emitting_execution.execution_id=emitting_item.execution_id "
            "JOIN selected AS emitting_member ON emitting_member.item_id=emitting_item.item_id "
            "WHERE item.semantic_kind='tool_result' AND item.status='completed' "
            f"AND execution.outcome IN ({placeholders}) AND execution.execution_id<>? "
            "AND (? IS NULL OR item.turn_id IS NOT ?) "
            "ORDER BY member.context_ordinal, call.assistant_message_sequence",
            (checkpoint_ns, *outcomes, admission.execution_id,
             admission.turn_id, admission.turn_id),
        ).fetchall()
        sequences: list[int] = []
        scopes = set()
        for row in rows:
            if row[2:4] != row[4:6]:
                raise RuntimeError("source-mismatch: 前序工具组与原执行 owner 不一致")
            if row[2:4] not in scopes:
                require_historical_scope(connection, row[2], row[3], current_owner=(session_id, thread_id))
                scopes.add(row[2:4])
            sequences.extend(
                strict_non_negative_int(sequence, field="preceding terminal tool message_sequence")
                for sequence in row[:2]
            )
        return list(dict.fromkeys(sequences))

    def latest_checkpoint(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str | None,
        *,
        snapshot: RolloutReadSnapshot | None = None,
        writer_connection: sqlite3.Connection | None = None,
    ) -> RolloutCheckpointIndex | None:
        session_id = strict_text(session_id, field="latest_checkpoint.session_id")
        thread_id = strict_text(thread_id, field="latest_checkpoint.thread_id")
        strict_text(
            checkpoint_ns, field="latest_checkpoint.checkpoint_ns", allow_empty=True
        )
        checkpoint_id = strict_optional_text(
            checkpoint_id, field="latest_checkpoint.checkpoint_id"
        )
        if snapshot is not None and (
            snapshot.session_id != session_id
            or snapshot.thread_id != thread_id
            or snapshot.checkpoint_ns != checkpoint_ns
        ):
            raise ValueError("latest_checkpoint snapshot 与目标 rollout 不一致")

        try:
            with self._storage.read_connection(
                session_id, thread_id, checkpoint_ns, snapshot=snapshot, connection=writer_connection,
            ) as connection:
                if writer_connection is not None:
                    # 借用写事务时仍核对原读快照要求的 manifest。
                    self._storage._manifest_from_connection(connection, checkpoint_ns)
                row = self._checkpoint_row(
                    connection, checkpoint_ns, checkpoint_id,
                )
                return self._storage._checkpoint_index(row) if row else None
        except RolloutNotMaterializedError:
            return None

    def require_history_view(
        self, snapshot: RolloutReadSnapshot, history_view_id: object,
    ) -> str:
        if not isinstance(history_view_id, str) or not history_view_id:
            raise ValueError("history-projection-unavailable: history_view_id 必须是非空 selector")
        connection = snapshot.connection
        history = connection.execute(
            "SELECT v.view_kind, e.control_kind, e.view_id, e.branch_id, v.branch_id, c.checkpoint_ns "
            "FROM context_views AS v JOIN control_events AS e ON e.control_sequence=v.control_sequence "
            "JOIN checkpoints AS c ON c.checkpoint_id=e.checkpoint_id WHERE v.view_id=?",
            (history_view_id,),
        ).fetchone()
        if history is None or history[:3] != ("history_replay", "history_replay", history_view_id) or (
            history[3] != history[4] or history[5] != snapshot.checkpoint_ns
        ):
            raise ValueError("history-projection-unavailable: selector 不属于同一 owner/namespace 的历史 view")
        return history_view_id

    def delta_channel_history(
        self, snapshot: RolloutReadSnapshot, checkpoint_id: str | None,
        *, channels: Sequence[str],
    ) -> dict[str, DeltaChannelHistory]:
        """messages 直接使用冻结选集，其它 Delta 通道沿真实父链恢复。"""
        remaining = {strict_text(channel, field="delta_history.channel") for channel in channels}
        result: dict[str, DeltaChannelHistory] = {channel: {"writes": []} for channel in channels}
        if not remaining:
            return result
        index = self.latest_checkpoint(
            snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns,
            checkpoint_id, snapshot=snapshot,
        )
        if index is None:
            return result
        # 目标自己的 pending writes 由 Pregel 单独恢复。
        local_channels = frozenset(remaining & {"messages"})
        values = self.checkpoint_values(
            snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns,
            index, snapshot=snapshot, requested_channels=local_channels, message_protocol=True,
        )
        if "messages" in values:
            result["messages"]["seed"] = values["messages"]
            remaining.discard("messages")
        connection = snapshot.connection
        for cursor in delta_history_path(
            connection, index.checkpoint_id, checkpoint_ns=snapshot.checkpoint_ns,
            channels=tuple(remaining),
        ):
            index = self.latest_checkpoint(
                snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns,
                cursor, snapshot=snapshot,
            )
            if index is None:
                raise RuntimeError(f"checkpoint parent lineage 缺少已引用的祖先: {cursor}")
            requested = frozenset(remaining)
            writes = self.pending_writes(
                snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns,
                index.checkpoint_id, snapshot=snapshot, requested_channels=requested,
            )
            for write in reversed(writes):
                result[write[1]]["writes"].append(write)
            values = self.checkpoint_values(
                snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns,
                index, snapshot=snapshot, requested_channels=requested, message_protocol=True,
            )
            for channel, seed in values.items():
                result[channel]["seed"] = seed
                remaining.remove(channel)
        for history in result.values():
            history["writes"].reverse()
        return result

    def active_view_id(
        self,
        snapshot: RolloutReadSnapshot,
    ) -> str | None:
        connection = snapshot.connection
        row = connection.execute(
            "SELECT head_view_id FROM branches WHERE branch_id = ?",
            (snapshot.manifest.active_branch_id,),
        ).fetchone()
        return (
            strict_optional_text(row[0], field="branches.head_view_id")
            if row is not None
            else None
        )

    @staticmethod
    def require_terminal_history_gaps(
        connection: sqlite3.Connection, item_ids: Sequence[str], turn_id: str,
    ) -> set[tuple[str, str]]:
        """只允许新 Turn 隔离已终结的前序普通历史，不能用缺口越过本轮或仍待结算的依赖。"""
        rows = connection.execute(
            "SELECT item.turn_id,item.semantic_kind,execution.outcome,execution.execution_id,"
            "json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
            "FROM json_each(?) missing JOIN item_catalog item ON item.item_id=missing.value "
            "JOIN executions execution ON execution.execution_id=item.execution_id AND execution.turn_id=item.turn_id",
            (json.dumps(tuple(item_ids)),),
        ).fetchall()
        if len(rows) != len(item_ids):
            raise RuntimeError("history-unavailable: 缺口不属于可隔离的已结束历史")
        for previous, kind, outcome, execution_id, _ in rows:
            if (previous == turn_id or outcome not in ControlOutcome or kind not in {
                "reasoning", "assistant_output", "user_input", "tool_call", "tool_result",
            } or (terminal := read_terminal_result(connection, execution_id=execution_id, turn_id=previous)) is None
                    or terminal.outcome != outcome):
                raise RuntimeError("history-unavailable: 缺口不属于可隔离的已结束历史")
        return {(previous, model) for previous, _, _, _, model in rows if model}

    @staticmethod
    def _unpaired_history_results(
        connection: sqlite3.Connection, damaged: set[str], items: Sequence[CanonicalItemRecord],
    ) -> set[str]:
        """声明正文不可读时只排除其孤立结果；同名 ID 的其他模型调用仍保留。"""
        lost = set()
        for execution, raw_id, manifest in connection.execute(
            "SELECT execution_id,tool_call_id,projection_manifest_json FROM item_catalog "
            "WHERE item_id IN (SELECT value FROM json_each(?)) AND semantic_kind='tool_call'",
            (json.dumps(tuple(damaged)),),
        ):
            identity = ItemProjectionManifest.from_dict(json.loads(manifest)).projection_identity
            if identity is None or not identity.model_call_id or not raw_id:
                raise RuntimeError("history-unavailable: 损坏的工具声明缺少归属")
            lost.add((execution, identity.model_call_id, provider_tool_call_id(identity, raw_id)))
        if not lost:
            return set()

        members = {item.item_id: item for item in items if item.semantic_kind in {"tool_call", "tool_result"}}
        results = {}
        for item_id, execution in connection.execute(
            "SELECT item_id,execution_id FROM item_catalog WHERE item_id IN (SELECT value FROM json_each(?))",
            (json.dumps(tuple(members)),),
        ):
            item = members[item_id]
            identity = item.projection_identity
            if identity is None or not item.tool_call_id:
                continue
            key = (execution, identity.model_call_id, provider_tool_call_id(identity, item.tool_call_id))
            if item.semantic_kind == "tool_call":
                lost.discard(key)
            else:
                results[item_id] = key
        return {item_id for item_id, key in results.items() if key in lost}

    def committed_context_items(
        self,
        snapshot: RolloutReadSnapshot,
        *,
        predecessor: ContextAssemblySnapshot | None,
        include_pending_notices: bool = True,
        selected_tail: tuple[str, ...] | None = None,
        restored: dict[str, CanonicalItemRecord] | None = None,
        shared_owners: dict[str, tuple[str, str]] | None = None,
        history_gaps: set[str] | None = None,
    ) -> tuple[CanonicalItemRecord, ...]:
        """canonical 历史加当前准入来源；已 applied 前缀只精确继承。"""
        view_id = self.active_view_id(snapshot)
        if view_id is None:
            # v2 初始化会先建立 active view，acceptance/stream sink 只会补充
            # 该 view 的 membership。没有 active view 就无法知道当前 branch 的
            # selection；回退到 item_catalog 的物理顺序会把其它 branch/ambient
            # item 冒充当前上下文，属于第二套事实源，必须 fail-closed。
            raise RuntimeError(
                "rollout active view 缺失，拒绝从 item_catalog 物理顺序推导 context"
            )
        if selected_tail is not None:
            assert predecessor is not None
            selected_ids = (*(entry.ref.ref_id for entry in predecessor.selection
                              if entry.included and entry.ref.ref_type == "canonical_item"), *selected_tail)
            inherited = {}
        else:
            selected_ids, _ = self.execution_context_selection(
                snapshot.connection, session_id=snapshot.session_id, thread_id=snapshot.thread_id,
                checkpoint_ns=snapshot.checkpoint_ns, view_id=view_id,
                predecessor=predecessor,
                include_pending_notices=include_pending_notices,
            )
            inherited = self._storage.read_shared_fork_items(snapshot.session_id, snapshot.thread_id)
        if selected_tail is None:
            restored = None
        requested = selected_ids if not restored else tuple(key for key in selected_ids if key not in restored)
        admission = current_execution_admission(langgraph_thread_id=snapshot.thread_id)
        if history_gaps is not None and admission is not None and admission.turn_id is not None:
            available = self._storage.read_available_items(
                snapshot.session_id, snapshot.thread_id, checkpoint_ns=snapshot.checkpoint_ns,
                item_ids=requested, snapshot=snapshot,
            )
            # 本地目录无记录的引用仍须由冻结 Fork owner 解析，不能当作损坏正文跳过。
            damaged = {gap.item_id for gap in available.gaps if gap.reason != "missing_catalog"}
            if damaged:
                if selected_tail is not None:
                    # 上一次封存只选择一份载体。重新按当前授权选集查找同一次调用的其他真实结果。
                    return self.committed_context_items(
                        snapshot, predecessor=predecessor, include_pending_notices=include_pending_notices,
                        shared_owners=shared_owners, history_gaps=history_gaps,
                    )
                self.require_terminal_history_gaps(snapshot.connection, tuple(damaged), admission.turn_id)
                history_gaps.update(damaged)
                orphaned = self._unpaired_history_results(snapshot.connection, damaged, available.items)
                selected_ids = tuple(key for key in selected_ids if key not in damaged and key not in orphaned)
            local = available.items
        else:
            local = self._storage.read_items(
                snapshot.session_id, snapshot.thread_id, checkpoint_ns=snapshot.checkpoint_ns,
                item_ids=requested, snapshot=snapshot, require_all=False,
            )
        by_id = dict(restored or {})
        by_id.update((item.item_id, item) for item in local)
        missing_ids = tuple(item_id for item_id in selected_ids if item_id not in by_id and item_id not in inherited)
        if missing_ids:
            inherited.update(self._storage.read_shared_fork_items(snapshot.session_id, snapshot.thread_id, missing_ids))
        if shared_owners is not None:
            shared_owners.update((item_id, owner) for item_id, (_, owner) in inherited.items())
        by_id.update((item_id, item) for item_id, (item, _) in inherited.items())
        selected = tuple(by_id[item_id] for item_id in selected_ids)
        if selected_tail is None:
            selected = self._context.compactions.merge_shared_context(
                snapshot.connection, tuple(item for item, _owner in inherited.values()), selected,
            )
        return order_ambient_notices(select_item_carriers(selected))

    def execution_context_selection(
        self, connection: sqlite3.Connection, *, session_id: str, thread_id: str,
        checkpoint_ns: str, view_id: str, include_pending_notices: bool = True,
        predecessor: ContextAssemblySnapshot | None,
        sealed_prefix: ProviderPreflightPrefix | None = None,
    ) -> tuple[tuple[str, ...], frozenset[str]]:
        """Provider 与 LangGraph 共用一次计算的有序选集及准入排除集。"""
        admission = current_execution_admission(langgraph_thread_id=thread_id)
        tail_notices = None
        if sealed_prefix is None:
            selected = connection.execute(
                "SELECT item_id, context_ordinal FROM context_view_items WHERE view_id=? "
                "AND visible=1 AND context_selected=1 AND source_kind='canonical' "
                "ORDER BY context_ordinal", (view_id,),
            ).fetchall()
        else:
            candidates = self._storage.provider_preflight_members(
                connection, assembly_id=sealed_prefix.assembly_id, thread_id=thread_id,
                view_id=view_id, tail=sealed_prefix.tail,
            )
            selected = [(item_id, ordinal) for item_id, ordinal, kind in candidates if kind == "canonical"]
            if admission is not None and sealed_prefix.execution_id == admission.execution_id:
                tail_notices = json.dumps([item_id for item_id, _, kind in candidates if kind == "display_only"])
        if any(type(ordinal) is not int or ordinal < 0 for _item_id, ordinal in selected):
            raise RuntimeError("active context selection 缺少合法顺序")
        if admission is None:
            return tuple(item_id for item_id, _ordinal in selected), frozenset()
        if (admission.session_id, admission.thread_id) != (session_id, thread_id):
            raise ValueError("execution context fence 与当前 owner 不一致")
        cursor, excluded = self._context.executions.execution_context_fence(
            admission, connection=connection, checkpoint_ns=checkpoint_ns,
        )
        item_ids = {item_id: ordinal for item_id, ordinal in selected if item_id not in excluded}
        if not include_pending_notices:
            return tuple(item_ids), excluded
        inherited = ()
        same_owner = predecessor is not None and (predecessor.session_id, predecessor.thread_id) == (session_id, thread_id)
        rebuild = self._pending_context_epoch_row(connection, checkpoint_ns) if sealed_prefix is None else None
        restore_reminders = rebuild is not None or predecessor is not None and not same_owner
        if same_owner and rebuild is None:
            inherited = tuple(
                entry.ref.ref_id for entry in predecessor.selection
                if entry.included and entry.ref.ref_type == "canonical_item" and entry.ref.ref_id not in excluded
            )
        inherited_assembly_id = predecessor.assembly_id if same_owner and rebuild is None else None
        if sealed_prefix is not None:
            inherited_assembly_id = sealed_prefix.assembly_id
        inherited_ids = set(inherited)
        root = connection.execute(
            "SELECT root_input_item_id FROM turn_records WHERE turn_id=?", (admission.turn_id,),
        ).fetchone()
        root_id = None if root is None else root[0]
        root_ordinal = item_ids.get(root_id)
        # 范围读取已核验旧请求继承其所属 Turn 根。下一 Turn 根仍沿原规则选提醒。
        needs_reminders = (root_id not in inherited_ids if sealed_prefix is None
                           else sealed_prefix.turn_id != admission.turn_id)
        # B 的根在首次领取才进入 view。只有实际前序执行在收敛时已提交的
        # 提醒，可以越过 B 可能更早的 acceptance cursor。
        earlier = connection.execute(
            "SELECT queue.execution_id, execution.turn_id FROM execution_queue target "
            "CROSS JOIN execution_queue queue INDEXED BY execution_queue_dispatch_order "
            "ON queue.checkpoint_ns=target.checkpoint_ns AND queue.dispatch_order<target.dispatch_order "
            "JOIN executions execution ON execution.execution_id=queue.execution_id "
            "WHERE target.checkpoint_ns=? AND target.execution_id=? "
            "ORDER BY queue.dispatch_order DESC LIMIT 1", (checkpoint_ns, admission.execution_id),
        ).fetchone() if needs_reminders else None
        prior_execution_id = None if earlier is None else earlier[0]
        terminal = None if earlier is None else read_terminal_result(
            connection, execution_id=prior_execution_id, turn_id=earlier[1],
        )
        pending = connection.execute(
            "WITH possible AS ("
            "SELECT item_id FROM item_catalog INDEXED BY item_catalog_turnless_execution_index "
            "WHERE ? IS NULL AND turn_id IS NULL AND execution_id=? "
            "UNION SELECT item_id FROM item_catalog WHERE ? AND semantic_kind='runtime_notice' "
            "AND turn_scope='pending_next_turn' UNION SELECT value FROM json_each(?)), candidates AS MATERIALIZED ("
            "SELECT possible.item_id FROM possible WHERE NOT EXISTS ("
            "SELECT 1 FROM context_assembly_selection_descriptions description "
            "INDEXED BY context_assembly_selection_descriptions_ref "
            "CROSS JOIN context_assemblies assembly ON assembly.assembly_id=? "
            "CROSS JOIN context_assembly_selection_uses prior INDEXED BY context_assembly_selection_uses_description "
            "ON prior.description_id=description.description_id AND prior.seal_sequence=assembly.seal_sequence "
            "WHERE description.ref_type='canonical_item' AND description.ref_id=possible.item_id AND prior.included=1)) "
            "SELECT * FROM (SELECT item.item_id, member.context_ordinal, item.execution_id, "
            "item.semantic_kind='runtime_notice' AND item.turn_scope='pending_next_turn' AS reminder, "
            "(item.execution_id=? AND (item.turn_scope IS NOT 'pending_next_turn' "
            "OR execution.execution_origin='internal') OR ? "
            "AND member.context_ordinal<COALESCE(?, member.context_ordinal+1) "
            "AND execution.session_id=? AND execution.thread_id=? "
            # 已封存的选择由原前缀保留。待采用的丢失提醒必须仍匹配原终态，显式继续使用专属说明。
            "AND CASE WHEN item.item_id='item-checkpoint:execution_lost:'||execution.execution_id "
            "THEN execution.outcome='execution_lost' AND NOT EXISTS ("
            "SELECT 1 FROM (SELECT resumed.execution_id,notice.item_id FROM item_catalog notice "
            "JOIN executions resumed ON resumed.execution_id=notice.execution_id "
            "WHERE notice.item_id='item-resume-'||execution.execution_id AND resumed.turn_id=execution.turn_id "
            "AND resumed.resumed_from_execution_id=execution.execution_id "
            "AND json_extract(notice.producer_ref_json,'$.producer_id')='execution_resume:'||execution.execution_id "
            "UNION ALL SELECT wake.execution_id,wake.source_item_id FROM runtime_execution_wakeups wake "
            "WHERE execution.turn_id IS NULL AND wake.source_id='execution_resume:'||execution.execution_id) resume "
            "WHERE resume.execution_id=? OR EXISTS (SELECT 1 FROM context_assembly_explicit_selections selected "
            "JOIN model_calls call ON call.assembly_id=selected.assembly_id AND call.execution_id=resume.execution_id "
            "WHERE selected.ref_type='canonical_item' AND selected.ref_id=resume.item_id AND selected.included=1 "
            "AND call.dispatch_state IN ('dispatched','completed','failed'))) "
            "ELSE execution.execution_origin='turn' END "
            "AND item.semantic_kind='runtime_notice' AND item.turn_scope='pending_next_turn' "
            "AND (item.commit_id<=? OR item.execution_id=? AND item.commit_id<=?)) AS eligible "
            "FROM candidates candidate CROSS JOIN item_catalog item ON item.item_id=candidate.item_id "
            "CROSS JOIN executions execution ON execution.execution_id=item.execution_id "
            "CROSS JOIN context_membership_items member ON member.item_sequence=item.item_sequence "
            "CROSS JOIN context_block_page_entries entry INDEXED BY block_page_entry_source ON entry.block_id=member.block_id "
            "CROSS JOIN context_views view ON view.view_id=? "
            "WHERE member.visible=1 AND member.context_selected=1 "
            f"AND {page_in_set_sql('entry', 'view.block_set_sequence')} "
            "AND member.source_kind='display_only') WHERE eligible OR ? AND reminder ORDER BY context_ordinal",
            (tail_notices, admission.execution_id, restore_reminders or needs_reminders, tail_notices, inherited_assembly_id,
             admission.execution_id, needs_reminders, root_ordinal, session_id, thread_id,
             admission.execution_id, cursor.commit_id, prior_execution_id, None if terminal is None else terminal.commit_id,
             view_id, restore_reminders),
        ).fetchall()
        restored = dispatched_reminder_anchors(
            connection, view_id, (item_id for item_id, _, _, reminder, _ in pending if reminder),
        ) if restore_reminders else {}
        order = {item_id: (ordinal, 0, ordinal) for item_id, ordinal in item_ids.items()}
        for item_id, ordinal, execution_id, _reminder, eligible in pending:
            if item_id in excluded:
                continue
            if item_id in restored:
                prior_root, notice_ordinal = restored[item_id]
                if prior_root in item_ids:
                    order[item_id] = (item_ids[prior_root], -1, notice_ordinal)
                else:
                    order[item_id] = (ordinal, 0, ordinal)
            elif not eligible:
                continue
            elif execution_id != admission.execution_id and root_ordinal is not None:
                order[item_id] = (root_ordinal, -1, ordinal)
            else:
                order[item_id] = (ordinal, 0, ordinal)
        return (*inherited, *sorted(order.keys() - inherited_ids, key=order.__getitem__)), excluded

    def selected_context_message_sequences(
        self,
        snapshot: RolloutReadSnapshot,
        *,
        items: tuple[CanonicalItemRecord, ...],
    ) -> list[int]:
        """执行状态、闭合校验与计划选择共用同一 typed carrier selection。"""
        return self._ordered_item_message_sequences(snapshot.connection, tuple(item.item_id for item in items))

    def validate_selected_tool_boundary(
        self, snapshot: RolloutReadSnapshot, *, item_ids: Sequence[str],
        history_gaps: set[str] | None = None,
    ) -> dict[str, dict[str, str]]:
        """模型准备按实际选中的成员验证，不展开共享载体的未选工具。"""
        sequences, declarations = read_selected_tool_carriers(
            snapshot.connection,
            "SELECT value AS item_id, key AS context_ordinal FROM json_each(?)",
            (json.dumps(item_ids),),
        )
        try:
            ToolProtocolBoundary(snapshot.connection, sequences, selected_declarations=declarations).validate(len(sequences))
        except ToolProtocolBoundaryConflict as error:
            if history_gaps is None or not error.missing_results or error.integrity_failure:
                raise
            receipts = history_tool_receipts(snapshot.connection, error.missing_results, history_gaps)
            if len(receipts) != len(error.missing_results):
                raise
            return receipts
        return {}

    @staticmethod
    def _ordered_item_message_sequences(connection: sqlite3.Connection, item_ids: tuple[str, ...]) -> list[int]:
        rows = connection.execute(
            "SELECT message.message_sequence FROM json_each(?) AS selected "
            "CROSS JOIN item_catalog AS item ON item.item_id=selected.value "
            "CROSS JOIN messages AS message ON message.jsonl_offset = item.jsonl_offset "
            "AND message.jsonl_length = item.jsonl_length "
            "ORDER BY selected.key",
            (json.dumps(item_ids),),
        ).fetchall()
        return list(dict.fromkeys(sequence for (sequence,) in rows))

    def list_checkpoints(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str | None,
        *,
        before_checkpoint_id: str | None,
        metadata_filter: Mapping[str, object] | None,
        limit: int | None,
    ) -> list[RolloutCheckpointIndex]:
        session_id = strict_text(session_id, field="list_checkpoints.session_id")
        thread_id = strict_text(thread_id, field="list_checkpoints.thread_id")
        if checkpoint_ns is not None and not isinstance(checkpoint_ns, str):
            raise TypeError("list_checkpoints.checkpoint_ns 必须是字符串或 null")
        before_checkpoint_id = strict_optional_text(
            before_checkpoint_id, field="list_checkpoints.before_checkpoint_id"
        )
        if limit is not None and (
            not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0
        ):
            raise ValueError("checkpoint limit 必须是正整数或 null")
        try:
            with self._storage.open_read_snapshot(session_id, thread_id, checkpoint_ns) as snapshot:
                connection = snapshot.connection
                before = (
                    connection.execute(
                        "SELECT c.control_sequence FROM checkpoints AS c "
                        "WHERE c.checkpoint_id = ? AND (? IS NULL OR c.checkpoint_ns = ?)",
                        (before_checkpoint_id, checkpoint_ns, checkpoint_ns),
                    ).fetchone()
                    if before_checkpoint_id
                    else None
                )
                query_limit = None if metadata_filter else limit
                query = (
                    f"SELECT {CHECKPOINT_INDEX_COLUMNS},c.control_sequence "
                    "FROM checkpoints AS c LEFT JOIN checkpoint_runtime runtime USING(checkpoint_id) "
                    "WHERE (? IS NULL OR c.checkpoint_ns = ?) AND c.status = 'active' "
                    "AND (? IS NULL OR c.control_sequence < ?) ORDER BY c.control_sequence DESC"
                    + (" LIMIT ?" if query_limit is not None else "")
                )
                before_control_sequence = (
                    strict_non_negative_int(before[0], field="checkpoints.control_sequence")
                    if before is not None
                    else None
                )
                params: tuple[object, ...] = (
                    checkpoint_ns,
                    checkpoint_ns,
                    before_control_sequence,
                    before_control_sequence,
                ) + ((query_limit,) if query_limit is not None else ())
                indexes: list[RolloutCheckpointIndex] = []
                # LIMIT 计算过滤后的结果；逐行消费，命中足够结果就停止构造历史索引。
                # metadata 保留 Python 比较语义，不把缺省值或嵌套容器改成 SQL 比较。
                for row in connection.execute(query, params):
                    # channel/metadata 变化可共用 item commit，创建顺序取 checkpoint 控制序。
                    strict_non_negative_int(row[-1], field="checkpoints.control_sequence")
                    index = self._storage._checkpoint_index(row[:-1])
                    if metadata_filter:
                        metadata = self.metadata(index)
                        if not all(metadata.get(key) == value for key, value in metadata_filter.items()):
                            continue
                    indexes.append(index)
                    if limit is not None and len(indexes) >= limit:
                        break
        except RolloutNotMaterializedError:
            return []
        return indexes

    @staticmethod
    def has_checkpoint_input(snapshot: RolloutReadSnapshot, checkpoint_id: str, message_id: str) -> bool:
        """调用方已在本快照核实冻结通道。只核对原消息身份，不能把当前可见视作已消费。"""
        return snapshot.connection.execute(
            "SELECT 1 FROM messages m JOIN item_catalog item USING(jsonl_offset,jsonl_length) "
            "JOIN checkpoint_channels channel ON channel.checkpoint_id=? AND channel.channel_name='messages' "
            "JOIN context_view_items member ON member.view_id=channel.context_view_id AND member.item_id=item.item_id "
            "WHERE m.message_id=? AND m.role='user' AND member.visible=1 AND member.context_selected=1 LIMIT 1",
            (checkpoint_id, message_id),
        ).fetchone() is not None

    def checkpoint_values(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        index: RolloutCheckpointIndex,
        *,
        snapshot: RolloutReadSnapshot | None = None,
        writer_connection: sqlite3.Connection | None = None,
        context_view_id_override: str | None = None,
        include_execution_context: bool = False,
        committed: CommittedPrefix | None = None,
        capture: ChannelRead | None = None,
        requested_channels: frozenset[str] | None = None,
        message_protocol: bool = False,
    ) -> dict[str, object]:
        session_id = strict_text(session_id, field="checkpoint_values.session_id")
        strict_text(thread_id, field="checkpoint_values.thread_id")
        strict_text(
            checkpoint_ns, field="checkpoint_values.checkpoint_ns", allow_empty=True
        )
        if snapshot is not None and (
            snapshot.session_id != session_id
            or snapshot.thread_id != thread_id
            or snapshot.checkpoint_ns != checkpoint_ns
        ):
            raise ValueError("checkpoint_values snapshot 与目标 rollout 不一致")
        context_view_id_override = strict_optional_text(
            context_view_id_override, field="checkpoint_values.context_view_id_override"
        )

        def read(connection: sqlite3.Connection) -> dict[str, object]:
            channel_filter = ""
            parameters: tuple[object, ...] = (index.checkpoint_id,)
            if requested_channels is not None:
                selected = sorted(requested_channels | {"messages"})
                channel_filter = f" AND channel_name IN ({','.join('?' for _ in selected)})"
                parameters += tuple(selected)
            rows = connection.execute(
                "SELECT channel_name, storage_kind, value_state, value_id, value_session_id, value_thread_id, channel_version, context_view_id FROM checkpoint_channels WHERE checkpoint_id = ?" + channel_filter,
                parameters,
            ).fetchall()
            values: dict[str, object] = {}
            has_messages = False
            for raw_row in rows:
                if len(raw_row) != 8:
                    raise RuntimeError("checkpoint_channels 行字段数非法")
                channel, storage_kind, state, value_id, value_session_id, value_thread_id, version, view_id = (
                    raw_row
                )
                channel = strict_text(channel, field="checkpoint_channels.channel_name")
                storage_kind = strict_text(
                    storage_kind, field="checkpoint_channels.storage_kind"
                )
                state = strict_text(state, field="checkpoint_channels.value_state")
                view_id = strict_optional_text(
                    view_id, field="checkpoint_channels.context_view_id"
                )
                if channel == "messages":
                    context_view_id = context_view_id_override or view_id
                    if view_id is None:
                        raise RuntimeError(
                            f"checkpoint messages view 指针非法: {index.checkpoint_id}"
                        )
                    require_checkpoint_messages_view(
                        connection, checkpoint_id=index.checkpoint_id,
                        history_view_id=index.view_id, branch_id=index.branch_id,
                        messages_view_id=view_id,
                    )
                    has_messages = True
                    if requested_channels is not None and channel not in requested_channels:
                        continue
                    selection_view_id = None
                    execution_view_id = None
                    if include_execution_context:
                        selection = connection.execute(
                            "SELECT branch.branch_id, branch.head_view_id "
                            "FROM checkpoint_namespace_state AS namespace "
                            "JOIN branches AS branch ON branch.branch_id = namespace.active_branch_id "
                            "WHERE namespace.checkpoint_ns = ?",
                            (checkpoint_ns,),
                        ).fetchone()
                        if selection is None:
                            raise RuntimeError("最新 checkpoint 缺少权威 active branch selection")
                        execution_view_id = strict_text(selection[1], field="branches.head_view_id")
                        if selection[0] != index.branch_id:
                            # rewind 等显式分支选择可继续引用旧 checkpoint；只截断
                            # 其冻结 channel，不把 active view 的 stream 消息重新注入。
                            selection_view_id = execution_view_id
                    additional_sequences: set[int] = set()
                    admission = current_execution_admission(langgraph_thread_id=thread_id) if include_execution_context else None
                    # 仅复用本执行刚提交的普通根。此前已核对同 owner 的全部根和终态工具，
                    # 期间有分支、正文、通知、执行栅栏或前驱变更时重新计算。
                    proof = (snapshot.connection.execution.input_checkpoint
                             if snapshot is not None and snapshot.connection.execution is not None else None)
                    prior = committed.channel if committed is not None else None
                    if (prior is not None and capture is not None and capture.input_only
                            and snapshot is not None and admission is not None and admission.turn_id
                            and prior.checkpoint_id == index.checkpoint_id == snapshot.manifest.latest_checkpoint_id
                            and admission.turn_id != committed.snapshot.turn_id and selection_view_id is None
                            and prior.last_sequence + 1 == snapshot.manifest.committed_sequence
                            and prior.jsonl_prefix is not None and prior.jsonl_prefix.matches(snapshot.jsonl_path.stat())
                            and context_view_id == view_id and not self._context.executions.execution_context_fence(
                                admission, connection=connection, checkpoint_ns=checkpoint_ns,
                            )[1]):
                        # 冻结时已验证全部旧根、闭合工具和消息顺序。只接受同一检查点的直接
                        # 后继及唯一的新用户根。控制输入、待结算操作和分支变化仍重新求选集。
                        row = connection.execute(
                            "SELECT item.item_id,m.message_sequence FROM context_views h "
                            "JOIN turn_records t ON t.turn_id=h.head_turn_id "
                            "JOIN turn_acceptances a USING(turn_id,session_id,thread_id) "
                            "JOIN item_catalog item ON item.item_id=t.root_input_item_id "
                            "JOIN messages m USING(jsonl_offset,jsonl_length) "
                            "JOIN context_view_items v ON v.item_id=item.item_id AND v.view_id=h.view_id "
                            "WHERE h.view_id=? AND h.parent_view_id=? AND h.view_kind='active' "
                            "AND t.turn_id=? AND t.session_id=? AND t.thread_id=? AND item.turn_id=t.turn_id "
                            "AND m.execution_id=? AND m.message_sequence=? AND item.semantic_kind='user_input' "
                            "AND v.visible=1 AND v.context_selected=1 AND v.source_kind='canonical' "
                            "AND v.context_ordinal=(SELECT MAX(member.context_ordinal) FROM context_view_item_blocks refs "
                            "CROSS JOIN context_membership_items member USING(block_id) "
                            "WHERE refs.view_id=h.view_id AND member.visible=1 AND member.context_selected=1) "
                            "AND NOT EXISTS (SELECT 1 FROM executions WHERE execution_id<>? AND outcome='unknown')",
                            (execution_view_id, index.view_id, admission.turn_id, session_id, thread_id,
                             admission.execution_id, prior.last_sequence + 1, admission.execution_id),
                        ).fetchone()
                        if row is not None and row[0] not in committed.history.by_id:
                            tail = self._read_messages(session_id, thread_id, checkpoint_ns, [row[1]],
                                                       connection=connection, admission=admission)
                            if len(tail) != 1:
                                raise RuntimeError("已接受的输入未能恢复唯一新根")
                            capture.root = InputAppend(view_id, execution_view_id, committed.layout.assembly_id, *row)
                            restored = [*prior.messages, self._storage._codec().from_dict(tail[0])]
                            values[channel] = _DeltaSnapshot(restored) if message_protocol and state in {"delta", "snapshot"} else restored
                            continue
                    if (proof is not None and committed is not None and committed.channel is not None
                            and capture is not None and not capture.freeze and not capture.input_only
                            and admission is not None and admission.execution_id == proof.execution_id
                            and proof.manifest == snapshot.manifest and proof.assembly_id == committed.layout.assembly_id
                            and index.checkpoint_id == proof.manifest.latest_checkpoint_id
                            and proof.messages_view == context_view_id == view_id
                            and proof.history_view == execution_view_id == index.view_id and selection_view_id is None
                            and not self._context.executions.execution_context_fence(
                                admission, connection=connection, checkpoint_ns=checkpoint_ns,
                            )[1]):
                        tail = self._read_messages(
                            session_id, thread_id, checkpoint_ns, [proof.sequence],
                            connection=connection, admission=admission,
                        )
                        if len(tail) != 1:
                            raise RuntimeError("已提交的输入检查点未能恢复唯一新根")
                        capture.private_prefix = committed.channel
                        capture.exact = True
                        codec = self._storage._codec()
                        restored = committed.channel.materialize((codec.from_dict(tail[0]),))
                        values[channel] = _DeltaSnapshot(restored) if message_protocol and state in {"delta", "snapshot"} else restored
                        continue
                    if include_execution_context:
                        # 根输入由 acceptance 证明；只有前序已终态执行的真实
                        # 工具组可补入新执行，不混读当前执行尚未 checkpoint 的输出。
                        roots = connection.execute(
                            "SELECT message.message_sequence, turn.session_id, turn.thread_id, "
                            "acceptance.turn_id, item.turn_id, acceptance.session_id, acceptance.thread_id, turn.turn_id "
                            "FROM checkpoint_namespace_state AS namespace "
                            "JOIN branches AS branch ON branch.branch_id = namespace.active_branch_id "
                            "JOIN context_view_items AS member ON member.view_id = branch.head_view_id AND member.visible = 1 AND member.context_selected=1 "
                            "JOIN item_catalog AS item ON item.item_id = member.item_id "
                            "LEFT JOIN turn_records AS turn ON turn.root_input_item_id = item.item_id "
                            "LEFT JOIN turn_acceptances AS acceptance ON acceptance.session_id = turn.session_id "
                            "AND acceptance.thread_id = turn.thread_id AND acceptance.turn_id = turn.turn_id "
                            "LEFT JOIN messages AS message ON message.jsonl_offset = item.jsonl_offset AND message.jsonl_length = item.jsonl_length "
                            "WHERE namespace.checkpoint_ns = ? AND item.semantic_kind IN ('user_input','task_input') AND item.turn_scope = 'turn_root' "
                            "ORDER BY member.context_ordinal",
                            (checkpoint_ns,),
                        ).fetchall()
                        scopes = set()
                        for root in roots:
                            if (root[4] is None or root[3] != root[4] or root[7] != root[4]
                                or root[1:3] != root[5:7]):
                                raise RuntimeError(f"最新 checkpoint 根输入缺少同 owner 的权威 acceptance: {root!r}")
                            if root[1:3] not in scopes:
                                require_historical_scope(connection, root[1], root[2], current_owner=(session_id, thread_id))
                                scopes.add(root[1:3])
                            additional_sequences.add(strict_non_negative_int(root[0], field="accepted input messages.message_sequence"))
                        additional_sequences.update(self._preceding_terminal_tool_sequences(
                            connection, session_id=session_id, thread_id=thread_id,
                            checkpoint_ns=checkpoint_ns,
                        ))
                    values[channel] = self._messages_for_view(
                        session_id,
                        thread_id,
                        checkpoint_ns,
                        context_view_id,
                        connection=connection,
                        selection_view_id=selection_view_id,
                        execution_view_id=execution_view_id,
                        additional_message_sequences=additional_sequences, committed=committed, capture=capture,
                        # 冷查询读取冻结历史；只有真实执行准入才能按其私有
                        # notice selection 过滤，不能把无准入当成空选集。
                        execution_fenced=(include_execution_context and
                            current_execution_admission(langgraph_thread_id=thread_id) is not None),
                    )
                    if (capture is not None and capture.freeze and capture.exact and capture.channel is not None
                            and capture.channel.jsonl_prefix is not None
                            and snapshot is not None and admission is not None and admission.turn_id
                            and index.view_id == execution_view_id and selection_view_id is None
                            and index.checkpoint_id == snapshot.manifest.latest_checkpoint_id
                            and not connection.execute(
                                "SELECT 1 FROM executions WHERE execution_id<>? AND outcome='unknown' "
                                "UNION ALL SELECT 1 FROM tool_calls t JOIN messages m "
                                "ON m.message_sequence=t.assistant_message_sequence WHERE m.turn_id=? LIMIT 1",
                                (admission.execution_id, admission.turn_id),
                            ).fetchone()):
                        # 本轮有工具时，终态可能补全新的配对，留给下次完整读取。
                        capture.channel = replace(capture.channel, checkpoint_id=index.checkpoint_id,
                                                  last_sequence=snapshot.manifest.committed_sequence)
                    if message_protocol and state in {"delta", "snapshot"}:
                        values[channel] = _DeltaSnapshot(values[channel])
                elif state == "present":
                    if storage_kind != "sqlite_value" or view_id is not None:
                        raise RuntimeError(
                            f"checkpoint channel BLOB 校验失败: {index.checkpoint_id}/{channel}"
                        )
                    frozen = read_state_value(
                        connection, value_id, channel=channel,
                        version=strict_text(version, field="checkpoint_channels.channel_version"),
                        checkpoint_ns=checkpoint_ns,
                        session_id=strict_text(value_session_id, field="checkpoint_channels.value_session_id"),
                        thread_id=strict_text(value_thread_id, field="checkpoint_channels.value_thread_id"),
                    )
                    values[channel] = self._storage.decode_value(frozen)
                elif state == "absent":
                    if storage_kind != "sqlite_value" or any(
                        value is not None for value in (value_id, value_session_id, value_thread_id, view_id)
                    ):
                        raise RuntimeError(
                            f"checkpoint absent channel 存储状态非法: {index.checkpoint_id}/{channel}"
                        )
                else:
                    raise RuntimeError(
                        f"checkpoint channel value_state 未知: {index.checkpoint_id}/{channel}"
                    )
            if not has_messages:
                raise RuntimeError(
                    f"checkpoint 缺少 messages channel: {index.checkpoint_id}"
                )
            return values

        with self._storage.read_connection(
            session_id, thread_id, checkpoint_ns, snapshot=snapshot, connection=writer_connection,
        ) as connection:
            return read(connection)

    def new_input_checkpoint(
        self, snapshot: RolloutReadSnapshot, index: RolloutCheckpointIndex,
    ) -> Checkpoint | None:
        """只给首次消费用户输入的普通新 Turn 建基准，旧执行的任务、发送和审批状态均不继承。"""
        admission = current_execution_admission(langgraph_thread_id=snapshot.thread_id)
        checkpoint = empty_checkpoint()
        if (admission is None or admission.turn_id is None or admission.session_id != snapshot.session_id
                or index.checkpoint_version != checkpoint["v"]
                or has_execution_preparation(snapshot.connection, admission.execution_id)):
            return None
        if snapshot.connection.execute(
            "SELECT 1 FROM checkpoints c JOIN executions e ON e.execution_id=? "
            "WHERE c.checkpoint_id=? AND c.checkpoint_kind='normal' AND c.status='active' "
            "AND e.turn_id=? AND e.session_id=? AND e.thread_id=? AND e.execution_origin='turn' "
            "AND e.first_model_call_id IS NULL AND e.resumed_from_execution_id IS NULL "
            "AND e.replay_of_execution_id IS NULL AND e.outcome='unknown'",
            (admission.execution_id, index.checkpoint_id, admission.turn_id, snapshot.session_id, snapshot.thread_id),
        ).fetchone() is None:
            return None
        checkpoint["channel_values"] = self.checkpoint_values(
            snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns, index, snapshot=snapshot,
            include_execution_context=True, requested_channels=frozenset({"messages"}), message_protocol=True,
        )
        versions, _, _ = self.checkpoint_versions(snapshot.connection, index.checkpoint_id)
        checkpoint["channel_versions"] = {"messages": versions["messages"]}
        checkpoint["updated_channels"] = ["messages"]
        return checkpoint

    def load_checkpoint(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        index: RolloutCheckpointIndex,
        *,
        snapshot: RolloutReadSnapshot | None = None,
        context_view_id_override: str | None = None,
        include_execution_context: bool = False,
        committed: CommittedPrefix | None = None,
        capture: ChannelRead | None = None,
    ) -> Checkpoint:
        session_id = strict_text(session_id, field="load_checkpoint.session_id")
        strict_text(thread_id, field="load_checkpoint.thread_id")
        if snapshot is not None and (
            snapshot.session_id != session_id
            or snapshot.thread_id != thread_id
            or snapshot.checkpoint_ns != checkpoint_ns
        ):
            raise ValueError("load_checkpoint snapshot 与目标 rollout 不一致")
        if snapshot is None:
            with self._storage.open_read_snapshot(session_id, thread_id, checkpoint_ns) as owned:
                return self.load_checkpoint(
                    session_id, thread_id, checkpoint_ns, index, snapshot=owned,
                    context_view_id_override=context_view_id_override,
                    include_execution_context=include_execution_context,
                )
        checkpoint = json.loads(index.checkpoint_json)
        if not isinstance(checkpoint, dict):
            raise TypeError("checkpoint core JSON 必须是对象")
        # 已退役 core 只保留独立值，三个恒等字段由同一 checkpoint header 提供。
        checkpoint.setdefault("id", index.checkpoint_id)
        checkpoint.setdefault("v", index.checkpoint_version)
        checkpoint.setdefault("ts", index.checkpoint_timestamp)
        checkpoint["channel_values"] = self.checkpoint_values(
            session_id,
            thread_id,
            checkpoint_ns,
            index,
            snapshot=snapshot,
            context_view_id_override=context_view_id_override,
            include_execution_context=include_execution_context, committed=committed, capture=capture,
            message_protocol=True,
        )
        versions, updated, _ = self.checkpoint_versions(snapshot.connection, index.checkpoint_id)
        checkpoint["channel_versions"] = versions
        checkpoint["updated_channels"] = updated
        checkpoint["versions_seen"] = self._storage.decode_value(
            (index.versions_seen_type, index.versions_seen_blob)
        )
        checkpoint["pending_sends"] = self._storage.decode_value(
            (index.pending_sends_type, index.pending_sends_blob)
        )
        return checkpoint

    def checkpoint_versions(
        self, connection: sqlite3.Connection, checkpoint_id: str,
    ) -> tuple[dict[str, str], list[str], str]:
        """读写共用通道版本；完整输入写入不应为此恢复父消息正文。"""
        rows = connection.execute(
            "SELECT channel_name, channel_version, updated_index, value_state FROM checkpoint_channels WHERE checkpoint_id = ? ORDER BY updated_index",
            (checkpoint_id,),
        ).fetchall()
        versions: dict[str, str] = {}
        updated: list[str] = []
        message_state = None
        for raw_row in rows:
            if len(raw_row) != 4:
                raise RuntimeError("checkpoint_channels version 行字段数非法")
            name, version, updated_index, state = raw_row
            name = strict_text(name, field="checkpoint_channels.channel_name")
            version = strict_optional_text(
                version, field="checkpoint_channels.channel_version"
            )
            updated_index = strict_optional_non_negative_int(
                updated_index, field="checkpoint_channels.updated_index"
            )
            if version is not None:
                versions[name] = version
            if updated_index is not None:
                updated.append(name)
            if name == "messages":
                message_state = state
        if message_state not in {"view", "delta", "snapshot"}:
            raise RuntimeError(f"checkpoint messages value_state 非法: {checkpoint_id}/{message_state!r}")
        return versions, updated, message_state

    def metadata(self, index: RolloutCheckpointIndex) -> CheckpointMetadata:
        value = json.loads(index.metadata_json)
        if not isinstance(value, dict):
            raise TypeError("checkpoint metadata JSON 必须是对象")
        return value
