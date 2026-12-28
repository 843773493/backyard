"""向发送边界交付本次冻结的协议正文。只有精确重放从持久快照读取。

ContextVar 只承载本次 handler 的不可变绑定，不重建上下文、不读 storage、
不维护第二份持久账本。非 Agent 调用只能由构建方显式标注用途。
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cache
from sys import getsizeof
from typing import Literal, cast

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from app.agents.providers.wire_finalize import (
    WIRE_PROJECTOR_ID,
    WIRE_PROJECTOR_VERSION,
    ChatWireProfile,
    ResponsesWireProfile,
)
from app.core.execution_admission_context import require_current_execution_admission
from app.core.failures import mark_public_failure
from app.core.turn_execution_scope import ScopeCancelledError
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.dispatch_ref import DispatchWire, SealedContextDispatchRef
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    copy_json_value,
    freeze_item_value,
)
from app.schemas.internal_v2.session_context import SessionContextResourceDTO
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    ExecutionWrites,
    current_execution_writes,
)
from app.services.infrastructure.rollout_context.provider.target_projection import (
    EncodingAttempt,
)

ProviderInvocationPurpose = Literal["agent", "derived", "compaction", "composer_prediction", "tool_test", "model_test"]


class ProviderSourceChanged(RuntimeError):
    """已发布的来源状态使本次冻结输入失去发送资格。"""


@dataclass(slots=True)
class ProviderDelivery:
    """只在原调用的发送端和登记端之间共享，不持有正文。"""

    received: bool | None = False
    pending: bool = False
    source_changed: bool = False


@dataclass(frozen=True, slots=True)
class SealedAssemblyDispatch:
    """同一 dispatch 的私有封存值；只有读取正文时才复制对应容器。"""

    reference: SealedContextDispatchRef
    _snapshot: ContextAssemblySnapshot
    resource_refs: tuple[SessionContextResourceDTO, ...]
    _provider_params: Mapping[str, object]
    _wire_request: Mapping[str, object]
    _is_active: Callable[[], bool]
    delivery: ProviderDelivery
    _authorize_send: Callable[[], None] | None = None

    @property
    def snapshot(self) -> ContextAssemblySnapshot:
        return copy.deepcopy(self._snapshot)

    def diagnostic_resources(self, remaining: int) -> tuple[list[dict[str, object]], bool]:
        """直接从私有快照导出预算内的公开字段，无需为诊断复制整批 DTO。"""
        resources = []
        for ref in self.resource_refs:
            remaining -= 1024 + sum(getsizeof(value) for value in vars(ref).values())
            if remaining < 0:
                return resources, True
            resources.append(ref.model_dump(mode="json"))
        return resources, False

    @property
    def provider_params(self) -> Mapping[str, object]:
        return copy.deepcopy(self._provider_params)

    @property
    def callback_model_call_id(self) -> str:
        return self.reference.callback_model_call_id

_SEALED_ASSEMBLY_DISPATCH: ContextVar[SealedAssemblyDispatch | None] = ContextVar(
    "sealed_assembly_dispatch",
    default=None,
)


def is_exact_provider_replay() -> bool:
    binding = _SEALED_ASSEMBLY_DISPATCH.get()
    return binding is not None and binding.reference.request_hash is not None


@dataclass(slots=True)
class _PredictionDispatch:
    call: tuple[str, str, str]
    instruction: str
    source: str
    draft: str
    authorize_send: Callable[[], None]
    sent: bool = False


_PREDICTION_DISPATCH: ContextVar[_PredictionDispatch | None] = ContextVar("prediction_dispatch", default=None)


@cache
def _protect_prediction_sdk_logs() -> None:
    # no-log 只关 SDK 回调；SDK 自身的调试日志仍可能包含原始输入、流片段和异常正文。
    def visible(_record: logging.LogRecord) -> bool:
        return _PREDICTION_DISPATCH.get() is None

    for name in ("LiteLLM", "openai._base_client", "anthropic._base_client"):
        logging.getLogger(name).addFilter(visible)


@contextmanager
def composer_prediction_dispatch_scope(
    call: tuple[str, str, str], instruction: str, source: str, draft: str, authorize_send: Callable[[], None],
) -> Iterator[None]:
    if _SEALED_ASSEMBLY_DISPATCH.get() is not None or _PREDICTION_DISPATCH.get() is not None:
        raise RuntimeError("输入预测需要独立的内存派生作用域")
    _protect_prediction_sdk_logs()
    token = _PREDICTION_DISPATCH.set(_PredictionDispatch(call, instruction, source, draft, authorize_send))
    try:
        yield
    finally:
        _PREDICTION_DISPATCH.reset(token)


def current_composer_prediction_call() -> tuple[str, str, str] | None:
    binding = _PREDICTION_DISPATCH.get()
    return None if binding is None else binding.call


def validate_composer_prediction_messages(messages: list[BaseMessage]) -> None:
    binding = _PREDICTION_DISPATCH.get()
    if (binding is None or len(messages) != 3 or type(messages[0]) is not SystemMessage
            or type(messages[1]) is not HumanMessage or type(messages[2]) is not HumanMessage
            or (messages[0].content, messages[1].content, messages[2].content)
               != (binding.instruction, binding.source, binding.draft)
            or any(message.additional_kwargs for message in messages)):
        raise ValueError("输入预测的模型请求与已授权的内存输入不一致")


@contextmanager
def sealed_assembly_dispatch_scope(
    reference: SealedContextDispatchRef,
    snapshot: ContextAssemblySnapshot,
    *,
    resource_refs: tuple[SessionContextResourceDTO, ...],
    provider_params: Mapping[str, object],
    wire_request: Mapping[str, object] | None = None,
    authorize_send: Callable[[], None] | None = None,
    delivery: ProviderDelivery | None = None,
) -> Iterator[None]:
    """同一尝试绑定同一份正文。普通请求的投影只在本次派发期间存活。"""
    if not isinstance(reference, SealedContextDispatchRef):
        raise TypeError("sealed-assembly binding violation: 缺少 Saver dispatch reference")
    if not isinstance(snapshot, ContextAssemblySnapshot):
        raise TypeError("source-mismatch: dispatch 需要已提交 ContextAssemblySnapshot")
    if not isinstance(resource_refs, tuple) or any(
        not isinstance(ref, SessionContextResourceDTO) for ref in resource_refs
    ):
        raise TypeError("source-mismatch: dispatch 需要 Saver 安全资源摘要")
    exact_replay = snapshot.has_wire_request
    if exact_replay:
        try:
            reference.validate_snapshot(snapshot)
        except ItemSchemaError as error:
            raise ValueError("source-mismatch: sealed assembly hash/manifest 非法") from error
        original = snapshot.request_hash_preimage
        if wire_request is not None and original != wire_request:
            raise ValueError("source-mismatch: 派发正文与精确重放证据不同")
        wire_request = cast(Mapping[str, object], original)
    elif snapshot.request_hash is not None or not isinstance(wire_request, Mapping):
        raise TypeError("source-mismatch: 派发缺少冻结的协议正文")
    elif (not isinstance(wire_request, DispatchWire) or wire_request.reference is not reference
          or wire_request.snapshot is not snapshot):
        raise ValueError("source-mismatch: 协议正文不属于本次 Saver 派发")
    else:
        # 同一次签发的冻结三元组，换入另一份快照即拒绝，无须重新枚举历史帧。
        wire_request = wire_request.body
    if snapshot.target_format not in {"responses", "chat_completions"}:
        raise ValueError("source-mismatch: sealed dispatch protocol 非法")
    # 普通派发复用已核验的冻结快照。copy.copy 会触发工具清单的可编辑副本，仅精确重放保留独立快照。
    # SDK 工作线程可能继承 ContextVar 副本。作用域退出后，副本也不能再发布编码。
    active = True
    binding = SealedAssemblyDispatch(
        reference=reference, _snapshot=copy.copy(snapshot) if exact_replay else snapshot, resource_refs=resource_refs,
        _provider_params=copy.deepcopy(provider_params), _authorize_send=authorize_send,
        _wire_request=cast(Mapping[str, object], freeze_item_value(wire_request)),
        _is_active=lambda: active,
        delivery=delivery if delivery is not None else ProviderDelivery(),
    )
    token = _SEALED_ASSEMBLY_DISPATCH.set(binding)
    try:
        yield
    except ScopeCancelledError:
        raise
    except Exception as error:
        if binding.delivery.pending:
            raise _unknown_delivery(binding) from error
        raise
    finally:
        active = False
        _SEALED_ASSEMBLY_DISPATCH.reset(token)


def _unknown_delivery(binding: SealedAssemblyDispatch) -> RuntimeError:
    return mark_public_failure(RuntimeError(
        f"模型请求发送结果未知，禁止自动重发，请核实原请求：{binding.callback_model_call_id}",
    ))


def authorize_sealed_provider_send() -> ProviderDelivery | None:
    if prediction := _PREDICTION_DISPATCH.get():
        if prediction.sent:
            raise RuntimeError("输入预测只允许一次实际模型发送")
        prediction.authorize_send()
        prediction.sent = True
        return
    binding = _SEALED_ASSEMBLY_DISPATCH.get()
    if binding is None:
        return None
    if not binding._is_active():
        raise RuntimeError("模型派发作用域已结束，禁止继续发送")
    if binding.delivery.pending:
        raise _unknown_delivery(binding)
    if binding._authorize_send is not None:
        try:
            binding._authorize_send()
        except ProviderSourceChanged:
            # SDK 可能重包异常。重准备资格仍由此次实际交付状态决定。
            binding.delivery.source_changed = True
            raise
    return binding.delivery


def provider_dispatch_writes() -> ExecutionWrites | None:
    """仅前台图的模型请求受当前执行窗口约束，派生任务和独立探测不占轮次。"""
    binding = _SEALED_ASSEMBLY_DISPATCH.get()
    if binding is not None and binding.reference.turn_id is not None and not binding.reference.checkpoint_ns:
        return current_execution_writes()
    return None


def begin_provider_delivery() -> ProviderDelivery | None:
    if _SEALED_ASSEMBLY_DISPATCH.get() is None:
        return None
    delivery = authorize_sealed_provider_send()
    assert delivery is not None
    if writes := provider_dispatch_writes():
        writes.begin_provider_attempt()
    delivery.pending = True
    return delivery


def provider_delivery_pending() -> bool:
    binding = _SEALED_ASSEMBLY_DISPATCH.get()
    return binding is not None and binding.delivery.pending


def observe_provider_response(*, accepted: bool) -> None:
    binding = _SEALED_ASSEMBLY_DISPATCH.get()
    if binding is None or not binding._is_active() or not binding.delivery.pending:
        return
    binding.delivery.pending = False
    if not accepted:
        if not binding.delivery.received:
            binding.delivery.received = None
        return
    binding.delivery.received = True
    queue = current_execution_writes()
    if queue is not None and queue.selection.previous is binding._snapshot:
        queue.selection.confirmed_assembly_id = binding.reference.assembly_id


def read_sealed_assembly_dispatch(
    *, invocation_purpose: ProviderInvocationPurpose,
) -> SealedAssemblyDispatch | None:
    """只读取 dispatch；正文属性各自返回副本，不为身份查询复制全部历史。"""
    return _require_dispatch(invocation_purpose)


def read_sealed_provider_request(
    *, invocation_purpose: ProviderInvocationPurpose,
    profile: ChatWireProfile | ResponsesWireProfile,
    params: Mapping[str, object],
    frozen_history: bool = False,
) -> dict[str, object] | None:
    """直接交付已封存的协议正文，不从语义消息重新投影。"""
    binding = _require_dispatch(invocation_purpose)
    if binding is None:
        return None
    _validate_profile(binding, profile)
    if canonical_json_bytes(params) != canonical_json_bytes(binding._provider_params):
        raise ValueError("source-mismatch: 当前 Provider 参数与封存请求不一致")
    return _sdk_request(binding._wire_request, frozen_history=frozen_history)


def begin_provider_encoding(adapter: tuple[str, ...], items: list) -> EncodingAttempt | None:
    """仅在普通封存派发和原执行窗口内，按物理发送尝试借用已编码元素。"""
    binding = _SEALED_ASSEMBLY_DISPATCH.get()
    if binding is None or binding.reference.request_hash is not None or binding.reference.turn_id is None:
        return None
    queue = current_execution_writes()
    field = "input" if binding.reference.target_format == "responses" else "messages"
    if queue is None or binding._wire_request.get(field) is not items:
        return None
    _require_dispatch("agent")
    return queue.selection.begin_encoding(binding.reference, binding._wire_request, adapter, binding._is_active)


def _sdk_request(wire: Mapping[str, object], *, frozen_history: bool = False) -> dict[str, object]:
    """允许在实际尝试选定后再隔离 SDK 会改写的消息，参数仍归本次调用。"""
    result = {}
    for key, value in wire.items():
        if key in {"input", "messages"} and isinstance(value, list):
            result[key] = value if frozen_history else sdk_history(value)
        else:
            result[key] = copy_json_value(value)
    return result


def sdk_history(items: list) -> list:
    """LiteLLM 会原地还原 reasoning 标识、改写工具和消息字段。"""
    history = []
    for item in items:
        if not isinstance(item, dict):
            history.append(copy_json_value(item))
            continue
        row = dict(item)
        for field in ("tool_calls", "function_call", "summary", "thinking_blocks"):
            if field in row:
                row[field] = copy_json_value(row[field])
        history.append(row)
    return history


def _require_dispatch(
    invocation_purpose: ProviderInvocationPurpose,
) -> SealedAssemblyDispatch | None:
    """用途由真实构建方给出；缺 binding/admission 不产生直连豁免。"""
    value = _SEALED_ASSEMBLY_DISPATCH.get()
    prediction = _PREDICTION_DISPATCH.get()
    if invocation_purpose == "composer_prediction":
        if value is not None or prediction is None:
            raise ValueError("输入预测缺少独立的内存请求绑定")
        return None
    if prediction is not None:
        raise ValueError("其他模型用途不能接收输入预测请求")
    if invocation_purpose in {"tool_test", "model_test"}:
        if value is not None:
            raise ValueError(f"source-mismatch: {invocation_purpose} 调用不得消费 Agent assembly binding")
        return None
    if invocation_purpose not in {"agent", "derived", "compaction"}:
        raise ValueError("source-mismatch: Provider invocation_purpose 非法")
    if value is None:
        raise ValueError("source-mismatch: Agent Provider 发送缺少 sealed assembly binding")
    if invocation_purpose in {"derived", "compaction"} and (value.reference.turn_id is not None or value._snapshot.selection_policy != "derived_request"):
        raise ValueError("source-mismatch: 派生 Provider 只能发送独立派生请求")
    # scope 入口已完整校验，正文属性各自隔离；内部校验不暴露封存值。
    # 读取时只联校当前执行归属，避免每个 callback、日志和发送步骤重复计算完整历史 hash。
    admission = require_current_execution_admission(langgraph_thread_id=value.reference.thread_id)
    if (admission.session_id, admission.thread_id, admission.execution_id, admission.turn_id) != (
        value.reference.session_id, value.reference.thread_id,
        value.reference.execution_id, value.reference.turn_id,
    ):
        raise ValueError("sealed-assembly binding violation: reference 与当前 execution 不一致")
    return value


def _validate_profile(
    binding: SealedAssemblyDispatch,
    profile: ChatWireProfile | ResponsesWireProfile,
) -> None:
    snapshot = binding._snapshot
    target_format = "responses" if isinstance(profile, ResponsesWireProfile) else "chat_completions"
    if (
        profile.identity() != snapshot.provider_version
        or target_format != snapshot.target_format
        or snapshot.projector_id != WIRE_PROJECTOR_ID
        or snapshot.projector_version != WIRE_PROJECTOR_VERSION
    ):
        raise ValueError("source-mismatch: 当前 Provider profile/projector 与 sealed assembly 不一致")


__all__ = [
    "ProviderDelivery",
    "ProviderInvocationPurpose",
    "ProviderSourceChanged",
    "SealedAssemblyDispatch",
    "authorize_sealed_provider_send",
    "begin_provider_delivery",
    "begin_provider_encoding",
    "is_exact_provider_replay",
    "observe_provider_response",
    "provider_delivery_pending",
    "provider_dispatch_writes",
    "read_sealed_assembly_dispatch",
    "read_sealed_provider_request",
    "sdk_history",
    "sealed_assembly_dispatch_scope",
]
