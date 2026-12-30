"""Context assembly detail 的 durable owner。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import ExitStack, nullcontext
from datetime import datetime

from app.agents.providers.wire_finalize import ChatWireProfile, ResponsesWireProfile
from app.core.exceptions import NotFoundError
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.compaction import CanonicalTextRange
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.epoch.seal_binding import ContextSealPreparation
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    contribution_content_hash_and_length,
)
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.resource_activation import (
    ResourceActivationSnapshotRef,
)
from app.domain.itemized.serde.registry import parse_frozen_context_ref
from app.services.infrastructure.rollout_context.activation.retention import (
    retire_settled_activation_payloads,
    unlink_retired_activation_payloads,
)
from app.services.infrastructure.rollout_context.assembly.content_store import (
    retire_snapshot,
)
from app.services.infrastructure.rollout_context.assembly.reader import (
    read_committed_assembly_manifest,
)
from app.services.infrastructure.rollout_context.assembly.replay_retention import (
    excess_replay_assemblies,
    prune_retired_assembly_selection,
    replay_evidence_ordinals,
)
from app.services.infrastructure.rollout_context.checkpoint.seal.assembly import (
    seal_snapshot,
)
from app.services.infrastructure.rollout_context.checkpoint.seal.lifecycle import (
    seal_registered_plan,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    PreparedDetail,
)
from app.services.infrastructure.rollout_context.storage.catalog.context_notices import (
    frozen_assembly_is_visible,
)
from app.services.infrastructure.rollout_context.storage.catalog.unreferenced_content import (
    collect_unreferenced_assembly_descriptions,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)


class ContextDetailOwnerMixin:
    """负责 Thread SQLite 详情的封存、读取、权限和回收。"""

    def read_context_contribution(
        self, session_id: str, thread_id: str, *, historical_owner: tuple[str, str],
        assembly_id: str, contribution_id: str, checkpoint_ns: str = "",
    ) -> object:
        """沿目标本地及已发布的冻结选集读取原封存贡献。"""
        with ExitStack() as scope:
            try:
                snapshot = scope.enter_context(self._context_reader.open_snapshot(session_id, thread_id, checkpoint_ns))
            except RolloutNotMaterializedError:
                detail = None
            else:
                detail = self._storage.assemblies.get_context_contribution_detail(
                    snapshot, historical_owner=historical_owner,
                    assembly_id=assembly_id, contribution_id=contribution_id,
                )
            if detail is None and not checkpoint_ns:
                scope.close()
                for segment in reversed(self._context_reader.shared_fork_segments(session_id, thread_id)):
                    snapshot, _ = scope.enter_context(self._context_reader.open_frozen_segment(session_id, segment))
                    if frozen_assembly_is_visible(snapshot.connection, segment, assembly_id):
                        detail = self._storage.assemblies.get_context_contribution_detail(
                            snapshot, historical_owner=historical_owner,
                            assembly_id=assembly_id, contribution_id=contribution_id,
                        )
                        if detail is not None:
                            break
                    scope.close()
            if detail is None:
                raise NotFoundError(f"detail-unavailable: 没有可见的封存贡献: {assembly_id}/{contribution_id}")
            record, kind, content_hash = detail
            if record.protection != "public":
                raise ValueError("此上下文来源的受保护正文不可打开")
            if record.length > 8 * 1024 * 1024:
                raise ValueError("单个上下文来源超过 8 MiB 内容读取上限，请打开其原始资源")
            body = self._detail_store.read(
                session_id=snapshot.session_id, thread_id=snapshot.thread_id, record=record, snapshot=snapshot,
            )["detail"]
            if contribution_content_hash_and_length(kind, body) != (content_hash, record.length):
                raise ValueError("source-mismatch: contribution 正文与封存版本不一致")
            return body

    def validate_summary_result_source(
        self, snapshot: RolloutReadSnapshot, body: object,
    ) -> None:
        """复用发布时已核对派发和覆盖范围的结果；正文随后与 canonical output 联校。"""
        if not isinstance(body, Mapping) or set(body) != {"message", "result_ref", "dispatch_ref", "coverage"}:
            raise ValueError("summary-source-mismatch: 合并结果 manifest 非法")
        reference = DetailRef.from_dict(body["result_ref"])
        session_id, thread_id, checkpoint_ns = snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns
        reference.require_owner(session_id, thread_id)
        record = self._storage.assemblies.get_context_plan_detail(
            session_id, thread_id, detail_ref=reference, checkpoint_ns=checkpoint_ns, snapshot=snapshot,
        )
        if (record.detail_kind, record.retention_class) != ("compaction_result", "compaction_candidate"):
            raise ValueError("summary-source-mismatch: 合并来源不是已发布摘要结果")
        manifest = self._detail_store.read(
            session_id=session_id, thread_id=thread_id, record=record, include_sensitive=True, snapshot=snapshot,
        )["detail"]
        if (not isinstance(manifest, Mapping)
                or set(manifest) != {"text", "output_ids", "dispatch_ref", "coverage", "source_versions", "text_ranges"}
                or canonical_json_bytes(manifest["dispatch_ref"]) != canonical_json_bytes(body["dispatch_ref"])):
            raise ValueError("summary-source-mismatch: 合并结果与原发布 manifest 不一致")
        from langchain_core.messages import message_to_dict

        from app.domain.itemized.hashing import sha256_jcs
        from app.services.mapping.itemized.canonical_langchain import (
            project_derived_summary_message,
        )

        expected = project_derived_summary_message(
            manifest["text"], message_id=f"summary-result:{sha256_jcs(reference.to_dict())}",
        )
        if (canonical_json_bytes(body["message"]) != canonical_json_bytes(message_to_dict(expected))
                or canonical_json_bytes(body["coverage"]) != canonical_json_bytes([
                    parse_frozen_context_ref(value).to_dict() for value in manifest["coverage"]
                ])):
            raise ValueError("summary-source-mismatch: 合并摘要正文或范围与原发布结果不一致")
        parts = tuple(CanonicalTextRange.from_dict(value) for value in manifest["text_ranges"])
        refs = {part.ref for part in parts}
        if len(refs) != len(parts) or (refs and not refs.issubset(parse_frozen_context_ref(ref) for ref in manifest["coverage"])):
            raise ValueError("summary-source-mismatch: 合并结果文本范围不属于原发布覆盖")
        dispatch = SealedContextDispatchRef.from_dict(body["dispatch_ref"])
        # 发布结果前已经验证原封存请求及执行。结果在原请求正文退役后仍可继续合并。
        if (dispatch.session_id, dispatch.thread_id, dispatch.checkpoint_ns, dispatch.turn_id) != (
            session_id, thread_id, checkpoint_ns, None,
        ):
            raise ValueError("summary-source-mismatch: 合并来源不是独立摘要请求")

    def seal_context_plan(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        turn_id: str | None,
        execution_id: str,
        provider_version: str,
        wire_profile: ChatWireProfile | ResponsesWireProfile | None,
        wire_params: Mapping[str, object] | None,
        seal_idempotency_key: str,
        model_call_id: str | None = None,
        target_format: str = "responses",
        loss: Iterable[str] = (),
        request_input_hash: str | None = None,
        request_only_content: Mapping[str, object] | None = None,
        omitted_ref_identities: Iterable[tuple[str, ...]] = (),
        checkpoint_ns: str = "",
        activation_snapshot: ResourceActivationSnapshotRef | None = None,
        context_preparation: ContextSealPreparation | None = None,
    ) -> ContextAssemblySnapshot:
        """只封存显式注册的 draft；重复请求在分配 detail 之前校验并返回。

        正式 wire seal 必须提供当前 admission 的真实 model-call UUID 与
        coordinator 已冻结的 activation snapshot，并在同一次 assembly 事务
        原子绑定。显式不投影 wire 的低层 plan seal 保持纯 plan 合同。
        """
        self._require_context_plan_owner(session_id, thread_id, plan)
        return seal_registered_plan(
            self,
            session_id,
            thread_id,
            plan,
            seal_idempotency_key=seal_idempotency_key,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            assembly_options={
                "turn_id": turn_id,
                "execution_id": execution_id,
                "provider_version": provider_version,
                "model_call_id": model_call_id,
                "target_format": target_format,
                "loss": tuple(loss),
                "omitted_ref_identities": frozenset(omitted_ref_identities),
            },
            request_only_content=request_only_content,
            request_input_hash=request_input_hash,
            wire_profile=wire_profile,
            wire_params=wire_params,
            activation_snapshot=activation_snapshot,
            context_preparation=context_preparation,
        ).snapshot

    def seal_context_assembly(
        self,
        session_id: str,
        thread_id: str,
        snapshot: ContextAssemblySnapshot,
        *,
        seal_idempotency_key: str,
        seal_input_hash: str,
        detail: Mapping[str, object] | None = None,
        required_detail: bool = False,
        sensitive_detail: bool = False,
        checkpoint_ns: str = "",
        activation_binding=None,
        prepared_details: tuple[PreparedDetail, ...] = (),
    ) -> int:
        """在 provider dispatch 前完成 snapshot 与可选详情的 sealed 提交。"""
        if (snapshot.session_id, snapshot.thread_id) != (session_id, thread_id):
            raise ValueError("source-mismatch: assembly seal owner 不一致")
        receipt, _projection = seal_snapshot(
            self,
            session_id,
            thread_id,
            snapshot,
            registered=self.get_context_plan_registration(
                session_id, thread_id=thread_id, plan_id=snapshot.plan_id,
                checkpoint_ns=checkpoint_ns,
            ),
            seal_idempotency_key=seal_idempotency_key,
            seal_input_hash=seal_input_hash,
            detail=detail,
            required_detail=required_detail,
            sensitive_detail=sensitive_detail,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            wire=None,
            activation_binding=activation_binding,
            prepared_details=prepared_details,
        )
        return receipt.commit_id

    def read_context_plan_detail(
        self,
        session_id: str,
        thread_id: str,
        *,
        detail_ref: DetailRef,
        include_sensitive: bool = False,
        checkpoint_ns: str = "",
        snapshot: RolloutReadSnapshot | None = None,
    ) -> dict[str, object]:
        """以当前目标 storage owner 读取详情；DetailRef 保留原历史 scope。

        正文由目标本地 binding 与详情 store 解析，不把请求正文详情误作整体 assembly 审计详情。
        返回 detail store 校验后的 JSON envelope 映射，其中 ``detail`` 是正文，其余
        字段是 envelope 元数据；不是 SQLite registry manifest，也不是裸正文。
        """
        if not isinstance(detail_ref, DetailRef):
            raise TypeError("source-mismatch: detail_ref 必须是 typed DetailRef")
        with (
            self._storage.storage.open_read_snapshot(session_id, thread_id, checkpoint_ns)
            if snapshot is None else nullcontext(snapshot)
        ) as read:
            record = self._storage.assemblies.get_context_plan_detail(
                session_id, thread_id, detail_ref=detail_ref, checkpoint_ns=checkpoint_ns, snapshot=read,
            )
            return self._detail_store.read(
                session_id=session_id, thread_id=thread_id, record=record,
                include_sensitive=include_sensitive, snapshot=read,
            )

    def retire_settled_request_replays(self, session_id: str, thread_id: str, *, now: datetime) -> int:
        """后台沿原 rollout 事务退役超出保留范围的已结清请求，保留历史及消费依据。"""
        storage = self._storage.storage
        with storage.read_connection(session_id, thread_id) as connection:
            # 只读预检只判断是否有候选，活跃派生输入在写事务内核验一次。
            if not excess_replay_assemblies(connection, derived_sources=set()):
                return 0
        with storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            candidates = excess_replay_assemblies(
                connection, derived_sources=self._active_derived_source_assemblies(connection, session_id, thread_id),
            )
            for assembly_id in candidates:
                manifest = read_committed_assembly_manifest(connection, session_id, thread_id, assembly_id=assembly_id, retiring=True)
                if manifest["selection_policy"] == "derived_request":
                    dispatch = self._derived_result_dispatch_for_retirement(
                        connection, session_id, thread_id, assembly_id=assembly_id, execution_id=manifest["execution_id"],
                    )
                    if dispatch is not None:
                        manifest["retired_result_dispatch"] = dispatch.to_dict()
                evidence = replay_evidence_ordinals(connection, assembly_id=assembly_id)
                retired = retire_snapshot(connection, manifest, evidence_ordinals=evidence)
                registration = connection.execute(
                    "DELETE FROM context_plans WHERE (session_id,thread_id,plan_id,assembly_id)=(?,?,?,?) "
                    "AND plan_state='sealed' RETURNING plan_creation_idempotency_key",
                    (manifest["session_id"], manifest["thread_id"], manifest["plan_id"], assembly_id),
                ).fetchone()
                if registration is None:
                    raise RuntimeError(f"退役请求缺少原封存登记: {assembly_id}")
                connection.execute(
                    "UPDATE context_assemblies SET snapshot_json=?,replay_retired_at=?,retired_plan_creation_key=? "
                    "WHERE assembly_id=?", (retired, now.isoformat(), registration[0], assembly_id),
                )
                connection.execute(
                    "UPDATE storage_commits SET metadata_json=json_remove(metadata_json,'$.provider_preflight_tail') "
                    "WHERE commit_kind='assembly_sealed' AND subject_id=? AND idempotency_key=? "
                    "AND json_type(metadata_json,'$.provider_preflight_tail') IS NOT NULL",
                    (assembly_id, f"assembly:{assembly_id}"),
                )
                prune_retired_assembly_selection(connection, assembly_id, evidence)
            if candidates:
                collect_unreferenced_assembly_descriptions(connection)
            storage._commit_connection(connection)
            return len(candidates)

    def retire_settled_resource_activations(self, session_id: str, thread_id: str) -> int:
        """在原事务内退役旧激活并解除请求绑定，回报本轮修改的行数。"""
        storage = self._storage.storage
        with storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            retired = retire_settled_activation_payloads(connection)
            unlinked = unlink_retired_activation_payloads(connection)
            storage._commit_connection(connection)
            return retired + unlinked

    def gc_context_plan_details(
        self,
        session_id: str,
        thread_id: str,
        *,
        expired_before: datetime,
        checkpoint_ns: str | None = "",
    ) -> tuple[DetailRef, ...]:
        """只清理无 sealed assembly/activation 引用的过期详情；None 覆盖线程全部 namespace。"""
        if checkpoint_ns is None:
            return tuple(
                ref
                for namespace in self._storage.assemblies.context_detail_gc_namespaces(
                    session_id, thread_id, expired_before=expired_before,
                )
                for ref in self.gc_context_plan_details(
                    session_id, thread_id, expired_before=expired_before, checkpoint_ns=namespace,
                )
            )
        candidates = self._storage.assemblies.context_detail_gc_candidates(
            session_id,
            thread_id,
            expired_before=expired_before,
            checkpoint_ns=checkpoint_ns,
        )
        if not candidates:
            return ()
        with self._storage.storage._lock(thread_id, checkpoint_ns, session_id=session_id):
            referenced = self._storage.assemblies.find_referenced_context_details(
                session_id, thread_id, detail_refs=candidates, checkpoint_ns=checkpoint_ns,
            )
            removed = tuple(ref for ref in candidates if ref not in referenced)
            self._storage.assemblies.mark_context_plan_details_unavailable(
                session_id, thread_id, detail_refs=removed, checkpoint_ns=checkpoint_ns,
            )
        return removed


__all__ = ["ContextDetailOwnerMixin"]
