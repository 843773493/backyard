from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, nullcontext

from backyard.terminal.v1.terminal_pb2 import TerminalReadCursor, TerminalReadRequest
from google.protobuf.json_format import MessageToDict
from httpx import HTTPStatusError, RequestError, TimeoutException

from app.abstractions.terminal.resources import (
    TERMINAL_COMPLETION_GENERATION_CONFLICT,
    TERMINAL_EXECUTION_CAPACITY_CODE,
    TERMINAL_INDEPENDENT_REJECTIONS,
    IndependentTerminalCommand,
    ManagedTerminalCommand,
    TerminalCompletionSuperseded,
    TerminalPluginDisabled,
    TerminalRequestError,
    completed_on_create,
)
from app.abstractions.workspace_resources import (
    ResourceActivity,
    ResourceChanges,
    ResourceRequestNotDispatched,
)
from app.core.failures import mark_public_failure
from app.core.workspace_identity import validate_workspace_id
from app.protocol.codecs.terminal import (
    terminal_session_to_json,
    terminal_session_to_proto,
)
from app.protocol.realtime import REALTIME_ERROR_EVENT
from app.schemas.gateway.service_plugin import PluginBinding, PluginServiceReference
from app.services.infrastructure.config.workspace_plugins import (
    workspace_plugin_bindings,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.gateway_client_common import GatewayCall
from app.services.infrastructure.gateway_plugin_transport import (
    PluginTransport,
    plugin_reply_service,
)

DEFAULT_TERMINAL_REQUEST_TIMEOUT_SECONDS = 10
logger = logging.getLogger(__name__)


class TerminalPluginClient:
    def __init__(
        self, *, workspace_id: str, config_service: ConfigService | None = None,
        gateway_url: str | None = None, binding: PluginBinding | None = None,
        activity: ResourceActivity | None = None,
    ) -> None:
        self._workspace_id = validate_workspace_id(workspace_id)
        self._activity = activity
        if binding is not None and (binding.package_id, binding.plugin_id) != ("backyard.developer-tools", "terminal"):
            raise ValueError("Terminal 客户端只能消费 backyard.developer-tools/terminal 插件绑定")
        self._config_service = config_service
        self._transport = PluginTransport(
            requests=config_service.gateway_requests if gateway_url is None and config_service is not None else None,
            gateway_url=gateway_url, timeout=DEFAULT_TERMINAL_REQUEST_TIMEOUT_SECONDS,
        )
        self._explicit_binding = binding
        self._binding: PluginBinding | None = None
        self._revision: str | None = None

    @property
    def request_timeout_seconds(self) -> float:
        return DEFAULT_TERMINAL_REQUEST_TIMEOUT_SECONDS

    def use_runtime(self) -> AbstractAsyncContextManager[None]:
        binding = self._current_binding()
        return self._activity.use_resource(binding.plugin_id) if self._activity is not None else nullcontext()

    async def aclose(self) -> None:
        await self._transport.aclose()

    def _current_binding(self) -> PluginBinding:
        if self._explicit_binding is not None:
            binding = self._explicit_binding
        else:
            if self._config_service is None:
                raise ValueError("Terminal 必须使用原工作区配置中的明确插件绑定")
            snapshot = self._config_service.get_snapshot()
            if self._revision != snapshot.revision:
                bindings = workspace_plugin_bindings(snapshot.read_only, workspace_id=self._workspace_id)
                self._binding = next((item for item in bindings if item.package_id == "backyard.developer-tools"
                    and item.plugin_id == "terminal"), None)
                self._revision = snapshot.revision
            binding = self._binding
        if binding is None or not binding.enabled or binding.workspace_id != self._workspace_id:
            raise TerminalPluginDisabled("当前工作区 Terminal 插件未绑定或已关闭")
        return binding

    async def create_terminal(
        self,
        *,
        terminal_id: str,
        owner_revision: int,
        title: str,
        cwd: str,
        agent_id: str | None = None,
        cols: int = 100,
        rows: int = 30,
        managed: ManagedTerminalCommand | None = None,
        independent: IndependentTerminalCommand | None = None,
    ) -> dict[str, object]:
        payload = {
            "terminal_id": terminal_id,
            "owner_revision": owner_revision,
            "workspace_id": self._workspace_id,
            "agent_id": agent_id,
            "title": title,
            "cwd": cwd,
            "cols": cols,
            "rows": rows,
            **({"managed": managed} if managed is not None else {}),
            **({"independent": independent} if independent is not None else {}),
        }
        response = await self._json_request(GatewayCall.WRITE, "/api/terminals", payload)
        terminal = self._require_normalized_terminal_record(response)
        if managed is not None and (
            terminal.get("last_command") != managed["command"] or not terminal.get("last_command_status")
        ):
            raise ConnectionError(f"终端插件未确认受管命令，请核对插件版本和原终端: terminal_id={terminal_id}")
        if (terminal.get("status") == "deleted" or "completed_output" in terminal) and (
            managed is None or not managed.get("finish_within_ms") or managed["tty"]
            or (terminal["terminal_id"], terminal["workspace_id"], terminal["transport_owner_revision"])
            != (terminal_id, self._workspace_id, owner_revision)
            or not completed_on_create(terminal) or not isinstance(terminal.get("completed_output"), str)
        ):
            raise ConnectionError(f"终端插件的创建完成回执无效，请核实原终端: terminal_id={terminal_id}")
        return terminal

    async def get_resource(self, resource_id: str) -> dict[str, object]:
        response = await self._json_request(GatewayCall.READ, f"/api/terminals/{resource_id}")
        return self._require_normalized_terminal_record(response)

    async def list_resources(self, *, resource_ids: frozenset[str] | None = None) -> list[dict[str, object]]:
        if resource_ids == frozenset():
            return []
        path = "/api/terminals"
        response = (await self._json_request(GatewayCall.READ, path) if resource_ids is None else
                    await self._json_request(GatewayCall.READ, path, query=[("resource_id", value) for value in sorted(resource_ids)]))
        data = response.get("data")
        if not isinstance(data, list):
            raise self._protocol_error("list.data", response)
        result: list[dict[str, object]] = []
        for item in data:
            if not isinstance(item, dict):
                raise self._protocol_error("list.item", response)
            result.append(self._normalize_terminal_record(item))
        return result

    async def changes(self) -> AsyncIterator[ResourceChanges]:
        if self._activity is not None:
            await self._activity.wait_until_active("terminal")
        binding = self._current_binding()
        stage = "打开订阅"
        try:
            async with self._transport.observe(binding, "/api/terminals/events") as response:
                if response.is_error:
                    await response.aread()
                response.raise_for_status()
                if not response.headers.get("content-type", "").startswith("application/x-ndjson"):
                    raise self._protocol_error("changes.content_type", response.headers.get("content-type"))
                stage = "读取事件"
                async for line in response.aiter_lines():
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise self._protocol_error("changes.event", event)
                    if event.get("type") == "heartbeat":
                        continue
                    if event.get("type") == "event" and event.get("event") == REALTIME_ERROR_EVENT:
                        detail = event.get("data")
                        if not isinstance(detail, dict) or not isinstance(detail.get("status"), int):
                            raise self._protocol_error("changes.error", event)
                        raise TerminalRequestError(method="GET", path=response.request.url.path, status=detail["status"],
                            response_body=str(detail.get("message")))
                    if event.get("type") != "event" or event.get("event") != "terminals_changed":
                        raise self._protocol_error("changes.event", event)
                    data = event.get("data")
                    resource_ids = data.get("resource_ids", False) if isinstance(data, dict) else False
                    if resource_ids is not None and (not isinstance(resource_ids, list)
                        or not all(isinstance(value, str) and value for value in resource_ids)):
                        raise self._protocol_error("changes.resource_ids", data)
                    yield None if resource_ids is None else frozenset(resource_ids)
        except HTTPStatusError as error:
            raise TerminalRequestError(method="GET", path=error.request.url.path, status=error.response.status_code,
                response_body=error.response.content.decode("utf-8", errors="replace")) from error
        except TimeoutException as error:
            raise TimeoutError(f"终端状态事件流超时（{stage}，{type(error).__name__}）") from error
        except RequestError as error:
            raise ConnectionError(f"终端状态事件流断开（{stage}，{type(error).__name__}）；"
                                  "请查看 Gateway 和终端服务日志") from error
        raise ConnectionError("终端状态事件流已结束")

    async def read_terminal(
        self, terminal_id: str, *, cursor: TerminalReadCursor | None = None, observe_completion: bool = False,
    ) -> dict[str, object]:
        request = TerminalReadRequest(cursor=cursor, observe_completion=observe_completion)
        response = await self._json_request(
            # 确认完成会在终端 owner 持久化已读状态。
            GatewayCall.WRITE if observe_completion else GatewayCall.QUERY,
            f"/api/terminals/{terminal_id}/read", MessageToDict(request, preserving_proto_field_name=True),
        )
        return self._require_terminal_envelope(response)

    async def mark_terminal_backgrounded(
        self, terminal_id: str, *, source_execution_id: str | None,
    ) -> dict[str, object]:
        response = await self._json_request(
            GatewayCall.WRITE, f"/api/terminals/{terminal_id}/background",
            {"source_execution_id": source_execution_id},
        )
        return self._require_normalized_terminal_record(response)

    async def claim_terminal_completion_notification(
        self, terminal_id: str, *, completion_event_id: str, command_start_sequence: int,
    ) -> dict[str, object]:
        response = await self._json_request(
            GatewayCall.WRITE, f"/api/terminals/{terminal_id}/claim-completion-notification",
            {"completion_event_id": completion_event_id, "command_start_sequence": command_start_sequence},
        )
        return self._require_terminal_envelope(response)

    async def finish_terminal_completion_notification(
        self,
        terminal_id: str,
        *,
        completion_event_id: str,
        command_start_sequence: int,
        dispatched: bool,
    ) -> dict[str, object]:
        response = await self._json_request(
            GatewayCall.WRITE,
            f"/api/terminals/{terminal_id}/finish-completion-notification",
            {"completion_event_id": completion_event_id, "command_start_sequence": command_start_sequence,
             "dispatched": dispatched},
        )
        return self._require_terminal_envelope(response)

    async def write_terminal(
        self,
        *,
        terminal_id: str,
        data: str,
        source: str = "agent",
    ) -> dict[str, object]:
        response = await self._json_request(
            GatewayCall.WRITE,
            f"/api/terminals/{terminal_id}/write",
            {
                "data": data,
                "source": source,
            },
        )
        return self._require_normalized_terminal_record(response)

    async def stop_resource(
        self,
        resource_id: str,
        *,
        reason: str | None = None,
    ) -> dict[str, object]:
        response = await self._json_request(
            GatewayCall.WRITE_WITHOUT_BODY if reason is None else GatewayCall.WRITE,
            f"/api/terminals/{resource_id}/kill",
            None if reason is None else {"reason": reason},
        )
        return self._require_terminal_envelope(response)

    async def delete_resource(self, resource_id: str) -> dict[str, object]:
        response = await self._json_request(GatewayCall.DELETE, f"/api/terminals/{resource_id}")
        return self._require_terminal_envelope(response)

    async def cancel_creation(self, resource_id: str, *, owner_revision: int) -> dict[str, object]:
        response = await self._json_request(GatewayCall.WRITE, f"/api/terminals/{resource_id}/cancel-creation",
                                            {"owner_revision": owner_revision})
        data = response.get("data")
        if not isinstance(data, dict):
            raise self._protocol_error("cancel_creation.data", response)
        return data

    async def sync_owner_revision(
        self, resource_id: str, owner_revision: int, *, for_stop: bool,
        retained_associations: list[str | None] | None = None,
    ) -> None:
        await self._json_request(
            GatewayCall.WRITE, f"/api/terminals/{resource_id}/owner-revision",
            {"owner_revision": owner_revision, "for_stop": for_stop, "retained_associations": retained_associations},
        )

    async def issue_transport_grant(
        self, resource_id: str, *, owner_revision: int, association: str | None,
    ) -> dict[str, object]:
        service: list[PluginServiceReference] = []
        result = await self._json_request(
            GatewayCall.WRITE, f"/api/terminals/{resource_id}/transport-grant",
            {"owner_revision": owner_revision, "association": association}, service=service,
        )
        data = result.get("data")
        if not isinstance(data, dict):
            raise self._protocol_error("grant.data", None)
        if len(service) != 1:
            raise self._protocol_error("grant.service", None)
        return {**data, "service": service[0].model_dump(mode="json")}

    def _require_normalized_terminal_record(
        self, response: dict[str, object]
    ) -> dict[str, object]:
        data = response.get("data")
        if not isinstance(data, dict):
            raise self._protocol_error("record.data", response)
        return self._normalize_terminal_record(data)

    def _require_terminal_envelope(self, response: dict[str, object]) -> dict[str, object]:
        data = response.get("data")
        if not isinstance(data, dict):
            raise self._protocol_error("envelope.data", response)
        terminal = data.get("terminal")
        if not isinstance(terminal, dict):
            raise self._protocol_error("envelope.terminal", response)
        terminal_envelope = dict(data)
        terminal_envelope["terminal"] = self._normalize_terminal_record(terminal)
        return terminal_envelope

    def _normalize_terminal_record(self, data: dict[str, object]) -> dict[str, object]:
        try:
            normalized = terminal_session_to_json(terminal_session_to_proto(data))
        except (TypeError, ValueError, OverflowError) as exc:
            raise self._protocol_error("terminal", data, cause=exc) from exc
        normalized.pop("attach_url", None)
        return normalized

    @staticmethod
    def _protocol_error(
        stage: str, response: object, *, cause: Exception | None = None,
    ) -> TypeError | ValueError | OverflowError:
        logger.error("终端传输响应协议错误: stage=%s response=%r", stage, response, exc_info=cause)
        message = f"终端管理器响应协议错误: stage={stage}；请查看工作区终端服务日志"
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
        *, service: list[PluginServiceReference] | None = None,
        query: list[tuple[str, str]] | None = None,
    ) -> dict[str, object]:
        method = call.method
        binding = self._current_binding()
        try:
            response = await self._transport.request(binding, call, path, payload, query=query or ())
            response_body = response.content
        except HTTPStatusError as exc:
            detail = exc.response.content.decode("utf-8", errors="replace")
            logger.exception(
                "终端传输 HTTP 请求失败: method=%s path=%s status=%s response=%s",
                method, path, exc.response.status_code, detail,
            )
            error = TerminalRequestError(
                method=method, path=path, status=exc.response.status_code, response_body=detail,
                package_version=binding.package_version,
            )
            if method == "POST" and path == "/api/terminals":
                try:
                    payload = json.loads(detail)
                except json.JSONDecodeError:
                    payload = None
                if isinstance(payload, dict):
                    error.creation_receipt = payload.get("creation_receipt")
                    limit = payload.get("limit")
                    if isinstance(code := payload.get("code"), str):
                        error.independent_rejection = TERMINAL_INDEPENDENT_REJECTIONS.get(code)
                    if payload.get("code") == TERMINAL_EXECUTION_CAPACITY_CODE and type(limit) is int and limit > 0:
                        error.capacity_limit = limit
            elif method == "POST" and exc.response.status_code == 409:
                try:
                    payload = json.loads(detail)
                except json.JSONDecodeError:
                    payload = None
                code = payload.get("code") if isinstance(payload, dict) else None
                action = path.rsplit("/", 1)[-1]
                if action == "write" and code == "terminal_input_not_accepted":
                    raise ResourceRequestNotDispatched("原终端当前不能接纳输入，请查询其状态。") from exc
                if action == "write" and code == "terminal_independent_input_not_allowed":
                    raise ResourceRequestNotDispatched("独立后台命令只支持读取输出，不能写入输入。") from exc
                if action in {"claim-completion-notification", "finish-completion-notification"} and (
                    code == TERMINAL_COMPLETION_GENERATION_CONFLICT
                ):
                    raise TerminalCompletionSuperseded("原终端完成事件已被新的命令代替。") from exc
            raise error from exc
        except TimeoutException as exc:
            raise TimeoutError("终端管理器传输超时") from exc
        except RequestError as exc:
            raise ConnectionError("终端管理器传输失败；请查看工作区终端服务日志") from exc
        if service is not None:
            try:
                service.append(plugin_reply_service(binding, response.headers, service_id="socket"))
            except ValueError as exc:
                raise self._protocol_error("grant.service", None) from exc
        try:
            result = json.loads(response_body.decode("utf-8"))
        except ValueError as exc:
            raise self._protocol_error("json", response_body if service is None else None, cause=exc) from exc
        if not isinstance(result, dict):
            raise self._protocol_error("response", result if service is None else None)
        return result
