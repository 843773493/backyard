from __future__ import annotations

import json
import logging
from base64 import urlsafe_b64encode
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, nullcontext

from httpx import HTTPStatusError, RequestError, TimeoutException

from app.abstractions.browser_resources import (
    BrowserAction,
    BrowserPluginDisabled,
    BrowserRequestError,
)
from app.abstractions.workspace_resources import (
    ResourceActivity,
    ResourceChanges,
    ResourceRevisionRejected,
    ResourceTransportGrantRejected,
)
from app.core.failures import mark_public_failure
from app.core.workspace_identity import validate_workspace_id
from app.protocol.codecs.browser import browser_page_to_json, browser_page_to_proto
from app.schemas.gateway.service_plugin import PluginBinding
from app.services.infrastructure.config.workspace_plugins import (
    workspace_plugin_bindings,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.gateway_client_common import GatewayCall
from app.services.infrastructure.gateway_plugin_transport import (
    PluginTransport,
    plugin_reply_service,
)

DEFAULT_BROWSER_REQUEST_TIMEOUT_SECONDS = 30
BROWSER_RUN_REQUEST_GRACE_SECONDS = 10
logger = logging.getLogger(__name__)
_ACTION_CALLS = {
    "read": GatewayCall.GET, "navigate": GatewayCall.POST, "click": GatewayCall.POST, "hover": GatewayCall.POST, "type": GatewayCall.POST,
    "drag": GatewayCall.POST, "dialog": GatewayCall.POST, "screenshot": GatewayCall.POST, "run": GatewayCall.POST,
    "resource-policy": GatewayCall.PATCH, "freeze": GatewayCall.POST, "wake": GatewayCall.POST, "discard": GatewayCall.POST,
    "device-profile": GatewayCall.PATCH, "agent-lock": GatewayCall.PATCH, "recording": GatewayCall.POST, "open-html": GatewayCall.POST, "start": GatewayCall.POST, "close": GatewayCall.POST,
}


class BrowserPluginClient:
    def __init__(
        self, *, workspace_id: str, config_service: ConfigService,
        gateway_url: str | None = None, binding: PluginBinding | None = None,
        activity: ResourceActivity | None = None,
    ) -> None:
        self._workspace_id = validate_workspace_id(workspace_id)
        self._activity = activity
        self._config_service = config_service
        self._transport = PluginTransport(
            requests=config_service.gateway_requests if gateway_url is None and config_service is not None else None,
            gateway_url=gateway_url, timeout=DEFAULT_BROWSER_REQUEST_TIMEOUT_SECONDS,
        )
        if binding is not None and (binding.package_id, binding.plugin_id) != ("backyard.developer-tools", "browser"):
            raise ValueError("Browser 客户端只能消费 backyard.developer-tools/browser 插件绑定")
        self._explicit_binding = binding
        self._binding: PluginBinding | None = None
        self._revision: str | None = None
        # 从原 owner 最近一次核实的资源事实获取选择，冷启动的 recover 也经此入口。
        self._network_profiles: dict[str, str] = {}

    def use_runtime(self) -> AbstractAsyncContextManager[None]:
        binding = self._current_binding()
        return self._activity.use_resource(binding.plugin_id) if self._activity is not None else nullcontext()

    async def aclose(self) -> None:
        await self._transport.aclose()

    def _current_binding(self) -> PluginBinding:
        if self._explicit_binding is not None:
            binding = self._explicit_binding
        else:
            snapshot = self._config_service.get_snapshot()
            if self._revision != snapshot.revision:
                bindings = workspace_plugin_bindings(snapshot.read_only, workspace_id=self._workspace_id)
                self._binding = next((item for item in bindings if item.package_id == "backyard.developer-tools"
                    and item.plugin_id == "browser"), None)
                self._revision = snapshot.revision
            binding = self._binding
        if binding is None or not binding.enabled or binding.workspace_id != self._workspace_id:
            raise BrowserPluginDisabled("当前工作区 Browser 插件未绑定或已关闭")
        return binding

    def browser_network(self, profile: str | None) -> dict[str, object] | None:
        return self._config_service.get_active_snapshot().browser_network(profile)

    def _network_query(self, browser_id: str) -> dict[str, str]:
        profile = self._network_profiles.get(browser_id)
        if profile is None:
            return {}
        try:
            current = self.browser_network(profile)
        except ValueError:
            # 活动实例继续使用原绑定。只有插件实际冷恢复时才要求匹配。
            return {}
        return {"network_revision": str(current["revision"])} if current else {}

    async def create_browser(
        self, *, browser_id: str, owner_revision: int, title: str, url: str,
        viewport: dict[str, int] | None = None, device_profile: str | None = None,
        device_orientation: str | None = None, persistent: bool = False, network: dict[str, object] | None = None,
    ) -> dict[str, object]:
        browser_record = await self._request_data(
            GatewayCall.POST,
            # 旧宿主不认识独立路径，不能忽略选路参数后直接访问页面。
            "/api/browsers/network-v1" if network else "/api/browsers",
            {
                **({"network": network} if network else {}),
                "workspace_id": self._workspace_id, "browser_id": browser_id,
                "owner_revision": owner_revision, "title": title, "url": url,
                "viewport": viewport, "device_profile": device_profile,
                "device_orientation": device_orientation, "persistent": persistent,
            },
        )
        return self._normalize_browser_record(browser_record)

    async def cancel_creation(self, resource_id: str, *, owner_revision: int) -> dict[str, object]:
        return await self._request_data(GatewayCall.POST, f"/api/browsers/{resource_id}/cancel-creation",
                                        {"owner_revision": owner_revision})

    async def get_resource(self, browser_id: str) -> dict[str, object]:
        browser_record = await self._request_data(
            GatewayCall.GET, f"/api/browsers/{browser_id}"
        )
        return self._normalize_browser_record(browser_record)

    async def list_resources(self, *, resource_ids: frozenset[str] | None = None) -> list[dict[str, object]]:
        if resource_ids == frozenset():
            return []
        query = None if resource_ids is None else [("resource_id", value) for value in sorted(resource_ids)]
        response = await self._json_request(GatewayCall.GET, "/api/browsers", query=query)
        data = response.get("data")
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise self._protocol_error("list.data", response)
        return [self._normalize_browser_record(item) for item in data]

    async def perform(
        self, browser_id: str, action: BrowserAction, payload: dict[str, object], *, actor: str,
    ) -> dict[str, object]:
        if action not in _ACTION_CALLS:
            raise ValueError(f"Browser 不支持操作: {action}")
        payload = dict(payload)
        source = payload.pop("_admitted_browser_activity", None) if actor == "agent" else None
        if action == "recording":
            if actor != "user:http" or payload.get("command") not in ("start", "pause", "resume", "stop"):
                raise ValueError("无效的浏览器录制操作")
            payload = dict(payload)
            if payload["command"] == "start":
                payload["max_bytes"] = self._config_service.get_browser_recording_max_bytes()
        result = await self._request_data(
            _ACTION_CALLS[action], f"/api/browsers/{browser_id}/{action}",
            None if action == "read" else payload, actor=actor,
            query={**self._network_query(browser_id), **{key: str(payload[key])
                   for key in ("tab_id", "runtime_generation") if action == "read" and key in payload}},
            activity_source=source,
        )
        return self._normalize_browser_record_envelope(result)

    async def changes(self) -> AsyncIterator[ResourceChanges]:
        if self._activity is not None:
            await self._activity.wait_until_active("browser_context")
        binding = self._current_binding()
        async with self._transport.observe(binding, "/api/browsers/events") as response:
            response.raise_for_status()
            if not response.headers.get("content-type", "").startswith("application/x-ndjson"):
                raise self._protocol_error("changes.content_type", response.headers.get("content-type"))
            async for line in response.aiter_lines():
                event = json.loads(line)
                if event.get("type") == "heartbeat":
                    continue
                if event.get("type") != "event" or event.get("event") != "resources_changed":
                    raise self._protocol_error("changes.event", event)
                resource_ids = event["data"]["resource_ids"]
                if resource_ids is not None and (not isinstance(resource_ids, list)
                    or not all(isinstance(value, str) and value for value in resource_ids)):
                    raise self._protocol_error("changes.resource_ids", event)
                yield None if resource_ids is None else frozenset(resource_ids)

    async def stop_resource(
        self, browser_id: str, *, reason: str | None = None
    ) -> dict[str, object]:
        close_receipt = await self._request_data(
            GatewayCall.EMPTY_POST, f"/api/browsers/{browser_id}/close"
        )
        return self._normalize_browser_record_envelope(close_receipt)

    async def delete_resource(self, browser_id: str) -> dict[str, object]:
        delete_receipt = await self._request_data(
            GatewayCall.DELETE, f"/api/browsers/{browser_id}"
        )
        return self._normalize_browser_record_envelope(delete_receipt)

    async def sync_owner_revision(
        self, browser_id: str, owner_revision: int, *, for_stop: bool, for_delete: bool = False,
    ) -> None:
        path = f"/api/browsers/{browser_id}/owner-revision"
        try:
            data = await self._request_data(GatewayCall.POST, path, {
                "owner_revision": owner_revision, "for_stop": for_stop, **({"for_delete": True} if for_delete else {}),
            })
        except BrowserRequestError as error:
            payload = error.payload
            if (not for_delete or error.status != 409 or error.path != path or not isinstance(payload, dict)
                    or payload.get("code") != "browser_recording_blocks_delete"
                    or payload.get("operation_outcome") != "not_dispatched"):
                raise
            current = self._normalize_browser_record(payload["browser"])
            if (current["browser_id"] != browser_id or current["workspace_id"] != self._workspace_id
                    or current["transport_owner_revision"] != owner_revision - 1):
                raise
            raise ResourceRevisionRejected("工作区 Chromium 正在录制，请先停止并保存录制再删除") from error
        browser = self._normalize_browser_record(data)
        if (
            browser["browser_id"] != browser_id or browser["workspace_id"] != self._workspace_id
            or browser["transport_owner_revision"] != owner_revision
        ):
            raise self._protocol_error("owner_revision.receipt", data)

    async def issue_transport_grant(
        self, browser_id: str, *, owner_revision: int,
    ) -> dict[str, object]:
        path = f"/api/browsers/{browser_id}/transport-grant"
        try:
            return await self._request_data(
                GatewayCall.POST, path, {"owner_revision": owner_revision},
                include_transport_services=True, query=self._network_query(browser_id),
            )
        except BrowserRequestError as error:
            payload = error.payload
            if (
                error.method != "POST" or error.path != path or error.status != 409
                or not isinstance(payload, dict)
                or payload.get("code") != "browser_transport_grant_rejected"
                or payload.get("operation_outcome") != "rejected"
            ):
                raise
            message = payload.get("error")
            browser = payload.get("browser")
            if not isinstance(message, str) or not message.strip() or not isinstance(browser, dict):
                raise
            # 正式拒绝也必须携带可核身份、状态与非旧版本；普通 409 没有这项证明。
            browser_record = self._normalize_browser_record(browser)
            revision = browser_record["transport_owner_revision"]
            if (
                browser_record.get("browser_id") != browser_id
                or browser_record.get("workspace_id") != self._workspace_id
                or browser_record.get("reconciliation_status") != "verified"
                or not isinstance(revision, int)
                or isinstance(revision, bool)
                or revision < owner_revision
                or (browser_record.get("status") == "running" and revision == owner_revision)
            ):
                raise
            raise ResourceTransportGrantRejected(message, snapshot=browser_record) from error

    def _normalize_browser_record(self, data: dict[str, object]) -> dict[str, object]:
        try:
            record = browser_page_to_json(browser_page_to_proto(data))
            binding = record.get("network_binding")
            browser_id = str(record["browser_id"])
            if binding is not None and (
                not isinstance(binding, dict) or binding.get("version") != 1
                or not isinstance(binding.get("profile"), str) or not isinstance(binding.get("revision"), str)
            ):
                raise ValueError("浏览器网络绑定无效")
            if binding is None or record["status"] == "deleted" or (
                record["status"] in {"closed", "failed"} and not record.get("persistent")
            ):
                self._network_profiles.pop(browser_id, None)
            else:
                self._network_profiles[browser_id] = binding["profile"]
            return record
        except (TypeError, ValueError, OverflowError) as exc:
            raise self._protocol_error("browser", data, cause=exc) from exc

    def _normalize_browser_record_envelope(
        self, data: dict[str, object]
    ) -> dict[str, object]:
        browser = data.get("browser")
        if not isinstance(browser, dict):
            raise self._protocol_error("envelope.browser", data)
        return {**data, "browser": self._normalize_browser_record(browser)}

    async def _request_data(
        self, call: GatewayCall, path: str, payload: dict[str, object] | None = None,
        *, actor: str | None = None, include_transport_services: bool = False,
        query: dict[str, str] | list[tuple[str, str]] | None = None, activity_source: object = None,
    ) -> dict[str, object]:
        response = await self._json_request(call, path, payload, actor=actor, query=query,
            activity_source=activity_source, include_transport_services=include_transport_services)
        data = response.get("data")
        if not isinstance(data, dict):
            raise self._protocol_error("record.data", None if include_transport_services else response)
        return data

    @staticmethod
    def _protocol_error(
        stage: str, response: object, *, cause: Exception | None = None,
    ) -> TypeError | ValueError | OverflowError:
        logger.error("Browser 传输响应协议错误: stage=%s response=%r", stage, response, exc_info=cause)
        message = f"浏览器管理器响应协议错误: stage={stage}；请查看工作区浏览器服务日志"
        if isinstance(cause, ValueError):
            return mark_public_failure(ValueError(message))
        if isinstance(cause, OverflowError):
            return mark_public_failure(OverflowError(message))
        return mark_public_failure(TypeError(message))

    async def _json_request(
        self,
        call: GatewayCall,
        path: str,
        payload: dict[str, object] | None = None,
        *, actor: str | None = None, include_transport_services: bool = False,
        query: dict[str, str] | list[tuple[str, str]] | None = None, activity_source: object = None,
    ) -> dict[str, object]:
        method = call.method
        binding = self._current_binding()
        timeout_seconds = self._request_timeout_seconds(method, path, payload)
        try:
            headers = {}
            if actor is not None:
                headers["X-Backyard-Actor"] = actor
            if activity_source is not None:
                headers["X-Backyard-Browser-Activity"] = urlsafe_b64encode(
                    json.dumps(activity_source, separators=(",", ":")).encode(),
                ).decode()
            # 传输截止只表示回执未知，不能据此宣称服务端操作已经终止。
            response = await self._transport.request(
                binding, call, path, payload, query=query.items() if isinstance(query, dict) else query or (),
                headers=headers, timeout=timeout_seconds,
            )
            response_body = response.content
        except (TimeoutError, TimeoutException) as exc:
            requested_timeout_ms = (
                payload.get("timeoutMs")
                if isinstance(payload, dict)
                else None
            )
            timeout_ms = (
                requested_timeout_ms
                if isinstance(requested_timeout_ms, int) and requested_timeout_ms > 0
                else timeout_seconds * 1000
            )
            raise BrowserRequestError(
                method=method,
                path=path,
                status=408,
                payload={
                    "code": "browser_tool_timeout",
                    "error": (
                        "浏览器管理器操作超时: "
                        f"method={method}, timeoutMs={timeout_ms}；"
                        "没有原 owner 的结果回执，请先核实原资源，不要盲目重试"
                    ),
                    "retryable": False,
                    "recovery": "inspect_resource",
                    "timeout_ms": timeout_ms,
                },
            ) from exc
        except HTTPStatusError as exc:
            detail = exc.response.content.decode("utf-8", errors="replace")
            logger.exception(
                "Browser 传输 HTTP 请求失败: method=%s path=%s status=%s response=%s",
                method, path, exc.response.status_code, detail,
            )
            try:
                error_payload = json.loads(detail)
            except json.JSONDecodeError:
                error_payload = None
            if isinstance(error_payload, dict):
                raise BrowserRequestError(
                    method=method,
                    path=path,
                    status=exc.response.status_code,
                    payload=error_payload,
                ) from exc
            error = RuntimeError(
                f"浏览器管理器请求失败: method={method}, status={exc.response.status_code}；请查看工作区浏览器服务日志"
            )
            raise mark_public_failure(error) from exc
        except RequestError as exc:
            raise ConnectionError("浏览器管理器传输失败；请查看工作区浏览器服务日志") from exc
        try:
            result = json.loads(response_body.decode("utf-8"))
        except ValueError as exc:
            raise self._protocol_error("json", None if include_transport_services else response_body, cause=exc) from exc
        if not isinstance(result, dict):
            raise self._protocol_error("response", None if include_transport_services else result)
        if include_transport_services and isinstance(result.get("data"), dict):
            try:
                download = plugin_reply_service(binding, response.headers, service_id="http")
            except ValueError as exc:
                raise self._protocol_error("grant.service", None) from exc
            result["data"].update(
                service=download.model_copy(update={"service_id": "socket"}).model_dump(mode="json"),
                download_service=download.model_dump(mode="json"),
            )
        return result

    @staticmethod
    def _request_timeout_seconds(
        method: str,
        path: str,
        payload: dict[str, object] | None,
    ) -> int:
        if method == "POST" and path.endswith("/run"):
            requested_timeout_ms = (
                payload.get("timeoutMs")
                if isinstance(payload, dict)
                else None
            )
            if isinstance(requested_timeout_ms, int) and requested_timeout_ms > 0:
                # Browser 服务本身最多接受 60 秒；HTTP 客户端必须在该预算
                # 之外留出响应序列化和代理传输余量，否则默认 30 秒 HTTP 预算
                # 会先于浏览器的 timeoutMs 把一次合法调用截断。
                return max(
                    DEFAULT_BROWSER_REQUEST_TIMEOUT_SECONDS,
                    requested_timeout_ms // 1000 + BROWSER_RUN_REQUEST_GRACE_SECONDS,
                )
        return DEFAULT_BROWSER_REQUEST_TIMEOUT_SECONDS
