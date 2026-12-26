"""Checkpoint fork 的source 解析、冻结和预检 owner。"""


from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import (
    AsyncExitStack,
    asynccontextmanager,
    closing,
    nullcontext,
)
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.filesystem import native_io_path
from app.core.phase_observer import observe_phase
from app.core.resource_uri import parse_message_attachment_uri, parse_resource_uri
from app.core.session_catalog_store import SessionCreationRecord
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.session_lifecycle_gate import (
    NavigationTopologyGate,
    SessionDeletionPendingError,
    SessionLifecycleGate,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.core.sqlite_state import sqlite_file_uri
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.session_catalog import (
    ForkCapturedPoint,
    ForkSourceCaptureRecord,
    SharedForkPrefix,
    SharedForkSegment,
)
from app.schemas.internal_v2.session import (
    ForkItemSelector,
    SessionForkResourceSourceDTO,
)
from app.schemas.internal_v2.session_navigation.copy_scope import (
    SessionCopyRolloutPoint,
)
from app.services.infrastructure.attachment_blob_catalog.store import (
    AttachmentBlobStore,
)
from app.services.infrastructure.resource_platform.virtual_resources.values import (
    ResourceTargetContext,
    ResourceTargetFacts,
)
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    MissingToolResult,
    ToolProtocolBoundary,
    ToolProtocolBoundaryConflict,
    ToolResultBinding,
    read_selected_tool_carriers,
)
from app.services.infrastructure.rollout_context.fork.prefix_artifact import (
    capture_frozen_segment,
    capture_prefix_artifact,
)
from app.services.infrastructure.rollout_context.fork.segment_artifacts import (
    FROZEN_PREFIX_NAME,
    FrozenPrefixManifest,
    frozen_segment_node,
    read_frozen_prefix,
)
from app.services.infrastructure.rollout_context.fork.source_capture import (
    publish_captured_snapshot,
    verify_fork_attachment_files,
)
from app.services.infrastructure.rollout_context.fork.source_snapshot import (
    EXPORT_ROLLOUT_SOURCES,
    ForkRolloutSourceSnapshot,
    ForkSnapshotFile,
    ForkSourceSnapshot,
    capture_fork_rollout_snapshot,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    read_local_scopes,
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    EFFECTIVE_PREFIX_SQL,
    effective_prefix_cutoff,
    find_selected_member,
    read_last_visible_ordinal,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.checkpoint.saver import (
        RolloutCheckpointSaver,
    )


def _attachment_references(references: Iterable[tuple[str, int]]) -> tuple[tuple[str, bool], ...]:
    result: list[tuple[str, bool]] = []
    for uri, required in references:
        if parse_message_attachment_uri(uri).attachment_id is not None:
            result.append((uri, bool(required)))
    return tuple(result)

@dataclass(frozen=True, slots=True)
class RolloutForkResult:
    """Saver 完成并收敛 target fork journal 后返回的 completion facts。"""

    source_checkpoint_id: str | None
    source_view_id: str | None
    source_view_revision: int | None = None
    anchor_item_id: str | None = None
    fork_id: str | None = None
    materialization_id: str | None = None
    journal_state: str | None = None
    source_snapshot_sha256: str | None = None
    anchor_mode: str = "inclusive"


@dataclass(frozen=True, slots=True)
class ForkSourceSelection:
    """在同一存储快照内核定的成员范围、checkpoint 和工具配对。"""

    point: RolloutForkResult
    context_cutoff: int | None
    tool_result_bindings: tuple[ToolResultBinding, ...]
    missing_tool_results: tuple[MissingToolResult, ...]


class ForkSourceBoundaryConflict(ToolProtocolBoundaryConflict):
    """预检拒绝原切点，并携带同一视图内可显式选择的安全 Item。"""

    def __init__(
        self, error: ToolProtocolBoundaryConflict, *, source_view_id: str,
        anchor_item_id: str, anchor_kind: str, anchor_preview: str,
    ) -> None:
        super().__init__(str(error), safe_anchors=error.safe_anchors)
        self.safe_anchor = {
            "source_view_id": source_view_id,
            "anchor_item_id": anchor_item_id,
            "anchor_mode": "before",
            "anchor_kind": anchor_kind,
            "anchor_preview": anchor_preview,
        }


class CheckpointForkSource:
    def __init__(
        self, *, checkpoint: RolloutCheckpointSaver, storage, context_reader,
        attachment_store: AttachmentBlobStore | None,
    ) -> None:
        self._checkpoint = checkpoint
        self._storage = storage
        self._context_reader = context_reader
        self.attachment_store = attachment_store

    @asynccontextmanager
    async def _source_read_admission(self, session_id: str) -> AsyncIterator[None]:
        """短时核对拓扑，冻结期间由来源 Session 的读锁保护。"""
        sessions_root = self._storage.storage.sessions_dir
        async with AsyncExitStack() as admission:
            async with SessionLifecycleGate(sessions_root).admit(
                NavigationTopologyGate(sessions_root), admission, session_id, exclusive=False,
            ):
                node = self._storage.storage._path_resolver.catalog_store.get_node(session_id)
                if node.kind != "session":
                    raise RuntimeError(f"fork source 不是 Session: {session_id}")
                if node.state != "active":
                    raise SessionDeletionPendingError(
                        "session_deletion_pending: fork source 正在删除，拒绝新 capture: "
                        f"session_id={session_id}, state={node.state}"
                    )
            yield

    def resolve_thread_owner(self, session_id: str, thread_id: str) -> MutationIntentOwner:
        """从两个权威 catalog 解析精确 Session/thread owner。"""
        resolver = self._storage.storage._path_resolver
        resolver.resolve_readable_thread_node(session_id, thread_id)
        return MutationIntentOwner(session_id=session_id, thread_id=thread_id)


    def resolve_main_thread_owner(self, session_id: str) -> MutationIntentOwner:
        resolver = self._storage.storage._path_resolver
        return self.resolve_thread_owner(session_id, resolver.main_thread_id(session_id))


    def resolve_prepared_main_thread_owner(
        self,
        record: SessionCreationRecord,
    ) -> MutationIntentOwner:
        """仅凭 fork 创建 record capability 解析未发布 target main owner。"""
        resolver = self._storage.storage._path_resolver
        session_path = resolver.resolve_prepared_session_node(record)
        thread_id = record.main_thread_id
        resolver.resolve_prepared_thread_node(record, thread_id)
        self.verify_prepared_control(record, session_path)
        return MutationIntentOwner(session_id=record.session_id, thread_id=thread_id)

    @staticmethod
    def verify_prepared_control(record: SessionCreationRecord, session_path: Path) -> None:
        thread_id = record.main_thread_id
        control_path = session_path / CONTROL_DATABASE_NAME
        if not control_path.is_file() or control_path.is_symlink():
            error = RuntimeError(
                "prepared fork target 缺少普通文件形式的 per-session thread "
                f"catalog: session_id={record.session_id}, thread_id={thread_id}, "
                f"artifact={CONTROL_DATABASE_NAME}"
            )
            error.add_note(f"prepared fork target control: path={control_path}")
            raise error
        control_store = SessionControlStore(control_path, read_only=True)
        try:
            # 校验保留原列完整性约束，但不能补建损坏控制库或切换其 journal。
            control_store._require_thread_catalog_columns()
            control_store.verify_matches_catalog_main_thread(thread_id)
        finally:
            control_store.close()


    def _require_thread_owner(
        self,
        session_id: str,
        owner: MutationIntentOwner | None,
    ) -> MutationIntentOwner:
        if owner is None:
            return self.resolve_main_thread_owner(session_id)
        if owner.session_id != session_id:
            raise RuntimeError("fork source owner 与 Session 不匹配")
        return self.resolve_thread_owner(session_id, owner.thread_id)


    async def _capture_fork_source_snapshot(
        self, *, source_session_id: str, source_owner: MutationIntentOwner,
        mode: str, checkpoint_ns: str, snapshot_root: Path,
        capture_record: ForkSourceCaptureRecord, same_storage_owner: bool,
        source_gateway_id: str | None, allow_tool_item_fork: bool,
        direct_target_root: Path | None = None,
    ) -> tuple[ForkSourceSnapshot, str | None]:
        """持有 source 生命周期和共享写锁，只捕获原文件及附件 ref metadata。"""
        request = json.loads(capture_record.request_json)
        if parse_resource_uri(request["source_uri"]).gateway_authority not in {None, source_gateway_id}:
            raise ValueError("fork_owner_overlap: 来源 URI 与已授权来源 Gateway 不一致")
        source_domain = request["source_storage_domain_id"]
        target_domain = request["target_storage_domain_id"]
        actual_domain = self._storage.storage._path_resolver.catalog_store.get_node(source_session_id).workspace_id
        if source_domain != actual_domain or (source_domain == target_domain) != same_storage_owner:
            raise ValueError("fork_owner_overlap: 冻结 source 资源域与实际 owner 不一致")
        async with (
            self._source_read_admission(source_session_id),
            self._storage.storage.read_lease(
                source_session_id, source_owner.thread_id, checkpoint_ns,
                allow_unmaterialized=mode == "view_prefix_fork", with_snapshot=True,
            ) as live,
        ):
            def resolve(connection=None) -> ForkSourceSelection:
                return self._resolve_fork_source(
                    source_session_id=source_session_id, source_thread_id=source_owner.thread_id,
                    mode=mode, source_view_id=request["source_view_id"],
                    source_view_revision=request["source_view_revision"] if mode != "view_prefix_fork" else None,
                    anchor_item_id=request["anchor_item_id"], anchor_mode=request["anchor_mode"],
                    checkpoint_ns=checkpoint_ns, read_connection=connection,
                    allow_tool_item_fork=allow_tool_item_fork,
                )

            captured_root = direct_target_root or snapshot_root / source_session_id
            prefix = mode != "full_rollout_copy"
            storage = self._storage.storage

            def freeze(
                live: RolloutReadSnapshot, selection: ForkSourceSelection,
                preceding: tuple[SharedForkSegment, ...], frozen: SharedForkSegment | None = None,
            ) -> tuple[RolloutForkResult, ForkRolloutSourceSnapshot]:
                return selection.point, capture_prefix_artifact(
                    storage, live, captured_root=captured_root, snapshot_id=capture_record.snapshot_id,
                    selection=selection, frozen_segment=frozen, export_ranges=not same_storage_owner,
                    source_owner=(source_session_id, source_owner.thread_id),
                    add_frozen_prefix=(lambda stage: self._capture_inherited_segments(
                        source_session_id, preceding, stage, export_ranges=not same_storage_owner,
                    ))
                    if preceding else None,
                    read_inherited_items=storage.read_shared_fork_items if preceding else None,
                    direct_to_target=direct_target_root is not None,
                )

            def freeze_inherited(view_id: str | None, anchor_id: str, logical_view: str | None
                                 ) -> tuple[RolloutForkResult, ForkRolloutSourceSnapshot] | None:
                # 显式点击继承项时，以原冻结段为主制品，前序段随同发布。
                for index in range(len(inherited) - 1, -1, -1):
                    segment = inherited[index]
                    if view_id not in (None, logical_view, segment.view_id):
                        continue
                    with self._context_reader.open_frozen_segment(source_session_id, segment) as (live, chain):
                        if self._context_reader.inspect_item_metadata(live, chain, item_id=anchor_id, message_id=None) is None:
                            continue
                        selection = self._resolve_fork_source(
                            source_session_id=live.session_id, source_thread_id=live.thread_id,
                            mode=mode, source_view_id=segment.view_id, source_view_revision=None,
                            anchor_item_id=anchor_id, anchor_mode=request["anchor_mode"], checkpoint_ns=checkpoint_ns,
                            read_connection=live.connection, allow_tool_item_fork=allow_tool_item_fork,
                            frozen_segment=segment,
                        )
                        return freeze(live, selection, inherited[:index], segment)
                return None

            with live or nullcontext():
                with storage._path_resolver.thread_resolution_scope():
                    self.resolve_thread_owner(source_session_id, source_owner.thread_id)
                    inherited = storage.fork_history_segments(source_session_id, source_owner.thread_id)
                if live is None and not inherited:
                    raise RolloutNotMaterializedError(f"rollout 尚未物化: {source_session_id}/{source_owner.thread_id}")
                if prefix:
                    selection = None
                    if mode == "view_prefix_fork" and inherited:
                        logical_view = self._context_reader.active_view_id(live) if live else f"fork:{source_owner.thread_id}"
                        selection = await run_sync_shielded(freeze_inherited, request["source_view_id"],
                                                             request["anchor_item_id"], logical_view)
                    if selection is not None:
                        point, rollout_snapshot = selection
                    elif live is not None:
                        def freeze_local() -> tuple[RolloutForkResult, ForkRolloutSourceSnapshot]:
                            return freeze(live, resolve(live.connection), inherited)

                        point, rollout_snapshot = await run_sync_shielded(freeze_local)
                    else:
                        raise ValueError("source-mismatch: 点击 Item 不属于冻结前缀")
                else:
                    # 完整复制在触及大文件前拒绝已失效的来源坐标。读租约覆盖随后复制。
                    point = (await run_sync_shielded(resolve, live.connection)).point
            if not prefix:
                rollout_snapshot = await run_sync_shielded(
                    capture_fork_rollout_snapshot, self._storage, source_session_id=source_session_id,
                    source_thread_id=source_owner.thread_id, captured_root=captured_root,
                    snapshot_id=capture_record.snapshot_id, rollout_lock_held=True,
                    add_frozen_prefix=(lambda stage: self._capture_inherited_segments(source_session_id, inherited, stage))
                    if inherited else None,
                )
            await observe_phase(capture_record.copy_operation_id, "copy.source.partial")

            def capture_resources() -> ForkSourceSnapshot:
                with (nullcontext() if prefix else storage.fork_paths.fork_source_snapshot_scope(
                    session_id=source_session_id, thread_id=source_owner.thread_id,
                    captured_root=rollout_snapshot.captured_root,
                )):
                    if not prefix:
                        frozen_point = resolve().point
                        if frozen_point != point:
                            raise RuntimeError("source-mismatch: 完整 rollout 冻结坐标与读租约内选点不一致")
                    if point.source_view_id is None or point.source_view_revision is None:
                        raise RuntimeError("source-mismatch: captured resource selection 缺少 view")
                    stage = rollout_snapshot.captured_root / "rollout"
                    with closing(sqlite3.connect(
                        sqlite_file_uri(stage / "index.sqlite") + "?mode=ro&immutable=1", uri=True,
                    )) as connection:
                        if prefix:
                            cursor = connection.execute(
                                "SELECT DISTINCT ref.resource_uri,1 FROM item_resource_references ref "
                                "WHERE ref.resource_kind='attachment' ORDER BY ref.resource_uri",
                            )
                        else:
                            cursor = connection.execute(
                                "SELECT ref.resource_uri,MAX(CASE WHEN member.item_id IS NULL THEN 0 ELSE 1 END) "
                                "FROM item_resource_references ref LEFT JOIN context_view_items member "
                                "ON member.item_id=ref.item_id AND member.view_id=? AND member.visible=1 AND member.context_selected=1 "
                                "WHERE ref.resource_kind='attachment' GROUP BY ref.resource_uri ORDER BY ref.resource_uri",
                                (point.source_view_id,),
                            )
                        references = []
                        while rows := cursor.fetchmany(256):
                            references.extend(_attachment_references(rows))
                        physical_owner = rollout_snapshot.physical_owner or (source_session_id, source_owner.thread_id)
                        source = ResourceTargetFacts(
                            resource_uri=request["source_uri"], storage_domain_id=source_domain,
                            lifecycle="snapshot", available=True, required_for_context=True, snapshot_import_supported=True,
                            owner_session_id=physical_owner[0], owner_thread_id=physical_owner[1],
                        )
                        target = ResourceTargetContext(
                            storage_domain_id=target_domain,
                            owner_session_id=capture_record.target_session_id, owner_thread_id=capture_record.target_thread_id,
                        )
                        choices = {choice["resource_uri"]: choice["action"] for choice in request["resources"]}
                        self._storage.storage.check_fork_canonical_snapshot(
                            connection, source, target, choice=choices.get(source.resource_uri),
                        )
                        self._storage.assemblies.check_fork_target_resources(
                            connection, source, target, choices=choices,
                        )
                        self._checkpoint._activation_store().check_fork_target_resources(
                            connection, source, target, choices=choices, selected_only=False,
                        )
                        activation_uris = {uri for (uri,) in connection.execute(
                            "SELECT DISTINCT display_uri FROM resource_activation_bindings WHERE display_uri IS NOT NULL",
                        )}
                    for segment in read_frozen_prefix(stage, thread_id=source_owner.thread_id):
                        node = frozen_segment_node(stage, segment)
                        with closing(sqlite3.connect(
                            sqlite_file_uri(node / "rollout" / "index.sqlite") + "?mode=ro&immutable=1", uri=True,
                        )) as connection:
                            segment_source = replace(
                                source, owner_session_id=segment.original_session_id, owner_thread_id=segment.thread_id,
                            )
                            references.extend(_attachment_references(connection.execute(
                                "SELECT DISTINCT resource_uri,1 FROM item_resource_references "
                                "WHERE resource_kind='attachment' ORDER BY resource_uri",
                            )))
                            self._storage.assemblies.check_fork_target_resources(
                                connection, segment_source, target, choices=choices,
                            )
                            self._checkpoint._activation_store().check_fork_target_resources(
                                connection, segment_source, target, choices=choices, selected_only=False,
                            )
                            activation_uris.update(uri for (uri,) in connection.execute(
                                "SELECT DISTINCT display_uri FROM resource_activation_bindings WHERE display_uri IS NOT NULL",
                            ))
                if references and self.attachment_store is None:
                    raise RuntimeError("fork source 含附件，但 Saver 未注入唯一 AttachmentBlobStore")
                # 来源和目标可以经不同 Gateway 指向同一存储；恢复只消费已授权、冻结的来源 authority。
                gateway_token = set_current_gateway_id(source_gateway_id)
                try:
                    attachments = self.attachment_store.capture_fork_attachments(
                        capture_record, references=references, same_storage_owner=same_storage_owner,
                    ) if references else ()
                finally:
                    reset_current_gateway_id(gateway_token)
                known = {request["source_uri"]}
                for attachment in attachments:
                    known.update((attachment.source_file_id, *attachment.source_file_aliases))
                known.update(activation_uris)
                if unknown := choices.keys() - known:
                    raise ValueError(f"unknown_fork_resource: 来源冻结选择未登记资源: {sorted(unknown)}")
                return ForkSourceSnapshot(
                    rollout=rollout_snapshot, attachments=attachments,
                    source_point=ForkCapturedPoint(
                        source_view_id=point.source_view_id, source_view_revision=point.source_view_revision,
                        anchor_item_id=point.anchor_item_id,
                    ),
                )

            snapshot = await run_sync_shielded(capture_resources)
            await observe_phase(capture_record.copy_operation_id, "copy.attachments.preparing")
            if direct_target_root is not None:
                if snapshot.attachments:
                    await run_sync_shielded(
                        verify_fork_attachment_files, snapshot, captured_root=snapshot_root / source_session_id,
                    )
                return snapshot, None
            marker_hash = await run_sync_shielded(
                publish_captured_snapshot, capture_record, snapshot, export=not same_storage_owner,
            )
            await observe_phase(capture_record.copy_operation_id, "copy.source.marker_published")
        return snapshot, marker_hash

    def _capture_inherited_segments(
        self, session_id: str, segments: tuple[SharedForkSegment, ...], stage: Path, *,
        export_ranges: bool = False,
    ) -> tuple[ForkSnapshotFile, ...]:
        """原有物理段按冻结边界写入同一独立制品，保留每段的原始坐标。"""
        storage = self._storage.storage
        files: list[ForkSnapshotFile] = []
        installed: list[SharedForkSegment] = []
        for segment in segments:
            node = frozen_segment_node(stage, segment)
            with storage.open_frozen_fork_snapshot(session_id, segment) as (source, _):
                anchor = source.connection.execute(
                    f"SELECT prefix.item_id FROM ({EFFECTIVE_PREFIX_SQL}) prefix JOIN item_catalog item USING(item_id) "
                    "WHERE item.commit_id<=? ORDER BY prefix.context_ordinal DESC LIMIT 1",
                    (segment.view_id, segment.context_cutoff, segment.commit_cutoff),
                ).fetchone()
                if anchor is None:
                    raise ValueError("source-mismatch: 冻结前缀段缺少已选成员")
                selection = self._resolve_fork_source(
                    source_session_id=source.session_id, source_thread_id=source.thread_id,
                    mode="view_prefix_fork", source_view_id=segment.view_id, source_view_revision=None,
                    anchor_item_id=anchor[0], anchor_mode="inclusive", checkpoint_ns="",
                    read_connection=source.connection, allow_tool_item_fork=True, frozen_segment=segment,
                )
                captured = capture_frozen_segment(
                    storage, source, captured_root=node, selection=selection, segment=segment,
                    read_inherited_items=storage.read_shared_fork_items,
                    export_source=(stage.parent / EXPORT_ROLLOUT_SOURCES / node.relative_to(stage) / "rollout/rollout.jsonl")
                    if export_ranges else None,
                )
                files.extend(ForkSnapshotFile(
                    (node / file.relative_path).relative_to(stage).as_posix(), file.size_bytes, file.sha256,
                ) for file in captured)
                installed.append(segment.model_copy(update={
                    "original_session_id": source.session_id, "copy_thread_id": None,
                }))
        encoded = FrozenPrefixManifest(segments=tuple(installed)).model_dump_json().encode("utf-8")
        native_io_path(stage / FROZEN_PREFIX_NAME).write_bytes(encoded)
        files.append(ForkSnapshotFile(FROZEN_PREFIX_NAME, len(encoded), hashlib.sha256(encoded).hexdigest()))
        return tuple(files)

    async def freeze_shared_prefix(
        self, source: MutationIntentOwner, selector: ForkItemSelector,
        freeze: Callable[[SharedForkPrefix], None], *, completed_view_revision: int | None,
    ) -> None:
        """来源仍可读时把已选依赖交给原创建回执，发布前不复制 Rollout。"""
        session_id, thread_id = source.session_id, source.thread_id
        async with self._source_read_admission(session_id):
            self.resolve_thread_owner(session_id, thread_id)
            inherited = self._context_reader.shared_fork_segments(session_id, thread_id)

            def select(
                snapshot: RolloutReadSnapshot, *, segments: tuple[SharedForkSegment, ...],
                view_id: str | None, frozen: SharedForkSegment | None = None,
            ) -> None:
                connection = snapshot.connection
                selection = self._resolve_fork_source(
                    source_session_id=snapshot.session_id, source_thread_id=snapshot.thread_id,
                    mode="view_prefix_fork" if completed_view_revision is None else "last_completed_turn_fork",
                    source_view_id=view_id, source_view_revision=completed_view_revision,
                    anchor_item_id=selector.item_id, anchor_mode=selector.anchor_mode, checkpoint_ns="",
                    read_connection=connection, allow_tool_item_fork=True, frozen_segment=frozen,
                )
                point, cutoff = selection.point, selection.context_cutoff
                if frozen is not None:
                    commit_cutoff = frozen.commit_cutoff
                else:
                    (commit_cutoff,) = connection.execute(
                        "SELECT last_commit_id FROM database_meta WHERE singleton_id=1",
                    ).fetchone()
                if read_last_visible_ordinal(
                    connection, point.source_view_id, context_cutoff=cutoff, commit_cutoff=commit_cutoff,
                ) is not None:
                    segments += (SharedForkSegment(
                        thread_id=snapshot.thread_id, rollout_id=snapshot.rollout_id, view_id=point.source_view_id,
                        context_cutoff=cutoff, commit_cutoff=commit_cutoff, checkpoint_id=point.source_checkpoint_id,
                        missing_tool_item_ids=tuple(result.call_item_id for result in selection.missing_tool_results),
                        original_session_id=frozen.original_session_id if frozen is not None else None,
                        copy_thread_id=frozen.copy_thread_id if frozen is not None else None,
                    ),)
                freeze(SharedForkPrefix(
                    source_thread_id=thread_id, source_rollout_id=snapshot.rollout_id,
                    source_view_id=point.source_view_id, source_view_revision=point.source_view_revision,
                    anchor_item_id=point.anchor_item_id, anchor_mode=point.anchor_mode,
                    has_dependencies=bool(segments), segments=segments,
                ))

            def resolve_inherited(logical_view: str | None) -> bool:
                for index in range(len(inherited) - 1, -1, -1):
                    segment = inherited[index]
                    if selector.view_id not in (None, logical_view, segment.view_id):
                        continue
                    with self._context_reader.open_frozen_segment(session_id, segment) as (snapshot, chain):
                        if self._context_reader.inspect_item_metadata(
                            snapshot, chain, item_id=selector.item_id, message_id=None,
                        ) is not None:
                            select(snapshot, segments=inherited[:index], view_id=segment.view_id, frozen=segment)
                            return True
                return False

            logical_view = f"fork:{thread_id}"
            try:
                async with self._context_reader.read_lease(session_id, thread_id):
                    with self._context_reader.open_snapshot(session_id, thread_id) as snapshot:
                        if completed_view_revision is not None:
                            await run_sync_shielded(
                                select, snapshot, segments=inherited, view_id=selector.view_id,
                            )
                            return
                        logical_view = self._context_reader.active_view_id(snapshot)
                        local_item = await run_sync_shielded(
                            lambda: snapshot.connection.execute(
                                "SELECT 1 FROM item_catalog WHERE item_id=?", (selector.item_id,),
                            ).fetchone(),
                        )
                        if local_item is not None:
                            await run_sync_shielded(select, snapshot, segments=inherited, view_id=selector.view_id)
                            return
            except RolloutNotMaterializedError:
                if completed_view_revision is not None:
                    raise
                # 冷分支的历史只来自已发布回执。
                if not inherited:
                    raise ValueError("source-mismatch: 点击 Item 不属于来源历史") from None
            if not await run_sync_shielded(resolve_inherited, logical_view):
                raise ValueError("source-mismatch: 点击 Item 不属于冻结前缀")

    def shared_prefix_attachments(
        self, session_id: str, prefix: SharedForkPrefix,
    ) -> tuple[tuple[str, bool], ...]:
        """按原回执读取附件引用，恢复时消费相同选集。"""
        return self._frozen_segment_attachments(session_id, prefix.segments)

    def _frozen_segment_attachments(
        self, session_id: str, segments: tuple[SharedForkSegment, ...],
    ) -> tuple[tuple[str, bool], ...]:
        references = set()
        for segment in segments:
            with self._context_reader.open_frozen_segment(session_id, segment) as (snapshot, _):
                references.update(self._attachment_references_for_selection(
                    snapshot.connection, view_id=segment.view_id, context_cutoff=segment.context_cutoff,
                    mode="view_prefix_fork", commit_cutoff=segment.commit_cutoff,
                ))
        return tuple(sorted(references))

    async def preflight_fork(
        self, *, source_session_id: str, source_owner: MutationIntentOwner | None = None,
        mode: str = "last_completed_turn_fork", source_view_id: str | None = None,
        source_view_revision: int | None = None, anchor_item_id: str | None = None,
        anchor_mode: str = "inclusive", checkpoint_ns: str = "",
    ) -> RolloutForkResult:
        """预览来源；prefix 的实际冻结只在 capture 一致快照中完成。"""
        def read_point() -> RolloutForkResult:
            storage = self._storage.storage
            # 与展示预检一样，由同步快照在同一把读锁下判定首次升级和读取切点。
            with storage._path_resolver.thread_resolution_scope():
                owner = self._require_thread_owner(source_session_id, source_owner)
                if source_view_id is None and source_view_revision is None and anchor_item_id is None:
                    storage.initialize_empty_source(source_session_id, owner.thread_id, checkpoint_ns)
                with storage.read_connection(source_session_id, owner.thread_id, checkpoint_ns) as connection:
                    return self._resolve_fork_source(
                        source_session_id=source_session_id, source_thread_id=owner.thread_id,
                        mode=mode, source_view_id=source_view_id,
                        source_view_revision=source_view_revision if mode != "view_prefix_fork" else None,
                        anchor_item_id=anchor_item_id, anchor_mode=anchor_mode, checkpoint_ns=checkpoint_ns,
                        read_connection=connection,
                    ).point

        async with self._source_read_admission(source_session_id):
            return await run_sync_shielded(read_point)

    async def read_full_copy_point(
        self, source_owner: MutationIntentOwner,
    ) -> SessionCopyRolloutPoint | None:
        """调用方持有源 Session 准入；空 Thread 不经过 Fork 的物化型预检。"""
        session_id, thread_id = source_owner.session_id, source_owner.thread_id
        try:
            async with self._context_reader.read_lease(session_id, thread_id):
                with self._context_reader.open_snapshot(session_id, thread_id) as snapshot:
                    point = self._resolve_fork_source(
                        source_session_id=session_id, source_thread_id=thread_id,
                        mode="full_rollout_copy", source_view_id=None, source_view_revision=None,
                        anchor_item_id=None, anchor_mode="inclusive", checkpoint_ns="",
                        read_connection=snapshot.connection,
                    ).point
                    return SessionCopyRolloutPoint(
                        rollout_id=snapshot.manifest.rollout_id, view_id=point.source_view_id,
                        view_revision=snapshot.manifest.history_view_revision,
                        checkpoint_id=point.source_checkpoint_id, committed_sequence=snapshot.manifest.committed_sequence,
                        attachment_uris=tuple(uri for uri, _ in _attachment_references(snapshot.connection.execute(
                            "SELECT DISTINCT resource_uri,1 FROM item_resource_references "
                            "WHERE resource_kind='attachment' ORDER BY resource_uri",
                        ))),
                    )
        except RolloutNotMaterializedError:
            return None

    @staticmethod
    def _attachment_references_for_selection(
        connection: sqlite3.Connection, *, view_id: str, context_cutoff: int | None, mode: str,
        commit_cutoff: int | None = None,
    ) -> tuple[tuple[str, bool], ...]:
        if connection.execute(
            "SELECT 1 FROM item_resource_references WHERE resource_kind='attachment' LIMIT 1",
        ).fetchone() is None:
            return ()
        if mode == "full_rollout_copy":
            references = connection.execute(
                "SELECT ref.resource_uri,MAX(CASE WHEN member.item_id IS NULL THEN 0 ELSE 1 END) "
                "FROM item_resource_references ref LEFT JOIN context_view_items member "
                "ON member.item_id=ref.item_id AND member.view_id=? AND member.visible=1 AND member.context_selected=1 "
                "WHERE ref.resource_kind='attachment' GROUP BY ref.resource_uri ORDER BY ref.resource_uri",
                (view_id,),
            ).fetchall()
        else:
            # 只展开可见正文的精确 producer；审计前任与 backing producer 不展开。
            local_scopes = sorted(read_local_scopes(connection))
            scope_values = ",".join("(?,?)" for _ in local_scopes)
            references = connection.execute(
                "WITH RECURSIVE local_scope(session_id,thread_id) AS ("
                f"VALUES {scope_values}), visible(item_id) AS ("
                f"SELECT prefix.item_id FROM ({EFFECTIVE_PREFIX_SQL}) prefix "
                "JOIN item_catalog item USING(item_id) WHERE (? IS NULL OR item.commit_id<=?)), "
                "selected(item_id) AS (SELECT item_id FROM visible UNION "
                "SELECT selection.ref_id FROM visible JOIN item_catalog item USING(item_id) "
                "JOIN model_calls call ON call.model_call_id="
                "json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
                "JOIN context_assembly_selections selection ON selection.assembly_id=call.assembly_id "
                "JOIN context_assemblies assembly ON assembly.assembly_id=selection.assembly_id "
                "JOIN local_scope scope ON scope.session_id=assembly.session_id "
                "AND scope.thread_id=selection.ref_thread_id "
                "JOIN item_catalog source ON source.item_id=selection.ref_id "
                "AND source.content_hash=selection.content_hash "
                "AND source.payload_length=selection.content_length "
                "AND source.source_revision=selection.source_revision "
                "AND source.item_sequence=selection.ref_item_sequence "
                "WHERE selection.included=1 AND selection.ref_type='canonical_item' UNION "
                "SELECT peer.item_id FROM selected JOIN item_catalog item USING(item_id) "
                "JOIN item_catalog peer ON peer.message_group_id=item.message_group_id UNION "
                "SELECT turn.root_input_item_id FROM selected JOIN item_catalog item USING(item_id) "
                "JOIN turn_records turn ON turn.turn_id=item.turn_id) "
                "SELECT DISTINCT ref.resource_uri,1 FROM selected JOIN item_resource_references ref USING(item_id) "
                "WHERE ref.resource_kind='attachment' ORDER BY ref.resource_uri",
                (*[value for scope in local_scopes for value in scope], view_id, context_cutoff,
                 commit_cutoff, commit_cutoff),
            ).fetchall()
        return _attachment_references(references)

    def _project_display_resources(
        self, connection: sqlite3.Connection, *, source_owner: MutationIntentOwner,
        selection: ForkSourceSelection, mode: str, commit_cutoff: int | None = None,
        preceding: tuple[SharedForkSegment, ...] = (),
    ) -> tuple[SessionForkResourceSourceDTO, ...]:
        """预览只消费同一已解析选点；完整正文闭包由捕获核验。"""
        native = self._attachment_references_for_selection(
            connection, view_id=selection.point.source_view_id, context_cutoff=selection.context_cutoff,
            mode=mode, commit_cutoff=commit_cutoff,
        )
        if preceding:
            native += self._frozen_segment_attachments(source_owner.session_id, preceding)
        if native and self.attachment_store is None:
            raise RuntimeError("fork source 含附件，但 Saver 未注入唯一 AttachmentBlobStore")
        attachments = self.attachment_store.project_fork_attachment_sources(
            source_session_id=source_owner.session_id, source_thread_id=source_owner.thread_id, references=native,
        ) if native else ()
        return attachments

    async def read_display_point(
        self, *, source_session_id: str, source_owner: MutationIntentOwner,
        turn_id: str | None = None, item_id: str | None = None,
        upper_bound_item_id: str | None = None,
        group_item_ids: list[str] | None = None,
        source_view_id: str | None = None, source_view_revision: int | None = None,
        mode: str = "view_prefix_fork", anchor_mode: str = "inclusive", quick: bool = False,
    ) -> tuple[RolloutForkResult, tuple[SessionForkResourceSourceDTO, ...], str | None, str | None]:
        """在同一次 rollout 读取内解析来源、投影资源和消息摘要。"""
        if sum(value is not None for value in (turn_id, item_id, upper_bound_item_id, group_item_ids)) > 1:
            raise ValueError("fork source point 只能选择一种历史位置")
        if group_item_ids is not None and (
            mode != "view_prefix_fork" or anchor_mode != "inclusive" or source_view_id is None
        ):
            raise ValueError("工具整组分支必须包含实际展示的来源 view，且从组尾分支")
        boundary_conflict: Literal["reject", "suggest", "retreat"] = "reject" if quick else "suggest"
        if upper_bound_item_id is not None:
            if not quick or mode != "view_prefix_fork" or anchor_mode != "inclusive" or source_view_id is None:
                raise ValueError("空白处快捷分支必须携带实际展示的来源 view")
            boundary_conflict = "retreat"
        if mode != "view_prefix_fork" and (source_view_id is None) != (source_view_revision is None):
            raise ValueError("fork source point 必须同时携带 source view/revision")
        if mode == "view_prefix_fork" and turn_id is not None and source_view_id is None:
            raise ValueError("source-mismatch: 消息点击必须携带实际历史读取的 source view/revision")
        thread_id = source_owner.thread_id

        def read_point(
            connection: sqlite3.Connection, source_view_id: str | None, item_id: str | None,
            *, frozen: SharedForkSegment | None = None, snapshot: RolloutReadSnapshot | None = None,
            preceding: tuple[SharedForkSegment, ...] = (),
        ) -> tuple[RolloutForkResult, tuple[SessionForkResourceSourceDTO, ...], str | None, str | None]:
            if group_item_ids is not None:
                item_id = self._tool_group_anchor(connection, source_view_id, group_item_ids)
            if upper_bound_item_id is not None:
                item_id = self._anchor_at_or_before(connection, source_view_id, upper_bound_item_id)
            if mode == "view_prefix_fork" and item_id is None:
                head = connection.execute(
                    "SELECT b.head_view_id,m.history_view_revision,b.head_checkpoint_id "
                    "FROM checkpoint_namespace_state n JOIN branches b ON b.branch_id=n.active_branch_id "
                    "JOIN database_meta m ON m.singleton_id=1 WHERE n.checkpoint_ns=''",
                ).fetchone()
                if head is None or head[0] is None:
                    raise ValueError("source-mismatch: source rollout 缺少真实 active view")
                if turn_id is None and source_view_id is not None:
                    # 切换范围时前端可能只携带 view，沿用只允许当前 view 的预览。
                    point = self._resolve_fork_source(
                        source_session_id=source_session_id, source_thread_id=thread_id,
                        mode="full_rollout_copy", source_view_id=source_view_id,
                        source_view_revision=source_view_revision, anchor_item_id=None,
                        anchor_mode="inclusive", checkpoint_ns="", read_connection=connection,
                    ).point
                    return replace(point, anchor_mode=anchor_mode), (), None, None
                source_view_id = source_view_id or head[0]
                if turn_id is not None:
                    root = connection.execute(
                        "SELECT turn.root_input_item_id FROM context_view_turns turn "
                        "JOIN context_view_items member ON member.view_id=turn.view_id "
                        "AND member.item_id=turn.root_input_item_id AND member.visible=1 "
                        "WHERE turn.view_id=? AND turn.turn_id=?", (source_view_id, turn_id),
                    ).fetchone()
                    if root is None or root[0] is None:
                        raise ValueError("source-mismatch: 点击用户消息不属于展示快照 view")
                    item_id = root[0]
                else:
                    completed = self._completed_fork_anchor(connection, source_view_id)
                    if completed is None:
                        return RolloutForkResult(
                            head[2], source_view_id, head[1], anchor_mode=anchor_mode,
                        ), (), None, None
                    item_id = completed[0]
            selection = self._resolve_fork_source(
                source_session_id=snapshot.session_id if snapshot else source_session_id,
                source_thread_id=snapshot.thread_id if snapshot else thread_id,
                mode=mode, source_view_id=source_view_id,
                source_view_revision=source_view_revision if mode != "view_prefix_fork" else None,
                anchor_item_id=item_id if mode == "view_prefix_fork" else None,
                anchor_mode=anchor_mode, checkpoint_ns="", read_connection=connection,
                boundary_conflict=boundary_conflict, allow_tool_item_fork=True, frozen_segment=frozen, read_snapshot=snapshot,
                display_only=True,
            )
            resources = self._project_display_resources(
                connection, source_owner=source_owner, preceding=preceding,
                selection=selection, mode=mode, commit_cutoff=frozen.commit_cutoff if frozen else None,
            )
            point = selection.point
            kind, preview = (
                self._describe_anchor(
                    connection, source_session_id, thread_id, point.anchor_item_id, snapshot=snapshot,
                )
                if point.anchor_item_id is not None else (None, None)
            )
            return point, resources, kind, preview

        requested_items = group_item_ids or [anchor for anchor in (item_id, upper_bound_item_id) if anchor is not None]

        def read_inherited(segments: tuple[SharedForkSegment, ...]) -> tuple[RolloutForkResult, tuple[SessionForkResourceSourceDTO, ...], str | None, str | None] | None:
            if not segments:
                return None
            logical_view = f"fork:{thread_id}"
            if source_view_id not in (None, logical_view) and all(segment.view_id != source_view_id for segment in segments):
                # 已物化分支的历史页用本地 view 标识整个展示窗口。
                try:
                    with self._context_reader.open_snapshot(source_session_id, thread_id) as target:
                        logical_view = self._context_reader.active_view_id(target)
                except RolloutNotMaterializedError:
                    return None
            for index in range(len(segments) - 1, -1, -1):
                segment = segments[index]
                if source_view_id not in (None, logical_view, segment.view_id):
                    continue
                with self._context_reader.open_frozen_segment(source_session_id, segment) as (snapshot, chain):
                    anchors = requested_items
                    if turn_id is not None:
                        root = snapshot.connection.execute(
                            "SELECT root_input_item_id FROM context_view_turns WHERE view_id=? AND turn_id=?",
                            (segment.view_id, turn_id),
                        ).fetchone()
                        if root is None or root[0] is None:
                            continue
                        anchors = [root[0]]
                    if all(self._context_reader.inspect_item_metadata(
                        snapshot, chain, item_id=anchor, message_id=None,
                    ) is not None for anchor in anchors):
                        return read_point(
                            snapshot.connection, segment.view_id, anchors[0],
                            frozen=segment, snapshot=snapshot, preceding=segments[:index],
                        )
            return None

        def read_display() -> tuple[RolloutForkResult, tuple[SessionForkResourceSourceDTO, ...], str | None, str | None]:
            storage = self._storage.storage
            # 同步快照自己持有共享文件锁并处理首次升级，定位、等待与关闭均在同一 worker。
            with storage._path_resolver.thread_resolution_scope():
                self._require_thread_owner(source_session_id, source_owner)
                preceding = self._context_reader.shared_fork_segments(source_session_id, thread_id)
                if mode == "view_prefix_fork" and (requested_items or turn_id is not None):
                    inherited = read_inherited(preceding)
                    if inherited is not None:
                        return inherited
                if source_view_id is None and turn_id is None and item_id is None:
                    storage.initialize_empty_source(source_session_id, thread_id, "")
                try:
                    with storage.read_connection(source_session_id, thread_id) as connection:
                        return read_point(connection, source_view_id, item_id, preceding=preceding)
                except RolloutNotMaterializedError as error:
                    raise ValueError("source-mismatch: 点击位置不属于已提交的来源历史") from error

        async with self._source_read_admission(source_session_id):
            return await run_sync_shielded(read_display)

    @staticmethod
    def _tool_group_anchor(
        connection: sqlite3.Connection, view_id: str, item_ids: list[str],
    ) -> str:
        members = connection.execute(
            "SELECT item.item_id,item.semantic_kind,item.turn_id,item.execution_id,"
            "json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
            "FROM json_each(?) selected "
            "CROSS JOIN item_catalog item ON item.item_id=selected.value "
            "CROSS JOIN context_membership_items member ON member.item_sequence=item.item_sequence "
            "CROSS JOIN context_view_item_blocks block ON block.block_id=member.block_id "
            "WHERE block.view_id=? AND member.visible=1 AND member.context_selected=1 "
            "AND item.status='completed' AND item.semantic_kind IN ('tool_call','tool_result') "
            "ORDER BY member.context_ordinal",
            (json.dumps(item_ids), view_id),
        ).fetchall()
        if (
            len(members) < 2 or len(members) != len(item_ids)
            or len({member[0] for member in members}) != len(item_ids)
            or len({member[1:] for member in members}) != 1
            or members[0][-1] is None
        ):
            raise ValueError("source-mismatch: 所选工具不是同一来源 view 中已提交的同类工具组")
        return members[-1][0]

    @staticmethod
    def _anchor_at_or_before(
        connection: sqlite3.Connection, view_id: str, upper_bound_item_id: str,
    ) -> str:
        boundary = connection.execute(
            "SELECT refs.block_ordinal, member.member_index, member.context_selected FROM context_membership_item_ids member "
            "CROSS JOIN context_view_item_blocks refs USING(block_id) "
            "WHERE member.item_id=? AND refs.view_id=? AND member.visible=1",
            (upper_bound_item_id, view_id),
        ).fetchone()
        if boundary is None:
            raise ValueError("source-mismatch: 空白处上界不属于实际展示的来源 view")
        block_ordinal, member_index, selected = boundary
        if selected:
            return upper_bound_item_id
        candidate = connection.execute(
            "SELECT member.item_id FROM context_view_item_blocks refs "
            "CROSS JOIN context_membership_item_ids member USING(block_id) "
            "WHERE refs.view_id=? AND refs.block_ordinal<=? "
            "AND (refs.block_ordinal<? OR member.member_index<?) AND member.visible=1 AND member.context_selected=1 "
            "ORDER BY refs.block_ordinal DESC,member.member_index DESC LIMIT 1",
            (view_id, block_ordinal, block_ordinal, member_index),
        ).fetchone()
        if candidate is None:
            raise ValueError("fork_source_not_selectable: 该历史位置前没有可分支内容")
        return candidate[0]

    @staticmethod
    def _locate_item_view(
        connection: sqlite3.Connection, *, checkpoint_ns: str,
        item_id: str, view_id: str | None,
    ) -> str | None:
        """按显式 view 或反向成员索引找候选，随后定点验证候选分支的 namespace。"""
        if view_id is None:
            candidates = connection.execute(
                "SELECT view.view_id,view.branch_id FROM context_membership_item_ids member "
                "CROSS JOIN context_view_item_blocks refs USING(block_id) "
                "CROSS JOIN context_views view USING(view_id) "
                "WHERE member.item_id=? AND member.visible=1 AND member.context_selected=1 "
                "AND view.view_kind<>'checkpoint_messages' ORDER BY view.creation_sequence DESC",
                (item_id,),
            )
        else:
            member = find_selected_member(connection, view_id, item_id)
            candidates = [(view_id, member[1])] if member is not None and member[2] != "checkpoint_messages" else ()
        for candidate, branch in candidates:
            if connection.execute(
                "WITH RECURSIVE parents(branch_id) AS (SELECT ? UNION "
                "SELECT b.parent_branch_id FROM parents JOIN branches b USING(branch_id) "
                "WHERE b.parent_branch_id IS NOT NULL) "
                "SELECT 1 FROM parents p WHERE EXISTS ("
                "SELECT 1 FROM checkpoint_namespace_state WHERE checkpoint_ns=? AND active_branch_id=p.branch_id) "
                "OR EXISTS (SELECT 1 FROM checkpoints WHERE checkpoint_ns=? AND branch_id=p.branch_id) LIMIT 1",
                (branch, checkpoint_ns, checkpoint_ns),
            ).fetchone():
                return candidate
        return None

    def describe_anchor(self, owner: MutationIntentOwner, item_id: str) -> tuple[str, str]:
        with self._context_reader.open_inherited_history_item(
            owner.session_id, owner.thread_id, item_id=item_id, message_id=None,
        ) as inherited:
            if inherited is not None:
                snapshot, _ = inherited
                return self._describe_anchor(
                    snapshot.connection, snapshot.session_id, snapshot.thread_id, item_id,
                    checkpoint_ns=snapshot.checkpoint_ns, snapshot=snapshot,
                )
        with self._storage.storage.read_connection(owner.session_id, owner.thread_id, "") as connection:
            return self._describe_anchor(connection, owner.session_id, owner.thread_id, item_id)

    def _describe_anchor(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str, item_id: str,
        *, checkpoint_ns: str = "", snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[str, str]:
        row = connection.execute(
            "SELECT item.semantic_kind, CASE WHEN item.semantic_kind IN ('user_input', 'assistant_output') "
            "THEN COALESCE(projection.content, '') ELSE '' END "
            "FROM item_catalog item LEFT JOIN item_projections projection USING(item_sequence) "
            "WHERE item.item_id=?",
            (item_id,),
        ).fetchone()
        if row is None:
            raise ValueError("fork 截止 Item 缺少历史投影")
        text = self._storage.storage.read_projection_texts(
            snapshot.session_id if snapshot else session_id, snapshot.thread_id if snapshot else thread_id,
            ((item_id, row[1]),), checkpoint_ns=checkpoint_ns, snapshot=snapshot,
            connection=connection if snapshot is None else None,
        )[item_id]
        return row[0], " ".join(text[:180].split())

    @staticmethod
    def _completed_fork_anchor(connection: sqlite3.Connection, view_id: str) -> tuple[str, str, str, int] | None:
        completed = connection.execute(
            "SELECT boundary.item_id,turn.session_id,turn.thread_id,boundary.context_ordinal "
            "FROM context_view_turns member JOIN turn_records turn ON turn.turn_id=member.turn_id "
            "JOIN context_view_items boundary ON boundary.view_id=member.view_id "
            "AND boundary.item_id=CASE turn.status WHEN 'completed_empty' THEN turn.root_input_item_id ELSE turn.final_item_id END "
            "AND boundary.visible=1 AND boundary.context_selected=1 "
            "WHERE member.view_id=? AND turn.status IN ('completed','completed_empty') "
            "ORDER BY boundary.context_ordinal DESC LIMIT 1", (view_id,),
        ).fetchone()
        if completed is None and connection.execute(
            "SELECT 1 FROM context_view_turns WHERE view_id=? LIMIT 1", (view_id,),
        ).fetchone() is None:
            completed = connection.execute(
                "SELECT member.item_id,execution.session_id,execution.thread_id,member.context_ordinal "
                "FROM context_view_items member JOIN item_catalog item ON item.item_id=member.item_id "
                "JOIN executions execution ON execution.execution_id=item.execution_id "
                "WHERE member.view_id=? AND member.visible=1 AND member.context_selected=1 AND execution.execution_origin='internal' "
                "AND execution.outcome IN ('completed','completed_empty') "
                "ORDER BY member.context_ordinal DESC LIMIT 1", (view_id,),
            ).fetchone()
        return completed

    @staticmethod
    def _empty_fork_checkpoint_source(
        connection: sqlite3.Connection, *, session_id: str, thread_id: str,
        checkpoint_ns: str, source_view_id: str, source_checkpoint_id: str | None,
    ) -> tuple[str, str | None]:
        """沿本地冻结 bootstrap 关系定位空上下文，不恢复历史执行。"""
        checkpoint_id = source_checkpoint_id
        visited: set[str] = set()
        while checkpoint_id is not None:
            if checkpoint_id in visited:
                raise ValueError("source-mismatch: fork checkpoint 冻结关系存在循环")
            visited.add(checkpoint_id)
            checkpoint = connection.execute(
                "SELECT view_id,metadata_json FROM checkpoints "
                "WHERE checkpoint_id=? AND checkpoint_ns=? AND status='active'",
                (checkpoint_id, checkpoint_ns),
            ).fetchone()
            if checkpoint is None:
                raise ValueError("source-mismatch: fork checkpoint 冻结关系缺少本地 checkpoint")
            metadata = json.loads(checkpoint[1])
            materialization_id = metadata.get("fork_materialization_id")
            if materialization_id is None:
                return (checkpoint[0], checkpoint_id) if len(visited) > 1 else (source_view_id, None)
            journal = connection.execute(
                "SELECT target_session_id,target_thread_id,source_session_id,source_thread_id,source_checkpoint_id "
                "FROM fork_materializations WHERE materialization_id=? AND checkpoint_ns=? "
                "AND status IN ('prepared','target_committed','committed')",
                (materialization_id, checkpoint_ns),
            ).fetchone()
            if (journal is None or metadata.get("source") != "fork"
                    or metadata.get("backyard_execution_binding") is not None
                    or metadata.get("fork_context_checkpoint_id") != journal[4]):
                raise ValueError("source-mismatch: fork checkpoint 与冻结物化 journal 不一致")
            for historical_owner in (journal[:2], journal[2:4]):
                require_historical_scope(
                    connection, *historical_owner, current_owner=(session_id, thread_id),
                )
            checkpoint_id = journal[4]
        return source_view_id, None

    def _resolve_fork_source(
        self, *, source_session_id: str, source_thread_id: str, mode: str,
        source_view_id: str | None, source_view_revision: int | None,
        anchor_item_id: str | None, anchor_mode: str, checkpoint_ns: str,
        boundary_conflict: Literal["reject", "suggest", "retreat"] = "reject",
        allow_tool_item_fork: bool = False,
        read_connection: sqlite3.Connection | None = None,
        frozen_segment: SharedForkSegment | None = None,
        read_snapshot: RolloutReadSnapshot | None = None,
        display_only: bool = False,
    ) -> ForkSourceSelection:
        """三种公开 mode 共用同一冻结索引解析入口。"""
        if mode not in {"last_completed_turn_fork", "view_prefix_fork", "full_rollout_copy"}:
            raise ValueError(f"不支持的 fork mode: {mode}")
        if anchor_mode not in {"inclusive", "before"}:
            raise ValueError("fork anchor_mode 必须是 inclusive 或 before")
        with (nullcontext(read_connection) if read_connection is not None else self._storage.storage.read_connection(
            source_session_id, source_thread_id, checkpoint_ns,
        )) as connection:
            head = connection.execute(
                "SELECT b.head_view_id,b.head_checkpoint_id,m.history_view_revision "
                "FROM checkpoint_namespace_state n JOIN branches b ON b.branch_id=n.active_branch_id "
                "JOIN database_meta m ON m.singleton_id=1 WHERE n.checkpoint_ns=?", (checkpoint_ns,),
            ).fetchone()
            if head is None or head[0] is None:
                raise ValueError("source-mismatch: source rollout 缺少真实 active view")
            active_view, source_checkpoint_id, revision = head
            if source_view_revision is not None and (
                type(source_view_revision) is not int or source_view_revision != revision
            ):
                raise ValueError("source-mismatch: source view revision 已变化")
            if mode == "view_prefix_fork":
                selector = ForkItemSelector(item_id=anchor_item_id, view_id=source_view_id, anchor_mode=anchor_mode)
                source_view_id = self._locate_item_view(
                    connection, checkpoint_ns=checkpoint_ns, item_id=selector.item_id, view_id=selector.view_id,
                )
                if source_view_id is None:
                    raise ValueError("source-mismatch: 点击 item 不属于冻结 source view 的有效上下文或来源 namespace")
            else:
                if source_view_id is not None and source_view_id != active_view:
                    raise ValueError("source-mismatch: source point 已不是 active view")
                source_view_id = active_view
            if mode == "full_rollout_copy":
                if anchor_item_id is not None or anchor_mode != "inclusive":
                    raise ValueError("full_rollout_copy 不能携带截断锚点")
            elif mode == "last_completed_turn_fork":
                completed = self._completed_fork_anchor(connection, source_view_id)
                if completed is None:
                    if connection.execute(
                        "SELECT 1 FROM context_view_items WHERE view_id=? AND visible=1 LIMIT 1", (source_view_id,),
                    ).fetchone() is not None or connection.execute(
                        "SELECT 1 FROM context_view_turns WHERE view_id=? LIMIT 1", (source_view_id,),
                    ).fetchone() is not None:
                        raise ValueError("fork_source_not_completed: active view 没有已完成的安全截止点")
                    empty_source_view, frozen_empty_checkpoint = self._empty_fork_checkpoint_source(
                        connection, session_id=source_session_id, thread_id=source_thread_id,
                        checkpoint_ns=checkpoint_ns, source_view_id=source_view_id,
                        source_checkpoint_id=source_checkpoint_id,
                    )
                    empty_checkpoint = connection.execute(
                        "WITH RECURSIVE lineage(view_id) AS (SELECT ? UNION SELECT view.parent_view_id "
                        "FROM context_views view JOIN lineage ON lineage.view_id=view.view_id WHERE view.parent_view_id IS NOT NULL) "
                        "SELECT cp.checkpoint_id,execution.session_id,execution.thread_id,execution.execution_id,"
                        "execution.job_id,execution.admission_idempotency_key,execution.admission_payload_hash,cp.metadata_json "
                        "FROM checkpoints cp JOIN lineage ON lineage.view_id=cp.view_id "
                        "JOIN executions execution ON execution.execution_id=json_extract(cp.metadata_json,'$.backyard_execution_binding.execution_id') "
                        "WHERE cp.checkpoint_ns=? AND cp.status='active' "
                        "AND (? IS NULL OR cp.checkpoint_id=?) AND execution.execution_origin='internal' "
                        "AND execution.turn_id IS NULL AND execution.outcome IN ('completed','completed_empty') "
                        "AND NOT EXISTS(SELECT 1 FROM context_view_items member WHERE member.view_id=cp.view_id AND member.visible=1) "
                        "AND NOT EXISTS(SELECT 1 FROM checkpoint_channels channel JOIN context_view_items member "
                        "ON member.view_id=channel.context_view_id WHERE channel.checkpoint_id=cp.checkpoint_id AND member.visible=1) "
                        "ORDER BY cp.commit_id DESC LIMIT 1",
                        (empty_source_view, checkpoint_ns, frozen_empty_checkpoint, frozen_empty_checkpoint),
                    ).fetchone()
                    if empty_checkpoint is None:
                        if connection.execute("SELECT 1 FROM executions LIMIT 1").fetchone() is not None:
                            raise ValueError("fork_source_not_completed: 空 view 缺少精确完成的 internal checkpoint/admission")
                        source_checkpoint_id = None
                    else:
                        source_checkpoint_id, historical_session, historical_thread, execution_id, job_id, admission_key, admission_hash, metadata = empty_checkpoint
                        if json.loads(metadata).get("backyard_execution_binding") != {
                            "execution_id": execution_id, "job_id": job_id,
                            "admission_idempotency_key": admission_key, "admission_payload_hash": admission_hash,
                        }:
                            raise ValueError("source-mismatch: 空 internal checkpoint 与冻结 admission identity 不一致")
                        admission = self._storage.executions._read_execution_admission_connection(
                            connection, session_id=historical_session, thread_id=historical_thread,
                            execution_id=execution_id, checkpoint_ns=checkpoint_ns,
                        )
                        self._storage.executions.execution_admission_cursor(admission, connection=connection, checkpoint_ns=checkpoint_ns)
                else:
                    require_historical_scope(connection, completed[1], completed[2])
                expected_anchor = completed[0] if completed is not None else None
                if anchor_item_id is not None and anchor_item_id != expected_anchor:
                    raise ValueError("source-mismatch: last_completed_turn_fork 自动截止点与冻结 source point 不一致")
                anchor_item_id = expected_anchor
            cutoff = None
            bindings: tuple[ToolResultBinding, ...] = ()
            missing_tool_results: tuple[MissingToolResult, ...] = ()
            if anchor_item_id is not None:
                anchor_row = find_selected_member(connection, source_view_id, anchor_item_id)
                if anchor_row is None or anchor_row[0] is None:
                    raise ValueError("source-mismatch: 点击 item 不属于冻结 source view 的有效上下文")
                context_ordinal, _, _, anchor_kind = anchor_row
                cutoff = context_ordinal - int(anchor_mode == "before")
                prefix_sql = EFFECTIVE_PREFIX_SQL
                prefix_parameters = (source_view_id, cutoff)
                if frozen_segment is not None:
                    prefix_sql = (
                        f"SELECT prefix.* FROM ({prefix_sql}) prefix JOIN item_catalog item USING(item_id) "
                        "WHERE item.commit_id<=?"
                    )
                    prefix_parameters = (*prefix_parameters, frozen_segment.commit_cutoff)
                visible_sequences, declarations = read_selected_tool_carriers(
                    connection, prefix_sql, prefix_parameters,
                )
                try:
                    bindings = ToolProtocolBoundary(
                        connection, visible_sequences, selected_declarations=declarations,
                    ).validate(len(visible_sequences))
                except ToolProtocolBoundaryConflict as error:
                    if (boundary_conflict == "retreat" and error.missing_results
                            and anchor_kind not in {"tool_call", "tool_result"}):
                        # 退到最近的工具 Item 只去掉非工具尾部，同一选集内的工具配对证明仍可用。
                        anchor_item_id, anchor_kind, cutoff = connection.execute(
                            f"SELECT prefix.item_id,item.semantic_kind,prefix.context_ordinal FROM ({EFFECTIVE_PREFIX_SQL}) prefix "
                            "JOIN item_catalog item USING(item_id) "
                            "WHERE item.semantic_kind IN ('tool_call','tool_result') "
                            "ORDER BY prefix.context_ordinal DESC LIMIT 1", (source_view_id, cutoff),
                        ).fetchone()
                        anchor_mode = "inclusive"
                    if (allow_tool_item_fork and mode == "view_prefix_fork" and error.missing_results
                        and (anchor_kind in {"tool_call", "tool_result"} or (
                            frozen_segment is not None and all(
                                result.call_item_id in frozen_segment.missing_tool_item_ids
                                for result in error.missing_results
                            )
                        ))):
                        # manifest 中的 ModelCall ID 还须绑定到原执行，才能授权冻结缺失结果。
                        invalid_call = connection.execute(
                            "SELECT item.item_id FROM json_each(?) missing JOIN item_catalog item ON item.item_id=missing.value "
                            "LEFT JOIN executions execution ON execution.execution_id=item.execution_id AND execution.turn_id IS item.turn_id "
                            "LEFT JOIN model_calls call ON call.model_call_id="
                            "json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
                            "AND (call.session_id,call.thread_id,call.execution_id)="
                            "(execution.session_id,execution.thread_id,execution.execution_id) "
                            "WHERE call.model_call_id IS NULL LIMIT 1",
                            (json.dumps([result.call_item_id for result in error.missing_results]),),
                        ).fetchone()
                        if invalid_call is not None:
                            raise ToolProtocolBoundaryConflict(
                                "tool-protocol-boundary-conflict: 工具声明缺少同归属 ModelCall",
                                safe_anchors=(), integrity_failure=True,
                            ) from error
                        missing_tool_results = error.missing_results
                        bindings = error.result_bindings
                    elif error.integrity_failure or mode != "view_prefix_fork" or boundary_conflict == "reject":
                        raise
                    else:
                        # 在首个被排除的工具声明前结束，保留同组内更早提交的正文。
                        safe = next(anchor for anchor in error.safe_anchors if anchor.cutoff_index < len(visible_sequences))
                        safe_item_id = next(iter(declarations[visible_sequences[safe.cutoff_index]].values()))
                        if boundary_conflict == "suggest":
                            kind, preview = self._describe_anchor(
                                connection, source_session_id, source_thread_id, safe_item_id,
                                checkpoint_ns=checkpoint_ns, snapshot=read_snapshot,
                            )
                            raise ForkSourceBoundaryConflict(
                                error, source_view_id=source_view_id, anchor_item_id=safe_item_id,
                                anchor_kind=kind, anchor_preview=preview,
                            ) from error
                        # 闭合校验按有效上下文坐标计算，不能用展示位置取前一项。
                        safe_cutoff = effective_prefix_cutoff(connection, source_view_id, safe_item_id, before=True)
                        nearest = connection.execute(
                            f"SELECT item_id,context_ordinal FROM ({EFFECTIVE_PREFIX_SQL}) ORDER BY context_ordinal DESC LIMIT 1",
                            (source_view_id, safe_cutoff),
                        ).fetchone()
                        if nearest is None:
                            raise ValueError("fork_source_not_selectable: 该历史位置前没有可分支内容") from error
                        anchor_item_id, cutoff = nearest
                        anchor_mode = "inclusive"
                # 精确 Item 允许没有可复用的 checkpoint。预览只展示切点和资源，
                # 具体 seed 由提交时的冻结快照选择；完成边界仍须验证 checkpoint。
                if display_only and mode == "view_prefix_fork":
                    source_checkpoint_id = None
                else:
                    selected_checkpoint = connection.execute(
                        "WITH RECURSIVE lineage(view_id) AS (SELECT ? UNION "
                        "SELECT view.parent_view_id FROM context_views view JOIN lineage "
                        "ON view.view_id=lineage.view_id WHERE view.parent_view_id IS NOT NULL), "
                        f"prefix AS MATERIALIZED ({prefix_sql}), "
                        "executions AS MATERIALIZED (SELECT DISTINCT item.execution_id FROM prefix "
                        "CROSS JOIN item_catalog item USING(item_id) WHERE item.execution_id IS NOT NULL), "
                        "candidates AS MATERIALIZED (SELECT cp.checkpoint_id,cp.view_id,cp.commit_id "
                        "FROM lineage CROSS JOIN checkpoints cp USING(view_id) "
                        "WHERE cp.checkpoint_ns=? AND cp.status='active' "
                        "AND (? IS NULL OR cp.commit_id<=?) "
                        "AND (json_type(cp.metadata_json,'$.backyard_execution_binding') IS NULL OR "
                        "json_extract(cp.metadata_json,'$.backyard_execution_binding.execution_id') IN (SELECT execution_id FROM executions))), "
                        "incompatible_views AS MATERIALIZED (SELECT views.view_id FROM "
                        "(SELECT DISTINCT view_id FROM candidates) views WHERE EXISTS ("
                        "SELECT 1 FROM context_view_item_blocks refs CROSS JOIN context_membership_item_ids member USING(block_id) "
                        "WHERE refs.view_id=views.view_id AND member.visible=1 AND member.context_selected=1 "
                        "AND member.item_id NOT IN (SELECT item_id FROM prefix))) "
                        "SELECT cp.checkpoint_id FROM candidates cp WHERE cp.view_id NOT IN (SELECT view_id FROM incompatible_views) "
                        "ORDER BY cp.commit_id DESC LIMIT 1",
                        (source_view_id, *prefix_parameters, checkpoint_ns,
                         frozen_segment.commit_cutoff if frozen_segment else None,
                         frozen_segment.commit_cutoff if frozen_segment else None),
                    ).fetchone()
                    source_checkpoint_id = selected_checkpoint[0] if selected_checkpoint is not None else None
                if mode == "last_completed_turn_fork" and source_checkpoint_id is None:
                    raise ValueError("source-mismatch: 完成截止点缺少同 lineage、成员和执行绑定的 checkpoint")
            point = RolloutForkResult(
                source_checkpoint_id=source_checkpoint_id, source_view_id=source_view_id,
                source_view_revision=revision, anchor_item_id=anchor_item_id, anchor_mode=anchor_mode,
            )
            return ForkSourceSelection(point, cutoff, bindings, missing_tool_results)
