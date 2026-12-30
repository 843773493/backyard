from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from langchain_mcp_adapters.sessions import Connection

from app.schemas.gateway.service_plugin import PluginBinding
from app.schemas.internal_v2.mcp import (
    McpPrivateHeaderRefDTO,
    McpServerDefinitionDTO,
    McpServiceReferenceDTO,
    require_mcp_http_url,
)
from app.services.infrastructure.config.source_document import redact_source_payload
from app.services.infrastructure.config.workspace_plugins import (
    workspace_plugin_bindings_for_root,
)
from app.services.infrastructure.mcp.private_inputs import require_header_binding

McpTransport = Literal["plugin", "streamable_http"]
_SERVER_ID_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9._-]{1,63}$")
_PLACEHOLDER_PATTERN = re.compile(r"\$\{([^}]+)\}")
_COMMON_FIELDS = frozenset({"enabled", "transport", "registration"})
_PLUGIN_FIELDS = _COMMON_FIELDS | frozenset({"service", "stdio"})
_HTTP_FIELDS = _COMMON_FIELDS | frozenset({"url", "headers", "oauth"})


@dataclass(frozen=True, slots=True)
class McpOAuthConfig:
    redirect_uri: str


@dataclass(frozen=True, slots=True)
class McpRegistration:
    registration_id: str
    created_by: Literal["user", "agent", "config"]
    display_name: str
    persistent: bool = True


@dataclass(frozen=True, slots=True)
class McpServerConfig:
    server_id: str
    enabled: bool
    transport: McpTransport
    connection: Connection | None
    oauth: McpOAuthConfig | None = None
    service: McpServiceReferenceDTO | None = None
    private_headers: tuple[McpPrivateHeaderRefDTO, ...] = ()
    registration: McpRegistration | None = field(default=None, compare=False)
    stdio: dict[str, object] | None = None
    # 只回显管理入口提交的未展开定义，绝不从 SDK 连接反推环境变量或私有值。
    definition: McpServerDefinitionDTO | None = field(default=None, compare=False, repr=False)

    def public_definition(self) -> McpServerDefinitionDTO | None:
        if self.definition is None or not self.definition.plain_headers:
            return self.definition
        masked = redact_source_payload(self.definition.plain_headers, ("settings", "workspace", "mcp", "servers", self.server_id, "headers"))
        return self.definition.model_copy(update={"plain_headers": masked})


def mcp_plugin_bindings(
    config: Mapping[str, object], *, workspace_root: Path | None, bindings: Sequence[PluginBinding] | None = None,
) -> tuple[PluginBinding, ...]:
    """候选 MCP 只依赖同一 Workspace 的已开启精确插件版本。"""
    if bindings is None:
        bindings = workspace_plugin_bindings_for_root(config, workspace_root=workspace_root)
    if not bindings:
        return ()
    return required_plugin_bindings(parse_mcp_server_configs(config.get("mcp"), workspace_root=workspace_root), bindings)


def required_plugin_bindings(
    servers: Sequence[McpServerConfig], bindings: Sequence[PluginBinding],
) -> tuple[PluginBinding, ...]:
    selected = {
        (server.service.package_id, server.service.plugin_id, server.service.workspace_id, server.service.package_version)
        for server in servers if server.enabled and server.service is not None
    }
    return tuple(
        item for item in bindings if item.enabled
        and (item.package_id, item.plugin_id, item.workspace_id, item.package_version) in selected
    )


def parse_mcp_server_configs(raw_config: object, *, workspace_root: Path | None) -> tuple[McpServerConfig, ...]:
    if raw_config is None:
        return ()
    if not isinstance(raw_config, dict):
        raise TypeError("mcp 配置必须是对象")
    if set(raw_config) - {"servers", "supervision"}:
        raise ValueError("mcp 配置只接受 servers 和 supervision")
    sealed_call_timeout_seconds(raw_config)
    raw_servers = raw_config.get("servers", {})
    if not isinstance(raw_servers, dict):
        raise TypeError("mcp.servers 必须是对象")
    servers: list[McpServerConfig] = []
    for server_id, raw_server in raw_servers.items():
        if not isinstance(server_id, str) or not _SERVER_ID_PATTERN.fullmatch(server_id):
            raise ValueError(f"MCP Server ID 格式无效: {server_id!r}")
        server = _parse_server(server_id, raw_server, workspace_root=workspace_root)
        metadata = raw_server.get("registration")
        if metadata is not None:
            registration = McpRegistration(**metadata)
            if registration.created_by not in ("user", "agent") or not registration.persistent:
                raise ValueError("持久 MCP 注册的来源或保留方式无效")
            headers = raw_server.get("headers", {})
            definition = McpServerDefinitionDTO(
                transport="stdio" if server.stdio is not None else server.transport,
                enabled=server.enabled, display_name=registration.display_name, service=server.service,
                url=raw_server.get("url"), redirect_uri=raw_server.get("oauth", {}).get("redirect_uri"),
                headers={ref.header_name: ref for ref in server.private_headers},
                plain_headers={key: value for key, value in headers.items() if isinstance(value, str)},
                **(server.stdio or {}),
            )
            server = replace(server, registration=registration, definition=definition)
        servers.append(server)
    return tuple(servers)


def sealed_call_timeout_seconds(raw_config: object) -> int:
    if raw_config is None:
        return 1800
    if not isinstance(raw_config, dict):
        raise TypeError("mcp 配置必须是对象")
    supervision = raw_config.get("supervision", {})
    if not isinstance(supervision, dict) or set(supervision) - {"sealed_call_timeout_seconds"}:
        raise ValueError("mcp.supervision 必须是仅包含受支持监督参数的对象")
    value = supervision.get("sealed_call_timeout_seconds", 1800)
    if type(value) is not int or not 1 <= value <= 86400:
        raise ValueError("mcp.supervision.sealed_call_timeout_seconds 必须是 1–86400 的整数")
    return value


def _parse_server(server_id: str, raw_server: object, *, workspace_root: Path | None) -> McpServerConfig:
    if not isinstance(raw_server, dict):
        raise TypeError(f"mcp.servers.{server_id} 必须是对象")
    enabled, transport = raw_server.get("enabled", False), raw_server.get("transport")
    if not isinstance(enabled, bool):
        raise TypeError(f"mcp.servers.{server_id}.enabled 必须是布尔值")
    if transport == "plugin":
        _reject_unknown_fields(server_id, raw_server, _PLUGIN_FIELDS)
        service = McpServiceReferenceDTO.model_validate(raw_server.get("service"))
        if workspace_root is None:
            raise ValueError("插件 MCP 服务必须处于显式工作区上下文")
        stdio = raw_server.get("stdio")
        if stdio is not None:
            if (service.package_id, service.plugin_id, service.service_id) != ("backyard.mcp-stdio", "stdio", "mcp") or not service.workspace_id:
                raise ValueError("本地命令需要目标工作区的 backyard.mcp-stdio 插件服务")
            if not isinstance(stdio, dict) or set(stdio) - {"command", "args", "cwd", "env"}:
                raise ValueError("MCP stdio 必须提供结构化命令")
            _required_string(stdio.get("command"), "stdio.command")
            env = stdio.get("env", {})
            if not isinstance(env, dict) or any(
                not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                or not isinstance(value, str) or not re.fullmatch(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}", value)
                for key, value in env.items()
            ):
                raise ValueError("stdio.env 只允许目标机环境引用 ${NAME}")
        return McpServerConfig(server_id, enabled, transport, None, service=service, stdio=stdio)
    if transport == "streamable_http":
        _reject_unknown_fields(server_id, raw_server, _HTTP_FIELDS)
        connection, private_headers = _parse_http_connection(server_id, raw_server, workspace_root=workspace_root)
        return McpServerConfig(server_id, enabled, transport, connection,
            oauth=_parse_oauth(server_id, raw_server, workspace_root=workspace_root),
            private_headers=private_headers)
    raise ValueError(f"mcp.servers.{server_id}.transport 仅支持 plugin 或 streamable_http；Backend 不再启动 stdio")


def _parse_oauth(server_id: str, raw_server: dict[str, object], *, workspace_root: Path | None) -> McpOAuthConfig | None:
    if "oauth" not in raw_server:
        return None
    oauth = raw_server["oauth"]
    if not isinstance(oauth, dict) or set(oauth) != {"redirect_uri"}:
        raise ValueError(f"mcp.servers.{server_id}.oauth 必须仅包含 redirect_uri")
    redirect_uri = _expand_value(_required_string(oauth["redirect_uri"],
        f"mcp.servers.{server_id}.oauth.redirect_uri"), workspace_root=workspace_root)
    require_mcp_http_url(redirect_uri, field=f"mcp.servers.{server_id}.oauth.redirect_uri")
    parsed = urlparse(redirect_uri)
    if parsed.fragment or parsed.username or parsed.password:
        raise ValueError(f"mcp.servers.{server_id}.oauth.redirect_uri 不得包含凭据或 fragment")
    headers = raw_server.get("headers", {})
    if isinstance(headers, dict) and any(str(key).lower() == "authorization" for key in headers):
        raise ValueError(f"mcp.servers.{server_id} 不得同时配置 OAuth 与 Authorization header")
    return McpOAuthConfig(redirect_uri=redirect_uri)


def _parse_http_connection(server_id: str, raw_server: dict[str, object], *, workspace_root: Path | None
                            ) -> tuple[Connection, tuple[McpPrivateHeaderRefDTO, ...]]:
    url = _expand_value(_required_string(raw_server.get("url"), f"mcp.servers.{server_id}.url"),
                        workspace_root=workspace_root)
    require_mcp_http_url(url, field=f"mcp.servers.{server_id}.url")
    parsed = urlparse(url)
    if parsed.username or parsed.password or parsed.fragment:
        raise ValueError(f"mcp.servers.{server_id}.url 不得包含凭据或 fragment")
    raw_headers = raw_server.get("headers", {})
    if not isinstance(raw_headers, dict):
        raise TypeError(f"mcp.servers.{server_id}.headers 必须是对象")
    headers: dict[str, str] = {}
    private_headers: list[McpPrivateHeaderRefDTO] = []
    for key, value in raw_headers.items():
        if not isinstance(key, str):
            raise TypeError(f"mcp.servers.{server_id}.headers 名称必须是字符串")
        if isinstance(value, str):
            headers[key] = _expand_value(value, workspace_root=workspace_root)
            continue
        reference = McpPrivateHeaderRefDTO.model_validate(value)
        if workspace_root is None:
            raise ValueError("MCP 私有 header 需要明确工作区配置上下文")
        require_header_binding(
            reference, workspace_root=workspace_root, server_id=server_id, header_name=key, endpoint=url,
        )
        private_headers.append(reference)
    return {"transport": "streamable_http", "url": url, "headers": headers}, tuple(private_headers)


def _expand_value(value: str, *, workspace_root: Path | None) -> str:
    def resolve(match: re.Match[str]) -> str:
        name = match.group(1)
        if name == "workspaceRoot":
            if workspace_root is None:
                raise ValueError("MCP workspaceRoot 需要明确工作区配置上下文")
            return str(workspace_root)
        resolved = os.environ.get(name)
        if resolved is None:
            raise ValueError(f"MCP 配置引用了未定义的环境变量: {name}")
        return resolved
    return _PLACEHOLDER_PATTERN.sub(resolve, value)


def _reject_unknown_fields(server_id: str, raw_server: dict[str, object], supported: frozenset[str]) -> None:
    unknown = set(raw_server) - supported
    if unknown:
        raise ValueError(f"mcp.servers.{server_id} 包含不支持的字段: " + ", ".join(sorted(unknown)))


def _required_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TypeError(f"{field} 必须是非空字符串")
    return value.strip()
