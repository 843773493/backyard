"""自有插件扩展点的版本、开放状态和原业务 owner 接缝。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.domain.tool_ids import (
    DEBUGGING_TOOL_NAMES,
    SEND_CHANNEL_MESSAGE_TOOL_ID,
    BrowserToolId,
)
from app.schemas.gateway.service_plugin import (
    ExtensionPoint,
    ServicePluginManifest,
)

InfrastructureStatus = Literal["present", "partial"]
BusinessStatus = Literal["connected", "partial"]
PluginStatus = Literal["open", "closed"]
AcceptanceStatus = Literal["pending", "accepted"]


@dataclass(frozen=True, slots=True)
class ExtensionPointSupport:
    id: ExtensionPoint
    version: int
    infrastructure: InfrastructureStatus
    business: BusinessStatus
    plugin: PluginStatus
    acceptance: AcceptanceStatus
    owner_seam: str


EXTENSION_POINTS: dict[str, ExtensionPointSupport] = {
    "presentation": ExtensionPointSupport(
        "presentation", 1, "present", "connected", "open", "pending",
        "Workbench PluginEditor / Gateway plugin inventory",
    ),
    "hooks": ExtensionPointSupport(
        "hooks", 1, "present", "connected", "open", "pending",
        "Workspace plugin runtime and execution owners",
    ),
    "templates": ExtensionPointSupport(
        "templates", 1, "present", "connected", "open", "pending",
        "Workbench plugin editor and target resource owners",
    ),
    "themes": ExtensionPointSupport(
        "themes", 1, "present", "connected", "open", "pending",
        "Workbench ColorThemeOverlay / AppearanceContribution",
    ),
    "commands": ExtensionPointSupport(
        "commands", 1, "present", "connected", "open", "pending",
        "Workbench Commands / Action2",
    ),
    "menus": ExtensionPointSupport(
        "menus", 1, "present", "connected", "open", "pending",
        "Workbench MenuRegistry / ContextKeyService",
    ),
    "keybindings": ExtensionPointSupport(
        "keybindings", 1, "present", "connected", "open", "pending",
        "Workbench KeybindingsRegistry / user keybinding resolver",
    ),
    "configuration": ExtensionPointSupport(
        "configuration", 1, "present", "partial", "open", "pending",
        "original Gateway and Workspace configuration owners",
    ),
    "services": ExtensionPointSupport(
        "services", 1, "present", "partial", "open", "pending",
        "Gateway plugin runtime and original MCP / Terminal / Browser owners",
    ),
    "debuggers": ExtensionPointSupport(
        "debuggers", 1, "present", "partial", "open", "pending",
        "Workbench Debug service and Backend node_debug owner",
    ),
    "skills": ExtensionPointSupport(
        "skills", 1, "present", "connected", "open", "pending",
        "Backend SkillCatalog and Gateway Skill sources",
    ),
    "channels": ExtensionPointSupport(
        "channels", 1, "present", "partial", "open", "pending",
        "Gateway channel owner and registered plugin service",
    ),
}

# 原 Backend 业务工具只关联说明，执行仍由资源／调试 owner 通过插件服务受理。
_PRODUCT_APPROVED_SKILL_TOOL_IDS = frozenset(tool.value for tool in BrowserToolId) | DEBUGGING_TOOL_NAMES | {SEND_CHANNEL_MESSAGE_TOOL_ID}


class PluginAdmissionError(ValueError):
    """包声明超出当前 Gateway 支持范围。"""


def validate_plugin_admission(plugin: ServicePluginManifest) -> None:
    """Gateway 安装域核对当前支持范围；清单 DTO 不决定可安装性。"""
    for requirement in plugin.requires:
        extension_point = requirement.extension_point
        version = requirement.version
        support = EXTENSION_POINTS.get(extension_point)
        if support is None or support.plugin != "open":
            raise PluginAdmissionError(f"插件声明了未知或未开放的扩展点: {extension_point}")
        if version != support.version:
            raise PluginAdmissionError(
                f"扩展点合同版本不兼容: {extension_point} required={version}, supported={support.version}"
            )
    for channel in plugin.contributes.channels:
        if bool(channel.credential_fields) != ("credentials" in channel.registration_methods):
            raise PluginAdmissionError(f"通道包与当前凭据合同不兼容，手工注册需要声明字段: {channel.id}")
    for skill in plugin.contributes.skills:
        for binding in skill.tool_bindings:
            if binding.service_id is None and binding.tool_id not in _PRODUCT_APPROVED_SKILL_TOOL_IDS:
                raise PluginAdmissionError(f"Skill 工具没有服务来源，也未列入产品批准集合: {binding.tool_id}")


__all__ = [
    "EXTENSION_POINTS",
    "ExtensionPointSupport",
    "PluginAdmissionError",
    "validate_plugin_admission",
]
