"""对话中的模型操作只消费已发布选项，凭据选择只交给发起窗口。"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.internal_v2.config import (
    ConfigSourceBaselineDTO,
    ConfigSourceDocumentDTO,
)
from app.schemas.internal_v2.llm_probe import (
    LlmDiscoverRequest,
    LlmTestRequest,
    LlmTestResultDTO,
)
from app.services.infrastructure.client_actions import request_client_action
from app.services.infrastructure.config.llm_catalog import public_endpoint
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.provider_usage.capture import model_test_scope

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService


class ModelAction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    action: Literal["credential", "discover", "test"]
    provider_id: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,64}$")
    model_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9._-]{1,64}$")

    @model_validator(mode="after")
    def validate_target(self) -> ModelAction:
        if (self.action == "test") != (self.model_id is not None):
            raise ValueError("仅模型测试需要且必须提供 model_id")
        return self


@dataclass(frozen=True)
class ModelActionPreview:
    action: ModelAction
    request: LlmDiscoverRequest
    details: dict[str, str]
    endpoint: str
    oauth: bool
    profile: str | None
    baseline: dict[str, ConfigSourceBaselineDTO]


async def preview_model_action(service: ConfigService, document: ConfigSourceDocumentDTO,
                               action: ModelAction) -> ModelActionPreview:
    from app.runtime.litellm_runtime import model_request_url
    from app.services.infrastructure.config_service.config_llm_probe import (
        MODEL_TEST_PROMPT,
    )

    provider = action.provider_id
    inspection = service.get_active_options_inspection(gateway_id=document.gateway_id, provider_id=provider,
                                                       model_id=action.model_id)
    if (inspection.workspace_id, inspection.active_revision, inspection.active_digest) != (
        document.workspace_id, document.active_revision, document.active_digest,
    ):
        raise ConfigConflictError("已发布配置发生变化，请重新预览")
    node = inspection.model_options or inspection.provider_options
    if node is None:
        raise ValueError("缺少已发布的模型选项")
    endpoint = str(node.options["endpoint"])
    oauth = bool(node.options.get("auth"))
    profile = None
    base = {"gateway_id": document.gateway_id, "workspace_id": document.workspace_id, "provider_id": provider,
                "mode": "active", "edit_version": 0, "expected_active_revision": inspection.active_revision,
                "expected_active_digest": inspection.active_digest}
    request = (LlmTestRequest.model_validate({**base, "model_id": action.model_id})
               if action.action == "test" else LlmDiscoverRequest.model_validate(base))
    change = "不改配置"
    activation = "仅授权本次请求，可能产生费用。结果只代表该次观察。"
    if action.action == "credential":
        if not oauth:
            location = next(item for item in node.chain if item.node_id == node.node_id)
            if (not document.writable or location.source_key != document.source_key
                    or not re.fullmatch(r"/profiles/[^/]+", location.definition_path)):
                raise ValueError("共享、只读或继承的 Provider 请在所属设置来源绑定")
            graph = service.get_active_snapshot().graph
            for key, entry in document.effective["llm"]["providers"].items():
                nodes = [graph.resolve_provider(key), *(graph.resolve_model(key, model) for model in entry["models"])]
                for consumer in nodes:
                    if any(parent.node_id == node.node_id for parent in consumer.chain) and (
                            key != provider or consumer.settings["model_options"]["endpoint"] != endpoint):
                        raise ValueError("跨服务或跨地址共享凭据的节点请在所属设置来源绑定")
            profile = location.definition_path.split("/")[-1].replace("~1", "/").replace("~0", "~")
            change = "在原窗口选择或新建凭据，另行确认保存工作区 Provider 引用"
        outbound = ("由目标机的 codex login 完成 OAuth 授权" if oauth else "凭据仅提交到目标 Gateway 密钥库")
        activation = "不调用模型。保存引用后仍需单独授权测试。"
    elif action.action == "discover":
        if not node.catalog_url:
            raise ValueError("当前服务不支持目录发现")
        outbound = f"使用该服务的认证和请求头读取模型目录及其分页，不发送对话 → {node.catalog_url}"
    else:
        assert inspection.model_options is not None
        connection = {**node.options, "model": inspection.model_options.model}
        url = public_endpoint(await asyncio.to_thread(model_request_url, connection))
        outbound = f"使用模型认证和请求头发送固定测试文本「{MODEL_TEST_PROMPT}」，不发送对话 → {url}"
    details = {
        "target": f"Gateway {document.gateway_id} / Workspace {document.workspace_id} / {endpoint}",
        "scope": f"{document.source_key} · {provider}" + (f"/{action.model_id}" if action.model_id else ""),
        "source_diff": change,
        "effective_diff": f"当前已发布版本 {inspection.active_revision} · {provider}",
        "outbound": outbound, "activation": activation,
    }
    return ModelActionPreview(action, request, details, endpoint, oauth, profile, document.source_baseline)


async def select_model_credential(preview: ModelActionPreview) -> dict:
    request = preview.request
    result = await request_client_action("model.credential", {
        "gateway_id": request.gateway_id, "workspace_id": request.workspace_id, "provider_id": request.provider_id,
        "active_revision": request.expected_active_revision, "active_digest": request.expected_active_digest,
        "endpoint": preview.endpoint, "oauth": preview.oauth,
    })
    state = result.get("state")
    if state == "selected" and not preview.oauth:
        reference = result.get("reference")
        if isinstance(reference, str) and re.fullmatch(r"secret:sec_[a-f0-9]{32}", reference):
            return {"state": state, "reference": reference}
    if state == "unverified":
        return {"state": state, "credential_bound": True, "saved": False, "verified": False}
    if state in ("cancelled", "login_required", "unavailable", "unsupported", "busy", "failed", "unknown"):
        return {"state": state, "verified": False}
    raise ValueError("凭据选择回执无效")


async def run_model_probe(service: ConfigService, preview: ModelActionPreview, operation_id: str) -> dict:
    request = preview.request
    if isinstance(request, LlmTestRequest):
        started = asyncio.get_running_loop().time()
        deadline = started + request.timeout_seconds
        invocation = await service.prepare_llm_test(request, gateway_id=request.gateway_id, deadline=deadline)
        async with model_test_scope(deadline=deadline) as meter:
            async for item in service.stream_llm_test(invocation, request_id=operation_id, started_at=started, deadline=deadline):
                if isinstance(item, LlmTestResultDTO):
                    meter.finish(item)
                    return {"state": item.status, "observed_at": item.observation.observed_at,
                            "elapsed_ms": item.elapsed_ms, "error": item.error.category if item.error else None}
        raise RuntimeError("模型测试流缺少终态")
    result = await service.discover_llm_models(request, gateway_id=request.gateway_id)
    models = [item.model for item in result.models[:30] if len(item.model) <= 200]
    return {"state": "complete" if result.complete else "incomplete", "observed_at": result.observation.observed_at,
            "models": models, "truncated": len(models) < len(result.models),
            "error": result.error.category if result.error else None}
