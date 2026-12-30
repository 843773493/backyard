"""公共插件实例身份、准备回执及本机管理入口。"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from backyard_plugin_sdk.http import (
    verify_local_control_request,
    verify_runtime_control_token,
)
from backyard_plugin_sdk.logging import runtime_logging_router, runtime_logging_state
from backyard_plugin_sdk.observation import plugin_observation_router


class PluginServiceDescriptor(BaseModel):
    """同一协议主版本允许增加可选字段；运行路由只消费已知字段。"""

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    service_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    service_type: Literal["mcp", "terminal", "browser", "debug", "channel", "hook"]
    protocol: Literal["streamable-http", "http", "websocket", "dap"]

    @model_validator(mode="after")
    def protocol_matches_service(self) -> PluginServiceDescriptor:
        allowed = {
            "mcp": {"streamable-http"},
            "terminal": {"http", "websocket"},
            "browser": {"http", "websocket"},
            "debug": {"dap"},
            "channel": {"http"},
            "hook": {"http"},
        }
        if self.protocol not in allowed[self.service_type]:
            raise ValueError("服务协议与 service_type 不匹配")
        return self


class PluginRuntimeIdentity(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    gateway_id: str = Field(min_length=1)
    package_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    package_version: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$")
    plugin_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    instance_scope: Literal["gateway", "workspace"]
    workspace_id: str | None = None
    instance_id: str = Field(min_length=1)
    management_protocol_version: Literal[1]
    extension_contract_version: Literal[1]
    services: list[PluginServiceDescriptor] = Field(default_factory=list)

    @classmethod
    def from_environment(cls) -> PluginRuntimeIdentity:
        return cls.model_validate_json(os.environ["BACKYARD_PLUGIN_INSTANCE"])

    @model_validator(mode="after")
    def identity_matches_scope(self) -> PluginRuntimeIdentity:
        if (self.instance_scope == "workspace") != (self.workspace_id is not None):
            raise ValueError("workspace 插件回执必须且只能绑定 workspace_id")
        return self

    @model_validator(mode="after")
    def services_are_unique(self) -> PluginRuntimeIdentity:
        ids = [service.service_id for service in self.services]
        if len(ids) != len(set(ids)):
            raise ValueError("运行服务标识不得重复")
        return self


class PluginInstanceView(PluginRuntimeIdentity):
    status: Literal["stopped", "starting", "ready", "stopping", "failed"]
    process_id: int = Field(gt=0)
    capabilities: list[str] = Field(default_factory=list)


class PluginShutdownDTO(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    instance_id: str = Field(min_length=1)
    process_id: int = Field(gt=0)
    accepted: bool


class PluginInstanceStatus(PluginInstanceView):
    log_sink: dict[str, JsonValue] | None = None


def _logging_request_id(request: Request) -> str | None:
    # 日志控制也由无 HTTP 来源的配置观察任务调用。
    return request.headers.get("X-Request-ID", "").strip() or None


def plugin_management_router(
    identity: PluginRuntimeIdentity,
    *,
    shutdown: Callable[[], Awaitable[None]],
    extra_capabilities: Sequence[str] = (),
    log_sink: Callable[[], dict[str, str] | None] | None = None,
) -> APIRouter:
    process_id = os.getpid()
    ready = PluginInstanceStatus(
        **identity.model_dump(),
        status="ready",
        process_id=process_id,
        capabilities=["status", "shutdown", *extra_capabilities, "observation"],
    )
    stopping = False

    async def check_admission(request: Request) -> None:
        if stopping and request.url.path in {"/internal/plugin/commands", "/internal/plugin/commands/call"}:
            raise HTTPException(503, "插件正在关闭")

    router = APIRouter(include_in_schema=False, dependencies=[
        Depends(verify_local_control_request), Depends(verify_runtime_control_token), Depends(check_admission),
    ])
    if log_sink is None:
        router.include_router(runtime_logging_router(
            prefix="/internal/runtime-logging", verify_token=verify_runtime_control_token,
            request_identity=_logging_request_id,
        ))
    router.include_router(plugin_observation_router(
        instance_id=identity.instance_id, service=identity.plugin_id,
        verify_local=verify_local_control_request, verify_token=verify_runtime_control_token,
    ))

    @router.get("/internal/plugin/status")
    async def status() -> PluginInstanceStatus:
        sink = runtime_logging_state().log_sink if log_sink is None else log_sink()
        return ready.model_copy(update={"log_sink": sink, "status": "stopping" if stopping else "ready"})

    @router.post("/internal/plugin/shutdown")
    async def stop(background: BackgroundTasks) -> PluginShutdownDTO:
        nonlocal stopping
        if not stopping:
            stopping = True
            background.add_task(shutdown)
        return PluginShutdownDTO(accepted=True, process_id=process_id, instance_id=identity.instance_id)

    return router


__all__ = [
    "PluginInstanceStatus", "PluginInstanceView", "PluginRuntimeIdentity", "PluginServiceDescriptor",
    "PluginShutdownDTO", "plugin_management_router",
]
