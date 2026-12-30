"""工作区资源管理；所有命令交给对应领域 owner。"""

from __future__ import annotations

import asyncio
from asyncio import timeout
from collections.abc import Iterator
from contextlib import aclosing, contextmanager
from typing import Annotated, Literal
from urllib.error import URLError

import httpx
from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse

from app.abstractions.browser_resources import (
    BrowserPluginDisabled,
    BrowserRequestError,
)
from app.abstractions.state_conflict import (
    ClientStateConflictError,
    SessionArchiveConflictError,
)
from app.abstractions.terminal.resources import (
    TERMINAL_EXECUTION_CAPACITY_CODE,
    TerminalPluginDisabled,
    TerminalRequestError,
)
from app.abstractions.workspace_resources import ResourceAdmissionTimeout
from app.api.browser_preview import preview_callback
from app.api.deps import (
    get_browser_resource_owner,
    get_configured_skill_sources,
    get_gateway_skill_sources,
    get_message_service,
    get_resource_navigation,
    get_terminal_resource_owner,
    get_text_mutations,
    get_workspace_resource_owner,
    get_workspace_service,
    verify_local_token,
)
from app.api.errors import (
    forbidden_http_error,
    state_conflict_error,
    workspace_business_error,
)
from app.api.workspace_file_response import WorkspaceFileResponse
from app.core.exceptions import ForbiddenError
from app.core.execution_identity import require_current_gateway_id
from app.core.resource_uri import (
    ResourceUriGrammarError,
    workspace_agent_spec_display_uri,
)
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.federation import FederationError
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalSessionId, CanonicalThreadId
from app.schemas.gateway.skill_sources import (
    GatewaySkillSourcesMetadataDTO,
    PluginSkillSourceDTO,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.message import ComposerSkillDTO
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationBudget,
    ResourceNavigationRequest,
    ResourceNavigationResultDTO,
)
from app.schemas.internal_v2.skill_sources import (
    LocalSkillsMetadataDTO,
    SkillSourceMetadataDTO,
    SkillSourcesMetadataDTO,
    SkillSourcesRefreshDTO,
)
from app.schemas.internal_v2.sse import event_responses
from app.schemas.internal_v2.text_mutation import (
    TextMutationReceiptDTO,
    TextMutationRequest,
    TextMutationTransferDTO,
)
from app.schemas.internal_v2.workspace_resource import (
    BrowserCapturePageDTO,
    BrowserResourceCreateRequest,
    BrowserResourceOperationRequest,
    ResourceTransportGrantDTO,
    TerminalAppearanceRequest,
    TerminalResourceCreateRequest,
    WorkspaceResourceChangesDTO,
    WorkspaceResourceCommandRequest,
    WorkspaceResourceDTO,
    WorkspaceResourceListDTO,
)
from app.services.business.browser_resources.html_preview import source_for_html
from app.services.business.browser_resources.owner import BrowserResourceOwner
from app.services.business.message_service import MessageService
from app.services.business.terminal_resources.owner import TerminalResourceOwner
from app.services.business.workspace_resources.facts import public_error
from app.services.business.workspace_resources.owner import (
    ResourceConflict,
    WorkspaceResourceOwner,
)
from app.services.business.workspace_resources.records import ThreadRef
from app.services.infrastructure.resource_platform.navigation_contract import (
    NAVIGATION_DEADLINE_HEADER,
    ResourceFileOperationError,
    check_navigation_deadline,
    navigation_deadline,
    reserve_navigation_envelope,
)
from app.services.infrastructure.resource_platform.sources.configured_skill_sources import (
    ConfiguredSkillSources,
)
from app.services.infrastructure.resource_platform.sources.gateway_resource_navigation import (
    navigation_http_error,
)
from app.services.infrastructure.resource_platform.sources.gateway_skill_sources import (
    GatewaySkillSources,
)
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    ResourceNavigation,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.workspace_files.text_owner import (
    WorkspaceTextMutationOwner,
)
from app.services.infrastructure.workspace_files.text_transfer import (
    unconfirmed_text_mutation,
)
from app.services.infrastructure.workspace_service import WorkspaceService

router = APIRouter(prefix="/resources", tags=["resources"])


@contextmanager
def _capture_errors() -> Iterator[None]:
    try:
        yield
    except FileNotFoundError as error:
        raise HTTPException(404, detail="已发布的浏览器产物不存在") from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error


@router.get("/browser-captures", response_model=APIResponse[BrowserCapturePageDTO])
@http_operation("workspace", "read")
async def browser_capture_page(
    _: Annotated[str, Depends(verify_local_token)],
    owner: Annotated[BrowserResourceOwner, Depends(get_browser_resource_owner)],
    request_id: Annotated[str, Depends(get_request_id)],
    before: str | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> APIResponse[BrowserCapturePageDTO]:
    with _capture_errors():
        page = await asyncio.to_thread(owner.capture_page, require_current_gateway_id("浏览器产物"),
                                       before=before, limit=limit)
        return APIResponse(data=page, request_id=request_id)


@router.get("/browser-captures/download", response_class=Response)
@http_operation("workspace", "read")
async def browser_capture_download(
    uri: Annotated[str, Query(min_length=1)],
    _: Annotated[str, Depends(verify_local_token)],
    owner: Annotated[BrowserResourceOwner, Depends(get_browser_resource_owner)],
    check_only: bool = Query(default=False, include_in_schema=False),
) -> Response:
    with _capture_errors():
        download = await asyncio.to_thread(owner.capture_download, require_current_gateway_id("浏览器产物"), uri)
        return Response(status_code=204) if check_only else WorkspaceFileResponse(download, disposition="attachment")


@router.delete("/browser-captures", status_code=204)
@http_operation("workspace", "write")
async def delete_browser_capture(
    uri: Annotated[str, Query(min_length=1)],
    _: Annotated[str, Depends(verify_local_token)],
    owner: Annotated[BrowserResourceOwner, Depends(get_browser_resource_owner)],
) -> Response:
    with _capture_errors():
        await asyncio.to_thread(owner.delete_capture, require_current_gateway_id("浏览器产物"), uri)
        return Response(status_code=204)


@router.get("/events", response_class=StreamingResponse, responses=event_responses("工作区资源变更", {"resources_changed": WorkspaceResourceChangesDTO}))
@http_operation("workspace", "subscribe")
async def workspace_resource_events(
    _: Annotated[str, Depends(verify_local_token)],
    terminal: Annotated[TerminalResourceOwner, Depends(get_terminal_resource_owner)],
    browser: Annotated[BrowserResourceOwner, Depends(get_browser_resource_owner)],
    kind: Literal["terminal", "browser"] = "terminal",
):
    owner = terminal if kind == "terminal" else browser
    return StreamingResponse(_stream_resource_changes(owner), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


async def _stream_resource_changes(owner: WorkspaceResourceOwner):
    async with aclosing(stream_events_with_heartbeat(
        owner.changes(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
    )) as changes:
        async for item in changes:
            if isinstance(item, str):
                yield item
            else:
                payload = {"resource_ids": None if item is None else sorted(item)}
                yield encode_event("resources_changed", payload)


@contextmanager
def _navigation_errors() -> Iterator[None]:
    """固定根发现与精确导航共用原错误归属和 HTTP 状态。"""
    try:
        yield
    except ResourceUriGrammarError as error:
        raise workspace_business_error(400, {"owner": "resource_uri_grammar", "code": error.reason_code, "message": str(error)}) from error
    except ResourceUriResolveError as error:
        status = 404 if error.reason_code == "unknown_resource" else 403
        raise workspace_business_error(status, {"owner": "resource_uri_resolver", "code": error.reason_code, "message": str(error)}, disclose=False) from error
    except ResourceFileOperationError as error:
        raise workspace_business_error(404 if error.code == "file_not_found" else 400, error.detail()) from error
    except FileNotFoundError as error:
        raise workspace_business_error(404, {"owner": "resource_navigation", "type": type(error).__name__, "errno": error.errno}) from error
    except (OSError, UnicodeError) as error:
        raise workspace_business_error(400, {"owner": "resource_navigation", "type": type(error).__name__, "errno": getattr(error, "errno", None)}) from error


@router.get("/composer-skills", response_model=APIResponse[list[ComposerSkillDTO]], summary="选择仅随本条消息发送的 Skill")
@http_operation("workspace", "read")
async def list_composer_skills(
    service: Annotated[MessageService, Depends(get_message_service)],
    query: Annotated[str, Query(max_length=256)] = "",
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
) -> APIResponse[list[ComposerSkillDTO]]:
    return APIResponse(data=await service.list_composer_skills(query), request_id=request_id)


@router.get("/composer-plugins", response_model=APIResponse[list[ComposerSkillDTO]], summary="选择本条消息的插件来源")
@http_operation("workspace", "read")
async def list_composer_plugins(
    service: Annotated[MessageService, Depends(get_message_service)],
    query: Annotated[str, Query(max_length=256)] = "",
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
) -> APIResponse[list[ComposerSkillDTO]]:
    return APIResponse(data=await service.list_composer_plugins(query), request_id=request_id)


@router.post("/composer-skills/setup", response_model=APIResponse[ComposerSkillDTO], summary="定位插件声明的配置 Skill")
@http_operation("workspace", "read", reread=True)
async def resolve_setup_skill(
    body: PluginSkillSourceDTO, service: Annotated[MessageService, Depends(get_message_service)],
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
) -> APIResponse[ComposerSkillDTO]:
    try:
        return APIResponse(data=await service.resolve_setup_skill(body), request_id=request_id)
    except ClientStateConflictError as error:
        raise state_conflict_error(error) from error


@router.get("/local-skills", response_model=APIResponse[LocalSkillsMetadataDTO], summary="发现工作区本地 Skill 文件")
@http_operation("workspace", "read")
async def list_local_skills(
    request: Request, budget: Annotated[ResourceNavigationBudget, Query()],
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    *, owner: Annotated[ResourceNavigation, Depends(get_resource_navigation)],
) -> APIResponse[LocalSkillsMetadataDTO]:
    with _navigation_errors():
        deadline = navigation_deadline(budget, deadline_at=request.headers.get(NAVIGATION_DEADLINE_HEADER))
        result = await owner.local_skill_metadata(budget, deadline=deadline)
        envelope = APIResponse(data=result, request_id=request_id)
        if len(envelope.model_dump_json().encode("utf-8")) > budget.max_response_bytes:
            raise ResourceFileOperationError("output_limit_exceeded", "导航响应及请求回执超过总字节上限", reason="response_byte_limit")
        check_navigation_deadline(deadline)
        return envelope


@router.get("/skill-sources", response_model=APIResponse[SkillSourcesMetadataDTO], summary="发现工作区配置的 Skill 来源")
@http_operation("workspace", "read")
async def list_skill_sources(
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    *, owner: Annotated[ConfiguredSkillSources, Depends(get_configured_skill_sources)],
) -> APIResponse[SkillSourcesMetadataDTO]:
    return APIResponse(data=SkillSourcesMetadataDTO(workspace_id=owner.owner_id, entries=tuple(
        SkillSourceMetadataDTO(name=entry.name, display_uri=entry.display_uri, available=entry.available,
                               error_code=entry.error_code, priority=entry.priority)
        for entry in owner.entries()
    )), request_id=request_id)


@router.get("/gateway-skills", response_model=APIResponse[GatewaySkillSourcesMetadataDTO], summary="发现所属 Gateway 发布的 Skill 来源")
@http_operation("workspace", "read")
async def list_gateway_skills(
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    *, owner: Annotated[GatewaySkillSources, Depends(get_gateway_skill_sources)],
) -> APIResponse[GatewaySkillSourcesMetadataDTO]:
    with _navigation_errors():
        try:
            result = await owner.metadata(gateway_id=require_current_gateway_id("Gateway Skill 发现"))
        except httpx.HTTPStatusError as error:
            raise HTTPException(error.response.status_code, detail=error.response.json()["detail"]) from error
        except httpx.RequestError as error:
            raise HTTPException(502, detail={"owner": "gateway_transport", "type": type(error).__name__}) from error
        return APIResponse(data=result, request_id=request_id)


@router.post("/skill-sources/refresh", response_model=APIResponse[SkillSourcesRefreshDTO])
@http_operation("workspace", "write")
async def refresh_skill_sources(
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    *, owner: Annotated[ConfiguredSkillSources, Depends(get_configured_skill_sources)],
) -> APIResponse[SkillSourcesRefreshDTO]:
    await owner.refresh()
    return APIResponse(data=SkillSourcesRefreshDTO(workspace_id=owner.owner_id,
        revision=owner.publication_revision, available=all(entry.available for entry in owner.entries())), request_id=request_id)


@router.post("/navigation", response_model=APIResponse[ResourceNavigationResultDTO])
@http_operation("workspace", "read", reread=True)
async def navigate_resource(
    body: ResourceNavigationRequest, request: Request,
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    *, owner: Annotated[ResourceNavigation, Depends(get_resource_navigation)],
):
    with _navigation_errors():
        try:
            deadline = navigation_deadline(body, deadline_at=request.headers.get(NAVIGATION_DEADLINE_HEADER))
            result = await owner.navigate(reserve_navigation_envelope(body, request_id),
                local_gateway_id=require_current_gateway_id("资源导航"), deadline=deadline)
            envelope = APIResponse(data=result, request_id=request_id)
            if len(envelope.model_dump_json().encode("utf-8")) > body.max_response_bytes:
                raise ResourceFileOperationError(
                    "output_limit_exceeded", "导航响应及请求回执超过总字节上限", reason="response_byte_limit",
                )
            check_navigation_deadline(deadline)
            return envelope
        except FederationError as error:
            raise HTTPException(409, detail=error.to_wire()) from error
        except httpx.HTTPStatusError as error:
            failure = navigation_http_error(error, uri=body.uri, request_id=request_id)
            raise HTTPException(error.response.status_code, detail=str(failure)) from failure
        except httpx.RequestError as error:
            raise HTTPException(502, detail={"owner": "gateway_transport", "type": type(error).__name__}) from error


@router.get("/agent-spec", response_model=APIResponse[ResourceNavigationResultDTO], summary="发现工作区根 AGENTS 来源")
@http_operation("workspace", "read")
async def describe_agent_spec(
    request: Request,
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    *, owner: Annotated[ResourceNavigation, Depends(get_resource_navigation)],
    workspace: Annotated[WorkspaceService, Depends(get_workspace_service)],
) -> APIResponse[ResourceNavigationResultDTO]:
    # 只发现固定来源；不编译 runtime、不登记来源、不读取正文或激活上下文。
    return await navigate_resource(ResourceNavigationRequest(
        uri=workspace_agent_spec_display_uri(workspace.workspace_id), operation="describe",
    ), request, _=_, request_id=request_id, owner=owner)


@router.post("/text-mutations", response_model=APIResponse[TextMutationTransferDTO])
@http_operation("workspace", "write")
async def mutate_text(
    body: TextMutationRequest,
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    *, owner: Annotated[WorkspaceTextMutationOwner, Depends(get_text_mutations)],
):
    try:
        async with asyncio.timeout(body.timeout_ms / 1000):
            result = await asyncio.to_thread(owner.execute_transfer, body)
    except TimeoutError as error:
        # 工作线程尚未确认停止；目标 journal 继续反映实际效果，不伪报未执行。
        result = TextMutationTransferDTO(receipt=TextMutationReceiptDTO.model_validate(unconfirmed_text_mutation(body.command, error)))
    return APIResponse(data=result, request_id=request_id)


@contextmanager
def _owner_errors(*, creating: bool = False) -> Iterator[None]:
    try:
        yield
    except SessionArchiveConflictError as error:
        raise state_conflict_error(error) from error
    except ResourceConflict as error:
        raise HTTPException(409, detail=str(error)) from error
    except KeyError as error:
        raise HTTPException(404, detail=public_error(error)) from error
    except (BrowserPluginDisabled, TerminalPluginDisabled) as error:
        raise HTTPException(503, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(400, detail=public_error(error)) from error
    except BrowserRequestError as error:
        if (code := error.confirmed_capacity_code) is not None:
            raise HTTPException(error.status, detail={
                "code": code, "stage": "create", "outcome": "not_created", "message": public_error(error),
                **({"limit": error.capacity_limit} if error.capacity_limit is not None else {}),
            }) from error
        if error.method == "POST" and error.path == "/api/browsers" and not error.operation_confirmed:
            raise HTTPException(error.status, detail={
                "code": "resource_creation_unknown", "stage": "create", "outcome": "unknown",
                "message": "浏览器是否创建尚未核实。请查询目标工作区资源，不要重复创建来探测。",
            }) from error
        raise HTTPException(error.status, detail=public_error(error)) from error
    except TerminalRequestError as error:
        if (limit := error.confirmed_capacity_limit) is not None:
            raise HTTPException(error.status, detail={
                "code": TERMINAL_EXECUTION_CAPACITY_CODE, "stage": "create", "outcome": "not_created",
                "limit": limit,
                "message": "当前目标工作区终端执行已满，未创建新终端。请在目标工作区查询并处理不再需要的终端。",
            }) from error
        if error.method == "POST" and error.path == "/api/terminals" and not error.operation_confirmed:
            raise HTTPException(error.status, detail={
                "code": "resource_creation_unknown", "stage": "create", "outcome": "unknown",
                "message": "终端是否创建尚未核实。请查询目标工作区资源，不要重复创建来探测。",
            }) from error
        raise HTTPException(error.status, detail=public_error(error)) from error
    except (ConnectionError, TimeoutError, URLError) as error:
        if creating:
            if isinstance(error, ResourceAdmissionTimeout):
                public_error(error, stage="admission", label="资源创建准入超时")
                raise HTTPException(503, detail={
                    "code": "resource_admission_timeout", "stage": "create", "outcome": "not_created",
                    "message": "等待工作区资源超时，未创建新资源。请稍后重试。",
                }) from error
            public_error(error)
            raise HTTPException(503, detail={
                "code": "resource_creation_unknown", "stage": "create", "outcome": "unknown",
                "message": "资源是否创建尚未核实。请查询目标工作区资源，不要重复创建来探测。",
            }) from error
        raise HTTPException(503, detail=public_error(error)) from error


@router.get("", response_model=APIResponse[WorkspaceResourceListDTO])
@http_operation("workspace", "read")
async def list_resources(
    *,
    kind: Literal["terminal", "browser"] | None = None,
    retention_scope: Literal["thread", "workspace"] | None = None,
    session_id: CanonicalSessionId | None = None,
    thread_id: CanonicalThreadId | None = None,
    source_session_id: CanonicalSessionId | None = None,
    source_thread_id: CanonicalThreadId | None = None,
    resource_id: Annotated[list[str] | None, Query(max_length=128)] = None,
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    terminal_owner: Annotated[TerminalResourceOwner, Depends(get_terminal_resource_owner)],
    browser_owner: Annotated[BrowserResourceOwner, Depends(get_browser_resource_owner)],
):
    owners = [terminal_owner, browser_owner] if kind is None else [terminal_owner if kind == "terminal" else browser_owner]
    items = []
    with _owner_errors():
        # HTTP入口的两个领域查询共用预算，领域内部仍沿各自原owner读取。
        # TODO(5.4)：同步存储/序列化及不合作取消仍需原执行owner收敛。
        async with timeout(30):
            for owner in owners:
                items.extend(await owner.list_resources(
                    session_id=session_id, thread_id=thread_id, retention_scope=retention_scope,
                    source_session_id=source_session_id, source_thread_id=source_thread_id,
                    resource_ids=None if resource_id is None else frozenset(resource_id),
                ))
    return APIResponse(data=WorkspaceResourceListDTO(
        workspace_id=terminal_owner.workspace_id, items=[WorkspaceResourceDTO.from_owner(item) for item in items],
    ), request_id=request_id)


@router.post("/terminals", response_model=APIResponse[WorkspaceResourceDTO])
@http_operation("workspace", "write")
async def create_terminal(
    *,
    body: TerminalResourceCreateRequest,
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    owner: Annotated[TerminalResourceOwner, Depends(get_terminal_resource_owner)],
):
    with _owner_errors(creating=True):
        result = await owner.create_terminal(
            session_id=body.session_id, thread_id=body.thread_id,
            retention_scope=body.retention_scope, title=body.title,
            cwd=body.cwd_relative, cols=body.cols, rows=body.rows,
            holder_id=f"request:{request_id}", operation_id=request_id,
        )
    return APIResponse(data=WorkspaceResourceDTO.from_owner(result), request_id=request_id)


@router.post("/browsers", response_model=APIResponse[WorkspaceResourceDTO])
@http_operation("workspace", "write")
async def create_browser(
    *, body: BrowserResourceCreateRequest,
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    owner: Annotated[BrowserResourceOwner, Depends(get_browser_resource_owner)],
):
    with _owner_errors(creating=True):
        result = await owner.create_browser(
            **body.model_dump(), holder_id=f"request:{request_id}", operation_id=request_id,
        )
    return APIResponse(data=WorkspaceResourceDTO.from_owner(result), request_id=request_id)


@router.post("/browsers/persistent/open", response_model=APIResponse[WorkspaceResourceDTO])
@http_operation("workspace", "write")
async def open_persistent_browser(
    *, request_id: Annotated[str, Depends(get_request_id)],
    _: Annotated[str, Depends(verify_local_token)],
    owner: Annotated[BrowserResourceOwner, Depends(get_browser_resource_owner)],
):
    with _owner_errors():
        result = await owner.open_persistent(holder_id=f"request:{request_id}", operation_id=request_id)
    return APIResponse(data=WorkspaceResourceDTO.from_owner(result), request_id=request_id)


@router.post("/{resource_id}/browser-operation", response_model=APIResponse[dict[str, object]])
@http_operation("workspace", "write")
async def browser_operation(
    *, resource_id: str, body: BrowserResourceOperationRequest, request: Request,
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    owner: Annotated[BrowserResourceOwner, Depends(get_browser_resource_owner)],
    workspace: Annotated[WorkspaceService, Depends(get_workspace_service)],
):
    async def prepare_html():
        uri = body.payload.get("uri")
        if not isinstance(uri, str):
            raise HTTPException(400, detail="打开 HTML 需要选择工作区文件")
        with _navigation_errors():
            return await asyncio.to_thread(source_for_html, workspace, uri, resource_id=resource_id,
                revision=body.expected_revision, callback=preview_callback(request, workspace.workspace_id))

    try:
        with _owner_errors():
            result = await owner.perform(
                resource_id, action=body.action, payload=body.payload,
                expected_revision=body.expected_revision,
                thread=None if body.thread is None else ThreadRef(**body.thread.model_dump()),
                holder_id=f"request:{request_id}", operation_id=request_id,
                prepare_html=prepare_html if body.action == "open-html" else None,
            )
    except ForbiddenError as error:
        raise HTTPException(403, detail=str(error)) from error
    result["browser"] = WorkspaceResourceDTO.from_owner(result["browser"])
    return APIResponse(data=result, request_id=request_id)


@router.patch("/{resource_id}/terminal-appearance", response_model=APIResponse[WorkspaceResourceDTO])
@http_operation("workspace", "write")
async def change_terminal_appearance(
    *, resource_id: str, body: TerminalAppearanceRequest,
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    owner: Annotated[TerminalResourceOwner, Depends(get_terminal_resource_owner)],
) -> APIResponse[WorkspaceResourceDTO]:
    with _owner_errors():
        result = await owner.set_appearance(
            resource_id, expected_revision=body.expected_revision, title=body.title, icon=body.icon,
        )
    return APIResponse(data=WorkspaceResourceDTO.from_owner(result), request_id=request_id)


@router.get("/{resource_id}", response_model=APIResponse[WorkspaceResourceDTO])
@http_operation("workspace", "read")
async def get_resource(
    *,
    resource_id: str, include_output: bool = Query(True),
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    owner: Annotated[WorkspaceResourceOwner, Depends(get_workspace_resource_owner)],
):
    with _owner_errors():
        result = await owner.get_resource(resource_id, include_output=include_output)
    return APIResponse(data=WorkspaceResourceDTO.from_owner(result), request_id=request_id)


@router.post("/{resource_id}/transport-grant", response_model=APIResponse[ResourceTransportGrantDTO])
@http_operation("workspace", "write")
async def resource_transport_grant(
    *,
    resource_id: str, body: WorkspaceResourceCommandRequest,
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    owner: Annotated[WorkspaceResourceOwner, Depends(get_workspace_resource_owner)],
):
    with _owner_errors():
        result = await owner.transport_grant(
            resource_id, expected_revision=body.expected_revision,
            thread=None if body.thread is None else ThreadRef(**body.thread.model_dump()),
            holder_id=f"request:{request_id}", operation_id=request_id,
        )
    result["resource"] = WorkspaceResourceDTO.from_owner(result["resource"])
    return APIResponse(data=ResourceTransportGrantDTO.model_validate(result), request_id=request_id)


@router.post("/{resource_id}/{action}", response_model=APIResponse[WorkspaceResourceDTO])
@http_operation("workspace", "write")
async def control_resource(
    *,
    resource_id: str, action: Literal["promote", "attach", "detach", "stop", "delete"],
    body: WorkspaceResourceCommandRequest,
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
    owner: Annotated[WorkspaceResourceOwner, Depends(get_workspace_resource_owner)],
):
    with _owner_errors():
        result = await owner.command(
            resource_id, action=action, expected_revision=body.expected_revision,
            thread=None if body.thread is None else ThreadRef(**body.thread.model_dump()),
            holder_id=f"request:{request_id}", operation_id=request_id,
        )
    return APIResponse(data=WorkspaceResourceDTO.from_owner(result), request_id=request_id)
