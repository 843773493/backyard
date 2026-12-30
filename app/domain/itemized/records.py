"""Canonical Item 与 producer record 的领域定义。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated
from xml.etree import ElementTree

from app.core.resource_uri import (
    file_uri_child,
    file_uri_root,
    parse_message_attachment_uri,
)
from app.domain.itemized.enums import (
    CanonicalItemStatus,
    PayloadKind,
    SemanticKind,
    TurnScope,
)
from app.domain.itemized.errors import FormatDispatchError, ItemSchemaError
from app.domain.itemized.hashing import (
    _ensure_json_value,
    canonical_json_bytes,
    content_hash,
    copy_json_value,
    freeze_item_value,
    payload_content_length,
)
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ItemProjectionManifest,
    ItemProvenanceRelation,
    ItemSourceManifest,
    ProjectionGroup,
    ToolExecutionEvidence,
    ToolResultEvidence,
)
from app.domain.itemized.schema import (
    CORE_FIELDS as _CORE_FIELDS,
)
from app.domain.itemized.schema import (
    TOOL_OUTCOMES as _TOOL_OUTCOMES,
)
from app.domain.itemized.schema import (
    validate_extension_payload,
    validate_extensions,
    validate_item_compatibility,
    validate_producer_ref,
)
from app.domain.itemized.validation import _non_empty_string

_OPTIONAL_FIELDS = frozenset(
    {"content_hash", "turn_id", "turn_scope", "message_group_id", "wire_role", "projection_group", "projection_identity", "tool_result_evidence", "source_manifest", "provenance_relations"}
)
_INTERNAL_DISPLAY_KINDS = frozenset({"delegated_task", "generated_session_result"})
_RUNTIME_NOTICE_PAYLOAD_FIELDS = frozenset({"prompt", "display_part", "attachments", "attachment_blocks"})
_RUNTIME_NOTICE_ATTACHMENT_FIELDS = frozenset({"file_id", "directory_uri", "name", "content_type", "availability"})
_RUNTIME_NOTICE_ATTACHMENT_BLOCK_FIELDS = frozenset({"type", "text", "image_url", "metadata"})
_RUNTIME_NOTICE_ATTACHMENT_METADATA_FIELDS = frozenset(
    {
        "origin",
        "kind",
        "schema_version",
        "file_id",
        "path",
        "name",
        "content_type",
        "variant",
        "preview_status",
        "availability",
        "directory_uri",
    }
)
_RUNTIME_NOTICE_MANIFEST_ATTRIBUTES = frozenset(
    {"id", "path", "name", "content_type", "preview_status", "preview_error", "directory_uri", "output_directory", "processing"}
)
_RUNTIME_NOTICE_MANIFEST_BLOCK_FIELDS = frozenset({"type", "text", "metadata"})
_RUNTIME_NOTICE_PREVIEW_BLOCK_FIELDS = frozenset({"type", "image_url", "metadata"})
_RUNTIME_NOTICE_PREVIEW_FIELDS = frozenset({"url"})
_DISPLAY_PART_FIELDS = frozenset({"kind", "text", "provenance"})
_DISPLAY_PROVENANCE_FIELDS = frozenset(
    {
        "source_session_id",
        "source_thread_id",
        "delegation_id",
        "source_execution_id",
        "source_turn_id",
        "source_item_id",
    }
)
GENERATED_RESULT_ANNOTATION_FIELDS = frozenset({
    "structured_prompt_kind", "structured_prompt_schema_version", "backyard_model_plan_id",
})

def validate_generated_result_extensions(extensions: Mapping[str, object]) -> None:
    """生成结果的扩展只承载已知结构标记，来源由闭合 payload 独占。"""
    validate_extensions(extensions)
    annotation_schema = "backyard.checkpoint.annotations"
    unknown = set(extensions) - {annotation_schema}
    envelope = extensions.get(annotation_schema)
    if envelope is not None:
        if envelope["extension_version"] != "1" or not isinstance(envelope["value"], Mapping):
            raise ItemSchemaError("generated_session_result annotations 必须使用已知的闭合版本")
        unknown.update(set(envelope["value"]) - GENERATED_RESULT_ANNOTATION_FIELDS)
    if unknown:
        raise ItemSchemaError("generated_session_result extensions 含未知或控制字段: " + ",".join(sorted(unknown)))


def _strict_mapping(value: object, allowed: frozenset[str], name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ItemSchemaError(f"{name} 必须是 object")
    if value.keys() <= allowed:
        return value
    unknown = sorted(value.keys() - allowed)
    raise ItemSchemaError(f"{name} 含未知字段: " + ",".join(unknown))



def user_input_payload(content: object, attachments: object) -> object:
    """用户正文与安全附件坐标属于 payload，不能靠扩展恢复业务输入。"""
    if not isinstance(attachments, list):
        return content
    safe = []
    for attachment in attachments:
        if not isinstance(attachment, Mapping):
            continue
        file_id = attachment.get("file_id")
        if not isinstance(file_id, str) or not file_id:
            continue
        record = {"file_id": file_id}
        for key in ("name", "content_type", "path", "preview_status", "directory_uri"):
            child = attachment.get(key)
            if isinstance(child, str) and child:
                record[key] = child
        safe.append(record)
    return {"content": content, "attachments": safe} if safe else content


@dataclass(frozen=True, slots=True)
class InternalDisplayProvenance:
    source_session_id: str | None = None
    source_thread_id: str | None = None
    delegation_id: str | None = None
    source_execution_id: str | None = None
    source_turn_id: str | None = None
    source_item_id: str | None = None

    def __post_init__(self) -> None:
        for field_name in _DISPLAY_PROVENANCE_FIELDS:
            value = getattr(self, field_name)
            if value is not None:
                _non_empty_string(value, f"display_part.provenance.{field_name}")

    @classmethod
    def from_dict(cls, value: object) -> InternalDisplayProvenance:
        raw = _strict_mapping(value, _DISPLAY_PROVENANCE_FIELDS, "display_part.provenance")
        return cls(
            **{
                field_name: (
                    _non_empty_string(
                        raw[field_name], f"display_part.provenance.{field_name}"
                    )
                    if field_name in raw
                    else None
                )
                for field_name in _DISPLAY_PROVENANCE_FIELDS
            }
        )

    def to_dict(self) -> dict[str, object]:
        return {
            field_name: value
            for field_name in _DISPLAY_PROVENANCE_FIELDS
            if (value := getattr(self, field_name)) is not None
        }


@dataclass(frozen=True, slots=True)
class InternalDisplayPart:
    kind: str
    text: str
    provenance: InternalDisplayProvenance

    def __post_init__(self) -> None:
        if self.kind not in _INTERNAL_DISPLAY_KINDS:
            raise ItemSchemaError(f"未知 display_part.kind: {self.kind}")
        if not isinstance(self.text, str) or not self.text.strip():
            raise ItemSchemaError("display_part.text 必须是非空字符串")
        if not isinstance(self.provenance, InternalDisplayProvenance):
            raise ItemSchemaError("display_part.provenance 必须是 typed provenance")

    @classmethod
    def from_dict(cls, value: object) -> InternalDisplayPart:
        raw = _strict_mapping(value, _DISPLAY_PART_FIELDS, "display_part")
        required = _DISPLAY_PART_FIELDS
        missing = sorted(required - set(raw))
        if missing:
            raise ItemSchemaError("display_part 缺少字段: " + ",".join(missing))
        kind = _non_empty_string(raw["kind"], "display_part.kind")
        text = raw["text"]
        if not isinstance(text, str):
            raise ItemSchemaError("display_part.text 必须是字符串")
        return cls(
            kind=kind,
            text=text,
            provenance=InternalDisplayProvenance.from_dict(raw["provenance"]),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "text": self.text,
            "provenance": self.provenance.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class RuntimeNoticePayload:
    prompt: str
    display_part: InternalDisplayPart | None = None
    # 附件引用与冻结的生成块归同一 canonical payload；不复制私有 prompt。
    attachments: tuple[Mapping[str, object], ...] = ()
    attachment_blocks: tuple[Mapping[str, object], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.prompt, str) or not self.prompt:
            raise ItemSchemaError("runtime_notice.prompt 必须是非空字符串")
        if self.display_part is not None and not isinstance(self.display_part, InternalDisplayPart):
            raise ItemSchemaError("runtime_notice.display_part 必须是 typed display part")
        if self.display_part is None and not self.attachments:
            raise ItemSchemaError("RuntimeNoticePayload 缺少字段: display_part 或附件")
        references: dict[str, str | None] = {}
        for attachment in self.attachments:
            raw = _strict_mapping(attachment, _RUNTIME_NOTICE_ATTACHMENT_FIELDS, "runtime_notice.attachment")
            file_id = _non_empty_string(raw.get("file_id"), "runtime_notice.attachment.file_id")
            parsed = parse_message_attachment_uri(file_id)
            directory_uri = raw.get("directory_uri")
            if directory_uri is not None and (parsed.attachment_id is None or directory_uri != file_uri_root(file_id)):
                raise ItemSchemaError("runtime_notice 附件目录与文件身份不一致")
            references[file_id] = directory_uri
            for key, value in raw.items():
                _non_empty_string(value, f"runtime_notice.attachment.{key}")
            if "availability" in raw and raw["availability"] not in {"available", "unavailable"}:
                raise ItemSchemaError("runtime_notice 附件 availability 非法")
        manifests = []
        for block in self.attachment_blocks:
            raw = _strict_mapping(block, _RUNTIME_NOTICE_ATTACHMENT_BLOCK_FIELDS, "runtime_notice.attachment_block")
            metadata = _strict_mapping(raw.get("metadata"), _RUNTIME_NOTICE_ATTACHMENT_METADATA_FIELDS, "runtime_notice.attachment_block.metadata")
            file_id = _non_empty_string(metadata.get("file_id"), "runtime_notice.attachment_block.file_id")
            if (metadata.get("origin") != "generated" or type(metadata.get("schema_version")) is not int or metadata["schema_version"] != 1
                    or file_id not in references or metadata.get("path") != file_id):
                raise ItemSchemaError("runtime_notice 附件块缺少精确生成来源")
            if metadata.get("directory_uri") != references[file_id]:
                raise ItemSchemaError("runtime_notice 附件块目录与引用不一致")
            if "availability" in metadata and metadata["availability"] not in {"available", "unavailable"}:
                raise ItemSchemaError("runtime_notice 附件块 availability 非法")
            kind = metadata.get("kind")
            if kind == "attachment_manifest":
                if raw.keys() != _RUNTIME_NOTICE_MANIFEST_BLOCK_FIELDS or raw["type"] != "text":
                    raise ItemSchemaError("runtime_notice 附件 manifest 必须是 text block")
                text = _non_empty_string(raw["text"], "runtime_notice.attachment_block.text")
                try:
                    manifest = ElementTree.fromstring(text + "</attachment>")
                except ElementTree.ParseError as error:
                    raise ItemSchemaError("runtime_notice 附件 manifest 结构非法") from error
                if (manifest.tag != "attachment" or len(manifest) or manifest.text or manifest.tail
                        or manifest.attrib.get("id") != file_id or manifest.attrib.get("path") != file_id
                        or not manifest.attrib.keys() <= _RUNTIME_NOTICE_MANIFEST_ATTRIBUTES):
                    raise ItemSchemaError("runtime_notice 附件 manifest 与生成来源不一致")
                directory_uri = references[file_id]
                if directory_uri is not None:
                    if (manifest.attrib.get("directory_uri") != directory_uri
                            or manifest.attrib.get("output_directory") != file_uri_child(directory_uri, "derived")):
                        raise ItemSchemaError("runtime_notice 附件 manifest 目录或输出与引用不一致")
                elif {"directory_uri", "output_directory", "processing"} & manifest.attrib.keys():
                    raise ItemSchemaError("runtime_notice 附件 manifest 缺少目录来源")
                manifests.append(file_id)
            elif kind == "attachment_preview":
                if not manifests or manifests[-1] != file_id:
                    raise ItemSchemaError("runtime_notice preview 必须跟随同一附件 manifest")
                if raw.keys() != _RUNTIME_NOTICE_PREVIEW_BLOCK_FIELDS or raw["type"] != "image_url":
                    raise ItemSchemaError("runtime_notice 附件 preview 必须是 image_url block")
                image = _strict_mapping(raw["image_url"], _RUNTIME_NOTICE_PREVIEW_FIELDS, "runtime_notice.attachment_block.image_url")
                url = _non_empty_string(image.get("url"), "runtime_notice.attachment_block.image_url.url")
                if not url.startswith("data:image/"):
                    raise ItemSchemaError("runtime_notice preview 必须是冻结的图片内容")
            else:
                raise ItemSchemaError("runtime_notice 附件块 kind 未注册")
            _ensure_json_value(raw)
        if manifests != [entry["file_id"] for entry in self.attachments]:
            raise ItemSchemaError("runtime_notice 附件 manifest 与引用顺序不一致")

    @classmethod
    def from_dict(cls, value: object) -> RuntimeNoticePayload:
        raw = _strict_mapping(
            value, _RUNTIME_NOTICE_PAYLOAD_FIELDS, "RuntimeNoticePayload"
        )
        missing = sorted({"prompt"} - set(raw))
        if missing:
            raise ItemSchemaError("RuntimeNoticePayload 缺少字段: " + ",".join(missing))
        prompt = raw["prompt"]
        if not isinstance(prompt, str):
            raise ItemSchemaError("runtime_notice.prompt 必须是字符串")
        attachments = raw.get("attachments", [])
        blocks = raw.get("attachment_blocks", [])
        if not isinstance(attachments, list) or not isinstance(blocks, list):
            raise ItemSchemaError("runtime_notice 附件及生成块必须是 array")
        if ("attachments" in raw) != ("attachment_blocks" in raw) or ("attachments" in raw and not attachments):
            raise ItemSchemaError("runtime_notice 附件与生成块必须成对且非空")
        return cls(
            prompt=prompt,
            display_part=InternalDisplayPart.from_dict(raw["display_part"]) if "display_part" in raw else None,
            attachments=tuple(attachments), attachment_blocks=tuple(blocks),
        )

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {"prompt": self.prompt}
        if self.display_part is not None:
            result["display_part"] = self.display_part.to_dict()
        if self.attachments:
            result.update(attachments=[dict(entry) for entry in self.attachments],
                          attachment_blocks=[dict(block) for block in self.attachment_blocks])
        return result


def _validate_producer(value: object) -> dict[str, object]:
    return validate_producer_ref(value)


def task_input_notice(payload: object) -> object:
    """任务根复用 runtime prompt／展示合同，来源由独立结构保存。"""
    raw = _strict_mapping(payload, {"trigger", "source_id", "input", "reference"}, "task_input")
    if not {"trigger", "source_id", "input"} <= raw.keys():
        raise ItemSchemaError("task_input 缺少 trigger、source_id 或 input")
    trigger = _non_empty_string(raw["trigger"], "task_input.trigger")
    if trigger not in {"goal", "persistent_task", "seed", "delegation", "communication", "follow_up"}:
        raise ItemSchemaError("task_input.trigger 未登记")
    _non_empty_string(raw["source_id"], "task_input.source_id")
    if "reference" in raw:
        _strict_mapping(raw["reference"], {"creation_idempotency_key", "task_seed_hash", "reference_binding_hash"}, "task_input.reference")
    value = raw["input"]
    if isinstance(value, str):
        return _non_empty_string(value, "task_input.input")
    RuntimeNoticePayload.from_dict(value)
    return value


def _validate_payload(
    semantic_kind: str,
    payload_kind: str,
    status: str,
    payload: object,
    tool_result_evidence: ToolResultEvidence | None,
    extensions: Mapping[str, object],
) -> None:
    if payload_kind == PayloadKind.TEXT and not isinstance(payload, str):
        raise ItemSchemaError("text payload 必须是字符串")
    if payload_kind == PayloadKind.STRUCTURED_CONTENT and not isinstance(
        payload, (Mapping, list, tuple)
    ):
        raise ItemSchemaError("structured_content payload 必须是 object 或 array")
    notice_payload = task_input_notice(payload) if semantic_kind == SemanticKind.TASK_INPUT else payload
    if (semantic_kind in {SemanticKind.RUNTIME_NOTICE, SemanticKind.TASK_INPUT}
            and isinstance(notice_payload, Mapping) and set(notice_payload) & _RUNTIME_NOTICE_PAYLOAD_FIELDS):
        notice = RuntimeNoticePayload.from_dict(notice_payload)
        annotation = extensions.get("backyard.checkpoint.annotations", {})
        annotations = annotation.get("value") if isinstance(annotation, Mapping) else None
        prompt_kind = annotations.get("structured_prompt_kind") if isinstance(annotations, Mapping) else None
        if prompt_kind in _INTERNAL_DISPLAY_KINDS and notice.display_part is None:
            raise ItemSchemaError("RuntimeNoticePayload 缺少字段: display_part")
        if notice.display_part is not None and notice.display_part.kind == "generated_session_result":
            validate_generated_result_extensions(extensions)
    if payload_kind == PayloadKind.SUMMARY and not isinstance(payload, Mapping):
        raise ItemSchemaError("summary payload 必须是 object")
    if payload_kind in {PayloadKind.OPAQUE, PayloadKind.EXTENSION}:
        validate_extension_payload(payload, payload_kind=payload_kind)
        if semantic_kind in {SemanticKind.REASONING, SemanticKind.EXTENSION} and (
            not isinstance(payload.get("protection"), Mapping) or not payload["protection"]
        ):
            raise ItemSchemaError("item-schema-incompatible: payload 缺少 protection metadata")
        if semantic_kind == SemanticKind.EXTENSION:
            for name in ("extension_schema", "extension_version"):
                _non_empty_string(payload.get(name), f"item-schema-incompatible: payload.{name}")
        if payload.get("protection") is not None and not isinstance(
            payload["protection"], Mapping
        ):
            raise ItemSchemaError("payload.protection 必须是 object")
    if semantic_kind == SemanticKind.TOOL_CALL:
        if not isinstance(payload, Mapping):
            raise ItemSchemaError("tool_call payload 必须是 object")
        if "tool_calls" in payload:
            calls = payload["tool_calls"]
            if not isinstance(calls, list) or len(calls) != 1:
                raise ItemSchemaError("tool_call Item 的 tool_calls 必须恰含一次调用")
            call = calls[0]
            if not isinstance(call, Mapping):
                raise ItemSchemaError("tool_call payload 的 tool_calls 元素非法")
            _non_empty_string(call.get("id"), "payload.tool_calls[].id")
            _non_empty_string(call.get("name"), "payload.tool_calls[].name")
            if "args" not in call:
                raise ItemSchemaError("tool_call payload 缺少 args")
        else:
            _non_empty_string(payload.get("tool_call_id"), "payload.tool_call_id")
            _non_empty_string(payload.get("name"), "payload.name")
            if "args" not in payload:
                raise ItemSchemaError("tool_call payload 缺少 args")
    if semantic_kind == SemanticKind.TOOL_RESULT:
        if payload_kind == PayloadKind.TEXT:
            if tool_result_evidence is None:
                raise ItemSchemaError("text tool_result 缺少 typed ToolResultEvidence")
            outcome = None
            confirmed = tool_result_evidence.execution_confirmed
            if not confirmed:
                raise ItemSchemaError("纯 text 无法承载 tool_outcome=unknown；未确认结果必须使用结构化 payload")
        elif isinstance(payload, Mapping):
            if tool_result_evidence is not None:
                raise ItemSchemaError("结构化 tool_result 不得同时携带文本结果 evidence")
            _non_empty_string(payload.get("tool_call_id"), "payload.tool_call_id")
            _non_empty_string(payload.get("result_id"), "payload.result_id")
            confirmed = payload.get("execution_confirmed")
            if type(confirmed) is not bool:
                raise ItemSchemaError("payload.execution_confirmed 必须是 boolean")
            outcome = payload.get("tool_outcome")
            if payload.get("tool_execution") is not None:
                execution = ToolExecutionEvidence.from_dict(payload["tool_execution"])
                if (execution.tool_invocation_id != payload.get("tool_invocation_id")
                        or execution.tool_attempt_id != payload.get("tool_attempt_id")):
                    raise ItemSchemaError("工具执行证据与结果的 invocation/attempt 不一致")
                if outcome == "unknown" and execution.execution_completed_at is not None:
                    raise ItemSchemaError("未知工具结果不得补造实际停止时刻")
        else:
            raise ItemSchemaError("tool_result payload 必须是 object 或带 evidence 的 text")
        if outcome is not None and (not isinstance(outcome, str) or outcome not in _TOOL_OUTCOMES):
            raise ItemSchemaError("item-schema-incompatible: payload.tool_outcome 不是允许的 marker")
        if payload_kind != PayloadKind.TEXT and not confirmed and outcome != "unknown":
            raise ItemSchemaError("item-schema-incompatible: 未确认结果必须显式标记 tool_outcome=unknown")
        if outcome == "success" and (
            status != CanonicalItemStatus.COMPLETED.value or not confirmed
        ):
            raise ItemSchemaError("item-schema-incompatible: success 必须是 completed 且 execution_confirmed=true")
        if outcome in {"failure", "cancelled"} and status != CanonicalItemStatus.COMPLETED.value:
            raise ItemSchemaError("item-schema-incompatible: 非 completed 结果只能省略 outcome 或使用 unknown")
    elif tool_result_evidence is not None:
        raise ItemSchemaError("ToolResultEvidence 只能用于纯文本 tool_result")
    if semantic_kind == SemanticKind.ATTACHMENT:
        if not isinstance(payload, Mapping):
            raise ItemSchemaError("attachment_ref payload 必须是 object")
        _non_empty_string(payload.get("ref"), "payload.ref")
        if type(payload.get("length")) is not int or payload["length"] < 0:
            raise ItemSchemaError("payload.length 必须是非负整数")
        _non_empty_string(payload.get("hash"), "payload.hash")
    if semantic_kind == SemanticKind.COMPACTION_SUMMARY:
        if not isinstance(payload, Mapping):
            raise ItemSchemaError("compaction_summary payload 必须是 object")
        _non_empty_string(payload.get("summary_id"), "payload.summary_id")
        _non_empty_string(payload.get("view_revision"), "payload.view_revision")
        summary = payload.get("summary")
        if isinstance(summary, Mapping):
            if (set(summary) != {"codec", "prefix", "suffix", "execution_id", "model_call_id", "output_refs"}
                    or summary["codec"] != "concat_html_text_v1"):
                raise ItemSchemaError("摘要引用的字段或正文编码非法")
            for name in ("prefix", "suffix", "execution_id", "model_call_id"):
                _non_empty_string(summary[name], f"payload.summary.{name}")
        else:
            # 1.0.23 Insiders 的历史摘要只有冻结包装，不能从混合来源推断派生输出。
            _non_empty_string(summary, "payload.summary")


@dataclass(frozen=True, slots=True)
class ProducerRef:
    producer_kind: str
    producer_id: str
    invocation_id: str | None = None
    source_version: str | None = None
    source_hash: str | None = None

    def __post_init__(self) -> None:
        validate_producer_ref(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "producer_kind": self.producer_kind,
            "producer_id": self.producer_id,
        }
        for name in ("invocation_id", "source_version", "source_hash"):
            value = getattr(self, name)
            if value is not None:
                result[name] = value
        return result


CANONICAL_ITEM_FORMAT_VERSION: Annotated[
    int,
    "backyard.version:rollout.canonical-jsonl",
    "backyard.contract-files:/app/services/infrastructure/rollout_context/storage/serialization.py",
] = 5


def requires_item_hash(semantic_kind: str, payload: object) -> bool:
    """受保护的任务回传需要核对原始展示正文，普通历史只绑定身份和位置。"""
    if semantic_kind != SemanticKind.RUNTIME_NOTICE or not isinstance(payload, Mapping):
        return False
    display = payload.get("display_part")
    return isinstance(display, Mapping) and display.get("kind") == "generated_session_result"


@dataclass(frozen=True, slots=True)
class CanonicalItemRecord:
    # canonical Item 只使用当前格式。
    format_version: int
    record_type: str
    # 物理追加序号只描述日志顺序，不决定模型 selection 顺序。
    item_sequence: int
    # 不可变 item 身份；与消息、模型调用、工具调用 ID 分域保存。
    item_id: str
    # 业务语义与正文形态分别决定兼容矩阵，不能互相推断。
    semantic_kind: str
    payload_kind: str
    # item 的终态完成事实；不是 execution/model-call 的控制 outcome。
    status: str
    # 唯一正文产生者；其它来源影响通过 provenance_relations 表达。
    producer_ref: Mapping[str, object]
    # 正文由历史接纳时冻结。仅独立的任务回传合同要求 JCS 摘要。
    payload: object
    content_hash: str | None
    payload_length: int = field(init=False, repr=False, compare=False)
    # 不可变源 item 创建事实；create 缺省取当前 UTC，显式值原样保留，不是本次提交/投影更新时间。
    created_at: str
    # 未知扩展保留版本与 value；禁止由它控制归属、去重、工具确认或恢复。
    extensions: Mapping[str, object]
    # 真实用户 Turn 归属可空；内部执行不得补造 Turn。
    turn_id: str | None = None
    # 区分用户根、Turn 成员与待应用内部来源，不按物理邻接推断。
    turn_scope: str | None = None
    # writer 赋予的消息/ModelCall 关联标识；相等不证明存在可投影多成员组。
    message_group_id: str | None = None
    # 已知目标协议角色；不能替代 semantic_kind 或 producer 身份。
    wire_role: str | None = None
    # 显式 size/ordinal/content_form 定义完整有序投影组；无 manifest 按单项投影。
    projection_group: ProjectionGroup | None = None
    # checkpoint/stream 身份可空；不可从 item ID、正文或 extension 补造。
    projection_identity: ItemProjectionIdentity | None = None
    # 纯文本工具结果必须有 evidence，结构化结果由 payload 独占。
    tool_result_evidence: ToolResultEvidence | None = None
    # 语义 source revision/可见性/保护可空；不存在时使用 canonical 自身身份。
    source_manifest: ItemSourceManifest | None = None
    # 已提交替换与导入/fork 来源；canonical 关系索引只镜像这份 typed 关系。
    provenance_relations: tuple[ItemProvenanceRelation, ...] = ()

    # 仅当前读取期间持有。JSONL、目录、引用长度始终基于原始载荷。
    resolved_summary: str | None = field(default=None, repr=False, compare=False)

    @property
    def summary_text(self) -> str:
        if self.semantic_kind != SemanticKind.COMPACTION_SUMMARY:
            raise ItemSchemaError("只有压缩摘要可以读取 summary_text")
        value = self.payload["summary"]
        if isinstance(value, str):
            return value
        if self.resolved_summary is None:
            raise ItemSchemaError("压缩摘要尚未核验派生输出")
        return self.resolved_summary

    def __post_init__(self) -> None:
        for name in ("payload", "producer_ref", "extensions"):
            object.__setattr__(self, name, freeze_item_value(getattr(self, name)))
        self.validate()
        object.__setattr__(self, "payload_length", payload_content_length(self.payload_kind, self.payload))

    @classmethod
    def create(
        cls,
        *,
        item_sequence: int,
        item_id: str,
        semantic_kind: str | SemanticKind,
        payload_kind: str | PayloadKind,
        status: str | CanonicalItemStatus,
        producer_ref: Mapping[str, object] | ProducerRef,
        payload: object,
        created_at: str | None = None,
        extensions: Mapping[str, object] | None = None,
        projection_group: ProjectionGroup | None = None,
        projection_identity: ItemProjectionIdentity | None = None,
        tool_result_evidence: ToolResultEvidence | None = None,
        source_manifest: ItemSourceManifest | None = None,
        provenance_relations: tuple[ItemProvenanceRelation, ...] = (),
        turn_id: str | None = None,
        turn_scope: str | TurnScope | None = None,
        message_group_id: str | None = None,
        wire_role: str | None = None,
        resolved_summary: str | None = None,
    ) -> CanonicalItemRecord:
        semantic_value = _non_empty_string(semantic_kind, "semantic_kind")
        payload_kind_value = _non_empty_string(payload_kind, "payload_kind")
        status_value = _non_empty_string(status, "status")
        if created_at is None:
            created_at_value = datetime.now(UTC).isoformat()
        else:
            created_at_value = _non_empty_string(created_at, "created_at")
        turn_scope_value = (
            _non_empty_string(turn_scope, "turn_scope")
            if turn_scope is not None
            else None
        )
        return cls(
            format_version=CANONICAL_ITEM_FORMAT_VERSION,
            record_type="item",
            item_sequence=item_sequence,
            item_id=item_id,
            semantic_kind=semantic_value,
            payload_kind=payload_kind_value,
            status=status_value,
            producer_ref=(
                producer_ref.to_dict()
                if isinstance(producer_ref, ProducerRef)
                else producer_ref
            ),
            payload=payload,
            content_hash=content_hash(payload_kind_value, payload) if requires_item_hash(semantic_value, payload) else None,
            created_at=created_at_value,
            extensions=extensions if extensions is not None else {},
            projection_group=projection_group,
            projection_identity=projection_identity,
            tool_result_evidence=tool_result_evidence,
            source_manifest=source_manifest,
            provenance_relations=provenance_relations,
            turn_id=turn_id,
            turn_scope=turn_scope_value,
            message_group_id=message_group_id,
            wire_role=wire_role,
            resolved_summary=resolved_summary,
        )

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> CanonicalItemRecord:
        if not isinstance(value, Mapping):
            raise ItemSchemaError("CanonicalItemRecord 必须是 object")
        missing = [field_name for field_name in _CORE_FIELDS if field_name not in value]
        if missing:
            raise ItemSchemaError(f"CanonicalItemRecord 缺少字段: {','.join(missing)}")
        forbidden = sorted(
            set(value) & {"id", "content", "message", "sequence", "role", "status_text"}
        )
        if forbidden:
            raise FormatDispatchError(
                "CanonicalItemRecord 禁止 legacy message envelope 字段: "
                + ",".join(forbidden)
            )
        unknown = sorted(set(value) - set(_CORE_FIELDS) - _OPTIONAL_FIELDS)
        if unknown:
            raise ItemSchemaError(
                "CanonicalItemRecord 含未知字段: " + ",".join(unknown)
            )
        if "content_hash" in value and value["content_hash"] is None:
            raise ItemSchemaError("无独立摘要的 Item 必须省略 content_hash")
        return cls(
            format_version=value["format_version"],
            record_type=value["record_type"],
            item_sequence=value["item_sequence"],
            item_id=value["item_id"],
            semantic_kind=value["semantic_kind"],
            payload_kind=value["payload_kind"],
            status=value["status"],
            producer_ref=value["producer_ref"],
            payload=value["payload"],
            content_hash=value.get("content_hash"),
            created_at=value["created_at"],
            extensions=value["extensions"],
            projection_group=ProjectionGroup.from_dict(value["projection_group"]) if value.get("projection_group") is not None else None,
            projection_identity=ItemProjectionIdentity.from_dict(value["projection_identity"]) if value.get("projection_identity") is not None else None,
            tool_result_evidence=ToolResultEvidence.from_dict(value["tool_result_evidence"]) if value.get("tool_result_evidence") is not None else None,
            source_manifest=ItemSourceManifest.from_dict(value["source_manifest"]) if value.get("source_manifest") is not None else None,
            provenance_relations=cls._parse_relations(value.get("provenance_relations", [])),
            turn_id=value.get("turn_id"),
            turn_scope=value.get("turn_scope"),
            message_group_id=value.get("message_group_id"),
            wire_role=value.get("wire_role"),
        )

    @staticmethod
    def _parse_relations(value: object) -> tuple[ItemProvenanceRelation, ...]:
        if not isinstance(value, list):
            raise ItemSchemaError("provenance_relations 必须是有序 array")
        return tuple(ItemProvenanceRelation.from_dict(entry) for entry in value)

    @property
    def tool_call_id(self) -> str | None:
        """派生目录索引；真实身份只来自 typed evidence 或工具 payload。"""
        if self.tool_result_evidence is not None:
            return self.tool_result_evidence.tool_call_id
        if self.semantic_kind not in {SemanticKind.TOOL_CALL, SemanticKind.TOOL_RESULT} or not isinstance(self.payload, Mapping):
            return None
        call_id = self.payload.get("tool_call_id")
        if isinstance(call_id, str):
            return call_id
        calls = self.payload.get("tool_calls")
        if isinstance(calls, list) and len(calls) == 1:
            return calls[0]["id"]
        return None

    @property
    def source_revision(self) -> str | None:
        return self.source_manifest.source_revision if self.source_manifest is not None else None

    def projection_manifest(self) -> dict[str, object]:
        """SQLite 只保存无正文 typed 投影/关系镜像，由 JSONL 逐字段核对。"""
        return ItemProjectionManifest(
            self.projection_group, self.projection_identity, self.tool_result_evidence,
            self.source_manifest, self.provenance_relations, self.extensions,
            self.tool_execution,
            self.payload.get("tool_outcome")
            if self.semantic_kind == SemanticKind.TOOL_RESULT and isinstance(self.payload, Mapping) else None,
            self.output_block_type,
            self.payload.get("tool_ui")
            if self.semantic_kind == SemanticKind.TOOL_RESULT and isinstance(self.payload, Mapping) else None,
        ).to_dict()

    @property
    def output_block_type(self) -> str | None:
        """摘要只镜像非文本输出的类型，媒体及扩展正文仍归原 payload。"""
        if self.semantic_kind != SemanticKind.ASSISTANT_OUTPUT:
            return None
        content = self.payload
        if isinstance(content, Mapping) and "content" in content:
            content = content["content"]
        if isinstance(content, (list, tuple)) and len(content) == 1:
            content = content[0]
        if isinstance(content, Mapping):
            block_type = content.get("type")
            if isinstance(block_type, str) and block_type not in {"text", "output_text", "refusal"}:
                return block_type
        return None

    @property
    def has_read_file_image(self) -> bool:
        """成功的文件读取结果只投影图片存在性，图片正文留在原 Item。"""
        payload = self.payload
        if (self.semantic_kind != SemanticKind.TOOL_RESULT or self.status != "completed"
                or not isinstance(payload, Mapping) or payload.get("name") != "read_file"
                or payload.get("tool_outcome") != "success"):
            return False
        content = payload.get("content")
        return isinstance(content, (list, tuple)) and any(
            isinstance(block, Mapping) and block.get("type") == "image"
            and isinstance(block.get("base64"), str) and bool(block["base64"])
            for block in content
        )

    @property
    def tool_execution(self) -> ToolExecutionEvidence | None:
        """结果正文是执行证据的唯一事实源；catalog 仅镜像有界安全字段。"""
        if self.semantic_kind == SemanticKind.TOOL_RESULT and isinstance(self.payload, Mapping):
            value = self.payload.get("tool_execution")
            if value is not None:
                return ToolExecutionEvidence.from_dict(value)
        return None

    def validate(self) -> None:
        if type(self.format_version) is not int or self.format_version != CANONICAL_ITEM_FORMAT_VERSION:
            raise FormatDispatchError(f"CanonicalItemRecord 必须是 v{CANONICAL_ITEM_FORMAT_VERSION} item envelope")
        if type(self.record_type) is not str or self.record_type != "item":
            raise FormatDispatchError("CanonicalItemRecord.record_type 必须为 item")
        if not isinstance(self.item_sequence, int) or isinstance(
            self.item_sequence, bool
        ):
            raise ItemSchemaError("item_sequence 必须是整数")
        if self.item_sequence <= 0:
            raise ItemSchemaError("item_sequence 必须大于 0")
        _non_empty_string(self.item_id, "item_id")
        semantic = _non_empty_string(self.semantic_kind, "semantic_kind")
        payload_type = _non_empty_string(self.payload_kind, "payload_kind")
        status = _non_empty_string(self.status, "status")
        validate_item_compatibility(semantic, payload_type, status)
        producer = _validate_producer(self.producer_ref)
        validate_extensions(self.extensions)
        for name, expected_type in (
            ("projection_group", ProjectionGroup),
            ("projection_identity", ItemProjectionIdentity),
            ("tool_result_evidence", ToolResultEvidence),
            ("source_manifest", ItemSourceManifest),
        ):
            value = getattr(self, name)
            if value is not None and not isinstance(value, expected_type):
                raise ItemSchemaError(f"{name} 必须是 typed {expected_type.__name__}")
        if self.projection_group is not None and self.message_group_id is None:
            raise ItemSchemaError("projection_group 必须绑定显式 message_group_id")
        if not isinstance(self.provenance_relations, tuple) or not all(
            isinstance(entry, ItemProvenanceRelation) for entry in self.provenance_relations
        ):
            raise ItemSchemaError("provenance_relations 必须是 typed tuple")
        relation_keys = [canonical_json_bytes(entry.to_dict()) for entry in self.provenance_relations]
        if len(relation_keys) != len(set(relation_keys)):
            raise ItemSchemaError("provenance_relations 不得重复")
        _validate_payload(semantic, payload_type, status, self.payload, self.tool_result_evidence, self.extensions)
        if semantic == SemanticKind.COMPACTION_SUMMARY and isinstance(self.payload["summary"], Mapping):
            from app.domain.itemized.compaction import summary_output_refs

            if self.wire_role != "user" or status != CanonicalItemStatus.COMPLETED:
                raise ItemSchemaError("正式摘要必须是已完成的内部 user 消息")
            summary_output_refs(self)
        elif self.resolved_summary is not None:
            raise ItemSchemaError("只有引用型摘要可携带已解析正文")
        if requires_item_hash(semantic, self.payload):
            if self.content_hash != content_hash(payload_type, self.payload):
                raise ItemSchemaError("content_hash 与任务回传正文不一致")
        elif self.content_hash is not None:
            raise ItemSchemaError("普通 Item 不允许携带 content_hash")
        _non_empty_string(self.created_at, "created_at")
        if self.turn_scope is not None and self.turn_scope not in {
            value.value for value in TurnScope
        }:
            raise ItemSchemaError(f"未知 turn_scope: {self.turn_scope}")
        for field_name in ("turn_id", "message_group_id", "wire_role"):
            field_value = getattr(self, field_name)
            if field_value is not None:
                _non_empty_string(field_value, field_name)
        if self.turn_scope == TurnScope.TURN_ROOT:
            if self.turn_id is None or semantic not in {SemanticKind.USER_INPUT, SemanticKind.TASK_INPUT}:
                raise ItemSchemaError("turn_root 必须是带 turn_id 的用户或任务输入")
            if producer.get("producer_kind") != ("user" if semantic == SemanticKind.USER_INPUT else "runtime"):
                raise ItemSchemaError("turn_root 来源与语义类别不一致")
        elif self.turn_scope == TurnScope.TURN_MEMBER:
            if self.turn_id is None:
                raise ItemSchemaError("turn_member 必须带 turn_id")
        elif (
            self.turn_scope in {TurnScope.AMBIENT, TurnScope.PENDING_NEXT_TURN}
            and self.turn_id is not None
        ):
            raise ItemSchemaError("ambient/pending_next_turn 不得带 turn_id")
        if self.turn_id is not None and self.turn_scope not in {
            TurnScope.TURN_ROOT,
            TurnScope.TURN_MEMBER,
        }:
            raise ItemSchemaError("带 turn_id 的 item 必须是 root/member")
        if semantic == SemanticKind.RUNTIME_NOTICE:
            if self.turn_scope == TurnScope.TURN_MEMBER:
                if self.wire_role != "user" or producer.get("producer_kind") != "runtime":
                    raise ItemSchemaError("Turn 内补充通知必须由 runtime 提供 user 协议输入")
            elif self.turn_scope not in {TurnScope.AMBIENT, TurnScope.PENDING_NEXT_TURN}:
                raise ItemSchemaError("runtime_notice 必须绑定现有 Turn 或作为 ambient/pending_next_turn 通知")
        if semantic == SemanticKind.TASK_INPUT and (self.turn_scope != TurnScope.TURN_ROOT or self.wire_role != "user"):
            raise ItemSchemaError("task_input 必须是提供给模型的 Turn 根")
        if (
            semantic != SemanticKind.TOOL_RESULT
            and isinstance(self.payload, Mapping)
            and "tool_outcome" in self.payload
        ):
            raise ItemSchemaError("item-schema-incompatible: tool_outcome 只能出现在 tool_result payload")
        del producer

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "format_version": self.format_version,
            "record_type": self.record_type,
            "item_sequence": self.item_sequence,
            "item_id": self.item_id,
            "semantic_kind": self.semantic_kind,
            "payload_kind": self.payload_kind,
            "status": self.status,
            "producer_ref": copy_json_value(self.producer_ref),
            "payload": copy_json_value(self.payload),
            "created_at": self.created_at,
            "extensions": copy_json_value(self.extensions),
        }
        for field_name in ("content_hash", "turn_id", "turn_scope", "message_group_id", "wire_role"):
            value = getattr(self, field_name)
            if value is not None:
                result[field_name] = value
        for name in ("projection_group", "projection_identity", "tool_result_evidence", "source_manifest"):
            value = getattr(self, name)
            if value is not None:
                result[name] = value.to_dict()
        if self.provenance_relations:
            result["provenance_relations"] = [entry.to_dict() for entry in self.provenance_relations]
        return result


__all__ = [
    "CanonicalItemRecord",
    "InternalDisplayPart",
    "InternalDisplayProvenance",
    "ItemProjectionIdentity",
    "ItemProvenanceRelation",
    "ItemSourceManifest",
    "ProducerRef",
    "ProjectionGroup",
    "RuntimeNoticePayload",
    "ToolResultEvidence",
]
