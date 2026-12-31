"""Context source runtime 的纯值合同与结果状态。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from app.domain.itemized.epoch.root_compilation import (
    SOURCE_POLICY_KEYS,
    RootPlacement,
    SourcePolicyKey,
)
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.plans.contributions import ContextContribution, SourceBinding
from app.schemas.gateway.skill_sources import PluginSkillSourceDTO

SkillLoadMode = Literal["snapshot", "tracked", "untrack"]


@dataclass(frozen=True, slots=True)
class SourceObservationResult:
    """本次观察的处理结果；pending 只表示该来源有待封存更新，不表示已生效。"""

    source_id: str
    status: Literal["unchanged", "baseline_restored", "not_tracked", "accepted"]
    pending: bool

    def require_tracked(self) -> None:
        """持续更新的生产入口不得把未跟踪误当作没有变化。"""
        if self.status == "not_tracked":
            raise RuntimeError(f"context-source-not-tracked: source_id={self.source_id}")

    def __bool__(self) -> bool:
        raise TypeError("SourceObservationResult 必须显式读取 status 或 pending")


@dataclass(frozen=True, slots=True)
class PublishedContextSourceRevision:
    """来源 owner 在准备边界冻结的已发布完整 revision；没有 locator 或控制状态。"""

    source_id: str
    revision: str
    content: str

    def __post_init__(self) -> None:
        for name in ("source_id", "revision"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"PublishedContextSourceRevision.{name} 必须是非空字符串")
        if not isinstance(self.content, str):
            raise TypeError("PublishedContextSourceRevision.content 必须是字符串")


def rendered_content(payload: object) -> str:
    if not isinstance(payload, Mapping) or set(payload) != {"content"} or not isinstance(payload["content"], str):
        raise ValueError("source-cut-frontier-conflict: 无效的冻结来源正文")
    return payload["content"]


@dataclass(frozen=True, slots=True)
class ContextSourceDescriptor:
    """来源的内部描述；locator 只存在于服务端。"""

    source_id: str
    source_kind: str
    name: str
    description: str
    internal_locator: str
    resource_uri: str | None = None
    root_placement: RootPlacement = "tail_only"
    policy_key: SourcePolicyKey | None = None
    # owner 提供完整状态，新 epoch 仅保留当前有效版本。
    replaces_retained_history: bool = False
    # 只有来源 owner 能确认失效。普通空文件仍是一次正文更新。
    inactive_revision: str | None = None
    # 成员有独立身份的来源由 owner 表达当前集合的变化。
    render_update: Callable[[str, str], str] | None = None
    # 普通来源默认由版本库保留正文。已有资源直接投影原 facet，专属模式由原 owner 处理。
    read_frozen: Callable[[object], str] | Literal["special", "canonical"] = rendered_content
    inherit_cut: bool = True
    allow_missing_on_new_turn: bool = False

    def binding(self, content: str) -> SourceBinding:
        return SourceBinding(source_ref=self.source_id, rendered_revision=(
            sha256_jcs({"content": content}) if self.read_frozen is rendered_content else None
        ))

    def __post_init__(self) -> None:
        for field_name in (
            "source_id",
            "source_kind",
            "name",
            "internal_locator",
        ):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"ContextSourceDescriptor.{field_name} 必须是非空字符串")
        if not callable(self.read_frozen) and self.read_frozen not in ("special", "canonical"):
            raise ValueError(f"tracked-source-unavailable: {self.source_id} 缺少冻结版本读取能力")
        if not isinstance(self.description, str):
            raise TypeError("ContextSourceDescriptor.description 必须是字符串")
        if self.root_placement not in {"root_eligible", "tail_only"}:
            raise ValueError("ContextSourceDescriptor.root_placement 非法")
        if self.policy_key is not None and (
            self.policy_key not in SOURCE_POLICY_KEYS
            or self.root_placement != "root_eligible"
        ):
            raise ValueError("ContextSourceDescriptor policy 必须是 root_eligible 规则")
        if self.resource_uri is not None and (
            not isinstance(self.resource_uri, str) or not self.resource_uri
        ):
            raise ValueError(
                "ContextSourceDescriptor.resource_uri 必须是非空字符串或 None"
            )


@dataclass(frozen=True, slots=True)
class PendingSourceObservation:
    """等待 CSM 消费的一条轻量 observation 标记。

    该值只描述「某来源需要读取哪个 revision」；正文始终由来源 owner 的权威
    内存快照提供，CSM 不执行 I/O。``revision is None`` 表示只知道「该来源可能
    有新事实」，由消费方按权威快照对账（用于通知丢失后的全量 reconcile）。
    """

    source_id: str
    revision: str | None


@dataclass(frozen=True, slots=True)
class ContextSourceDelta:
    """准备交给唯一 ContextStore owner 的上下文尾部 item。

    previous_revision 是 from 基准，恒等于提交时刻的 latest visible
    committed revision；content_hash 是注入载荷（diff 或完整正文）的
    确定性 hash；observation_provenance 按观察顺序记录被合并进本 delta
    的 observed revisions，不包含 from 基准本身。多个 pending
    observation 在提交前合并为唯一 delta，不产生中间 context item。
    """

    source_id: str
    source_name: str
    source_kind: str
    revision: str
    previous_revision: str | None
    content: str
    content_hash: str
    observation_provenance: tuple[str, ...] = ()
    wire_role: Literal["user"] = "user"
    kind: Literal["activation", "delta", "rebuild"] = "activation"
    # 选择次序区分 A→B→A；控制 CAS 只用作同来源重复版本更新的不可变 item 身份。
    selection_sequence: int = 0
    control_revision: int = 0
    # 没有控制行的冻结来源以调用身份区分重复的版本更新。
    update_key: str | None = None
    # Fork 的 wire 差分可基于继承版本，目标控制态仍按 previous_revision 提交。
    inherited_base: tuple[str, str] | None = None


SkillLoadStatus = Literal["loaded", "already_active", "not_tracked", "rebound"]
SkillLoadAppendStatus = Literal["appended", "already_active", "none"]


def next_skill_selection_sequence(
    source_id: str, sequences: Sequence[tuple[str, int]], *, fallback_source_id: str | None = None,
) -> int:
    """同名选择只比较 owner 分配的次序，不比较各来源的 CAS 或时间戳。"""
    maximum = max((sequence for _, sequence in sequences), default=0)
    current = [identity for identity, sequence in sequences if sequence == maximum and sequence > 0]
    if len(current) > 1:
        raise RuntimeError("skill-selection-conflict: 同名来源具有重复选择次序")
    selected = current[0] if current else fallback_source_id
    return maximum if selected == source_id else maximum + 1


def full_source_id(source_id: str, revision: str) -> str:
    return f"source-full:{source_id}:{revision}"


def source_delta_id(delta: ContextSourceDelta) -> str:
    """一次冻结更新的身份；允许同正文版本在后续真实选择中再次生效。"""
    identity = f"source-update:{delta.source_id}:{delta.revision}:{delta.kind}"
    if delta.update_key is not None:
        return f"{identity}:{delta.update_key}"
    if delta.control_revision or delta.source_kind in {"skill", "mcp_tool_catalog"}:
        return f"{identity}:{delta.selection_sequence}:{delta.control_revision}"
    return identity


class ContextSourceTrackingStateConflict(RuntimeError):
    """同一 (owner thread, normalized name) 存在多个 active registration。

    OpenSpec 3.14 的闭合错误合同：检测到重复 active tracked registration
    时 fail closed，code 固定为 tracking-state-conflict，不静默挑选
    其中一个 registration，也不伪造成功状态。
    """

    code = "tracking-state-conflict"


class SkillCatalogSnapshotConflict(RuntimeError):
    """skill_load 的冻结 SkillCatalog binding 与运行态不一致。

    OpenSpec 4.3 闭合错误合同：冻结 Turn/ModelCall SkillCatalogSnapshot
    缺失、binding 与已登记来源不一致或 activation revision 与 live 状态
    冲突时 fail closed，code 固定为 skill-catalog-snapshot-conflict，
    不回退读盘，也不静默改用当前 catalog。
    """

    code = "skill-catalog-snapshot-conflict"


def _normalize_skill_name(name: str) -> str:
    """Skill 逻辑名的唯一归一化：剥离首尾空白；大小写保持敏感。

    与虚拟资源 grammar 的固定 segment 一致，catalog 名称大小写敏感，
    normalized name 只做空白归一，避免同一 registration 出现两个索引键。
    """
    return name.strip()


def pending_skill_selections(
    selections: Iterable[tuple[str, str, int, int]],
) -> tuple[str, ...]:
    """只有同名来源中最后一次显式选择还需要恢复其待封存正文。"""
    rows = [(source_id, _normalize_skill_name(name), sequence, visible)
            for source_id, name, sequence, visible in selections]
    latest: dict[str, int] = {}
    for _, name, sequence, _ in rows:
        latest[name] = max(latest.get(name, 0), sequence)
    return tuple(source_id for source_id, name, sequence, visible in rows
                 if sequence == latest[name] and sequence > visible)


@dataclass(frozen=True, slots=True)
class SkillLoadReceipt:
    """skill_load 的脱敏返回值，不包含 locator、credential 或正文。

    ``display_uri`` 是模型可见的 backyard:// 虚拟资源 URI，属于
    ResourceProvenance 而非 Skill metadata；未绑定 descriptor 的恢复
    registration 返回 None，不得伪造 URI。``revision`` 在 snapshot/tracked
    模式下是冻结 activation facet 的 JCS revision；在 untrack 模式下是被定位
    registration 的 latest revision，没有 active tracked registration 时取当前
    解析 registration 的 latest revision。``content_hash`` 是 activation facet
    正文（frontmatter 之后）精确 UTF-8 字节的 SHA-256；完整 ``SKILL.md``
    原始字节的 ``raw_revision``（保留 frontmatter）记录于
    ``ResourceSnapshot.source_lineage``，与此 ``content_hash`` 不同。
    """

    name: str
    mode: SkillLoadMode
    revision: str | None
    queued: bool
    tracked: bool
    display_uri: str | None = None
    content_hash: str | None = None
    status: SkillLoadStatus = "loaded"
    append_status: SkillLoadAppendStatus = "none"
    source_rebound: bool = False


@dataclass(frozen=True, slots=True)
class SkillCatalogBinding:
    """冻结 SkillCatalog activation binding。

    body 是 D1 发布的 activation facet 精确正文（frontmatter 之后），
    冻结进 binding 后 skill_load 在工具路径零 I/O 解析；模型可见结果
    永远不含 body。
    """

    name: str
    resource_id: str
    entry_identity: str
    display_uri: str
    activation_revision: str
    body: str
    description: str = ""
    plugin: PluginSkillSourceDTO | None = None
    distribution_id: str | None = None
    content_hash: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        for field_name in (
            "name",
            "resource_id",
            "entry_identity",
            "display_uri",
            "activation_revision",
        ):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value:
                raise ValueError(
                    f"SkillCatalogBinding.{field_name} 必须是非空字符串"
                )
        if not isinstance(self.body, str) or not isinstance(self.description, str):
            raise TypeError("SkillCatalogBinding.body/description 必须是字符串")
        object.__setattr__(
            self,
            "content_hash",
            "sha256:" + hashlib.sha256(self.body.encode("utf-8")).hexdigest(),
        )


@dataclass(frozen=True, slots=True)
class SkillCatalogActivationSnapshot:
    """冻结在 Turn/ModelCall 边界的 SkillCatalog activation snapshot。

    snapshot/tracked 只从本 snapshot 的 exact binding 解析；同名 catalog
    新 revision 不会改变已冻结调用，untrack 也不读本 snapshot。
    """

    catalog_revision: str
    entries: Mapping[str, SkillCatalogBinding]
    # effective entries 决定新 load；全部仍存在的原来源供既有 tracked registration 冻结。
    sources: Mapping[str, SkillCatalogBinding] = field(default_factory=dict)
    plugin_refs: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.catalog_revision, str) or not self.catalog_revision:
            raise ValueError(
                "SkillCatalogActivationSnapshot.catalog_revision 必须是非空字符串"
            )
        if not isinstance(self.entries, Mapping):
            raise TypeError("SkillCatalogActivationSnapshot.entries 必须是 Mapping")
        for name, binding in self.entries.items():
            if not isinstance(name, str) or not name:
                raise ValueError(
                    "SkillCatalogActivationSnapshot entry 名必须是非空字符串"
                )
            if binding.name != name:
                raise ValueError(
                    "SkillCatalogActivationSnapshot entry 名与 binding.name 不一致: "
                    f"{name!r} != {binding.name!r}"
                )
        sources = dict(self.sources)
        for binding in self.entries.values():
            existing = sources.get(binding.display_uri)
            if existing is not None and existing != binding:
                raise ValueError("SkillCatalogActivationSnapshot 同一来源 binding 不一致")
            sources[binding.display_uri] = binding
        if any(uri != binding.display_uri for uri, binding in sources.items()):
            raise ValueError("SkillCatalogActivationSnapshot 来源 URI 与 binding 不一致")
        object.__setattr__(self, "entries", MappingProxyType(dict(self.entries)))
        object.__setattr__(self, "sources", MappingProxyType(sources))


@dataclass(frozen=True, slots=True)
class HistoricalSourceFrame:
    """切点内已验证的来源内容与原采用位置，只在恢复请求时使用。"""

    contribution: ContextContribution
    after_item_id: str | None
    content: str
    operation: Literal["activate", "update", "replace"]
    ordinal: int


@dataclass(frozen=True, slots=True)
class ContextSourceSnapshot:
    """模型调用边界冻结的完整正文；确认时不能读取更新后的 desired。"""

    descriptor: ContextSourceDescriptor
    revision: str
    content: str
    applied_revision: str | None
    tracked: bool
    expected_control_revision: int | None = None
    selection_sequence: int = 0
    history: tuple[HistoricalSourceFrame, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.descriptor, ContextSourceDescriptor):
            raise TypeError("ContextSourceSnapshot.descriptor 必须是 typed descriptor")
        if not isinstance(self.revision, str) or not self.revision:
            raise ValueError("ContextSourceSnapshot.revision 必须是非空字符串")
        if not isinstance(self.content, str):
            raise TypeError("ContextSourceSnapshot.content 必须是字符串")
        if self.applied_revision is not None and (
            not isinstance(self.applied_revision, str) or not self.applied_revision
        ):
            raise ValueError("ContextSourceSnapshot.applied_revision 必须是非空字符串或 None")
        if not isinstance(self.tracked, bool):
            raise TypeError("ContextSourceSnapshot.tracked 必须是 boolean")
        if self.expected_control_revision is not None and (
            type(self.expected_control_revision) is not int or self.expected_control_revision < 1
        ):
            raise ValueError("ContextSourceSnapshot.expected_control_revision 必须是正整数或 None")


@dataclass(frozen=True, slots=True)
class PendingContextSourceBatch:
    """一次待提交的来源变更准备结果。

    prepare_pending 只读：不推进 applied revision，不改变任何持久状态。
    完整正文与 delta 一起冻结；只有 assembly seal 成功后才能确认 applied。
    sources 还携带已应用来源的完整正文，供真正的新 epoch 编译 root。
    """

    deltas: tuple[ContextSourceDelta, ...]
    sources: tuple[ContextSourceSnapshot, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.sources, tuple) or not all(
            isinstance(source, ContextSourceSnapshot) for source in self.sources
        ):
            raise TypeError("PendingContextSourceBatch.sources 必须是 typed tuple")
        by_id = {source.descriptor.source_id: source for source in self.sources}
        if len(by_id) != len(self.sources):
            raise ValueError("冻结 source snapshot 的 source_id 必须唯一")
        seen: set[str] = set()
        for delta in self.deltas:
            source = by_id.get(delta.source_id)
            if source is None or delta.source_id in seen or (
                delta.revision != source.revision
                or delta.previous_revision != source.applied_revision
                or delta.source_kind != source.descriptor.source_kind
                or delta.source_name != source.descriptor.name
            ):
                raise ValueError("冻结 delta 与完整 source snapshot 不一致")
            seen.add(delta.source_id)


@dataclass(frozen=True, slots=True)
class CommittedContextSourceBatch:
    """一次 model_call pending 提交的结果；重复提交复用同一结果对象。"""

    deltas: tuple[ContextSourceDelta, ...]
    assembly_id: str

__all__ = [
    "CommittedContextSourceBatch", "ContextSourceDelta", "ContextSourceDescriptor", "ContextSourceSnapshot",
    "ContextSourceTrackingStateConflict", "PendingContextSourceBatch",
    "PendingSourceObservation", "SkillCatalogActivationSnapshot",
    "SkillCatalogBinding", "SkillCatalogSnapshotConflict",
    "SkillLoadAppendStatus", "SkillLoadMode", "SkillLoadReceipt", "SkillLoadStatus",
    "SourceObservationResult",
]
