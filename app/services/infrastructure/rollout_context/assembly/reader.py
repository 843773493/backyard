"""sealed assembly snapshot 的读取 owner。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from threading import Lock
from typing import TYPE_CHECKING, NamedTuple

from cachetools import LRUCache

from app.abstractions.session_context import SessionContextAssemblySummary
from app.core.execution_admission_context import current_execution_admission
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import CONTEXT_MANIFEST_VERSION
from app.domain.itemized.runtime_wakeup import RuntimeInputConsumption
from app.domain.session_catalog import SharedForkSegment
from app.services.infrastructure.rollout_context.assembly.content_store import (
    ASSEMBLY_HEADER_FIELDS,
    expand_adopted_selection,
    read_snapshot_manifest,
    restore_snapshot,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_from_key,
    optional_detail_ref_key,
)
from app.services.infrastructure.rollout_context.assembly.manifest import (
    _frozen_source_refs,
)
from app.services.infrastructure.rollout_context.assembly.plans.registry import (
    _ValidatedPredecessors,
    read_registration,
)
from app.services.infrastructure.rollout_context.assembly.plans.types import (
    ContextPlanRegistration,
)
from app.services.infrastructure.rollout_context.assembly.replay_retention import (
    CLOSED_UNSENT_REQUEST,
    LOCAL_ASSEMBLY_OR_VISIBLE_IMPORT,
    UNDISPATCHED_CONTROL_REQUEST,
)
from app.services.infrastructure.rollout_context.assembly.validation import (
    exact_row,
    non_negative_int,
    optional_text,
    required_text,
    sealed_model_call_id,
)
from app.services.infrastructure.rollout_context.storage.catalog.context_notices import (
    frozen_assembly_is_visible,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    selected_pages_backwards,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_sequences import (
    ProviderPreflightPrefix,
    ProviderPreflightTail,
    selected_item_assemblies,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    load_committed_storage_commit,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


# 只留最近验证过的不可变封存字节摘要，不缓存正文或数据库授权。
_verified_replays: LRUCache[bytes, bool] = LRUCache(maxsize=128)
_verified_replays_lock = Lock()

def read_committed_assembly_manifest(
    connection: sqlite3.Connection, session_id: str, thread_id: str, *, assembly_id: str,
    validate_replay: bool = False, retiring: bool = False,
) -> dict[str, object]:
    """核对持久封存身份，供只读取原选择或资源绑定的调用方使用。"""
    row = connection.execute(
        "SELECT snapshot_json,replay_retired_at,assembly_id,session_id,thread_id,plan_id,plan_hash,request_hash,"
        "model_call_id,execution_id,turn_id,snapshot_selection_policy,snapshot_view_id "
        "FROM context_assemblies WHERE assembly_id=? AND status IN ('sealed','terminal')",
        (assembly_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"context assembly 缺少封存清单: {assembly_id}")
    raw, retired_at, _, owner_session, owner_thread, *_ = row
    require_historical_scope(connection, owner_session, owner_thread, current_owner=(session_id, thread_id))
    manifest = read_snapshot_manifest(raw)
    header = dict(zip(ASSEMBLY_HEADER_FIELDS, row[2:], strict=True), format_version=CONTEXT_MANIFEST_VERSION, sealed=True)
    header["model_call_id"] = sealed_model_call_id(
        connection, assembly_id=assembly_id, session_id=owner_session, thread_id=owner_thread,
        execution_id=header["execution_id"], latest_call_id=header["model_call_id"],
    )
    if retired_at is not None:
        if "_replay" not in manifest and not header.keys() & manifest.keys():
            return {**header, **manifest}
    elif "_adopted" in manifest and "_replay" not in manifest and header["request_hash"] is None and all(
        manifest.get(key) == value for key, value in header.items()
    ):
        expand_adopted_selection(connection, manifest, retiring=retiring)
        return manifest
    elif "_replay" in manifest and all(manifest.get(key) == value for key, value in header.items()):
        if validate_replay:
            digest = sha256(raw).digest()
            with _verified_replays_lock:
                verified = _verified_replays.get(digest, False)
            if not verified:
                ContextAssemblySnapshot.from_dict(restore_snapshot(connection, manifest.copy())).validate_hashes()
                with _verified_replays_lock:
                    _verified_replays[digest] = True
        return manifest
    raise RuntimeError(f"source-mismatch: context assembly 封存身份不一致: {assembly_id}")


class AppliedSourceVersion(NamedTuple):
    session_id: str
    thread_id: str
    revision: str
    contribution_id: str
    kind: str
    content_hash: str
    after_item_id: str | None
    root_placement: str
    ordinal: int
    rendered_revision: str | None


class ContextAssemblyReaderMixin:
    """只读取已提交 assembly，不读取当前 middleware 或活动选集。"""

    _storage: RolloutStorage

    def runtime_input_consumption(
        self, session_id: str, thread_id: str, *, item_id: str,
        source_id: str, source_revision: str | None = None, model_call_id: str | None = None,
        snapshot: RolloutReadSnapshot | None = None,
    ) -> RuntimeInputConsumption | None:
        """按精确 item 或来源版本查派发证据，候选索引仍须通过原 assembly 校验。"""
        if source_revision is None:
            candidates = selected_item_assemblies(restrict_call=model_call_id is not None)
        else:
            candidates = (
                "SELECT selection.assembly_id FROM context_assembly_contributions contribution "
                "JOIN context_assembly_explicit_selections selection USING(assembly_id,contribution_id) "
                "WHERE selection.included=1 AND selection.ref_type='request_only' AND selection.availability='available' "
                "AND json_extract(contribution.binding_manifest_json,'$.source_binding.source_ref')=:source "
                "AND contribution.source_revision=:revision"
            )
            if model_call_id is not None:
                candidates += " AND selection.assembly_id=(SELECT assembly_id FROM model_calls WHERE model_call_id=:call)"
        with self._storage.read_connection(session_id, thread_id, snapshot=snapshot) as connection:
            call_filter = "AND call.model_call_id=:call " if model_call_id is not None else ""
            row = connection.execute(
                "SELECT assembly.assembly_id,call.model_call_id,call.execution_id,assembly.request_hash,assembly.replay_retired_at FROM context_assemblies assembly "
                "JOIN model_calls call ON call.assembly_id=assembly.assembly_id "
                "AND call.session_id=assembly.session_id AND call.thread_id=assembly.thread_id "
                "AND call.execution_id=assembly.execution_id "
                "WHERE assembly.session_id=:session AND assembly.thread_id=:thread AND call.dispatch_state IN ('dispatched','completed') "
                "AND assembly.status IN ('sealed','terminal') " + call_filter +
                # 先按输入身份定位 selection，再核封存和派发状态；不能逐个历史请求重查同一输入。
                # 保留 assembly/attempt 原序，失败重试可复用同一 assembly，不能只查其最新 call 指针。
                f"AND assembly.snapshot_selection_policy<>'derived_request' AND assembly.assembly_id IN ({candidates}) "
                "ORDER BY assembly.rowid,call.attempt LIMIT 1",
                {"session": session_id, "thread": thread_id, "item": item_id, "call": model_call_id,
                 "source": source_id, "revision": source_revision},
            ).fetchone()
            if row is None:
                return None
            if row[4] is not None:
                # 已退役的请求来源不再复制到正文清单；seal 同事务写入的选择仍是采用证据。
                if source_revision is None:
                    manifest = read_committed_assembly_manifest(connection, session_id, thread_id, assembly_id=row[0])
                    if not any(
                        entry["included"] and entry["ref"]["ref_type"] == "canonical_item"
                        and entry["ref"]["ref_id"] == item_id and entry["ref"]["thread_id"] == thread_id
                        for entry in manifest["selection"]
                    ):
                        raise RuntimeError("输入消费索引与封存清单不一致")
                return RuntimeInputConsumption(row[2], row[1], row[0], row[3])
            assembly, _ = self._read_context_assembly_connection(
                connection, session_id, thread_id, assembly_id=row[0], checkpoint_ns="",
            )
            if source_revision is None:
                included = any(entry.included and entry.ref.ref_type == "canonical_item"
                               and entry.ref.ref_id == item_id and entry.ref.thread_id == thread_id for entry in assembly.selection)
            else:
                # source_revisions 只是本次新增应用回执，续用前缀时没有回执，
                # 但冻结 wire frame 仍实际携带该版本。与原 source-cut 共用真值。
                sources, _roots = _frozen_source_refs(assembly)
                included = (source_id, source_revision) in sources.values()
            if not included:
                raise RuntimeError("输入消费索引与封存 assembly 不一致")
            return RuntimeInputConsumption(row[2], row[1], row[0], assembly.request_hash)

    def get_context_assembly(
        self,
        session_id: str,
        thread_id: str,
        *,
        assembly_id: str,
        checkpoint_ns: str = "",
    ) -> ContextAssemblySnapshot:
        """读取已 sealed 的不可变 assembly snapshot。"""
        return self.read_context_assembly(
            session_id, thread_id, assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
        )[0]

    def read_context_assembly(
        self,
        session_id: str,
        thread_id: str,
        *,
        assembly_id: str,
        checkpoint_ns: str = "",
        snapshot: RolloutReadSnapshot | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[ContextAssemblySnapshot, DetailRef | None]:
        """同次读取返回 assembly 与审计详情引用，复用调用方的快照或事务。"""
        required_text(assembly_id, field="assembly_id")
        with self._storage.read_connection(
            session_id, thread_id, checkpoint_ns, snapshot=snapshot, connection=connection,
        ) as reader:
            return self._read_context_assembly_connection(
                reader, session_id, thread_id,
                assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
            )

    def latest_context_assembly(
        self, snapshot: RolloutReadSnapshot,
        *, validated_predecessors: _ValidatedPredecessors | None = None,
    ) -> ContextAssemblySnapshot | None:
        """在 caller 的同一 SQLite snapshot 中读取并验证唯一 applied predecessor。"""
        return self._latest_context_assembly_connection(
            snapshot.connection, snapshot.session_id, snapshot.thread_id,
            checkpoint_ns=snapshot.checkpoint_ns,
            validated_predecessors=validated_predecessors,
        )

    @staticmethod
    def provider_preflight_record(
        snapshot: RolloutReadSnapshot, *, assembly_id: str,
    ) -> ProviderPreflightPrefix | None:
        """读取封存时可记录的增量验收坐标。缺少坐标时由调用方精确检查。"""
        # 本轮根始终显式登记。只核对目标请求的根，不展开历史选段。
        row = snapshot.connection.execute(
            "SELECT commit_record.commit_id,assembly.execution_id,assembly.turn_id "
            "FROM context_assemblies assembly "
            "CROSS JOIN storage_commits commit_record ON commit_record.commit_kind='assembly_sealed' "
            "AND commit_record.subject_id=assembly.assembly_id AND commit_record.idempotency_key=:commit_key "
            "LEFT JOIN turn_records turn ON turn.turn_id=assembly.turn_id "
            "LEFT JOIN context_assembly_explicit_selections root ON root.assembly_id=:assembly_id "
            "AND root.ref_type='canonical_item' AND root.ref_id=turn.root_input_item_id AND root.ref_thread_id=:thread_id "
            "WHERE assembly.assembly_id=:assembly_id AND assembly.session_id=:session_id AND assembly.thread_id=:thread_id "
            "AND assembly.replay_retired_at IS NULL "
            "AND (assembly.turn_id IS NULL OR root.included=1) AND commit_record.status='committed'",
            {"commit_key": f"assembly:{assembly_id}", "assembly_id": assembly_id,
             "session_id": snapshot.session_id, "thread_id": snapshot.thread_id},
        ).fetchone()
        if row is None:
            return None
        commit = load_committed_storage_commit(snapshot.connection, commit_id=row[0])
        metadata = json.loads(commit.metadata_json)
        tail = metadata.get("provider_preflight_tail")
        if tail is None:
            return None
        return ProviderPreflightPrefix(
            assembly_id=assembly_id, execution_id=required_text(row[1], field="assembly.execution_id"),
            turn_id=optional_text(row[2], field="assembly.turn_id"),
            view_id=required_text(tail["view_id"], field="provider_preflight_tail.view_id"),
            tail=ProviderPreflightTail(*(
                non_negative_int(tail[field], field=f"provider_preflight_tail.{field}")
                for field in ProviderPreflightTail._fields
            )),
        )

    def _latest_context_assembly_connection(
        self,
        connection: sqlite3.Connection,
        session_id: str,
        thread_id: str,
        *,
        checkpoint_ns: str,
        excluding_assembly_id: str | None = None,
        validated_predecessors: _ValidatedPredecessors | None = None,
    ) -> ContextAssemblySnapshot | None:
        """同一读或 seal 事务共用精确可见的历史 predecessor。"""
        assembly_id = self._latest_context_assembly_id_connection(
            connection, session_id, thread_id, checkpoint_ns=checkpoint_ns,
            excluding_assembly_id=excluding_assembly_id,
        )
        if assembly_id is None:
            return None
        return self._read_context_assembly_connection(
            connection, session_id, thread_id,
            assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
            validated_predecessors=validated_predecessors,
        )[0]

    def _latest_context_assembly_id_connection(
        self,
        connection: sqlite3.Connection,
        session_id: str,
        thread_id: str,
        *,
        checkpoint_ns: str,
        excluding_assembly_id: str | None = None,
        include_retired: bool = False,
    ) -> str | None:
        """只判定当前 snapshot 的前驱身份；调用方负责完整校验。"""
        admission = current_execution_admission(langgraph_thread_id=thread_id)
        execution_id = None if admission is None else admission.execution_id
        # 导入请求只有真实输出在当前 view 可见时才能继承，正文 backing 不扩大前缀。
        # 从候选调用反查具体成员与冻结页，避免扫描整份选集。
        row = connection.execute(
            "SELECT assembly.assembly_id FROM context_assemblies assembly "
            "WHERE assembly.status IN ('sealed','terminal') AND (? OR assembly.replay_retired_at IS NULL) "
            "AND assembly.snapshot_selection_policy <> 'derived_request' "
            "AND (? IS NULL OR assembly.assembly_id<>?) "
            f"AND NOT ({CLOSED_UNSENT_REQUEST}) "
            # 同一执行可以继续准备与重试。跨执行继承控制输入必须有原请求的派发证据。
            f"AND NOT (? IS NOT NULL AND assembly.execution_id<>? AND ({UNDISPATCHED_CONTROL_REQUEST})) "
            f"AND {LOCAL_ASSEMBLY_OR_VISIBLE_IMPORT} "
            "ORDER BY assembly.rowid DESC LIMIT 1",
            (include_retired, excluding_assembly_id, excluding_assembly_id, execution_id, execution_id,
             session_id, thread_id, checkpoint_ns),
        ).fetchone()
        return None if row is None else required_text(row[0], field="assembly_id")

    def latest_context_activation_identity(
        self, session_id: str, thread_id: str, *, checkpoint_ns: str,
    ) -> tuple[str, str | None] | None:
        """取得普通前驱的资源绑定身份，允许其完整请求已被淘汰。"""
        with self._storage.open_read_snapshot(session_id, thread_id, checkpoint_ns) as snapshot:
            assembly_id = self._latest_context_assembly_id_connection(
                snapshot.connection, session_id, thread_id, checkpoint_ns=checkpoint_ns, include_retired=True,
            )
            if assembly_id is None:
                return None
            owner_session, owner_thread, execution, latest = snapshot.connection.execute(
                "SELECT session_id,thread_id,execution_id,model_call_id FROM context_assemblies WHERE assembly_id=?",
                (assembly_id,),
            ).fetchone()
            return assembly_id, sealed_model_call_id(
                snapshot.connection, assembly_id=assembly_id, session_id=owner_session, thread_id=owner_thread,
                execution_id=execution, latest_call_id=latest,
            )

    @contextmanager
    def open_source_cut(
        self, session_id: str, thread_id: str, *, checkpoint_ns: str, assembly_id: str | None,
    ) -> Iterator[tuple[RolloutReadSnapshot, str] | None]:
        """优先用本地可见的派发。共享分支首发只查冻结段，不读父分支当前 head。"""
        with self._storage.open_read_snapshot(session_id, thread_id, checkpoint_ns) as snapshot:
            if assembly_id is None:
                assembly_id = self._latest_context_assembly_id_connection(
                    snapshot.connection, session_id, thread_id, checkpoint_ns=checkpoint_ns, include_retired=True,
                )
            if assembly_id is not None:
                yield snapshot, assembly_id
                return
        with self.open_shared_source_cut(session_id, thread_id) as shared:
            yield shared

    @contextmanager
    def open_shared_source_cut(
        self, session_id: str, thread_id: str,
    ) -> Iterator[tuple[RolloutReadSnapshot, str] | None]:
        for segment in reversed(self._storage.fork_history_segments(session_id, thread_id)):
            with self._storage.open_frozen_fork_snapshot(session_id, segment) as (snapshot, _):
                frozen_id = self.frozen_source_assembly_id(snapshot.connection, segment)
                if frozen_id is not None:
                    yield snapshot, frozen_id
                    return
        yield None

    @staticmethod
    def frozen_source_assembly_id(connection: sqlite3.Connection, segment: SharedForkSegment) -> str | None:
        """空完成由检查点和终态共同证明。其余切点逆查最近的可见输出，跳过派生摘要。"""
        empty = None
        if segment.checkpoint_id is not None:
            empty = connection.execute(
                "SELECT assembly.assembly_id,turn.root_input_item_id FROM checkpoint_context_source_snapshots source "
                "JOIN context_assemblies assembly ON assembly.assembly_id=source.source_assembly_id "
                "JOIN turn_records turn ON turn.turn_id=assembly.turn_id AND turn.last_execution_id=assembly.execution_id "
                "WHERE source.checkpoint_id=? AND turn.status='completed_empty' AND assembly.status='terminal' "
                "AND assembly.snapshot_selection_policy<>'derived_request'",
                (segment.checkpoint_id,),
            ).fetchone()
            if empty is not None and not frozen_assembly_is_visible(connection, segment, empty[0]):
                empty = None
        for page in selected_pages_backwards(connection, segment.view_id, segment.context_cutoff):
            row = connection.execute(
                "SELECT CASE WHEN item.item_id=:root THEN :empty ELSE assembly.assembly_id END "
                "FROM context_block_page_entries entry CROSS JOIN context_membership_items member USING(block_id) "
                "CROSS JOIN item_catalog item USING(item_sequence) LEFT JOIN model_calls call "
                "ON call.model_call_id=json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
                "LEFT JOIN context_assemblies assembly USING(assembly_id) "
                "WHERE entry.page_id=:page AND member.visible=1 AND member.context_selected=1 "
                "AND member.context_ordinal<=:cutoff AND item.commit_id<=:commit AND item.semantic_kind<>'compaction_summary' "
                "AND (item.item_id=:root OR (assembly.status IN ('sealed','terminal') "
                "AND assembly.snapshot_selection_policy<>'derived_request')) "
                "ORDER BY member.context_ordinal DESC LIMIT 1",
                {"page": page, "cutoff": segment.context_cutoff, "commit": segment.commit_cutoff,
                 "root": empty[1] if empty else None, "empty": empty[0] if empty else None},
            ).fetchone()
            if row is not None:
                return row[0]
        return None

    @staticmethod
    def applied_source_versions(
        connection: sqlite3.Connection, current_owner: tuple[str, str], *,
        source_id: str, source_kind: str, assembly_id: str,
        inherited_by: tuple[str, str] | None, include_history: bool,
    ) -> tuple[AppliedSourceVersion, ...]:
        """普通观察仅取末版。重建已退役来源时沿同次选集核对每次采用。"""
        rows = connection.execute(
            "SELECT assembly.session_id,assembly.thread_id,selected.ref_thread_id,selected.source_revision,"
            "source.source_revision,source.source_kind,json_extract(source.binding_manifest_json,'$.source_tracking_at_seal'),"
            "selected.ref_id,source.contribution_id,source.contribution_kind,source.content_hash,selected.content_hash,"
            "selected.source_cut_position_kind,selected.source_cut_item_id,"
            "json_extract(source.binding_manifest_json,'$.root_placement'),selected.plan_ordinal,"
            "json_extract(source.binding_manifest_json,'$.source_binding.rendered_revision') "
            "FROM context_assemblies assembly JOIN context_assembly_explicit_selections selected USING(assembly_id) "
            "JOIN context_assembly_contributions source USING(assembly_id,contribution_id) "
            "WHERE assembly.assembly_id=? AND assembly.status IN ('sealed','terminal') "
            "AND assembly.snapshot_selection_policy<>'derived_request' AND selected.ref_type='request_only' "
            "AND selected.included=1 AND selected.availability='available' AND selected.source_cut_position_kind IS NOT NULL "
            "AND json_extract(source.binding_manifest_json,'$.source_binding.source_ref')=? "
            "ORDER BY selected.plan_ordinal DESC LIMIT ?",
            (assembly_id, source_id, -1 if include_history else 1),
        ).fetchall()
        if not rows:
            return ()
        owner = rows[0][:2]
        require_historical_scope(connection, *owner, current_owner=current_owner)
        if inherited_by is not None and (owner == inherited_by or rows[0][6] != "tracked"):
            return ()
        versions = []
        for row in reversed(rows):
            exact_row((row[2], row[4], row[5], row[7], row[11]), (owner[1], row[3], source_kind, row[8], row[10]),
                      field="source-cut version")
            anchor = optional_text(row[13], field="source-cut.source_cut_item_id")
            if row[12] != ("start" if anchor is None else "after_canonical"):
                raise RuntimeError("source-cut-frontier-conflict: 来源锚点不一致")
            versions.append(AppliedSourceVersion(
                *owner, required_text(row[3], field="source-cut.source_revision"), row[8], row[9], row[10], anchor,
                required_text(row[14], field="source-cut.root_placement"), row[15], row[16],
            ))
        return tuple(versions)

    def _read_context_assembly_connection(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str,
        *, assembly_id: str, checkpoint_ns: str,
        registration: ContextPlanRegistration | None = None,
        validated_predecessors: _ValidatedPredecessors | None = None,
    ) -> tuple[ContextAssemblySnapshot, DetailRef | None]:
        snapshot, header_ref, registration = self._read_context_assembly_header(
            connection, session_id, thread_id, assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
            registration=registration,
            validated_predecessors=validated_predecessors,
        )
        self._validate_context_assembly_manifest(
            connection,
            snapshot,
            registration=registration,
            header_detail_ref=optional_detail_ref_key(header_ref),
            checkpoint_ns=checkpoint_ns,
        )
        return snapshot, header_ref

    def _read_context_assembly_header(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str,
        *, assembly_id: str, checkpoint_ns: str,
        registration: ContextPlanRegistration | None = None,
        validated_predecessors: _ValidatedPredecessors | None = None,
    ) -> tuple[ContextAssemblySnapshot, DetailRef | None, ContextPlanRegistration]:
        """精确校验封存前驱的身份和 registry hash，不递归展开历史前驱链。

        session_id/thread_id 是当前目标物理存储 owner，historical_owner 是
        snapshot 保留的原执行 scope；binding 仅核准历史 scope，不定位源库。
        """
        self._storage._require_current_rollout_format(connection)
        # header 只核标量身份；完整 snapshot 正文由下方 registry 唯一读取和校验，
        # 避免冷读或前驱检查把随历史增长的同一份 manifest 重复取回 Python。
        row = connection.execute(
            "SELECT status, plan_id, plan_hash, request_hash, turn_id, execution_id, history_view_revision, "
            "source_overlay_epoch, detail_ref, session_id, thread_id, replay_retired_at, model_call_id "
            "FROM context_assemblies WHERE assembly_id = ?",
            (assembly_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"context assembly 不存在: {assembly_id}")
        historical_owner = (
            required_text(row[9], field="context_assemblies.session_id"),
            required_text(row[10], field="context_assemblies.thread_id"),
        )
        require_historical_scope(
            connection, *historical_owner, current_owner=(session_id, thread_id),
        )
        if row[11] is not None:
            raise KeyError(f"context-request-expired: {assembly_id}")
        status = required_text(row[0], field="status")
        if status not in {"sealed", "terminal"}:
            raise RuntimeError(
                f"context assembly manifest status 非法或未封存: {assembly_id}"
            )
        # 只允许同一 SQLite 读快照的 caller 传入刚完成冷校验的 registry；
        # header/detail/selection 的完整 reader 校验仍在本次连接内完成。
        if registration is None:
            registration = read_registration(
                connection, *historical_owner, required_text(row[1], field="plan_id"),
                storage=self._storage, checkpoint_ns=checkpoint_ns,
                validated_predecessors=validated_predecessors,
            )
        if (registration.session_id, registration.thread_id, registration.draft.plan_id) != (
            *historical_owner, row[1],
        ):
            raise RuntimeError(f"source-mismatch: context assembly registry owner 不一致: {assembly_id}")
        snapshot = registration.sealed_snapshot
        if snapshot is None:
            raise RuntimeError(f"source-mismatch: context assembly 的 plan 尚未 sealed: {assembly_id}")
        if (snapshot.assembly_id, snapshot.session_id, snapshot.thread_id) != (
            assembly_id,
            *historical_owner,
        ):
            raise RuntimeError(f"context assembly identity 不一致: {assembly_id}")
        if sealed_model_call_id(
            connection, assembly_id=assembly_id, session_id=historical_owner[0], thread_id=historical_owner[1],
            execution_id=snapshot.execution_id, latest_call_id=row[12],
        ) != snapshot.model_call_id:
            raise RuntimeError(f"source-mismatch: assembly 原调用与封存身份不一致: {assembly_id}")
        persisted_identity = (
            required_text(row[1], field="plan_id"),
            optional_text(row[2], field="plan_hash"),
            optional_text(row[3], field="request_hash"),
            optional_text(row[4], field="turn_id"),
            required_text(row[5], field="execution_id"),
            non_negative_int(row[6], field="history_view_revision"),
            non_negative_int(row[7], field="source_overlay_epoch"),
        )
        if persisted_identity != (
            snapshot.plan_id,
            snapshot.plan_hash,
            snapshot.request_hash,
            snapshot.turn_id,
            snapshot.execution_id,
            snapshot.history_view_revision,
            snapshot.source_overlay_epoch,
        ):
            raise RuntimeError(
                f"context assembly header 与 snapshot 不一致: {assembly_id}"
            )
        header_key = optional_text(row[8], field="detail_ref")
        header_ref = detail_ref_from_key(header_key) if header_key is not None else None
        if header_ref is not None:
            header_ref.require_owner(*historical_owner, assembly_id)
        return snapshot, header_ref, registration

    def list_context_assembly_summaries(
        self, session_id: str, thread_id: str,
    ) -> tuple[SessionContextAssemblySummary, ...]:
        """列表仅核封存清单及归属；完整正文由详情和完整读取校验。"""
        summaries = []
        fields = (
            "assembly_id", "session_id", "thread_id", "plan_id", "plan_hash",
            "request_hash", "turn_id", "execution_id", "history_view_revision",
            "source_overlay_epoch",
        )
        with self._storage.open_read_snapshot(session_id, thread_id, "") as snapshot:
            connection = snapshot.connection
            for row in connection.execute(
                "SELECT snapshot_json,assembly_id,session_id,thread_id,plan_id,plan_hash,"
                "request_hash,turn_id,execution_id,history_view_revision,source_overlay_epoch "
                "FROM context_assemblies WHERE status IN ('sealed','terminal') AND replay_retired_at IS NULL ORDER BY rowid",
            ):
                manifest = read_snapshot_manifest(row[0])
                require_historical_scope(connection, row[2], row[3], current_owner=(session_id, thread_id))
                exact_row(
                    (*row[1:], manifest["format_version"], manifest["sealed"], manifest["plan_state"]),
                    (*(manifest[field] for field in fields), CONTEXT_MANIFEST_VERSION, True, "sealed"),
                    field="context assembly summary header",
                )
                selection = manifest["selection"]
                if not isinstance(selection, list):
                    raise TypeError("context assembly summary selection 必须是 array")
                summaries.append(SessionContextAssemblySummary(
                    assembly_id=required_text(row[1], field="assembly_id"),
                    session_id=required_text(row[2], field="session_id"),
                    plan_id=required_text(row[4], field="plan_id"),
                    history_view_revision=non_negative_int(row[9], field="history_view_revision"),
                    source_overlay_epoch=non_negative_int(row[10], field="source_overlay_epoch"),
                    selection_count=manifest.get("selection_count", len(selection)),
                    target_format=required_text(manifest["target_format"], field="target_format"),
                ))
        return tuple(summaries)


__all__ = ["ContextAssemblyReaderMixin"]
