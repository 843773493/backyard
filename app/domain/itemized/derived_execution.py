"""派生任务的冻结输入；正文由原 rollout detail owner 保存。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.identifier import validate_gateway_id
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import copy_json_value, validate_hash_token
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.plans.contributions import ContextContribution
from app.domain.itemized.serde.registry import (
    parse_contribution,
    parse_frozen_context_ref,
)
from app.domain.itemized.validation import _non_empty_string


@dataclass(frozen=True, slots=True)
class DerivedUsage:
    execution_id: str
    job_id: str
    started_at: datetime
    tokens: int


class DerivedTextField(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=64)
    item_id: str = Field(min_length=1, max_length=256)
    text: str = Field(min_length=1, max_length=256 * 1024)


COMPOSER_PREDICTION_DRAFT_BYTES = 4096
# JSON 控制字符最多用六字节转义，另给身份和结构留空间。
COMPOSER_PREDICTION_BODY_BYTES = COMPOSER_PREDICTION_DRAFT_BYTES * 6 + 512


@dataclass(frozen=True, slots=True)
class ComposerPredictionHistoryPolicy:
    history_tokens: int = 16_384
    user_tokens: int = 1024
    user_messages: int = 20

    @staticmethod
    def encode(value: object) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def wire_bytes(cls, value: str) -> int:
        # 历史本身是 JSON，作为一条消息的 content 在协议上再转义一次。
        return len(cls.encode(value).encode("utf-8"))


DEFAULT_COMPOSER_PREDICTION_HISTORY = ComposerPredictionHistoryPolicy()


@dataclass(frozen=True, slots=True)
class ComposerPredictionSource:
    """当前选集中的有界预测资料，只在受理请求内存中使用。"""

    view_id: str
    last_included_ordinal: int
    fields: tuple[DerivedTextField, ...]

    def render(self) -> str:
        return ComposerPredictionHistoryPolicy.encode([[field.name, field.text] for field in self.fields])


class BoundedDerivedText(BaseModel):
    """原历史 owner 已经取出的正文；引用仅用于标明来源，不授权再次读正文。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    view_id: str | None = Field(default=None, min_length=1)
    last_included_ordinal: int | None = Field(default=None, ge=0)
    fields: Annotated[tuple[DerivedTextField, ...], Field(min_length=1, max_length=64)]

    @model_validator(mode="after")
    def _validate_fields(self) -> BoundedDerivedText:
        if (self.view_id is None) != (self.last_included_ordinal is None):
            raise ValueError("本地派生来源需要同时提供原 view 和序号")
        byte_limit = 256 * 1024 if self.view_id is None else 7168
        if (len({field.name for field in self.fields}) != len(self.fields)
                or sum(len(field.text.encode("utf-8")) for field in self.fields) > byte_limit):
            raise ValueError("派生文本字段重复或正文超出限额")
        return self


class NamingAdoption(BaseModel):
    """自动标题原目标的 CAS 凭据；不保存正文或模板。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    expected_revision: int = Field(ge=1)
    expected_title: str
    creation_key: str | None = None
    target_kind: Literal["session", "child_thread"] = "session"


@dataclass(frozen=True, slots=True)
class FrozenDerivedInput:
    task_id: str
    plan_id: str
    session_id: str
    thread_id: str
    checkpoint_ns: str
    source_view_id: str
    source_assembly_id: str | None
    refs: tuple[ContextRef, ...]
    instruction: str
    allowed_tool_ids: tuple[str, ...]
    deadline: datetime
    max_model_calls: int
    submission_hash: str
    model_plan: Mapping[str, object]
    initial_sources: tuple[ContextContribution, ...] = ()
    summary_result_ref: DetailRef | None = None
    gateway_id: str | None = None
    initial_tool_set: ToolSetSnapshot | None = None
    bounded_text: BoundedDerivedText | None = None

    def __post_init__(self) -> None:
        for name in ("task_id", "plan_id", "session_id", "thread_id", "source_view_id", "instruction"):
            _non_empty_string(getattr(self, name), f"FrozenDerivedInput.{name}")
        if not isinstance(self.checkpoint_ns, str):
            raise TypeError("派生 namespace 必须是字符串")
        if self.source_assembly_id is not None:
            _non_empty_string(self.source_assembly_id, "source_assembly_id")
        if any(not isinstance(ref, ContextRef) or ref.ref_type != "canonical_item" for ref in self.refs):
            raise ValueError("派生来源必须使用 canonical 引用")
        if not self.refs and (self.source_assembly_id is not None or self.summary_result_ref is not None):
            raise ValueError("空派生前缀不能继承已有封存或摘要")
        if len({(ref.session_id, ref.thread_id, ref.ref_id) for ref in self.refs}) != len(self.refs):
            raise ValueError("派生来源不得重复")
        if any(not isinstance(tool, str) or not tool for tool in self.allowed_tool_ids) or len(set(self.allowed_tool_ids)) != len(self.allowed_tool_ids):
            raise ValueError("派生允许工具必须是唯一的稳定 ID")
        if self.deadline.tzinfo is None:
            raise ValueError("派生期限必须是带时区的绝对时间")
        if type(self.max_model_calls) is not int or self.max_model_calls < 1:
            raise ValueError("派生必须声明正整数调用上限")
        validate_hash_token(self.submission_hash, "submission_hash")
        if any(not isinstance(source, ContextContribution) or source.contribution_kind != "prompt" for source in self.initial_sources):
            raise ValueError("派生初始来源必须是原配置 producer 的完整 prompt")
        if self.source_assembly_id is not None and self.initial_sources:
            raise ValueError("派生来源已有 seal 时不得再次构造配置 root")
        if self.summary_result_ref is not None:
            self.summary_result_ref.require_owner(self.session_id, self.thread_id)
        if self.gateway_id is not None:
            validate_gateway_id(self.gateway_id)
        if self.initial_tool_set is not None and not isinstance(self.initial_tool_set, ToolSetSnapshot):
            raise TypeError("派生初始工具必须是原 ToolSetSnapshot")
        if self.source_assembly_id is not None and self.initial_tool_set is not None:
            raise ValueError("派生来源已有 seal 时不得重新冻结工具 schema")
        if self.initial_tool_set is not None and set(self.initial_tool_set.tool_names) - set(self.allowed_tool_ids):
            raise ValueError("派生初始可见工具必须属于首次允许列表")
        if self.bounded_text is not None and (
            self.bounded_text.view_id not in {None, self.source_view_id} or self.refs or self.initial_sources
            or self.initial_tool_set is not None or self.allowed_tool_ids
        ):
            raise ValueError("有界文本不能与历史来源或工具混合")
        object.__setattr__(self, "model_plan", copy_json_value(dict(self.model_plan)))

    def to_dict(self) -> dict[str, object]:
        return {
            "format_version": 2, "task_id": self.task_id, "plan_id": self.plan_id,
            "session_id": self.session_id, "thread_id": self.thread_id, "checkpoint_ns": self.checkpoint_ns,
            "source_view_id": self.source_view_id, "source_assembly_id": self.source_assembly_id,
            "refs": [ref.to_dict() for ref in self.refs], "instruction": self.instruction,
            "allowed_tool_ids": list(self.allowed_tool_ids), "deadline": self.deadline.isoformat(),
            "max_model_calls": self.max_model_calls, "submission_hash": self.submission_hash,
            "model_plan": copy_json_value(dict(self.model_plan)),
            "initial_sources": [source.to_dict() for source in self.initial_sources],
            "summary_result_ref": None if self.summary_result_ref is None else self.summary_result_ref.to_dict(),
            "gateway_id": self.gateway_id,
            **({"bounded_text": self.bounded_text.model_dump(mode="json")} if self.bounded_text is not None else {}),
            "initial_tool_set": None if self.initial_tool_set is None else {
                "selection_revision": self.initial_tool_set.selection_revision,
                "tools": [next(tool for tool in self.initial_tool_set.tools
                               if tool.get("function", tool).get("name") == name) for name in self.initial_tool_set.wire_tool_order],
                "policy_keys": list(self.initial_tool_set.policy_keys), "policy_version": self.initial_tool_set.policy_version,
            },
        }

    @classmethod
    def from_dict(cls, value: object) -> FrozenDerivedInput:
        fields = {"format_version", "task_id", "plan_id", "session_id", "thread_id", "checkpoint_ns",
                  "source_view_id", "source_assembly_id", "refs", "instruction", "allowed_tool_ids",
                  "deadline", "max_model_calls", "submission_hash", "model_plan", "initial_sources", "summary_result_ref", "gateway_id", "initial_tool_set"}
        if not isinstance(value, Mapping) or set(value) - {"bounded_text"} != fields or type(value["format_version"]) is not int or value["format_version"] != 2:
            raise ValueError("派生冻结输入格式不受支持")
        if any(not isinstance(value[name], list) for name in ("refs", "allowed_tool_ids", "initial_sources")):
            raise TypeError("派生冻结输入的引用和允许工具必须是 array")
        if not isinstance(value["deadline"], str):
            raise TypeError("派生冻结输入的期限必须是 ISO 时间字符串")
        return cls(**{key: item for key, item in value.items()
                      if key not in {"format_version", "refs", "allowed_tool_ids", "deadline", "initial_sources", "summary_result_ref", "initial_tool_set", "bounded_text"}},
                   bounded_text=BoundedDerivedText.model_validate(value["bounded_text"]) if "bounded_text" in value else None,
                   initial_tool_set=None if value["initial_tool_set"] is None else ToolSetSnapshot(**value["initial_tool_set"]),
                   refs=tuple(parse_frozen_context_ref(ref) for ref in value["refs"]),
                   initial_sources=tuple(parse_contribution(source, sealed=False) for source in value["initial_sources"]),
                   summary_result_ref=None if value["summary_result_ref"] is None else DetailRef.from_dict(value["summary_result_ref"]),
                   allowed_tool_ids=tuple(value["allowed_tool_ids"]), deadline=datetime.fromisoformat(value["deadline"]))
