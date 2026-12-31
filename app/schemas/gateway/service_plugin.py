"""项目自有服务插件声明、绑定与运行回执合同。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from importlib.resources import files
from pathlib import PurePosixPath
from typing import Annotated, Literal, get_args

import backyard_plugin_sdk.commands as _plugin_commands
from backyard_plugin_sdk.tool_ui import PluginServiceUi
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    JsonValue,
    TypeAdapter,
    field_validator,
    model_validator,
)

from app.core.resource_uri import plugin_binding_uri
from app.schemas.canonical_params import CanonicalWorkspaceId
from app.schemas.gateway.channels import ChannelCredentialField
from app.schemas.gateway.plugin_hooks import (
    PluginHookContribution,
    validate_plugin_hooks,
)
from app.schemas.gateway.plugin_templates import (
    PluginTemplateContribution,
    validate_plugin_templates,
)

ExtensionPoint = Literal[
    "commands", "menus", "keybindings", "configuration", "services", "debuggers", "skills", "channels", "themes",
    "presentation", "hooks", "templates",
]
PluginRuntime = Literal["python", "node"]
PluginScope = Literal["gateway", "workspace"]
PluginState = Literal["stopped", "starting", "ready", "stopping", "sleeping", "failed"]


class _PluginValue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class PluginExtensionRequirement(_PluginValue):
    """插件要求的扩展点合同版本。"""

    extension_point: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9_]*$")
    version: int = Field(gt=0)


class PluginTarget(_PluginValue):
    gateway_id: str = Field(min_length=1)
    gateway_connection_id: str | None = None


class ReverseDesktopChannelDTO(_PluginValue):
    gateway_id: str = Field(min_length=1)
    gateway_connection_id: str = Field(min_length=1)
    reverse_channel_id: str = Field(pattern=r"^chan_[0-9a-f]{24}$")


class ReverseDesktopDirectoryDTO(_PluginValue):
    items: list[ReverseDesktopChannelDTO]


class ReverseDesktopBindingDTO(_PluginValue):
    channel: ReverseDesktopChannelDTO
    registration_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    instance_id: str = Field(min_length=1)
    package_version: str = Field(min_length=1)


class PluginConfigurationSchemasRequest(PluginTarget):
    workspace_id: CanonicalWorkspaceId | None = None


class PluginConfigurationFieldsRequest(PluginConfigurationSchemasRequest):
    query: str = Field(max_length=128)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=50)


class PluginConfigurationSchemaDTO(_PluginValue):
    installation_id: str = Field(min_length=1, max_length=256)
    package_id: str = Field(min_length=1)
    package_version: str = Field(min_length=1)
    plugin_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    instance_scope: PluginScope
    configuration_schema: dict[str, JsonValue]


class PluginConfigurationSchemasDTO(_PluginValue):
    gateway_id: str = Field(min_length=1)
    workspace_id: CanonicalWorkspaceId | None = None
    plugins: list[PluginConfigurationSchemaDTO]


class PluginVersionRequest(PluginTarget):
    package_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    package_version: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$")


class PluginUninstallRequest(PluginVersionRequest):
    operation_id: str = Field(min_length=1, max_length=128)
    installation_id: str = Field(min_length=1, max_length=256)


class PluginPresentationImageRequest(PluginVersionRequest):
    plugin_id: str = Field(min_length=1)
    image: str = Field(min_length=1, max_length=256)
    digest: str = Field(min_length=1)


class RestartPluginRequest(PluginVersionRequest):
    plugin_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    revision: str = Field(min_length=1)
    workspace_id: CanonicalWorkspaceId | None = None
    expected_instance_id: str | None = Field(default=None, min_length=1, max_length=128)
    expected_attempt_id: str | None = Field(default=None, min_length=1, max_length=128)
    workspace_config_revision: str | None = Field(default=None, min_length=1, max_length=32)
    operation_id: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def expected_runtime_identity(self) -> RestartPluginRequest:
        if (self.expected_instance_id is None) == (self.expected_attempt_id is None):
            raise ValueError("插件恢复必须且只能指定一个实例或启动尝试身份")
        return self


class PluginToolBinding(_PluginValue):
    tool_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    contract_version: int = Field(gt=0)
    schema_hash: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    service_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class PluginSkillContribution(_PluginValue):
    id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    path: str = Field(min_length=1)
    tool_bindings: list[PluginToolBinding] = Field(default_factory=list)

    @model_validator(mode="after")
    def skill_path_is_relative(self) -> PluginSkillContribution:
        path = PurePosixPath(self.path)
        if ("\\" in self.path or path.is_absolute() or ".." in path.parts or path == PurePosixPath(".")
                or (len(self.path) >= 2 and self.path[0].isalpha() and self.path[1] == ":")):
            raise ValueError("Skill path 必须是包根内的显式相对 POSIX 路径")
        return self

    @model_validator(mode="after")
    def tool_bindings_are_unique(self) -> PluginSkillContribution:
        tool_ids = [binding.tool_id for binding in self.tool_bindings]
        if len(tool_ids) != len(set(tool_ids)):
            raise ValueError("同一 Skill 的 tool_bindings 不得重复 tool_id")
        return self


class PluginMenuContribution(_PluginValue):
    id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    location: str = Field(min_length=1)
    command_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    group: str | None = None
    order: int | None = None
    when: str | None = None


class PluginKeybindingContribution(_PluginValue):
    id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    command_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    key: str | None = Field(default=None, min_length=1)
    mac: str | None = Field(default=None, min_length=1)
    linux: str | None = Field(default=None, min_length=1)
    win: str | None = Field(default=None, min_length=1)
    when: str | None = None

    @model_validator(mode="after")
    def has_key_for_a_platform(self) -> PluginKeybindingContribution:
        if not any((self.key, self.mac, self.linux, self.win)):
            raise ValueError("快捷键至少要声明 key 或一个平台键位")
        return self


class PluginDebuggerContribution(_PluginValue):
    type: str = Field(min_length=1, pattern=r"^[A-Za-z][A-Za-z0-9._-]*$")
    label: str = Field(min_length=1)
    configuration_schema: dict[str, JsonValue]
    service_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    dap_version: int = Field(gt=0)
    capabilities: list[str] = Field(default_factory=list)


class PluginChannelContribution(_PluginValue):
    """Gateway 通道的静态声明；连接与账号由通道 owner 管理。"""

    id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    name: str = Field(min_length=1)
    service_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    contract_version: Literal[1]
    registration_methods: list[Literal["qr", "credentials"]] = Field(min_length=1)
    capabilities: list[Literal["direct_text", "group_mention_text"]] = Field(min_length=1)
    credential_fields: list[ChannelCredentialField] = Field(default_factory=list)

    @model_validator(mode="after")
    def declared_values_are_unique(self) -> PluginChannelContribution:
        if (len(set(self.registration_methods)) != len(self.registration_methods)
                or len(set(self.capabilities)) != len(self.capabilities)):
            raise ValueError("通道注册方式和消息能力不得重复")
        if len({field.key for field in self.credential_fields}) != len(self.credential_fields):
            raise ValueError("通道凭据字段不得重复")
        return self


class PluginThemeScene(_PluginValue):
    path: str = Field(min_length=1)


class PluginThemeBackground(_PluginValue):
    image: str = Field(min_length=1)
    position: Literal["center", "top", "bottom", "left", "right"] | None = None
    size: Literal["cover", "contain"] | None = None
    overlay: str | None = Field(default=None, pattern=r"^(?:none|#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8}))$")
    scene: PluginThemeScene | None = None


class PluginThemeTint(_PluginValue):
    """表面纵向三段底色；未声明的色点透明，用户覆盖逐色点合并。"""

    top: str | None = Field(default=None, pattern=r"^#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8})$")
    middle: str | None = Field(default=None, pattern=r"^#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8})$")
    bottom: str | None = Field(default=None, pattern=r"^#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8})$")


class PluginThemeSurface(_PluginValue):
    radius: int | None = Field(default=None, ge=0, le=32)
    blur: int | None = Field(default=None, ge=0, le=24)
    border_width: int | None = Field(default=None, ge=0, le=4)
    border_color: str | None = Field(default=None, pattern=r"^#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8})$")
    shadow: Literal["none", "subtle", "elevated"] | None = None
    tint: PluginThemeTint | None = None
    saturation: int | None = Field(default=None, ge=0, le=200)
    fade: Literal["none", "outer-corners"] | None = None
    ornament: dict[Literal["center", "cap", "body", "corner", "edging"], str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def complete_ornament(self) -> PluginThemeSurface:
        if self.ornament and set(self.ornament) != {"center", "cap", "body", "corner", "edging"}:
            raise ValueError("Composer 装饰必须完整声明 center、cap、body、corner、edging")
        return self


_BUTTON_THEME_SLOTS = frozenset(json.loads(files(__package__).joinpath("button_theme_slots.json").read_text(encoding="utf-8")).values())


def _check_button_theme_slot(value: str) -> str:
    if value not in _BUTTON_THEME_SLOTS:
        raise ValueError(f"未知按钮主题位置: {value}")
    return value


def _optional_theme_field():
    return Field(default=None, exclude_if=lambda value: value is None)


def _require_declared_theme_value(value: object) -> object:
    if value is None:
        raise ValueError("省略字段以继承，不能显式填写 null")
    return value


class PluginThemeTextureNone(_PluginValue):
    mode: Literal["none"]


class PluginThemeTextureImage(_PluginValue):
    mode: Literal["image"]
    path: str = Field(min_length=1)
    slice: int = Field(gt=0, le=2_147_483_647)


PluginThemeTexture = Annotated[PluginThemeTextureNone | PluginThemeTextureImage, Field(discriminator="mode")]


class PluginThemeButtonStyle(_PluginValue):
    border_texture: Annotated[PluginThemeTexture | None, AfterValidator(_require_declared_theme_value)] = _optional_theme_field()


class PluginThemeButton(_PluginValue):
    default: Annotated[PluginThemeButtonStyle | None, AfterValidator(_require_declared_theme_value)] = _optional_theme_field()
    slots: dict[Annotated[str, AfterValidator(_check_button_theme_slot)], PluginThemeButtonStyle] = Field(
        default_factory=dict, exclude_if=lambda value: not value,
    )


class PluginThemeControls(_PluginValue):
    button: Annotated[PluginThemeButton | None, AfterValidator(_require_declared_theme_value)] = _optional_theme_field()


class PluginThemeContribution(_PluginValue):
    """纯配置主题；颜色交原 Workbench，图片只引用包内资产。"""

    id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    name: str = Field(min_length=1)
    colors: dict[str, str] = Field(default_factory=dict)
    background: PluginThemeBackground | None = None
    surfaces: dict[Literal["dialog", "chatBubble", "composer", "sidebar", "chrome"], PluginThemeSurface] = Field(default_factory=dict)
    controls: Annotated[PluginThemeControls | None, AfterValidator(_require_declared_theme_value)] = _optional_theme_field()

    def button_textures(self) -> Iterator[tuple[str, PluginThemeTextureImage]]:
        button = self.controls.button if self.controls else None
        if button is None:
            return
        styles = {"default": button.default, **{f"slots.{slot}": style for slot, style in button.slots.items()}}
        for position, style in styles.items():
            if style and isinstance(style.border_texture, PluginThemeTextureImage):
                yield f"controls.button.{position}.border_texture", style.border_texture

    @model_validator(mode="after")
    def valid_colors(self) -> PluginThemeContribution:
        import re

        if any(role != "sidebar" and surface.fade is not None for role, surface in self.surfaces.items()):
            raise ValueError("角落渐隐只适用于 sidebar 及其相连活动栏材质")
        if any(role != "composer" and surface.ornament for role, surface in self.surfaces.items()):
            raise ValueError("五组图片装饰只适用于 composer")
        for token, value in self.colors.items():
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9.]*", token) or not re.fullmatch(
                r"#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8})", value
            ):
                raise ValueError(f"主题颜色必须是具名 Workbench token 和十六进制色值: {token}")
        return self


_Label = Annotated[str, Field(max_length=128, pattern=r"\S")]
_Image = Annotated[str, Field(min_length=1, max_length=256)]
_HttpUrl = TypeAdapter(HttpUrl)


class PluginPresentationContribution(_PluginValue):
    developer: _Label | None = None
    summary: str | None = Field(default=None, max_length=512)
    description: str | None = Field(default=None, max_length=4096)
    icon: _Image | None = None
    dark_icon: _Image | None = None
    screenshots: list[_Image] = Field(default_factory=list, max_length=8)
    categories: list[_Label] = Field(default_factory=list, max_length=8)
    keywords: list[_Label] = Field(default_factory=list, max_length=32)
    capabilities: list[_Label] = Field(default_factory=list, max_length=32)
    help_url: str | None = None
    privacy_url: str | None = None
    examples: list[Annotated[str, Field(max_length=2048, pattern=r"\S")]] = Field(default_factory=list, max_length=8)
    setup_skill_id: _Label | None = None
    skill_ids: list[_Label] = Field(default_factory=list, max_length=64)
    tool_ids: list[_Label] = Field(default_factory=list, max_length=64)
    service_ids: list[_Label] = Field(default_factory=list, max_length=64)
    channel_ids: list[_Label] = Field(default_factory=list, max_length=64)

    def images(self) -> set[str]:
        return {path for path in (self.icon, self.dark_icon, *self.screenshots) if path}

    @field_validator("help_url", "privacy_url")
    @classmethod
    def validate_link(cls, link: str | None) -> str | None:
        if link is not None:
            url = _HttpUrl.validate_python(link)
            if url.username or url.password or not link.startswith(("https://", "http://")):
                raise ValueError("展示链接须为不含凭据的 HTTP(S) 地址")
        return link

    @model_validator(mode="after")
    def validate_presentation(self) -> PluginPresentationContribution:
        for key, values in self:
            if isinstance(values, list) and len(values) != len(set(values)):
                raise ValueError(f"presentation.{key} 不得重复")
        if len(self.model_dump_json().encode()) > 32768:
            raise ValueError("插件展示声明超过 32 KiB")
        return self


class PluginContributions(_PluginValue):
    """首批开放贡献；具体扩展点数据由对应业务 owner 继续校验。"""

    commands: list[_plugin_commands.PluginCommandContribution] = Field(default_factory=list)
    menus: list[PluginMenuContribution] = Field(default_factory=list)
    keybindings: list[PluginKeybindingContribution] = Field(default_factory=list)
    configuration: dict[str, JsonValue] | None = None
    services: list[_plugin_commands.PluginServiceContribution] = Field(default_factory=list)
    debuggers: list[PluginDebuggerContribution] = Field(default_factory=list)
    skills: list[PluginSkillContribution] = Field(default_factory=list)
    channels: list[PluginChannelContribution] = Field(default_factory=list)
    themes: list[PluginThemeContribution] = Field(default_factory=list)
    presentation: PluginPresentationContribution | None = Field(default=None, exclude_if=lambda value: value is None)
    hooks: list[PluginHookContribution] = Field(default_factory=list, max_length=64)
    templates: list[PluginTemplateContribution] = Field(default_factory=list)

    @model_validator(mode="after")
    def contribution_ids_are_unique(self) -> PluginContributions:
        for point, field in (("commands", "id"), ("menus", "id"), ("keybindings", "id"),
                             ("services", "service_id"), ("debuggers", "type"), ("skills", "id"), ("channels", "id"), ("themes", "id"),
                             ("hooks", "id"), ("templates", "id")):
            ids = [getattr(item, field) for item in getattr(self, point)]
            if len(ids) != len(set(ids)):
                raise ValueError(f"{point} 中贡献标识不得重复")
        if self.templates:
            validate_plugin_templates(self.templates)
        if view := self.presentation:
            skills = {item.id for item in self.skills}
            refs = {
                "setup_skill_id": ({view.setup_skill_id} if view.setup_skill_id else set()) - skills,
                "skill_ids": set(view.skill_ids) - skills,
                "tool_ids": set(view.tool_ids) - {tool.tool_id for skill in self.skills for tool in skill.tool_bindings},
                "service_ids": set(view.service_ids) - {item.service_id for item in self.services},
                "channel_ids": set(view.channel_ids) - {item.id for item in self.channels},
            }
            for key, missing in refs.items():
                if missing:
                    raise ValueError(f"presentation.{key} 只能引用本插件声明的贡献: {sorted(missing)}")
        return self


class ServicePluginManifest(_PluginValue):
    id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    name: str = Field(min_length=1)
    instance_scope: PluginScope
    requires: list[PluginExtensionRequirement] = Field(default_factory=list)
    contributes: PluginContributions
    runtime: PluginRuntime | None = None
    entrypoint: list[str] | None = None
    management_protocol_version: Literal[1] | None = None
    workspace_host_contract_version: Literal[1] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def runtime_fields_match(self) -> ServicePluginManifest:
        requirements = {item.extension_point: item.version for item in self.requires}
        if len(requirements) != len(self.requires):
            raise ValueError("requires 中扩展点不得重复")
        points = get_args(ExtensionPoint)
        if unknown_point := next((name for name in requirements if name not in points), None):
            raise ValueError(f"插件声明了未知或未开放的扩展点: {unknown_point}")
        contribution_points = {
            name for name in points
            if (getattr(self.contributes, name) is not None if name == "configuration"
                else bool(getattr(self.contributes, name)))
        }
        if not contribution_points and self.workspace_host_contract_version is None:
            raise ValueError("插件必须声明至少一种已开放贡献")
        if set(requirements) != contribution_points:
            raise ValueError("requires 必须与实际声明的贡献逐项一致")
        command_ids = {item.id for item in self.contributes.commands}
        references = [item.command_id for item in self.contributes.menus]
        references.extend(item.command_id for item in self.contributes.keybindings)
        if unknown := sorted(set(references) - command_ids):
            raise ValueError("菜单和快捷键只能引用本插件命令: " + ", ".join(unknown))
        service_ids = {item.service_id for item in self.contributes.services}
        if self.contributes.hooks:
            validate_plugin_hooks(self.contributes.hooks, self.contributes.services, self.instance_scope)
        if self.contributes.themes and self.instance_scope != "gateway":
            raise ValueError("主题贡献必须属于 Gateway 安装域")
        debugger_services = {item.service_id for item in self.contributes.debuggers}
        if unknown_services := sorted(debugger_services - service_ids):
            raise ValueError("调试器必须引用本插件导出的服务: " + ", ".join(unknown_services))
        if self.contributes.channels:
            if self.instance_scope != "gateway" or self.runtime is None:
                raise ValueError("通道贡献只能由 Gateway 范围代码插件提供")
            if unknown_channels := sorted({item.service_id for item in self.contributes.channels} - service_ids):
                raise ValueError("通道必须引用本插件导出的服务: " + ", ".join(unknown_channels))
            channel_services = {item.service_id for item in self.contributes.channels}
            if any(item.service_type != "channel" for item in self.contributes.services
                   if item.service_id in channel_services):
                raise ValueError("通道关联的服务必须声明 channel 类型和 HTTP 协议")
            if any(not item.id.startswith(self.id + ".") for item in self.contributes.channels):
                raise ValueError("通道 provider ID 必须位于本插件命名空间内")
        for skill in self.contributes.skills:
            for binding in skill.tool_bindings:
                if binding.service_id is not None and binding.service_id not in service_ids:
                    raise ValueError(f"Skill 工具关联引用了本插件未导出的服务: {binding.service_id}")
        if self.workspace_host_contract_version is not None:
            if (self.instance_scope != "workspace" or self.runtime is not None
                    or self.management_protocol_version is not None):
                raise ValueError("随附进程内插件须使用 Workspace 范围和宿主合同")
            if self.entrypoint is None or len(self.entrypoint) != 1:
                raise ValueError("随附 Workspace 插件必须声明单个包内 Python 入口")
            if self.contributes.commands or self.contributes.services or self.contributes.debuggers:
                raise ValueError("随附 Workspace 插件通过宿主接口贡献运行能力")
        elif self.runtime is None:
            if self.entrypoint is not None or self.management_protocol_version is not None:
                raise ValueError("纯声明插件不能声明 entrypoint 或管理协议版本")
            if self.contributes.commands or self.contributes.services or self.contributes.debuggers:
                raise ValueError("命令、服务和调试器贡献必须由代码插件提供")
            return self
        elif self.entrypoint is None or not self.entrypoint or self.management_protocol_version is None:
            raise ValueError("代码插件必须声明 runtime、entrypoint 和 management_protocol_version")
        entry = self.entrypoint[0]
        path = PurePosixPath(entry)
        if (not entry or "\\" in entry or path.is_absolute() or ".." in path.parts or path == PurePosixPath(".")
                or (len(entry) >= 2 and entry[0].isalpha() and entry[1] == ":")):
            raise ValueError("插件入口必须是包根内的相对 POSIX 路径")
        return self


class PluginRuntimeTarget(_PluginValue):
    version: str = Field(min_length=1)
    abi: str = Field(min_length=1)


class PluginPackageTarget(_PluginValue):
    os: Literal["linux", "windows", "macos"]
    architecture: Literal["x64", "arm64"]
    system_baseline: str = Field(min_length=1)
    node: PluginRuntimeTarget | None = None
    python: PluginRuntimeTarget | None = None


class PluginPackageManifest(_PluginValue):
    manifest_version: Literal[1] = 1
    package_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    version: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$")
    name: str = Field(min_length=1)
    description: str | None = None
    extension_contract_version: Literal[1] = 1
    plugins: list[ServicePluginManifest] = Field(min_length=1)
    target: PluginPackageTarget | None = None
    redistributable: bool = Field(default=False, exclude_if=lambda value: not value)
    executables: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def plugin_ids_are_unique(self) -> PluginPackageManifest:
        plugin_ids = [plugin.id for plugin in self.plugins]
        if len(plugin_ids) != len(set(plugin_ids)):
            raise ValueError("同一插件包内 plugin id 必须唯一")
        runtimes = {plugin.runtime for plugin in self.plugins if plugin.runtime is not None}
        if not runtimes:
            if self.executables:
                raise ValueError("仅代码插件包可声明 executables")
            if self.target is not None:
                raise ValueError("纯声明插件包不需要目标运行环境")
            return self
        if len(self.executables) != len(set(self.executables)):
            raise ValueError("插件包 executables 路径不能重复")
        if self.target is None:
            raise ValueError("代码插件包必须声明唯一目标运行环境")
        if (self.target.node is not None) != ("node" in runtimes):
            raise ValueError("插件包 Node 目标必须且只能对应 Node 代码插件")
        if (self.target.python is not None) != ("python" in runtimes):
            raise ValueError("插件包 Python 目标必须且只能对应 Python 代码插件")
        return self


class PluginBinding(_PluginValue):
    package_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    plugin_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    package_version: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$")
    workspace_id: CanonicalWorkspaceId | None = None
    enabled: bool
    pinned: bool = Field(default=False, exclude_if=lambda value: not value)

    def same_execution(self, other: PluginBinding) -> bool:
        return self.model_copy(update={"pinned": other.pinned}) == other


class PluginServiceReference(_PluginValue):
    """一次业务连接冻结的服务身份，不含目标监听地址。"""

    gateway_id: str = Field(min_length=1)
    package_id: str = Field(min_length=1)
    package_version: str = Field(min_length=1)
    plugin_id: str = Field(min_length=1)
    instance_id: str = Field(min_length=1)
    service_id: str = Field(min_length=1)
    workspace_id: CanonicalWorkspaceId | None = None


class PluginInstanceView(_plugin_commands.PluginInstanceView):
    workspace_id: CanonicalWorkspaceId | None = None


class PluginInstanceStatus(_plugin_commands.PluginInstanceStatus):
    workspace_id: CanonicalWorkspaceId | None = None


class InstalledPluginPackageDTO(_PluginValue):
    manifest: PluginPackageManifest
    digest: str
    installation_id: str = Field(min_length=1, max_length=256)
    bundled_state: Literal["current", "historical"] | None = Field(default=None, exclude_if=lambda value: value is None)


class PluginSlotStatusDTO(_PluginValue):
    gateway_id: str = Field(min_length=1)
    binding: PluginBinding
    instance_scope: PluginScope
    revision: str
    state: PluginState
    error: str | None = None
    declarative: bool
    instance: PluginInstanceView | None = None
    attempt_id: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    operation_id: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    workspace_instance_id: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    workspace_attempt_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    workspace_config_revision: str | None = Field(default=None, exclude_if=lambda value: value is None)
    log_id: str | None = None
    binding_uri: str | None = None

    @model_validator(mode="after")
    def check_binding_uri(self) -> PluginSlotStatusDTO:
        binding = self.binding
        uri = plugin_binding_uri(self.gateway_id, binding.workspace_id, binding.package_id, binding.plugin_id)
        if self.binding_uri is not None and self.binding_uri != uri:
            raise ValueError("插件 URI 与实际绑定不符")
        object.__setattr__(self, "binding_uri", uri)
        return self


class PluginBindingUi(_PluginValue):
    """精确绑定的静态展示值，独立于实例是否 ready。"""

    binding: PluginBinding
    services: dict[str, PluginServiceUi] = Field(default_factory=dict)


class WorkspacePluginRefreshRequest(_PluginValue):
    bindings: list[PluginBinding]


class WorkspacePluginActivityRequest(_PluginValue):
    activity_revision: int = Field(ge=0)
    active: bool


class WorkspacePluginConfigurationDTO(_PluginValue):
    workspace_id: CanonicalWorkspaceId
    state: Literal["waiting", "ready", "stopped", "failed"]
    revision: str | None = None
    error: str | None = None
    service_ui: list[PluginBindingUi] = Field(default_factory=list)


class PluginRuntimeStatusDTO(_PluginValue):
    plugins: list[PluginSlotStatusDTO]
    configured_bindings: list[PluginBinding]
    workspace_configurations: list[WorkspacePluginConfigurationDTO] = Field(default_factory=list)


class PluginUninstallResultDTO(_PluginValue):
    gateway_id: str = Field(min_length=1)
    operation_id: str = Field(min_length=1, max_length=128)
    package_id: str
    package_version: str
    uninstalled: bool


__all__ = [
    "ExtensionPoint",
    "InstalledPluginPackageDTO",
    "PluginBinding",
    "PluginChannelContribution",
    "PluginConfigurationFieldsRequest",
    "PluginConfigurationSchemaDTO",
    "PluginConfigurationSchemasDTO",
    "PluginConfigurationSchemasRequest",
    "PluginContributions",
    "PluginDebuggerContribution",
    "PluginExtensionRequirement",
    "PluginInstanceStatus",
    "PluginInstanceView",
    "PluginKeybindingContribution",
    "PluginMenuContribution",
    "PluginPackageManifest",
    "PluginPackageTarget",
    "PluginPresentationContribution",
    "PluginPresentationImageRequest",
    "PluginRuntime",
    "PluginRuntimeStatusDTO",
    "PluginRuntimeTarget",
    "PluginScope",
    "PluginServiceReference",
    "PluginSkillContribution",
    "PluginSlotStatusDTO",
    "PluginState",
    "PluginTarget",
    "PluginThemeBackground",
    "PluginThemeContribution",
    "PluginThemeSurface",
    "PluginThemeTint",
    "PluginToolBinding",
    "PluginUninstallRequest",
    "PluginUninstallResultDTO",
    "PluginVersionRequest",
    "RestartPluginRequest",
    "ServicePluginManifest",
    "WorkspacePluginConfigurationDTO",
]
