"""封存选集与来源清单的绑定。"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import InitVar, dataclass, field
from itertools import islice
from operator import attrgetter, itemgetter

from immutables import Map

from app.domain.itemized.enums import (
    BaseDeltaRole,
    DetailAvailability,
    SelectionKind,
)
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import validate_hash_token
from app.domain.itemized.history_pages import HistoryPages
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import (
    CONTEXT_MANIFEST_VERSION,
    ContextRef,
    ToolSetIdentityRef,
    ToolSetRef,
    source_fields,
)
from app.domain.itemized.schema import (
    AVAILABILITIES,
    BASE_DELTA_ROLES,
    PROTECTIONS,
    SELECTION_KINDS,
    VISIBILITIES,
    validate_selection_compatibility,
)
from app.domain.itemized.validation import _non_empty_string


@dataclass(frozen=True, slots=True)
class ContextSelectionEntry:
    """Saver seal 时冻结的唯一有序 selection entry。"""

    assembly_id: str
    plan_ordinal: int
    ref: ContextRef | ToolSetIdentityRef
    selection_kind: str
    included: bool = True
    omission_reason: str | None = None
    loss: tuple[str, ...] = ()
    visibility: str = "internal"
    protection: str = "public"
    availability: str = "available"
    source_revision: str | None = None
    content_length: int | None = None
    content_hash: str | None = None
    detail_ref: DetailRef | None = None
    contribution_id: str | None = None
    base_delta_role: str = "none"
    source_overlay_epoch: int | None = None
    overlay_from_revision: str | None = None
    overlay_to_revision: str | None = None
    overlay_diff_hash: str | None = None
    contribution_ordinal: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ref, (ContextRef, ToolSetIdentityRef)):
            raise ItemSchemaError(
                "ContextSelectionEntry.ref 必须是 ContextRef 或 ToolSetIdentityRef"
            )
        _non_empty_string(self.assembly_id, "ContextSelectionEntry.assembly_id")
        if not isinstance(self.plan_ordinal, int) or isinstance(
            self.plan_ordinal, bool
        ) or self.plan_ordinal < 0:
            raise ItemSchemaError("ContextSelectionEntry.plan_ordinal 必须是非负整数")
        if not isinstance(self.included, bool):
            raise ItemSchemaError("ContextSelectionEntry.included 必须是 boolean")
        if isinstance(self.ref, ToolSetIdentityRef):
            if self.included and not isinstance(self.ref, ToolSetRef):
                raise ItemSchemaError("included tool_set selection 必须持有完整 ToolSetRef")
            if not self.included and isinstance(self.ref, ToolSetRef):
                # omission 从 seal 起只持有身份，不能先序列化正文再删字段。
                object.__setattr__(self, "ref", self.ref.identity_ref())
        for name, value in (
            ("source_overlay_epoch", self.source_overlay_epoch),
            ("contribution_ordinal", self.contribution_ordinal),
        ):
            if value is not None and (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 0
            ):
                raise ItemSchemaError(
                    f"ContextSelectionEntry.{name} 必须是非负整数或 NULL"
                )
        if self.selection_kind not in SELECTION_KINDS:
            raise ItemSchemaError(f"未知 selection_kind: {self.selection_kind}")
        if self.base_delta_role not in BASE_DELTA_ROLES:
            raise ItemSchemaError(f"未知 base_delta_role: {self.base_delta_role}")
        for name, value in (
            ("visibility", self.visibility),
            ("protection", self.protection),
            ("availability", self.availability),
        ):
            _non_empty_string(value, f"ContextSelectionEntry.{name}")
        if self.visibility not in VISIBILITIES:
            raise ItemSchemaError(f"未知 selection visibility: {self.visibility}")
        if self.protection not in PROTECTIONS:
            raise ItemSchemaError(f"未知 selection protection: {self.protection}")
        if self.availability not in AVAILABILITIES:
            raise ItemSchemaError(f"未知 selection availability: {self.availability}")
        if self.included:
            if self.availability != DetailAvailability.AVAILABLE:
                raise ItemSchemaError(
                    "included selection 的 source availability 必须是 available"
                )
            if self.omission_reason is not None:
                raise ItemSchemaError(
                    "included selection 不得携带 omission_reason"
                )
            if not isinstance(self.content_length, int) or isinstance(
                self.content_length, bool
            ) or self.content_length < 0:
                raise ItemSchemaError(
                    "included ContextSelectionEntry.content_length 必须是非负整数"
                )
        elif self.content_length is not None and (
            not isinstance(self.content_length, int)
            or isinstance(self.content_length, bool)
            or self.content_length < 0
        ):
            raise ItemSchemaError(
                "omitted ContextSelectionEntry.content_length 必须是非负整数或 NULL"
            )
        if self.source_revision is not None:
            _non_empty_string(self.source_revision, "ContextSelectionEntry.source_revision")
        if self.content_hash is not None:
            validate_hash_token(
                self.content_hash,
                "ContextSelectionEntry manifest content_hash",
            )
        if self.omission_reason is not None:
            _non_empty_string(
                self.omission_reason,
                "ContextSelectionEntry.omission_reason",
            )
        if self.detail_ref is not None:
            if not isinstance(self.detail_ref, DetailRef):
                raise ItemSchemaError("ContextSelectionEntry.detail_ref 必须是 typed DetailRef")
            self.detail_ref.require_owner(
                self.ref.session_id, self.ref.thread_id, self.assembly_id
            )
        if self.contribution_id is not None:
            _non_empty_string(
                self.contribution_id,
                "ContextSelectionEntry.contribution_id",
            )
        if not isinstance(self.loss, tuple) or not all(
            isinstance(value, str) and value for value in self.loss
        ):
            raise ItemSchemaError("ContextSelectionEntry.loss 必须是字符串 tuple")
        if not self.included and not self.omission_reason:
            raise ItemSchemaError("excluded selection 必须有 omission_reason")
        if not self.included and not self.loss:
            raise ItemSchemaError("plan-order-integrity: omitted selection 必须有 loss")
        if not self.included and (
            self.detail_ref is not None or self.contribution_ordinal is not None
        ):
            raise ItemSchemaError(
                "plan-order-integrity: omitted selection 不得分配 detail_ref/contribution_ordinal"
            )
        ref_type = getattr(self.ref, "ref_type", None)
        if not isinstance(ref_type, str):
            raise ItemSchemaError("selection ref 缺少 ref_type")
        # tag/ref_type/role 的组合只由统一矩阵判断；下方继续核对实际类型和 manifest。
        validate_selection_compatibility(
            self.selection_kind,
            ref_type,
            self.base_delta_role,
        )
        if self.selection_kind == SelectionKind.TOOL_SET:
            if not isinstance(self.ref, ToolSetIdentityRef):
                raise ItemSchemaError("tool_set selection 必须绑定 ToolSetIdentityRef")
            if self.ref.assembly_id != self.assembly_id:
                raise ItemSchemaError(
                    "tool_set selection 的 assembly_id 必须与 ToolSetRef 一致"
                )
            if any(
                value is not None
                for value in (self.detail_ref, self.contribution_id, self.contribution_ordinal)
            ):
                raise ItemSchemaError("ToolSetRef selection 不得绑定 detail/contribution")
        elif not isinstance(self.ref, ContextRef):
            raise ItemSchemaError("非 tool_set selection 必须绑定 ContextRef")
        ref_base_delta_role = (
            self.ref.base_delta_role if isinstance(self.ref, ContextRef) else BaseDeltaRole.NONE.value
        )
        ref_overlay_epoch = (
            self.ref.source_overlay_epoch if isinstance(self.ref, ContextRef) else None
        )
        if self.base_delta_role != ref_base_delta_role:
            raise ItemSchemaError(
                "selection base_delta_role 与 ContextRef manifest 不一致"
            )
        if self.source_overlay_epoch != ref_overlay_epoch:
            raise ItemSchemaError(
                "selection source_overlay_epoch 与 ref manifest 不一致"
            )
        ref_from_revision = (
            self.ref.overlay_from_revision if isinstance(self.ref, ContextRef) else None
        )
        ref_to_revision = (
            self.ref.overlay_to_revision if isinstance(self.ref, ContextRef) else None
        )
        ref_diff_hash = (
            self.ref.overlay_diff_hash if isinstance(self.ref, ContextRef) else None
        )
        if (
            self.overlay_from_revision != ref_from_revision
            or self.overlay_to_revision != ref_to_revision
            or self.overlay_diff_hash != ref_diff_hash
        ):
            raise ItemSchemaError("selection overlay diff manifest 与 ref 不一致")
        if (
            (self.included or self.source_revision is not None)
            and self.source_revision != self.ref.source_revision
        ):
            raise ItemSchemaError("selection source_revision 与 ref manifest 不一致")
        if (
            self.content_length is not None
            and self.content_length != self.ref.content_length
        ):
            raise ItemSchemaError("selection content_length 与 ref manifest 不一致")
        if (self.included or self.content_hash is not None) and self.content_hash != self.ref.content_hash:
            raise ItemSchemaError("selection content_hash 与 ref manifest 不一致")
        ref_visibility = (
            self.ref.visibility
            if isinstance(self.ref, ContextRef)
            else "internal"
        )
        if (
            self.visibility != ref_visibility
            or self.protection != self.ref.protection
            or self.availability != self.ref.availability
        ):
            raise ItemSchemaError(
                "selection visibility/protection/availability 与 ref manifest 不一致"
            )
        if isinstance(self.ref, ContextRef):
            if self.ref.ref_type == "canonical_item":
                if any(
                    value is not None
                    for value in (self.detail_ref, self.contribution_id, self.contribution_ordinal)
                ):
                    raise ItemSchemaError(
                        "canonical_history selection 不得绑定 detail/contribution"
                    )
            else:
                if self.included and not self.detail_ref:
                    raise ItemSchemaError(
                        "included request-only selection 必须绑定 detail_ref"
                    )
                contribution_backed = self.contribution_id is not None
                if self.contribution_ordinal is not None and not contribution_backed:
                    raise ItemSchemaError(
                        "contribution_ordinal 非空时必须绑定 contribution_id"
                    )
                if self.included and contribution_backed != (
                    self.contribution_ordinal is not None
                ):
                    raise ItemSchemaError(
                        "included contribution-backed selection 必须同时绑定 "
                        "contribution_id 与 contribution_ordinal"
                    )
                if self.selection_kind in {
                    SelectionKind.OVERLAY_BASE,
                    SelectionKind.OVERLAY_DELTA,
                } and self.included and not contribution_backed:
                    raise ItemSchemaError(
                        "included overlay selection 必须绑定 contribution"
                    )

    def to_dict(self, *, share_frozen_tools: bool = False) -> dict[str, object]:
        return {
            "format_version": CONTEXT_MANIFEST_VERSION,
            "assembly_id": self.assembly_id,
            "plan_ordinal": self.plan_ordinal,
            "ref": (self.ref.to_dict(share_frozen=True)
                    if share_frozen_tools and isinstance(self.ref, ToolSetRef) else self.ref.to_dict()),
            "selection_kind": self.selection_kind,
            "included": self.included,
            "omission_reason": self.omission_reason,
            "loss": list(self.loss),
            "visibility": self.visibility,
            "protection": self.protection,
            "availability": self.availability,
            **source_fields(self.ref.ref_type, self.source_revision, self.content_hash),
            "content_length": self.content_length,
            "detail_ref": self.detail_ref.to_dict() if self.detail_ref is not None else None,
            "contribution_id": self.contribution_id,
            "base_delta_role": self.base_delta_role,
            "source_overlay_epoch": self.source_overlay_epoch,
            "overlay_from_revision": self.overlay_from_revision,
            "overlay_to_revision": self.overlay_to_revision,
            "overlay_diff_hash": self.overlay_diff_hash,
            "contribution_ordinal": self.contribution_ordinal,
        }


@dataclass(frozen=True, slots=True, eq=False)
class OrderedRefs(Sequence[ContextRef]):
    """按本次来源位置读取历史，不每轮把来源插进一份新的全长数组。"""

    canonical: tuple[ContextRef, ...] | HistoryPages[ContextRef]
    sources: tuple[tuple[int, ContextRef], ...]

    def __len__(self) -> int:
        return len(self.canonical) + len(self.sources)

    def __getitem__(self, index):
        ordinal = range(len(self))[index]
        if isinstance(ordinal, range):
            return tuple(self[i] for i in ordinal)
        before = bisect_left(self.sources, ordinal, key=itemgetter(0))
        if before < len(self.sources) and self.sources[before][0] == ordinal:
            return self.sources[before][1]
        return self.canonical[ordinal - before]

    def __iter__(self):
        history = iter(self.canonical)
        start = 0
        for ordinal, ref in self.sources:
            yield from islice(history, ordinal - start)
            yield ref
            start = ordinal + 1
        yield from history

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, (tuple, OrderedRefs, HistoryPages)):
            return NotImplemented
        return self is other or len(self) == len(other) and all(a == b for a, b in zip(self, other, strict=True))


PlanRefs = tuple[ContextRef, ...] | HistoryPages[ContextRef] | OrderedRefs


@dataclass(frozen=True, slots=True, eq=False)
class LocalRefIndex:
    """已核验的本地历史与来源位置。前驱只参与构造，不保留历次采用链。"""

    session_id: str
    thread_id: str
    canonical: tuple[ContextRef, ...] | HistoryPages[ContextRef]
    sources: tuple[tuple[int, ContextRef], ...]
    previous: InitVar[LocalRefIndex | None] = None
    appended: InitVar[tuple[ContextRef, ...]] = ()
    inherited: tuple[ContextRef, ...] | HistoryPages[ContextRef] | None = field(init=False, repr=False, default=None)
    refs: PlanRefs = field(init=False)
    positions: Map[str, int] = field(init=False, repr=False)
    input_order: tuple[ContextRef, ...] | HistoryPages[ContextRef] = field(init=False, repr=False)

    def __post_init__(self, previous: LocalRefIndex | None, appended: tuple[ContextRef, ...]) -> None:
        if type(self.canonical) not in (tuple, HistoryPages) or type(self.sources) is not tuple or type(appended) is not tuple:
            raise ItemSchemaError("本地历史和来源位置必须不可变")
        # 只承认直接拿到的前驱序列。沿原目录追加尾部，不能拿另一个等长选集作证明。
        known = None
        if previous is not None and (self.canonical is previous.input_order or self.canonical is previous.canonical):
            previous.require_owner(self.session_id, self.thread_id)
            object.__setattr__(self, "inherited", self.canonical)
            known = previous.positions
        canonical = HistoryPages.extend(self.canonical, appended)
        object.__setattr__(self, "canonical", canonical)
        object.__setattr__(self, "input_order", canonical)
        positions = known if known is not None else Map()
        for ref in appended if known is not None else canonical:
            if (not isinstance(ref, ContextRef) or ref.ref_type != "canonical_item"
                    or (ref.session_id, ref.thread_id) != (self.session_id, self.thread_id)
                    or ref.availability != "available"):
                raise ItemSchemaError("source-mismatch: 本地历史必须是当前 owner 的可用 Item")
            if ref.ref_id in positions:
                raise ItemSchemaError("context ref registry 存在重复 ref_type/ref_id/thread_id")
            positions = positions.set(ref.ref_id, ref.item_sequence)
        object.__setattr__(self, "positions", positions)
        if not self.sources:
            object.__setattr__(self, "refs", self.canonical)
            return
        cursor = 0
        for i, pair in enumerate(self.sources):
            if type(pair) is not tuple:
                raise ItemSchemaError("来源位置必须不可变")
            ordinal, ref = pair
            if (type(ordinal) is not int or not cursor <= ordinal - i <= len(self.canonical)
                    or not isinstance(ref, ContextRef) or ref.ref_type != "request_only"):
                raise ItemSchemaError("本地历史的来源位置非法")
            cursor = ordinal - i
        object.__setattr__(self, "refs", OrderedRefs(canonical, self.sources))

    def extends(self, previous: LocalRefIndex) -> bool:
        return ((self.session_id, self.thread_id) == (previous.session_id, previous.thread_id)
                and self.inherited is previous.canonical)

    def follows_input(self, previous: LocalRefIndex) -> bool:
        return ((self.session_id, self.thread_id) == (previous.session_id, previous.thread_id)
                and self.inherited is previous.input_order)

    def select(self, selected: tuple[ContextRef, ...], prior: LocalRefIndex | None) -> LocalRefIndex:
        """来源按本次计划重绑，已采用的工具组沿用发送顺序。压缩仍用原始输入顺序。"""
        if prior is not None and not self.follows_input(prior):
            raise ItemSchemaError("本次选集未沿用指定前驱的输入顺序")
        slots = [] if prior is None else [
            (ordinal, selected[i]) for i, (ordinal, _) in enumerate(prior.sources)
        ]
        prefix = prior.canonical if prior is not None else ()
        additions = []
        for ordinal, ref in enumerate(selected[len(slots):], len(prior.refs) if prior is not None else 0):
            if ref.ref_type == "canonical_item":
                additions.append(ref)
            else:
                slots.append((ordinal, ref))
        tail = tuple(additions)
        incoming = self.canonical[len(prefix):]
        if (prior is None or prior.canonical is prior.input_order) and tail == incoming:
            result = LocalRefIndex(self.session_id, self.thread_id, self.canonical, tuple(slots), self)
            object.__setattr__(result, "inherited", self.inherited)
        else:
            result = LocalRefIndex(self.session_id, self.thread_id, prefix, tuple(slots), prior, tail)
            # 本轮仅重排时，下次仍接在原始输入顺序之后。缺项或换项要重新核验。
            if len(incoming) == len(tail) and set(map(id, incoming)) == set(map(id, tail)):
                object.__setattr__(result, "input_order", self.canonical)
        return result

    def require_owner(self, session_id: str, thread_id: str) -> None:
        if (self.session_id, self.thread_id) != (session_id, thread_id):
            raise ItemSchemaError("source-mismatch: 本地历史不属于当前 session/thread")


@dataclass(frozen=True, slots=True, eq=False)
class AdoptedSelection(Sequence[ContextSelectionEntry]):
    """普通采用共享不可变历史引用。本次身份和顺序由选集给出，按需展开对外的条目。"""

    assembly_id: str
    refs: PlanRefs
    explicit: tuple[ContextSelectionEntry, ...]
    local_index: LocalRefIndex | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        _non_empty_string(self.assembly_id, "AdoptedSelection.assembly_id")
        if (self.local_index is None and type(self.refs) is not tuple) or type(self.explicit) is not tuple:
            raise ItemSchemaError("普通采用需要不可变引用和选项")
        entries = iter(self.explicit)
        if self.local_index is not None and self.local_index.refs is not self.refs:
            raise ItemSchemaError("普通采用的历史索引与引用顺序不一致")
        for ordinal, ref in self.local_index.sources if self.local_index is not None else enumerate(self.refs):
            if not isinstance(ref, ContextRef):
                raise ItemSchemaError("普通采用的 ContextRef 非法")
            if ref.ref_type == "canonical_item":
                if ref.availability != "available":
                    raise ItemSchemaError("不可用的历史引用需要显式省略证据")
                continue
            entry = next(entries, None)
            if entry is None or entry.plan_ordinal != ordinal or entry.ref is not ref:
                raise ItemSchemaError("普通采用的来源位置与引用不一致")
        tools = set()
        for ordinal, entry in enumerate(entries, len(self.refs)):
            if entry.plan_ordinal != ordinal or not isinstance(entry.ref, ToolSetIdentityRef):
                raise ItemSchemaError("普通采用的工具集位置错误")
            if entry.ref.ref_id in tools:
                raise ItemSchemaError("selection 不得重复引用同一个工具集")
            tools.add(entry.ref.ref_id)
        if any(entry.assembly_id != self.assembly_id for entry in self.explicit):
            raise ItemSchemaError("普通采用的显式选项属于其它 assembly")

    def __len__(self) -> int:
        return self.explicit[-1].plan_ordinal + 1 if self.explicit and self.explicit[-1].plan_ordinal >= len(self.refs) else len(self.refs)

    def __getitem__(self, index):
        ordinal = range(len(self))[index]
        if isinstance(ordinal, range):
            return tuple(self[i] for i in ordinal)
        if ordinal >= len(self.refs) or self.refs[ordinal].ref_type != "canonical_item":
            return self.explicit[bisect_left(self.explicit, ordinal, key=attrgetter("plan_ordinal"))]
        ref = self.refs[ordinal]
        return ContextSelectionEntry(
            assembly_id=self.assembly_id, plan_ordinal=ordinal, ref=ref,
            selection_kind=SelectionKind.CANONICAL_HISTORY.value, visibility=ref.visibility,
            protection=ref.protection, source_revision=ref.source_revision,
            content_length=ref.content_length, content_hash=ref.content_hash,
        )

    def __eq__(self, other: object) -> bool:
        if isinstance(other, AdoptedSelection):
            return self is other or (self.assembly_id == other.assembly_id and self.refs == other.refs
                                     and self.explicit == other.explicit)
        if isinstance(other, tuple):
            return len(self) == len(other) and all(a == b for a, b in zip(self, other, strict=True))
        return NotImplemented

    def require_binding(self, assembly_id: str | None, refs: PlanRefs) -> None:
        if self.assembly_id != assembly_id or self.refs is not refs:
            raise ItemSchemaError("普通采用的选集与 assembly 或引用顺序不一致")


def explicit_entries(selection: tuple[ContextSelectionEntry, ...] | AdoptedSelection) -> tuple[ContextSelectionEntry, ...]:
    """只核对来源、详情和工具集时，无需生成历史条目。"""
    return selection.explicit if isinstance(selection, AdoptedSelection) else selection
