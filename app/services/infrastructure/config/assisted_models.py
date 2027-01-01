"""对话中的模型操作只消费已发布选项，凭据选择与登录由本人独立办理。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.internal_v2.config import (
    ConfigActiveOptionsInspectionDTO,
    ConfigSourceBaselineDTO,
    ConfigSourceDocumentDTO,
)
from app.schemas.internal_v2.llm_probe import (
    LlmDiscoverRequest,
    LlmTestRequest,
    LlmTestResultDTO,
)
from app.services.infrastructure.client_actions import client_action_required
from app.services.infrastructure.config.llm_catalog import public_endpoint
from app.services.infrastructure.config.setting_fields import (
    edit_hints,
    field_root,
    parts,
    public_value,
    source_scope,
)
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.provider_usage.capture import model_test_scope
from configs.inheritance.values import ResolvedNode, json_pointer

if TYPE_CHECKING:
    from app.services.infrastructure.config.snapshot import ConfigSnapshot
    from app.services.infrastructure.config_service import ConfigService


def model_settings(inspection: ConfigActiveOptionsInspectionDTO, schema: dict, snapshot: ConfigSnapshot) -> dict:
    """从设置页同一份检查结果交付连接信息，不输出请求头、凭据或原生路径。"""
    if snapshot.revision != inspection.active_digest or snapshot.graph.owner_id != inspection.workspace_id:
        raise ConfigConflictError("读取模型连接期间设置已变化，请重新查找")
    node = inspection.model_options or inspection.provider_options
    if not node or not node.chain:
        raise ConfigConflictError("缺少已发布的模型选项")
    source = node.chain[-1]
    target = {"gateway_id": inspection.gateway_id, "workspace_id": inspection.workspace_id,
              "source_key": source.source_key}
    result: dict = {
        "endpoint": node.options["endpoint"],
        "network": public_value(("network",), node.network),
        "local_network": public_value(("network",), node.local_settings.get("network", {})),
        "inherited_network": public_value(("network",), node.inherited_settings.get("network", {})),
        "chain": [{"source_key": item.source_key, "definition_path": item.definition_path} for item in node.chain],
        "shared": node.shared, "source_scope": source_scope(source.source_key),
    }
    if source.definition_path.startswith("/profiles/") and source.source_key != "inline":
        path = (*parts(source.definition_path), "settings", "network", "proxy")
        result["proxy"] = {"target": target, "path": json_pointer(path),
                           **edit_hints(field_root(schema, "workspace"), path, writable=True),
                           "url_format": "http(s)://host[:port]，显式模式必填，不含凭据、查询或路径"}
        # 直接共用与经父链继承都可能受影响，按当前工作区的真实引用给出有界列表。
        usage = {}
        count = 0
        for target_path, consumer, ancestor in profile_consumers(snapshot, source.source_key):
            if ancestor.node_id != node.node_id:
                continue
            count += 1
            if count <= 20:
                overridden = profile_overridden(consumer, ancestor, ("network", "proxy", "mode"))
                usage[json_pointer(target_path)] = "overridden" if overridden else "uses_proxy"
        result["proxy"]["workspace_usage"] = {"items": usage, "total": count, "truncated": count > len(usage)}
    if inspection.model_options:
        ref = inspection.model_options.model_ref
        result["test_action"] = {"tool": "preview_settings", "arguments": {
            "model_action": {"action": "test", "provider_id": ref.provider_id, "model_id": ref.model_id}}}
    return result


def provider_models(snapshot: ConfigSnapshot, provider_id: str, offset: int, limit: int) -> dict:
    """只解析当前页的引用关系。相同地址也可能来自独立配置。"""
    models = snapshot.effective_values["llm"]["providers"][provider_id]["models"]
    provider = snapshot.graph.resolve_provider(provider_id)
    page = []
    end = offset + limit
    for key in sorted(models)[offset:end]:
        node = snapshot.graph.resolve_model(provider_id, key)
        proxy = models[key]["options"]["network"]["proxy"]
        follows = (any(parent.node_id == provider.node_id for parent in node.chain)
                   and not profile_overridden(node, provider, ("network", "proxy", "mode")))
        page.append({"domain": "model", "id": f"{provider_id}/{key}", "model": models[key]["model"],
                     "uses_provider_proxy": follows,
                     "proxy": public_value(("network", "proxy"), {
                         field: proxy[field] for field in ("mode", "url") if field in proxy})})
    return {"models": page, "model_count": len(models), "next_models_offset": end if end < len(models) else None}


def profile_overridden(node: ResolvedNode, ancestor: ResolvedNode, path: tuple[str, ...]) -> bool:
    # 子节点改为直连时 URL 不再存在，此时按最近存在的父字段判断。
    origin = node.origins
    for key in path:
        if key not in origin.children:
            break
        origin = origin.children[key]
    for current in reversed(node.chain):
        if current.node_id == ancestor.node_id:
            break
        if current.node_id == origin.origin.node_id:
            return True
    return False


def profile_consumers(snapshot: ConfigSnapshot, source_key: str) -> Iterator[
    tuple[tuple[str, ...], ResolvedNode, ResolvedNode]
]:
    """依真实父链匹配来源和节点，不能用同名 profile 或 config_ref 字符串猜测。"""
    graph = snapshot.graph
    for key in snapshot.read_only.get("tooling", {}).get("network", {}).get("profiles", {}):
        node = graph.resolve_tool_network(key)
        for ancestor in node.chain:
            if ancestor.location.pointer.startswith("/profiles/") and graph.source_keys[ancestor.origins.origin.source_uri] == source_key:
                yield ("tooling", "network", "profiles", key), node, ancestor
    for provider_id, provider in snapshot.read_only["llm"]["providers"].items():
        prefix = ("llm", "providers", provider_id)
        for model_id in (None, *provider["models"]):
            node = graph.resolve_provider(provider_id) if model_id is None else graph.resolve_model(provider_id, model_id)
            target = prefix if model_id is None else (*prefix, "models", model_id)
            for ancestor in node.chain:
                if ancestor.location.pointer.startswith("/profiles/") and graph.source_keys[ancestor.origins.origin.source_uri] == source_key:
                    yield target, node, ancestor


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
    oauth: bool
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
    base = {"gateway_id": document.gateway_id, "workspace_id": document.workspace_id, "provider_id": provider,
                "mode": "active", "edit_version": 0, "expected_active_revision": inspection.active_revision,
                "expected_active_digest": inspection.active_digest}
    request = (LlmTestRequest.model_validate({**base, "model_id": action.model_id})
               if action.action == "test" else LlmDiscoverRequest.model_validate(base))
    change = "不改配置"
    activation = "仅授权本次请求，可能产生费用。结果只代表该次观察。"
    if action.action == "credential":
        change = "仅返回本人办理入口，不打开窗口或修改配置"
        outbound = "本次不发送凭据或请求"
        activation = "由本人在目标机完成 OAuth 登录" if oauth else "请核对服务商和地址，选择或创建凭据后另行保存来源"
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
    return ModelActionPreview(action, request, details, oauth, document.source_baseline)


async def select_model_credential(preview: ModelActionPreview) -> dict:
    provider = preview.request.provider_id
    if preview.oauth:
        result = client_action_required(f"服务商 {provider} 需要本人完成 OAuth 登录", "目标机的 Codex 环境 → codex login")
    else:
        result = client_action_required(
            "请本人核对服务商与地址，在所属来源选择或创建凭据并保存。不要在对话中发送密钥",
            f"设置 → 模型与 Provider → {provider} → 设置 API 密钥",
        )
    return {**result, "verified": False}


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
