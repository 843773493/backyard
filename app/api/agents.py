from __future__ import annotations

from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError

from app.api.deps import get_agent_service, get_config_service, verify_local_token
from app.api.errors import state_conflict_http_error
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.agent import (
    AgentDTO,
    ModelPlansDTO,
    WorkspaceDefaultAgentUpdateRequest,
    WorkspaceDefaultModelPlanUpdateRequest,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.business.agent_service import AgentService
from app.services.infrastructure.config_service import ConfigService

router = APIRouter(prefix="/agents", tags=["agents"])
model_plans_router = APIRouter(tags=["agents"])


@model_plans_router.get("/model-plans", response_model=APIResponse[ModelPlansDTO])
@http_operation("workspace", "read")
def get_model_plans(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    *, include_models: bool = False,
):
    return APIResponse(data=config_service.get_active_model_plans(include_models=include_models), request_id=request_id)


@router.get("", response_model=APIResponse[list[AgentDTO]], summary="获取 Agent 列表")
@http_operation("workspace", "read")
async def list_agents(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    result = await agent_service.list()
    return APIResponse(data=result, request_id=request_id)


@router.put(
    "/workspace-default",
    response_model=APIResponse[list[AgentDTO]],
    summary="设置工作区默认 Agent",
)
@http_operation("workspace", "write")
async def set_workspace_default_agent(
    payload: WorkspaceDefaultAgentUpdateRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    return await _save_workspace_default_agent(agent_service, payload.agent_id, request_id)


@router.delete(
    "/workspace-default",
    response_model=APIResponse[list[AgentDTO]],
    summary="清除工作区默认 Agent 覆盖",
)
@http_operation("workspace", "write")
async def clear_workspace_default_agent(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    return await _save_workspace_default_agent(agent_service, None, request_id)


async def _save_workspace_default_agent(agent_service: AgentService, agent_id: str | None, request_id: str):
    try:
        result = await agent_service.set_workspace_default_agent(agent_id)
    except ValidationError:
        raise
    except ValueError as error:
        # 不存在的 agent 属于客户端输入错误，不能报成 500。
        raise HTTPException(status_code=404, detail=str(error)) from error
    except TypeError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.put(
    "/{agent_id}/workspace-default-model-plan",
    response_model=APIResponse[list[AgentDTO]],
    summary="设置 Agent 的工作区默认模型方案",
)
@http_operation("workspace", "write")
async def set_workspace_default_model_plan(
    agent_id: str,
    payload: WorkspaceDefaultModelPlanUpdateRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    return await _save_workspace_model_plan(agent_service, agent_id, payload.model_plan_id, request_id)


@router.delete(
    "/{agent_id}/workspace-default-model-plan",
    response_model=APIResponse[list[AgentDTO]],
    summary="清除 Agent 的工作区默认模型方案",
)
@http_operation("workspace", "write")
async def clear_workspace_default_model_plan(
    agent_id: str,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    return await _save_workspace_model_plan(agent_service, agent_id, None, request_id)


async def _save_workspace_model_plan(agent_service: AgentService, agent_id: str, model_plan_id: str | None, request_id: str):
    try:
        result = await agent_service.set_workspace_default_model_plan(agent_id, model_plan_id)
    except ValidationError:
        raise
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except TypeError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{agent_id}", response_model=APIResponse[AgentDTO], summary="获取 Agent 详情")
@http_operation("workspace", "read")
async def get_agent(
    agent_id: str,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    try:
        result = await agent_service.get(agent_id)
    except ValidationError:
        raise
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)
