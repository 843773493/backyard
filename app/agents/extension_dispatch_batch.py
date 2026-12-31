"""活动执行借用 Turn 冻结定义，按当前模型工具批次交接原封存目录。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar

from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.resource_activation import ResourceProvenanceRef
from app.services.infrastructure.mcp.extension_catalog import (
    ExtensionCatalogBindingError,
    ExtensionCatalogUnavailableError,
)
from app.services.infrastructure.mcp.frozen_catalog import FrozenExtensionDispatch
from app.services.infrastructure.mcp.tool_definitions import DEFINITION_FACET
from app.services.infrastructure.rollout_context.activation.common import (
    ResourceActivationStoreError,
)


class ExtensionDispatchBatch:
    """工具开始边界交接目录，规范结果全部提交后释放该批次的分派引用。"""

    def __init__(self, session_id: str, thread_id: str) -> None:
        self._owner = (session_id, thread_id)
        self._model_call_id: str | None = None
        self._pending: set[str] = set()
        self._result: FrozenExtensionDispatch | str | None = None
        self._turn_definitions: dict[str, tuple[ResourceProvenanceRef, object]] = {}

    def retain_definition(self, binding: ResourceProvenanceRef, payload: object) -> None:
        # 只借用原 Turn 冻结时已写入的定义。目标读取仍逐项核验 revision、schema 与 Skill 来源。
        if binding.resource_kind == "mcp_tool_catalog" and binding.facet == DEFINITION_FACET:
            self._turn_definitions[binding.resource_id] = binding, payload

    def definition_payload(self, binding: ResourceProvenanceRef) -> object | None:
        entry = self._turn_definitions.get(binding.resource_id)
        if entry is not None and entry[0] is binding and binding.content_hash == binding.revision:
            return entry[1]
        return None

    def retain(self, frozen: FrozenExtensionDispatch, pending: set[str]) -> None:
        dispatch = frozen.dispatch
        if (dispatch.owner_session_id, dispatch.owner_thread_id) != self._owner or dispatch.model_call_id is None:
            raise ExtensionCatalogUnavailableError("扩展目录与本次工具批次归属不一致")
        if self._model_call_id == dispatch.model_call_id:
            self._pending.update(pending)
        else:
            self._model_call_id = dispatch.model_call_id
            self._pending = pending
        self._result = frozen if self._pending else None

    async def prepare(
        self, *, model_call_id: str, tool_call_id: str,
        pending_calls: Callable[[], set[str]], restore: Callable[[], Awaitable[FrozenExtensionDispatch]],
    ) -> FrozenExtensionDispatch:
        """同一事件消费者串行登记开始，兄弟工具共用一次原快照恢复。"""
        if self._model_call_id != model_call_id:
            call_id = provider_tool_call_id(ItemProjectionIdentity(model_call_id=model_call_id), tool_call_id)
            if call_id not in pending_calls():
                raise ExtensionCatalogUnavailableError("扩展工具不属于待结算的原模型响应")
            try:
                frozen = await restore()
                if frozen.dispatch.model_call_id != model_call_id:
                    raise ExtensionCatalogUnavailableError("恢复的扩展目录与原模型调用不一致")
                self.retain(frozen, pending_calls())
            except (ExtensionCatalogBindingError, ResourceActivationStoreError) as error:
                self._model_call_id = model_call_id
                self._pending = pending_calls()
                self._result = str(error)
        return self.require(owner=self._owner, model_call_id=model_call_id, tool_call_id=tool_call_id)

    def require(
        self, *, owner: tuple[str, str], model_call_id: str, tool_call_id: str,
    ) -> FrozenExtensionDispatch:
        call_id = provider_tool_call_id(ItemProjectionIdentity(model_call_id=model_call_id), tool_call_id)
        if owner != self._owner or self._model_call_id != model_call_id or call_id not in self._pending:
            raise ExtensionCatalogUnavailableError("扩展工具不属于当前 SessionThread 待结算的原模型响应")
        if isinstance(self._result, str):
            raise ExtensionCatalogUnavailableError(self._result)
        assert self._result is not None
        return self._result

    def acknowledge(self, items: tuple[CanonicalItemRecord, ...]) -> None:
        for item in items:
            identity = item.projection_identity
            if (
                item.semantic_kind == "tool_result" and item.status not in {"partial", "incomplete"}
                and item.tool_call_id and identity is not None and identity.model_call_id == self._model_call_id
            ):
                self._pending.discard(provider_tool_call_id(identity, item.tool_call_id))
        if not self._pending:
            self._result = None


current_extension_dispatch_batch: ContextVar[ExtensionDispatchBatch | None] = ContextVar(
    "current_extension_dispatch_batch", default=None,
)
