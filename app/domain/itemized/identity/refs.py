"""ContextRef 与 ToolSetRef 的领域定义。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, replace

from app.domain.itemized.enums import (
    BaseDeltaRole,
    DetailAvailability,
    DetailProtection,
    PayloadKind,
)
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import (
    _FrozenObject,
    canonical_json_bytes_and_hash,
    copy_json_value,
    payload_content_length,
    sha256_jcs,
    validate_hash_token,
)
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.schema import (
    AVAILABILITIES,
    BASE_DELTA_ROLES,
    ITEM_STATUSES,
    PAYLOAD_KINDS,
    PROTECTIONS,
    SEMANTIC_KINDS,
    VISIBILITIES,
    validate_item_compatibility,
)
from app.domain.itemized.validation import _non_empty_string

CONTEXT_MANIFEST_VERSION = 3


def ref_identity(ref: object) -> tuple[str, str, str]:
    # context ref 的唯一 identity 是 thread-qualified 的
    # (ref_type, ref_id, thread_id)；session 层不再足以区分两个 sibling
    # thread 中同名 item/source。
    ref_type = getattr(ref, "ref_type", None)
    ref_id = getattr(ref, "ref_id", None)
    thread_id = getattr(ref, "thread_id", None)
    if not isinstance(ref_type, str) or not ref_type:
        raise ItemSchemaError("context ref 缺少非空 ref_type")
    if not isinstance(ref_id, str) or not ref_id:
        raise ItemSchemaError("context ref 缺少非空 ref_id")
    if not isinstance(thread_id, str) or not thread_id:
        raise ItemSchemaError("context ref 缺少非空 thread_id")
    return ref_type, ref_id, thread_id


def require_manifest_token(ref: object) -> str:
    """内部 ref 只绑定精确正文 content_hash。"""
    return validate_hash_token(getattr(ref, "content_hash", None), "context ref content_hash")


def source_fields(ref_type: str, revision: str | None, digest: str | None) -> dict[str, object]:
    """普通 Item 只绑定不可变身份。其他来源的显式 null 保留原有 omission 语义。"""
    result = {}
    if ref_type != "canonical_item" or revision is not None:
        result["source_revision"] = revision
    if ref_type != "canonical_item" or digest is not None:
        result["content_hash"] = digest
    return result


def unique_ref_identities(refs: object) -> tuple[object, ...]:
    result = tuple(refs)
    identities = [ref_identity(ref) for ref in result]
    if len(identities) != len(set(identities)):
        raise ItemSchemaError(
            "context ref registry 存在重复 ref_type/ref_id/thread_id"
        )
    return result


def selection_ref_identity(ref: object) -> tuple[str, ...]:
    """selection/registry 中一个 ref 的唯一 identity 键。

    ContextRef 必须使用 thread-qualified (ref_type, ref_id, thread_id)，
    与注册表校验 unique_ref_identities 保持同一口径，禁止在去重、查找、
    排序或哈希范围选择时退回只看 (ref_type, ref_id)；否则同一 Session 下
    两个 sibling thread 的同名 ref 会被误判为重复或互相覆盖。

    ToolSetRef 的 session/thread/plan/assembly 归属由所属 plan 和 snapshot
    完整校验；这里在已校验的 plan/assembly 范围内使用唯一 tagged ref_id，
    只选择 identity，不读取 omitted 工具正文或 policy。
    """
    if getattr(ref, "ref_type", None) == "tool_set":
        return (
            "tool_set",
            _non_empty_string(getattr(ref, "ref_id", None), "ToolSetRef.ref_id"),
        )
    return ref_identity(ref)


def _tool_identity(value: Mapping[str, object]) -> str:
    """返回工具 manifest 的显式稳定 identity。"""
    for field_name in ("tool_id", "id"):
        candidate = value.get(field_name)
        if isinstance(candidate, str) and candidate:
            return candidate
    function = value.get("function")
    if isinstance(function, Mapping):
        candidate = function.get("name")
        if isinstance(candidate, str) and candidate:
            return candidate
    candidate = value.get("name")
    if isinstance(candidate, str) and candidate:
        return candidate
    return ""


@dataclass(frozen=True, slots=True, init=False)
class ContextRef:
    """Context selection 的非工具 tagged-union 成员。

    ``ref_type`` 是唯一的判别字段；request-only 身份只能由
    ``ref_type=request_only`` 表达，不能再通过第二个 bool 或旧别名表达。
    """

    ref_type: str
    ref_id: str
    session_id: str
    thread_id: str
    plan_id: str | None
    semantic_kind: str | None
    payload_kind: str | None
    status: str | None
    item_sequence: int | None
    source_revision: str | None
    content_length: int | None
    content_hash: str | None
    source_ref: str | DetailRef | None
    base_delta_role: str
    source_overlay_epoch: int | None
    overlay_from_revision: str | None
    overlay_to_revision: str | None
    overlay_diff_hash: str | None
    visibility: str
    protection: str
    availability: str

    def __init__(
        self,
        ref_type: str,
        ref_id: str = "",
        semantic_kind: str | None = None,
        payload_kind: str | None = None,
        status: str | None = None,
        content_hash: str | None = None,
        source_revision: str | None = None,
        *,
        session_id: str,
        thread_id: str,
        plan_id: str | None = None,
        item_sequence: int | None = None,
        content_length: int | None = None,
        source_ref: str | DetailRef | None = None,
        base_delta_role: str = "none",
        source_overlay_epoch: int | None = None,
        overlay_from_revision: str | None = None,
        overlay_to_revision: str | None = None,
        overlay_diff_hash: str | None = None,
        visibility: str = "internal",
        protection: str = "public",
        availability: str = "available",
    ) -> None:
        object.__setattr__(self, "ref_type", ref_type)
        object.__setattr__(self, "ref_id", ref_id)
        object.__setattr__(self, "session_id", session_id)
        object.__setattr__(self, "thread_id", thread_id)
        object.__setattr__(self, "plan_id", plan_id)
        object.__setattr__(self, "semantic_kind", semantic_kind)
        object.__setattr__(self, "payload_kind", payload_kind)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "item_sequence", item_sequence)
        object.__setattr__(self, "source_revision", source_revision)
        object.__setattr__(self, "content_length", content_length)
        object.__setattr__(self, "content_hash", content_hash)
        object.__setattr__(self, "source_ref", source_ref)
        object.__setattr__(self, "base_delta_role", base_delta_role)
        object.__setattr__(self, "source_overlay_epoch", source_overlay_epoch)
        object.__setattr__(self, "overlay_from_revision", overlay_from_revision)
        object.__setattr__(self, "overlay_to_revision", overlay_to_revision)
        object.__setattr__(self, "overlay_diff_hash", overlay_diff_hash)
        object.__setattr__(self, "visibility", visibility)
        object.__setattr__(self, "protection", protection)
        object.__setattr__(self, "availability", availability)
        self.__post_init__()

    def __post_init__(self) -> None:
        _non_empty_string(self.ref_type, "ContextRef.ref_type")
        _non_empty_string(self.ref_id, "ContextRef.ref_id")
        _non_empty_string(self.session_id, "ContextRef.session_id")
        # thread_id 是 (session_id, thread_id) 定位的一半：同一 session 下的
        # main/child thread 各自拥有独立的 canonical context，跨 thread 的
        # 同名 ref 不是同一 identity。
        _non_empty_string(self.thread_id, "ContextRef.thread_id")
        if self.ref_type not in {"canonical_item", "request_only"}:
            raise ItemSchemaError(f"未知 ContextRef.ref_type: {self.ref_type}")
        if self.ref_type == "request_only":
            _non_empty_string(self.plan_id, "ContextRef.plan_id")
        elif self.plan_id is not None:
            raise ItemSchemaError("canonical ContextRef 不得携带 plan_id")
        if not isinstance(self.base_delta_role, str) or self.base_delta_role not in BASE_DELTA_ROLES:
            raise ItemSchemaError(
                f"未知 ContextRef.base_delta_role: {self.base_delta_role}"
            )
        if self.source_overlay_epoch is not None and (
            not isinstance(self.source_overlay_epoch, int)
            or isinstance(self.source_overlay_epoch, bool)
            or self.source_overlay_epoch < 0
        ):
            raise ItemSchemaError("ContextRef.source_overlay_epoch 必须是非负整数")
        if not isinstance(self.visibility, str) or self.visibility not in VISIBILITIES:
            raise ItemSchemaError(f"未知 ContextRef.visibility: {self.visibility}")
        if not isinstance(self.protection, str) or self.protection not in PROTECTIONS:
            raise ItemSchemaError(f"未知 ContextRef.protection: {self.protection}")
        if not isinstance(self.availability, str) or self.availability not in AVAILABILITIES:
            raise ItemSchemaError(f"未知 ContextRef.availability: {self.availability}")
        if self.content_length is not None and (
            not isinstance(self.content_length, int)
            or isinstance(self.content_length, bool)
            or self.content_length < 0
        ):
            raise ItemSchemaError("ContextRef.content_length 必须是非负整数")
        if self.semantic_kind is not None:
            _non_empty_string(self.semantic_kind, "ContextRef.semantic_kind")
            if self.semantic_kind not in SEMANTIC_KINDS:
                raise ItemSchemaError(
                    f"未知 ContextRef.semantic_kind: {self.semantic_kind}"
                )
        if self.payload_kind is not None:
            _non_empty_string(self.payload_kind, "ContextRef.payload_kind")
            if self.payload_kind not in PAYLOAD_KINDS:
                raise ItemSchemaError(
                    f"未知 ContextRef.payload_kind: {self.payload_kind}"
                )
        if self.status is not None:
            _non_empty_string(self.status, "ContextRef.status")
            if self.status not in ITEM_STATUSES:
                raise ItemSchemaError(f"未知 ContextRef.status: {self.status}")
        if self.content_hash is not None or (self.ref_type == "request_only" and self.availability == "available"):
            require_manifest_token(self)
        if self.ref_type == "canonical_item":
            if self.content_hash is not None and self.semantic_kind != "runtime_notice":
                raise ItemSchemaError("普通 canonical ContextRef 不得携带 content_hash")
            if self.availability == "available":
                for name in ("semantic_kind", "payload_kind", "status"):
                    _non_empty_string(getattr(self, name), f"ContextRef.{name}")
                if self.content_length is None:
                    raise ItemSchemaError("canonical ContextRef 必须带 content_length")
                if self.item_sequence is None:
                    raise ItemSchemaError("canonical ContextRef 必须带 item_sequence")
            if self.source_revision is not None:
                _non_empty_string(self.source_revision, "ContextRef.source_revision")
            if all(value is not None for value in (self.semantic_kind, self.payload_kind, self.status)):
                validate_item_compatibility(self.semantic_kind, self.payload_kind, self.status)
            if self.item_sequence is not None and (
                not isinstance(self.item_sequence, int)
                or isinstance(self.item_sequence, bool)
                or self.item_sequence <= 0
            ):
                raise ItemSchemaError("canonical ContextRef.item_sequence 必须是正整数")
            if self.source_ref is not None:
                raise ItemSchemaError("canonical ContextRef 不得携带 detail/source ref")
            if (
                self.base_delta_role != BaseDeltaRole.NONE
                or self.source_overlay_epoch is not None
            ):
                raise ItemSchemaError(
                    "canonical ContextRef 不得携带 source overlay binding"
                )
            if any(
                value is not None
                for value in (
                    self.overlay_from_revision,
                    self.overlay_to_revision,
                    self.overlay_diff_hash,
                )
            ):
                raise ItemSchemaError(
                    "canonical ContextRef 不得携带 overlay diff binding"
                )
        else:
            if self.source_ref is not None:
                if isinstance(self.source_ref, DetailRef):
                    self.source_ref.require_owner(self.session_id, self.thread_id)
                else:
                    _non_empty_string(self.source_ref, "ContextRef.source_ref")
            if self.availability == "available":
                _non_empty_string(self.source_revision, "ContextRef.source_revision")
                if self.content_length is None:
                    raise ItemSchemaError(
                        "available request_only ContextRef 必须带 content_length"
                    )
            elif self.source_revision is not None:
                _non_empty_string(self.source_revision, "ContextRef.source_revision")
            if self.availability == "available" and self.source_ref is None:
                raise ItemSchemaError(
                    "request_only ContextRef 必须带 source_ref"
                )
            if self.semantic_kind is not None:
                _non_empty_string(self.semantic_kind, "ContextRef.semantic_kind")
            if self.payload_kind is not None:
                _non_empty_string(self.payload_kind, "ContextRef.payload_kind")
            if (
                self.base_delta_role
                in {
                    BaseDeltaRole.BASE,
                    BaseDeltaRole.DELTA,
                }
                and self.source_overlay_epoch is None
                and self.availability == "available"
            ):
                raise ItemSchemaError("overlay ContextRef 必须带 source_overlay_epoch")
            for name in (
                "overlay_from_revision",
                "overlay_to_revision",
                "overlay_diff_hash",
            ):
                value = getattr(self, name)
                if value is not None:
                    _non_empty_string(value, f"ContextRef.{name}")
            if self.availability == "available" and self.base_delta_role == BaseDeltaRole.DELTA and not all(
                value is not None
                for value in (
                    self.overlay_from_revision,
                    self.overlay_to_revision,
                    self.overlay_diff_hash,
                )
            ):
                raise ItemSchemaError(
                    "delta ContextRef 必须带 from/to revision 与 diff_hash"
                )

    @classmethod
    def canonical_item(
        cls,
        item: CanonicalItemRecord,
        *,
        session_id: str,
        thread_id: str,
    ) -> ContextRef:
        if not isinstance(item, CanonicalItemRecord):
            raise TypeError("canonical ContextRef 只接受 CanonicalItemRecord")
        visibility_value = item.source_manifest.visibility if item.source_manifest is not None else "internal"
        protection_value = item.source_manifest.protection if item.source_manifest is not None else "public"
        return cls(
            ref_type="canonical_item",
            ref_id=item.item_id,
            session_id=session_id,
            thread_id=thread_id,
            semantic_kind=item.semantic_kind,
            payload_kind=item.payload_kind,
            status=item.status,
            item_sequence=item.item_sequence,
            source_revision=item.source_revision,
            content_length=item.payload_length,
            content_hash=item.content_hash,
            visibility=_non_empty_string(
                visibility_value,
                "CanonicalItemRecord.source_manifest.visibility",
            ),
            protection=_non_empty_string(
                protection_value,
                "CanonicalItemRecord.source_manifest.protection",
            ),
        )

    @classmethod
    def request_only_ref(
        cls,
        ref_id: str,
        *,
        session_id: str,
        thread_id: str,
        plan_id: str,
        source_revision: str,
        semantic_kind: str | None = None,
        payload_kind: str | None = None,
        content: object | None = None,
        content_length: int | None = None,
        content_hash_value: str | None = None,
        source_ref: str | DetailRef | None = None,
        base_delta_role: str = "none",
        source_overlay_epoch: int | None = None,
        overlay_from_revision: str | None = None,
        overlay_to_revision: str | None = None,
        overlay_diff_hash: str | None = None,
        protection: str = "public",
        visibility: str = "internal",
        availability: str = "available",
    ) -> ContextRef:
        _non_empty_string(ref_id, "ContextRef.ref_id")
        _non_empty_string(source_revision, "ContextRef.source_revision")
        if payload_kind is not None:
            _non_empty_string(payload_kind, "ContextRef.payload_kind")
            if payload_kind not in PAYLOAD_KINDS:
                raise ItemSchemaError(f"未知 ContextRef.payload_kind: {payload_kind}")
        effective_payload_kind = (
            PayloadKind.STRUCTURED_CONTENT if payload_kind is None else payload_kind
        )
        if content is None:
            actual_length = None
        elif effective_payload_kind == PayloadKind.TEXT:
            actual_length = payload_content_length(effective_payload_kind, content)
        else:
            encoded, actual_hash = canonical_json_bytes_and_hash(content)
            actual_length = len(encoded)
        if content is not None:
            if content_length is not None and content_length != actual_length:
                raise ItemSchemaError(
                    f"request-only ref content_length 与正文不一致: {ref_id}"
                )
            if effective_payload_kind == PayloadKind.TEXT:
                actual_hash = sha256_jcs(content)
            if content_hash_value is not None and content_hash_value != actual_hash:
                raise ItemSchemaError(
                    f"request-only ref content_hash 与正文不一致: {ref_id}"
                )
            body_length = actual_length
            body_hash = actual_hash
        else:
            body_length = content_length
            body_hash = content_hash_value
        return cls(
            ref_type="request_only",
            ref_id=ref_id,
            session_id=session_id,
            thread_id=thread_id,
            plan_id=plan_id,
            source_revision=source_revision,
            semantic_kind=semantic_kind,
            payload_kind=payload_kind,
            content_length=body_length,
            content_hash=body_hash,
            source_ref=source_ref if source_ref is not None else ref_id,
            base_delta_role=base_delta_role,
            source_overlay_epoch=source_overlay_epoch,
            overlay_from_revision=overlay_from_revision,
            overlay_to_revision=overlay_to_revision,
            overlay_diff_hash=overlay_diff_hash,
            protection=protection,
            visibility=visibility,
            availability=availability,
        )

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "ref_type": self.ref_type,
            "ref_id": self.ref_id,
            "session_id": self.session_id,
            "thread_id": self.thread_id,
            "plan_id": self.plan_id,
            "semantic_kind": self.semantic_kind,
            "payload_kind": self.payload_kind,
            "status": self.status,
            "item_sequence": self.item_sequence,
            **source_fields(self.ref_type, self.source_revision, self.content_hash),
            "content_length": self.content_length,
            "source_ref": (
                self.source_ref.to_dict() if isinstance(self.source_ref, DetailRef)
                else self.source_ref
            ),
            "base_delta_role": self.base_delta_role,
            "source_overlay_epoch": self.source_overlay_epoch,
            "overlay_from_revision": self.overlay_from_revision,
            "overlay_to_revision": self.overlay_to_revision,
            "overlay_diff_hash": self.overlay_diff_hash,
            "visibility": self.visibility,
            "protection": self.protection,
            "availability": self.availability,
        }
        return result


@dataclass(frozen=True, slots=True)
class ToolSetIdentityRef:
    """ToolSet 的来源与 manifest 身份；omitted selection 不持有工具正文。"""

    ref_id: str
    session_id: str
    thread_id: str
    plan_id: str
    source_revision: str
    tool_set_schema: str
    tool_set_schema_version: str
    tool_policy_version: str
    content_length: int
    content_hash: str | None = None
    protection: str = DetailProtection.PUBLIC
    availability: str = DetailAvailability.AVAILABLE
    assembly_id: str | None = None
    ref_type: str = "tool_set"

    def __post_init__(self) -> None:
        for name in (
            "ref_id",
            "session_id",
            "thread_id",
            "plan_id",
            "source_revision",
            "tool_set_schema",
            "tool_set_schema_version",
            "tool_policy_version",
        ):
            _non_empty_string(getattr(self, name), f"ToolSetRef.{name}")
        if self.ref_type != "tool_set":
            raise ItemSchemaError("ToolSetRef.ref_type 必须是 tool_set")
        if (
            not isinstance(self.content_length, int)
            or isinstance(self.content_length, bool)
            or self.content_length < 0
        ):
            raise ItemSchemaError("ToolSetRef.content_length 必须是非负整数")
        if self.content_hash is None:
            raise ItemSchemaError('ToolSetRef 必须包含 content_hash ')
        if self.content_hash is not None:
            validate_hash_token(self.content_hash, "ToolSetRef.content_hash")
        if not isinstance(self.protection, str) or self.protection not in PROTECTIONS:
            raise ItemSchemaError(f"未知 ToolSetRef.protection: {self.protection}")
        if not isinstance(self.availability, str) or self.availability not in AVAILABILITIES:
            raise ItemSchemaError(f"未知 ToolSetRef.availability: {self.availability}")
        if self.assembly_id is not None:
            _non_empty_string(self.assembly_id, "ToolSetRef.assembly_id")

    def identity_ref(self) -> ToolSetIdentityRef:
        """只读取共享身份字段；即使 omitted 正文不可读也不触碰 tools/policy。"""
        return ToolSetIdentityRef(**{
            item.name: getattr(self, item.name) for item in fields(ToolSetIdentityRef)
        })

    def to_dict(self) -> dict[str, object]:
        return {
            item.name: getattr(self, item.name) for item in fields(ToolSetIdentityRef)
        }


def isolate_tools(tools: tuple[Mapping[str, object], ...]) -> tuple[Mapping[str, object], ...]:
    """生产者冻结的定义可共享；普通输入仍保留原 list/tuple 形态并脱离调用方。"""
    if type(tools) is tuple and all(type(tool) is _FrozenObject for tool in tools):
        return tools
    return copy_json_value(tools)


def _tool_manifest_preimage(
    tools: tuple[Mapping[str, object], ...], policy: Mapping[str, object],
    policy_version: str, schema: str, schema_version: str,
) -> dict[str, object]:
    return {
        "tool_set_schema": schema,
        "tool_set_schema_version": schema_version,
        "tools": list(tools),
        "tool_policy": policy,
        "tool_policy_version": policy_version,
    }


@dataclass(frozen=True, slots=True)
class _ToolManifest:
    """与 plan/assembly 无关的发布内容和凭证。只从隔离后的输入计算一次。"""

    tools: tuple[Mapping[str, object], ...]
    policy: Mapping[str, object]
    policy_version: str
    schema: str = "openai.tools"
    schema_version: str = "v1"
    content_length: int = field(init=False)
    content_hash: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tools", isolate_tools(self.tools))
        if type(self.policy) is not _FrozenObject:
            object.__setattr__(self, "policy", copy_json_value(self.policy))
        encoded, digest = canonical_json_bytes_and_hash(_tool_manifest_preimage(
            self.tools, self.policy, self.policy_version, self.schema, self.schema_version,
        ))
        object.__setattr__(self, "content_length", len(encoded))
        object.__setattr__(self, "content_hash", digest)


@dataclass(frozen=True, slots=True)
class ToolSetRef(ToolSetIdentityRef):
    """完整 ToolSet manifest；只有该类型可以提供 Provider 工具正文。"""

    tool_policy: Mapping[str, object] = field(default_factory=dict)
    tools: tuple[Mapping[str, object], ...] = ()
    _manifest_verified: bool = field(default=False, init=False, repr=False, compare=False)

    def __getattribute__(self, name: str) -> object:
        value = object.__getattribute__(self, name)
        return copy_json_value(value) if name in {"tool_policy", "tools"} else value

    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return NotImplemented
        # 同次绑定常复用整份定义。独立输入仍比较实际正文，不信任自报的摘要。
        return self is other or (
            ToolSetIdentityRef.__eq__(self, other)
            and object.__getattribute__(self, "tools") == object.__getattribute__(other, "tools")
            and object.__getattribute__(self, "tool_policy") == object.__getattribute__(other, "tool_policy")
        )

    @classmethod
    def _bind_manifest(
        cls, manifest: _ToolManifest, *, snapshot_id: str, session_id: str, thread_id: str,
        plan_id: str, source_revision: str, assembly_id: str | None = None,
    ) -> ToolSetRef:
        ref = cls(
            ref_id=snapshot_id, session_id=session_id, thread_id=thread_id,
            plan_id=plan_id, source_revision=source_revision, assembly_id=assembly_id,
            tool_set_schema=manifest.schema, tool_set_schema_version=manifest.schema_version,
            tool_policy_version=manifest.policy_version, tool_policy=manifest.policy, tools=manifest.tools,
            content_length=manifest.content_length, content_hash=manifest.content_hash,
        )
        object.__setattr__(ref, "_manifest_verified", True)
        return ref

    @classmethod
    def from_tool_snapshot(
        cls,
        *,
        snapshot_id: str,
        session_id: str,
        thread_id: str,
        plan_id: str,
        tools: Sequence[Mapping[str, object]],
        source_revision: str,
        tool_policy: Mapping[str, object] | None = None,
        tool_set_schema: str = "openai.tools",
        tool_set_schema_version: str = "v1",
        tool_policy_version: str = "v1",
        assembly_id: str | None = None,
    ) -> ToolSetRef:
        """从 provider-neutral tool snapshot 建立带 manifest 的 ToolSetRef。"""
        for value, field_name in (
            (snapshot_id, "ToolSetRef.snapshot_id"),
            (session_id, "ToolSetRef.session_id"),
            (thread_id, "ToolSetRef.thread_id"),
            (plan_id, "ToolSetRef.plan_id"),
            (source_revision, "ToolSetRef.source_revision"),
            (tool_set_schema, "ToolSetRef.tool_set_schema"),
            (tool_set_schema_version, "ToolSetRef.tool_set_schema_version"),
            (tool_policy_version, "ToolSetRef.tool_policy_version"),
        ):
            _non_empty_string(value, field_name)
        if isinstance(tools, (str, bytes)):
            raise TypeError("ToolSetRef.tools 必须是 mapping 序列")
        if tool_policy is not None and not isinstance(tool_policy, Mapping):
            raise TypeError("ToolSetRef.tool_policy 必须是 object")

        normalized_tools: list[dict[str, object]] = []
        for tool in tools:
            if not isinstance(tool, Mapping):
                raise TypeError("ToolSetRef.tools 元素必须是 object")
            normalized = dict(tool)
            tool_id = _tool_identity(normalized)
            _non_empty_string(tool_id, "ToolSetRef.tools[].tool_id")
            normalized_tools.append(normalized)
        ordered_tools = tuple(sorted(normalized_tools, key=_tool_identity))
        policy = dict(tool_policy) if tool_policy is not None else {}
        # 新 manifest 在唯一构造边界冻结真实工具顺序；正文仍按 identity
        # 规范排序，读取已存快照时不能凭当前 tools 补造此请求事实。
        policy.setdefault("wire_tool_order", [_tool_identity(tool) for tool in normalized_tools])
        return cls._bind_manifest(
            _ToolManifest(ordered_tools, policy, tool_policy_version, tool_set_schema, tool_set_schema_version),
            snapshot_id=snapshot_id, session_id=session_id, thread_id=thread_id,
            plan_id=plan_id, source_revision=source_revision, assembly_id=assembly_id,
        )

    def __post_init__(self) -> None:
        # 构造内只检查本次冻结的值；公开 getter 的隔离副本留给外部读取。
        policy = object.__getattribute__(self, "tool_policy")
        tools = object.__getattribute__(self, "tools")
        if type(policy) is not _FrozenObject:
            policy = copy_json_value(policy)
            object.__setattr__(self, "tool_policy", policy)
        ToolSetIdentityRef.__post_init__(self)
        if not isinstance(policy, Mapping):
            raise ItemSchemaError("ToolSetRef.tool_policy 必须是 object")
        if not isinstance(tools, tuple):
            raise ItemSchemaError("ToolSetRef.tools 必须是 tuple")
        tools = isolate_tools(tools)
        object.__setattr__(self, "tools", tools)
        tool_ids: list[str] = []
        for tool in tools:
            if not isinstance(tool, Mapping):
                raise ItemSchemaError("ToolSetRef.tools 元素必须是 object")
            tool_ids.append(
                _non_empty_string(_tool_identity(tool), "ToolSetRef.tools[].tool_id")
            )
        if tool_ids != sorted(tool_ids):
            raise ItemSchemaError("ToolSetRef.tools 必须按 tool_id 稳定排序")
        if len(tool_ids) != len(set(tool_ids)):
            raise ItemSchemaError("ToolSetRef.tools 不得包含重复 tool_id")
        wire_order = policy.get("wire_tool_order")
        if (
            not isinstance(wire_order, (list, tuple))
            or not all(isinstance(identity, str) for identity in wire_order)
            or len(wire_order) != len(tool_ids)
            or set(wire_order) != set(tool_ids)
        ):
            raise ItemSchemaError("ToolSetRef.wire_tool_order 必须完整且唯一")

    def snapshot_tools(self) -> tuple[Mapping[str, object], ...]:
        """给计划和封存快照传递只读定义。外部输入仍独立复制。"""
        return isolate_tools(object.__getattribute__(self, "tools"))

    def bind_assembly(self, assembly_id: str) -> ToolSetRef:
        """仅绑定 assembly；它不属于 manifest，沿用当前冻结正文的校验结论。"""
        bound = replace(
            self, assembly_id=assembly_id,
            tool_policy=object.__getattribute__(self, "tool_policy"),
            tools=object.__getattribute__(self, "tools"),
        )
        object.__setattr__(bound, "_manifest_verified", self._manifest_verified)
        return bound

    def _manifest_preimage(self) -> dict[str, object]:
        """内部只读视图；冻结 JSON 直接参与编码，不为校验复制整份 schema。"""
        return _tool_manifest_preimage(
            object.__getattribute__(self, "tools"), object.__getattribute__(self, "tool_policy"),
            self.tool_policy_version, self.tool_set_schema, self.tool_set_schema_version,
        )

    def manifest_preimage(self) -> dict[str, object]:
        """对外返回独立 JSON 容器，调用方编辑不得改写冻结 manifest。"""
        return {name: copy_json_value(value) for name, value in self._manifest_preimage().items()}

    def validate_manifest(self) -> None:
        # 内部 manifest 始终保留完整正文；protection 仅由访问与展示 owner 消费。
        # 正文在构造时隔离，所有普通 getter 返回独立容器。
        # 同一对象只需验正文一次；重新解码和 dataclasses.replace 都会重新验证。
        if self._manifest_verified:
            return
        encoded, digest = canonical_json_bytes_and_hash(self._manifest_preimage())
        if len(encoded) != self.content_length:
            raise ItemSchemaError("ToolSetRef manifest content_length 不匹配")
        if self.content_hash is not None and self.content_hash != digest:
            raise ItemSchemaError("ToolSetRef manifest content_hash 不匹配")
        object.__setattr__(self, "_manifest_verified", True)

    def matches_manifest(self, value: Mapping[str, object]) -> bool:
        """只在引用内部比对已解码的清单，不向调用方暴露冻结容器。"""
        return dict(value) == {**ToolSetIdentityRef.to_dict(self), **self._manifest_preimage()}

    def to_dict(self, *, share_frozen: bool = False) -> dict[str, object]:
        # 普通采用只编码一次。独立构造的可变定义和对外 JSON 继续隔离。
        if (share_frozen and type(object.__getattribute__(self, "tool_policy")) is _FrozenObject
                and all(type(tool) is _FrozenObject for tool in object.__getattribute__(self, "tools"))):
            return {**ToolSetIdentityRef.to_dict(self), **self._manifest_preimage()}
        return {**ToolSetIdentityRef.to_dict(self), **self.manifest_preimage()}


__all__ = [
    "ContextRef",
    "ToolSetIdentityRef",
    "ToolSetRef",
    "ref_identity",
    "require_manifest_token",
    "unique_ref_identities",
]
