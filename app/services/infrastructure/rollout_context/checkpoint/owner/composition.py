"""ContextRequestPlan 的 runtime composition 与 contribution registry owner。"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.enums import BaseDeltaRole, SemanticKind
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.history_pages import HistoryPages
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.plans.contributions import ContextContribution, SourceBinding
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.selection import AdoptedSelection
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.mapping.itemized.selection import committed_context_refs


def _manifest_string(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"plan-order-integrity: manifest {field} 非法")
    return value


def _manifest_optional_string(value: object, *, field: str) -> str | None:
    if value is not None and (not isinstance(value, str) or not value):
        raise ValueError(f"plan-order-integrity: manifest {field} 非法")
    return value


def _manifest_non_negative_int(value: object, *, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"plan-order-integrity: manifest {field} 非法")
    return value


def _manifest_optional_non_negative_int(value: object, *, field: str) -> int | None:
    if value is None:
        return None
    return _manifest_non_negative_int(value, field=field)


class ContextPlanCompositionMixin:
    def register_context_contribution(
        self,
        session_id: str,
        thread_id: str,
        contribution: ContextContribution,
        *,
        checkpoint_ns: str = "",
        request_content: object | None = None,
        expected_source_revision: str | None = None,
    ) -> None:
        """显式草稿只在清单登记成功后发布正文，避免 CAS 失败污染现有草稿。"""
        with self._lock:
            self._storage.assemblies.register_context_contribution(
                session_id, thread_id, contribution, checkpoint_ns=checkpoint_ns,
                expected_source_revision=expected_source_revision,
            )
            body = contribution.body if request_content is None else request_content
            if body is not None:
                self._request_only_content[
                    (session_id, thread_id, checkpoint_ns, contribution.contribution_id)
                ] = body

    def compose_committed_context_plan(
        self,
        session_id: str,
        thread_id: str,
        *,
        plan_id: str,
        tool_set: ToolSetSnapshot,
        include_pending_notices: bool = True,
        compiler_version: str = "itemized-context-v1",
        checkpoint_ns: str = "",
        read_snapshot: RolloutReadSnapshot | None = None,
    ) -> ContextRequestPlan:
        """由 Saver 从同一个已提交 snapshot 生成一次 request plan。"""
        with (
            self._context_reader.open_snapshot(session_id, thread_id, checkpoint_ns)
            if read_snapshot is None else nullcontext(read_snapshot)
        ) as snapshot:
            if (snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns) != (
                session_id, thread_id, checkpoint_ns,
            ):
                raise ValueError("source-mismatch: composition snapshot owner 不一致")
            predecessor = self._storage.assemblies.latest_context_assembly(snapshot)
            items = self._storage.checkpoints.committed_context_items(
                snapshot, predecessor=predecessor, include_pending_notices=include_pending_notices,
            )
            return self._compose_committed_context_plan(
                snapshot, plan_id=plan_id, tool_set=tool_set,
                compiler_version=compiler_version,
                committed_refs=committed_context_refs(items, session_id=session_id, thread_id=thread_id),
                predecessor=predecessor,
            )

    def _compose_committed_context_plan(
        self,
        snapshot: RolloutReadSnapshot,
        *,
        plan_id: str,
        tool_set: ToolSetSnapshot,
        compiler_version: str = "itemized-context-v1",
        committed_refs: tuple[ContextRef, ...] | HistoryPages[ContextRef],
        appended: tuple[ContextRef, ...] = (),
        predecessor: ContextAssemblySnapshot | None,
        source_ids: set[str] | None = None,
    ) -> ContextRequestPlan:
        """组合当前 snapshot 已物化的选集，不重新读取 canonical 正文。"""
        session_id = snapshot.session_id
        thread_id = snapshot.thread_id
        checkpoint_ns = snapshot.checkpoint_ns
        refs: list[ContextRef] = []
        seen_overlay_bindings: set[tuple[str, str]] = set()
        active_overlay_contribution_ids: set[str] = set()
        persisted_overlays = self._storage.assemblies.list_source_overlays(
            session_id,
            thread_id,
            checkpoint_ns=checkpoint_ns,
            active_only=True,
            snapshot=snapshot,
        )
        inherited_overlays: set[str] = set()
        # 已验证前缀只需原选集和本次来源。overlay 的 backing 必须重新按当前活动状态选择。
        for source in (() if predecessor is None else predecessor.selected_contributions):
            binding = source.source_binding
            if binding is not None and binding.overlay_id is not None:
                inherited_overlays.add(binding.overlay_id)
            elif source_ids is not None:
                source_ids.add(source.contribution_id)
        active_overlays = [
            overlay
            for overlay in persisted_overlays
            if (overlay.get("session_id"), overlay.get("thread_id")) == (session_id, thread_id)
            or overlay.get("overlay_id") in inherited_overlays
        ]
        # storage 当前已经按 epoch/created_at/overlay_id 返回，但组合器不能
        # 把 SQL 的返回顺序当作领域合同。这里再次建立有显式校验的稳定
        # 顺序，确保重启、不同 SQLite query plan 以及多个同 epoch source
        # overlay 都不会改变 base -> delta 的 request selection。
        def overlay_sort_key(overlay: Mapping[str, object]) -> tuple[int, str, str]:
            current_overlay_id = _manifest_string(
                overlay.get("overlay_id"), field="overlay_id"
            )
            return (
                _manifest_non_negative_int(
                    overlay.get("source_overlay_epoch"),
                    field=f"source_overlay_epoch:{current_overlay_id}",
                ),
                _manifest_string(overlay.get("created_at"), field="created_at"),
                current_overlay_id,
            )

        active_overlays.sort(key=overlay_sort_key)
        active_overlay_by_id = {
            _manifest_string(overlay.get("overlay_id"), field="overlay_id"): overlay
            for overlay in active_overlays
        }
        for overlay in active_overlays:
            # 每份 backing contribution 绑定当前 overlay，不能沿用前一轮校验残留的 ID。
            overlay_id = _manifest_string(overlay.get("overlay_id"), field="overlay_id")
            for field_name in ("base_ref", "delta_ref"):
                source_ref_value = overlay.get(field_name)
                if source_ref_value is None:
                    continue
                source_ref = _manifest_string(source_ref_value, field=field_name)
                role = "base" if field_name == "base_ref" else "delta"
                binding_key = (role, source_ref)
                if binding_key in seen_overlay_bindings:
                    raise ValueError(
                        "plan-order-integrity: active overlay ref 映射到多个 overlay: "
                        f"{role}:{source_ref}"
                    )
                seen_overlay_bindings.add(binding_key)
                overlay_epoch = _manifest_non_negative_int(
                    overlay.get("source_overlay_epoch"),
                    field="source_overlay_epoch",
                )
                active_overlay_contribution_ids.add(
                    f"overlay:{overlay_id}:{role}"
                )
                with self._lock:
                    overlay_content = self._request_only_content.get(
                        (session_id, thread_id, checkpoint_ns, source_ref)
                    )
                source_revision = _manifest_optional_string(
                    overlay.get(f"{role}_source_revision"),
                    field=f"{role}_source_revision",
                ) or _manifest_string(
                    overlay.get("source_revision"), field="source_revision"
                )
                manifest_length = overlay.get(f"{role}_content_length")
                manifest_hash = overlay.get(f"{role}_content_hash")
                manifest_length = _manifest_optional_non_negative_int(
                    manifest_length,
                    field=f"{role}_content_length",
                )
                manifest_hash = _manifest_optional_string(
                    manifest_hash,
                    field=f"{role}_content_hash",
                )
                complete_manifest = manifest_length is not None and (
                    manifest_hash is not None
                )
                if overlay_content is not None and not complete_manifest:
                    raise ValueError(
                        "plan-order-integrity: active overlay 正文缺少完整 manifest: "
                        f"{source_ref}"
                    )
                # 重启只清空内存 body，不改变已提交 source 的可用性。
                # 完整 manifest 的正文在 seal 时从持久 detail 恢复并校验；
                # 若确实丢失，必须报 detail-unavailable，不能默默省略策略。
                ref_kwargs: dict[str, object] = {
                    "source_ref": source_ref,
                    "content_length": manifest_length,
                    "content_hash_value": manifest_hash,
                    "availability": "available" if complete_manifest else "unavailable",
                }
                ref_kwargs.update(
                    {
                        "base_delta_role": (
                            BaseDeltaRole.BASE.value
                            if field_name == "base_ref"
                            else BaseDeltaRole.DELTA.value
                        ),
                        "source_overlay_epoch": overlay_epoch,
                    }
                )
                if field_name == "delta_ref":
                    ref_kwargs.update(
                        {
                            "overlay_from_revision": _manifest_optional_string(
                                overlay.get("delta_from_revision"),
                                field="delta_from_revision",
                            ),
                            "overlay_to_revision": _manifest_optional_string(
                                overlay.get("delta_to_revision"),
                                field="delta_to_revision",
                            ),
                            "overlay_diff_hash": _manifest_optional_string(
                                overlay.get("delta_diff_hash"),
                                field="delta_diff_hash",
                            ),
                        }
                    )
                refs.append(
                    ContextRef.request_only_ref(
                        source_ref,
                        session_id=session_id,
                        thread_id=thread_id,
                        plan_id=plan_id,
                        source_revision=source_revision,
                        semantic_kind=SemanticKind.RUNTIME_NOTICE.value,
                        **ref_kwargs,
                    )
                )
        history_view_revision = snapshot.manifest.history_view_revision
        source_overlay_epoch = snapshot.manifest.source_overlay_epoch
        active_view_id = self._storage.checkpoints.active_view_id(snapshot)
        loaded_contributions = self._storage.assemblies.list_context_contributions(
            session_id,
            thread_id,
            checkpoint_ns=checkpoint_ns,
            overlay_contribution_ids=active_overlay_contribution_ids,
            source_ids=source_ids,
            snapshot=snapshot,
        )
        for contribution in loaded_contributions:
            source_binding = contribution.source_binding
            contribution_id = contribution.contribution_id
            # storage 已按当前选集筛选 backing；实际消费的绑定仍须与活动 overlay 一致。
            overlay_id = source_binding.overlay_id if source_binding is not None else None
            if overlay_id is not None:
                role = source_binding.overlay_role
                if role not in {"base", "delta"}:
                    raise ValueError(
                        "plan-order-integrity: overlay contribution role 非法: "
                        f"{contribution_id}"
                    )
                active_overlay = active_overlay_by_id.get(
                    _manifest_string(overlay_id, field="overlay_id")
                )
                if active_overlay is None:
                    raise ValueError(
                        "plan-order-integrity: active overlay contribution 缺少 overlay: "
                        f"{contribution_id}"
                    )
                source_ref = active_overlay.get(f"{role}_ref")
                overlay_epoch = active_overlay.get("source_overlay_epoch")
                source_ref = _manifest_string(
                    source_ref,
                    field=f"overlay source_ref:{contribution_id}",
                )
                overlay_epoch = _manifest_non_negative_int(
                    overlay_epoch,
                    field=f"overlay epoch:{contribution_id}",
                )
                active_binding = SourceBinding(
                    source_ref=source_ref, overlay_ref=source_ref,
                    overlay_id=overlay_id, overlay_role=role,
                    source_overlay_epoch=overlay_epoch,
                )
                if source_binding != active_binding:
                    raise ValueError("source-mismatch: registry overlay binding 与 active overlay 不一致")
        loaded_ids = {item.contribution_id for item in loaded_contributions}
        missing_overlay_contributions = sorted(
            active_overlay_contribution_ids - loaded_ids
        )
        if missing_overlay_contributions:
            raise ValueError(
                "plan-order-integrity: active overlay contribution manifest 缺失: "
                + ",".join(missing_overlay_contributions)
            )
        # 同一次读取已按 registry 的 source_ordinal 和 identity 排序，直接绑定到本次计划。
        return self._context_plan_composer.compose(
            contributions=loaded_contributions,
            session_id=session_id,
            thread_id=thread_id,
            plan_id=plan_id,
            refs=tuple(refs), committed=committed_refs, appended=appended,
            previous=predecessor.selection.local_index if predecessor is not None and isinstance(
                predecessor.selection, AdoptedSelection
            ) else None,
            tool_set=tool_set,
            history_view_revision=history_view_revision,
            source_overlay_epoch=source_overlay_epoch,
            compiler_version=compiler_version,
            active_view_id=active_view_id,
        )
