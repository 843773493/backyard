from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class SecretBinding(_message.Message):
    __slots__ = ("purpose", "target", "provider_id", "username", "workspace_id", "server_id", "header_name", "version", "layer", "package_id", "plugin_id", "parameter", "package_version")
    PURPOSE_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_ID_FIELD_NUMBER: _ClassVar[int]
    USERNAME_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    SERVER_ID_FIELD_NUMBER: _ClassVar[int]
    HEADER_NAME_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    LAYER_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    PARAMETER_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    purpose: str
    target: str
    provider_id: str
    username: str
    workspace_id: str
    server_id: str
    header_name: str
    version: str
    layer: str
    package_id: str
    plugin_id: str
    parameter: str
    package_version: str
    def __init__(self, purpose: _Optional[str] = ..., target: _Optional[str] = ..., provider_id: _Optional[str] = ..., username: _Optional[str] = ..., workspace_id: _Optional[str] = ..., server_id: _Optional[str] = ..., header_name: _Optional[str] = ..., version: _Optional[str] = ..., layer: _Optional[str] = ..., package_id: _Optional[str] = ..., plugin_id: _Optional[str] = ..., parameter: _Optional[str] = ..., package_version: _Optional[str] = ...) -> None: ...

class SecretBindings(_message.Message):
    __slots__ = ("items",)
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    items: _containers.RepeatedCompositeFieldContainer[SecretBinding]
    def __init__(self, items: _Optional[_Iterable[_Union[SecretBinding, _Mapping]]] = ...) -> None: ...

class SecretMetadataDTO(_message.Message):
    __slots__ = ("id", "name", "revision", "created_at", "updated_at", "purpose", "bindings")
    ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    UPDATED_AT_FIELD_NUMBER: _ClassVar[int]
    PURPOSE_FIELD_NUMBER: _ClassVar[int]
    BINDINGS_FIELD_NUMBER: _ClassVar[int]
    id: str
    name: str
    revision: int
    created_at: str
    updated_at: str
    purpose: str
    bindings: _containers.RepeatedCompositeFieldContainer[SecretBinding]
    def __init__(self, id: _Optional[str] = ..., name: _Optional[str] = ..., revision: _Optional[int] = ..., created_at: _Optional[str] = ..., updated_at: _Optional[str] = ..., purpose: _Optional[str] = ..., bindings: _Optional[_Iterable[_Union[SecretBinding, _Mapping]]] = ...) -> None: ...

class GatewaySecretsDTO(_message.Message):
    __slots__ = ("gateway_id", "items")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    items: _containers.RepeatedCompositeFieldContainer[SecretMetadataDTO]
    def __init__(self, gateway_id: _Optional[str] = ..., items: _Optional[_Iterable[_Union[SecretMetadataDTO, _Mapping]]] = ...) -> None: ...

class GatewaySecretDTO(_message.Message):
    __slots__ = ("gateway_id", "item")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    ITEM_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    item: SecretMetadataDTO
    def __init__(self, gateway_id: _Optional[str] = ..., item: _Optional[_Union[SecretMetadataDTO, _Mapping]] = ...) -> None: ...

class CreateSecretRequest(_message.Message):
    __slots__ = ("name", "value", "id", "purpose", "bindings")
    NAME_FIELD_NUMBER: _ClassVar[int]
    VALUE_FIELD_NUMBER: _ClassVar[int]
    ID_FIELD_NUMBER: _ClassVar[int]
    PURPOSE_FIELD_NUMBER: _ClassVar[int]
    BINDINGS_FIELD_NUMBER: _ClassVar[int]
    name: str
    value: str
    id: str
    purpose: str
    bindings: _containers.RepeatedCompositeFieldContainer[SecretBinding]
    def __init__(self, name: _Optional[str] = ..., value: _Optional[str] = ..., id: _Optional[str] = ..., purpose: _Optional[str] = ..., bindings: _Optional[_Iterable[_Union[SecretBinding, _Mapping]]] = ...) -> None: ...

class UpdateSecretRequest(_message.Message):
    __slots__ = ("expected_revision", "name", "value", "replace_bindings")
    EXPECTED_REVISION_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    VALUE_FIELD_NUMBER: _ClassVar[int]
    REPLACE_BINDINGS_FIELD_NUMBER: _ClassVar[int]
    expected_revision: int
    name: str
    value: str
    replace_bindings: SecretBindings
    def __init__(self, expected_revision: _Optional[int] = ..., name: _Optional[str] = ..., value: _Optional[str] = ..., replace_bindings: _Optional[_Union[SecretBindings, _Mapping]] = ...) -> None: ...
