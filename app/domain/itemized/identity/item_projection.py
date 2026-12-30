"""canonical item 的投影、来源与关系值对象；不解释自由扩展。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import datetime

from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.schema import PROTECTIONS, VISIBILITIES, validate_extensions
from app.domain.itemized.validation import _non_empty_string


def _object(value: object, allowed: set[str], required: set[str], name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or set(value) - allowed or required - set(value):
        raise ItemSchemaError(f"{name} 字段缺失或含未知字段")
    return value


def _ordinal(value: object, name: str) -> None:
    if type(value) is not int or value < 0:
        raise ItemSchemaError(f"{name} 必须是非负整数")


def _strings(value: object, names: tuple[str, ...], prefix: str) -> None:
    for name in names:
        child = getattr(value, name)
        if child is not None:
            _non_empty_string(child, f"{prefix}.{name}")


@dataclass(frozen=True, slots=True)
class ProjectionGroup:
    # 显式消息组的有序位置与完整成员数；单成员也保留原始正文形态。
    ordinal: int
    size: int
    # 原始 carrier 的物理形态；与 size/ordinal 共同定义投影，不按正文或邻接推断。
    content_form: str

    def __post_init__(self) -> None:
        _ordinal(self.ordinal, "ProjectionGroup.ordinal")
        if type(self.size) is not int or self.size < 1 or self.ordinal >= self.size:
            raise ItemSchemaError("ProjectionGroup size/ordinal 非法")
        if not isinstance(self.content_form, str) or self.content_form not in {"str", "list"}:
            raise ItemSchemaError("ProjectionGroup.content_form 必须是 str|list")

    @classmethod
    def from_dict(cls, value: object) -> ProjectionGroup:
        return cls(**_object(value, {"ordinal", "size", "content_form"}, {"ordinal", "size", "content_form"}, "ProjectionGroup"))

    def to_dict(self) -> dict[str, object]:
        return {"ordinal": self.ordinal, "size": self.size, "content_form": self.content_form}


@dataclass(frozen=True, slots=True)
class ProjectionPartRef:
    # Provider 已声明的 part 身份与原始有序 block 坐标，不得用正文生成。
    id: str
    index: int
    type: str | None = None

    def __post_init__(self) -> None:
        _non_empty_string(self.id, "ProjectionPartRef.id")
        _ordinal(self.index, "ProjectionPartRef.index")
        if self.type is not None:
            _non_empty_string(self.type, "ProjectionPartRef.type")

    @classmethod
    def from_dict(cls, value: object) -> ProjectionPartRef:
        return cls(**_object(value, {"id", "index", "type"}, {"id", "index"}, "ProjectionPartRef"))

    def to_dict(self) -> dict[str, object]:
        return {"id": self.id, "index": self.index, "type": self.type}


@dataclass(frozen=True, slots=True)
class ReasoningCarrier:
    # 仅允许可读文本 carrier；签名/受保护正文必须使用 typed opaque payload。
    type: str
    text_key: str
    id: str | None = None
    index: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.type, str) or self.type not in {"reasoning", "reasoning_content", "reasoning_items", "thinking", "redacted_thinking"}:
            raise ItemSchemaError("未知 ReasoningCarrier.type")
        if not isinstance(self.text_key, str) or self.text_key not in {"reasoning", "reasoning_content", "text", "thinking"}:
            raise ItemSchemaError("未知 ReasoningCarrier.text_key")
        if self.id is not None:
            _non_empty_string(self.id, "ReasoningCarrier.id")
        if self.index is not None:
            _ordinal(self.index, "ReasoningCarrier.index")

    @classmethod
    def from_dict(cls, value: object) -> ReasoningCarrier:
        return cls(**_object(value, {"type", "text_key", "id", "index"}, {"type", "text_key"}, "ReasoningCarrier"))

    def to_dict(self) -> dict[str, object]:
        return {entry.name: child for entry in fields(self) if (child := getattr(self, entry.name)) is not None}


@dataclass(frozen=True, slots=True)
class ItemProjectionIdentity:
    # checkpoint message 与真实 model-call 身份分别可空，不能从 item ID 回填。
    projection_message_id: str | None = None
    model_call_id: str | None = None
    # stream block 必须同时携带 model-call scope 与显式 block index。
    block_id: str | None = None
    block_index: int | None = None
    # 最终 carrier 引用的有序 part；重复坐标不可用来去重或替换。
    content_part_refs: tuple[ProjectionPartRef, ...] = ()
    # 可读 reasoning 的原 carrier 形态；opaque 正文不通过它解密或补造。
    reasoning_carrier: ReasoningCarrier | None = None
    # Provider 声明的消息阶段，供已有展示投影使用；不决定 Turn final pointer。
    phase: str | None = None
    # Provider 的终止原因仅供投影，不替代 item status 或 execution outcome。
    completion_reason: str | None = None

    def __post_init__(self) -> None:
        _strings(self, ("projection_message_id", "model_call_id", "block_id", "phase", "completion_reason"), "ItemProjectionIdentity")
        if self.block_id is not None:
            if self.model_call_id is None or self.block_index is None:
                raise ItemSchemaError("stream block 缺少 typed model_call_id/block_index")
        elif self.block_index is not None:
            raise ItemSchemaError("block_index 不得脱离 block_id")
        if self.block_index is not None:
            _ordinal(self.block_index, "ItemProjectionIdentity.block_index")
        if not isinstance(self.content_part_refs, tuple):
            raise ItemSchemaError("content_part_refs 必须是有序 typed ProjectionPartRef tuple")
        previous_index = -1
        indices_are_ordered = True
        for ref in self.content_part_refs:
            if not isinstance(ref, ProjectionPartRef):
                raise ItemSchemaError("content_part_refs 必须是有序 typed ProjectionPartRef tuple")
            if ref.index <= previous_index:
                indices_are_ordered = False
            previous_index = ref.index
        if not indices_are_ordered:
            raise ItemSchemaError("content_part_refs index 必须有序且唯一")
        if self.reasoning_carrier is not None and not isinstance(self.reasoning_carrier, ReasoningCarrier):
            raise ItemSchemaError("reasoning_carrier 必须是 typed ReasoningCarrier")

    @classmethod
    def from_dict(cls, value: object) -> ItemProjectionIdentity:
        allowed = {entry.name for entry in fields(cls)}
        raw = dict(_object(value, allowed, set(), "ItemProjectionIdentity"))
        refs = raw.pop("content_part_refs", [])
        if not isinstance(refs, list):
            raise ItemSchemaError("content_part_refs 必须是 array")
        carrier = raw.pop("reasoning_carrier", None)
        return cls(**raw, content_part_refs=tuple(ProjectionPartRef.from_dict(ref) for ref in refs), reasoning_carrier=ReasoningCarrier.from_dict(carrier) if carrier is not None else None)

    def to_dict(self) -> dict[str, object]:
        result = {entry.name: child for entry in fields(self) if (child := getattr(self, entry.name)) is not None and entry.name not in {"content_part_refs", "reasoning_carrier"}}
        result["content_part_refs"] = [ref.to_dict() for ref in self.content_part_refs]
        if self.reasoning_carrier is not None:
            result["reasoning_carrier"] = self.reasoning_carrier.to_dict()
        return result


@dataclass(frozen=True, slots=True)
class ToolResultEvidence:
    # 纯文本结果必须独立保存调用/结果身份和真实执行确认，不能从正文推断。
    tool_call_id: str
    result_id: str
    execution_confirmed: bool

    def __post_init__(self) -> None:
        _strings(self, ("tool_call_id", "result_id"), "ToolResultEvidence")
        if self.tool_call_id is None or self.result_id is None or type(self.execution_confirmed) is not bool:
            raise ItemSchemaError("ToolResultEvidence 缺少真实身份或 boolean execution_confirmed")

    @classmethod
    def from_dict(cls, value: object) -> ToolResultEvidence:
        names = {"tool_call_id", "result_id", "execution_confirmed"}
        return cls(**_object(value, names, names, "ToolResultEvidence"))

    def to_dict(self) -> dict[str, object]:
        return {"tool_call_id": self.tool_call_id, "result_id": self.result_id, "execution_confirmed": self.execution_confirmed}


@dataclass(frozen=True, slots=True)
class ToolExecutionEvidence:
    """原 attempt 的真实观测边界；与声明时间、完成镜像发布时间分离。"""

    session_id: str
    thread_id: str
    turn_stream_id: str
    tool_invocation_id: str
    tool_attempt_id: str
    tool_execution_id: str
    started_seq: int
    started_at: str
    execution_completed_at: str | None = None
    status: str = "running"
    outcome: str | None = None

    def __post_init__(self) -> None:
        for name in ("session_id", "thread_id", "turn_stream_id", "tool_invocation_id",
                     "tool_attempt_id", "tool_execution_id", "started_at"):
            _non_empty_string(getattr(self, name), f"ToolExecutionEvidence.{name}")
        _ordinal(self.started_seq, "ToolExecutionEvidence.started_seq")
        if self.tool_attempt_id != self.tool_execution_id:
            raise ItemSchemaError("工具 execution/attempt 身份不一致")
        for value in (self.started_at, self.execution_completed_at):
            if value is not None and datetime.fromisoformat(value).utcoffset() is None:
                raise ItemSchemaError("工具执行时间必须包含时区")
        if self.status not in {"running", "completed", "failed"}:
            raise ItemSchemaError("未知工具执行状态")
        if self.outcome is not None and self.outcome not in {"success", "provider_error", "execution_lost", "outcome_unknown", "cancelled"}:
            raise ItemSchemaError("未知工具执行结局")

    @classmethod
    def from_dict(cls, value: object) -> ToolExecutionEvidence:
        names = {entry.name for entry in fields(cls)}
        return cls(**_object(value, names, names, "ToolExecutionEvidence"))

    @classmethod
    def from_started_snapshot(
        cls, scope: Mapping[str, object], execution: Mapping[str, object],
    ) -> ToolExecutionEvidence:
        """仅复制原快照已登记的开始事实；不以完成镜像时间补实际停止。"""
        return cls(
            session_id=scope["session_id"], thread_id=scope["thread_id"],
            turn_stream_id=scope["turn_stream_id"],
            tool_invocation_id=execution["tool_invocation_id"],
            tool_attempt_id=execution["tool_attempt_id"],
            tool_execution_id=execution["tool_execution_id"],
            started_seq=execution["started_seq"], started_at=execution["started_at"],
        )

    def to_dict(self) -> dict[str, object]:
        return {entry.name: getattr(self, entry.name) for entry in fields(self)}


@dataclass(frozen=True, slots=True)
class ItemSourceManifest:
    # canonical source 已发布的语义 revision；不读当前源、不复制造成者身份。
    source_revision: str
    # 投影可见性与正文保护等级必须显式存在，不从 extension 判断。
    visibility: str
    protection: str

    def __post_init__(self) -> None:
        _non_empty_string(self.source_revision, "ItemSourceManifest.source_revision")
        if not isinstance(self.visibility, str) or self.visibility not in VISIBILITIES or not isinstance(self.protection, str) or self.protection not in PROTECTIONS:
            raise ItemSchemaError("ItemSourceManifest visibility/protection 非法")

    @classmethod
    def from_dict(cls, value: object) -> ItemSourceManifest:
        names = {"source_revision", "visibility", "protection"}
        return cls(**_object(value, names, names, "ItemSourceManifest"))

    def to_dict(self) -> dict[str, object]:
        return {"source_revision": self.source_revision, "visibility": self.visibility, "protection": self.protection}


@dataclass(frozen=True, slots=True)
class ItemProvenanceRelation:
    # 身份替换与 fork/import 来源是 typed 关系；目标不是可执行定位器。
    relation: str
    target_kind: str
    target_id: str
    # 目标历史 SessionThread 坐标；canonical_item 必须二者齐全，不改变当前存储 owner。
    target_session_id: str | None = None
    target_thread_id: str | None = None
    # 来源真实 Turn 和 ModelCall 坐标可空，不能由当前调用回填。
    target_turn_id: str | None = None
    target_model_call_id: str | None = None

    def __post_init__(self) -> None:
        _strings(self, ("target_id", "target_session_id", "target_thread_id", "target_turn_id", "target_model_call_id"), "ItemProvenanceRelation")
        if self.target_id is None or not isinstance(self.relation, str) or self.relation not in {"replaces", "derived_from"}:
            raise ItemSchemaError("ItemProvenanceRelation relation/target 非法")
        if not isinstance(self.target_kind, str) or self.target_kind not in {"projection_message", "canonical_item"}:
            raise ItemSchemaError("未知 ItemProvenanceRelation.target_kind")
        if self.target_kind == "canonical_item" and (self.target_session_id is None or self.target_thread_id is None):
            raise ItemSchemaError("canonical 来源关系缺少完整 owner thread")

    @classmethod
    def from_dict(cls, value: object) -> ItemProvenanceRelation:
        names = {entry.name for entry in fields(cls)}
        return cls(**_object(value, names, {"relation", "target_kind", "target_id"}, "ItemProvenanceRelation"))

    def to_dict(self) -> dict[str, object]:
        return {entry.name: child for entry in fields(self) if (child := getattr(self, entry.name)) is not None}


_ITEM_PROJECTION_MANIFEST_FIELDS = frozenset({
    "projection_group", "projection_identity", "tool_result_evidence",
    "source_manifest", "provenance_relations", "extensions",
})


@dataclass(frozen=True, slots=True)
class ItemProjectionManifest:
    """无正文投影镜像；解析一次后直接复用 typed 值，只在序列化边界转回字典。"""

    projection_group: ProjectionGroup | None
    projection_identity: ItemProjectionIdentity | None
    tool_result_evidence: ToolResultEvidence | None
    source_manifest: ItemSourceManifest | None
    provenance_relations: tuple[ItemProvenanceRelation, ...]
    extensions: Mapping[str, object]
    tool_execution: ToolExecutionEvidence | None = None
    tool_outcome: str | None = None
    output_block_type: str | None = None
    tool_ui: dict[str, object] | None = None

    def __post_init__(self) -> None:
        if self.tool_outcome not in (None, "success", "failure", "cancelled", "unknown"):
            raise ItemSchemaError("item projection tool_outcome 不是允许的结果 marker")
        if self.output_block_type is not None:
            _non_empty_string(self.output_block_type, "item projection output_block_type")

    @classmethod
    def from_dict(cls, value: object) -> ItemProjectionManifest:
        if (not isinstance(value, Mapping)
                or set(value) - _ITEM_PROJECTION_MANIFEST_FIELDS - {"tool_execution", "tool_outcome", "output_block_type", "tool_ui"}
                or _ITEM_PROJECTION_MANIFEST_FIELDS - set(value)):
            raise ItemSchemaError("item projection manifest 字段缺失或含未知字段")
        validate_extensions(value["extensions"])
        group = ProjectionGroup.from_dict(value["projection_group"]) if value["projection_group"] is not None else None
        identity = ItemProjectionIdentity.from_dict(value["projection_identity"]) if value["projection_identity"] is not None else None
        evidence = ToolResultEvidence.from_dict(value["tool_result_evidence"]) if value["tool_result_evidence"] is not None else None
        source = ItemSourceManifest.from_dict(value["source_manifest"]) if value["source_manifest"] is not None else None
        relations = value["provenance_relations"]
        if not isinstance(relations, list):
            raise ItemSchemaError("item provenance_relations 必须是有序 array")
        return cls(group, identity, evidence, source,
                   tuple(ItemProvenanceRelation.from_dict(child) for child in relations),
                   dict(value["extensions"]),
                   ToolExecutionEvidence.from_dict(value["tool_execution"])
                   if value.get("tool_execution") is not None else None,
                   value.get("tool_outcome"), value.get("output_block_type"), value.get("tool_ui"))

    def to_dict(self) -> dict[str, object]:
        return {
            "projection_group": self.projection_group.to_dict() if self.projection_group is not None else None,
            "projection_identity": self.projection_identity.to_dict() if self.projection_identity is not None else None,
            "tool_result_evidence": self.tool_result_evidence.to_dict() if self.tool_result_evidence is not None else None,
            "source_manifest": self.source_manifest.to_dict() if self.source_manifest is not None else None,
            "provenance_relations": [entry.to_dict() for entry in self.provenance_relations],
            "extensions": dict(self.extensions),
            **({"tool_execution": self.tool_execution.to_dict()} if self.tool_execution is not None else {}),
            **({"tool_ui": self.tool_ui} if self.tool_ui is not None else {}),
            **({"tool_outcome": self.tool_outcome} if self.tool_outcome is not None else {}),
            **({"output_block_type": self.output_block_type} if self.output_block_type is not None else {}),
        }
