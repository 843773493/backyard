from backyard.common.v1 import tool_ui_pb2 as _tool_ui_pb2
from backyard.gateway.v2 import channels_pb2 as _channels_pb2
from google.protobuf import struct_pb2 as _struct_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class PluginExtensionRequirement(_message.Message):
    __slots__ = ("extension_point", "version")
    EXTENSION_POINT_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    extension_point: str
    version: int
    def __init__(self, extension_point: _Optional[str] = ..., version: _Optional[int] = ...) -> None: ...

class PluginServiceContribution(_message.Message):
    __slots__ = ("service_id", "service_type", "protocol", "ui", "observations")
    SERVICE_ID_FIELD_NUMBER: _ClassVar[int]
    SERVICE_TYPE_FIELD_NUMBER: _ClassVar[int]
    PROTOCOL_FIELD_NUMBER: _ClassVar[int]
    UI_FIELD_NUMBER: _ClassVar[int]
    OBSERVATIONS_FIELD_NUMBER: _ClassVar[int]
    service_id: str
    service_type: str
    protocol: str
    ui: _tool_ui_pb2.PluginServiceUi
    observations: _containers.RepeatedCompositeFieldContainer[PluginServiceObservation]
    def __init__(self, service_id: _Optional[str] = ..., service_type: _Optional[str] = ..., protocol: _Optional[str] = ..., ui: _Optional[_Union[_tool_ui_pb2.PluginServiceUi, _Mapping]] = ..., observations: _Optional[_Iterable[_Union[PluginServiceObservation, _Mapping]]] = ...) -> None: ...

class PluginServiceObservation(_message.Message):
    __slots__ = ("id", "query")
    ID_FIELD_NUMBER: _ClassVar[int]
    QUERY_FIELD_NUMBER: _ClassVar[int]
    id: str
    query: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, id: _Optional[str] = ..., query: _Optional[_Iterable[str]] = ...) -> None: ...

class PluginServiceDescriptor(_message.Message):
    __slots__ = ("service_id", "service_type", "protocol")
    SERVICE_ID_FIELD_NUMBER: _ClassVar[int]
    SERVICE_TYPE_FIELD_NUMBER: _ClassVar[int]
    PROTOCOL_FIELD_NUMBER: _ClassVar[int]
    service_id: str
    service_type: str
    protocol: str
    def __init__(self, service_id: _Optional[str] = ..., service_type: _Optional[str] = ..., protocol: _Optional[str] = ...) -> None: ...

class PluginToolBinding(_message.Message):
    __slots__ = ("tool_id", "contract_version", "schema_hash", "service_id")
    TOOL_ID_FIELD_NUMBER: _ClassVar[int]
    CONTRACT_VERSION_FIELD_NUMBER: _ClassVar[int]
    SCHEMA_HASH_FIELD_NUMBER: _ClassVar[int]
    SERVICE_ID_FIELD_NUMBER: _ClassVar[int]
    tool_id: str
    contract_version: int
    schema_hash: str
    service_id: str
    def __init__(self, tool_id: _Optional[str] = ..., contract_version: _Optional[int] = ..., schema_hash: _Optional[str] = ..., service_id: _Optional[str] = ...) -> None: ...

class PluginSkillContribution(_message.Message):
    __slots__ = ("id", "path", "tool_bindings")
    ID_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    TOOL_BINDINGS_FIELD_NUMBER: _ClassVar[int]
    id: str
    path: str
    tool_bindings: _containers.RepeatedCompositeFieldContainer[PluginToolBinding]
    def __init__(self, id: _Optional[str] = ..., path: _Optional[str] = ..., tool_bindings: _Optional[_Iterable[_Union[PluginToolBinding, _Mapping]]] = ...) -> None: ...

class PluginCommandContribution(_message.Message):
    __slots__ = ("id", "title", "category", "handler", "arguments_schema", "result_schema", "enablement")
    ID_FIELD_NUMBER: _ClassVar[int]
    TITLE_FIELD_NUMBER: _ClassVar[int]
    CATEGORY_FIELD_NUMBER: _ClassVar[int]
    HANDLER_FIELD_NUMBER: _ClassVar[int]
    ARGUMENTS_SCHEMA_FIELD_NUMBER: _ClassVar[int]
    RESULT_SCHEMA_FIELD_NUMBER: _ClassVar[int]
    ENABLEMENT_FIELD_NUMBER: _ClassVar[int]
    id: str
    title: str
    category: str
    handler: str
    arguments_schema: _struct_pb2.Struct
    result_schema: _struct_pb2.Struct
    enablement: str
    def __init__(self, id: _Optional[str] = ..., title: _Optional[str] = ..., category: _Optional[str] = ..., handler: _Optional[str] = ..., arguments_schema: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., result_schema: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., enablement: _Optional[str] = ...) -> None: ...

class PluginCommandDescriptor(_message.Message):
    __slots__ = ("id", "handler", "arguments_schema", "result_schema")
    ID_FIELD_NUMBER: _ClassVar[int]
    HANDLER_FIELD_NUMBER: _ClassVar[int]
    ARGUMENTS_SCHEMA_FIELD_NUMBER: _ClassVar[int]
    RESULT_SCHEMA_FIELD_NUMBER: _ClassVar[int]
    id: str
    handler: str
    arguments_schema: _struct_pb2.Struct
    result_schema: _struct_pb2.Struct
    def __init__(self, id: _Optional[str] = ..., handler: _Optional[str] = ..., arguments_schema: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., result_schema: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ...) -> None: ...

class PluginMenuContribution(_message.Message):
    __slots__ = ("id", "location", "command_id", "group", "order", "when")
    ID_FIELD_NUMBER: _ClassVar[int]
    LOCATION_FIELD_NUMBER: _ClassVar[int]
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    GROUP_FIELD_NUMBER: _ClassVar[int]
    ORDER_FIELD_NUMBER: _ClassVar[int]
    WHEN_FIELD_NUMBER: _ClassVar[int]
    id: str
    location: str
    command_id: str
    group: str
    order: int
    when: str
    def __init__(self, id: _Optional[str] = ..., location: _Optional[str] = ..., command_id: _Optional[str] = ..., group: _Optional[str] = ..., order: _Optional[int] = ..., when: _Optional[str] = ...) -> None: ...

class PluginKeybindingContribution(_message.Message):
    __slots__ = ("id", "command_id", "key", "mac", "linux", "win", "when")
    ID_FIELD_NUMBER: _ClassVar[int]
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    KEY_FIELD_NUMBER: _ClassVar[int]
    MAC_FIELD_NUMBER: _ClassVar[int]
    LINUX_FIELD_NUMBER: _ClassVar[int]
    WIN_FIELD_NUMBER: _ClassVar[int]
    WHEN_FIELD_NUMBER: _ClassVar[int]
    id: str
    command_id: str
    key: str
    mac: str
    linux: str
    win: str
    when: str
    def __init__(self, id: _Optional[str] = ..., command_id: _Optional[str] = ..., key: _Optional[str] = ..., mac: _Optional[str] = ..., linux: _Optional[str] = ..., win: _Optional[str] = ..., when: _Optional[str] = ...) -> None: ...

class PluginDebuggerContribution(_message.Message):
    __slots__ = ("type", "label", "configuration_schema", "service_id", "dap_version", "capabilities")
    TYPE_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    CONFIGURATION_SCHEMA_FIELD_NUMBER: _ClassVar[int]
    SERVICE_ID_FIELD_NUMBER: _ClassVar[int]
    DAP_VERSION_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    type: str
    label: str
    configuration_schema: _struct_pb2.Struct
    service_id: str
    dap_version: int
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, type: _Optional[str] = ..., label: _Optional[str] = ..., configuration_schema: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., service_id: _Optional[str] = ..., dap_version: _Optional[int] = ..., capabilities: _Optional[_Iterable[str]] = ...) -> None: ...

class PluginChannelContribution(_message.Message):
    __slots__ = ("id", "name", "service_id", "contract_version", "registration_methods", "capabilities", "credential_fields")
    ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    SERVICE_ID_FIELD_NUMBER: _ClassVar[int]
    CONTRACT_VERSION_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_METHODS_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    CREDENTIAL_FIELDS_FIELD_NUMBER: _ClassVar[int]
    id: str
    name: str
    service_id: str
    contract_version: int
    registration_methods: _containers.RepeatedScalarFieldContainer[str]
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    credential_fields: _containers.RepeatedCompositeFieldContainer[_channels_pb2.ChannelCredentialField]
    def __init__(self, id: _Optional[str] = ..., name: _Optional[str] = ..., service_id: _Optional[str] = ..., contract_version: _Optional[int] = ..., registration_methods: _Optional[_Iterable[str]] = ..., capabilities: _Optional[_Iterable[str]] = ..., credential_fields: _Optional[_Iterable[_Union[_channels_pb2.ChannelCredentialField, _Mapping]]] = ...) -> None: ...

class PluginChannelDescriptor(_message.Message):
    __slots__ = ("id", "service_id", "contract_version", "registration_methods", "capabilities", "credential_fields")
    ID_FIELD_NUMBER: _ClassVar[int]
    SERVICE_ID_FIELD_NUMBER: _ClassVar[int]
    CONTRACT_VERSION_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_METHODS_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    CREDENTIAL_FIELDS_FIELD_NUMBER: _ClassVar[int]
    id: str
    service_id: str
    contract_version: int
    registration_methods: _containers.RepeatedScalarFieldContainer[str]
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    credential_fields: _containers.RepeatedCompositeFieldContainer[_channels_pb2.ChannelCredentialField]
    def __init__(self, id: _Optional[str] = ..., service_id: _Optional[str] = ..., contract_version: _Optional[int] = ..., registration_methods: _Optional[_Iterable[str]] = ..., capabilities: _Optional[_Iterable[str]] = ..., credential_fields: _Optional[_Iterable[_Union[_channels_pb2.ChannelCredentialField, _Mapping]]] = ...) -> None: ...

class PluginThemeScene(_message.Message):
    __slots__ = ("path",)
    PATH_FIELD_NUMBER: _ClassVar[int]
    path: str
    def __init__(self, path: _Optional[str] = ...) -> None: ...

class PluginThemeBackground(_message.Message):
    __slots__ = ("image", "position", "size", "overlay", "scene")
    IMAGE_FIELD_NUMBER: _ClassVar[int]
    POSITION_FIELD_NUMBER: _ClassVar[int]
    SIZE_FIELD_NUMBER: _ClassVar[int]
    OVERLAY_FIELD_NUMBER: _ClassVar[int]
    SCENE_FIELD_NUMBER: _ClassVar[int]
    image: str
    position: str
    size: str
    overlay: str
    scene: PluginThemeScene
    def __init__(self, image: _Optional[str] = ..., position: _Optional[str] = ..., size: _Optional[str] = ..., overlay: _Optional[str] = ..., scene: _Optional[_Union[PluginThemeScene, _Mapping]] = ...) -> None: ...

class PluginThemeTint(_message.Message):
    __slots__ = ("top", "middle", "bottom")
    TOP_FIELD_NUMBER: _ClassVar[int]
    MIDDLE_FIELD_NUMBER: _ClassVar[int]
    BOTTOM_FIELD_NUMBER: _ClassVar[int]
    top: str
    middle: str
    bottom: str
    def __init__(self, top: _Optional[str] = ..., middle: _Optional[str] = ..., bottom: _Optional[str] = ...) -> None: ...

class PluginThemeSurface(_message.Message):
    __slots__ = ("radius", "blur", "border_width", "border_color", "shadow", "tint", "saturation", "fade", "ornament")
    class OrnamentEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    RADIUS_FIELD_NUMBER: _ClassVar[int]
    BLUR_FIELD_NUMBER: _ClassVar[int]
    BORDER_WIDTH_FIELD_NUMBER: _ClassVar[int]
    BORDER_COLOR_FIELD_NUMBER: _ClassVar[int]
    SHADOW_FIELD_NUMBER: _ClassVar[int]
    TINT_FIELD_NUMBER: _ClassVar[int]
    SATURATION_FIELD_NUMBER: _ClassVar[int]
    FADE_FIELD_NUMBER: _ClassVar[int]
    ORNAMENT_FIELD_NUMBER: _ClassVar[int]
    radius: int
    blur: int
    border_width: int
    border_color: str
    shadow: str
    tint: PluginThemeTint
    saturation: int
    fade: str
    ornament: _containers.ScalarMap[str, str]
    def __init__(self, radius: _Optional[int] = ..., blur: _Optional[int] = ..., border_width: _Optional[int] = ..., border_color: _Optional[str] = ..., shadow: _Optional[str] = ..., tint: _Optional[_Union[PluginThemeTint, _Mapping]] = ..., saturation: _Optional[int] = ..., fade: _Optional[str] = ..., ornament: _Optional[_Mapping[str, str]] = ...) -> None: ...

class PluginThemeButtonTexture(_message.Message):
    __slots__ = ("mode", "path", "slice")
    MODE_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    SLICE_FIELD_NUMBER: _ClassVar[int]
    mode: str
    path: str
    slice: int
    def __init__(self, mode: _Optional[str] = ..., path: _Optional[str] = ..., slice: _Optional[int] = ...) -> None: ...

class PluginThemeButtonStyle(_message.Message):
    __slots__ = ("border_texture",)
    BORDER_TEXTURE_FIELD_NUMBER: _ClassVar[int]
    border_texture: PluginThemeButtonTexture
    def __init__(self, border_texture: _Optional[_Union[PluginThemeButtonTexture, _Mapping]] = ...) -> None: ...

class PluginThemeButton(_message.Message):
    __slots__ = ("default", "slots")
    class SlotsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: PluginThemeButtonStyle
        def __init__(self, key: _Optional[str] = ..., value: _Optional[_Union[PluginThemeButtonStyle, _Mapping]] = ...) -> None: ...
    DEFAULT_FIELD_NUMBER: _ClassVar[int]
    SLOTS_FIELD_NUMBER: _ClassVar[int]
    default: PluginThemeButtonStyle
    slots: _containers.MessageMap[str, PluginThemeButtonStyle]
    def __init__(self, default: _Optional[_Union[PluginThemeButtonStyle, _Mapping]] = ..., slots: _Optional[_Mapping[str, PluginThemeButtonStyle]] = ...) -> None: ...

class PluginThemeControls(_message.Message):
    __slots__ = ("button",)
    BUTTON_FIELD_NUMBER: _ClassVar[int]
    button: PluginThemeButton
    def __init__(self, button: _Optional[_Union[PluginThemeButton, _Mapping]] = ...) -> None: ...

class PluginThemeContribution(_message.Message):
    __slots__ = ("id", "name", "colors", "background", "surfaces", "controls")
    class ColorsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    class SurfacesEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: PluginThemeSurface
        def __init__(self, key: _Optional[str] = ..., value: _Optional[_Union[PluginThemeSurface, _Mapping]] = ...) -> None: ...
    ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    COLORS_FIELD_NUMBER: _ClassVar[int]
    BACKGROUND_FIELD_NUMBER: _ClassVar[int]
    SURFACES_FIELD_NUMBER: _ClassVar[int]
    CONTROLS_FIELD_NUMBER: _ClassVar[int]
    id: str
    name: str
    colors: _containers.ScalarMap[str, str]
    background: PluginThemeBackground
    surfaces: _containers.MessageMap[str, PluginThemeSurface]
    controls: PluginThemeControls
    def __init__(self, id: _Optional[str] = ..., name: _Optional[str] = ..., colors: _Optional[_Mapping[str, str]] = ..., background: _Optional[_Union[PluginThemeBackground, _Mapping]] = ..., surfaces: _Optional[_Mapping[str, PluginThemeSurface]] = ..., controls: _Optional[_Union[PluginThemeControls, _Mapping]] = ...) -> None: ...

class PluginPresentationContribution(_message.Message):
    __slots__ = ("developer", "summary", "description", "icon", "dark_icon", "screenshots", "categories", "keywords", "capabilities", "help_url", "privacy_url", "examples", "setup_skill_id", "skill_ids", "tool_ids", "service_ids", "channel_ids")
    DEVELOPER_FIELD_NUMBER: _ClassVar[int]
    SUMMARY_FIELD_NUMBER: _ClassVar[int]
    DESCRIPTION_FIELD_NUMBER: _ClassVar[int]
    ICON_FIELD_NUMBER: _ClassVar[int]
    DARK_ICON_FIELD_NUMBER: _ClassVar[int]
    SCREENSHOTS_FIELD_NUMBER: _ClassVar[int]
    CATEGORIES_FIELD_NUMBER: _ClassVar[int]
    KEYWORDS_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    HELP_URL_FIELD_NUMBER: _ClassVar[int]
    PRIVACY_URL_FIELD_NUMBER: _ClassVar[int]
    EXAMPLES_FIELD_NUMBER: _ClassVar[int]
    SETUP_SKILL_ID_FIELD_NUMBER: _ClassVar[int]
    SKILL_IDS_FIELD_NUMBER: _ClassVar[int]
    TOOL_IDS_FIELD_NUMBER: _ClassVar[int]
    SERVICE_IDS_FIELD_NUMBER: _ClassVar[int]
    CHANNEL_IDS_FIELD_NUMBER: _ClassVar[int]
    developer: str
    summary: str
    description: str
    icon: str
    dark_icon: str
    screenshots: _containers.RepeatedScalarFieldContainer[str]
    categories: _containers.RepeatedScalarFieldContainer[str]
    keywords: _containers.RepeatedScalarFieldContainer[str]
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    help_url: str
    privacy_url: str
    examples: _containers.RepeatedScalarFieldContainer[str]
    setup_skill_id: str
    skill_ids: _containers.RepeatedScalarFieldContainer[str]
    tool_ids: _containers.RepeatedScalarFieldContainer[str]
    service_ids: _containers.RepeatedScalarFieldContainer[str]
    channel_ids: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, developer: _Optional[str] = ..., summary: _Optional[str] = ..., description: _Optional[str] = ..., icon: _Optional[str] = ..., dark_icon: _Optional[str] = ..., screenshots: _Optional[_Iterable[str]] = ..., categories: _Optional[_Iterable[str]] = ..., keywords: _Optional[_Iterable[str]] = ..., capabilities: _Optional[_Iterable[str]] = ..., help_url: _Optional[str] = ..., privacy_url: _Optional[str] = ..., examples: _Optional[_Iterable[str]] = ..., setup_skill_id: _Optional[str] = ..., skill_ids: _Optional[_Iterable[str]] = ..., tool_ids: _Optional[_Iterable[str]] = ..., service_ids: _Optional[_Iterable[str]] = ..., channel_ids: _Optional[_Iterable[str]] = ...) -> None: ...

class PluginPresentationImageRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "package_id", "package_version", "plugin_id", "image", "digest")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    IMAGE_FIELD_NUMBER: _ClassVar[int]
    DIGEST_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    package_id: str
    package_version: str
    plugin_id: str
    image: str
    digest: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., plugin_id: _Optional[str] = ..., image: _Optional[str] = ..., digest: _Optional[str] = ...) -> None: ...

class PluginHookContribution(_message.Message):
    __slots__ = ("version", "id", "event", "service_id", "purpose", "tool_ids")
    VERSION_FIELD_NUMBER: _ClassVar[int]
    ID_FIELD_NUMBER: _ClassVar[int]
    EVENT_FIELD_NUMBER: _ClassVar[int]
    SERVICE_ID_FIELD_NUMBER: _ClassVar[int]
    PURPOSE_FIELD_NUMBER: _ClassVar[int]
    TOOL_IDS_FIELD_NUMBER: _ClassVar[int]
    version: int
    id: str
    event: str
    service_id: str
    purpose: str
    tool_ids: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, version: _Optional[int] = ..., id: _Optional[str] = ..., event: _Optional[str] = ..., service_id: _Optional[str] = ..., purpose: _Optional[str] = ..., tool_ids: _Optional[_Iterable[str]] = ...) -> None: ...

class PluginHookEvent(_message.Message):
    __slots__ = ("version", "hook_id", "event", "workspace_id", "session_id", "thread_id", "operation_id", "status", "tool_id", "source")
    VERSION_FIELD_NUMBER: _ClassVar[int]
    HOOK_ID_FIELD_NUMBER: _ClassVar[int]
    EVENT_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    THREAD_ID_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    TOOL_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    version: int
    hook_id: str
    event: str
    workspace_id: str
    session_id: str
    thread_id: str
    operation_id: str
    status: str
    tool_id: str
    source: str
    def __init__(self, version: _Optional[int] = ..., hook_id: _Optional[str] = ..., event: _Optional[str] = ..., workspace_id: _Optional[str] = ..., session_id: _Optional[str] = ..., thread_id: _Optional[str] = ..., operation_id: _Optional[str] = ..., status: _Optional[str] = ..., tool_id: _Optional[str] = ..., source: _Optional[str] = ...) -> None: ...

class PluginHookReply(_message.Message):
    __slots__ = ("decision", "reason")
    DECISION_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    decision: str
    reason: str
    def __init__(self, decision: _Optional[str] = ..., reason: _Optional[str] = ...) -> None: ...

class PluginHookAuthorization(_message.Message):
    __slots__ = ("package_id", "package_version", "plugin_id", "hook", "state", "package_digest")
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    HOOK_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    package_id: str
    package_version: str
    plugin_id: str
    hook: PluginHookContribution
    state: str
    package_digest: str
    def __init__(self, package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., plugin_id: _Optional[str] = ..., hook: _Optional[_Union[PluginHookContribution, _Mapping]] = ..., state: _Optional[str] = ..., package_digest: _Optional[str] = ...) -> None: ...

class PluginHookAuthorizations(_message.Message):
    __slots__ = ("items",)
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    items: _containers.RepeatedCompositeFieldContainer[PluginHookAuthorization]
    def __init__(self, items: _Optional[_Iterable[_Union[PluginHookAuthorization, _Mapping]]] = ...) -> None: ...

class PluginTemplateContribution(_message.Message):
    __slots__ = ("id", "kind", "format_version", "name", "values", "depends_on", "shareable")
    ID_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    FORMAT_VERSION_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    VALUES_FIELD_NUMBER: _ClassVar[int]
    DEPENDS_ON_FIELD_NUMBER: _ClassVar[int]
    SHAREABLE_FIELD_NUMBER: _ClassVar[int]
    id: str
    kind: str
    format_version: int
    name: str
    values: _struct_pb2.Struct
    depends_on: _containers.RepeatedScalarFieldContainer[str]
    shareable: bool
    def __init__(self, id: _Optional[str] = ..., kind: _Optional[str] = ..., format_version: _Optional[int] = ..., name: _Optional[str] = ..., values: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., depends_on: _Optional[_Iterable[str]] = ..., shareable: _Optional[bool] = ...) -> None: ...

class PluginContributions(_message.Message):
    __slots__ = ("commands", "menus", "keybindings", "configuration", "services", "debuggers", "skills", "channels", "themes", "presentation", "hooks", "templates")
    COMMANDS_FIELD_NUMBER: _ClassVar[int]
    MENUS_FIELD_NUMBER: _ClassVar[int]
    KEYBINDINGS_FIELD_NUMBER: _ClassVar[int]
    CONFIGURATION_FIELD_NUMBER: _ClassVar[int]
    SERVICES_FIELD_NUMBER: _ClassVar[int]
    DEBUGGERS_FIELD_NUMBER: _ClassVar[int]
    SKILLS_FIELD_NUMBER: _ClassVar[int]
    CHANNELS_FIELD_NUMBER: _ClassVar[int]
    THEMES_FIELD_NUMBER: _ClassVar[int]
    PRESENTATION_FIELD_NUMBER: _ClassVar[int]
    HOOKS_FIELD_NUMBER: _ClassVar[int]
    TEMPLATES_FIELD_NUMBER: _ClassVar[int]
    commands: _containers.RepeatedCompositeFieldContainer[PluginCommandContribution]
    menus: _containers.RepeatedCompositeFieldContainer[PluginMenuContribution]
    keybindings: _containers.RepeatedCompositeFieldContainer[PluginKeybindingContribution]
    configuration: _struct_pb2.Struct
    services: _containers.RepeatedCompositeFieldContainer[PluginServiceContribution]
    debuggers: _containers.RepeatedCompositeFieldContainer[PluginDebuggerContribution]
    skills: _containers.RepeatedCompositeFieldContainer[PluginSkillContribution]
    channels: _containers.RepeatedCompositeFieldContainer[PluginChannelContribution]
    themes: _containers.RepeatedCompositeFieldContainer[PluginThemeContribution]
    presentation: PluginPresentationContribution
    hooks: _containers.RepeatedCompositeFieldContainer[PluginHookContribution]
    templates: _containers.RepeatedCompositeFieldContainer[PluginTemplateContribution]
    def __init__(self, commands: _Optional[_Iterable[_Union[PluginCommandContribution, _Mapping]]] = ..., menus: _Optional[_Iterable[_Union[PluginMenuContribution, _Mapping]]] = ..., keybindings: _Optional[_Iterable[_Union[PluginKeybindingContribution, _Mapping]]] = ..., configuration: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., services: _Optional[_Iterable[_Union[PluginServiceContribution, _Mapping]]] = ..., debuggers: _Optional[_Iterable[_Union[PluginDebuggerContribution, _Mapping]]] = ..., skills: _Optional[_Iterable[_Union[PluginSkillContribution, _Mapping]]] = ..., channels: _Optional[_Iterable[_Union[PluginChannelContribution, _Mapping]]] = ..., themes: _Optional[_Iterable[_Union[PluginThemeContribution, _Mapping]]] = ..., presentation: _Optional[_Union[PluginPresentationContribution, _Mapping]] = ..., hooks: _Optional[_Iterable[_Union[PluginHookContribution, _Mapping]]] = ..., templates: _Optional[_Iterable[_Union[PluginTemplateContribution, _Mapping]]] = ...) -> None: ...

class ServicePluginManifest(_message.Message):
    __slots__ = ("id", "name", "instance_scope", "requires", "contributes", "runtime", "entrypoint", "management_protocol_version", "workspace_host_contract_version")
    ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_SCOPE_FIELD_NUMBER: _ClassVar[int]
    REQUIRES_FIELD_NUMBER: _ClassVar[int]
    CONTRIBUTES_FIELD_NUMBER: _ClassVar[int]
    RUNTIME_FIELD_NUMBER: _ClassVar[int]
    ENTRYPOINT_FIELD_NUMBER: _ClassVar[int]
    MANAGEMENT_PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_HOST_CONTRACT_VERSION_FIELD_NUMBER: _ClassVar[int]
    id: str
    name: str
    instance_scope: str
    requires: _containers.RepeatedCompositeFieldContainer[PluginExtensionRequirement]
    contributes: PluginContributions
    runtime: str
    entrypoint: _containers.RepeatedScalarFieldContainer[str]
    management_protocol_version: int
    workspace_host_contract_version: int
    def __init__(self, id: _Optional[str] = ..., name: _Optional[str] = ..., instance_scope: _Optional[str] = ..., requires: _Optional[_Iterable[_Union[PluginExtensionRequirement, _Mapping]]] = ..., contributes: _Optional[_Union[PluginContributions, _Mapping]] = ..., runtime: _Optional[str] = ..., entrypoint: _Optional[_Iterable[str]] = ..., management_protocol_version: _Optional[int] = ..., workspace_host_contract_version: _Optional[int] = ...) -> None: ...

class PluginPackageManifest(_message.Message):
    __slots__ = ("manifest_version", "package_id", "version", "name", "description", "extension_contract_version", "plugins", "target", "redistributable", "executables")
    MANIFEST_VERSION_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    DESCRIPTION_FIELD_NUMBER: _ClassVar[int]
    EXTENSION_CONTRACT_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLUGINS_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    REDISTRIBUTABLE_FIELD_NUMBER: _ClassVar[int]
    EXECUTABLES_FIELD_NUMBER: _ClassVar[int]
    manifest_version: int
    package_id: str
    version: str
    name: str
    description: str
    extension_contract_version: int
    plugins: _containers.RepeatedCompositeFieldContainer[ServicePluginManifest]
    target: PluginPackageTarget
    redistributable: bool
    executables: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, manifest_version: _Optional[int] = ..., package_id: _Optional[str] = ..., version: _Optional[str] = ..., name: _Optional[str] = ..., description: _Optional[str] = ..., extension_contract_version: _Optional[int] = ..., plugins: _Optional[_Iterable[_Union[ServicePluginManifest, _Mapping]]] = ..., target: _Optional[_Union[PluginPackageTarget, _Mapping]] = ..., redistributable: _Optional[bool] = ..., executables: _Optional[_Iterable[str]] = ...) -> None: ...

class PluginRuntimeTarget(_message.Message):
    __slots__ = ("version", "abi")
    VERSION_FIELD_NUMBER: _ClassVar[int]
    ABI_FIELD_NUMBER: _ClassVar[int]
    version: str
    abi: str
    def __init__(self, version: _Optional[str] = ..., abi: _Optional[str] = ...) -> None: ...

class PluginPackageTarget(_message.Message):
    __slots__ = ("os", "architecture", "system_baseline", "node", "python")
    OS_FIELD_NUMBER: _ClassVar[int]
    ARCHITECTURE_FIELD_NUMBER: _ClassVar[int]
    SYSTEM_BASELINE_FIELD_NUMBER: _ClassVar[int]
    NODE_FIELD_NUMBER: _ClassVar[int]
    PYTHON_FIELD_NUMBER: _ClassVar[int]
    os: str
    architecture: str
    system_baseline: str
    node: PluginRuntimeTarget
    python: PluginRuntimeTarget
    def __init__(self, os: _Optional[str] = ..., architecture: _Optional[str] = ..., system_baseline: _Optional[str] = ..., node: _Optional[_Union[PluginRuntimeTarget, _Mapping]] = ..., python: _Optional[_Union[PluginRuntimeTarget, _Mapping]] = ...) -> None: ...

class PluginBinding(_message.Message):
    __slots__ = ("package_id", "plugin_id", "package_version", "workspace_id", "enabled", "pinned")
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    PINNED_FIELD_NUMBER: _ClassVar[int]
    package_id: str
    plugin_id: str
    package_version: str
    workspace_id: str
    enabled: bool
    pinned: bool
    def __init__(self, package_id: _Optional[str] = ..., plugin_id: _Optional[str] = ..., package_version: _Optional[str] = ..., workspace_id: _Optional[str] = ..., enabled: _Optional[bool] = ..., pinned: _Optional[bool] = ...) -> None: ...

class PluginRuntimeIdentity(_message.Message):
    __slots__ = ("package_id", "package_version", "plugin_id", "instance_scope", "workspace_id", "instance_id", "management_protocol_version", "extension_contract_version", "services", "gateway_id")
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_SCOPE_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    MANAGEMENT_PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    EXTENSION_CONTRACT_VERSION_FIELD_NUMBER: _ClassVar[int]
    SERVICES_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    package_id: str
    package_version: str
    plugin_id: str
    instance_scope: str
    workspace_id: str
    instance_id: str
    management_protocol_version: int
    extension_contract_version: int
    services: _containers.RepeatedCompositeFieldContainer[PluginServiceDescriptor]
    gateway_id: str
    def __init__(self, package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., plugin_id: _Optional[str] = ..., instance_scope: _Optional[str] = ..., workspace_id: _Optional[str] = ..., instance_id: _Optional[str] = ..., management_protocol_version: _Optional[int] = ..., extension_contract_version: _Optional[int] = ..., services: _Optional[_Iterable[_Union[PluginServiceDescriptor, _Mapping]]] = ..., gateway_id: _Optional[str] = ...) -> None: ...

class PluginInstanceStatus(_message.Message):
    __slots__ = ("package_id", "package_version", "plugin_id", "instance_scope", "workspace_id", "instance_id", "management_protocol_version", "extension_contract_version", "status", "process_id", "log_sink", "capabilities", "services", "gateway_id")
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_SCOPE_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    MANAGEMENT_PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    EXTENSION_CONTRACT_VERSION_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    PROCESS_ID_FIELD_NUMBER: _ClassVar[int]
    LOG_SINK_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    SERVICES_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    package_id: str
    package_version: str
    plugin_id: str
    instance_scope: str
    workspace_id: str
    instance_id: str
    management_protocol_version: int
    extension_contract_version: int
    status: str
    process_id: int
    log_sink: _struct_pb2.Struct
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    services: _containers.RepeatedCompositeFieldContainer[PluginServiceContribution]
    gateway_id: str
    def __init__(self, package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., plugin_id: _Optional[str] = ..., instance_scope: _Optional[str] = ..., workspace_id: _Optional[str] = ..., instance_id: _Optional[str] = ..., management_protocol_version: _Optional[int] = ..., extension_contract_version: _Optional[int] = ..., status: _Optional[str] = ..., process_id: _Optional[int] = ..., log_sink: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., capabilities: _Optional[_Iterable[str]] = ..., services: _Optional[_Iterable[_Union[PluginServiceContribution, _Mapping]]] = ..., gateway_id: _Optional[str] = ...) -> None: ...

class PluginShutdownDTO(_message.Message):
    __slots__ = ("instance_id", "process_id", "accepted")
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    PROCESS_ID_FIELD_NUMBER: _ClassVar[int]
    ACCEPTED_FIELD_NUMBER: _ClassVar[int]
    instance_id: str
    process_id: int
    accepted: bool
    def __init__(self, instance_id: _Optional[str] = ..., process_id: _Optional[int] = ..., accepted: _Optional[bool] = ...) -> None: ...

class PluginInstanceView(_message.Message):
    __slots__ = ("gateway_id", "package_id", "package_version", "plugin_id", "instance_scope", "workspace_id", "instance_id", "management_protocol_version", "extension_contract_version", "status", "process_id", "capabilities", "services")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_SCOPE_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    MANAGEMENT_PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    EXTENSION_CONTRACT_VERSION_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    PROCESS_ID_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    SERVICES_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    package_id: str
    package_version: str
    plugin_id: str
    instance_scope: str
    workspace_id: str
    instance_id: str
    management_protocol_version: int
    extension_contract_version: int
    status: str
    process_id: int
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    services: _containers.RepeatedCompositeFieldContainer[PluginServiceContribution]
    def __init__(self, gateway_id: _Optional[str] = ..., package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., plugin_id: _Optional[str] = ..., instance_scope: _Optional[str] = ..., workspace_id: _Optional[str] = ..., instance_id: _Optional[str] = ..., management_protocol_version: _Optional[int] = ..., extension_contract_version: _Optional[int] = ..., status: _Optional[str] = ..., process_id: _Optional[int] = ..., capabilities: _Optional[_Iterable[str]] = ..., services: _Optional[_Iterable[_Union[PluginServiceContribution, _Mapping]]] = ...) -> None: ...

class InstalledPluginPackageDTO(_message.Message):
    __slots__ = ("manifest", "digest", "bundled_state", "installation_id")
    MANIFEST_FIELD_NUMBER: _ClassVar[int]
    DIGEST_FIELD_NUMBER: _ClassVar[int]
    BUNDLED_STATE_FIELD_NUMBER: _ClassVar[int]
    INSTALLATION_ID_FIELD_NUMBER: _ClassVar[int]
    manifest: PluginPackageManifest
    digest: str
    bundled_state: str
    installation_id: str
    def __init__(self, manifest: _Optional[_Union[PluginPackageManifest, _Mapping]] = ..., digest: _Optional[str] = ..., bundled_state: _Optional[str] = ..., installation_id: _Optional[str] = ...) -> None: ...

class PluginSourceStatusDTO(_message.Message):
    __slots__ = ("configured", "message", "entries")
    CONFIGURED_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    ENTRIES_FIELD_NUMBER: _ClassVar[int]
    configured: bool
    message: str
    entries: _containers.RepeatedCompositeFieldContainer[PluginSourceConfig]
    def __init__(self, configured: _Optional[bool] = ..., message: _Optional[str] = ..., entries: _Optional[_Iterable[_Union[PluginSourceConfig, _Mapping]]] = ...) -> None: ...

class PluginSourceConfig(_message.Message):
    __slots__ = ("source_id", "protocol_version", "base_url", "enabled")
    SOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    BASE_URL_FIELD_NUMBER: _ClassVar[int]
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    source_id: str
    protocol_version: int
    base_url: str
    enabled: bool
    def __init__(self, source_id: _Optional[str] = ..., protocol_version: _Optional[int] = ..., base_url: _Optional[str] = ..., enabled: _Optional[bool] = ...) -> None: ...

class PluginSourceArtifact(_message.Message):
    __slots__ = ("package_id", "package_version", "target", "digest", "url", "filename")
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    DIGEST_FIELD_NUMBER: _ClassVar[int]
    URL_FIELD_NUMBER: _ClassVar[int]
    FILENAME_FIELD_NUMBER: _ClassVar[int]
    package_id: str
    package_version: str
    target: PluginPackageTarget
    digest: str
    url: str
    filename: str
    def __init__(self, package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., target: _Optional[_Union[PluginPackageTarget, _Mapping]] = ..., digest: _Optional[str] = ..., url: _Optional[str] = ..., filename: _Optional[str] = ...) -> None: ...

class PluginSourceCatalogRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "source_id", "query", "cursor", "compatible_only")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    QUERY_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    COMPATIBLE_ONLY_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    source_id: str
    query: str
    cursor: str
    compatible_only: bool
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., source_id: _Optional[str] = ..., query: _Optional[str] = ..., cursor: _Optional[str] = ..., compatible_only: _Optional[bool] = ...) -> None: ...

class PluginInventoryRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "compatible_only")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    COMPATIBLE_ONLY_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    compatible_only: bool
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., compatible_only: _Optional[bool] = ...) -> None: ...

class PluginSourceCatalogDTO(_message.Message):
    __slots__ = ("gateway_id", "source_id", "protocol_version", "catalog_revision", "items", "next_cursor")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    CATALOG_REVISION_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    NEXT_CURSOR_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    source_id: str
    protocol_version: int
    catalog_revision: str
    items: _containers.RepeatedCompositeFieldContainer[PluginSourceArtifact]
    next_cursor: str
    def __init__(self, gateway_id: _Optional[str] = ..., source_id: _Optional[str] = ..., protocol_version: _Optional[int] = ..., catalog_revision: _Optional[str] = ..., items: _Optional[_Iterable[_Union[PluginSourceArtifact, _Mapping]]] = ..., next_cursor: _Optional[str] = ...) -> None: ...

class FrozenPluginInstallArtifact(_message.Message):
    __slots__ = ("source_kind", "package_id", "package_version", "target", "digest", "source_id", "catalog_revision", "path", "filename")
    SOURCE_KIND_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    DIGEST_FIELD_NUMBER: _ClassVar[int]
    SOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    CATALOG_REVISION_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    FILENAME_FIELD_NUMBER: _ClassVar[int]
    source_kind: str
    package_id: str
    package_version: str
    target: PluginPackageTarget
    digest: str
    source_id: str
    catalog_revision: str
    path: str
    filename: str
    def __init__(self, source_kind: _Optional[str] = ..., package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., target: _Optional[_Union[PluginPackageTarget, _Mapping]] = ..., digest: _Optional[str] = ..., source_id: _Optional[str] = ..., catalog_revision: _Optional[str] = ..., path: _Optional[str] = ..., filename: _Optional[str] = ...) -> None: ...

class PluginInstallOperationRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "operation_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    operation_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., operation_id: _Optional[str] = ...) -> None: ...

class PluginInstallOperationDTO(_message.Message):
    __slots__ = ("gateway_id", "operation_id", "status", "artifact", "cancel_requested", "error")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    ARTIFACT_FIELD_NUMBER: _ClassVar[int]
    CANCEL_REQUESTED_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    operation_id: str
    status: str
    artifact: FrozenPluginInstallArtifact
    cancel_requested: bool
    error: str
    def __init__(self, gateway_id: _Optional[str] = ..., operation_id: _Optional[str] = ..., status: _Optional[str] = ..., artifact: _Optional[_Union[FrozenPluginInstallArtifact, _Mapping]] = ..., cancel_requested: _Optional[bool] = ..., error: _Optional[str] = ...) -> None: ...

class RuntimePluginArtifact(_message.Message):
    __slots__ = ("manifest", "digest")
    MANIFEST_FIELD_NUMBER: _ClassVar[int]
    DIGEST_FIELD_NUMBER: _ClassVar[int]
    manifest: PluginPackageManifest
    digest: str
    def __init__(self, manifest: _Optional[_Union[PluginPackageManifest, _Mapping]] = ..., digest: _Optional[str] = ...) -> None: ...

class RuntimePluginCatalog(_message.Message):
    __slots__ = ("items", "errors")
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    ERRORS_FIELD_NUMBER: _ClassVar[int]
    items: _containers.RepeatedCompositeFieldContainer[RuntimePluginArtifact]
    errors: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, items: _Optional[_Iterable[_Union[RuntimePluginArtifact, _Mapping]]] = ..., errors: _Optional[_Iterable[str]] = ...) -> None: ...

class PluginInventoryResultDTO(_message.Message):
    __slots__ = ("packages", "sources", "runtime_catalog", "gateway_id")
    PACKAGES_FIELD_NUMBER: _ClassVar[int]
    SOURCES_FIELD_NUMBER: _ClassVar[int]
    RUNTIME_CATALOG_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    packages: _containers.RepeatedCompositeFieldContainer[InstalledPluginPackageDTO]
    sources: PluginSourceStatusDTO
    runtime_catalog: RuntimePluginCatalog
    gateway_id: str
    def __init__(self, packages: _Optional[_Iterable[_Union[InstalledPluginPackageDTO, _Mapping]]] = ..., sources: _Optional[_Union[PluginSourceStatusDTO, _Mapping]] = ..., runtime_catalog: _Optional[_Union[RuntimePluginCatalog, _Mapping]] = ..., gateway_id: _Optional[str] = ...) -> None: ...

class PluginSlotStatusDTO(_message.Message):
    __slots__ = ("binding", "revision", "state", "error", "declarative", "instance", "gateway_id", "instance_scope", "log_id", "workspace_instance_id", "workspace_attempt_id", "workspace_config_revision", "attempt_id", "operation_id", "binding_uri")
    BINDING_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    DECLARATIVE_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_SCOPE_FIELD_NUMBER: _ClassVar[int]
    LOG_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ATTEMPT_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_CONFIG_REVISION_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_ID_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    BINDING_URI_FIELD_NUMBER: _ClassVar[int]
    binding: PluginBinding
    revision: str
    state: str
    error: str
    declarative: bool
    instance: PluginInstanceView
    gateway_id: str
    instance_scope: str
    log_id: str
    workspace_instance_id: str
    workspace_attempt_id: str
    workspace_config_revision: str
    attempt_id: str
    operation_id: str
    binding_uri: str
    def __init__(self, binding: _Optional[_Union[PluginBinding, _Mapping]] = ..., revision: _Optional[str] = ..., state: _Optional[str] = ..., error: _Optional[str] = ..., declarative: _Optional[bool] = ..., instance: _Optional[_Union[PluginInstanceView, _Mapping]] = ..., gateway_id: _Optional[str] = ..., instance_scope: _Optional[str] = ..., log_id: _Optional[str] = ..., workspace_instance_id: _Optional[str] = ..., workspace_attempt_id: _Optional[str] = ..., workspace_config_revision: _Optional[str] = ..., attempt_id: _Optional[str] = ..., operation_id: _Optional[str] = ..., binding_uri: _Optional[str] = ...) -> None: ...

class PluginRuntimeStatusDTO(_message.Message):
    __slots__ = ("plugins", "configured_bindings", "workspace_configurations")
    PLUGINS_FIELD_NUMBER: _ClassVar[int]
    CONFIGURED_BINDINGS_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_CONFIGURATIONS_FIELD_NUMBER: _ClassVar[int]
    plugins: _containers.RepeatedCompositeFieldContainer[PluginSlotStatusDTO]
    configured_bindings: _containers.RepeatedCompositeFieldContainer[PluginBinding]
    workspace_configurations: _containers.RepeatedCompositeFieldContainer[WorkspacePluginConfigurationDTO]
    def __init__(self, plugins: _Optional[_Iterable[_Union[PluginSlotStatusDTO, _Mapping]]] = ..., configured_bindings: _Optional[_Iterable[_Union[PluginBinding, _Mapping]]] = ..., workspace_configurations: _Optional[_Iterable[_Union[WorkspacePluginConfigurationDTO, _Mapping]]] = ...) -> None: ...

class WorkspacePluginConfigurationDTO(_message.Message):
    __slots__ = ("workspace_id", "state", "revision", "error", "service_ui")
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    SERVICE_UI_FIELD_NUMBER: _ClassVar[int]
    workspace_id: str
    state: str
    revision: str
    error: str
    service_ui: _containers.RepeatedCompositeFieldContainer[PluginBindingUi]
    def __init__(self, workspace_id: _Optional[str] = ..., state: _Optional[str] = ..., revision: _Optional[str] = ..., error: _Optional[str] = ..., service_ui: _Optional[_Iterable[_Union[PluginBindingUi, _Mapping]]] = ...) -> None: ...

class PluginBindingUi(_message.Message):
    __slots__ = ("binding", "services")
    class ServicesEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: _tool_ui_pb2.PluginServiceUi
        def __init__(self, key: _Optional[str] = ..., value: _Optional[_Union[_tool_ui_pb2.PluginServiceUi, _Mapping]] = ...) -> None: ...
    BINDING_FIELD_NUMBER: _ClassVar[int]
    SERVICES_FIELD_NUMBER: _ClassVar[int]
    binding: PluginBinding
    services: _containers.MessageMap[str, _tool_ui_pb2.PluginServiceUi]
    def __init__(self, binding: _Optional[_Union[PluginBinding, _Mapping]] = ..., services: _Optional[_Mapping[str, _tool_ui_pb2.PluginServiceUi]] = ...) -> None: ...

class WorkspacePluginRefreshRequest(_message.Message):
    __slots__ = ("bindings",)
    BINDINGS_FIELD_NUMBER: _ClassVar[int]
    bindings: _containers.RepeatedCompositeFieldContainer[PluginBinding]
    def __init__(self, bindings: _Optional[_Iterable[_Union[PluginBinding, _Mapping]]] = ...) -> None: ...

class WorkspacePluginActivityRequest(_message.Message):
    __slots__ = ("activity_revision", "active")
    ACTIVITY_REVISION_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_FIELD_NUMBER: _ClassVar[int]
    activity_revision: int
    active: bool
    def __init__(self, activity_revision: _Optional[int] = ..., active: _Optional[bool] = ...) -> None: ...

class PluginUninstallResultDTO(_message.Message):
    __slots__ = ("package_id", "package_version", "uninstalled", "gateway_id", "operation_id")
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    UNINSTALLED_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    package_id: str
    package_version: str
    uninstalled: bool
    gateway_id: str
    operation_id: str
    def __init__(self, package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., uninstalled: _Optional[bool] = ..., gateway_id: _Optional[str] = ..., operation_id: _Optional[str] = ...) -> None: ...

class PluginTarget(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ...) -> None: ...

class ReverseDesktopChannelDTO(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "reverse_channel_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    REVERSE_CHANNEL_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    reverse_channel_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., reverse_channel_id: _Optional[str] = ...) -> None: ...

class ReverseDesktopDirectoryDTO(_message.Message):
    __slots__ = ("items",)
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    items: _containers.RepeatedCompositeFieldContainer[ReverseDesktopChannelDTO]
    def __init__(self, items: _Optional[_Iterable[_Union[ReverseDesktopChannelDTO, _Mapping]]] = ...) -> None: ...

class ReverseDesktopBindingDTO(_message.Message):
    __slots__ = ("channel", "registration_id", "instance_id", "package_version")
    CHANNEL_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_ID_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    channel: ReverseDesktopChannelDTO
    registration_id: str
    instance_id: str
    package_version: str
    def __init__(self, channel: _Optional[_Union[ReverseDesktopChannelDTO, _Mapping]] = ..., registration_id: _Optional[str] = ..., instance_id: _Optional[str] = ..., package_version: _Optional[str] = ...) -> None: ...

class PluginConfigurationSchemasRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "workspace_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    workspace_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., workspace_id: _Optional[str] = ...) -> None: ...

class PluginConfigurationFieldsRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "workspace_id", "query", "offset", "limit")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    QUERY_FIELD_NUMBER: _ClassVar[int]
    OFFSET_FIELD_NUMBER: _ClassVar[int]
    LIMIT_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    workspace_id: str
    query: str
    offset: int
    limit: int
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., query: _Optional[str] = ..., offset: _Optional[int] = ..., limit: _Optional[int] = ...) -> None: ...

class PluginConfigurationSchemaDTO(_message.Message):
    __slots__ = ("package_id", "package_version", "plugin_id", "name", "instance_scope", "configuration_schema", "installation_id")
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_SCOPE_FIELD_NUMBER: _ClassVar[int]
    CONFIGURATION_SCHEMA_FIELD_NUMBER: _ClassVar[int]
    INSTALLATION_ID_FIELD_NUMBER: _ClassVar[int]
    package_id: str
    package_version: str
    plugin_id: str
    name: str
    instance_scope: str
    configuration_schema: _struct_pb2.Struct
    installation_id: str
    def __init__(self, package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., plugin_id: _Optional[str] = ..., name: _Optional[str] = ..., instance_scope: _Optional[str] = ..., configuration_schema: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., installation_id: _Optional[str] = ...) -> None: ...

class PluginConfigurationSchemasDTO(_message.Message):
    __slots__ = ("gateway_id", "workspace_id", "plugins")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    PLUGINS_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_id: str
    plugins: _containers.RepeatedCompositeFieldContainer[PluginConfigurationSchemaDTO]
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., plugins: _Optional[_Iterable[_Union[PluginConfigurationSchemaDTO, _Mapping]]] = ...) -> None: ...

class PluginPrivateInputReference(_message.Message):
    __slots__ = ("kind", "gateway_id", "workspace_id", "package_id", "plugin_id", "parameter_pointer", "version", "source_key", "package_version")
    KIND_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    PARAMETER_POINTER_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    SOURCE_KEY_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    kind: str
    gateway_id: str
    workspace_id: str
    package_id: str
    plugin_id: str
    parameter_pointer: str
    version: str
    source_key: str
    package_version: str
    def __init__(self, kind: _Optional[str] = ..., gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., package_id: _Optional[str] = ..., plugin_id: _Optional[str] = ..., parameter_pointer: _Optional[str] = ..., version: _Optional[str] = ..., source_key: _Optional[str] = ..., package_version: _Optional[str] = ...) -> None: ...

class PluginPrivateInputWriteRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "workspace_id", "package_id", "plugin_id", "parameter_pointer", "value", "package_version", "source_key")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    PARAMETER_POINTER_FIELD_NUMBER: _ClassVar[int]
    VALUE_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    SOURCE_KEY_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    workspace_id: str
    package_id: str
    plugin_id: str
    parameter_pointer: str
    value: _struct_pb2.Value
    package_version: str
    source_key: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., package_id: _Optional[str] = ..., plugin_id: _Optional[str] = ..., parameter_pointer: _Optional[str] = ..., value: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., package_version: _Optional[str] = ..., source_key: _Optional[str] = ...) -> None: ...

class InstallPluginRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "path", "development_directory", "expected_digest", "operation_id", "source_id", "artifact", "catalog_revision", "runtime_digest", "shared", "source_base_url", "source_query", "source_cursor")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    DEVELOPMENT_DIRECTORY_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_DIGEST_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    ARTIFACT_FIELD_NUMBER: _ClassVar[int]
    CATALOG_REVISION_FIELD_NUMBER: _ClassVar[int]
    RUNTIME_DIGEST_FIELD_NUMBER: _ClassVar[int]
    SHARED_FIELD_NUMBER: _ClassVar[int]
    SOURCE_BASE_URL_FIELD_NUMBER: _ClassVar[int]
    SOURCE_QUERY_FIELD_NUMBER: _ClassVar[int]
    SOURCE_CURSOR_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    path: str
    development_directory: bool
    expected_digest: str
    operation_id: str
    source_id: str
    artifact: PluginSourceArtifact
    catalog_revision: str
    runtime_digest: str
    shared: PluginShareSelection
    source_base_url: str
    source_query: str
    source_cursor: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., path: _Optional[str] = ..., development_directory: _Optional[bool] = ..., expected_digest: _Optional[str] = ..., operation_id: _Optional[str] = ..., source_id: _Optional[str] = ..., artifact: _Optional[_Union[PluginSourceArtifact, _Mapping]] = ..., catalog_revision: _Optional[str] = ..., runtime_digest: _Optional[str] = ..., shared: _Optional[_Union[PluginShareSelection, _Mapping]] = ..., source_base_url: _Optional[str] = ..., source_query: _Optional[str] = ..., source_cursor: _Optional[str] = ...) -> None: ...

class PluginVersionRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "package_id", "package_version")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    package_id: str
    package_version: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., package_id: _Optional[str] = ..., package_version: _Optional[str] = ...) -> None: ...

class PluginUninstallRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "package_id", "package_version", "operation_id", "installation_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    INSTALLATION_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    package_id: str
    package_version: str
    operation_id: str
    installation_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., operation_id: _Optional[str] = ..., installation_id: _Optional[str] = ...) -> None: ...

class RestartPluginRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "package_id", "package_version", "plugin_id", "revision", "workspace_id", "workspace_config_revision", "operation_id", "expected_instance_id", "expected_attempt_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_CONFIG_REVISION_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_ATTEMPT_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    package_id: str
    package_version: str
    plugin_id: str
    revision: str
    workspace_id: str
    workspace_config_revision: str
    operation_id: str
    expected_instance_id: str
    expected_attempt_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., plugin_id: _Optional[str] = ..., revision: _Optional[str] = ..., workspace_id: _Optional[str] = ..., workspace_config_revision: _Optional[str] = ..., operation_id: _Optional[str] = ..., expected_instance_id: _Optional[str] = ..., expected_attempt_id: _Optional[str] = ...) -> None: ...

class PluginServiceReference(_message.Message):
    __slots__ = ("gateway_id", "package_id", "package_version", "plugin_id", "instance_id", "service_id", "workspace_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    SERVICE_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    package_id: str
    package_version: str
    plugin_id: str
    instance_id: str
    service_id: str
    workspace_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., plugin_id: _Optional[str] = ..., instance_id: _Optional[str] = ..., service_id: _Optional[str] = ..., workspace_id: _Optional[str] = ...) -> None: ...

class PluginWorkspacePaths(_message.Message):
    __slots__ = ("instance_id", "workspace_id", "plugin_id", "workspace_root", "identity_file", "state_dir")
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ROOT_FIELD_NUMBER: _ClassVar[int]
    IDENTITY_FILE_FIELD_NUMBER: _ClassVar[int]
    STATE_DIR_FIELD_NUMBER: _ClassVar[int]
    instance_id: str
    workspace_id: str
    plugin_id: str
    workspace_root: str
    identity_file: str
    state_dir: str
    def __init__(self, instance_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., plugin_id: _Optional[str] = ..., workspace_root: _Optional[str] = ..., identity_file: _Optional[str] = ..., state_dir: _Optional[str] = ...) -> None: ...

class PluginShareItem(_message.Message):
    __slots__ = ("package_id", "package_version", "digest", "target", "plugin_id", "template_id", "compatible")
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    DIGEST_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    TEMPLATE_ID_FIELD_NUMBER: _ClassVar[int]
    COMPATIBLE_FIELD_NUMBER: _ClassVar[int]
    package_id: str
    package_version: str
    digest: str
    target: PluginPackageTarget
    plugin_id: str
    template_id: str
    compatible: bool
    def __init__(self, package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., digest: _Optional[str] = ..., target: _Optional[_Union[PluginPackageTarget, _Mapping]] = ..., plugin_id: _Optional[str] = ..., template_id: _Optional[str] = ..., compatible: _Optional[bool] = ...) -> None: ...

class PluginShareSelection(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "item")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    ITEM_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    item: PluginShareItem
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., item: _Optional[_Union[PluginShareItem, _Mapping]] = ...) -> None: ...

class PluginShareCatalogRequest(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id", "cursor")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    cursor: int
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., cursor: _Optional[int] = ...) -> None: ...

class PluginShareCatalogDTO(_message.Message):
    __slots__ = ("gateway_id", "recipient_gateway_id", "items", "next_cursor")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    RECIPIENT_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    NEXT_CURSOR_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    recipient_gateway_id: str
    items: _containers.RepeatedCompositeFieldContainer[PluginShareItem]
    next_cursor: int
    def __init__(self, gateway_id: _Optional[str] = ..., recipient_gateway_id: _Optional[str] = ..., items: _Optional[_Iterable[_Union[PluginShareItem, _Mapping]]] = ..., next_cursor: _Optional[int] = ...) -> None: ...

class PluginShareTemplateDTO(_message.Message):
    __slots__ = ("gateway_id", "recipient_gateway_id", "item", "template")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    RECIPIENT_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    ITEM_FIELD_NUMBER: _ClassVar[int]
    TEMPLATE_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    recipient_gateway_id: str
    item: PluginShareItem
    template: PluginTemplateContribution
    def __init__(self, gateway_id: _Optional[str] = ..., recipient_gateway_id: _Optional[str] = ..., item: _Optional[_Union[PluginShareItem, _Mapping]] = ..., template: _Optional[_Union[PluginTemplateContribution, _Mapping]] = ...) -> None: ...
