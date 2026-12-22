"""Prefix epoch 与稳定前缀合同的领域定义。

本模块是 OpenSpec add-context-injection-lifecycle 任务 1.2/1.4 的 domain
owner:定义 prefix_epoch、epoch_reason、ParentAssemblyRef、
PendingPrefixEpochTransition、stable prefix byte length/hash、
Provider-profile item frame、精确 ToolSetRef/policy compatibility key 与
appended item refs。只提供纯值对象与合同校验,不读取 rollout、Provider、
CSM 或任何运行时状态。

合同要点:
- epoch_reason 包含 initial、compaction、rewind、toolset_changed 与
  runtime_notice_consumed、provider_changed；真实路由选择的 Provider 变化只重投影既有内容。
- pending transition 没有 wire bytes 且不是 applied epoch;只有首个
  assembly 成功 seal 才应用 epoch 并消费 transition。
- 同一 epoch 内只能追加,父 assembly 前缀必须逐字节一致;阈值与 hash
  算法固定,不可由调用方覆盖。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from typing import Literal

from app.core.text_diff import apply_source_unified_diff
from app.domain.itemized.enums import PayloadKind
from app.domain.itemized.epoch.source_protocol import (
    SOURCE_PROTOCOLS,
    SourceProtocolVersion,
    parse_source_blocks,
)
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import (
    _ensure_json_value,
    canonical_json_bytes,
    copy_json_value,
    sha256_jcs,
    validate_hash_token,
)
from app.domain.itemized.identity.refs import ToolSetRef
from app.domain.itemized.validation import _non_empty_string

_SHA256_BYTES_PATTERN = re.compile(r"^sha256:bytes:v1:[0-9a-f]{64}$")
_WIRE_ROLES = frozenset({"system", "user", "assistant", "tool"})
SourceTrackingAtSeal = Literal["tracked", "untracked"]
"""来源在本次封存时的追踪事实；canonical 引用用 None 表示不适用。"""
_APPEND_REF_TYPES = frozenset({"canonical_item", "source_item", "fork_tool_receipt"})


class EpochContractError(ItemSchemaError):
    """prefix epoch 合同被非法组合破坏。"""

    error_code = "epoch-contract-violation"


class StablePrefixViolationError(ItemSchemaError):
    """父 assembly 稳定前缀的长度、hash 或逐字节内容不一致。"""

    error_code = "stable-prefix-violation"


class ToolSetRebaseRequiredError(ItemSchemaError):
    """desired ToolSet/policy 与 applied binding 不同,必须先 hard rebase。"""

    error_code = "toolset-hard-rebase-required"


class ProviderProfileChangeRequiresRebuildError(ItemSchemaError):
    """已有 assembly 后 desired provider profile 变化,只能随合法新 epoch 原子 applied。"""

    error_code = "provider-profile-change-requires-rebuild"


class SourceIdentityConflictError(ItemSchemaError):
    """同一 source identity/revision 被贡献了不一致正文或重复 body。"""

    error_code = "source-identity-conflict"


class EpochReason(StrEnum):
    """能开启新 prefix epoch 的闭合原因集合。"""

    INITIAL = "initial"
    COMPACTION = "compaction"
    REWIND = "rewind"
    TOOLSET_CHANGED = "toolset_changed"
    RUNTIME_NOTICE_CONSUMED = "runtime_notice_consumed"
    PROVIDER_CHANGED = "provider_changed"
    MEMORY_SOURCE_WITHDRAWN = "memory_source_withdrawn"


REBUILD_EPOCH_REASONS: frozenset[EpochReason] = frozenset(
    {
        EpochReason.COMPACTION,
        EpochReason.REWIND,
        EpochReason.TOOLSET_CHANGED,
        EpochReason.RUNTIME_NOTICE_CONSUMED,
        EpochReason.PROVIDER_CHANGED,
        EpochReason.MEMORY_SOURCE_WITHDRAWN,
    }
)
PENDING_TRANSITION_REASONS: frozenset[EpochReason] = frozenset(
    {EpochReason.COMPACTION, EpochReason.REWIND, EpochReason.RUNTIME_NOTICE_CONSUMED}
)


def _positive_int(value: object, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ItemSchemaError(f"{field_name} 必须是正整数")
    return value


def _validate_epoch_reason(value: object, field_name: str) -> EpochReason:
    if not isinstance(value, EpochReason):
        raise EpochContractError(
            f"{field_name} 必须是 EpochReason 闭合集合成员,收到 {value!r};"
            "不接受闭合集合之外的 epoch reason"
        )
    return value


@dataclass(frozen=True, slots=True)
class PrefixEpoch:
    """SessionThread 内单调递增的 prefix epoch 值对象。

    同一 Turn 允许多个 model-call-scoped epoch:每次合法重建都会让
    ordinal 递增,turn_id 只作 provenance,不限制 epoch 数量。
    """

    ordinal: int
    reason: EpochReason
    turn_id: str | None = None

    def __post_init__(self) -> None:
        _positive_int(self.ordinal, "PrefixEpoch.ordinal")
        _validate_epoch_reason(self.reason, "PrefixEpoch.reason")
        if self.reason == EpochReason.INITIAL and self.ordinal != 1:
            raise EpochContractError("initial epoch 的 ordinal 必须是 1")
        if self.turn_id is not None:
            _non_empty_string(self.turn_id, "PrefixEpoch.turn_id")

    @property
    def token(self) -> str:
        return f"prefix-epoch:{self.ordinal}:{self.reason.value}"


@dataclass(frozen=True, slots=True)
class ParentAssemblyRef:
    """同一 epoch 内后续 assembly 必须逐字节继承的父前缀引用。"""

    assembly_id: str
    epoch_ordinal: int
    prefix_byte_length: int
    prefix_hash: str

    def __post_init__(self) -> None:
        _non_empty_string(self.assembly_id, "ParentAssemblyRef.assembly_id")
        _positive_int(self.epoch_ordinal, "ParentAssemblyRef.epoch_ordinal")
        if (
            not isinstance(self.prefix_byte_length, int)
            or isinstance(self.prefix_byte_length, bool)
            or self.prefix_byte_length < 0
        ):
            raise ItemSchemaError("ParentAssemblyRef.prefix_byte_length 必须是非负整数")
        if (
            not isinstance(self.prefix_hash, str)
            or _SHA256_BYTES_PATTERN.fullmatch(self.prefix_hash) is None
        ):
            raise ItemSchemaError(
                "ParentAssemblyRef.prefix_hash 必须符合 sha256:bytes:v1:<64位小写hex>"
            )


@dataclass(frozen=True, slots=True)
class RuntimeNoticeAcceptanceRef:
    """指向 acceptance commit 中冻结选集的不可变引用，不复制消费账本。"""

    acceptance_commit_id: int
    selection_hash: str

    def __post_init__(self) -> None:
        _positive_int(self.acceptance_commit_id, "notice.acceptance_commit_id")
        validate_hash_token(self.selection_hash, "notice.selection_hash")


@dataclass(frozen=True, slots=True)
class PendingPrefixEpochTransition:
    """source boundary 或 acceptance 求差产生的 pending epoch 迁移。

    pending transition 没有 wire bytes 且不是 applied epoch;只有首个
    assembly 成功 seal 后才允许消费一次。initial 与 toolset_changed 不走
    pending transition(后者在 model-call safe boundary 直接生效)。
    """

    transition_id: str
    reason: EpochReason
    turn_id: str | None = None
    consumed: bool = False
    notice_acceptance: RuntimeNoticeAcceptanceRef | None = None

    def __post_init__(self) -> None:
        _non_empty_string(self.transition_id, "PendingPrefixEpochTransition.transition_id")
        _validate_epoch_reason(self.reason, "PendingPrefixEpochTransition.reason")
        if self.reason not in PENDING_TRANSITION_REASONS:
            raise EpochContractError(
                "PendingPrefixEpochTransition.reason 必须是持久边界原因,"
                f"收到 {self.reason.value!r}"
            )
        if self.turn_id is not None:
            _non_empty_string(self.turn_id, "PendingPrefixEpochTransition.turn_id")
        if not isinstance(self.consumed, bool):
            raise ItemSchemaError("PendingPrefixEpochTransition.consumed 必须是 boolean")
        if self.notice_acceptance is not None and not isinstance(
            self.notice_acceptance, RuntimeNoticeAcceptanceRef
        ):
            raise ItemSchemaError("pending notice acceptance 必须是 typed ref")
        if self.reason == EpochReason.RUNTIME_NOTICE_CONSUMED and self.notice_acceptance is None:
            raise EpochContractError("runtime notice boundary 缺少冻结 acceptance 引用")

    def consume(self) -> PendingPrefixEpochTransition:
        """返回已消费副本;重复消费直接失败,不允许二次应用。"""
        if self.consumed:
            raise EpochContractError(
                f"pending transition {self.transition_id!r} 已消费,"
                "只能随首个成功 seal 应用一次"
            )
        return replace(self, consumed=True)


@dataclass(frozen=True, slots=True)
class AppendedItemRef:
    """追加 item 的 typed 引用,携带 source 绑定供冲突校验。

    canonical_item 不得携带 source 字段;source_item 必须携带
    source_identity 与明确的封存追踪状态；tracked 还必须有 source_revision。
    canonical 的 None 表示不适用，与来源的 untracked 严格区分。
    """

    ref_type: Literal["canonical_item", "source_item", "fork_tool_receipt"]
    ref_id: str
    source_identity: str | None = None
    source_revision: str | None = None
    source_tracking_at_seal: SourceTrackingAtSeal | None = None

    def __post_init__(self) -> None:
        if self.ref_type not in _APPEND_REF_TYPES:
            raise ItemSchemaError(f"未知 AppendedItemRef.ref_type: {self.ref_type}")
        _non_empty_string(self.ref_id, "AppendedItemRef.ref_id")
        if self.ref_type != "source_item":
            if self.source_identity is not None or self.source_revision is not None:
                raise ItemSchemaError("非来源 AppendedItemRef 不得携带 source 绑定")
            if self.source_tracking_at_seal is not None:
                raise ItemSchemaError("非来源 AppendedItemRef 不得声明 tracking 状态")
            return
        if self.source_tracking_at_seal not in {"tracked", "untracked"}:
            raise ItemSchemaError(
                "source AppendedItemRef.source_tracking_at_seal 必须是 tracked 或 untracked"
            )
        _non_empty_string(self.source_identity, "AppendedItemRef.source_identity")
        if self.source_tracking_at_seal == "tracked":
            _non_empty_string(self.source_revision, "AppendedItemRef.source_revision")


@dataclass(frozen=True, slots=True)
class ProviderProfileItemFrame:
    """Provider profile 下单个 wire context item 的不可变 frame。

    frame_bytes 是 RFC 8785 JCS 无空白 UTF-8 编码,是稳定前缀的最小拼接
    单元;hash 算法固定为 sha256:jcs:v1,不可由调用方覆盖。
    item_refs 按模型正文中的来源块顺序冻结，每个成员独立保留追踪事实。
    """

    ordinal: int
    provider_profile: str
    role: str
    payload_kind: str
    content: object
    item_refs: tuple[AppendedItemRef, ...]
    source_protocol: SourceProtocolVersion | None = None
    _canonical_bytes: bytes = field(init=False, repr=False, compare=False)

    def __getattribute__(self, name: str) -> object:
        value = object.__getattribute__(self, name)
        return copy_json_value(value) if name == "content" else value

    def __post_init__(self) -> None:
        object.__setattr__(self, "content", copy_json_value(object.__getattribute__(self, "content")))
        _positive_int(self.ordinal, "ProviderProfileItemFrame.ordinal")
        _non_empty_string(self.provider_profile, "ProviderProfileItemFrame.provider_profile")
        if self.role not in _WIRE_ROLES:
            raise ItemSchemaError(f"未知 wire role: {self.role}")
        if self.payload_kind not in {item.value for item in PayloadKind}:
            raise ItemSchemaError(f"未知 payload_kind: {self.payload_kind}")
        object.__setattr__(self, "item_refs", tuple(self.item_refs))
        if not self.item_refs or any(not isinstance(ref, AppendedItemRef) for ref in self.item_refs):
            raise ItemSchemaError("ProviderProfileItemFrame.item_refs 必须是非空 typed 引用序列")
        if len({(ref.ref_type, ref.ref_id) for ref in self.item_refs}) != len(self.item_refs):
            raise ItemSchemaError("ProviderProfileItemFrame 不得重复引用同一 item")
        if self.item_refs[0].ref_type == "fork_tool_receipt" and self.role != "tool":
            raise ItemSchemaError("分支工具回执必须使用 tool role")
        if len(self.item_refs) > 1 and (
            self.role != "user" or self.source_protocol is None
            or any(ref.ref_type != "source_item" for ref in self.item_refs)
        ):
            raise ItemSchemaError("只有封装后的 user 来源 frame 可以包含多个 item")
        if self.source_protocol is not None and (
            type(self.source_protocol) is not int or self.source_protocol not in SOURCE_PROTOCOLS
            or any(ref.ref_type != "source_item" for ref in self.item_refs)
        ):
            raise ItemSchemaError("ProviderProfileItemFrame.source_protocol 非法")
        _ensure_json_value(self.content, "ProviderProfileItemFrame.content")
        # 正文已隔离且 frame 不可变；同一 frame 的 JCS v1 编码只生成一次。
        object.__setattr__(self, "_canonical_bytes", canonical_json_bytes(self.frame_manifest()))

    def frame_manifest(self) -> dict[str, object]:
        return {
            "ordinal": self.ordinal,
            "provider_profile": self.provider_profile,
            "role": self.role,
            "payload_kind": self.payload_kind,
            "content": self.content,
        }

    def frame_bytes(self) -> bytes:
        return self._canonical_bytes

    def frame_hash(self) -> str:
        return "sha256:jcs:v1:" + hashlib.sha256(self._canonical_bytes).hexdigest()

    def to_dict(self) -> dict[str, object]:
        """持久 frame 只包含原始合同字段，不暴露派生 JCS 字节。"""
        return {**self.frame_manifest(), "item_refs": tuple(asdict(ref) for ref in self.item_refs), **(
            {"source_protocol": self.source_protocol} if self.source_protocol is not None else {}
        )}


@dataclass(frozen=True, slots=True)
class StablePrefixDigest:
    """稳定前缀的字节长度与 hash。"""

    prefix_byte_length: int
    prefix_hash: str


@dataclass(frozen=True, slots=True)
class PrefixEpochState:
    """一个 prefix epoch 的功能性状态快照。

    frames 是当前 epoch 内按 plan ordinal 排列的全部 wire frames;parent
    指向同 epoch 上一个成功 seal 的 assembly,后续 seal 必须逐字节继承其
    前缀。epoch_applied 只有在首个 assembly 成功 seal 后才为 True,对齐
    pending transition 的应用时机。
    """

    epoch: PrefixEpoch
    provider_profile: str
    tool_compatibility_key: str
    epoch_applied: bool
    frames: tuple[ProviderProfileItemFrame, ...] = ()
    appended_refs: tuple[AppendedItemRef, ...] = ()
    parent: ParentAssemblyRef | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "frames", tuple(self.frames))
        object.__setattr__(self, "appended_refs", tuple(self.appended_refs))
        if any(not isinstance(frame, ProviderProfileItemFrame) for frame in self.frames):
            raise ItemSchemaError("PrefixEpochState.frames 元素必须是 ProviderProfileItemFrame")
        if any(not isinstance(ref, AppendedItemRef) for ref in self.appended_refs):
            raise ItemSchemaError("PrefixEpochState.appended_refs 元素必须是 AppendedItemRef")
        if not isinstance(self.epoch, PrefixEpoch):
            raise EpochContractError("PrefixEpochState.epoch 必须是 PrefixEpoch")
        _non_empty_string(self.provider_profile, "PrefixEpochState.provider_profile")
        validate_hash_token(
            self.tool_compatibility_key, "PrefixEpochState.tool_compatibility_key"
        )
        if not isinstance(self.epoch_applied, bool):
            raise ItemSchemaError("PrefixEpochState.epoch_applied 必须是 boolean")
        if self.parent is not None and not isinstance(self.parent, ParentAssemblyRef):
            raise EpochContractError("PrefixEpochState.parent 必须是 ParentAssemblyRef")
        if self.parent is not None and self.parent.epoch_ordinal != self.epoch.ordinal:
            raise EpochContractError("parent assembly 必须属于当前 prefix epoch")

    def to_dict(self) -> dict[str, object]:
        """prepare hash 与封存 DTO 共用同一显式状态投影。"""
        return {
            "epoch": {
                "ordinal": self.epoch.ordinal,
                "reason": self.epoch.reason.value,
                "turn_id": self.epoch.turn_id,
            },
            "provider_profile": self.provider_profile,
            "tool_compatibility_key": self.tool_compatibility_key,
            "epoch_applied": self.epoch_applied,
            "frames": tuple(frame.to_dict() for frame in self.frames),
            "appended_refs": tuple(asdict(ref) for ref in self.appended_refs),
            "parent": asdict(self.parent) if self.parent is not None else None,
        }

    @property
    def prefix_byte_length(self) -> int:
        return len(stable_prefix_bytes(self.frames))

    @property
    def prefix_hash(self) -> str:
        return stable_prefix_hash(stable_prefix_bytes(self.frames))


@dataclass(frozen=True, slots=True)
class SealedPrefixAssembly:
    """一次成功 seal 的结果快照。"""

    assembly_id: str
    state: PrefixEpochState
    parent: ParentAssemblyRef | None
    appended_refs: tuple[AppendedItemRef, ...]
    prefix_byte_length: int
    prefix_hash: str
    consumed_transition: PendingPrefixEpochTransition | None = None


def stable_prefix_hash(prefix_bytes: bytes) -> str:
    """固定算法的原始字节前缀 hash:sha256:bytes:v1。"""
    if not isinstance(prefix_bytes, bytes):
        raise ItemSchemaError("prefix_bytes 必须是 bytes")
    return "sha256:bytes:v1:" + hashlib.sha256(prefix_bytes).hexdigest()


def stable_prefix_bytes(frames: Sequence[ProviderProfileItemFrame]) -> bytes:
    """按顺序拼接 frames 的 JCS 编码,得到稳定前缀字节串。"""
    for frame in frames:
        if not isinstance(frame, ProviderProfileItemFrame):
            raise ItemSchemaError("stable prefix 只能由 ProviderProfileItemFrame 组成")
    return b"".join(frame.frame_bytes() for frame in frames)


def stable_prefix_digest(prefix_bytes: bytes) -> StablePrefixDigest:
    return StablePrefixDigest(
        prefix_byte_length=len(prefix_bytes),
        prefix_hash=stable_prefix_hash(prefix_bytes),
    )


def verify_stable_prefix(
    parent: ParentAssemblyRef,
    frames: Sequence[ProviderProfileItemFrame],
) -> int:
    """校验 frames 完整覆盖并逐字节继承父前缀,返回继承 frame 数。

    父前缀必须落在 frame 边界上:不覆盖、越界拆 frame 或 hash 不一致都
    直接返回 stable-prefix violation,不以重新组装静默继续。
    """
    if not isinstance(parent, ParentAssemblyRef):
        raise ItemSchemaError("parent 必须是 ParentAssemblyRef")
    offset = 0
    inherited_count = 0
    for frame in frames:
        if offset >= parent.prefix_byte_length:
            break
        if not isinstance(frame, ProviderProfileItemFrame):
            raise ItemSchemaError("stable prefix 只能由 ProviderProfileItemFrame 组成")
        offset += len(frame.frame_bytes())
        inherited_count += 1
        if offset > parent.prefix_byte_length:
            raise StablePrefixViolationError(
                f"assembly {parent.assembly_id!r} 的父前缀长度 "
                f"{parent.prefix_byte_length} 落在 frame 边界内,出现越界 frame"
            )
    if offset != parent.prefix_byte_length:
        raise StablePrefixViolationError(
            f"assembly {parent.assembly_id!r} 的 frames 只覆盖 {offset} 字节,"
            f"不足以继承父前缀长度 {parent.prefix_byte_length}"
        )
    inherited_bytes = stable_prefix_bytes(frames[:inherited_count])
    if stable_prefix_hash(inherited_bytes) != parent.prefix_hash:
        raise StablePrefixViolationError(
            f"assembly {parent.assembly_id!r} 的父前缀 hash 不一致,"
            f"期望 {parent.prefix_hash}"
        )
    return inherited_count


def toolset_compatibility_key(tool_ref: ToolSetRef, *, policy_hash: str) -> str:
    """精确绑定 ToolSetRef manifest 与工具 policy hash 的兼容 key。

    ExtensionToolCatalog 的内部目录变化不进入该 key;只有 Provider 可见
    ToolSet manifest 与影响 root/tool visibility 的 policy hash 参与。
    """
    if not isinstance(tool_ref, ToolSetRef):
        raise ItemSchemaError("tool_ref 必须是 ToolSetRef")
    validate_hash_token(policy_hash, "policy_hash")
    manifest_token = tool_ref.content_hash
    return sha256_jcs(
        {
            "kind": "toolset_compatibility_key",
            "tool_set_hash": manifest_token,
            "tool_set_schema": tool_ref.tool_set_schema,
            "tool_set_schema_version": tool_ref.tool_set_schema_version,
            "tool_policy_version": tool_ref.tool_policy_version,
            "policy_hash": policy_hash,
        }
    )


SourceFrames = list[tuple[ProviderProfileItemFrame, AppendedItemRef]]


def restore_source_text(frames: SourceFrames) -> str:
    """从最后一个完整封存块向前重放同一来源的更新。"""
    patches: list[str] = []
    expected_revision = frames[-1][1].source_revision
    for frame, ref in reversed(frames):
        if (frame.role != "user" or frame.payload_kind != "text"
                or not isinstance(frame.content, str) or ref.source_revision != expected_revision):
            raise ItemSchemaError("context-source-seal-conflict: 来源帧身份或基准版本不一致")
        if frame.source_protocol is None:
            content = frame.content
            break
        blocks = parse_source_blocks(frame.content, expected_version=frame.source_protocol)
        matches = [block for block in blocks if block.source_identity == ref.source_identity]
        if len(matches) != 1 or matches[0].revision != ref.source_revision or not isinstance(matches[0].body, str):
            raise ItemSchemaError("context-source-seal-conflict: 来源块正文或版本不一致")
        block = matches[0]
        if block.representation == "full":
            content = block.body
            break
        patches.append(block.body)
        expected_revision = block.base_revision
    else:
        raise ItemSchemaError("context-source-seal-conflict: 来源增量缺少完整基准")
    for patch in reversed(patches):
        try:
            content = apply_source_unified_diff(content, patch, legacy=True)
        except ValueError as exc:
            raise ItemSchemaError(f"context-source-seal-conflict: {exc}") from exc
    return content


def _check_source_conflicts(
    inherited: tuple[ProviderProfileItemFrame, ...], additions: tuple[ProviderProfileItemFrame, ...],
) -> None:
    """已验证前缀不重播；A→B→A 只允许显式替换当前 B 且恢复同一份 A。"""
    changed = {ref.source_identity for frame in additions if frame.source_protocol != 4 for ref in frame.item_refs
               if ref.source_tracking_at_seal == "tracked"}
    if not changed:
        return
    inherited_end = inherited[-1].ordinal if inherited else 0
    history: dict[str, SourceFrames] = {}
    seen: dict[tuple[str, str], int] = {}
    for frame in (*inherited, *additions):
        if frame.source_protocol == 4:
            continue
        for ref in frame.item_refs:
            identity, revision = ref.source_identity, ref.source_revision
            if identity not in changed or identity is None or revision is None:
                continue
            frames = history.setdefault(identity, [])
            key = (identity, revision)
            prior = seen.get(key)
            previous = frames[-1][1].source_revision if frames else None
            frames.append((frame, ref))
            if ref.source_tracking_at_seal != "tracked":
                continue
            if prior is None:
                seen[key] = len(frames)
                continue
            if frame.ordinal <= inherited_end:
                continue
            if (
                frame.source_protocol is not None and previous is not None and previous != revision
                and any(block.source_identity == identity and block.revision == revision
                        and block.base_revision == previous and block.operation in {"update", "replace"}
                        for block in parse_source_blocks(frame.content, expected_version=frame.source_protocol))
                and restore_source_text(frames[:prior]) == restore_source_text(frames)
            ):
                continue
            raise SourceIdentityConflictError(
                f"source identity {identity!r} revision {revision!r} 在同一 prefix epoch 重复或正文冲突"
            )


def initial_epoch_state(
    *,
    provider_profile: str,
    tool_compatibility_key: str,
    turn_id: str | None = None,
    transition: PendingPrefixEpochTransition | None = None,
) -> PrefixEpochState:
    """首个 assembly 才 applied；此前真实 view rebuild 保留其 pending 原因。"""
    if transition is not None and transition.consumed:
        raise EpochContractError("首个 assembly 不能重复消费已应用 transition")
    return PrefixEpochState(
        epoch=PrefixEpoch(
            ordinal=1, reason=EpochReason.INITIAL if transition is None else transition.reason,
            turn_id=turn_id,
        ),
        provider_profile=provider_profile,
        tool_compatibility_key=tool_compatibility_key,
        epoch_applied=False,
    )


def open_rebuild_epoch(
    state: PrefixEpochState,
    *,
    reason: EpochReason,
    provider_profile: str,
    tool_compatibility_key: str,
    transition: PendingPrefixEpochTransition | None = None,
    turn_id: str | None = None,
) -> PrefixEpochState:
    """在合法重建边界开启新 epoch,返回尚未 applied 的 pending 状态。

    desired provider profile 与 toolset compatibility key 在此处原子
    applied;compaction/rewind/runtime_notice_consumed 必须携带匹配且未消费的 pending transition,
    toolset_changed/provider_changed 必须是真实变化且不接受 pending transition。
    """
    if not isinstance(state, PrefixEpochState):
        raise EpochContractError("open_rebuild_epoch 需要当前 PrefixEpochState")
    _validate_epoch_reason(reason, "epoch_reason")
    if reason not in REBUILD_EPOCH_REASONS:
        raise EpochContractError(
            f"epoch_reason={reason.value!r} 不是合法重建边界;"
            "只有登记的来源、ToolSet、notice 与真实 Provider 重投影 边界能开新 epoch"
        )
    if reason in PENDING_TRANSITION_REASONS:
        if not isinstance(transition, PendingPrefixEpochTransition):
            raise EpochContractError(
                f"epoch_reason={reason.value} 必须携带未消费的 "
                "PendingPrefixEpochTransition"
            )
        if transition.reason != reason:
            raise EpochContractError(
                f"pending transition reason {transition.reason.value!r} 与 "
                f"epoch reason {reason.value!r} 不一致"
            )
        if transition.consumed:
            raise EpochContractError(
                f"pending transition {transition.transition_id!r} 已消费,不能重复应用"
            )
    elif transition is not None:
        raise EpochContractError(
            "ToolSet/Provider 重投影 是 safe boundary 直接生效,不接受 pending transition"
        )
    if reason == EpochReason.TOOLSET_CHANGED and (
        tool_compatibility_key == state.tool_compatibility_key
    ):
        raise EpochContractError("no-op ToolSet 变化不得伪造 hard rebase")
    if reason == EpochReason.PROVIDER_CHANGED and (
        provider_profile == state.provider_profile
        or tool_compatibility_key != state.tool_compatibility_key
    ):
        raise EpochContractError("Provider 重投影 必须更换 profile 且保持原 ToolSet")
    return PrefixEpochState(
        epoch=PrefixEpoch(ordinal=state.epoch.ordinal + 1, reason=reason, turn_id=turn_id),
        provider_profile=provider_profile,
        tool_compatibility_key=tool_compatibility_key,
        epoch_applied=False,
    )


def append_items(
    state: PrefixEpochState,
    frames: Sequence[ProviderProfileItemFrame],
    *,
    desired_provider_profile: str,
    desired_tool_compatibility_key: str,
) -> PrefixEpochState:
    """在同一 epoch 内追加 frames;desired 与 applied 不一致时显式失败。

    desired profile 变化返回 provider-profile-change-requires-rebuild,只能随
    compaction、rewind 或有效 ToolSet hard rebase 原子应用;desired ToolSet/policy
    变化返回 toolset-hard-rebase-required,必须开启 toolset_changed epoch。两者
    都只能使用既有合法 reason,不能新增 epoch reason。
    """
    if not isinstance(state, PrefixEpochState):
        raise EpochContractError("append_items 需要当前 PrefixEpochState")
    _non_empty_string(desired_provider_profile, "desired_provider_profile")
    validate_hash_token(desired_tool_compatibility_key, "desired_tool_compatibility_key")
    if desired_provider_profile != state.provider_profile:
        raise ProviderProfileChangeRequiresRebuildError(
            f"desired provider profile {desired_provider_profile!r} 与 applied "
            f"{state.provider_profile!r} 不一致;已有 assembly 后只能返回 "
            "provider-profile-change-requires-rebuild,在实际 compaction/rewind/"
            "有效 ToolSet hard rebase 的新 epoch 原子 applied"
        )
    if desired_tool_compatibility_key != state.tool_compatibility_key:
        raise ToolSetRebaseRequiredError(
            "desired ToolSetRef/policy hash 与当前 applied binding 不一致,"
            "必须先执行 ToolSet hard rebase,不得在旧 epoch 继续 seal"
        )
    max_ordinal = max((frame.ordinal for frame in state.frames), default=0)
    new_frames = tuple(frames)
    for frame in new_frames:
        if not isinstance(frame, ProviderProfileItemFrame):
            raise ItemSchemaError("只能追加 ProviderProfileItemFrame")
        if frame.provider_profile != state.provider_profile:
            raise EpochContractError(
                f"frame ordinal={frame.ordinal} 的 provider_profile "
                f"{frame.provider_profile!r} 与当前 epoch 绑定的 "
                f"{state.provider_profile!r} 不一致"
            )
        if frame.ordinal <= max_ordinal:
            raise EpochContractError(
                f"frame ordinal 必须严格递增: {frame.ordinal} <= {max_ordinal}"
            )
        max_ordinal = frame.ordinal
    combined = state.frames + new_frames
    _check_source_conflicts(state.frames, new_frames)
    return replace(
        state,
        frames=combined,
        appended_refs=state.appended_refs + tuple(ref for frame in new_frames for ref in frame.item_refs),
    )


def seal_assembly(
    state: PrefixEpochState,
    *,
    assembly_id: str,
    transition: PendingPrefixEpochTransition | None = None,
) -> SealedPrefixAssembly:
    """校验父前缀并发布父引用;首个 seal 才应用 epoch 并消费 transition。

    任何校验失败都不消费 pending transition、不应用 epoch,调用方保留
    已提交 view/transition 原样重试,不产生半成品 dispatch。
    """
    _non_empty_string(assembly_id, "assembly_id")
    if not isinstance(state, PrefixEpochState):
        raise EpochContractError("seal_assembly 需要当前 PrefixEpochState")
    if state.epoch_applied:
        if transition is not None:
            raise EpochContractError(
                "已 applied epoch 的后续 assembly 不再消费 pending transition"
            )
    else:
        if state.epoch.reason in PENDING_TRANSITION_REASONS:
            if not isinstance(transition, PendingPrefixEpochTransition):
                raise EpochContractError(
                    f"epoch_reason={state.epoch.reason.value} 的首个 seal 必须携带"
                    "匹配的 PendingPrefixEpochTransition"
                )
            if transition.reason != state.epoch.reason:
                raise EpochContractError(
                    f"pending transition reason {transition.reason.value!r} 与 "
                    f"epoch reason {state.epoch.reason.value!r} 不一致"
                )
            if transition.consumed:
                raise EpochContractError(
                    f"pending transition {transition.transition_id!r} 已消费,"
                    "不能重复应用"
                )
        elif transition is not None:
            raise EpochContractError(
                "initial/ToolSet/Provider 重投影 epoch 的 seal 不接受 pending transition"
            )
    if state.parent is not None:
        verify_stable_prefix(state.parent, state.frames)
    digest = stable_prefix_digest(stable_prefix_bytes(state.frames))
    consumed_transition = (
        transition.consume() if not state.epoch_applied and transition is not None else None
    )
    sealed_state = replace(
        state,
        epoch_applied=True,
        parent=ParentAssemblyRef(
            assembly_id=assembly_id,
            epoch_ordinal=state.epoch.ordinal,
            prefix_byte_length=digest.prefix_byte_length,
            prefix_hash=digest.prefix_hash,
        ),
        appended_refs=(),
    )
    return SealedPrefixAssembly(
        assembly_id=assembly_id,
        state=sealed_state,
        parent=state.parent,
        appended_refs=state.appended_refs,
        prefix_byte_length=digest.prefix_byte_length,
        prefix_hash=digest.prefix_hash,
        consumed_transition=consumed_transition,
    )
