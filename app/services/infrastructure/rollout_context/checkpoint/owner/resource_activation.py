"""Saver 侧的 activation snapshot 持久化 port（9.3）。

本 mixin 只把 coordinator 冻结的内存 snapshot 交给唯一 storage owner，并在
``assembly_sealed`` 事务里原子绑定 activation snapshot 与 assembly 的
模型调用身份，同时提供幂等重试的只读核对。它不做 stat/scan/read/HTTP
fetch/memory-provider lookup，也不回退当前 Registry。

每个 Saver 始终持有基于同一 storage/detail store 的唯一 activation store。
"""

from __future__ import annotations

import sqlite3
from contextlib import nullcontext
from typing import TYPE_CHECKING
from uuid import UUID

from app.core.execution_admission_context import require_current_execution_admission
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.resource_activation import (
    FrozenResourceBody,
    ResourceActivationSnapshotRef,
    ResourceProvenanceRef,
)
from app.services.infrastructure.mcp.extension_catalog import (
    MCP_TOOL_CATALOG_RESOURCE_ID,
    ExtensionCatalogBindingError,
    ExtensionCatalogUnavailableError,
)
from app.services.infrastructure.mcp.frozen_catalog import (
    FrozenExtensionDispatch,
    FrozenToolCatalog,
    restore_frozen_extension_dispatch,
    restore_frozen_tool_catalog,
)
from app.services.infrastructure.rollout_context.activation.body import (
    ResourceActivationBodyStore,
)
from app.services.infrastructure.rollout_context.activation.common import (
    ResourceActivationStoreError,
)
from app.services.infrastructure.rollout_context.activation.store import (
    ResourceActivationStore,
)
from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
    activation_payload_key,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    SkillCatalogActivationSnapshot,
    SkillCatalogSnapshotConflict,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.skill_catalog import (
    skill_catalog_from_activation,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.assembly.reader import (
        AppliedSourceVersion,
    )


class _ActivationBinding:
    """assembly 事务内的 activation 绑定参与者（唯一 Saver 准备）。"""

    def __init__(
        self,
        *,
        store: ResourceActivationStore,
        snapshot: ResourceActivationSnapshotRef,
        lineage_detail_ref: DetailRef,
    ) -> None:
        self._store = store
        self._snapshot = snapshot
        self._lineage_detail_ref = lineage_detail_ref

    @property
    def snapshot(self) -> ResourceActivationSnapshotRef:
        return self._snapshot

    def bind_assembly(
        self,
        connection: sqlite3.Connection,
        *,
        assembly_id: str,
    ) -> None:
        self._store.persist_snapshot(
            connection,
            self._snapshot,
            lineage_detail_ref=self._lineage_detail_ref,
        )
        self._store.bind_assembly(
            connection,
            snapshot=self._snapshot,
            assembly_id=assembly_id,
        )


class ResourceActivationOwnerMixin:
    """Saver 对 activation catalog 的 owner 边界。"""

    _resource_activation_store: ResourceActivationStore

    def _activation_store(self) -> ResourceActivationStore:
        return self._resource_activation_store

    def read_resource_activation_payload(
        self, snapshot: ResourceActivationSnapshotRef, binding: ResourceProvenanceRef, *,
        storage_owner: tuple[str, str], checkpoint_ns: str = "",
        read_snapshot: RolloutReadSnapshot | None = None,
    ) -> object:
        """正文读取复用同一 storage/detail owner，不读当前 Registry 或来源。"""
        return ResourceActivationBodyStore(self._storage, self._detail_store).read_payload(
            snapshot=snapshot, binding=binding,
            storage_owner=storage_owner,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            read_snapshot=read_snapshot,
        )

    def retain_rendered_sources(
        self, session_id: str, thread_id: str, *, checkpoint_ns: str, contents: tuple[str, ...],
    ) -> None:
        """只保留不能从单个 activation facet 还原的已选正文，共用来源版本的引用与回收。"""
        ResourceActivationBodyStore(self._storage, self._detail_store).write_resource_bodies(
            owner_session_id=session_id, owner_thread_id=thread_id,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            payloads=tuple(FrozenResourceBody({"content": content}) for content in contents),
        )

    def read_applied_resource_sources(
        self, session_id: str, thread_id: str, *, checkpoint_ns: str, source_id: str, source_kind: str,
        assembly_id: str | None, inherited_only: bool, include_history: bool,
        visible_refs: frozenset[tuple[str, str]] | None = None,
    ) -> tuple[tuple[AppliedSourceVersion, object], ...]:
        return ResourceActivationBodyStore(self._storage, self._detail_store).read_applied_sources(
            session_id, thread_id, checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            source_id=source_id, source_kind=source_kind, assembly_id=assembly_id, inherited_only=inherited_only,
            include_history=include_history, visible_refs=visible_refs,
        )

    def load_tool_call_resource_activation(
        self, session_id: str, *, thread_id: str, tool_call_id: str,
        model_call_id: str | None = None, checkpoint_ns: str = "", read_snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[ResourceActivationSnapshotRef, str]:
        """tool_call 只按 canonical assistant provenance 定位原 model-call/assembly。"""
        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        with (
            self._storage.storage.open_read_snapshot(session_id, thread_id, checkpoint_ns)
            if read_snapshot is None else nullcontext(read_snapshot)
        ) as current:
            try:
                active = self._active_tool_call_context(
                    session_id, thread_id=thread_id, tool_call_id=tool_call_id,
                    model_call_id=model_call_id, checkpoint_ns=checkpoint_ns,
                )
                if active is not None:
                    assembly, selection = active
                    if selection.activation is None:
                        raise RuntimeError("tool_call 原派发缺少冻结资源快照")
                    return selection.activation, assembly.model_call_id
                manifest, emitting_call_id = self._read_tool_call_context_manifest(
                    session_id, thread_id=thread_id, tool_call_id=tool_call_id,
                    model_call_id=model_call_id, checkpoint_ns=checkpoint_ns, snapshot=current,
                )
            except RuntimeError as error:
                raise ExtensionCatalogUnavailableError(str(error)) from error
            snapshot = self.load_sealed_resource_activation(
                session_id, thread_id=thread_id, assembly_id=manifest["assembly_id"],
                model_call_id=manifest["model_call_id"],
                checkpoint_ns=checkpoint_ns, snapshot=current,
            )
            return snapshot, emitting_call_id

    def load_tool_call_skill_catalog(
        self, session_id: str, *, thread_id: str, tool_call_id: str, skill_name: str | None = None,
        skill_uri: str | None = None,
        model_call_id: str | None = None, checkpoint_ns: str = "",
    ) -> SkillCatalogActivationSnapshot:
        """按原调用的目录解析所选 Skill；catalog、metadata 和正文共用读取快照。"""
        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        try:
            with self._storage.storage.open_read_snapshot(session_id, thread_id, checkpoint_ns) as current:
                activation, _ = self.load_tool_call_resource_activation(
                    session_id, thread_id=thread_id, tool_call_id=tool_call_id,
                    model_call_id=model_call_id, checkpoint_ns=checkpoint_ns, read_snapshot=current,
                )
                catalog = skill_catalog_from_activation(
                    activation, lambda frozen, binding: self.read_resource_activation_payload(
                        frozen, binding, storage_owner=(session_id, thread_id),
                        checkpoint_ns=checkpoint_ns, read_snapshot=current,
                    ),
                    skill_name=skill_name, skill_uri=skill_uri,
                )
        except (ExtensionCatalogBindingError, ResourceActivationStoreError) as error:
            raise SkillCatalogSnapshotConflict(
                "skill-catalog-snapshot-conflict: 原 tool-call 的冻结 Skill 正文无法恢复"
            ) from error
        if catalog is None:
            raise SkillCatalogSnapshotConflict("skill-catalog-snapshot-conflict: 原 tool-call 缺少冻结 Skill catalog")
        return catalog

    def load_tool_call_extension_catalog(
        self, session_id: str, *, thread_id: str, tool_call_id: str,
        model_call_id: str | None = None, checkpoint_ns: str = "",
    ) -> FrozenToolCatalog:
        """恢复原调用的完整目录，所有定义正文共用一次 rollout 读取快照。"""
        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        body_store = ResourceActivationBodyStore(self._storage, self._detail_store)
        with self._storage.storage.open_read_snapshot(session_id, thread_id, checkpoint_ns) as current:
            activation, _ = self.load_tool_call_resource_activation(
                session_id, thread_id=thread_id, tool_call_id=tool_call_id,
                model_call_id=model_call_id, checkpoint_ns=checkpoint_ns, read_snapshot=current,
            )
            return restore_frozen_tool_catalog(
                activation, lambda frozen, binding: body_store.read_payload(
                    snapshot=frozen, binding=binding, storage_owner=(session_id, thread_id),
                    checkpoint_ns=checkpoint_ns, read_snapshot=current,
                ),
            )

    def resolve_extension_dispatch_for_tool_call(
        self, session_id: str, *, thread_id: str, tool_call_id: str,
        model_call_id: str | None = None, checkpoint_ns: str = "",
    ) -> FrozenExtensionDispatch:
        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        with self._storage.storage.open_read_snapshot(session_id, thread_id, checkpoint_ns) as current:
            snapshot, model_call_id = self.load_tool_call_resource_activation(
                session_id, thread_id=thread_id, tool_call_id=tool_call_id, model_call_id=model_call_id,
                checkpoint_ns=checkpoint_ns, read_snapshot=current,
            )
            return self.extension_dispatch(snapshot, model_call_id, checkpoint_ns=checkpoint_ns, read_snapshot=current)

    def extension_dispatch(
        self, snapshot: ResourceActivationSnapshotRef, model_call_id: str, *, checkpoint_ns: str = "",
        read_snapshot: RolloutReadSnapshot | None = None,
    ) -> FrozenExtensionDispatch:
        parents = tuple(
            binding for binding in snapshot.bindings
            if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID
        )
        if len(parents) != 1:
            raise ExtensionCatalogUnavailableError("tool_call sealed snapshot 缺少唯一 MCP parent")
        binding = parents[0]
        # 同一次准备已校验目录指引。冷恢复仍只读传入快照对应的原始正文。
        writes = self.active_writes() if read_snapshot is None and not checkpoint_ns else None
        if writes is not None and writes.selection.activation is snapshot:
            payload = writes.selection.payloads[activation_payload_key(snapshot, binding)]
        else:
            payload = self.read_resource_activation_payload(
                snapshot, binding, storage_owner=(snapshot.owner_session_id, snapshot.owner_thread_id),
                checkpoint_ns=checkpoint_ns, read_snapshot=read_snapshot,
            )
        dispatch = restore_frozen_extension_dispatch(
            snapshot=snapshot, binding=binding, payload=payload,
            model_call_id=model_call_id,
        )
        return FrozenExtensionDispatch(snapshot, binding, dispatch)

    def require_provider_resource_activation(
        self,
        snapshot: ResourceActivationSnapshotRef,
        *,
        session_id: str,
        thread_id: str,
        execution_id: str,
        turn_id: str | None,
        model_call_id: str,
        checkpoint_ns: str = "",
    ) -> None:
        """正式 Provider seal 只消费同一 admission 下已经冻结的资源事实。"""

        if not isinstance(model_call_id, str):
            raise TypeError("provider context 需要真实 model_call UUID")
        UUID(model_call_id)
        if not isinstance(snapshot, ResourceActivationSnapshotRef):
            raise TypeError("provider context 需要 typed frozen activation snapshot")
        admission = require_current_execution_admission(langgraph_thread_id=thread_id)
        expected = (session_id, thread_id, execution_id, turn_id)
        if (admission.session_id, admission.thread_id, admission.execution_id, admission.turn_id) != expected:
            raise RuntimeError("provider context 与当前 execution admission 不一致")
        if (snapshot.owner_session_id, snapshot.owner_thread_id, snapshot.execution_id, snapshot.turn_id) != expected:
            raise ValueError("resource-activation-snapshot-conflict: Provider snapshot owner 与 admission 不一致")
        model_bound = snapshot.activation_policy.has_model_call_boundary()
        if (snapshot.snapshot_kind == "model_call") != model_bound or (
            model_bound and snapshot.model_call_id != model_call_id
        ):
            raise ValueError("resource-activation-snapshot-conflict: Provider snapshot 与真实 model-call 不一致")
        # 原 Turn 已核实同一个不可变快照。新模型边界与冷恢复仍从存储核对。
        writes = self.active_writes() if not checkpoint_ns and not model_bound else None
        if writes is not None and writes.selection.activation is snapshot:
            return
        if writes is not None:
            self._activation_store().require_execution_snapshot(snapshot, checkpoint_ns=checkpoint_ns)
            return
        frozen = self.read_resource_activation_snapshot(
            session_id, thread_id=thread_id,
            activation_snapshot_id=snapshot.activation_snapshot_id,
            checkpoint_ns=checkpoint_ns,
        )
        if frozen != snapshot:
            raise ValueError("resource-activation-snapshot-conflict: Provider snapshot 与已冻结事实不一致")

    def frozen_resource_activation_for_admission(
        self, admission: ExecutionAdmission, *, checkpoint_ns: str = ""
    ) -> ResourceActivationSnapshotRef | None:
        return self._activation_store().frozen_for_admission(
            admission, checkpoint_ns=self.context_owner_namespace(checkpoint_ns)
        )

    def frozen_resource_activation_for_model_call(
        self,
        session_id: str,
        *,
        thread_id: str,
        model_call_id: str,
        checkpoint_ns: str = "",
    ) -> ResourceActivationSnapshotRef | None:
        return self._activation_store().frozen_for_model_call(
            session_id, thread_id=thread_id,
            model_call_id=model_call_id,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
        )

    def prepare_resource_activation_binding(
        self,
        snapshot: ResourceActivationSnapshotRef,
        *,
        checkpoint_ns: str = "",
    ) -> tuple[DetailRef, _ActivationBinding]:
        """在 seal 前准备 activation 正文与事务绑定闭包。

        返回 (lineage_detail_ref, binding)；binding 必须在 ``assembly_sealed``
        事务内以 SQLite connection 调用一次，使 activation 行与 assembly 行
        原子提交。
        """

        if not isinstance(snapshot, ResourceActivationSnapshotRef):
            raise TypeError(
                "prepare_resource_activation_binding 需要 domain "
                "ResourceActivationSnapshotRef"
            )
        store = self._activation_store()
        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        lineage_detail_ref, _ = store.prepare_lineage(
            snapshot, checkpoint_ns=checkpoint_ns
        )
        return lineage_detail_ref, _ActivationBinding(
            store=store,
            snapshot=snapshot,
            lineage_detail_ref=lineage_detail_ref,
        )

    async def save_resource_activation_snapshot(
        self, snapshot: ResourceActivationSnapshotRef, *, checkpoint_ns: str = ""
    ) -> None:
        """独立事务保存；seal 路径应改用 prepare + 原子绑定。"""

        await run_sync_shielded(
            self._activation_store().save_snapshot, snapshot, checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
        )

    def read_resource_activation_snapshot(
        self,
        session_id: str,
        *,
        thread_id: str,
        activation_snapshot_id: str,
        checkpoint_ns: str = "",
    ) -> ResourceActivationSnapshotRef:
        return self._activation_store().read_snapshot(
            session_id,
            thread_id=thread_id,
            activation_snapshot_id=activation_snapshot_id,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
        )

    def read_assembly_activation_binding(
        self, session_id: str, *, thread_id: str, assembly_id: str, checkpoint_ns: str = ""
    ):
        return self._activation_store().read_assembly_binding(
            session_id,
            thread_id=thread_id,
            assembly_id=assembly_id,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
        )

    def load_sealed_resource_activation(
        self,
        session_id: str,
        *,
        thread_id: str,
        assembly_id: str,
        model_call_id: str | None,
        checkpoint_ns: str = "",
        snapshot: RolloutReadSnapshot | None = None,
    ) -> ResourceActivationSnapshotRef:
        """restore/replay/rewind/compaction 的唯一只读 activation 入口。

        只按已提交 assembly identity 读取 sealed binding 与 snapshot，并重算
        hash；绝不解析 display URI、当前文件、网络 endpoint 或当前 Registry。
        binding 缺失、owner/ordinal/hash 不符或正文被 retention 清理时必须显式
        失败（``resource-activation-unavailable``/``...-hash-mismatch``/
        ``...-lineage-unavailable``），不返回任何替代 snapshot。
        """

        store = self._activation_store()
        binding = store.find_assembly_binding(
            session_id,
            thread_id=thread_id,
            assembly_id=assembly_id,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            snapshot=snapshot,
        )
        if binding is None:
            raise RuntimeError(
                "resource-activation-unavailable: 已提交 assembly 缺少 activation "
                f"绑定: {assembly_id}"
            )
        if binding["model_call_id"] != model_call_id:
            raise RuntimeError(f"resource-activation-snapshot-conflict: 原模型调用与封存身份不一致: {assembly_id}")
        activation = binding["snapshot"]
        if not isinstance(activation, ResourceActivationSnapshotRef):
            raise TypeError(
                "load_sealed_resource_activation 需要 domain "
                "ResourceActivationSnapshotRef"
            )
        return activation

    def verify_resource_activation_binding(
        self,
        session_id: str,
        *,
        assembly_id: str,
        activation_snapshot: ResourceActivationSnapshotRef,
        checkpoint_ns: str = "",
    ) -> None:
        """幂等重试：只读核对已提交 assembly 的 activation 绑定，不写任何行。"""

        checkpoint_ns = self.context_owner_namespace(checkpoint_ns)
        with self._storage.storage._connect(
            activation_snapshot.owner_thread_id,
            checkpoint_ns,
            session_id=session_id,
            read_only=True,
        ) as connection:
            self._storage.storage._require_current_rollout_format(connection)
            self._activation_store().require_schema(connection)
            row = connection.execute(
                "SELECT binding.session_id,binding.thread_id,binding.activation_snapshot_id,"
                "snapshot.bindings_hash,snapshot.activation_provenance_hash "
                "FROM resource_activation_assembly_bindings binding "
                "JOIN resource_activation_snapshot_headers snapshot USING(session_id,thread_id,activation_snapshot_id) "
                "WHERE binding.assembly_id=?",
                (assembly_id,),
            ).fetchone()
        if row is None:
            raise RuntimeError(
                "resource-activation-unavailable: 已提交 assembly 缺少 activation "
                f"绑定: {assembly_id}"
            )
        expected = (
            activation_snapshot.owner_session_id,
            activation_snapshot.owner_thread_id,
            activation_snapshot.activation_snapshot_id,
            activation_snapshot.bindings_hash,
            activation_snapshot.activation_provenance_hash,
        )
        if tuple(row) != expected:
            raise RuntimeError(
                "resource-activation-snapshot-conflict: 已提交 assembly 的 "
                f"activation 绑定与重试 snapshot 不一致: {assembly_id}"
            )


__all__ = ["ResourceActivationOwnerMixin"]
