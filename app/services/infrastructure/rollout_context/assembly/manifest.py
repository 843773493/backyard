"""sealed assembly manifest 的纯边界校验。"""

from __future__ import annotations

import json
import sqlite3
from typing import Literal, NamedTuple

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.selection import (
    AdoptedSelection,
    ContextSelectionEntry,
    explicit_entries,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    optional_detail_ref_key,
)
from app.services.infrastructure.rollout_context.assembly.detail_registry import (
    validate_assembly_details,
)
from app.services.infrastructure.rollout_context.assembly.plans.types import (
    ContextPlanAdoption,
    ContextPlanRegistration,
)
from app.services.infrastructure.rollout_context.assembly.selection_ranges import (
    SelectionLayout,
    SelectionPage,
    bind_ranges,
    publish_ranges,
    selection_page,
)
from app.services.infrastructure.rollout_context.assembly.validation import (
    exact_row,
    optional_text,
    required_text,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    DetailRecord,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text as _json,
)

_CONTRIBUTION_COLUMNS = (
    "contribution_ordinal,contribution_id,source_kind,source_revision,content_hash,content_length,"
    "request_only,contribution_kind,visibility,protection,binding_manifest_json"
)
_SELECTION_COLUMNS = (
    "plan_ordinal,ref_type,ref_id,ref_thread_id,included,source_revision,content_length,content_hash,"
    "visibility,protection,availability,base_delta_role,detail_ref,contribution_id,"
    "source_cut_position_kind,source_cut_item_id,ref_item_sequence"
)


def _canonical_locator(position: int, ref: ContextRef) -> tuple[object, ...]:
    return (
        position, ref.ref_type, ref.ref_id, ref.thread_id, 1,
        ref.source_revision, ref.content_length, ref.content_hash, ref.visibility,
        ref.protection, ref.availability, ref.base_delta_role, None, None, None, None, ref.item_sequence,
    )


def _selection_locator(
    entry: ContextSelectionEntry, source_frontiers: dict[str, tuple[str, str | None]],
) -> tuple[object, ...]:
    ref = entry.ref
    return (
        entry.plan_ordinal, ref.ref_type, ref.ref_id, ref.thread_id, int(entry.included),
        entry.source_revision, entry.content_length, entry.content_hash, entry.visibility,
        entry.protection, entry.availability, entry.base_delta_role, optional_detail_ref_key(entry.detail_ref),
        entry.contribution_id,
        *(source_frontiers.get(ref.ref_id, (None, None)) if ref.ref_type == "request_only" else (None, None)),
        ref.item_sequence if ref.ref_type == "canonical_item" else None,
    )


def _selection_rows(
    selection: AdoptedSelection | tuple[ContextSelectionEntry, ...],
    source_frontiers: dict[str, tuple[str, str | None]],
) -> tuple[tuple[object, ...], ...]:
    # 普通采用已证明所有 canonical 都选入，来源仍按实际 ordinal 穿插，工具排在 refs 之后。
    rows: list[tuple[object, ...]] = [()] * len(selection)
    if isinstance(selection, AdoptedSelection):
        for position, ref in enumerate(selection.refs):
            if ref.ref_type == "canonical_item":
                rows[position] = _canonical_locator(position, ref)
    for entry in explicit_entries(selection):
        rows[entry.plan_ordinal] = _selection_locator(entry, source_frontiers)
    return tuple(rows)


def _frozen_source_refs(
    snapshot: ContextAssemblySnapshot, *,
    tracking_by_contribution: dict[str, Literal["tracked", "untracked"]] | None = None,
) -> tuple[dict[str, tuple[str, str]], frozenset[str]]:
    """只冻结实时来源 cut；候选正文由独立的 canonical provenance 审计。"""
    binding = snapshot.seal_binding
    if binding is None or snapshot.selection_policy == "derived_request":
        return {}, frozenset()
    contributions = {source.contribution_id: source for source in snapshot.contributions}
    selected_sources = {
        entry.ref.ref_id: ((source.source_binding.source_ref, source.source_revision), source)
        for entry in explicit_entries(snapshot.selection)
        if entry.included and entry.ref.ref_type == "request_only"
        and entry.availability == "available"
        and (source := contributions.get(entry.contribution_id)) is not None
        and source.source_binding is not None
    }
    selected = {
        ref_id: identity for ref_id, (identity, _) in selected_sources.items()
    }
    # root 的身份、类别与完整 prompt 共同确定候选；一次索引避免逐 root 扫全部 selection。
    root_refs: dict[tuple[str, str, str], list[str]] = {}
    for ref_id, (identity, source) in selected_sources.items():
        if source.contribution_kind == "prompt" and source.root_placement == "root_eligible":
            root_refs.setdefault((*identity, source.source_kind), []).append(ref_id)
    sources: dict[str, tuple[str, str]] = {}
    roots = set()
    root = binding.root
    for index, provenance in enumerate(() if root is None else root.sources):
        # A→B→A 的通知可复用内容版本；root 只对应完整 prompt，不对应 notice。
        matches = root_refs.get((provenance.source_identity, provenance.revision, provenance.source_kind), ())
        if len(matches) != 1:
            raise RuntimeError("source-cut-frontier-conflict: root 缺少唯一冻结 source selection")
        roots.add(matches[0])
        sources[matches[0]] = selected[matches[0]]
        if tracking_by_contribution is not None and root is not None and root.source_tracking:
            tracking_by_contribution[selected_sources[matches[0]][1].contribution_id] = root.source_tracking[index]
    for frame in binding.prefix.state.source_frames:
        for ref in frame.item_refs:
            if frame.role == "system":
                continue
            identity = (ref.source_identity, ref.source_revision)
            if frame.role != "user" or selected.get(ref.ref_id) != identity or ref.ref_id in sources:
                raise RuntimeError("source-cut-frontier-conflict: source frame 与冻结 selection 不一致")
            sources[ref.ref_id] = selected[ref.ref_id]
            if tracking_by_contribution is not None and ref.source_tracking_at_seal is not None:
                tracking_by_contribution[selected_sources[ref.ref_id][1].contribution_id] = ref.source_tracking_at_seal
    if set(sources) != set(selected):
        raise RuntimeError("source-cut-frontier-conflict: 存在没有真实注入的 source selection")
    # 不同来源之间的 root 排序可以改变，但同一来源的历次 revision
    # 必须保持 selection 中的真实注入顺序，供只恢复控制态的读者使用。
    last_selection_position = {}
    selection_positions = {ref_id: position for position, ref_id in enumerate(selected)}
    for ref_id, (source_id, _) in sources.items():
        position = selection_positions[ref_id]
        if position <= last_selection_position.get(source_id, -1):
            raise RuntimeError("source-cut-frontier-conflict: 同一来源的 selection 顺序与冻结请求不一致")
        last_selection_position[source_id] = position
    return sources, frozenset(roots)


def _contribution_rows(
    snapshot: ContextAssemblySnapshot, tracking: dict[str, Literal["tracked", "untracked"]],
) -> tuple[tuple[object, ...], ...]:
    rows = []
    for source in snapshot.contributions:
        manifest = source.binding_manifest()
        if (status := tracking.get(source.contribution_id)) is not None:
            manifest["source_tracking_at_seal"] = status
        rows.append((
            source.contribution_ordinal, source.contribution_id, source.source_kind, source.source_revision,
            source.content_hash, source.content_length, int(source.request_only), source.contribution_kind,
            source.visibility, source.protection, _json(manifest),
        ))
    return tuple(rows)


class _FrozenSelection(NamedTuple):
    sources: dict[str, tuple[str, str]]
    contributions: tuple[tuple[object, ...], ...]
    rows: tuple[tuple[object, ...], ...]
    layout: SelectionLayout | None = None


def _manifest_rows(
    selection: AdoptedSelection | tuple[ContextSelectionEntry, ...],
    frontiers: dict[str, tuple[str, str | None]], layout: SelectionLayout | None,
) -> tuple[tuple[object, ...], ...]:
    if layout is None:
        return _selection_rows(selection, frontiers)
    rows = [_canonical_locator(i, layout.index.refs[i]) for i in layout.exceptions]
    rows.extend(_selection_locator(entry, frontiers) for entry in explicit_entries(selection))
    rows.sort(key=lambda row: row[0])
    return tuple(rows)


def _check_selection(
    connection: sqlite3.Connection, assembly_id: str,
    expected: tuple[tuple[object, ...], ...], layout: SelectionLayout | None,
) -> None:
    field = f"context assembly selection manifest: {assembly_id}"
    table = "context_assembly_selections"
    if layout is not None:
        table = "context_assembly_explicit_selections"
        actual = tuple(connection.execute(
            "SELECT r.plan_ordinal,r.context_start,r.member_count,r.run_length,r.gap_length FROM context_assembly_ranges r "
            "WHERE r.seal_sequence=(SELECT seal_sequence FROM context_assemblies WHERE assembly_id=? AND snapshot_view_id=?) "
            "ORDER BY r.plan_ordinal", (assembly_id, layout.page.view_id),
        ))
        exact_row(actual, layout.ranges, field=field)
        root = connection.execute(
            "SELECT directory,prefix_end,max_span,selected_count FROM context_range_roots JOIN context_assemblies USING(seal_sequence) "
            "WHERE assembly_id=?", (assembly_id,),
        ).fetchone()
        if root != layout.root:
            raise RuntimeError(f"{field} 冻结选段目录发生变化")
        if selection_page(connection, layout.page.view_id) != layout.page:
            raise RuntimeError(f"{field} 冻结页发生变化")
    rows = tuple(connection.execute(
        f"SELECT {_SELECTION_COLUMNS} FROM {table} WHERE assembly_id=? ORDER BY plan_ordinal", (assembly_id,),
    ))
    exact_row(rows, expected, field=field)


class ContextAssemblyManifestMixin:
    """只验证 sealed assembly 的派生 SQLite manifest。"""

    @staticmethod
    def _read_source_cut_frontiers(
        connection: sqlite3.Connection, assembly_id: str, *, require_prefix: bool = False,
    ) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str | None]]]:
        """用同一封存事务写入的来源索引恢复控制坐标，完整快照留给显式审计。"""
        owner = connection.execute(
            "SELECT assembly.session_id,assembly.thread_id,assembly.status,assembly.replay_retired_at,"
            "assembly.retired_plan_creation_key,plan.plan_state,plan.assembly_id "
            "FROM context_assemblies assembly LEFT JOIN context_plans plan "
            "ON plan.session_id=assembly.session_id AND plan.thread_id=assembly.thread_id AND plan.plan_id=assembly.plan_id "
            "WHERE assembly.assembly_id=?", (assembly_id,),
        ).fetchone()
        if owner is None:
            raise KeyError(f"context assembly 不存在: {assembly_id}")
        require_historical_scope(connection, *owner[:2])
        registered = owner[3:5] == (None, None) and owner[5:] == ("sealed", assembly_id)
        retired = owner[3] is not None and owner[4] is not None and owner[5:] == (None, None)
        if owner[2] not in {"sealed", "terminal"} or not (registered or retired):
            raise RuntimeError("source-cut-frontier-conflict: predecessor 尚未封存")
        sources, frontiers = {}, {}
        # 两个视图都限定到同一封存。仅用列相等连接，SQLite 会先物化整个 Thread 的贡献记录。
        rows = connection.execute(
            "SELECT selected.plan_ordinal,selected.ref_id,selected.ref_thread_id,selected.source_revision,selected.contribution_id,"
            "contribution.contribution_id,contribution.source_revision,"
            "json_extract(contribution.binding_manifest_json,'$.source_binding.source_ref'),"
            "selected.source_cut_position_kind,selected.source_cut_item_id "
            "FROM context_assembly_explicit_selections selected "
            "LEFT JOIN context_assembly_contributions contribution ON contribution.assembly_id=:assembly_id "
            "AND contribution.contribution_id=selected.contribution_id "
            "WHERE selected.assembly_id=:assembly_id AND selected.ref_type='request_only' AND selected.included=1 "
            "AND selected.availability='available' ORDER BY selected.plan_ordinal",
            {"assembly_id": assembly_id},
        )
        for row in rows:
            (_, ref_id, thread_id, revision, contribution_id, bound_contribution,
             bound_revision, source_id, kind, item_id) = row
            exact_row((thread_id, bound_contribution), (owner[1], contribution_id),
                      field="source-cut predecessor source")
            if source_id is None:
                exact_row((kind, item_id), (None, None), field="source-cut unbound source")
                continue
            exact_row((bound_revision,), (revision,), field="source-cut predecessor revision")
            if kind is None and item_id is None and not require_prefix:
                continue
            item_id = optional_text(item_id, field="source-cut.source_cut_item_id")
            if kind not in {"start", "after_canonical"} or (kind == "start") != (item_id is None):
                raise RuntimeError("source-cut-frontier-conflict: predecessor 来源位置字段不一致")
            sources[ref_id] = (required_text(source_id, field="source-cut.source_id"),
                               required_text(revision, field="source-cut.source_revision"))
            frontiers[ref_id] = (kind, item_id)
        return sources, frontiers

    def _context_source_cut_frontiers(
        self,
        connection: sqlite3.Connection,
        snapshot: ContextAssemblySnapshot,
        *,
        checkpoint_ns: str,
        sources: dict[str, tuple[str, str]], roots: frozenset[str],
        inherited: SelectionLayout | None, predecessor: ContextAssemblySnapshot | None,
    ) -> dict[str, tuple[str, str | None]]:
        """seal 冻结 source 与 canonical 输入边界；恢复只核验已写的同行字段。

        root 是 wire 排版，不代表来源先于用户激活。新来源绑定本次冻结的
        canonical 输入前沿；已有精确 ref/revision 和提升 root 的精确 revision
        继承已封存 selection 的语义位置，绝不按 source ordinal 重定位。
        """
        # 在贡献写入之后核验前驱。只有同事务内身份相同的来源切点可复用该次读取。
        previous_sources: dict[str, tuple[str, str]] = {}
        previous_frontiers: dict[str, tuple[str, str | None]] = {}
        if predecessor is not None:
            previous_sources, previous_frontiers = self._read_source_cut_frontiers(connection, predecessor.assembly_id)
            _check_selection(
                connection, predecessor.assembly_id,
                _manifest_rows(predecessor.selection, previous_frontiers, inherited), inherited,
            )
        if not sources:
            return {}
        binding = snapshot.seal_binding
        predecessor_id = binding.previous_assembly_id
        transition = binding.prefix.consumed_transition
        if transition is not None and transition.reason.value in {"rewind", "compaction"}:
            header = connection.execute(
                "SELECT header.source_assembly_id FROM context_epoch_transitions AS transition "
                "JOIN checkpoint_context_source_snapshots AS header "
                "ON header.checkpoint_id = transition.source_checkpoint_id "
                "AND header.checkpoint_ns = transition.checkpoint_ns "
                "WHERE transition.transition_id = ? AND transition.checkpoint_ns = ? "
                "AND header.session_id = ? AND header.thread_id = ?",
                (transition.transition_id, checkpoint_ns, snapshot.session_id, snapshot.thread_id),
            ).fetchone()
            if header is None:
                raise RuntimeError("source-cut-frontier-conflict: rebuild 缺少精确 checkpoint source selection")
            predecessor_id = optional_text(header[0], field="source-cut.source_assembly_id")
            if predecessor_id is None:
                previous_sources, previous_frontiers = {}, {}
        if predecessor_id is None and transition is None and snapshot.selection_policy != "derived_request":
            # 首次采用没有可复用的请求快照。原切点的来源位置仍由冻结选集证明。
            predecessor_id = self._latest_context_assembly_id_connection(
                connection, snapshot.session_id, snapshot.thread_id, checkpoint_ns=checkpoint_ns,
                excluding_assembly_id=snapshot.assembly_id, include_retired=True,
            )
            if predecessor_id is None:
                with self.open_shared_source_cut(snapshot.session_id, snapshot.thread_id) as shared:
                    if shared is not None:
                        frozen, assembly_id = shared
                        previous_sources, previous_frontiers = self._read_source_cut_frontiers(
                            frozen.connection, assembly_id,
                        )
        if predecessor_id is not None and (predecessor is None or predecessor.assembly_id != predecessor_id):
            previous_sources, previous_frontiers = self._read_source_cut_frontiers(connection, predecessor_id)
        if (inherited is not None and predecessor_id == inherited.assembly_id and transition is None
                and all(previous_sources.get(ref) == identity for ref, identity in sources.items())):
            return {ref: previous_frontiers[ref] for ref in sources}
        selection = snapshot.selection
        selected_refs = selection.refs if isinstance(selection, AdoptedSelection) else (
            entry.ref for entry in selection if entry.included
        )
        local = selection.local_index if isinstance(selection, AdoptedSelection) else None
        canonical_ids = set(local.positions) if local is not None else {
            ref.ref_id for ref in selected_refs
            if ref.ref_type == "canonical_item" and ref.thread_id == snapshot.thread_id
        }
        admission_root = None
        if snapshot.turn_id is not None:
            admission_root = connection.execute(
                "SELECT turn.root_input_item_id FROM turn_records AS turn CROSS JOIN item_catalog AS item "
                "ON item.item_id=turn.root_input_item_id AND item.turn_id=turn.turn_id "
                "AND item.semantic_kind IN ('user_input','task_input') AND item.turn_scope='turn_root' "
                "WHERE turn.session_id=? AND turn.thread_id=? AND turn.turn_id=?",
                (snapshot.session_id, snapshot.thread_id, snapshot.turn_id),
            ).fetchone()
            if admission_root is None:
                raise RuntimeError("source-cut-frontier-conflict: 来源 freeze 缺少当前 Turn 的可见 canonical admission root")
        # 冻结视图的块目录只取一次。仍按选集和 admission root 反查成员，避免逐项遍历共享页。
        ids = canonical_ids if admission_root is None else canonical_ids | {admission_root[0]}
        view_rows = connection.execute(
            "SELECT item.item_id,member.source_kind FROM json_each(?) selected "
            "CROSS JOIN item_catalog item ON item.item_id=selected.value "
            "CROSS JOIN context_membership_items member INDEXED BY membership_items_identity ON member.item_sequence=item.item_sequence "
            "WHERE member.visible=1 AND member.block_id IN ("
            "SELECT block_id FROM context_view_item_blocks WHERE view_id=?) "
            "ORDER BY member.logical_item_ordinal",
            (_json(sorted(ids)), snapshot.active_view_id),
        ).fetchall()
        visible = {required_text(row[0], field="source-cut.item_id") for row in view_rows}
        applied_inputs = tuple(item_id for (item_id,) in connection.execute(
            "SELECT 'item-'||composer_message_id FROM execution_queue "
            "WHERE composer_assembly_id=? ORDER BY queue_position,composer_received_commit_id", (snapshot.assembly_id,),
        ))
        pending_ids = canonical_ids - visible - set(applied_inputs)
        shared_ids = self._storage.shared_fork_context_ids(
            *current_scope(connection), item_ids=pending_ids,
        ) if pending_ids else ()
        for item_id in pending_ids.difference(shared_ids):
            pending = connection.execute(
                "SELECT semantic_kind, turn_scope, turn_id FROM item_catalog WHERE item_id = ?",
                (item_id,),
            ).fetchone()
            # pending notice 是显式下一次请求输入，未消费时尚无 history
            # membership；它不能替代来源位置的 canonical Turn 输入锚点。
            if pending != ("runtime_notice", "pending_next_turn", None):
                raise RuntimeError("source-cut-frontier-conflict: 冻结 canonical selection 缺少真实 view membership")
        canonical = [*shared_ids, *(
            required_text(item_id, field="source-cut.item_id")
            for item_id, source_kind in view_rows
            if item_id in canonical_ids and source_kind == "canonical"
        )]
        if admission_root is not None and (admission_root[0], "canonical") not in view_rows:
            raise RuntimeError("source-cut-frontier-conflict: 来源 freeze 缺少当前 Turn 的可见 canonical admission root")
        canonical.extend(item_id for item_id in applied_inputs if item_id not in visible)
        new_frontier = ("after_canonical", canonical[-1]) if canonical else ("start", None)
        # root 提升按原来源版本继承前沿；保留全部候选以继续拒绝歧义，不重复扫描前驱。
        previous_refs: dict[tuple[str, str], list[str]] = {}
        for previous_ref, identity in previous_sources.items():
            previous_refs.setdefault(identity, []).append(previous_ref)
        frontiers = {}
        for ref_id, identity in sources.items():
            if previous_sources.get(ref_id) == identity:
                frontiers[ref_id] = previous_frontiers[ref_id]
                continue
            promoted = previous_refs.get(identity, ()) if ref_id in roots else ()
            if len(promoted) > 1:
                raise RuntimeError("source-cut-frontier-conflict: root revision 对应多个冻结来源 ref")
            frontiers[ref_id] = previous_frontiers[promoted[0]] if promoted else new_frontier
        return frontiers

    def _write_context_assembly_manifest(
        self, connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot,
        *, checkpoint_ns: str, predecessor: ContextAssemblySnapshot | None,
        page: SelectionPage | None, inherited: SelectionLayout | None,
    ) -> _FrozenSelection:
        """本次写入的选集留到提交前复核，不能用待核验的来源位置重算期望值。"""
        if not connection.in_transaction:
            raise RuntimeError("context assembly manifest 写入需要活动事务")
        tracking_by_contribution: dict[str, Literal["tracked", "untracked"]] = {}
        sources, roots = _frozen_source_refs(snapshot, tracking_by_contribution=tracking_by_contribution)
        contributions = _contribution_rows(snapshot, tracking_by_contribution)
        connection.executemany(
            f"INSERT INTO context_assembly_contributions(assembly_id,{_CONTRIBUTION_COLUMNS}) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ((snapshot.assembly_id, *row) for row in contributions),
        )

        selection = snapshot.selection
        source_frontiers = self._context_source_cut_frontiers(
            connection, snapshot, checkpoint_ns=checkpoint_ns, sources=sources, roots=roots,
            inherited=inherited, predecessor=predecessor,
        )
        layout = bind_ranges(connection, snapshot, page, inherited, {
            item_id for _, item_id in source_frontiers.values() if item_id is not None
        })
        rows = _manifest_rows(selection, source_frontiers, layout)
        connection.executemany(
            f"INSERT INTO context_assembly_selections(assembly_id,{_SELECTION_COLUMNS}) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ((snapshot.assembly_id, *row) for row in rows),
        )
        if layout is not None:
            layout = publish_ranges(connection, layout, snapshot.seal_binding.previous_assembly_id)
        return _FrozenSelection(sources, contributions, rows, layout)

    def _validate_context_assembly_manifest(
        self,
        connection: sqlite3.Connection,
        snapshot: ContextAssemblySnapshot,
        *,
        registration: ContextPlanRegistration | ContextPlanAdoption,
        header_detail_ref: str | None = None,
        frozen: _FrozenSelection | None = None,
        prepared_details: dict[DetailRef, DetailRecord] | None = None,
        checkpoint_ns: str = "",
    ) -> None:
        """核对冻结清单与实际读取所需的 selection 和 contribution 索引。"""
        # plan registry 是来源的唯一 owner，同时核验 refs/contributions/tools
        # 和已封存 snapshot 的 hash；本层不读取 draft 或重新解释 omitted 正文。
        if (registration.session_id, registration.thread_id) != (
            snapshot.session_id, snapshot.thread_id,
        ):
            raise RuntimeError("source-mismatch: context assembly 与 plan registry owner 不一致")
        if registration.plan_state != "sealed":
            raise RuntimeError(
                "source-mismatch: context assembly 的 plan 尚未 sealed: "
                f"{snapshot.plan_id}"
            )
        if registration.assembly_id != snapshot.assembly_id:
            raise RuntimeError(
                "source-mismatch: context assembly 与 plan registry binding 不一致: "
                f"{snapshot.plan_id}/{snapshot.assembly_id}"
            )

        actual_sources, source_frontiers = self._read_source_cut_frontiers(connection, snapshot.assembly_id)
        contribution_rows = tuple(connection.execute(
            f"SELECT {_CONTRIBUTION_COLUMNS} FROM context_assembly_contributions "
            "WHERE assembly_id=? ORDER BY contribution_ordinal", (snapshot.assembly_id,),
        ))
        if frozen is None:
            # 冷读只承认原封存的位置。历史派发未记录跟踪状态时，不能按当前状态补写。
            tracking: dict[str, Literal["tracked", "untracked"]] = {}
            sources, _ = _frozen_source_refs(snapshot, tracking_by_contribution=tracking)
            for row in contribution_rows:
                if "source_tracking_at_seal" not in json.loads(row[-1]):
                    tracking.pop(row[1], None)
            frozen = _FrozenSelection(
                sources, _contribution_rows(snapshot, tracking), _selection_rows(snapshot.selection, source_frontiers),
            )
        exact_row(tuple(sorted(actual_sources.items())), tuple(sorted(frozen.sources.items())),
                  field="context assembly frozen sources")
        exact_row(contribution_rows, frozen.contributions, field=f"context assembly contribution manifest: {snapshot.assembly_id}")

        _check_selection(connection, snapshot.assembly_id, frozen.rows, frozen.layout)
        validate_assembly_details(
            connection, snapshot, checkpoint_ns, header_detail_ref, prepared_details,
        )


__all__ = ["ContextAssemblyManifestMixin"]
