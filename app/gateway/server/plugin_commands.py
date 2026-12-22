"""具名命令复用原 Gateway 路由和流生命周期，只调用已就绪的精确实例。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from typing import Annotated, cast

import httpx
from backyard_plugin_sdk.commands import (
    PluginCommandCancelDTO,
    PluginCommandEventDTO,
    PluginCommandRegistrationsDTO,
)
from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from app.core.async_channel import run_channel
from app.gateway.auth import (
    GatewayAuthContext,
    federation_capability_allowed,
    require_federation_capability,
    verify_gateway_access,
)
from app.gateway.federation.policy import Capability
from app.gateway.proxy_upstream import (
    UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
    UpstreamResponseBody,
    budgeted_realtime_response,
    forward_realtime_body,
    send_upstream_request,
)
from app.gateway.runtime.service_plugins.runtime import PluginCommandEndpoint
from app.gateway.server.service_plugin_proxy import (
    _ServiceResponse,
    _ServiceRoute,
    _watch_access,
    plugin_events_response,
    plugin_gateway_route,
)
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.schemas.gateway.plugin_commands import (
    PluginCommandCallRequest,
    PluginCommandCancelRequest,
    PluginCommandInstanceRequest,
    PluginCommandSnapshotDTO,
    PluginContributionTarget,
)
from app.schemas.gateway.service_plugin import PluginBinding
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import event_responses

router = APIRouter()
Auth = Annotated[GatewayAuthContext, Depends(verify_gateway_access)]


@contextmanager
def command_target(
    request: Request, payload: PluginCommandInstanceRequest, auth: GatewayAuthContext,
) -> Iterator[_ServiceRoute | PluginBinding]:
    authorize_command(request, auth)
    with plugin_gateway_route(request, payload, auth) as remote:
        if remote is not None:
            yield replace(remote, instance_id=payload.instance_id)
            return
        if payload.workspace_id is not None:
            target = request.app.state.registry.resolve((payload.gateway_id, payload.workspace_id))
            if target.connection_kind != "local":
                raise LookupError("插件命令不属于原生工作区")
        yield PluginBinding(package_id=payload.package_id, package_version=payload.package_version,
            plugin_id=payload.plugin_id, workspace_id=payload.workspace_id, enabled=True)


@contextmanager
def command_route(request: Request, payload: PluginCommandCancelRequest, auth: GatewayAuthContext,
                  *, cancel: bool) -> Iterator[tuple[_ServiceRoute, PluginCommandEndpoint | None]]:
    with command_target(request, payload, auth) as target:
        if isinstance(target, _ServiceRoute):
            yield target, None
            return
        endpoint = request.app.state.service_plugins.command_endpoint(
            target, instance_id=payload.instance_id, command_id=payload.command_id,
            registration_id=payload.registration_id, request_id=get_request_id(request), cancel=cancel,
        )
        yield _ServiceRoute(endpoint.url, endpoint.headers, endpoint.stopped,
            payload.instance_id, payload.gateway_id), endpoint


def _contribution_access(request: Request, payload: PluginContributionTarget, auth: GatewayAuthContext) -> None:
    require_federation_capability(request, auth, "read")
    if payload.workspace_id is not None:
        target = request.app.state.registry.resolve((payload.gateway_id, payload.workspace_id))
        if target.connection_kind != "local":
            raise LookupError("贡献快照必须由目标 Gateway 的原生工作区解释")


def _authorized_snapshot(request: Request, payload: PluginContributionTarget,
                         auth: GatewayAuthContext) -> PluginCommandSnapshotDTO:
    snapshot = request.app.state.service_plugins.command_snapshot(payload.workspace_id)
    publications = []
    for publication in snapshot.publications:
        commands = [command for command in publication.commands if all(
            federation_capability_allowed(request, auth, capability)
            for capability in cast(list[Capability], ["send", *command.required_capabilities]))]
        ids = {command.id for command in commands}
        publications.append(publication.model_copy(update={"commands": commands,
            "registrations": [entry for entry in publication.registrations if entry.command_id in ids],
            "menus": [entry for entry in publication.menus if entry.command_id in ids],
            "keybindings": [entry for entry in publication.keybindings if entry.command_id in ids]}))
    return snapshot.model_copy(update={"publications": publications})


@router.post("/api/gateway/service-plugins/commands/publications")
async def publications(payload: PluginContributionTarget, request: Request,
                       auth: Auth) -> APIResponse[PluginCommandSnapshotDTO]:
    try:
        with plugin_gateway_route(request, payload, auth) as remote:
            require_federation_capability(request, auth, "read")
            if remote is None:
                _contribution_access(request, payload, auth)
                snapshot = _authorized_snapshot(request, payload, auth)
            else:
                response = await request.app.state.service_plugins.client.post(remote.url, headers=remote.headers,
                    json=payload.model_dump(mode="json", exclude={"gateway_connection_id"}))
                response.raise_for_status()
                envelope = APIResponse[PluginCommandSnapshotDTO].model_validate(response.json())
                snapshot = envelope.data
                if envelope.request_id != get_request_id(request) or remote.stopped.is_set():
                    raise LookupError("原贡献快照路由已失效或回执不属于原请求")
            if snapshot is None or (snapshot.gateway_id, snapshot.workspace_id) != (payload.gateway_id, payload.workspace_id):
                raise ValueError("贡献快照不属于原 Gateway／工作区")
            require_federation_capability(request, auth, "read")
            return APIResponse(data=snapshot, request_id=get_request_id(request))
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except httpx.HTTPStatusError as error:
        raise HTTPException(error.response.status_code, error.response.json().get("detail")) from error
@router.post("/api/gateway/service-plugins/commands/events", response_class=StreamingResponse,
    responses=event_responses("原绑定的完整命令贡献快照", {"snapshot": PluginCommandSnapshotDTO}))
async def publication_events(payload: PluginContributionTarget, request: Request, auth: Auth) -> StreamingResponse:
    references = ExitStack()
    body: UpstreamResponseBody | None = None
    handed_off = False
    try:
        remote = references.enter_context(plugin_gateway_route(request, payload, auth))
        require_federation_capability(request, auth, "read")
        if remote is None:
            _contribution_access(request, payload, auth)
            owner = request.app.state.service_plugins

            async def frames() -> AsyncIterator[str]:
                while True:
                    # 先捕获唤醒对象再读取快照，不在 yield 之间丢掉配置提交。
                    changed = owner.changed
                    policy_changed = request.app.state.federation_policy_store.changed
                    if stopped.is_set() or not federation_capability_allowed(request, auth, "read"):
                        return
                    snapshot = _authorized_snapshot(request, payload, auth)
                    yield encode_event('snapshot', snapshot)
                    await run_channel(changed.wait(), policy_changed.wait())

            source = stream_events_with_heartbeat(frames(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
                                               close_source_on_exit=True)
            stopped = asyncio.Event()
            registry = request.app.state.registry

            def check() -> None:
                try:
                    _contribution_access(request, payload, auth)
                except (HTTPException, LookupError):
                    stopped.set()

            registry.add_commit_observer(check)
            references.callback(registry.remove_commit_observer, check)
        else:
            client = request.app.state.streaming_http_client
            upstream = client.build_request("POST", remote.url, headers={**remote.headers, "Accept-Encoding": "identity"},
                json=payload.model_dump(mode="json", exclude={"gateway_connection_id"}), timeout=None)
            response = await send_upstream_request(client, upstream,
                response_headers_timeout_seconds=UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS)
            body = UpstreamResponseBody(response)
            response = await budgeted_realtime_response(response)
            if not response.is_success:
                raise HTTPException(response.status_code, response.json().get("detail"))
            if (response.headers.get("X-Request-ID") != get_request_id(request)
                or response.headers.get("content-type", "").split(";", 1)[0] != "application/x-ndjson"):
                raise ValueError("贡献事件流回执的请求身份或协议不符")
            source, stopped = forward_realtime_body(body), remote.stopped
        result = plugin_events_response(source, request=request, auth=auth, stopped=stopped,
            close=references.close, body=body, capabilities=("read",))
        handed_off = True
        return result
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    finally:
        if not handed_off:
            try:
                if body is not None:
                    await body.aclose()
            finally:
                references.close()


def authorize_command(request: Request, auth: GatewayAuthContext,
                      endpoint: PluginCommandEndpoint | None = None) -> tuple[Capability, ...]:
    required: tuple[Capability, ...] = ("send", "read")
    if endpoint is not None:
        required = tuple(dict.fromkeys((*required, *endpoint.required_capabilities)))
    for capability in required:
        require_federation_capability(request, auth, capability)
    return required


class _CommandBody(UpstreamResponseBody):
    async def events(self, payload: PluginCommandCallRequest, request_id: str, deadline: float,
                     validator: Draft202012Validator | None) -> AsyncIterator[bytes]:
        sequence, terminal = 0, False
        try:
            async with asyncio.timeout_at(deadline):
                async for line in self._response.aiter_lines():
                    event = PluginCommandEventDTO.model_validate_json(line)
                    if (terminal or (event.instance_id, event.registration_id, event.command_id,
                        event.call_id, event.request_id, event.sequence) != (
                        payload.instance_id, payload.registration_id, payload.command_id,
                        payload.call_id, request_id, sequence + 1)):
                        raise ValueError("命令事件不属于原调用或顺序不符；结果不得重放")
                    if (sequence == 0) != (event.kind == "started"):
                        raise ValueError("命令必须以唯一 started 事件开始")
                    sequence = event.sequence
                    if event.kind == "result" and validator is not None:
                        validator.validate(event.result)
                    terminal = event.kind in {"result", "error", "cancelled"}
                    yield (event.model_dump_json() + "\n").encode()
                if not terminal:
                    raise ValueError("命令通道中断，结果未知；不得自动重放")
        finally:
            await self.aclose()


@router.post("/api/gateway/service-plugins/commands/registrations")
async def registrations(payload: PluginCommandInstanceRequest, request: Request,
                        auth: Auth) -> APIResponse[PluginCommandRegistrationsDTO]:
    try:
        with command_target(request, payload, auth) as target:
            owner = request.app.state.service_plugins
            if isinstance(target, PluginBinding):
                data = owner.command_registrations(target, payload.instance_id)
            else:
                body = payload.model_dump(mode="json", exclude={"gateway_connection_id"})
                response = await owner.client.post(target.url, json=body, headers=target.headers)
                response.raise_for_status()
                if target.stopped.is_set():
                    raise LookupError("原命令路由已退役")
                envelope = APIResponse[PluginCommandRegistrationsDTO].model_validate(response.json())
                if envelope.request_id != get_request_id(request):
                    raise ValueError("远端命令注册回执不属于原请求")
                data = envelope.data
                if data is None:
                    raise ValueError("远端没有返回命令注册")
                if data.instance_id != payload.instance_id:
                    raise ValueError("远端命令注册不属于原实例")
            authorize_command(request, auth)
            return APIResponse(data=data, request_id=get_request_id(request))
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except httpx.HTTPStatusError as error:
        raise HTTPException(error.response.status_code, error.response.json().get("detail")) from error


@router.post("/api/gateway/service-plugins/commands/cancel")
async def cancel(payload: PluginCommandCancelRequest, request: Request,
                 auth: Auth) -> APIResponse[PluginCommandCancelDTO]:
    try:
        with command_route(request, payload, auth, cancel=True) as (route, endpoint):
            authorize_command(request, auth, endpoint)
            body = payload.model_dump(mode="json", exclude={"gateway_connection_id"})
            response = await request.app.state.service_plugins.client.post(route.url, json=body, headers=route.headers)
            response.raise_for_status()
            if route.stopped.is_set():
                raise LookupError("原命令路由已退役")
            if route.remote:
                envelope = APIResponse[PluginCommandCancelDTO].model_validate(response.json())
                if envelope.request_id != get_request_id(request):
                    raise ValueError("远端命令取消回执不属于原请求")
                data = envelope.data
            else:
                data = PluginCommandCancelDTO.model_validate(response.json())
            if data is None:
                raise ValueError("远端没有返回命令取消回执")
            if (data.instance_id, data.call_id) != (payload.instance_id, payload.call_id):
                raise ValueError("取消回执不属于原调用")
            authorize_command(request, auth, endpoint)
            return APIResponse(data=data, request_id=get_request_id(request))
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except httpx.HTTPStatusError as error:
        raise HTTPException(error.response.status_code, error.response.json().get("detail")) from error


@router.post("/api/gateway/service-plugins/commands/call", response_model=None,
    response_class=StreamingResponse,
    responses={200: {"description": "具名插件命令的有序 JSON Lines 执行事件",
        "content": {"application/x-ndjson": {"schema": {"type": "string"},
            "x-ndjson-item": {"$ref": "#/components/schemas/PluginCommandEventDTO"}}}}})
async def call(payload: PluginCommandCallRequest, request: Request, auth: Auth) -> _ServiceResponse:
    deadline = asyncio.get_running_loop().time() + payload.remaining_ms / 1000
    routes = command_route(request, payload, auth, cancel=False)
    body: _CommandBody | None = None
    handed_off = False
    try:
        route, endpoint = routes.__enter__()
        required = authorize_command(request, auth, endpoint)
        validator = None
        if endpoint is not None:
            endpoint.arguments_validator.validate(payload.arguments)
            validator = endpoint.result_validator
        remaining_ms = int((deadline - asyncio.get_running_loop().time()) * 1000)
        if remaining_ms <= 0:
            raise TimeoutError("命令在准入期间已到期限")
        forwarded = payload.model_copy(update={"remaining_ms": remaining_ms})
        client = request.app.state.service_plugins.client
        upstream = client.build_request("POST", route.url,
            json=forwarded.model_dump(mode="json", exclude={"gateway_connection_id"}), headers=route.headers, timeout=None)
        response: httpx.Response | None = None

        def release_route() -> None:
            routes.__exit__(None, None, None)

        async def open_response() -> None:
            nonlocal response, body
            response = await send_upstream_request(client, upstream, response_headers_timeout_seconds=remaining_ms / 1000)
            body = _CommandBody(response, release_route)

        await run_channel(open_response(), _watch_access(request, auth, route.stopped, required))
        assert response is not None and body is not None
        if response.is_error:
            await response.aread()
            raise HTTPException(response.status_code, response.json().get("detail"))
        authorize_command(request, auth, endpoint)
        result = _ServiceResponse(body, request=request, auth=auth, route=route, response=response, capabilities=required)
        result.body_iterator = body.events(payload, get_request_id(request), deadline, validator)
        handed_off = True
        return result
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except (ValueError, ValidationError) as error:
        raise HTTPException(422, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except TimeoutError as error:
        raise HTTPException(504, str(error)) from error
    except httpx.RequestError as error:
        raise HTTPException(502, f"插件命令通道失败，结果未知，不得重放: {type(error).__name__}") from error
    finally:
        if not handed_off:
            if body is not None:
                await body.aclose()
            else:
                routes.__exit__(None, None, None)
