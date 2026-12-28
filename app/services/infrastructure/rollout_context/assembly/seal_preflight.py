"""seal/dispatch 边界的纯 manifest 验证合同；只读 typed 字段，不做任何 I/O。

OpenSpec add-context-injection-lifecycle 2.5 的第一步落盘：把同一 assembly 的
plan ordinal、source identity/revision 唯一性、base→delta 顺序和 canonical
tool 配对收敛为唯一验证入口。冲突 fail closed，错误码是闭合的控制分类，
禁止把含正文的异常信息写进持久失败记录。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.enums import BaseDeltaRole, CanonicalItemStatus, SemanticKind
from app.domain.itemized.identity.refs import ContextRef, ref_identity
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.selection import AdoptedSelection, explicit_entries
from app.services.mapping.itemized.carrier_dedup import superseded_item_ids

_ERROR_CODES = {
    "seal-dispatch-plan-ordinal-conflict",
    "seal-dispatch-source-identity-conflict",
    "seal-dispatch-overlay-order-conflict",
    "seal-dispatch-tool-pairing-conflict",
}

_TOOL_KINDS = {SemanticKind.TOOL_CALL.value, SemanticKind.TOOL_RESULT.value}
_Included = dict[tuple[str, str, str], tuple[int, ContextRef]]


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
    included = _validate_manifest(snapshot)
    if isinstance(snapshot.selection, AdoptedSelection):
        for ordinal, ref in enumerate(snapshot.selection.refs):
            if ref.ref_type == "canonical_item" and ref.semantic_kind in _TOOL_KINDS:
                included[ref_identity(ref)] = ordinal, ref
    _validate_tool_pairing(snapshot, included, tool_pairings)


def _validate_manifest(snapshot: ContextAssemblySnapshot) -> _Included:
    if isinstance(snapshot.selection, AdoptedSelection):
        snapshot.selection.require_binding(snapshot.assembly_id, snapshot.refs)
    else:
        _validate_plan_ordinals(snapshot)
    included = _validate_source_identity_uniqueness(snapshot)
    _validate_overlay_order(snapshot)
    return included


def validate_tool_append(
    snapshot: ContextAssemblySnapshot,
    previous: ContextAssemblySnapshot,
    tail: tuple[CanonicalItemRecord, ...],
    prefix_model_calls: AbstractSet[str],
    prefix_length: int,
) -> bool:
    """前驱已闭合，只有本次采用原序继承且新增工具属于独立调用时才能分段配对。"""
    if not isinstance(previous.selection, AdoptedSelection) or not isinstance(snapshot.selection, AdoptedSelection):
        return False
    if (snapshot.session_id, snapshot.thread_id) != (previous.session_id, previous.thread_id):
        return False
    if (snapshot.seal_binding is None or previous.seal_binding is None
            or snapshot.seal_binding.previous_assembly_id != previous.assembly_id):
        return False
    parent = snapshot.seal_binding.prefix.parent
    if parent is None or parent != previous.seal_binding.prefix.state.parent:
        return False
    if any(source.is_tool_receipt for assembly in (previous, snapshot) for source in assembly.contributions):
        return False
    tools = {}
    for item in tail:
        if item.semantic_kind not in _TOOL_KINDS:
            continue
        identity = item.projection_identity
        if (identity is None or not identity.model_call_id or identity.model_call_id in prefix_model_calls
                or any(link.relation == "replaces" for link in item.provenance_relations)):
            return False
        tools[("canonical_item", item.item_id, snapshot.thread_id)] = item

    _validate_manifest(snapshot)
    prior = previous.selection.local_index
    current = snapshot.selection.local_index
    if prior is None or current is None or len(prior.canonical) != prefix_length or not current.extends(prior):
        return False
    if len(current.canonical) != prefix_length + len(tail):
        return False
    appended: _Included = {}
    # 从末尾取本轮成员，跳过穿插的来源。跨边界同名调用和特殊回执已交给整组核对。
    remaining = {item.item_id: item for item in tail}
    if len(remaining) != len(tail):
        return False
    for ordinal in range(len(current.refs) - 1, -1, -1):
        if not remaining:
            break
        ref = current.refs[ordinal]
        if ref.ref_type != "canonical_item":
            continue
        item = remaining.pop(ref.ref_id, None)
        if item is None or ref != ContextRef.canonical_item(
            item, session_id=snapshot.session_id, thread_id=snapshot.thread_id,
        ):
            return False
        appended[ref_identity(ref)] = ordinal, ref
    _validate_tool_pairing(snapshot, appended, canonical_tool_pairings(tools))
    return True


def canonical_tool_pairings(
    items: Mapping[tuple[str, str, str], CanonicalItemRecord],
    *, tool_receipts: Mapping[str, str] | None = None,
) -> tuple[tuple[tuple[str, str, str], tuple[str, str, str]], ...]:
    """不同线程的同名 carrier 和 provider call ID 分别配对。"""
    groups: dict[str, list[CanonicalItemRecord]] = {}
    for (ref_type, item_id, thread_id), item in items.items():
        if not isinstance(item, CanonicalItemRecord):
            raise TypeError("canonical tool pairing 只接受 CanonicalItemRecord")
        if ref_type != "canonical_item" or item_id != item.item_id or not thread_id:
            raise ValueError("source-mismatch: tool pairing registry identity 不一致")
        groups.setdefault(thread_id, []).append(item)
    receipt_ids = set(tool_receipts.values()) if tool_receipts else set()
    return tuple(
        (("canonical_item", call, thread_id),
         ("request_only" if result in receipt_ids else "canonical_item", result, thread_id))
        for thread_id, values in groups.items()
        for call, result in _thread_tool_pairings(values, tool_receipts or {})
    )


def _thread_tool_pairings(
    items: Iterable[CanonicalItemRecord],
    tool_receipts: Mapping[str, str],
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
        if item.semantic_kind in _TOOL_KINDS and item.status != CanonicalItemStatus.COMPLETED:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-tool-pairing-conflict",
                f"工具成员尚未完成: {item.item_id!r} ({item.status})",
            )
    try:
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
        receipts = tuple(tool_receipts[item_id] for item_id in carriers if item_id in tool_receipts)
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


def _validate_plan_ordinals(snapshot: ContextAssemblySnapshot) -> None:
    if any(entry.plan_ordinal != index for index, entry in enumerate(snapshot.selection)):
        ordinals = [entry.plan_ordinal for entry in snapshot.selection]
        raise ContextAssemblySealPreflightError(
            "seal-dispatch-plan-ordinal-conflict",
            f"selection plan_ordinal 必须从 0 连续递增: {ordinals}",
        )


def _validate_source_identity_uniqueness(snapshot: ContextAssemblySnapshot) -> _Included:
    # 普通采用的 canonical 引用即选集本身，构造时已经核对唯一性和可用性。
    included: _Included = {}
    registry = None if isinstance(snapshot.selection, AdoptedSelection) else {
        ref_identity(ref): ref for ref in snapshot.refs
    }
    for entry in explicit_entries(snapshot.selection):
        ref = entry.ref
        if not entry.included or not isinstance(ref, ContextRef):
            continue
        identity = ref_identity(ref)
        if identity in included:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-source-identity-conflict",
                f"included selection 重复 source identity: {identity}",
            )
        included[identity] = entry.plan_ordinal, ref
        source = snapshot.refs[entry.plan_ordinal] if registry is None else registry.get(identity)
        if source is None:
            continue
        if ref is not source and ref != source:
            raise ContextAssemblySealPreflightError(
                "seal-dispatch-source-identity-conflict",
                f"selection 来源与 registry 不一致: {identity}",
            )
        for field in ("source_revision", "content_hash", "content_length"):
            if getattr(source, field) != getattr(entry, field):
                raise ContextAssemblySealPreflightError(
                    "seal-dispatch-source-identity-conflict",
                    f"selection 与 ref manifest 不一致: {identity} {field}",
                )
    return included


def _validate_overlay_order(snapshot: ContextAssemblySnapshot) -> None:
    overlay_ids = {
        contribution.contribution_id: contribution.source_binding.overlay_id
        if contribution.source_binding is not None and contribution.source_binding.overlay_id is not None else contribution.contribution_id
        for contribution in snapshot.contributions
    }
    chain_tail: dict[tuple[str, int | None], str] = {}
    for entry in explicit_entries(snapshot.selection):
        ref = entry.ref
        if not entry.included or not isinstance(ref, ContextRef) or ref.base_delta_role == BaseDeltaRole.NONE.value:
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
    included: _Included,
    tool_pairings: Sequence[tuple[tuple[str, str, str], tuple[str, str, str]]] | None,
) -> None:
    calls: dict[tuple[str, str, str], int] = {}
    results: dict[tuple[str, str, str], int] = {}
    receipt_ids = {source.contribution_id for source in snapshot.contributions
                   if source.is_tool_receipt}
    for identity, (ordinal, ref) in included.items():
        if ref.ref_type == "request_only" and ref.ref_id in receipt_ids:
            results[identity] = ordinal
            continue
        if ref.ref_type != "canonical_item" or ref.semantic_kind not in _TOOL_KINDS:
            continue
        target = calls if ref.semantic_kind == SemanticKind.TOOL_CALL.value else results
        target[identity] = ordinal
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
    seen_results: set[tuple[str, str, str]] = set()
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
        seen_results.add(result_ref_id)
    if len(calls) != len(seen_calls) or len(results) != len(seen_results):
        unpaired = (calls.keys() - seen_calls) | (results.keys() - seen_results)
        raise ContextAssemblySealPreflightError(
            "seal-dispatch-tool-pairing-conflict",
            f"tool entry 缺少配对: {sorted(unpaired)}",
        )


__all__ = [
    "ContextAssemblySealPreflightError",
    "canonical_tool_pairings",
    "validate_seal_dispatch_invariants",
    "validate_tool_append",
]
