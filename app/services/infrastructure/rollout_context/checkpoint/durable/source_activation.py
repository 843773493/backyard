"""assembly seal 事务内校验冻结 activation，并提交 source applied 状态。"""

from __future__ import annotations

import json
import sqlite3
from functools import cache

from app.core.sqlite_state import utc_now_text as _now
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import (
    matches_tool_call_id,
    provider_tool_call_id,
)
from app.services.infrastructure.mcp.extension_catalog import (
    extension_schema_hash,
)
from app.services.infrastructure.rollout_context.checkpoint.durable.context_source_control import (
    _SELECT_COLUMNS,
    _TABLE_NAME,
    _state_from_row,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.tool_definitions import (
    definition_source_values,
    is_tool_definition_source,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)


def _validate_definition_sources(
    connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot,
    previous: ContextAssemblySnapshot | None,
) -> None:
    """与 assembly 同事务校验冻结定义；不创建或更新 CSM 控制行。"""
    # 缓存仅存在于本次事务校验：相同冻结 binding 或原调用不重复查库，
    # activation、资源、revision、owner 与调用身份不同的事实仍分别核验。
    @cache
    def require_definition(activation_snapshot_id: str, resource_id: str, revision: str) -> tuple[str, str]:
        rows = connection.execute(
            "SELECT session_id,thread_id FROM resource_activation_bindings "
            "WHERE activation_snapshot_id=? AND resource_id=? AND revision=? "
            "AND content_hash=? AND resource_kind='mcp_tool_catalog' AND facet='definition' AND availability='available'",
            (activation_snapshot_id, resource_id, revision, revision),
        ).fetchall()
        if len(rows) != 1:
            raise ItemSchemaError("definition-source-conflict: 冻结定义缺失或身份不唯一")
        require_historical_scope(connection, *rows[0], current_owner=(snapshot.session_id, snapshot.thread_id))
        return tuple(rows[0])

    @cache
    def require_discovery(model_call_id: str, owner: tuple[str, str], activation_snapshot_id: str, tool_call_id: str) -> None:
        raw_call_id = provider_tool_call_id(ItemProjectionIdentity(model_call_id=model_call_id), tool_call_id)
        # 只定位本次定义实际引用的调用；逐定义取回全部并行发现会重复查询和解析整批 manifest。
        # raw/scoped 两种载体仍由 domain 规则核对，owner、冻结 activation 与完成事实不变。
        rows = connection.execute(
            "SELECT tool.tool_call_id,item.projection_manifest_json FROM model_calls call "
            "JOIN resource_activation_assembly_bindings activation ON activation.assembly_id=call.assembly_id "
            "JOIN item_catalog item ON json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id')=call.model_call_id "
            "JOIN messages message ON message.jsonl_offset=item.jsonl_offset AND message.jsonl_length=item.jsonl_length "
            "JOIN tool_calls tool ON tool.assistant_message_sequence=message.message_sequence "
            "WHERE call.model_call_id=? AND call.session_id=? AND call.thread_id=? "
            "AND activation.activation_snapshot_id=? AND tool.tool_name='search_tools' AND tool.result_message_sequence IS NOT NULL "
            "AND tool.tool_call_id IN (?,?)",
            (model_call_id, *owner, activation_snapshot_id, raw_call_id, f"{model_call_id}:tool-call:{raw_call_id}"),
        ).fetchall()
        if not any(matches_tool_call_id(
            ItemProjectionIdentity.from_dict(json.loads(manifest)["projection_identity"]), call_id, tool_call_id,
        ) for call_id, manifest in rows):
            raise ItemSchemaError("definition-source-conflict: 原发现调用不属于所指冻结请求")

    assert snapshot.seal_binding is not None
    if any(is_tool_definition_source(source.source_identity) for source in (
        () if snapshot.seal_binding.root is None else snapshot.seal_binding.root.sources
    )):
        raise ItemSchemaError("definition-source-conflict: 外部定义只能作为 tail user 来源")
    current: dict[str, str] = {}
    for value, revision in definition_source_values(snapshot):
        discovered = value.discovered_from
        original_owner = require_definition(discovered.activation_snapshot_id, discovered.resource_id, discovered.revision)
        require_discovery(discovered.model_call_id, original_owner, discovered.activation_snapshot_id, discovered.tool_call_id)
        if value.definition is not None:
            definition = value.definition
            provenance = definition.provenance
            require_definition(provenance.activation_snapshot_id, provenance.resource_id, provenance.revision)
            if (definition.provenance.resource_id != discovered.resource_id
                    or sha256_jcs(definition.resource_payload) != definition.provenance.revision
                    or extension_schema_hash(definition.input_schema) != definition.schema_hash):
                raise ItemSchemaError("definition-source-conflict: 完整定义正文与冻结身份不一致")
        current[discovered.resource_id] = revision
    # typed binding 已保证每个来源只有一条回执；本次事务一次索引，避免逐定义重扫整批。
    receipts = {source.source_id: source for source in snapshot.seal_binding.source_revisions}
    if any(is_tool_definition_source(source_id) and source_id not in current for source_id in receipts):
        raise ItemSchemaError("definition-source-conflict: 活动定义回执缺少真实 selected 来源")
    prior = {value.discovered_from.resource_id: revision for value, revision in definition_source_values(previous)}
    for source_id, revision in current.items():
        applied = receipts.get(source_id)
        required = prior.get(source_id) != revision
        if (applied is not None) != required or (applied is not None and (
            applied.revision != revision or applied.previous_revision != prior.get(source_id)
            or applied.expected_control_revision is not None
        )):
            raise ItemSchemaError("definition-source-conflict: 活动定义 applied 回执与封存前驱不一致")


class ContextSourceActivationMixin:
    def _apply_sealed_context_sources(
        self,
        connection: sqlite3.Connection,
        snapshot: ContextAssemblySnapshot,
        *,
        previous: ContextAssemblySnapshot | None,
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
        _validate_definition_sources(connection, snapshot, previous)
        latest_skill_selections: dict[str, int] | None = None
        selected_source_versions: set[tuple[str | None, str | None]] | None = None
        selected_frames_indexed = False
        for source in binding.source_revisions:
            if is_tool_definition_source(source.source_id):
                continue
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
            # 同一 seal 的前缀不可变，按身份与版本一次索引，避免逐来源重扫历史。
            # root 已命中时不遍历 frame；没有普通来源回执时也不建立索引。
            if selected_source_versions is None:
                selected_source_versions = {
                    (provenance.source_identity, provenance.revision)
                    for provenance in (() if binding.root is None else binding.root.sources)
                }
            identity = (source.source_id, source.revision)
            if identity not in selected_source_versions and not selected_frames_indexed:
                selected_source_versions.update(
                    (ref.source_identity, ref.source_revision)
                    for frame in binding.prefix.state.frames for ref in frame.item_refs
                )
                selected_frames_indexed = True
            if identity not in selected_source_versions:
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
