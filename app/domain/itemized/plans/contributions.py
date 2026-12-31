"""request-only 贡献值对象、来源绑定与 selection 解析规则。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields

from app.domain.itemized.enums import (
    BaseDeltaRole,
    DetailProtection,
    ReplacementPolicy,
    SelectionRole,
)
from app.domain.itemized.epoch.root_compilation import RootPlacement
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    contribution_content_hash_and_length,
    copy_json_value,
    validate_hash_token,
)
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import (
    ContextRef,
)
from app.domain.itemized.schema import validate_extensions
from app.domain.itemized.selection import ContextSelectionEntry
from app.domain.itemized.validation import _non_empty_string

_SOURCE_BINDING_FIELDS = frozenset(
    {"source_ref", "overlay_ref", "overlay_id", "overlay_role", "source_overlay_epoch", "summary_result_ref", "rendered_revision"}
)
_CONTRIBUTION_BINDING_MANIFEST_FIELDS = frozenset(
    {"root_placement", "source_binding", "extensions"}
)
_BASE_DELTA_ROLE_VALUES = frozenset(role.value for role in BaseDeltaRole)
_DETAIL_PROTECTION_VALUES = frozenset(protection.value for protection in DetailProtection)
_SELECTION_ROLE_VALUES = frozenset(role.value for role in SelectionRole)
_REPLACEMENT_POLICY_VALUES = frozenset(policy.value for policy in ReplacementPolicy)


@dataclass(frozen=True, slots=True)
class SourceBinding:
    """producer 声明的来源身份；selection 与顺序仍归封存 plan。"""

    # 普通来源 alias 可空；禁止 reader 从正文或 extension 推导。
    source_ref: str | None = None
    # overlay alias、身份、role 和 epoch 必须同时出现，只绑定一个 epoch。
    overlay_ref: str | None = None
    overlay_id: str | None = None
    overlay_role: str = BaseDeltaRole.NONE
    source_overlay_epoch: int | None = None
    # 合并摘要沿原 contribution 保存直接结果依赖，供冷读、fork 与清理使用。
    summary_result_ref: DetailRef | None = None
    # 原 owner 的版本可能包含投影以外的事实，单独绑定本次真正采用的完整正文。
    rendered_revision: str | None = None

    def __post_init__(self) -> None:
        if self.rendered_revision is not None:
            validate_hash_token(self.rendered_revision, "SourceBinding.rendered_revision")
            if self.source_ref is None:
                raise ItemSchemaError("冻结正文缺少来源身份")
        if self.summary_result_ref is not None and not isinstance(self.summary_result_ref, DetailRef):
            raise ItemSchemaError("SourceBinding.summary_result_ref 必须是 typed DetailRef")
        for name in ("source_ref", "overlay_ref", "overlay_id"):
            value = getattr(self, name)
            if value is not None:
                _non_empty_string(value, f"SourceBinding.{name}")
        if not isinstance(self.overlay_role, str) or self.overlay_role not in _BASE_DELTA_ROLE_VALUES:
            raise ItemSchemaError("SourceBinding.overlay_role 必须是 none|base|delta")
        if self.overlay_role == BaseDeltaRole.NONE:
            if any(value is not None for value in (
                self.overlay_ref, self.overlay_id, self.source_overlay_epoch
            )):
                raise ItemSchemaError("非 overlay SourceBinding 不得携带 overlay 字段")
        elif (
            self.source_ref is None or self.overlay_ref is None or self.overlay_id is None
            or type(self.source_overlay_epoch) is not int or self.source_overlay_epoch < 0
        ):
            raise ItemSchemaError("overlay SourceBinding 缺少显式 alias/id/epoch")

    @classmethod
    def from_dict(cls, value: object) -> SourceBinding:
        if not isinstance(value, Mapping):
            raise ItemSchemaError("SourceBinding 必须是 object")
        if not value.keys() <= _SOURCE_BINDING_FIELDS or "overlay_role" not in value:
            raise ItemSchemaError("SourceBinding 缺少 overlay_role 或含未知字段")
        fields = dict(value)
        if fields.get("summary_result_ref") is not None:
            fields["summary_result_ref"] = DetailRef.from_dict(fields["summary_result_ref"])
        return cls(**fields)

    def to_dict(self) -> dict[str, object]:
        result = {name: value for name in (
            "source_ref", "overlay_ref", "overlay_id", "overlay_role", "source_overlay_epoch", "rendered_revision"
        ) if (value := getattr(self, name)) is not None}
        if self.summary_result_ref is not None:
            result["summary_result_ref"] = self.summary_result_ref.to_dict()
        return result


@dataclass(frozen=True, slots=True)
class ContextContribution:
    # owner-thread registry 内稳定的贡献 slot 身份，不是 assembly 顺序。
    contribution_id: str
    # 来源类别与已经接受的语义 revision；不在请求期重新读取来源。
    source_kind: str
    source_revision: str
    # 规范正文的内容摘要；与正文长度共同验证封存来源。
    content_hash: str | None = None
    # 贡献本体始终 request-only，不得混入 canonical item 或 ToolSet registry。
    request_only: bool = True
    # 非决策扩展仅用于审计/展示，不参与选择、替换、归组或恢复。
    extensions: Mapping[str, object] = field(default_factory=dict)
    # 可空代表无 alias；overlay 必须由 producer 完整声明。
    source_binding: SourceBinding | None = None
    # 贡献正文的闭合语义类别，决定 hash 域与 overlay 校验。
    contribution_kind: str = "prompt"
    # producer 提供的冻结正文；封存后由 detail owner 保存和恢复。
    body: object | None = None
    # 正文的逻辑长度，不复用 JSONL 行长度或 detail 文件字节数。
    content_length: int | None = None
    # 展示可见性与正文保护等级分别校验，不从扩展推断。
    visibility: str = "internal"
    protection: str = "public"
    # draft registry 中为空；只有 sealed selection 绑定实际 assembly。
    assembly_id: str | None = None
    # 同一 assembly 内贡献顺序；不复用 registry 的 source_ordinal。
    contribution_ordinal: int | None = None
    # source_ordinal 是 itemized registry（SQLite context_contributions 列）
    # 分配的稳定 slot 序号；producer、CSM、watch reaction 和 ledger 都不得
    # 从事件顺序、内存计数或 metadata/extensions 补造。sealed assembly 使用
    # contribution_ordinal，本字段归 None。
    source_ordinal: int | None = None
    # root_placement 是 source owner 显式声明的根资格（E1 合同）。默认
    # tail_only 对齐规范“默认外部内容与未受信指引恒为 tail_only”；只有
    # root producer（如 sealed system slot）显式声明 root_eligible。
    root_placement: RootPlacement = "tail_only"
    # selection_role 决定该 contribution 是否允许作为独立候选进入 selection：
    # direct 仍需 selection authority 显式选入，backing_only 只能作为其它显式
    # selection ref 的 source backing，不得自行占一个 plan_ordinal。它参与
    # 「选择」决策，因此必须是 typed core 字段，不能由自由 metadata/extensions
    # 的同名 key（含旧 selection_only flag）承载。默认 direct 与迁移前语义一致。
    selection_role: SelectionRole = SelectionRole.DIRECT
    # replacement_policy 决定同一 owner slot 的未封存 registry 记录能否被新
    # revision 原位覆盖：只有显式 replaceable 且 revision/CAS 匹配才可替换，
    # 已提交 contribution/selection/JSONL 永远不原地更新。它参与「替换 / 安全
    # 判定」，因此必须是 typed core 字段，不能由自由 metadata/extensions 的同名
    # key（含旧 replaceable_source flag）承载。默认 immutable 与迁移前语义一致。
    replacement_policy: ReplacementPolicy = ReplacementPolicy.IMMUTABLE
    _body_snapshot: object = field(default=None, init=False, repr=False, compare=False)
    _extensions_snapshot: object = field(default=None, init=False, repr=False, compare=False)

    @property
    def is_tool_receipt(self) -> bool:
        return self.contribution_kind in {"fork_tool_receipt", "history_tool_receipt"}

    def tool_receipt_call_id(self, body: object) -> str:
        """草稿和精确冷读按同一证据类型验证工具回执。"""
        required = {"call_item_id"}
        if self.contribution_kind == "history_tool_receipt":
            interrupted = isinstance(body, Mapping) and body.get("outcome") in {"interrupted", "not_executed", "not_started"}
            required.update(("terminal_commit_id" if interrupted else "result_item_id", "outcome"))
            if isinstance(body, Mapping) and "wait_result" in body and body.get("outcome") in {"interrupted", "success"}:
                required.update(("operation_id", "wait_result"))
        if (not self.is_tool_receipt or not isinstance(body, Mapping) or set(body) != required
                or any(not isinstance(value, str) or not value for value in body.values())
                or body.get("outcome") not in {None, "success", "failure", "cancelled", "unknown", "interrupted", "not_executed", "not_started"}):
            raise ItemSchemaError("工具回执必须引用冻结的工具声明与对应结果证据")
        return body["call_item_id"]

    def __getattribute__(self, name: str) -> object:
        if name in {"body", "extensions"}:
            carrier_name = "_body_snapshot" if name == "body" else "_extensions_snapshot"
            try:
                carrier = object.__getattribute__(self, carrier_name)
            except AttributeError:
                carrier = None
            if carrier is not None:
                return copy_json_value(carrier)
        return object.__getattribute__(self, name)

    def __post_init__(self) -> None:
        for name in ("contribution_id", "source_kind", "source_revision"):
            _non_empty_string(getattr(self, name), f"ContextContribution.{name}")
        if not isinstance(self.contribution_kind, str) or self.contribution_kind not in {
            "prompt",
            "overlay_base",
            "overlay_delta",
            "notice",
            "csm_protocol_update",
            "model_message",
            "fork_tool_receipt",
            "history_tool_receipt",
        }:
            raise ItemSchemaError(
                f"contribution-kind-unsupported: 不支持的 ContextContribution.contribution_kind: {self.contribution_kind}"
            )
        if self.request_only is not True:
            raise ItemSchemaError(
                "ContextContribution.request_only 必须为 true；工具定义使用 ToolSetRef"
            )
        if not isinstance(self.visibility, str) or self.visibility not in {
            "public",
            "internal",
            "private",
        }:
            raise ItemSchemaError(
                f"未知 ContextContribution.visibility: {self.visibility}"
            )
        if not isinstance(self.protection, str) or self.protection not in _DETAIL_PROTECTION_VALUES:
            raise ItemSchemaError(
                f"未知 ContextContribution.protection: {self.protection}"
            )
        if self.source_kind == "tool_set":
            raise ItemSchemaError("tool_set 只能通过 ToolSetSnapshot/ToolSetRef 表达")
        if self.root_placement not in ("root_eligible", "tail_only"):
            raise ItemSchemaError(
                f"未知 ContextContribution.root_placement: {self.root_placement!r}；"
                "root 资格只能由 owner 显式声明为 root_eligible|tail_only"
            )
        if self.selection_role not in _SELECTION_ROLE_VALUES:
            raise ItemSchemaError(
                f"未知 ContextContribution.selection_role: {self.selection_role!r}；"
                "closed set 只有 direct|backing_only"
            )
        if self.replacement_policy not in _REPLACEMENT_POLICY_VALUES:
            raise ItemSchemaError(
                f"未知 ContextContribution.replacement_policy: {self.replacement_policy!r}；"
                "closed set 只有 immutable|replaceable"
            )
        validate_extensions(self.extensions, field="ContextContribution.extensions")
        if self.source_binding is not None and not isinstance(self.source_binding, SourceBinding):
            raise ItemSchemaError("ContextContribution.source_binding 必须是 typed SourceBinding")
        if self.source_binding is not None and self.source_binding.summary_result_ref is not None and self.contribution_kind != "model_message":
            raise ItemSchemaError("只有实际摘要消息才能绑定 summary_result_ref")
        role = self.source_binding.overlay_role if self.source_binding is not None else BaseDeltaRole.NONE
        if self.contribution_kind.startswith("overlay_"):
            if role != self.contribution_kind.removeprefix("overlay_"):
                raise ItemSchemaError("ContextContribution overlay kind 与 source binding role 不一致")
        elif role != BaseDeltaRole.NONE:
            raise ItemSchemaError("非 overlay contribution 不得绑定 overlay SourceBinding")
        if self.body is not None:
            if self.is_tool_receipt:
                self.tool_receipt_call_id(self.body)
            if self.contribution_kind == "model_message" and self.source_binding and self.source_binding.summary_result_ref is None:
                if (self.source_kind != "derived_request" or not isinstance(self.body, Mapping)
                        or set(self.body) != {"message", "model_call_id"} or not self.body["model_call_id"]
                        or not isinstance(self.body["message"], Mapping) or self.body["message"].get("type") not in {"ai", "tool"}):
                    raise ItemSchemaError("派生工具消息必须绑定原模型调用")
            elif self.contribution_kind == "model_message":
                if not isinstance(self.body, Mapping) or set(self.body) != {
                    "message", "result_ref", "dispatch_ref", "coverage",
                }:
                    raise ItemSchemaError("model_message 必须绑定精确摘要结果与 canonical coverage")
                message = self.body["message"]
                if (not isinstance(message, Mapping) or set(message) != {"type", "data"}
                    or message["type"] != "human" or not isinstance(message["data"], Mapping)
                    or not isinstance(self.body["coverage"], list) or not self.body["coverage"]):
                    raise ItemSchemaError("model_message 的角色、消息数据或 canonical coverage 非法")
                result_ref = DetailRef.from_dict(self.body["result_ref"])
                if self.source_binding is None or self.source_binding.summary_result_ref != result_ref:
                    raise ItemSchemaError("model_message 结果正文与 typed source binding 不一致")
            # 摘要与长度复用同次规范编码；不为构造校验再次遍历整份正文。
            expected_hash, expected_length = contribution_content_hash_and_length(
                self.contribution_kind, self.body,
            )
            if self.content_hash != expected_hash:
                raise ItemSchemaError("ContextContribution.content_hash 与 body 不一致")
            if self.content_length is not None and self.content_length != expected_length:
                raise ItemSchemaError("ContextContribution.content_length 与 body 不一致")
            object.__setattr__(self, "content_length", expected_length)
        if self.content_length is None:
            raise ItemSchemaError(
                "ContextContribution.content_length 必须存在，正文缺失时也必须保留 source manifest"
            )
        if (
            not isinstance(self.content_length, int)
            or isinstance(self.content_length, bool)
            or self.content_length < 0
        ):
            raise ItemSchemaError("ContextContribution.content_length 必须是非负整数")
        if self.content_hash is not None:
            validate_hash_token(self.content_hash, "ContextContribution.content_hash")
        if self.content_hash is None:
            raise ItemSchemaError('ContextContribution 必须包含 content_hash ')
        if self.contribution_ordinal is not None and (
            self.assembly_id is None
            or not isinstance(self.contribution_ordinal, int)
            or isinstance(self.contribution_ordinal, bool)
            or self.contribution_ordinal < 0
        ):
            raise ItemSchemaError(
                "contribution_ordinal 只能是 assembly scope 内的非负整数"
            )
        if self.source_ordinal is not None and (
            not isinstance(self.source_ordinal, int)
            or isinstance(self.source_ordinal, bool)
            or self.source_ordinal < 0
        ):
            raise ItemSchemaError(
                "ContextContribution.source_ordinal 只能是 registry 分配的非负整数"
            )

        body = object.__getattribute__(self, "body")
        extensions = object.__getattribute__(self, "extensions")
        canonical_json_bytes(extensions)
        object.__setattr__(
            self,
            "_body_snapshot",
            copy_json_value(body) if body is not None else None,
        )
        object.__setattr__(self, "_extensions_snapshot", copy_json_value(extensions))
        object.__setattr__(self, "body", None)
        object.__setattr__(self, "extensions", {})


    def to_dict(self, *, include_body: bool = True) -> dict[str, object]:
        """草稿与封存共享唯一字段投影；保护正文与 registry ordinal 不补写。"""
        # 无正文 manifest 和保护正文均直接省略，避免深拷贝后丢弃。
        result = {
            entry.name: None if entry.name == "body" and (
                not include_body or self.protection != DetailProtection.PUBLIC
            )
            else getattr(self, entry.name)
            for entry in fields(self)
            if entry.init
        }
        result["source_binding"] = self.source_binding.to_dict() if self.source_binding is not None else None
        if self.source_ordinal is None:
            result.pop("source_ordinal")
        return result

    def binding_manifest(self) -> dict[str, object]:
        """SQLite 镜像与封存来源共用的 typed binding 清单，永不携带 registry 序号。"""
        return {
            "root_placement": self.root_placement,
            "source_binding": self.source_binding.to_dict() if self.source_binding is not None else None,
            "extensions": dict(self.extensions),
        }


def parse_contribution_binding_manifest(value: object) -> dict[str, object]:
    """恢复唯一 typed binding 镜像；扩展不能覆盖其它 registry 核心列。"""
    if not isinstance(value, Mapping) or value.keys() != _CONTRIBUTION_BINDING_MANIFEST_FIELDS:
        raise ItemSchemaError("contribution binding manifest 字段非法")
    if not isinstance(value["root_placement"], str) or value["root_placement"] not in {"root_eligible", "tail_only"}:
        raise ItemSchemaError("contribution binding manifest 缺少有效 root_placement")
    binding = SourceBinding.from_dict(value["source_binding"]) if value["source_binding"] is not None else None
    validate_extensions(value["extensions"], field="contribution.extensions")
    return {"root_placement": value["root_placement"], "source_binding": binding.to_dict() if binding is not None else None, "extensions": dict(value["extensions"])}


class ContributionResolver:
    """同一批贡献的唯一 binding 解析器；索引只在本次计算中使用，不跨快照缓存。"""

    def __init__(self, contributions: Sequence[ContextContribution]) -> None:
        self._by_id: dict[str, ContextContribution] = {}
        self._by_source: dict[str, dict[str, ContextContribution]] = {}
        self._overlays: dict[tuple[str, str | None, str | None, str, int | None], list[ContextContribution]] = {}
        # 一次登记所有候选；普通 alias 按 contribution_id 去重，overlay 保留重复
        # 候选以拒绝歧义。不能用“先命中 ID 就返回”掩盖另一个 alias 候选。
        for contribution in contributions:
            identity = contribution.contribution_id
            self._by_id[identity] = contribution
            binding = contribution.source_binding
            if binding is None:
                continue
            if binding.source_ref is not None:
                self._by_source.setdefault(binding.source_ref, {})[identity] = contribution
            if contribution.contribution_kind in {"overlay_base", "overlay_delta"}:
                key = (contribution.contribution_kind, binding.overlay_ref, binding.source_ref,
                       binding.overlay_role, binding.source_overlay_epoch)
                self._overlays.setdefault(key, []).append(contribution)

    def __contains__(self, contribution_id: str | None) -> bool:
        return contribution_id in self._by_id

    def resolve(self, ref: ContextRef) -> ContextContribution | None:
        """只按显式 ID/alias 或 overlay 完整身份匹配，保留原缺失和歧义错误。"""
        if ref.ref_type != "request_only":
            return None
        if ref.base_delta_role in {BaseDeltaRole.BASE.value, BaseDeltaRole.DELTA.value}:
            matches = self._overlays.get((
                f"overlay_{ref.base_delta_role}", ref.ref_id, ref.source_ref,
                ref.base_delta_role, ref.source_overlay_epoch,
            ), ())
            if len(matches) > 1:
                raise ValueError(
                    "plan-order-integrity: ref 映射到多个 contribution: "
                    f"{ref.ref_id}"
                )
            if matches:
                return matches[0]
            if ref.availability == "available":
                raise ValueError(
                    "plan-order-integrity: overlay ref 缺少唯一 contribution: "
                    f"{ref.ref_id}"
                )
            return None
        aliases = self._by_source.get(ref.source_ref, {}) if ref.source_ref is not None else {}
        direct = self._by_id.get(ref.ref_id)
        if len(aliases) > 1 or (direct is not None and aliases and ref.ref_id not in aliases):
            raise ValueError(
                "plan-order-integrity: ref 映射到多个 contribution: "
                f"{ref.ref_id}"
            )
        contribution = direct if direct is not None else next(iter(aliases.values()), None)
        if contribution is not None and contribution.contribution_kind in {"overlay_base", "overlay_delta"}:
            raise ValueError(
                "plan-order-integrity: overlay contribution 必须绑定 overlay selection: "
                f"{ref.ref_id}"
            )
        return contribution


def validate_included_overlay_chain(
    selection: Sequence[ContextSelectionEntry],
    contributions: Sequence[ContextContribution],
) -> None:
    """只用 included manifest 的显式 overlay identity/revision 校验顺序。"""
    registry = {item.contribution_id: item for item in contributions}
    revisions: dict[tuple[str, int], str] = {}
    for entry in selection:
        if not entry.included or entry.base_delta_role == "none":
            continue
        contribution = registry.get(entry.contribution_id)
        if contribution is None:
            raise ItemSchemaError("plan-order-integrity: included overlay 缺少 contribution")
        overlay_id = _non_empty_string(
            contribution.source_binding.overlay_id, "overlay chain SourceBinding.overlay_id"
        )
        key = (overlay_id, entry.source_overlay_epoch)
        if entry.base_delta_role == "base":
            if key in revisions:
                raise ItemSchemaError("plan-order-integrity: overlay chain 重复 base")
            revisions[key] = entry.source_revision
        else:
            if revisions.get(key) != entry.overlay_from_revision:
                raise ItemSchemaError("plan-order-integrity: overlay delta 缺少 included base/chain")
            revisions[key] = entry.overlay_to_revision
