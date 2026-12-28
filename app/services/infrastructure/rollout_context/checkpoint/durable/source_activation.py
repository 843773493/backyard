"""assembly seal 事务内校验冻结 activation，并提交 source applied 状态。"""

from __future__ import annotations

import sqlite3
from dataclasses import replace

from app.core.sqlite_state import utc_now_text as _now
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.errors import ItemSchemaError
from app.services.infrastructure.rollout_context.assembly.replay_retention import (
    CLOSED_UNSENT_REQUEST,
)
from app.services.infrastructure.rollout_context.checkpoint.durable.context_source_control import (
    _SELECT_COLUMNS,
    _TABLE_NAME,
    _state_from_row,
)


class ContextSourceActivationMixin:
    def discard_unconfirmed_sources(
        self, connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot,
    ) -> None:
        """关闭确定未发送的最后一次采用，只撤销其可见基准，保留后来的观察与模式。"""
        binding = snapshot.seal_binding
        if binding is None or not binding.source_revisions:
            return
        if not connection.in_transaction:
            raise RuntimeError("关闭未发送来源需要原派发事务")
        if not connection.execute(
            "SELECT 1 FROM context_assemblies assembly WHERE assembly.assembly_id=? "
            "AND assembly.session_id=? AND assembly.thread_id=? "
            f"AND ({CLOSED_UNSENT_REQUEST}) AND NOT EXISTS ("
            "SELECT 1 FROM context_assemblies newer WHERE newer.seal_sequence>assembly.seal_sequence "
            "AND newer.snapshot_selection_policy<>'derived_request' AND newer.session_id=assembly.session_id "
            "AND newer.thread_id=assembly.thread_id)",
            (snapshot.assembly_id, snapshot.session_id, snapshot.thread_id),
        ).fetchone():
            raise RuntimeError("context-source-seal-conflict: 仅能撤销已确认未发的末次来源应用")
        for source in binding.source_revisions:
            cursor = connection.execute(
                f"UPDATE {_TABLE_NAME} SET latest_visible_committed_revision=?, "
                "latest_visible_selection_sequence=CASE WHEN ? IS NULL THEN 0 ELSE latest_visible_selection_sequence END, "
                "state_revision=state_revision+1, updated_at=? "
                "WHERE session_id=? AND thread_id=? AND source_id=? AND latest_visible_committed_revision=?",
                (source.previous_revision, source.previous_revision, _now(), snapshot.session_id, snapshot.thread_id,
                 source.source_id, source.revision),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("context-source-seal-conflict: 未发送来源的应用已变化: " + source.source_id)

    def _apply_sealed_context_sources(
        self,
        connection: sqlite3.Connection,
        snapshot: ContextAssemblySnapshot,
        *,
        previous: ContextAssemblySnapshot | None,
        deferred_observations: frozenset[str],
    ) -> None:
        """由唯一 assembly_sealed 事务确认 source-applied 与 prefix predecessor。

        ToolSet/PrefixEpoch 的 applied 真值就是不可变 assembly binding；这里
        不另建可改写的状态表。source 控制行只在同一事务内按 from revision
        推进可见基准，失败由调用方回滚整个 assembly。
        """
        binding = snapshot.seal_binding
        if binding is None:
            return
        previous_id = previous.assembly_id if previous is not None else None
        if binding.previous_assembly_id != previous_id:
            raise RuntimeError(
                "context-seal-predecessor-conflict: applied assembly 已变化，拒绝半提交"
            )
        if previous is not None and previous.seal_binding is None:
            raise ItemSchemaError(
                "context-seal-binding-required: 既有 assembly 缺少 applied epoch binding"
            )
        # imported predecessor 仍参与同一事务的历史 frontier CAS，但不冒充
        # 目标已 applied 的 epoch；目标首次请求必须独立从 ordinal 1 开始。
        if previous is not None and (previous.session_id, previous.thread_id) == (
            snapshot.session_id, snapshot.thread_id,
        ):
            previous_binding = previous.seal_binding
            previous_epoch = previous_binding.prefix.state.epoch
            current_epoch = binding.prefix.state.epoch
            if current_epoch.ordinal == previous_epoch.ordinal:
                if (
                    current_epoch != previous_epoch
                    or binding.prefix.parent != previous_binding.prefix.state.parent
                    or binding.root != previous_binding.root
                    or binding.prefix.state.provider_profile != previous_binding.prefix.state.provider_profile
                    or binding.prefix.state.tool_compatibility_key != previous_binding.prefix.state.tool_compatibility_key
                ):
                    raise ItemSchemaError("context-seal-epoch-conflict: 同 epoch applied binding 被重写")
            elif current_epoch.ordinal != previous_epoch.ordinal + 1:
                raise ItemSchemaError("context-seal-epoch-conflict: rebuild ordinal 必须连续")
        elif binding.prefix.state.epoch.ordinal != 1 or binding.prefix.parent is not None:
            raise ItemSchemaError("context-seal-epoch-conflict: 首个 assembly 必须是 initial epoch")
        latest_skill_selections: dict[str, int] | None = None
        inherited_count = len(previous_binding.prefix.state.frames) if (
            previous is not None and (snapshot.session_id, snapshot.thread_id) == (previous.session_id, previous.thread_id)
            and current_epoch == previous_epoch
        ) else 0
        selected_updates, effective_versions = set(), {}
        if binding.source_revisions:
            if inherited_count:
                selected_updates = {
                    (ref.ref_id, ref.source_identity, ref.source_revision)
                    for frame in binding.prefix.state.frames[inherited_count:] for ref in frame.item_refs
                }
            else:
                # 新 epoch 以完整 root 和有序尾部定义当前有效版本，包括继承的原应用位置。
                if binding.root is not None:
                    effective_versions.update((ref.source_identity, ref.revision) for ref in binding.root.sources)
                effective_versions.update(
                    (ref.source_identity, ref.source_revision)
                    for frame in binding.prefix.state.frames if frame.role == "user"
                    for ref in frame.item_refs if ref.ref_type == "source_item" and ref.source_identity is not None
                )
        for source in binding.source_revisions:
            row = connection.execute(
                f"SELECT {_SELECT_COLUMNS} FROM {_TABLE_NAME} "
                "WHERE session_id = ? AND thread_id = ? AND source_id = ?",
                (snapshot.session_id, snapshot.thread_id, source.source_id),
            ).fetchone()
            if row is None:
                raise RuntimeError(
                    "context-source-seal-conflict: source 未由 owner 登记: " + source.source_id
                )
            stored = _state_from_row(tuple(row))
            consumed_transition = binding.prefix.consumed_transition
            rebuilding_source = consumed_transition is not None and source.decision_id.startswith("source-rebuild:")
            if stored.source_kind == "skill":
                name = stored.name.strip()
                if latest_skill_selections is None:
                    # 本事务只推进 applied/CAS，不修改名称和选择次序；首次需要时建索引，
                    # 避免每个 Skill 重读并解析全部 sibling。无 Skill 回执时不查询。
                    latest_skill_selections = {}
                    siblings = connection.execute(
                        f"SELECT {_SELECT_COLUMNS} FROM {_TABLE_NAME} "
                        "WHERE session_id=? AND thread_id=? AND source_kind='skill'",
                        (snapshot.session_id, snapshot.thread_id),
                    ).fetchall()
                    for value in map(_state_from_row, siblings):
                        sibling_name = value.name.strip()
                        latest_skill_selections[sibling_name] = max(
                            latest_skill_selections.get(sibling_name, 0), value.selection_sequence,
                        )
                        # 保留原首个冲突的短路：不先解析原本不会读取的后续损坏行。
                        if sibling_name == name and value.selection_sequence > stored.selection_sequence:
                            break
                if latest_skill_selections.get(name, 0) > stored.selection_sequence:
                    raise ItemSchemaError("skill-selection-conflict: 待封存来源已被同名新选择取代")
                if consumed_transition is not None and rebuilding_source and stored.selection_sequence > 0 and source.decision_id != (
                    f"source-rebuild:{consumed_transition.transition_id}:{source.source_id}:{stored.selection_sequence}"
                ):
                    raise ItemSchemaError("skill-selection-conflict: rebuild 选择次序与封存来源不一致")
                if not rebuilding_source and stored.selection_sequence > 0 and (
                    not any(source.decision_id.startswith(
                        f"source-update:{source.source_id}:{source.revision}:{kind}:{stored.selection_sequence}:"
                    ) for kind in ("activation", "delta", "rebuild"))
                ):
                    raise ItemSchemaError("skill-selection-conflict: 选择次序与封存来源 item 不一致")
            if source.source_id in deferred_observations:
                # 只允许从紧邻的已采用前驱接续。先提交本次观察，再走原 seal 的精确 CAS。
                if (rebuilding_source or stored.tracking_status != "tracked"
                        or stored.latest_revision != stored.latest_visible_committed_revision
                        or stored.latest_visible_committed_revision != source.previous_revision
                        or stored.state_revision + 1 != source.expected_control_revision):
                    raise RuntimeError("context-source-seal-conflict: 在途观察的来源前驱已变化: " + source.source_id)
                stored = self._write_context_source_control_transaction(
                    connection, replace(stored, latest_revision=source.revision), stored,
                )
            if rebuilding_source and source.expected_control_revision is None:
                raise ItemSchemaError(
                    "context-source-seal-conflict: rebuild 缺少冻结 control CAS"
                )
            if (
                stored.latest_visible_committed_revision != source.previous_revision
                or (source.expected_control_revision is not None and stored.state_revision != source.expected_control_revision)
                or (not rebuilding_source and stored.latest_revision != source.revision)
            ):
                raise RuntimeError(
                    "context-source-seal-conflict: observed/applied revision 已变化: "
                    + source.source_id
                )
            selected = (
                (source.decision_id, source.source_id, source.revision) in selected_updates if inherited_count
                else effective_versions.get(source.source_id) == source.revision
            )
            if not selected:
                raise ItemSchemaError(
                    "context-source-seal-conflict: applied source 没有真实 selected frame: "
                    + source.source_id
                )
            cursor = connection.execute(
                f"UPDATE {_TABLE_NAME} SET latest_visible_committed_revision = ?, latest_revision = ?, "
                "latest_visible_selection_sequence = selection_sequence, "
                "state_revision = state_revision + 1, updated_at = ? "
                "WHERE session_id = ? AND thread_id = ? AND source_id = ? "
                "AND state_revision = ?",
                (
                    source.revision, source.revision if rebuilding_source else stored.latest_revision,
                    _now(), snapshot.session_id, snapshot.thread_id,
                    source.source_id, stored.state_revision,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("context-source-seal-conflict: source applied CAS 未命中")
