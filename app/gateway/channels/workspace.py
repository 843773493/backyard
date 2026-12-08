"""通道交接只使用 Workspace 原消息与操作查询入口。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

import httpx

from app.core.failures import failure_detail
from app.gateway.proxy_upstream import UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS
from app.gateway.registry import GatewayWorkspaceRegistry
from app.schemas.gateway.channels import (
    ChannelBindingRequestTarget,
    ChannelBindingTarget,
    ChannelChatIdentity,
    ChannelFailureDTO,
    ChannelInboundMessage,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.message import (
    ComposerInputAccepted,
    MessageSubmissionResultDTO,
)
from app.schemas.internal_v2.session import SessionMainThreadDTO
from app.schemas.internal_v2.turn import TurnHistoryPageDTO


@dataclass(frozen=True, slots=True)
class WorkspaceSubmissionResult:
    status: Literal["accepted", "not_received", "unknown"]
    turn_id: str | None = None
    failure: ChannelFailureDTO | None = None


class ChannelWorkspaceBridge:
    def __init__(self, *, registry: GatewayWorkspaceRegistry, client: httpx.AsyncClient) -> None:
        self._registry = registry
        self._client = client

    @asynccontextmanager
    async def _route(
        self, target: ChannelBindingTarget | ChannelBindingRequestTarget, request_id: str,
    ) -> AsyncIterator[tuple[str, dict[str, str]]]:
        resolved = self._registry.resolve_request_target(target.workspace_id, target.gateway_id)
        # 通道只归本 Gateway；SSH 工作区沿原本机 registry 路由访问。
        if resolved.gateway_id != self._registry.gateway_id:
            raise ValueError("通道不能绑定其他 Gateway 的工作区")
        url = self._registry.resolve_service_url(resolved.key, "workspace_api")
        headers = self._registry.target_request_headers(resolved)
        headers.update({"X-Request-ID": request_id, "X-BoxTeam-Gateway-Id": self._registry.gateway_id})
        lease = self._registry.acquire_route_reference(resolved.key, streaming=False)
        try:
            yield url.rstrip("/"), headers
        finally:
            self._registry.release_route_reference(lease, streaming=False)

    @staticmethod
    def _session_path(target: ChannelBindingTarget | ChannelBindingRequestTarget) -> str:
        return f"/api/v1/sessions/{quote(target.session_id, safe='')}"

    @classmethod
    def _thread_path(cls, target: ChannelBindingTarget) -> str:
        return cls._session_path(target) + f"/threads/{quote(target.thread_id, safe='')}"

    async def resolve_target(
        self, target: ChannelBindingRequestTarget, request_id: str,
    ) -> ChannelBindingTarget:
        async with self._route(target, request_id) as (url, headers):
            if not target.thread_id:
                response = await self._client.get(url + self._session_path(target) + "/main-thread", headers=headers,
                                                  timeout=UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS)
                response.raise_for_status()
                result = APIResponse[SessionMainThreadDTO].model_validate(response.json())
                if result.data is None or result.data.session_id != target.session_id:
                    raise ValueError("Workspace main Thread 回执归属错误")
                return target.persisted(result.data.thread_id)
            resolved = target.persisted(target.thread_id)
            # 精确历史入口负责真实 Thread 的访问和存在性；不复制 Backend 准入规则。
            response = await self._client.post(
                url + self._thread_path(resolved) + "/history", headers=headers,
                json={"turns": 1, "include": []}, timeout=UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            result = APIResponse[TurnHistoryPageDTO].model_validate(response.json())
            if result.data is None or result.data.thread_id != resolved.thread_id:
                raise ValueError("Workspace Thread 回执归属错误")
            return resolved

    @staticmethod
    def _accepted(value: ComposerInputAccepted, target: ChannelBindingTarget, operation_id: str) -> WorkspaceSubmissionResult:
        if (value.operation_id, value.session_id, value.thread_id) != (operation_id, target.session_id, target.thread_id):
            raise ValueError("Workspace 消息交接回执与原 operation／Thread 不一致")
        return WorkspaceSubmissionResult("accepted", value.turn_id)

    async def submit_message(
        self, target: ChannelBindingTarget, operation_id: str, chat: ChannelChatIdentity,
        inbound: ChannelInboundMessage, request_id: str,
    ) -> WorkspaceSubmissionResult:
        sent = False
        try:
            async with self._route(target, request_id) as (url, headers):
                sent = True
                response = await self._client.post(
                    url + self._thread_path(target) + "/messages", headers=headers,
                    timeout=UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
                    json={
                        "operation_id": operation_id, "run": {},
                        "message": {"role": "user", "content": inbound.text, "metadata": {
                            "channel_source": {
                                "gateway_id": target.gateway_id,
                                "package_id": chat.provider.package_id,
                                "plugin_id": chat.provider.plugin_id,
                                "provider_id": chat.provider.provider_id,
                                "account_id": chat.account_id,
                                "tenant_id": chat.tenant_id,
                                "conversation_kind": chat.conversation_kind,
                                "conversation_id": chat.conversation_id,
                                "topic_id": chat.topic_id,
                                "source_message_id": inbound.source_message_id,
                                "sender_id": inbound.sender.sender_id,
                                "sender_name": inbound.sender.display_name,
                            },
                        }},
                    },
                )
                response.raise_for_status()
                result = APIResponse[ComposerInputAccepted].model_validate(response.json())
                if result.data is None:
                    raise ValueError("Workspace 消息交接缺少接收回执")
                return self._accepted(result.data, target, operation_id)
        except (LookupError, RuntimeError, httpx.HTTPError, ValueError) as error:
            if not sent or isinstance(error, httpx.HTTPStatusError) and 400 <= error.response.status_code < 500:
                return WorkspaceSubmissionResult("not_received", failure=ChannelFailureDTO(
                    code="workspace_not_received", message=failure_detail(error, stage="channel-submit", label="Workspace 未接收消息"),
                ))
            # POST 已发出后不能因响应丢失重新提交；只查询原 operation。
            return await self.recover_submission(target, operation_id, request_id)

    async def recover_submission(
        self, target: ChannelBindingTarget, operation_id: str, request_id: str,
    ) -> WorkspaceSubmissionResult:
        try:
            async with self._route(target, request_id) as (url, headers):
                response = await self._client.get(
                    url + self._thread_path(target) + "/message-submissions/" + quote(operation_id, safe=""),
                    headers=headers, timeout=UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
                )
                response.raise_for_status()
                result = APIResponse[MessageSubmissionResultDTO].model_validate(response.json()).data
                if result is None or (result.session_id, result.thread_id, result.operation_id) != (
                    target.session_id, target.thread_id, operation_id,
                ):
                    raise ValueError("Workspace 操作查询回执归属错误")
                if result.status == "accepted" and result.accepted is not None:
                    return self._accepted(result.accepted, target, operation_id)
        except (LookupError, RuntimeError, httpx.HTTPError, ValueError) as error:
            # 查询失败不证明原提交未接收；未知不保留正文，也不自动重放。
            return WorkspaceSubmissionResult("unknown", failure=ChannelFailureDTO(
                code="workspace_submission_unknown", message=failure_detail(error, stage="channel-submission-query", label="Workspace 消息接收查询失败"),
            ))
        return WorkspaceSubmissionResult("unknown", failure=ChannelFailureDTO(
            code="workspace_submission_unknown", message="Workspace 消息接收结果未知，未自动重发。",
        ))
