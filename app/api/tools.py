from __future__ import annotations

import asyncio
from contextlib import aclosing

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from app.api.deps import (
    get_agent_tool_settings_service,
    get_tool_test_service,
    verify_local_token,
)
from app.api.errors import state_conflict_http_error
from app.protocol.http_operations import http_operation
from app.protocol.sse_heartbeat import (
    SSE_HEARTBEAT_INTERVAL_SECONDS,
    SSE_NO_CACHE_HEADERS,
    stream_sse_with_heartbeat,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import sse_responses
from app.schemas.internal_v2.tool import (
    ToolDTO,
    ToolSelectionPatchRequest,
)
from app.schemas.internal_v2.tool_test import (
    ToolTestHistoryDTO,
    ToolTestRunDTO,
    ToolTestRunListDTO,
    ToolTestStartRequest,
    ToolTestUnconfirmedDTO,
)
from app.services.business.agent_tool_settings.service import (
    AgentToolSettingsService,
    ToolNotFoundError,
    ToolSelectionError,
)
from app.tool_testing.service import ToolTestService

router = APIRouter(prefix="/tools", tags=["tools"])


@router.get("", response_model=APIResponse[list[ToolDTO]], summary="获取 Tool 列表")
@http_operation("workspace", "read")
async def list_tools(
    agent_id: str | None = None,
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    agent_tool_settings_service: AgentToolSettingsService = Depends(get_agent_tool_settings_service),
):
    try:
        result = await agent_tool_settings_service.list(agent_id)
    except ValidationError:
        raise
    except ValueError as error:
        # agent_id 来自查询参数：不存在的 agent 属于客户端输入错误，不能报成 500。
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.patch(
    "/selection",
    response_model=APIResponse[list[ToolDTO]],
    summary="增量更新 Agent 工具开关",
)
@http_operation("workspace", "write")
async def update_tool_selection(
    payload: ToolSelectionPatchRequest,
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    agent_tool_settings_service: AgentToolSettingsService = Depends(get_agent_tool_settings_service),
):
    try:
        result = await agent_tool_settings_service.update_selection(payload)
    except ToolSelectionError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/tests",
    response_model=APIResponse[ToolTestRunListDTO],
    summary="获取模型工具测试记录",
)
@http_operation("workspace", "read")
async def list_tool_tests(
    tool_name: str | None = None,
    limit: int = Query(default=20, ge=1, le=200),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    test_service: ToolTestService = Depends(get_tool_test_service),
):
    result = ToolTestRunListDTO(items=test_service.list(tool_name=tool_name, limit=limit))
    return APIResponse(data=result, request_id=request_id)


@router.get("/tests/history", response_model=APIResponse[ToolTestHistoryDTO], summary="查询工具最近五轮脱敏测试结果")
@http_operation("workspace", "read")
def tool_test_history(
    tool_name: str = Query(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    test_service: ToolTestService = Depends(get_tool_test_service),
):
    return APIResponse(data=test_service.history(tool_name), request_id=request_id)


@router.get(
    "/tests/{run_id}",
    response_model=APIResponse[ToolTestRunDTO],
    summary="获取模型工具测试进度",
)
@http_operation("workspace", "read")
async def get_tool_test(
    run_id: str,
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    test_service: ToolTestService = Depends(get_tool_test_service),
):
    try:
        result = test_service.get(run_id)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/tests/{run_id}/events",
    summary="观察模型工具测试直至结算",
    response_class=StreamingResponse,
    responses=sse_responses("按原运行身份交付有限进度", {
        "ready": ToolTestRunDTO, "progress": ToolTestRunDTO, "unconfirmed": ToolTestUnconfirmedDTO,
    }),
)
@http_operation("workspace", "read")
async def observe_tool_test(
    run_id: str = Path(pattern=r"^tooltest_[a-f0-9]{32}$"),
    _: str = Depends(verify_local_token),
    test_service: ToolTestService = Depends(get_tool_test_service),
):
    async def events():
        first = True
        source = stream_sse_with_heartbeat(
            test_service.observe(run_id), heartbeat_interval_seconds=SSE_HEARTBEAT_INTERVAL_SECONDS,
            close_source_on_exit=True,
        )
        deadline = asyncio.get_running_loop().time() + 600
        async with aclosing(source):
            while True:
                try:
                    async with asyncio.timeout_at(deadline):
                        run = await anext(source)
                except StopAsyncIteration:
                    return
                except (TimeoutError, FileNotFoundError):
                    run = None
                if isinstance(run, str):
                    yield run
                elif run is None:
                    yield 'event: unconfirmed\ndata: null\n\n'
                    return
                else:
                    event = "ready" if first else "progress"
                    first = False
                    yield f"event: {event}\ndata: {run.model_dump_json()}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream", headers=SSE_NO_CACHE_HEADERS)


@router.post(
    "/{tool_id}/tests",
    response_model=APIResponse[ToolTestRunDTO],
    summary="启动模型工具调用测试",
)
@http_operation("workspace", "write")
async def start_tool_test(
    tool_id: str,
    payload: ToolTestStartRequest,
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    test_service: ToolTestService = Depends(get_tool_test_service),
):
    try:
        result = await test_service.start(tool_name=tool_id, request=payload)
    except ValidationError:
        raise
    except ValueError as error:
        # 不支持的工具、无可用 provider 等均来自请求输入。
        raise HTTPException(status_code=400, detail=str(error)) from error
    except RuntimeError as error:
        # 同一工具已有测试在跑：状态冲突而非服务端故障。
        raise state_conflict_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{tool_id}", response_model=APIResponse[ToolDTO], summary="获取 Tool 详情")
@http_operation("workspace", "read")
async def get_tool(
    tool_id: str,
    agent_id: str | None = None,
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    agent_tool_settings_service: AgentToolSettingsService = Depends(get_agent_tool_settings_service),
):
    try:
        result = await agent_tool_settings_service.get(tool_id, agent_id)
    except ValidationError:
        raise
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except ToolNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)
