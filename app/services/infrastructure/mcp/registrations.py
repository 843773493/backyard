"""注册意图只持有候选摘要及有界回执，定义和连接统一由原目录发布。"""

from __future__ import annotations

import asyncio
import re
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlparse
from uuid import uuid4

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.domain.itemized.hashing import sha256_jcs
from app.schemas.internal_v2.config import ConfigSourceEditRequest
from app.schemas.internal_v2.mcp import (
    McpConnectionRequestDTO,
    McpRegistrationDTO,
    McpRegistrationRequestDTO,
    McpServerDefinitionDTO,
    McpWorkspaceTargetDTO,
)
from app.services.infrastructure.config.source_document import (
    is_source_placeholder,
    remove_source_value,
    set_source_value,
)
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.mcp.config import McpServerConfig

if TYPE_CHECKING:
    from app.services.infrastructure.mcp.catalog_owner import McpCatalogOwner
    from app.services.infrastructure.mcp.connection_service import McpConnectionService


_SOURCE = "workspace_root_mutable_override"
_Actor = Literal["agent", "user"]


@dataclass(frozen=True)
class _Plan:
    receipt: McpRegistrationDTO
    server: McpServerConfig | None
    edit: ConfigSourceEditRequest | None
    connect: bool
    stop_ref: str | None


def _suggest(definition: McpServerDefinitionDTO, existing: set[str]) -> str:
    source = definition.display_name or urlparse(definition.url or "").hostname or definition.command
    if not source and definition.service:
        source = definition.service.plugin_id
    stem = re.sub(r"[^a-zA-Z0-9_.-]+", "-", source or "").strip("._-")[:54] or "mcp"
    if not stem[0].isalpha() or len(stem) < 2:
        stem = "mcp-" + stem
    name = stem
    index = 1
    while name in existing:
        index += 1
        name = f"{stem}-{index}"
    return name


def _source_definition(definition: McpServerDefinitionDTO, target: McpWorkspaceTargetDTO) -> dict[str, object]:
    raw: dict[str, object] = {"enabled": definition.enabled}
    service = definition.service
    if definition.transport != "stdio" and (definition.command or definition.args or definition.cwd or definition.env):
        raise ValueError("只有 stdio 允许命令参数")
    if definition.transport == "streamable_http":
        if service or not definition.url:
            raise ValueError("外部服务必须指定 URL，不能绑定插件")
        if any(ref.gateway_id != target.gateway_id for ref in definition.headers.values()):
            raise PermissionError("MCP 私有 Header 不能跨 Gateway 使用")
        names = [*definition.headers, *definition.plain_headers]
        if len({key.lower() for key in names}) != len(names):
            raise ValueError("重复的 MCP Header")
        if any(key.lower() in {"authorization", "proxy-authorization", "cookie", "x-api-key"}
               or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key)
               or "\n" in value or "\r" in value or "${" in value
               for key, value in definition.plain_headers.items()):
            raise ValueError("普通 Header 包含敏感名称或无效内容，请通过私有输入入口绑定")
        if "${" in definition.url or "${" in (definition.redirect_uri or ""):
            raise ValueError("注册服务必须明确实际 URL 和授权回调")
        raw.update(transport="streamable_http", url=definition.url)
        if names:
            raw["headers"] = {**definition.plain_headers, **{
                key: ref.model_dump(mode="json") for key, ref in definition.headers.items()
            }}
        if definition.redirect_uri:
            raw["oauth"] = {"redirect_uri": definition.redirect_uri}
    else:
        if definition.url or definition.redirect_uri or definition.headers or definition.plain_headers:
            raise ValueError("插件服务不允许附加外部地址或 Header")
        if not service or service.gateway_id != target.gateway_id or service.workspace_id not in (None, target.workspace_id):
            raise PermissionError("MCP 服务必须绑定目标 Gateway 和工作区的插件")
        raw.update(transport="plugin", service=service.model_dump(mode="json", exclude_none=True))
        if definition.transport == "stdio":
            raw["stdio"] = definition.model_dump(include={"command", "args", "cwd", "env"}, exclude_none=True)
    return raw


class McpRegistrations:
    def __init__(self, owner: McpCatalogOwner, connections: McpConnectionService) -> None:
        self._owner = owner
        self._connections = connections
        self._lock = asyncio.Lock()
        self._instance = uuid4().hex
        self._receipts: OrderedDict[str, tuple[McpWorkspaceTargetDTO, str, McpRegistrationDTO]] = OrderedDict()

    def receipt(self, operation_id: str, target: McpWorkspaceTargetDTO) -> McpRegistrationDTO:
        stored = self._receipts.get(operation_id)
        if stored is None or stored[0] != target:
            raise LookupError("未能核实此 MCP 注册操作，请检查原目标及配置来源回执，勿自动重试")
        return stored[2]

    async def preview(self, body: McpRegistrationRequestDTO, target: McpWorkspaceTargetDTO, *, actor: _Actor = "user") -> McpRegistrationDTO:
        if body.preview_id is not None:
            raise ValueError("预检不接受旧预览身份")
        return (await self._plan(body, target, actor)).receipt

    async def submit(self, body: McpRegistrationRequestDTO, target: McpWorkspaceTargetDTO, *, actor: _Actor = "user") -> McpRegistrationDTO:
        if not body.preview_id or body.target != target:
            raise PermissionError("MCP 注册需要原目标的预检结果")
        digest = sha256_jcs([actor, body.model_dump(mode="json")])
        async with self._lock:
            stored = self._receipts.get(body.operation_id)
            if stored is not None:
                if stored[1] != digest:
                    raise ConfigConflictError("MCP 操作身份已绑定另一项请求")
                return stored[2]
            plan = await self._plan(body, target, actor)
            receipt = plan.receipt
            if receipt.preview_id != body.preview_id:
                raise ConfigConflictError("MCP 服务、目标或配置基线已改变，请重新预览")
            # 预检及确认完成后，提交和回执必须一起结算，即使请求端已经离线。
            async def commit() -> None:
                server_id = receipt.server_id
                if body.action == "stop":
                    def admit_stop() -> None:
                        if self._stop_ref(self._check_registration(body)) != plan.stop_ref:
                            raise ConfigConflictError("托管命令已换代，请重新预览")

                    await self._owner.disconnect_server(server_id, admit=admit_stop)
                elif plan.edit is not None:
                    with self._owner.writing_registration(plan.server):
                        saved = await self._owner.registration_config.save_source_edit(
                            source_key=_SOURCE, gateway_id=plan.edit.gateway_id, request=plan.edit,
                        )
                    if not saved.edit or saved.edit.state != "active":
                        state = saved.edit.state if saved.edit else "unknown"
                        raise ConfigConflictError(f"MCP 来源尚未生效，操作 {body.operation_id} 状态为 {state}")
                else:
                    await self._owner.publish_temporary(server_id, plan.server)
                self._receipts[body.operation_id] = target, digest, receipt
                if len(self._receipts) > 512:
                    self._receipts.popitem(last=False)
                if plan.connect:
                    await self._connections.submit(McpConnectionRequestDTO(
                        operation_id="mcp_connect:" + digest[-64:], server_id=server_id, action="connect",
                    ))

            await run_cleanup_shielded(commit, propagate_cancel=True)
            return receipt

    def _check_registration(self, body: McpRegistrationRequestDTO) -> McpServerConfig:
        if not body.server_id:
            raise ValueError("操作必须指定 Server ID")
        current = self._owner.server_configuration(body.server_id)
        if current.registration is None or current.registration.registration_id != body.registration_id:
            raise ConfigConflictError("此服务来自配置来源或原注册已失效，请查看当前来源")
        return current

    def _stop_ref(self, current: McpServerConfig) -> str:
        row = next(server for server in self._owner.list_servers() if server.server_id == current.server_id)
        if "stop" not in row.available_actions or not row.connection_ref:
            raise ConfigConflictError("只能停止此工作区正在运行的托管命令")
        return row.connection_ref

    async def _plan(self, body: McpRegistrationRequestDTO, target: McpWorkspaceTargetDTO, actor: _Actor) -> _Plan:
        if body.target != target or target.workspace_id != self._connections.workspace_id or not target.gateway_id:
            raise PermissionError("MCP 注册目标与实际工作区不相符")
        action = body.action
        existing = set(self._owner.server_ids())
        current = None
        stop_ref = None
        definition = body.definition
        if action == "register":
            if body.registration_id is not None or definition is None:
                raise ValueError("新注册必须提供定义且不能指定注册身份")
            server_id = body.server_id or _suggest(definition, existing)
            if server_id in existing:
                raise ConfigConflictError(f"Server ID 已存在: {server_id}")
            persistent = body.persistent if body.persistent is not None else actor == "user"
            registration_id = sha256_jcs([self._instance, body.operation_id, server_id])[-32:]
            created_by = actor
        else:
            current = self._check_registration(body)
            metadata = current.registration
            assert metadata is not None and current.definition is not None
            server_id = current.server_id
            if (action == "edit") != (definition is not None):
                raise ValueError("仅编辑操作可替换原定义，编辑时需提供完整定义")
            if action == "retain" and metadata.persistent:
                raise ConfigConflictError("该服务已保留")
            if action == "stop":
                stop_ref = self._stop_ref(current)
            persistent = metadata.persistent or action == "retain"
            if body.persistent is not None and body.persistent != persistent:
                raise ValueError("保留临时服务需单独确认")
            definition = definition or current.definition
            if action in ("enable", "disable"):
                definition = definition.model_copy(update={"enabled": action == "enable"})
            registration_id = metadata.registration_id
            created_by = metadata.created_by
        if body.definition and any(is_source_placeholder(value) for value in definition.plain_headers.values()):
            public = current.public_definition() if current else None
            if not public or not current or not current.definition or definition.url != public.url:
                raise ConfigConflictError("目标地址已改变，请重新输入 Header")
            restored = dict(definition.plain_headers)
            for key, value in restored.items():
                if is_source_placeholder(value):
                    if public.plain_headers.get(key) != value:
                        raise ConfigConflictError("Header 占位与原服务不符，请重新输入")
                    restored[key] = current.definition.plain_headers[key]
            definition = definition.model_copy(update={"plain_headers": restored})
        name = definition.display_name or server_id
        raw = _source_definition(definition, target)
        raw["registration"] = {"registration_id": registration_id, "created_by": created_by, "display_name": name}
        server = None
        if action not in ("remove", "stop"):
            server = self._owner.parse_registration(server_id, raw)
            if not persistent:
                assert server.registration is not None
                server = replace(server, registration=replace(server.registration, persistent=False))
        edit = None
        baseline = None
        if persistent and action != "stop":
            config = self._owner.registration_config
            document = config.get_source_document(source_key=_SOURCE, gateway_id=target.gateway_id)
            if server_id in document.source_inherited.get("mcp", {}).get("servers", {}):
                raise ConfigConflictError("此 ID 已由上层来源定义，请在原来源管理继承及覆盖")
            path = ("settings", "workspace", "mcp", "servers", server_id)
            text = remove_source_value(document.jsonc, path) if server is None else set_source_value(document.jsonc, path, raw)
            edit = ConfigSourceEditRequest(
                gateway_id=target.gateway_id, workspace_id=target.workspace_id, source_key=_SOURCE, jsonc=text,
                base_file_digest=document.file_digest, base_layer_revision=document.layer_revision,
                base_layer_digest=document.layer_digest, expected_active_revision=document.active_revision,
                expected_active_digest=document.active_digest, idempotency_key="mcp-registration:" + body.operation_id,
            )
            candidate = await config.preflight_source_snapshot(source_key=_SOURCE, gateway_id=target.gateway_id, request=edit)
            baseline = [edit.model_dump(exclude={"jsonc"}), candidate.revision]
        preview_id = sha256_jcs([
            self._instance, actor, body.model_dump(mode="json", exclude={"preview_id"}), server_id, baseline, stop_ref,
            current.definition.model_dump(mode="json") if current and current.definition else None,
        ])
        receipt = McpRegistrationDTO(
            server_id=server_id, registration_id=registration_id, preview_id=preview_id,
            persistent=persistent, display_name=name, action=action,
        )
        return _Plan(receipt, server, edit, bool(server and server.enabled and server != current), stop_ref)
