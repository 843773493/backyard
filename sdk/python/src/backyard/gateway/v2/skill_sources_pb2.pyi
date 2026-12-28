from backyard.gateway.v2 import service_plugin_pb2 as _service_plugin_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class PluginSkillSourceDTO(_message.Message):
    __slots__ = ("package_id", "plugin_id", "package_version", "package_digest", "contribution_id", "workspace_id", "tool_bindings")
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    CONTRIBUTION_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    TOOL_BINDINGS_FIELD_NUMBER: _ClassVar[int]
    package_id: str
    plugin_id: str
    package_version: str
    package_digest: str
    contribution_id: str
    workspace_id: str
    tool_bindings: _containers.RepeatedCompositeFieldContainer[_service_plugin_pb2.PluginToolBinding]
    def __init__(self, package_id: _Optional[str] = ..., plugin_id: _Optional[str] = ..., package_version: _Optional[str] = ..., package_digest: _Optional[str] = ..., contribution_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., tool_bindings: _Optional[_Iterable[_Union[_service_plugin_pb2.PluginToolBinding, _Mapping]]] = ...) -> None: ...

class GatewaySkillSourceEntryDTO(_message.Message):
    __slots__ = ("name", "entry_identity", "source_id", "display_uri", "revision", "byte_length", "content", "available", "error_code", "layer", "priority", "plugin")
    NAME_FIELD_NUMBER: _ClassVar[int]
    ENTRY_IDENTITY_FIELD_NUMBER: _ClassVar[int]
    SOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_URI_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    BYTE_LENGTH_FIELD_NUMBER: _ClassVar[int]
    CONTENT_FIELD_NUMBER: _ClassVar[int]
    AVAILABLE_FIELD_NUMBER: _ClassVar[int]
    ERROR_CODE_FIELD_NUMBER: _ClassVar[int]
    LAYER_FIELD_NUMBER: _ClassVar[int]
    PRIORITY_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_FIELD_NUMBER: _ClassVar[int]
    name: str
    entry_identity: str
    source_id: str
    display_uri: str
    revision: str
    byte_length: int
    content: str
    available: bool
    error_code: str
    layer: str
    priority: int
    plugin: PluginSkillSourceDTO
    def __init__(self, name: _Optional[str] = ..., entry_identity: _Optional[str] = ..., source_id: _Optional[str] = ..., display_uri: _Optional[str] = ..., revision: _Optional[str] = ..., byte_length: _Optional[int] = ..., content: _Optional[str] = ..., available: _Optional[bool] = ..., error_code: _Optional[str] = ..., layer: _Optional[str] = ..., priority: _Optional[int] = ..., plugin: _Optional[_Union[PluginSkillSourceDTO, _Mapping]] = ...) -> None: ...

class PublishedPluginDTO(_message.Message):
    __slots__ = ("package_id", "plugin_id", "package_version", "package_digest", "name", "scope")
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    package_id: str
    plugin_id: str
    package_version: str
    package_digest: str
    name: str
    scope: str
    def __init__(self, package_id: _Optional[str] = ..., plugin_id: _Optional[str] = ..., package_version: _Optional[str] = ..., package_digest: _Optional[str] = ..., name: _Optional[str] = ..., scope: _Optional[str] = ...) -> None: ...

class GatewaySkillSourcesDTO(_message.Message):
    __slots__ = ("gateway_id", "workspace_id", "revision", "entries", "available", "error_code", "plugins", "user_gateway_id", "user_binding_cursor")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    ENTRIES_FIELD_NUMBER: _ClassVar[int]
    AVAILABLE_FIELD_NUMBER: _ClassVar[int]
    ERROR_CODE_FIELD_NUMBER: _ClassVar[int]
    PLUGINS_FIELD_NUMBER: _ClassVar[int]
    USER_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    USER_BINDING_CURSOR_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_id: str
    revision: str
    entries: _containers.RepeatedCompositeFieldContainer[GatewaySkillSourceEntryDTO]
    available: bool
    error_code: str
    plugins: _containers.RepeatedCompositeFieldContainer[PublishedPluginDTO]
    user_gateway_id: str
    user_binding_cursor: str
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., revision: _Optional[str] = ..., entries: _Optional[_Iterable[_Union[GatewaySkillSourceEntryDTO, _Mapping]]] = ..., available: _Optional[bool] = ..., error_code: _Optional[str] = ..., plugins: _Optional[_Iterable[_Union[PublishedPluginDTO, _Mapping]]] = ..., user_gateway_id: _Optional[str] = ..., user_binding_cursor: _Optional[str] = ...) -> None: ...

class GatewayUserSkillsDTO(_message.Message):
    __slots__ = ("gateway_id", "revision", "entries", "available", "error_code")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    ENTRIES_FIELD_NUMBER: _ClassVar[int]
    AVAILABLE_FIELD_NUMBER: _ClassVar[int]
    ERROR_CODE_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    revision: str
    entries: _containers.RepeatedCompositeFieldContainer[GatewaySkillSourceEntryDTO]
    available: bool
    error_code: str
    def __init__(self, gateway_id: _Optional[str] = ..., revision: _Optional[str] = ..., entries: _Optional[_Iterable[_Union[GatewaySkillSourceEntryDTO, _Mapping]]] = ..., available: _Optional[bool] = ..., error_code: _Optional[str] = ...) -> None: ...

class GatewaySkillPublicationRequest(_message.Message):
    __slots__ = ("after_cursor", "wait_ms", "binding_only")
    AFTER_CURSOR_FIELD_NUMBER: _ClassVar[int]
    WAIT_MS_FIELD_NUMBER: _ClassVar[int]
    BINDING_ONLY_FIELD_NUMBER: _ClassVar[int]
    after_cursor: str
    wait_ms: int
    binding_only: bool
    def __init__(self, after_cursor: _Optional[str] = ..., wait_ms: _Optional[int] = ..., binding_only: _Optional[bool] = ...) -> None: ...

class GatewayUserSkillPublicationDTO(_message.Message):
    __slots__ = ("gateway_id", "cursor", "revision", "available", "changed", "gap")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    AVAILABLE_FIELD_NUMBER: _ClassVar[int]
    CHANGED_FIELD_NUMBER: _ClassVar[int]
    GAP_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    cursor: str
    revision: str
    available: bool
    changed: bool
    gap: bool
    def __init__(self, gateway_id: _Optional[str] = ..., cursor: _Optional[str] = ..., revision: _Optional[str] = ..., available: _Optional[bool] = ..., changed: _Optional[bool] = ..., gap: _Optional[bool] = ...) -> None: ...

class GatewaySkillPublicationDTO(_message.Message):
    __slots__ = ("gateway_id", "workspace_id", "cursor", "revision", "available", "changed", "gap")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    AVAILABLE_FIELD_NUMBER: _ClassVar[int]
    CHANGED_FIELD_NUMBER: _ClassVar[int]
    GAP_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_id: str
    cursor: str
    revision: str
    available: bool
    changed: bool
    gap: bool
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., cursor: _Optional[str] = ..., revision: _Optional[str] = ..., available: _Optional[bool] = ..., changed: _Optional[bool] = ..., gap: _Optional[bool] = ...) -> None: ...

class GatewaySkillSourceMetadataDTO(_message.Message):
    __slots__ = ("name", "display_uri", "available", "error_code", "layer", "priority", "plugin")
    NAME_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_URI_FIELD_NUMBER: _ClassVar[int]
    AVAILABLE_FIELD_NUMBER: _ClassVar[int]
    ERROR_CODE_FIELD_NUMBER: _ClassVar[int]
    LAYER_FIELD_NUMBER: _ClassVar[int]
    PRIORITY_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_FIELD_NUMBER: _ClassVar[int]
    name: str
    display_uri: str
    available: bool
    error_code: str
    layer: str
    priority: int
    plugin: PluginSkillSourceDTO
    def __init__(self, name: _Optional[str] = ..., display_uri: _Optional[str] = ..., available: _Optional[bool] = ..., error_code: _Optional[str] = ..., layer: _Optional[str] = ..., priority: _Optional[int] = ..., plugin: _Optional[_Union[PluginSkillSourceDTO, _Mapping]] = ...) -> None: ...

class GatewaySkillSourcesMetadataDTO(_message.Message):
    __slots__ = ("gateway_id", "workspace_id", "revision", "entries", "available", "error_code")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    ENTRIES_FIELD_NUMBER: _ClassVar[int]
    AVAILABLE_FIELD_NUMBER: _ClassVar[int]
    ERROR_CODE_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_id: str
    revision: str
    entries: _containers.RepeatedCompositeFieldContainer[GatewaySkillSourceMetadataDTO]
    available: bool
    error_code: str
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., revision: _Optional[str] = ..., entries: _Optional[_Iterable[_Union[GatewaySkillSourceMetadataDTO, _Mapping]]] = ..., available: _Optional[bool] = ..., error_code: _Optional[str] = ...) -> None: ...
