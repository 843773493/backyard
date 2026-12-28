"""plan 草稿与 sealed assembly 共用的 registry 解析；不创建 selection binding。"""

from __future__ import annotations

from collections.abc import Mapping

from app.domain.itemized.errors import FormatDispatchError, ItemSchemaError
from app.domain.itemized.hash.hash_projection import FrozenRefEvidence
from app.domain.itemized.hashing import validate_hash_token
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import ContextRef, ToolSetRef
from app.domain.itemized.plans.contributions import ContextContribution, SourceBinding
from app.domain.itemized.selection import ContextSelectionEntry

# 非空字符串校验只有 validation.py 一份定义；此处沿用既有单一 owner，不再复制实现。
from app.domain.itemized.validation import _non_empty_string as _required_string


def _optional_string(
    raw: Mapping[str, object], key: str, field_name: str
) -> str | None:
    """从 manifest 读取可选字符串字段；缺失或显式 null 都视作未提供。

    字段存在时的类型/空串校验仍由 validation 的唯一 owner _required_string
    承担，这里不复制实现。
    """
    return None if raw.get(key) is None else _required_string(raw[key], field_name)


def _optional_non_negative_int(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ItemSchemaError(f"{field_name} 必须是非负整数或 NULL")
    return value


def _optional_positive_int(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ItemSchemaError(f"{field_name} 必须是正整数或 NULL")
    return value


def _required_non_negative_int(value: object, field_name: str) -> int:
    result = _optional_non_negative_int(value, field_name)
    if result is None:
        raise ItemSchemaError(f"{field_name} 必须是非负整数")
    return result


def _required_bool(value: object, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ItemSchemaError(f"{field_name} 必须是 boolean")
    return value


def required_source_fields(raw: Mapping[str, object], ref_type: object) -> set[str]:
    fields = {"source_revision", "content_hash"}
    if ref_type != "canonical_item":
        return fields
    for key in fields & raw.keys():
        if raw[key] is None:
            raise ItemSchemaError(f"canonical 引用未声明 {key} 时必须省略该字段")
    return fields & raw.keys()


def parse_context_ref(raw: Mapping[str, object]) -> ContextRef:
    if "ref_kind" in raw or "request_only" in raw:
        raise FormatDispatchError(
            "ContextRef 不得持久化 ref_kind/request_only alias"
        )
    if "ref_type" not in raw:
        raise ItemSchemaError("ContextRef 缺少 ref_type")
    ref_type = raw.get("ref_type")
    if not isinstance(ref_type, str):
        raise ItemSchemaError("ContextRef 缺少 ref_type")
    required_ref_fields = {
        "session_id",
        "thread_id",
        "plan_id",
        "ref_type",
        "ref_id",
        "semantic_kind",
        "payload_kind",
        "status",
        "item_sequence",
        *required_source_fields(raw, ref_type),
        "content_length",
        "source_ref",
        "base_delta_role",
        "source_overlay_epoch",
        "overlay_from_revision",
        "overlay_to_revision",
        "overlay_diff_hash",
        "visibility",
        "protection",
        "availability",
    }
    missing_ref_fields = sorted(required_ref_fields - set(raw))
    if missing_ref_fields:
        raise ItemSchemaError(
            "ContextRef 缺少 manifest 字段: " + ",".join(missing_ref_fields)
        )
    if set(raw) - required_ref_fields:
        raise ItemSchemaError("ContextRef 含未知或不属于 ref 的字段")
    return ContextRef(
        session_id=_required_string(raw["session_id"], "ContextRef.session_id"),
        thread_id=_required_string(raw["thread_id"], "ContextRef.thread_id"),
        plan_id=_optional_string(raw, "plan_id", "ContextRef.plan_id"),
        ref_type=ref_type,
        ref_id=_required_string(raw["ref_id"], "ContextRef.ref_id"),
        semantic_kind=_optional_string(raw, "semantic_kind", "ContextRef.semantic_kind"),
        payload_kind=_optional_string(raw, "payload_kind", "ContextRef.payload_kind"),
        status=_optional_string(raw, "status", "ContextRef.status"),
        content_hash=_optional_string(raw, "content_hash", "ContextRef.content_hash"),
        source_revision=_optional_string(raw, "source_revision", "ContextRef.source_revision"),
        item_sequence=_optional_positive_int(
            raw.get("item_sequence"), "ContextRef.item_sequence"
        ),
        content_length=_optional_non_negative_int(
            raw.get("content_length"), "ContextRef.content_length"
        ),
        base_delta_role=_required_string(
            raw["base_delta_role"], "ContextRef.base_delta_role"
        ),
        source_overlay_epoch=_optional_non_negative_int(
            raw["source_overlay_epoch"],
            "ContextRef.source_overlay_epoch",
        ),
        overlay_from_revision=_optional_string(
            raw, "overlay_from_revision", "ContextRef.overlay_from_revision"
        ),
        overlay_to_revision=_optional_string(
            raw, "overlay_to_revision", "ContextRef.overlay_to_revision"
        ),
        overlay_diff_hash=_optional_string(
            raw, "overlay_diff_hash", "ContextRef.overlay_diff_hash"
        ),
        source_ref=(
            DetailRef.from_dict(raw["source_ref"])
            if isinstance(raw["source_ref"], Mapping)
            else _optional_string(raw, "source_ref", "ContextRef.source_ref")
        ),
        visibility=_required_string(raw["visibility"], "ContextRef.visibility"),
        protection=_required_string(raw["protection"], "ContextRef.protection"),
        availability=_required_string(
            raw["availability"], "ContextRef.availability"
        ),
    )


# TODO(1.0.23-insiders): 已升级历史不再引用旧的签名正文后移除此证明提取。
def parse_frozen_context_ref(raw: Mapping[str, object]) -> ContextRef:
    """只用于已签名且不能改写的历史正文。新计划和新选集直接调用 parse_context_ref。"""
    if raw.get("ref_type") != "canonical_item" or "content_hash" not in raw:
        return parse_context_ref(raw)
    current = dict(raw)
    digest = current.pop("content_hash")
    if digest is not None or raw.get("availability") == "available":
        validate_hash_token(digest, "冻结 ContextRef.content_hash")
    if raw.get("source_revision") in (None, f"canonical:{raw['ref_id']}:{digest}"):
        current.pop("source_revision", None)
    if raw.get("semantic_kind") == "runtime_notice" and digest is not None:
        current["content_hash"] = digest
    return parse_context_ref(current)


def parse_v2_evidence(
    value: Mapping[str, object], refs: tuple[ContextRef, ...],
    selection: tuple[ContextSelectionEntry, ...] = (),
) -> tuple[FrozenRefEvidence, ...] | None:
    """迁移前的签名证据必须与现在可用的引用一一吻合，不能覆盖新字段。"""
    if "v2_evidence" not in value:
        return None
    rows = value["v2_evidence"]
    canonical = tuple(ref for ref in refs if ref.ref_type == "canonical_item")
    if not isinstance(rows, list) or len(rows) != len(canonical):
        raise ItemSchemaError("source-mismatch: 原封存引用证据数量不一致")
    selected = {(entry.ref.thread_id, entry.ref.ref_id): entry for entry in selection
                if entry.ref.ref_type == "canonical_item"}
    result = []
    for ref, row in zip(canonical, rows, strict=True):
        if not isinstance(row, list) or len(row) != len(FrozenRefEvidence._fields):
            raise ItemSchemaError("source-mismatch: 原封存引用证据字段不完整")
        proof = FrozenRefEvidence(*row)
        if (proof.thread_id, proof.ref_id) != (ref.thread_id, ref.ref_id):
            raise ItemSchemaError("source-mismatch: 原封存引用证据归属不符")
        if proof.digest is not None or ref.availability == "available":
            validate_hash_token(proof.digest, "原封存引用摘要")
        if ref.availability == "available":
            _required_string(proof.revision, "原封存引用版本")
        derived = f"canonical:{ref.ref_id}:{proof.digest}"
        if (ref.source_revision != (None if proof.revision == derived else proof.revision)
                or ref.content_hash is not None and ref.content_hash != proof.digest):
            raise ItemSchemaError("source-mismatch: 原封存来源证据不一致")
        entry = selected.get((proof.thread_id, proof.ref_id))
        if (proof.selected_revision not in (None, proof.revision)
                or proof.selected_digest not in (None, proof.digest)
                or entry is None and (proof.selected_revision is not None or proof.selected_digest is not None)
                or entry is not None and (
                    entry.source_revision != (None if proof.selected_revision == derived else proof.selected_revision)
                    or entry.content_hash is not None and entry.content_hash != proof.selected_digest
                    or entry.included and (proof.selected_revision, proof.selected_digest) != (proof.revision, proof.digest)
                )):
            raise ItemSchemaError("source-mismatch: 原封存选集证据不一致")
        result.append(proof)
    return tuple(result)


def parse_contribution(raw: object, *, sealed: bool = True) -> ContextContribution:
    if not isinstance(raw, Mapping):
        raise ItemSchemaError("ContextAssemblySnapshot.contributions 元素非法")
    required_contribution_fields = {
        "contribution_id",
        "source_kind",
        "source_revision",
        "content_hash",
        "content_length",
        "request_only",
        "contribution_kind",
        "visibility",
        "protection",
        "assembly_id",
        "contribution_ordinal",
        "extensions",
        "source_binding",
        "root_placement",
        "selection_role",
        "replacement_policy",
        "body",
    }
    missing_contribution_fields = sorted(required_contribution_fields - set(raw))
    if missing_contribution_fields:
        raise ItemSchemaError(
            "ContextContribution 缺少字段: " + ",".join(missing_contribution_fields)
        )
    # source_ordinal 是可选 typed 字段（registry 分配值随 unsealed 清单
    # 往返；sealed manifest 不携带），只加入允许集，不进入必需集。
    # selection_role/replacement_policy 是规范定稿的 typed core 字段（替代
    # 自由 selection_only/replaceable_source flag）。它们随 unsealed registry/
    # source manifest 与 sealed manifest 往返；缺字段直接拒绝。
    allowed_contribution_fields = required_contribution_fields | {
        "source_ordinal",
        "root_placement",
        "selection_role",
        "replacement_policy",
    }
    if set(raw) - allowed_contribution_fields:
        raise ItemSchemaError("ContextContribution 含未知或不属于 registry 的字段")
    if not isinstance(raw["request_only"], bool):
        raise ItemSchemaError("ContextContribution.request_only 必须是 boolean")
    if sealed and (raw["assembly_id"] is None or raw["contribution_ordinal"] is None):
        raise ItemSchemaError(
            "sealed ContextContribution 必须带 assembly_id/contribution_ordinal"
        )
    if not isinstance(raw["extensions"], Mapping):
        raise ItemSchemaError("ContextContribution.extensions 必须是 object")
    # source_ordinal 是 draft/source manifest 的可选 typed 字段；registry
    # 分配值随 unsealed 清单往返，sealed manifest 不携带（保持旧字节合同）。
    raw_source_ordinal = raw.get("source_ordinal")
    if raw_source_ordinal is not None and (
        not isinstance(raw_source_ordinal, int)
        or isinstance(raw_source_ordinal, bool)
        or raw_source_ordinal < 0
    ):
        raise ItemSchemaError(
            "ContextContribution.source_ordinal 必须是非负整数或 NULL"
        )
    raw_root_placement = raw["root_placement"]
    if raw_root_placement not in ("root_eligible", "tail_only"):
        raise ItemSchemaError(
            f"未知 ContextContribution.root_placement: {raw_root_placement!r}"
        )
    raw_selection_role = raw["selection_role"]
    if raw_selection_role not in ("direct", "backing_only"):
        raise ItemSchemaError(
            f"未知 ContextContribution.selection_role: {raw_selection_role!r}"
        )
    raw_replacement_policy = raw["replacement_policy"]
    if raw_replacement_policy not in ("immutable", "replaceable"):
        raise ItemSchemaError(
            f"未知 ContextContribution.replacement_policy: {raw_replacement_policy!r}"
        )
    return ContextContribution(
        contribution_id=_required_string(
            raw["contribution_id"], "ContextContribution.contribution_id"
        ),
        source_kind=_required_string(
            raw["source_kind"], "ContextContribution.source_kind"
        ),
        source_revision=_required_string(
            raw["source_revision"], "ContextContribution.source_revision"
        ),
        content_hash=_optional_string(raw, "content_hash", "ContextContribution.content_hash"),
        request_only=raw["request_only"],
        extensions=dict(raw["extensions"]),
        source_binding=SourceBinding.from_dict(raw["source_binding"]) if raw["source_binding"] is not None else None,
        contribution_kind=_required_string(
            raw["contribution_kind"], "ContextContribution.contribution_kind"
        ),
        visibility=_required_string(
            raw["visibility"], "ContextContribution.visibility"
        ),
        protection=_required_string(
            raw["protection"], "ContextContribution.protection"
        ),
        body=raw.get("body"),
        content_length=_required_non_negative_int(
            raw["content_length"], "ContextContribution.content_length"
        ),
        assembly_id=_optional_string(raw, "assembly_id", "ContextContribution.assembly_id"),
        contribution_ordinal=_optional_non_negative_int(
            raw["contribution_ordinal"],
            "ContextContribution.contribution_ordinal",
        ),
        source_ordinal=raw_source_ordinal,
        root_placement=raw_root_placement,
        selection_role=raw_selection_role,
        replacement_policy=raw_replacement_policy,
    )


def parse_tool_set_ref(tool: object) -> ToolSetRef:
    if not isinstance(tool, Mapping):
        raise ItemSchemaError("ContextAssemblySnapshot.tool_set_refs 元素非法")
    if set(tool) & {"ref_kind", "request_only"}:
        raise FormatDispatchError("ToolSetRef 禁止 ref_kind/request_only alias")
    if tool.get("ref_type") != "tool_set":
        raise ItemSchemaError("ToolSetRef.ref_type 必须是 tool_set")
    if not isinstance(tool.get("tool_policy"), Mapping):
        raise ItemSchemaError("ToolSetRef.tool_policy 必须是 object")
    raw_tool_values = tool.get("tools")
    if not isinstance(raw_tool_values, (list, tuple)) or not all(
        isinstance(item, Mapping) for item in raw_tool_values
    ):
        raise ItemSchemaError("ToolSetRef.tools 必须是 object array")
    missing_tool_fields = sorted(
        {
            "session_id",
            "thread_id",
            "ref_type",
            "ref_id",
            "plan_id",
            "assembly_id",
            "source_revision",
            "tool_set_schema",
            "tool_set_schema_version",
            "tool_policy_version",
            "content_length",
            "content_hash",
            "protection",
            "availability",
            "tool_policy",
            "tools",
        }
        - set(tool)
    )
    if missing_tool_fields:
        raise ItemSchemaError(
            "ToolSetRef 缺少字段: " + ",".join(missing_tool_fields)
        )
    if set(tool) - {
        "session_id", "thread_id", "ref_type", "ref_id", "plan_id", "assembly_id", "source_revision",
        "tool_set_schema", "tool_set_schema_version", "tool_policy_version", "content_length",
        "content_hash",  "protection", "availability", "tool_policy", "tools",
    }:
        raise ItemSchemaError("ToolSetRef 含未知或不属于 registry 的字段")
    return ToolSetRef(
        session_id=_required_string(tool["session_id"], "ToolSetRef.session_id"),
        thread_id=_required_string(tool["thread_id"], "ToolSetRef.thread_id"),
        ref_id=_required_string(tool["ref_id"], "ToolSetRef.ref_id"),
        plan_id=_required_string(tool["plan_id"], "ToolSetRef.plan_id"),
        source_revision=_required_string(
            tool["source_revision"], "ToolSetRef.source_revision"
        ),
        tool_set_schema=_required_string(
            tool["tool_set_schema"], "ToolSetRef.tool_set_schema"
        ),
        tool_set_schema_version=_required_string(
            tool["tool_set_schema_version"],
            "ToolSetRef.tool_set_schema_version",
        ),
        tool_policy_version=_required_string(
            tool["tool_policy_version"], "ToolSetRef.tool_policy_version"
        ),
        content_length=_required_non_negative_int(
            tool["content_length"], "ToolSetRef.content_length"
        ),
        content_hash=_optional_string(tool, "content_hash", "ToolSetRef.content_hash"),
        protection=_required_string(tool["protection"], "ToolSetRef.protection"),
        availability=_required_string(
            tool["availability"], "ToolSetRef.availability"
        ),
        tool_policy=dict(tool["tool_policy"]),
        tools=tuple(dict(item) for item in tool["tools"]),
        assembly_id=_optional_string(tool, "assembly_id", "ToolSetRef.assembly_id"),
    )
