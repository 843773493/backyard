"""checkpoint 控制状态版本、view rebuild 与 transition 消费的同库持久边界。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import TYPE_CHECKING

from app.core.sqlite_state import utc_now_text
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.epoch.prefix_epoch import EpochReason
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.domain.itemized.mutation_intents import RebuildContextEpochIntent
from app.services.infrastructure.rollout_context.assembly.validation import json_text
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    _normalize_skill_name,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.tool_definitions import (
    is_tool_definition_source,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_text,
    strict_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.assembly.plans.registry import (
        _ValidatedPredecessors,
    )
    from app.services.infrastructure.rollout_context.store import RolloutContextStore

_SOURCE_STATE_COLUMNS = (
    "source_id, source_kind, name, binding_revision, "
    "tracking_status, latest_visible_committed_revision, latest_revision, "
    "state_revision, created_at, updated_at, selection_sequence, latest_visible_selection_sequence"
)


_SOURCE_COLUMNS = f"session_id, thread_id, {_SOURCE_STATE_COLUMNS}"


class ContextSourceVersionsStorageMixin:
    """只参加调用方已有 SQLite 事务，不自行提交、不追加 source 正文。"""

    _context: RolloutContextStore

    def _sealed_skill_selection(
        self, connection: sqlite3.Connection, owner: ContextSourceOwnerKey, name: str,
        source_ids: frozenset[str],
    ) -> str | None:
        """旧库选择次序为零时，从当前 view 的封存来源取得唯一基准。"""
        pending = self._pending_context_epoch_row(connection, "")
        row = None if pending is None else connection.execute(
            "SELECT source.source_assembly_id FROM checkpoint_context_source_snapshots source "
            "LEFT JOIN context_assemblies assembly ON assembly.assembly_id=source.source_assembly_id "
            "WHERE source.checkpoint_id=? AND assembly.replay_retired_at IS NULL",
            (pending[3],),
        ).fetchone()
        assembly = (
            self._context.assemblies._read_context_assembly_connection(
                connection, owner.session_id, owner.thread_id, assembly_id=row[0], checkpoint_ns="",
            )[0] if row is not None and row[0] is not None else
            self._context.assemblies._latest_context_assembly_connection(
                connection, owner.session_id, owner.thread_id, checkpoint_ns="",
            ) if pending is None else None
        )
        if assembly is None or assembly.seal_binding is None:
            return None
        binding = assembly.seal_binding
        normalized_name = _normalize_skill_name(name)
        # 最后出现的同名来源生效，倒序命中后不再解析已被覆盖的旧来源帧。
        for frame in reversed(binding.prefix.state.frames):
            if frame.role == "user" and frame.source_protocol is not None:
                for source in reversed(parse_source_blocks(frame.content, expected_version=frame.source_protocol)):
                    if source.source_kind == "skill" and _normalize_skill_name(source.name) == normalized_name:
                        return source.source_identity
            elif frame.role == "user":
                # 统一来源协议之前的封存帧已有 typed 来源身份，不能重读当前文件补名。
                for ref in reversed(frame.item_refs):
                    if ref.source_identity in source_ids:
                        return ref.source_identity
        for source in (() if binding.root is None else reversed(binding.root.sources)):
            if source.source_kind == "skill" and _normalize_skill_name(source.name) == normalized_name:
                return source.source_identity
        return None

    def consume_context_epoch_rebuild_intent(
        self,
        intent: RebuildContextEpochIntent,
        connection: sqlite3.Connection,
    ) -> None:
        """核验真实 view/control 后在同一事务恢复版本并登记 pending。"""
        if not connection.in_transaction:
            raise RuntimeError("epoch-rebuild-transaction-required: 必须传入边界的活动 SQLite 事务")
        self._storage._require_current_rollout_format(connection)
        meta = connection.execute(
            "SELECT session_id, thread_id, history_view_revision, last_control_sequence "
            "FROM database_meta WHERE singleton_id=1"
        ).fetchone()
        expected = (
            intent.owner.session_id, intent.owner.thread_id,
            intent.view_revision, intent.control_revision,
        )
        if meta != expected:
            raise RuntimeError(f"epoch-rebuild-owner-revision-conflict: expected={expected!r}, actual={meta!r}")
        view = connection.execute(
            "SELECT view_kind, branch_id, control_sequence, created_at FROM context_views WHERE view_id=?",
            (intent.target_view_id,),
        ).fetchone()
        namespace = connection.execute(
            "SELECT active_branch_id FROM checkpoint_namespace_state WHERE checkpoint_ns=?",
            (intent.checkpoint_ns,),
        ).fetchone()
        active = None if namespace is None else connection.execute(
            "SELECT head_view_id FROM branches WHERE branch_id=? AND status='active'", namespace,
        ).fetchone()
        checkpoint = connection.execute(
            "SELECT checkpoint_ns FROM checkpoints WHERE checkpoint_id=?", (intent.source_checkpoint_id,),
        ).fetchone()
        header = connection.execute(
            "SELECT session_id, thread_id FROM checkpoint_context_source_snapshots "
            "WHERE checkpoint_id=? AND checkpoint_ns=?",
            (intent.source_checkpoint_id, intent.checkpoint_ns),
        ).fetchone()
        if header is not None:
            require_historical_scope(
                connection, *header,
                current_owner=(intent.owner.session_id, intent.owner.thread_id),
            )
        if (
            view is None or view[:3] != (intent.epoch_reason, namespace[0] if namespace else None, intent.control_revision)
            or active != (intent.target_view_id,)
            or checkpoint != (intent.checkpoint_ns,)
            or header is None
        ):
            raise RuntimeError(
                "epoch-rebuild-boundary-conflict: owner/namespace/checkpoint/active view 与 intent 不一致: "
                f"checkpoint_ns={intent.checkpoint_ns!r}, checkpoint={intent.source_checkpoint_id!r}, "
                f"view={intent.target_view_id!r}"
            )
        control = connection.execute(
            "SELECT control_kind, branch_id, view_id, checkpoint_id, payload_json "
            "FROM control_events WHERE control_sequence=?",
            (intent.control_revision,),
        ).fetchone()
        allowed_kinds = {intent.epoch_reason}
        if intent.epoch_reason == "compaction":
            allowed_kinds.add("checkpoint_created")
        if control is None or control[0] not in allowed_kinds or control[1:4] != (
            view[1], intent.target_view_id, intent.source_checkpoint_id,
        ):
            raise RuntimeError("epoch-rebuild-control-conflict: intent 未绑定同一事务真实控制事件")
        payload = json_text(control[4], field="epoch-rebuild.control.payload_json")
        if not isinstance(payload, Mapping):
            raise TypeError("epoch-rebuild-control-conflict: control payload 必须是 object")
        state_checkpoint_id = (
            intent.source_checkpoint_id if control[0] == "checkpoint_created"
            else payload.get("state_header_checkpoint_id")
        )
        if state_checkpoint_id != intent.state_header_checkpoint_id:
            raise RuntimeError("epoch-rebuild-control-conflict: intent 与冻结控制态 header 不一致")
        transition_id = f"epoch-rebuild:{intent.target_view_id}:{intent.control_revision}"
        if connection.execute(
            "SELECT 1 FROM context_epoch_transitions WHERE transition_id=?", (transition_id,),
        ).fetchone() is not None:
            raise RuntimeError(f"mutation-intent-duplicate: epoch rebuild 已消费: {intent.idempotency_key}")
        timestamp = strict_text(view[3], field="context_views.created_at")
        self._record_context_epoch_transition(
            connection, checkpoint_ns=intent.checkpoint_ns,
            source_checkpoint_id=intent.source_checkpoint_id, target_view_id=intent.target_view_id,
            reason=intent.epoch_reason, control_sequence=intent.control_revision, timestamp=timestamp,
            payload=payload,
        )
        if intent.epoch_reason == "rewind":
            self._restore_checkpoint_context_sources(
                connection, checkpoint_id=intent.source_checkpoint_id,
                state_header_checkpoint_id=intent.state_header_checkpoint_id,
                checkpoint_ns=intent.checkpoint_ns, session_id=intent.owner.session_id,
                thread_id=intent.owner.thread_id, timestamp=timestamp,
            )

    @staticmethod
    def _capture_checkpoint_context_sources(
        connection: sqlite3.Connection,
        *,
        checkpoint_id: str,
        checkpoint_ns: str,
        session_id: str,
        thread_id: str,
        source_view_id: str | None = None,
        active_head_checkpoint_id: str | None = None,
    ) -> None:
        facts = connection.execute(
            "SELECT json_array(source_id,source_kind,name,binding_revision,tracking_status,"
            "latest_visible_committed_revision,latest_revision,created_at),"
            "json_array(state_revision,updated_at,selection_sequence,latest_visible_selection_sequence) "
            "FROM context_source_control_states WHERE session_id=? AND thread_id=? ORDER BY source_id",
            (session_id, thread_id),
        ).fetchall()
        count = len(facts)
        state_set_id = None
        if facts:
            connection.executemany(
                "INSERT INTO checkpoint_context_source_descriptions(description_json) VALUES (?) "
                "ON CONFLICT(description_json) DO NOTHING", ((description,) for description, _ in facts),
            )
            connection.executemany(
                "INSERT INTO checkpoint_context_source_states(description_id,selection_json) "
                "SELECT description_id,? FROM checkpoint_context_source_descriptions WHERE description_json=? "
                "ON CONFLICT(description_id,selection_json) DO NOTHING",
                ((selection, description) for description, selection in facts),
            )
            state_ids, = connection.execute(
                "SELECT json_group_array(state.state_id ORDER BY entry.key) FROM json_each(?) entry "
                "CROSS JOIN checkpoint_context_source_descriptions description ON description.description_json=entry.value->>0 "
                "CROSS JOIN checkpoint_context_source_states state "
                "ON state.description_id=description.description_id AND state.selection_json=entry.value->>1",
                (canonical_json_text(facts),),
            ).fetchone()
            connection.execute(
                "INSERT INTO checkpoint_context_source_sets(state_ids_json) VALUES (?) "
                "ON CONFLICT(state_ids_json) DO NOTHING", (state_ids,),
            )
            state_set_id, = connection.execute(
                "SELECT state_set_id FROM checkpoint_context_source_sets WHERE state_ids_json=?", (state_ids,),
            ).fetchone()
        if source_view_id is not None:
            # 沿冻结视图的尾部块逆向定位，命中最近可见的派发来源就停止。
            assembly = connection.execute(
                "SELECT assembly.assembly_id FROM context_view_item_blocks refs "
                "CROSS JOIN context_membership_items member ON member.block_id=refs.block_id "
                "CROSS JOIN item_catalog item ON item.item_sequence=member.item_sequence "
                "CROSS JOIN model_calls call ON call.model_call_id="
                "json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
                "CROSS JOIN context_assemblies assembly ON assembly.assembly_id=call.assembly_id "
                "WHERE refs.view_id=? AND member.visible=1 AND assembly.status IN ('sealed','terminal') "
                "AND assembly.snapshot_selection_policy <> 'derived_request' "
                "ORDER BY refs.page_ordinal DESC,refs.block_ordinal DESC,member.logical_item_ordinal DESC LIMIT 1", (source_view_id,),
            ).fetchone()
        else:
            pending_assembly = connection.execute(
                "SELECT checkpoint.source_assembly_id FROM context_epoch_transitions AS transition "
                "JOIN checkpoint_context_source_snapshots AS checkpoint "
                "ON checkpoint.checkpoint_id = transition.source_checkpoint_id "
                "AND checkpoint.checkpoint_ns = transition.checkpoint_ns "
                "JOIN context_views view ON view.view_id=transition.target_view_id "
                "JOIN checkpoint_namespace_state namespace ON namespace.checkpoint_ns=transition.checkpoint_ns "
                "AND namespace.active_branch_id=view.branch_id "
                "WHERE transition.checkpoint_ns = ? AND transition.status = 'pending' "
                "AND transition.reason IN ('rewind','compaction')",
                (checkpoint_ns,),
            ).fetchone()
            # Fork head 已按冻结 view 绑定导入的 assembly。首发尚未封存时只继承
            # 该已提交引用，不重扫历史；pending 边界的选择（包括空值）优先。
            assembly = pending_assembly if pending_assembly is not None else connection.execute(
                "SELECT COALESCE((SELECT assembly_id FROM context_assemblies WHERE session_id = ? AND thread_id = ? "
                "AND status IN ('sealed','terminal') "
                "AND snapshot_selection_policy <> 'derived_request' "
                "ORDER BY rowid DESC LIMIT 1), "
                "(SELECT source_assembly_id FROM checkpoint_context_source_snapshots "
                "WHERE checkpoint_id=? AND checkpoint_ns=?))",
                (session_id, thread_id, active_head_checkpoint_id, checkpoint_ns),
            ).fetchone()
        version = (session_id, thread_id, checkpoint_ns, assembly[0] if assembly is not None else None,
                   state_set_id, count)
        connection.execute(
            "INSERT INTO checkpoint_context_source_versions "
            "(session_id,thread_id,checkpoint_ns,source_assembly_id,state_set_id,source_count) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING", version,
        )
        version_id, = connection.execute(
            "SELECT source_version_id FROM checkpoint_context_source_versions "
            "WHERE session_id=? AND thread_id=? AND checkpoint_ns=? "
            "AND COALESCE(source_assembly_id,'')=COALESCE(?,'') AND COALESCE(state_set_id,0)=COALESCE(?,0) "
            "AND source_count=?", version,
        ).fetchone()
        connection.execute(
            "INSERT INTO checkpoint_context_source_uses VALUES (?,?)", (checkpoint_id, version_id),
        )

    def _restore_checkpoint_context_sources(
        self,
        connection: sqlite3.Connection,
        *,
        checkpoint_id: str,
        state_header_checkpoint_id: str,
        checkpoint_ns: str,
        session_id: str,
        thread_id: str,
        timestamp: str,
    ) -> None:
        header = connection.execute(
            "SELECT session_id, thread_id, source_count, source_assembly_id "
            "FROM checkpoint_context_source_snapshots "
            "WHERE checkpoint_id = ? AND checkpoint_ns = ?",
            (checkpoint_id, checkpoint_ns),
        ).fetchone()
        if header is None:
            raise RuntimeError(
                "checkpoint-context-state-unavailable: 缺少目标 checkpoint 的精确 owner 控制状态版本"
            )
        require_historical_scope(connection, *header[:2], current_owner=(session_id, thread_id))
        state_header = connection.execute(
            "SELECT snapshot.session_id, snapshot.thread_id, snapshot.source_count "
            "FROM checkpoint_context_source_snapshots snapshot JOIN checkpoints checkpoint "
            "ON checkpoint.checkpoint_id=snapshot.checkpoint_id AND checkpoint.checkpoint_ns=snapshot.checkpoint_ns "
            "WHERE snapshot.checkpoint_id=? AND snapshot.checkpoint_ns=? AND checkpoint.status='active'",
            (state_header_checkpoint_id, checkpoint_ns),
        ).fetchone()
        if state_header is None:
            raise RuntimeError("checkpoint-context-state-unavailable: 缺少目标时间边界的追踪控制态")
        require_historical_scope(connection, *state_header[:2], current_owner=(session_id, thread_id))
        states = connection.execute(
            f"SELECT {_SOURCE_COLUMNS} FROM checkpoint_context_source_entries "
            "WHERE checkpoint_id = ? AND session_id = ? AND thread_id = ?",
            (state_header_checkpoint_id, *state_header[:2]),
        ).fetchall()
        if len(states) != strict_non_negative_int(state_header[2], field="checkpoint.source_count"):
            raise RuntimeError("checkpoint-context-state-conflict: 目标控制状态版本不完整")
        pending = self._pending_context_epoch_row(connection, checkpoint_ns)
        if pending is None or pending[3] != checkpoint_id:
            raise RuntimeError("checkpoint-context-state-conflict: restore 缺少同一 boundary transition")
        assembly_id = strict_optional_text(header[3], field="checkpoint.source_assembly_id")
        visible = {}
        replay_available = assembly_id is not None and connection.execute(
            "SELECT 1 FROM context_assemblies WHERE assembly_id=? AND replay_retired_at IS NOT NULL",
            (assembly_id,),
        ).fetchone() is None
        if replay_available and any(row[6] == "untracked" and row[7] is not None for row in states):
            sources, frontiers = self._context.assemblies._read_source_cut_frontiers(
                connection, assembly_id, require_prefix=True,
            )
            retained, _ = self._context_source_refs_at_cut(connection, pending, states, sources, frontiers)
            # 同一来源最后一个保留的注入 revision 才是 untracked 可见基准。
            visible = {source_id: revision for ref_id, (source_id, revision) in sources.items()
                       if (ref_id, revision) in retained}
        restored = [
            (session_id, thread_id, *row[2:7],
             visible.get(row[2]) if row[6] == "untracked" else row[7], *row[8:12],
             row[12] if row[6] == "tracked" or row[2] in visible else 0,
             row[13] if row[6] == "tracked" or row[2] in visible else 0)
            for row in states
        ]
        # AGENTS 与自动 instruction 可能在输入 checkpoint 后首次 prepare 才登记。
        # 回到登记前只保留其原跟踪声明，清空后来的观察与 applied；显式停止的
        # 来源仍不跟踪。Skill 等显式激活来源冻结为不跟踪，不从当前正文恢复。
        connection.execute(
            "UPDATE context_source_control_states SET tracking_status = "
            "CASE WHEN source_kind IN ('workspace_agents','csm_protocol','agent_instructions',"
            "'runtime_identity','team_coordination_policy','todo-list','skill_catalog_metadata',"
            "'filesystem-rules','compact-tool-usage','fork_branch','persistent_task_policy','mcp_tool_catalog') "
            "THEN tracking_status ELSE 'untracked' END, "
            "latest_visible_committed_revision = NULL, latest_revision = NULL, "
            "selection_sequence = 0, latest_visible_selection_sequence = 0, "
            "state_revision = state_revision + 1, updated_at = ? "
            "WHERE session_id = ? AND thread_id = ? AND source_id NOT IN "
            "(SELECT source_id FROM checkpoint_context_source_entries WHERE checkpoint_id = ?)",
            (timestamp, session_id, thread_id, state_header_checkpoint_id),
        )
        connection.executemany(
            "INSERT INTO context_source_control_states "
            f"({_SOURCE_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(session_id, thread_id, source_id) DO UPDATE SET "
            "source_kind = excluded.source_kind, name = excluded.name, "
            "binding_revision = excluded.binding_revision, "
            "tracking_status = excluded.tracking_status, "
            "latest_visible_committed_revision = excluded.latest_visible_committed_revision, "
            "latest_revision = excluded.latest_revision, "
            "selection_sequence = excluded.selection_sequence, "
            "latest_visible_selection_sequence = excluded.latest_visible_selection_sequence, "
            "state_revision = max(context_source_control_states.state_revision, excluded.state_revision) + 1, "
            "updated_at = ?",
            ((*row, timestamp) for row in restored),
        )

    def _record_context_epoch_transition(
        self,
        connection: sqlite3.Connection,
        *,
        checkpoint_ns: str,
        source_checkpoint_id: str,
        target_view_id: str,
        reason: str,
        control_sequence: int,
        timestamp: str,
        payload: Mapping[str, object],
    ) -> str:
        if reason not in {"rewind", "compaction"}:
            raise ValueError("pending epoch transition 只能来自 rewind/compaction view")
        cut_kind, cut_item = self._context_source_boundary_cut(
            connection, reason=reason, target_view_id=target_view_id, payload=payload,
        )
        transition_id = f"epoch-rebuild:{target_view_id}:{control_sequence}"
        # 从已有 pending 部分索引定位 transition，再点查目标 view 的分支。
        # 新分支没有 pending 时无需枚举该分支的任何历史 view。
        connection.execute(
            "UPDATE context_epoch_transitions INDEXED BY context_epoch_pending_namespace SET status = 'superseded' "
            "WHERE checkpoint_ns=? AND status='pending' AND reason IN ('rewind','compaction') "
            "AND EXISTS (SELECT 1 FROM context_views view CROSS JOIN checkpoint_namespace_state namespace "
            "ON namespace.checkpoint_ns=context_epoch_transitions.checkpoint_ns AND namespace.active_branch_id=view.branch_id "
            "WHERE view.view_id=context_epoch_transitions.target_view_id)",
            (checkpoint_ns,),
        )
        connection.execute(
            "INSERT INTO context_epoch_transitions "
            "(transition_id, checkpoint_ns, source_checkpoint_id, target_view_id, "
            "reason, control_sequence, canonical_cut_kind, canonical_cut_item_id, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (transition_id, checkpoint_ns, source_checkpoint_id, target_view_id,
             reason, control_sequence, cut_kind, cut_item, timestamp),
        )
        return transition_id

    @staticmethod
    def _pending_context_epoch_row(
        connection: sqlite3.Connection,
        checkpoint_ns: str,
    ) -> tuple[object, ...] | None:
        rows = connection.execute(
            "SELECT transition.transition_id,transition.reason,transition.target_view_id,"
            "transition.source_checkpoint_id,transition.control_sequence,"
            "transition.canonical_cut_kind,transition.canonical_cut_item_id "
            "FROM context_epoch_transitions transition JOIN context_views view "
            "ON view.view_id=transition.target_view_id JOIN checkpoint_namespace_state namespace "
            "ON namespace.active_branch_id=view.branch_id AND namespace.checkpoint_ns=transition.checkpoint_ns "
            "WHERE transition.checkpoint_ns=? AND transition.status='pending' "
            "AND transition.reason IN ('rewind','compaction') LIMIT 2",
            (checkpoint_ns,),
        ).fetchall()
        if len(rows) > 1:
            raise RuntimeError("当前 branch 存在多个 pending context epoch")
        return rows[0] if rows else None

    def read_context_source_rebuild_rows(
        self,
        session_id: str,
        thread_id: str,
        *,
        checkpoint_ns: str,
        validated_predecessors: _ValidatedPredecessors | None = None,
    ) -> tuple[
        tuple[object, ...], tuple[tuple[object, ...], ...], ContextAssemblySnapshot | None,
        frozenset[tuple[str, str]], frozenset[tuple[str, str]], tuple[str, str, str] | None,
    ] | None:
        # owner 检查和读取快照共用本次定位；不跨重建状态读取保留路径或权限结果。
        with self._storage._path_resolver.thread_resolution_scope():
            thread_id = self._context_source_rollout_owner_or_none(session_id, thread_id)
            if thread_id is None:
                return None
            try:
                with self._storage.read_connection(session_id, thread_id, checkpoint_ns) as connection:
                    self._require_context_source_control_runtime(connection)
                    # 普通 prepare 没有重建任务时不读取全部控制行；待重建时仍在同一快照内读取。
                    pending = self._pending_context_epoch_row(connection, checkpoint_ns)
                    if pending is None:
                        # 保留来源表/列损坏的拒绝契约，只编译查询，不扫描任何控制行。
                        connection.execute(f"SELECT {_SOURCE_COLUMNS} FROM context_source_control_states LIMIT 0")
                        return None
                    states = connection.execute(
                        f"SELECT {_SOURCE_COLUMNS} FROM context_source_control_states "
                        "WHERE session_id = ? AND thread_id = ? ORDER BY created_at, source_id",
                        (session_id, thread_id),
                    ).fetchall()
                    header = connection.execute(
                        "SELECT header.session_id,header.thread_id,header.source_assembly_id,"
                        "assembly.replay_retired_at,assembly.plan_hash,assembly.request_hash "
                        "FROM checkpoint_context_source_snapshots header "
                        "LEFT JOIN context_assemblies assembly ON assembly.assembly_id=header.source_assembly_id "
                        "WHERE header.checkpoint_id=? AND header.checkpoint_ns=?",
                        (pending[3], checkpoint_ns),
                    ).fetchone()
                    if header is None:
                        raise RuntimeError("checkpoint-context-state-conflict: rebuild 缺少目标 checkpoint source selection")
                    require_historical_scope(connection, *header[:2], current_owner=(session_id, thread_id))
                    assembly_id = strict_optional_text(header[2], field="checkpoint.source_assembly_id")
                    source_assembly = None
                    retired_source_identity = None
                    retained_refs, rewind_refs = frozenset(), frozenset()
                    if assembly_id is not None and header[3] is not None:
                        # CSM 的资源基准仍由原 activation owner 提供，历史 wire 已可释放。
                        retired_source_identity = (
                            assembly_id,
                            strict_text(header[4], field="assembly.plan_hash"),
                            strict_text(header[5], field="assembly.request_hash"),
                        )
                    elif assembly_id is not None:
                        source_assembly = self._context.assemblies._read_context_assembly_connection(
                            connection, session_id, thread_id,
                            assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
                            validated_predecessors=validated_predecessors,
                        )[0]
                        if source_assembly.seal_binding is None:
                            raise RuntimeError("checkpoint-context-state-conflict: 目标 source assembly 缺少 immutable prefix")
                        sources, frontiers = self._context.assemblies._read_source_cut_frontiers(connection, assembly_id)
                        retained_refs, rewind_refs = self._context_source_refs_at_cut(
                            connection, pending, states, sources, frontiers,
                            include_rewind_candidates=pending[1] == EpochReason.REWIND,
                        )
                    return (
                        tuple(pending), tuple(tuple(row) for row in states), source_assembly,
                        retained_refs, rewind_refs, retired_source_identity,
                    )
            except RolloutNotMaterializedError:
                return None

    def _context_source_refs_at_cut(
        self,
        connection: sqlite3.Connection,
        pending: tuple[object, ...],
        states: list[tuple[object, ...]],
        sources: dict[str, tuple[str, str]],
        frontiers: dict[str, tuple[str, str | None]],
        *,
        include_rewind_candidates: bool = False,
    ) -> tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]]]:
        """裁剪一次来源锚点，返回直接保留的来源、以及须经现行投影对照的回退候选。"""
        untracked = {
            strict_text(row[2], field="context_source_control_states.source_id")
            for row in states if row[6] == "untracked" and row[7] is not None
        }
        selected: dict[str, str] = {}
        retained_ids: set[str] = set()
        for ref_id, (source_id, revision) in sources.items():
            if source_id in untracked or is_tool_definition_source(source_id):
                retained_ids.add(ref_id)
            elif not include_rewind_candidates:
                continue
            selected[ref_id] = revision
        frontiers = {ref_id: frontiers[ref_id] for ref_id in selected}
        control = connection.execute(
            "SELECT control_kind, view_id, checkpoint_id, payload_json "
            "FROM control_events WHERE control_sequence = ?", (pending[4],),
        ).fetchone()
        if control is None or control[1:3] != (pending[2], pending[3]) or control[0] not in {
            pending[1], "checkpoint_created" if pending[1] == "compaction" else pending[1],
        }:
            raise RuntimeError("source-cut-frontier-conflict: rebuild 未绑定真实 control boundary")
        payload = json_text(control[3], field="source-cut.control.payload_json")
        if not isinstance(payload, Mapping):
            raise TypeError("source-cut-frontier-conflict: control payload 必须是 object")
        cut_kind = strict_text(pending[5], field="source-cut.canonical_cut_kind")
        if cut_kind == "complete":
            if pending[6] is not None:
                raise RuntimeError("source-cut-frontier-conflict: complete cut 不得携带 canonical anchor")
            at_cut = frozenset(selected.items())
        else:
            if cut_kind not in {"before_canonical", "after_canonical"}:
                raise RuntimeError("source-cut-frontier-conflict: canonical cut kind 非法")
            anchor_item = strict_text(pending[6], field="source-cut.canonical_cut_item_id")
            source_view = strict_text(payload.get("source_view_id"), field="source-cut.source_view_id")
            # cut 锚点属于冻结历史前缀；压缩后未被 Provider 选择的旧 item
            # 仍可成为合法锚点。来源是否保留由其真实注入前沿决定。
            ordinals = {
                strict_text(item_id, field="source-cut.item_id"): strict_non_negative_int(
                    ordinal, field="context_view_items.logical_item_ordinal",
                )
                for item_id, ordinal in connection.execute(
                    "SELECT member.item_id, member.logical_item_ordinal FROM json_each(?) target "
                    "CROSS JOIN context_membership_item_ids member ON member.item_id=target.value "
                    "CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id "
                    "WHERE refs.view_id=? AND member.visible=1 AND member.source_kind='canonical'",
                    (json.dumps(tuple({anchor_item} | {item_id for _, item_id in frontiers.values() if item_id is not None})),
                     source_view),
                ).fetchall()
            }
            if anchor_item not in ordinals:
                raise RuntimeError("source-cut-frontier-conflict: anchor 不属于真实 canonical source view")
            retained = set()
            for ref_id, (kind, item_id) in frontiers.items():
                if kind == "start":
                    retained.add((ref_id, selected[ref_id]))
                    continue
                if item_id not in ordinals:
                    if ref_id in retained_ids:
                        raise RuntimeError("source-cut-frontier-conflict: 来源前沿不属于 canonical source view")
                    # 前一次回退可能已裁去重新投影来源的历史锚点。
                    continue
                # after_canonical 严格位于该 item 之后：inclusive 只保留 anchor
                # 本身，before 则连 anchor 也排除；两者均不能带回其后注入来源。
                if ordinals[item_id] < ordinals[anchor_item]:
                    retained.add((ref_id, selected[ref_id]))
            at_cut = frozenset(retained)
        if not include_rewind_candidates:
            return at_cut, frozenset()
        return frozenset(ref for ref in at_cut if ref[0] in retained_ids), at_cut

    def _context_source_boundary_cut(
        self,
        connection: sqlite3.Connection,
        *,
        reason: str,
        target_view_id: str,
        payload: Mapping[str, object],
    ) -> tuple[str, str | None]:
        """在真实 boundary 事务内冻结 cut，避免后来 admission 改写 target membership。"""
        if reason == "compaction":
            return "complete", None
        source_view = strict_text(payload.get("source_view_id"), field="source-cut.source_view_id")
        anchor_item = strict_optional_text(payload.get("source_item_id"), field="source-cut.anchor_item_id")
        mode = strict_text(payload.get("anchor_mode"), field="source-cut.anchor_mode")
        source_anchor = payload.get("source_anchor")
        source_turn = payload.get("source_turn_id")
        if (mode not in {"before", "inclusive"} or (source_anchor is not None and source_turn is not None)
                or (anchor_item is None) != (source_anchor is None and source_turn is None)):
            raise RuntimeError("source-cut-frontier-conflict: control anchor 声明非法")
        if anchor_item is None:
            parent = connection.execute(
                "SELECT parent_view_id FROM context_views WHERE view_id=?", (target_view_id,),
            ).fetchone()
            if parent != (source_view,):
                raise RuntimeError("source-cut-frontier-conflict: target 脱离 source view")
            return "complete", None
        # 采用 writer 已解析的 Item；历史锚点可以在压缩后的 display membership 内。
        membership = connection.execute(
            "SELECT EXISTS(SELECT 1 FROM context_membership_items member INDEXED BY membership_items_identity "
            "CROSS JOIN context_view_item_blocks refs "
            "ON refs.block_id=member.block_id AND refs.view_id=target.view_id "
            "WHERE member.item_sequence=source.item_sequence AND member.visible=1 AND member.source_kind='canonical') "
            "FROM context_views target CROSS JOIN context_membership_items source INDEXED BY membership_items_identity "
            "ON source.item_sequence=(SELECT item_sequence FROM item_catalog WHERE item_id=?) AND source.visible=1 AND source.source_kind='canonical' "
            "CROSS JOIN context_view_item_blocks source_refs "
            "ON source_refs.block_id=source.block_id AND source_refs.view_id=target.parent_view_id "
            "WHERE target.view_id=? AND target.parent_view_id=? LIMIT 1",
            (anchor_item, target_view_id, source_view),
        ).fetchone()
        if membership != (int(mode == "inclusive"),):
            raise RuntimeError("source-cut-frontier-conflict: target canonical membership 与 anchor mode 不一致")
        return ("before_canonical" if mode == "before" else "after_canonical"), anchor_item

    def _consume_context_epoch_transition(
        self,
        connection: sqlite3.Connection,
        snapshot: ContextAssemblySnapshot,
        checkpoint_ns: str,
        *,
        previous: ContextAssemblySnapshot | None,
    ) -> None:
        binding = snapshot.seal_binding
        if binding is None:
            return
        outcome = connection.execute(
            "SELECT outcome FROM executions WHERE execution_id=?", (snapshot.execution_id,),
        ).fetchone()[0]
        if outcome in {"cancelled", "failed"}:
            raise RuntimeError("cancelled/failed execution 不得确认新的 seal")
        if binding.previous_assembly_id != (None if previous is None else previous.assembly_id):
            raise RuntimeError("context-epoch-transition-conflict: seal predecessor 与同事务最新 assembly 不一致")
        consumed = binding.prefix.consumed_transition
        pending = self._pending_context_epoch_row(connection, checkpoint_ns)
        if pending is None:
            if consumed is not None:
                raise RuntimeError("context-epoch-transition-conflict: seal 携带不存在的 pending transition")
            return
        if consumed is None or not consumed.consumed or (consumed.transition_id, consumed.reason.value) != pending[:2]:
            raise RuntimeError("context-epoch-transition-conflict: 首个 rebuild seal 必须消费精确 pending transition")
        active_branch, _epoch = self._storage._namespace_state(connection, checkpoint_ns)
        row = connection.execute("SELECT branch_id FROM context_views WHERE view_id=?", (pending[2],)).fetchone()
        if row is None or row[0] != active_branch:
            raise RuntimeError("context-epoch-transition-conflict: pending rebuild 已不属于 active view branch")
        cursor = connection.execute(
            "UPDATE context_epoch_transitions SET status='consumed',consumed_assembly_id=?,consumed_at=? "
            "WHERE transition_id=? AND status='pending'", (snapshot.assembly_id, utc_now_text(), pending[0]),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("context-epoch-transition-conflict: pending transition 消费未命中")


__all__ = ["ContextSourceVersionsStorageMixin"]
