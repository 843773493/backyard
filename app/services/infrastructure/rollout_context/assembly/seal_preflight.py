"""seal/dispatch 边界的纯 manifest 验证合同；只读 typed 字段，不做任何 I/O。

OpenSpec add-context-injection-lifecycle 2.5 的第一步落盘：把同一 assembly 的
plan ordinal、source identity/revision 唯一性、base→delta 顺序和 canonical
tool 配对收敛为唯一验证入口。冲突 fail closed，错误码是闭合的控制分类，
禁止把含正文的异常信息写进持久失败记录。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.enums import BaseDeltaRole, CanonicalItemStatus, SemanticKind
from app.domain.itemized.identity.refs import (
    ContextRef,
    ref_identity,
    selection_ref_identity,
)
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.domain.itemized.records import CanonicalItemRecord
from app.services.mapping.itemized.carrier_dedup import superseded_item_ids

_ERROR_CODES = {
    "seal-dispatch-plan-ordinal-conflict",
    "seal-dispatch-source-identity-conflict",
    "seal-dispatch-overlay-order-conflict",
    "seal-dispatch-tool-pairing-conflict",
}

_TOOL_KINDS = {SemanticKind.TOOL_CALL.value, SemanticKind.TOOL_RESULT.value}


class ContextAssemblySealPreflightError(RuntimeError):
    """seal/dispatch preflight 冲突；code 是闭合控制分类。"""

    def __init__(self, code: str, detail: str) -> None:
        if code not in _ERROR_CODES:
            raise ValueError(f"未登记的 seal preflight 错误码: {code}")
        self.code = code
        super().__init__(f"{code}: {detail}")


def validate_seal_dispatch_invariants(
    snapshot: ContextAssemblySnapshot,
    *,
    tool_pairings: Sequence[tuple[tuple[str, str, str], tuple[str, str, str]]] | None = None,
) -> None:
    """在 seal 提交与 dispatch 复用前验证同一 assembly 的结构性不变量。

    tool_pairings 是 seal owner 从 canonical item metadata 解析出的
    (tool_call_ref_identity, tool_result_ref_identity) 显式配对，identity 包含
    ref_type、ref_id 和 thread_id；assembly 含 tool 条目
    而不提供配对时必须 fail closed，不允许用猜测关系放行 dispatch。
    """
    _validate_plan_ordinals(snapshot)
    _validate_source_identity_uniqueness(snapshot)
    _validate_overlay_order(snapshot)
    _validate_tool_pairing(snapshot, tool_pairings)


def canonical_tool_pairings(
    items: Mapping[tuple[str, str, str], CanonicalItemRecord],
    *, fork_receipts: Mapping[str, str] | None = None,
) -> tuple[tuple[tuple[str, str, str], tuple[str, str, str]], ...]:
    """不同线程的同名 carrier 和 provider call ID 分别配对。"""
    groups: dict[str, list[CanonicalItemRecord]] = {}
    for (ref_type, item_id, thread_id), item in items.items():
        if not isinstance(item, CanonicalItemRecord):
            raise TypeError("canonical tool pairing 只接受 CanonicalItemRecord")
        if ref_type != "canonical_item" or item_id != item.item_id or not thread_id:
            raise ValueError("source-mismatch: tool pairing registry identity 不一致")
        groups.setdefault(thread_id, []).append(item)
    receipt_ids = set(fork_receipts.values()) if fork_receipts else set()
    return tuple(
        (("canonical_item", call, thread_id),
         ("request_only" if result in receipt_ids else "canonical_item", result, thread_id))
        for thread_id, values in groups.items()
        for call, result in _thread_tool_pairings(values, fork_receipts or {})
    )


def _thread_tool_pairings(
    items: Iterable[CanonicalItemRecord],
    fork_receipts: Mapping[str, str],
) -> tuple[tuple[str, str], ...]:
    """从已提交 canonical items 的显式 tool_call_id 派生 (call, result) 配对。

    这是唯一 seal owner 边界的 typed 配对来源：tool call 正文携带
    codec 落盘约定内的显式 call id，tool result 携带显式 tool_call_id。stream carrier
    可能保存 model-call scoped ID，先经 provider_tool_call_id 还原为 provider
    call 身份；stream 影子 carrier 与 checkpoint carrier 属同一次调用，全部
    与同一 result 配对。任何缺少显式链接或身份无法消歧的条目直接 fail
    closed，不做顺序/名称猜测。
    """
    item_tuple = tuple(items)
    for item in item_tuple:
        if not isinstance(item, CanonicalItemRecord):
            raise TypeError("canonical tool pairing 只接受 CanonicalItemRecord")
        if item.semantic_kind in _TOOL_KINDS and item.status != CanonicalItemStatus.COMPLETED:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-tool-pairing-conflict",
                f"工具成员尚未完成: {item.item_id!r} ({item.status})",
            )
    try:
        for item in item_tuple:
            item.validate()
        superseded_ids = superseded_item_ids(item_tuple)
    except ValueError as error:
        raise ContextAssemblySealPreflightError(
            "seal-dispatch-tool-pairing-conflict",
            f"工具 carrier 身份无法消歧: {error}",
        ) from error
    call_carriers: dict[tuple[str | None, str | None, str], list[str]] = {}
    result_ids: dict[tuple[str | None, str | None, str], str] = {}
    for item in item_tuple:
        payload = item.payload if isinstance(item.payload, Mapping) else {}
        if item.semantic_kind == SemanticKind.TOOL_CALL.value:
            raw_calls = payload.get("tool_calls")
            calls = raw_calls if isinstance(raw_calls, list) else [payload]
            for call in calls:
                if not isinstance(call, Mapping):
                    raise ContextAssemblySealPreflightError(
                        "seal-dispatch-tool-pairing-conflict",
                        f"tool call item {item.item_id!r} 正文不是显式 call mapping",
                    )
                explicit = call.get("id") or call.get("tool_call_id")
                if not isinstance(explicit, str) or not explicit:
                    raise ContextAssemblySealPreflightError(
                        "seal-dispatch-tool-pairing-conflict",
                        f"tool call item {item.item_id!r} 缺少显式 call id，禁止猜测配对",
                    )
                key = _tool_pair_scope(item, explicit)
                call_carriers.setdefault(key, []).append(item.item_id)
        elif item.semantic_kind == SemanticKind.TOOL_RESULT.value:
            if item.item_id in superseded_ids:
                # stream 影子 result：由 checkpoint result carrier 参与配对。
                continue
            explicit = payload.get("tool_call_id")
            if not isinstance(explicit, str) or not explicit:
                explicit = (item.tool_result_evidence.tool_call_id if item.tool_result_evidence is not None else None)
            if not isinstance(explicit, str) or not explicit:
                raise ContextAssemblySealPreflightError(
                    "seal-dispatch-tool-pairing-conflict",
                    f"tool result item {item.item_id!r} 缺少显式 tool_call_id，"
                    "禁止猜测配对",
                )
            key = _tool_pair_scope(item, explicit)
            prior = result_ids.get(key)
            if prior is not None and prior != item.item_id:
                raise ContextAssemblySealPreflightError(
                    "seal-dispatch-tool-pairing-conflict",
                    f"显式 tool_call_id {explicit!r} 在同一 model call 内被多个"
                    f"result item 声明: {prior!r}, {item.item_id!r}",
                )
            result_ids[key] = item.item_id
    pairings: list[tuple[str, str]] = []
    for key, carriers in call_carriers.items():
        result = result_ids.get(key)
        survivors = [item_id for item_id in carriers if item_id not in superseded_ids]
        if len(survivors) > 1:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-tool-pairing-conflict",
                f"显式 call id {key[2]!r} 被多个 call item 声明: {survivors!r}",
            )
        receipts = tuple(fork_receipts[item_id] for item_id in carriers if item_id in fork_receipts)
        if len(receipts) > 1 or (receipts and result is not None):
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-tool-pairing-conflict", f"工具调用重复封存结果: {key[2]!r}",
            )
        if receipts:
            result = receipts[0]
        if result is None:
            continue
        # 影子 stream carrier 与 checkpoint carrier 是同一次调用，全部
        # 与同一 result 配对，保证 preflight 覆盖所有 included tool entry。
        pairings.extend((item_id, result) for item_id in carriers)
    return tuple(pairings)


def _tool_pair_scope(item: CanonicalItemRecord, tool_call_id: str) -> tuple[str | None, str | None, str]:
    identity = item.projection_identity
    return (
        item.turn_id,
        identity.model_call_id if identity is not None else None,
        provider_tool_call_id(identity, tool_call_id),
    )


def _included_entries(
    snapshot: ContextAssemblySnapshot,
) -> list[tuple[int, ContextRef]]:
    return [
        (ordinal, entry.ref)
        for ordinal, entry in enumerate(snapshot.selection)
        if entry.included and isinstance(entry.ref, ContextRef)
    ]


def _validate_plan_ordinals(snapshot: ContextAssemblySnapshot) -> None:
    ordinals = [entry.plan_ordinal for entry in snapshot.selection]
    if ordinals != list(range(len(ordinals))):
        raise ContextAssemblySealPreflightError(
            "seal-dispatch-plan-ordinal-conflict",
            f"selection plan_ordinal 必须从 0 连续递增: {ordinals}",
        )


def _validate_source_identity_uniqueness(snapshot: ContextAssemblySnapshot) -> None:
    seen: set[tuple[str, ...]] = set()
    registry = {selection_ref_identity(ref): ref for ref in snapshot.refs}
    included = _included_entries(snapshot)
    entry_by_identity = {
        selection_ref_identity(ref): snapshot.selection[ordinal]
        for ordinal, ref in included
    }
    for _, ref in included:
        identity = selection_ref_identity(ref)
        if identity in seen:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-source-identity-conflict",
                f"included selection 重复 source identity: {identity}",
            )
        seen.add(identity)
        source = registry.get(identity)
        if source is None:
            continue
        entry = entry_by_identity[identity]
        for field in ("source_revision", "content_hash", "content_length"):
            source_value = getattr(source, field)
            entry_value = getattr(entry, field)
            if (
                source_value is not None
                and entry_value is not None
                and source_value != entry_value
            ):
                raise ContextAssemblySealPreflightError(
                    "seal-dispatch-source-identity-conflict",
                    f"selection 与 ref manifest 不一致: {identity} {field}",
                )


def _validate_overlay_order(snapshot: ContextAssemblySnapshot) -> None:
    overlay_ids = {
        contribution.contribution_id: contribution.source_binding.overlay_id
        if contribution.source_binding is not None and contribution.source_binding.overlay_id is not None else contribution.contribution_id
        for contribution in snapshot.contributions
    }
    chain_tail: dict[tuple[str, int | None], str] = {}
    for ordinal, ref in _included_entries(snapshot):
        entry = snapshot.selection[ordinal]
        if ref.base_delta_role == BaseDeltaRole.NONE.value:
            continue
        overlay_id = (
            overlay_ids.get(entry.contribution_id)
            if entry.contribution_id is not None
            else None
        )
        if overlay_id is None:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-overlay-order-conflict",
                f"included overlay entry 缺少唯一 overlay identity: {ref.ref_id}",
            )
        key = (overlay_id, entry.source_overlay_epoch)
        if ref.base_delta_role == BaseDeltaRole.BASE.value:
            if key in chain_tail:
                raise ContextAssemblySealPreflightError(
                    "seal-dispatch-overlay-order-conflict",
                    f"overlay chain 重复 base: {key}",
                )
            if ref.source_revision is None:
                raise ContextAssemblySealPreflightError(
                    "seal-dispatch-overlay-order-conflict",
                    f"overlay base 缺少 source_revision: {ref.ref_id}",
                )
            chain_tail[key] = ref.source_revision
            continue
        tail = chain_tail.get(key)
        if tail is None:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-overlay-order-conflict",
                f"overlay delta 缺少 included base/chain: {key}",
            )
        if entry.overlay_from_revision != tail:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-overlay-order-conflict",
                f"overlay delta from_revision 与链尾不一致: {ref.ref_id}",
            )
        if entry.overlay_to_revision is None:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-overlay-order-conflict",
                f"overlay delta 缺少 to_revision: {ref.ref_id}",
            )
        chain_tail[key] = entry.overlay_to_revision


def _validate_tool_pairing(
    snapshot: ContextAssemblySnapshot,
    tool_pairings: Sequence[tuple[tuple[str, str, str], tuple[str, str, str]]] | None,
) -> None:
    calls: dict[tuple[str, str, str], int] = {}
    results: dict[tuple[str, str, str], int] = {}
    receipt_ids = {source.contribution_id for source in snapshot.contributions
                   if source.contribution_kind == "fork_tool_receipt"}
    for ordinal, ref in _included_entries(snapshot):
        if ref.ref_type == "request_only" and ref.ref_id in receipt_ids:
            results[ref_identity(ref)] = ordinal
            continue
        if ref.ref_type != "canonical_item" or ref.semantic_kind not in _TOOL_KINDS:
            continue
        target = calls if ref.semantic_kind == SemanticKind.TOOL_CALL.value else results
        if ref_identity(ref) in target:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-tool-pairing-conflict",
                f"included tool entry 重复 ref_id: {ref.ref_id}",
            )
        target[ref_identity(ref)] = ordinal
    if not calls and not results:
        if tool_pairings:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-tool-pairing-conflict",
                "assembly 不含 tool entry，不能提供 tool 配对",
            )
        return
    if tool_pairings is None:
        raise ContextAssemblySealPreflightError(
            "seal-dispatch-tool-pairing-conflict",
            "assembly 含 tool entry 但缺少显式 tool 配对，禁止 dispatch",
        )
    seen_calls: set[tuple[str, str, str]] = set()
    for call_ref_id, result_ref_id in tool_pairings:
        if call_ref_id not in calls or result_ref_id not in results:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-tool-pairing-conflict",
                f"tool 配对引用了不存在的 entry: {call_ref_id} -> {result_ref_id}",
            )
        if call_ref_id in seen_calls:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-tool-pairing-conflict",
                f"tool entry 被重复配对: {call_ref_id} -> {result_ref_id}",
            )
        # 同一次调用的多个 carrier（stream 影子 + checkpoint）允许共享同一
        # result；call 侧仍必须唯一配对。
        if results[result_ref_id] <= calls[call_ref_id]:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-tool-pairing-conflict",
                f"tool result 必须位于对应 call 之后: {call_ref_id} -> {result_ref_id}",
            )
        seen_calls.add(call_ref_id)
    unpaired = (set(calls) - seen_calls) | (
        set(results) - {result_ref_id for _call, result_ref_id in tool_pairings}
    )
    if unpaired:
        raise ContextAssemblySealPreflightError(
            "seal-dispatch-tool-pairing-conflict",
            f"tool entry 缺少配对: {sorted(unpaired)}",
        )


__all__ = [
    "ContextAssemblySealPreflightError",
    "validate_seal_dispatch_invariants",
]
