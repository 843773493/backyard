import datetime

from backyard.common.v1 import config_pb2 as _config_pb2
from backyard.gateway.v2 import service_plugin_pb2 as _service_plugin_pb2
from google.protobuf import struct_pb2 as _struct_pb2
from google.protobuf import timestamp_pb2 as _timestamp_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class GatewayResourceAddressRequest(_message.Message):
    __slots__ = ("uri", "local_gateway_id", "resource_gateway_id")
    URI_FIELD_NUMBER: _ClassVar[int]
    LOCAL_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    RESOURCE_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    uri: str
    local_gateway_id: str
    resource_gateway_id: str
    def __init__(self, uri: _Optional[str] = ..., local_gateway_id: _Optional[str] = ..., resource_gateway_id: _Optional[str] = ...) -> None: ...

class GatewayThreadAddressRequest(_message.Message):
    __slots__ = ("local_gateway_id", "resource_gateway_id", "workspace_id", "session_id", "thread_id", "item_id")
    LOCAL_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    RESOURCE_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    THREAD_ID_FIELD_NUMBER: _ClassVar[int]
    ITEM_ID_FIELD_NUMBER: _ClassVar[int]
    local_gateway_id: str
    resource_gateway_id: str
    workspace_id: str
    session_id: str
    thread_id: str
    item_id: str
    def __init__(self, local_gateway_id: _Optional[str] = ..., resource_gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., session_id: _Optional[str] = ..., thread_id: _Optional[str] = ..., item_id: _Optional[str] = ...) -> None: ...

class GatewayResourceAddressDTO(_message.Message):
    __slots__ = ("uri", "gateway_id", "scope", "scope_id", "kind", "file_root_uri", "session_id", "thread_id", "reference_uri", "item_id")
    URI_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    SCOPE_ID_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    FILE_ROOT_URI_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    THREAD_ID_FIELD_NUMBER: _ClassVar[int]
    REFERENCE_URI_FIELD_NUMBER: _ClassVar[int]
    ITEM_ID_FIELD_NUMBER: _ClassVar[int]
    uri: str
    gateway_id: str
    scope: str
    scope_id: str
    kind: str
    file_root_uri: str
    session_id: str
    thread_id: str
    reference_uri: str
    item_id: str
    def __init__(self, uri: _Optional[str] = ..., gateway_id: _Optional[str] = ..., scope: _Optional[str] = ..., scope_id: _Optional[str] = ..., kind: _Optional[str] = ..., file_root_uri: _Optional[str] = ..., session_id: _Optional[str] = ..., thread_id: _Optional[str] = ..., reference_uri: _Optional[str] = ..., item_id: _Optional[str] = ...) -> None: ...

class NativeDirectoryBindRequest(_message.Message):
    __slots__ = ("native_root",)
    NATIVE_ROOT_FIELD_NUMBER: _ClassVar[int]
    native_root: str
    def __init__(self, native_root: _Optional[str] = ...) -> None: ...

class NativeDirectoryBindingDTO(_message.Message):
    __slots__ = ("uri",)
    URI_FIELD_NUMBER: _ClassVar[int]
    uri: str
    def __init__(self, uri: _Optional[str] = ...) -> None: ...

class NativeDirectoryResolveDTO(_message.Message):
    __slots__ = ("uri", "native_root")
    URI_FIELD_NUMBER: _ClassVar[int]
    NATIVE_ROOT_FIELD_NUMBER: _ClassVar[int]
    uri: str
    native_root: str
    def __init__(self, uri: _Optional[str] = ..., native_root: _Optional[str] = ...) -> None: ...

class ActivateGatewayWorkspaceResultDTO(_message.Message):
    __slots__ = ("active_workspace",)
    ACTIVE_WORKSPACE_FIELD_NUMBER: _ClassVar[int]
    active_workspace: GatewaySearchWorkspaceOwnerDTO
    def __init__(self, active_workspace: _Optional[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]] = ...) -> None: ...

class AddLocalWorkspaceRequest(_message.Message):
    __slots__ = ("root_path", "name", "backend_url")
    ROOT_PATH_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    BACKEND_URL_FIELD_NUMBER: _ClassVar[int]
    root_path: str
    name: str
    backend_url: str
    def __init__(self, root_path: _Optional[str] = ..., name: _Optional[str] = ..., backend_url: _Optional[str] = ...) -> None: ...

class AddRemoteGatewayRequest(_message.Message):
    __slots__ = ("name", "ssh_config_host", "host", "port", "username", "private_key_path", "remote_gateway_port", "connection_id")
    NAME_FIELD_NUMBER: _ClassVar[int]
    SSH_CONFIG_HOST_FIELD_NUMBER: _ClassVar[int]
    HOST_FIELD_NUMBER: _ClassVar[int]
    PORT_FIELD_NUMBER: _ClassVar[int]
    USERNAME_FIELD_NUMBER: _ClassVar[int]
    PRIVATE_KEY_PATH_FIELD_NUMBER: _ClassVar[int]
    REMOTE_GATEWAY_PORT_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    name: str
    ssh_config_host: str
    host: str
    port: int
    username: str
    private_key_path: str
    remote_gateway_port: int
    connection_id: str
    def __init__(self, name: _Optional[str] = ..., ssh_config_host: _Optional[str] = ..., host: _Optional[str] = ..., port: _Optional[int] = ..., username: _Optional[str] = ..., private_key_path: _Optional[str] = ..., remote_gateway_port: _Optional[int] = ..., connection_id: _Optional[str] = ...) -> None: ...

class CreateFederationManagedWorkspaceRequest(_message.Message):
    __slots__ = ("root_path", "name", "create_directory")
    ROOT_PATH_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    CREATE_DIRECTORY_FIELD_NUMBER: _ClassVar[int]
    root_path: str
    name: str
    create_directory: bool
    def __init__(self, root_path: _Optional[str] = ..., name: _Optional[str] = ..., create_directory: _Optional[bool] = ...) -> None: ...

class CreateGatewayManagedWorkspaceRequest(_message.Message):
    __slots__ = ("root_path", "name", "create_directory", "gateway_connection_id", "navigation_parent_node_id")
    ROOT_PATH_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    CREATE_DIRECTORY_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    NAVIGATION_PARENT_NODE_ID_FIELD_NUMBER: _ClassVar[int]
    root_path: str
    name: str
    create_directory: bool
    gateway_connection_id: str
    navigation_parent_node_id: str
    def __init__(self, root_path: _Optional[str] = ..., name: _Optional[str] = ..., create_directory: _Optional[bool] = ..., gateway_connection_id: _Optional[str] = ..., navigation_parent_node_id: _Optional[str] = ...) -> None: ...

class PortForwardEndpoint(_message.Message):
    __slots__ = ("host_id", "address", "port")
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    ADDRESS_FIELD_NUMBER: _ClassVar[int]
    PORT_FIELD_NUMBER: _ClassVar[int]
    host_id: str
    address: str
    port: int
    def __init__(self, host_id: _Optional[str] = ..., address: _Optional[str] = ..., port: _Optional[int] = ...) -> None: ...

class CreatePortForwardRequest(_message.Message):
    __slots__ = ("protocol", "label", "listener", "destination", "enabled")
    PROTOCOL_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    LISTENER_FIELD_NUMBER: _ClassVar[int]
    DESTINATION_FIELD_NUMBER: _ClassVar[int]
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    protocol: str
    label: str
    listener: PortForwardEndpoint
    destination: PortForwardEndpoint
    enabled: bool
    def __init__(self, protocol: _Optional[str] = ..., label: _Optional[str] = ..., listener: _Optional[_Union[PortForwardEndpoint, _Mapping]] = ..., destination: _Optional[_Union[PortForwardEndpoint, _Mapping]] = ..., enabled: _Optional[bool] = ...) -> None: ...

class DevelopmentRuntimeRestartDTO(_message.Message):
    __slots__ = ("status", "previous_process_id", "helper_process_id", "delay_ms")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    PREVIOUS_PROCESS_ID_FIELD_NUMBER: _ClassVar[int]
    HELPER_PROCESS_ID_FIELD_NUMBER: _ClassVar[int]
    DELAY_MS_FIELD_NUMBER: _ClassVar[int]
    status: str
    previous_process_id: int
    helper_process_id: int
    delay_ms: int
    def __init__(self, status: _Optional[str] = ..., previous_process_id: _Optional[int] = ..., helper_process_id: _Optional[int] = ..., delay_ms: _Optional[int] = ...) -> None: ...

class FederationProtocolManifestDTO(_message.Message):
    __slots__ = ("protocol_version", "gateway_id", "federation_depth", "capabilities", "config_event_cursor", "config_reload_state", "config_reload_restart_required", "config_reload_candidate_ref")
    PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    FEDERATION_DEPTH_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    CONFIG_EVENT_CURSOR_FIELD_NUMBER: _ClassVar[int]
    CONFIG_RELOAD_STATE_FIELD_NUMBER: _ClassVar[int]
    CONFIG_RELOAD_RESTART_REQUIRED_FIELD_NUMBER: _ClassVar[int]
    CONFIG_RELOAD_CANDIDATE_REF_FIELD_NUMBER: _ClassVar[int]
    protocol_version: int
    gateway_id: str
    federation_depth: int
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    config_event_cursor: int
    config_reload_state: str
    config_reload_restart_required: bool
    config_reload_candidate_ref: str
    def __init__(self, protocol_version: _Optional[int] = ..., gateway_id: _Optional[str] = ..., federation_depth: _Optional[int] = ..., capabilities: _Optional[_Iterable[str]] = ..., config_event_cursor: _Optional[int] = ..., config_reload_state: _Optional[str] = ..., config_reload_restart_required: _Optional[bool] = ..., config_reload_candidate_ref: _Optional[str] = ...) -> None: ...

class FederationWorkspaceDTO(_message.Message):
    __slots__ = ("workspace_id", "name", "managed", "connection_kind", "services", "backend_generation", "affected_workspace_ids", "backend_id")
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    MANAGED_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_KIND_FIELD_NUMBER: _ClassVar[int]
    SERVICES_FIELD_NUMBER: _ClassVar[int]
    BACKEND_GENERATION_FIELD_NUMBER: _ClassVar[int]
    AFFECTED_WORKSPACE_IDS_FIELD_NUMBER: _ClassVar[int]
    BACKEND_ID_FIELD_NUMBER: _ClassVar[int]
    workspace_id: str
    name: str
    managed: bool
    connection_kind: str
    services: _containers.RepeatedScalarFieldContainer[str]
    backend_generation: str
    affected_workspace_ids: _containers.RepeatedScalarFieldContainer[str]
    backend_id: str
    def __init__(self, workspace_id: _Optional[str] = ..., name: _Optional[str] = ..., managed: _Optional[bool] = ..., connection_kind: _Optional[str] = ..., services: _Optional[_Iterable[str]] = ..., backend_generation: _Optional[str] = ..., affected_workspace_ids: _Optional[_Iterable[str]] = ..., backend_id: _Optional[str] = ...) -> None: ...

class FederationWorkspaceListDTO(_message.Message):
    __slots__ = ("protocol_version", "gateway_id", "items", "excluded", "identities_verified")
    PROTOCOL_VERSION_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    EXCLUDED_FIELD_NUMBER: _ClassVar[int]
    IDENTITIES_VERIFIED_FIELD_NUMBER: _ClassVar[int]
    protocol_version: int
    gateway_id: str
    items: _containers.RepeatedCompositeFieldContainer[FederationWorkspaceDTO]
    excluded: _containers.RepeatedScalarFieldContainer[str]
    identities_verified: bool
    def __init__(self, protocol_version: _Optional[int] = ..., gateway_id: _Optional[str] = ..., items: _Optional[_Iterable[_Union[FederationWorkspaceDTO, _Mapping]]] = ..., excluded: _Optional[_Iterable[str]] = ..., identities_verified: _Optional[bool] = ...) -> None: ...

class GatewayConfigReloadStatusDTO(_message.Message):
    __slots__ = ("available", "healthy", "revision", "restart_required", "reason", "changed_sections", "last_error", "error", "state", "active_revision", "pending_revision", "candidate_id", "candidate_ref", "attempt_id", "apply_id", "layer_digests", "applied_paths", "deferred_paths")
    class LayerDigestsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: _struct_pb2.Value
        def __init__(self, key: _Optional[str] = ..., value: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ...) -> None: ...
    AVAILABLE_FIELD_NUMBER: _ClassVar[int]
    HEALTHY_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    RESTART_REQUIRED_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    CHANGED_SECTIONS_FIELD_NUMBER: _ClassVar[int]
    LAST_ERROR_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_REVISION_FIELD_NUMBER: _ClassVar[int]
    PENDING_REVISION_FIELD_NUMBER: _ClassVar[int]
    CANDIDATE_ID_FIELD_NUMBER: _ClassVar[int]
    CANDIDATE_REF_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_ID_FIELD_NUMBER: _ClassVar[int]
    APPLY_ID_FIELD_NUMBER: _ClassVar[int]
    LAYER_DIGESTS_FIELD_NUMBER: _ClassVar[int]
    APPLIED_PATHS_FIELD_NUMBER: _ClassVar[int]
    DEFERRED_PATHS_FIELD_NUMBER: _ClassVar[int]
    available: bool
    healthy: bool
    revision: str
    restart_required: bool
    reason: str
    changed_sections: _containers.RepeatedScalarFieldContainer[str]
    last_error: str
    error: str
    state: str
    active_revision: int
    pending_revision: int
    candidate_id: str
    candidate_ref: str
    attempt_id: str
    apply_id: str
    layer_digests: _containers.MessageMap[str, _struct_pb2.Value]
    applied_paths: _containers.RepeatedScalarFieldContainer[str]
    deferred_paths: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, available: _Optional[bool] = ..., healthy: _Optional[bool] = ..., revision: _Optional[str] = ..., restart_required: _Optional[bool] = ..., reason: _Optional[str] = ..., changed_sections: _Optional[_Iterable[str]] = ..., last_error: _Optional[str] = ..., error: _Optional[str] = ..., state: _Optional[str] = ..., active_revision: _Optional[int] = ..., pending_revision: _Optional[int] = ..., candidate_id: _Optional[str] = ..., candidate_ref: _Optional[str] = ..., attempt_id: _Optional[str] = ..., apply_id: _Optional[str] = ..., layer_digests: _Optional[_Mapping[str, _struct_pb2.Value]] = ..., applied_paths: _Optional[_Iterable[str]] = ..., deferred_paths: _Optional[_Iterable[str]] = ...) -> None: ...

class GatewayConfigPendingHealthProofRequest(_message.Message):
    __slots__ = ("config_domain", "candidate_ref", "candidate_id", "generation", "loaded_source", "active_revision", "pending_revision", "candidate_digest", "effective_digest", "secret_binding_digest", "fencing_token_digest", "health_digest", "gateway_id", "consumer_health_digests")
    class ConsumerHealthDigestsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    CONFIG_DOMAIN_FIELD_NUMBER: _ClassVar[int]
    CANDIDATE_REF_FIELD_NUMBER: _ClassVar[int]
    CANDIDATE_ID_FIELD_NUMBER: _ClassVar[int]
    GENERATION_FIELD_NUMBER: _ClassVar[int]
    LOADED_SOURCE_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_REVISION_FIELD_NUMBER: _ClassVar[int]
    PENDING_REVISION_FIELD_NUMBER: _ClassVar[int]
    CANDIDATE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    EFFECTIVE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    SECRET_BINDING_DIGEST_FIELD_NUMBER: _ClassVar[int]
    FENCING_TOKEN_DIGEST_FIELD_NUMBER: _ClassVar[int]
    HEALTH_DIGEST_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    CONSUMER_HEALTH_DIGESTS_FIELD_NUMBER: _ClassVar[int]
    config_domain: str
    candidate_ref: str
    candidate_id: str
    generation: str
    loaded_source: str
    active_revision: int
    pending_revision: int
    candidate_digest: str
    effective_digest: str
    secret_binding_digest: str
    fencing_token_digest: str
    health_digest: str
    gateway_id: str
    consumer_health_digests: _containers.ScalarMap[str, str]
    def __init__(self, config_domain: _Optional[str] = ..., candidate_ref: _Optional[str] = ..., candidate_id: _Optional[str] = ..., generation: _Optional[str] = ..., loaded_source: _Optional[str] = ..., active_revision: _Optional[int] = ..., pending_revision: _Optional[int] = ..., candidate_digest: _Optional[str] = ..., effective_digest: _Optional[str] = ..., secret_binding_digest: _Optional[str] = ..., fencing_token_digest: _Optional[str] = ..., health_digest: _Optional[str] = ..., gateway_id: _Optional[str] = ..., consumer_health_digests: _Optional[_Mapping[str, str]] = ...) -> None: ...

class GatewayConfigPendingDiscardRequest(_message.Message):
    __slots__ = ("expected_active_revision", "expected_active_digest")
    EXPECTED_ACTIVE_REVISION_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_ACTIVE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    expected_active_revision: int
    expected_active_digest: str
    def __init__(self, expected_active_revision: _Optional[int] = ..., expected_active_digest: _Optional[str] = ...) -> None: ...

class GatewayConfigSourceEditRequest(_message.Message):
    __slots__ = ("gateway_id", "source_key", "jsonc", "base_file_digest", "base_layer_revision", "base_layer_digest", "expected_active_revision", "expected_active_digest", "idempotency_key")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_KEY_FIELD_NUMBER: _ClassVar[int]
    JSONC_FIELD_NUMBER: _ClassVar[int]
    BASE_FILE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    BASE_LAYER_REVISION_FIELD_NUMBER: _ClassVar[int]
    BASE_LAYER_DIGEST_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_ACTIVE_REVISION_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_ACTIVE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    IDEMPOTENCY_KEY_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    source_key: str
    jsonc: str
    base_file_digest: _struct_pb2.Value
    base_layer_revision: _struct_pb2.Value
    base_layer_digest: _struct_pb2.Value
    expected_active_revision: _struct_pb2.Value
    expected_active_digest: _struct_pb2.Value
    idempotency_key: str
    def __init__(self, gateway_id: _Optional[str] = ..., source_key: _Optional[str] = ..., jsonc: _Optional[str] = ..., base_file_digest: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., base_layer_revision: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., base_layer_digest: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., expected_active_revision: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., expected_active_digest: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., idempotency_key: _Optional[str] = ...) -> None: ...

class GatewayConfigSourceLayerViewDTO(_message.Message):
    __slots__ = ("source_key", "layer", "precedence", "writable", "payload")
    SOURCE_KEY_FIELD_NUMBER: _ClassVar[int]
    LAYER_FIELD_NUMBER: _ClassVar[int]
    PRECEDENCE_FIELD_NUMBER: _ClassVar[int]
    WRITABLE_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    source_key: str
    layer: str
    precedence: int
    writable: bool
    payload: _struct_pb2.Struct
    def __init__(self, source_key: _Optional[str] = ..., layer: _Optional[str] = ..., precedence: _Optional[int] = ..., writable: _Optional[bool] = ..., payload: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ...) -> None: ...

class GatewayConfigSourceOriginDTO(_message.Message):
    __slots__ = ("path", "source_key", "shadowed_sources")
    PATH_FIELD_NUMBER: _ClassVar[int]
    SOURCE_KEY_FIELD_NUMBER: _ClassVar[int]
    SHADOWED_SOURCES_FIELD_NUMBER: _ClassVar[int]
    path: str
    source_key: str
    shadowed_sources: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, path: _Optional[str] = ..., source_key: _Optional[str] = ..., shadowed_sources: _Optional[_Iterable[str]] = ...) -> None: ...

class GatewayConfigSourceEditDTO(_message.Message):
    __slots__ = ("idempotency_key", "candidate_id", "state", "file_digest", "source_saved", "layer_imported")
    IDEMPOTENCY_KEY_FIELD_NUMBER: _ClassVar[int]
    CANDIDATE_ID_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    FILE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    SOURCE_SAVED_FIELD_NUMBER: _ClassVar[int]
    LAYER_IMPORTED_FIELD_NUMBER: _ClassVar[int]
    idempotency_key: str
    candidate_id: str
    state: str
    file_digest: str
    source_saved: bool
    layer_imported: bool
    def __init__(self, idempotency_key: _Optional[str] = ..., candidate_id: _Optional[str] = ..., state: _Optional[str] = ..., file_digest: _Optional[str] = ..., source_saved: _Optional[bool] = ..., layer_imported: _Optional[bool] = ...) -> None: ...

class GatewayConfigSourceDocumentDTO(_message.Message):
    __slots__ = ("gateway_id", "source_key", "layer", "writable", "jsonc", "file_presence", "file_digest", "layer_revision", "layer_digest", "source_generation", "active_revision", "active_digest", "json_schema", "effective", "source_effective", "layers", "origins", "status", "edit", "source_inherited", "nodes")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_KEY_FIELD_NUMBER: _ClassVar[int]
    LAYER_FIELD_NUMBER: _ClassVar[int]
    WRITABLE_FIELD_NUMBER: _ClassVar[int]
    JSONC_FIELD_NUMBER: _ClassVar[int]
    FILE_PRESENCE_FIELD_NUMBER: _ClassVar[int]
    FILE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    LAYER_REVISION_FIELD_NUMBER: _ClassVar[int]
    LAYER_DIGEST_FIELD_NUMBER: _ClassVar[int]
    SOURCE_GENERATION_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_REVISION_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    JSON_SCHEMA_FIELD_NUMBER: _ClassVar[int]
    EFFECTIVE_FIELD_NUMBER: _ClassVar[int]
    SOURCE_EFFECTIVE_FIELD_NUMBER: _ClassVar[int]
    LAYERS_FIELD_NUMBER: _ClassVar[int]
    ORIGINS_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    EDIT_FIELD_NUMBER: _ClassVar[int]
    SOURCE_INHERITED_FIELD_NUMBER: _ClassVar[int]
    NODES_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    source_key: str
    layer: str
    writable: bool
    jsonc: str
    file_presence: str
    file_digest: _struct_pb2.Value
    layer_revision: _struct_pb2.Value
    layer_digest: _struct_pb2.Value
    source_generation: _struct_pb2.Value
    active_revision: _struct_pb2.Value
    active_digest: _struct_pb2.Value
    json_schema: _struct_pb2.Struct
    effective: _struct_pb2.Struct
    source_effective: _struct_pb2.Struct
    layers: _containers.RepeatedCompositeFieldContainer[GatewayConfigSourceLayerViewDTO]
    origins: _containers.RepeatedCompositeFieldContainer[GatewayConfigSourceOriginDTO]
    status: GatewayConfigReloadStatusDTO
    edit: GatewayConfigSourceEditDTO
    source_inherited: _struct_pb2.Struct
    nodes: _containers.RepeatedCompositeFieldContainer[_config_pb2.ConfigNodeInspectionDTO]
    def __init__(self, gateway_id: _Optional[str] = ..., source_key: _Optional[str] = ..., layer: _Optional[str] = ..., writable: _Optional[bool] = ..., jsonc: _Optional[str] = ..., file_presence: _Optional[str] = ..., file_digest: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., layer_revision: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., layer_digest: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., source_generation: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., active_revision: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., active_digest: _Optional[_Union[_struct_pb2.Value, _Mapping]] = ..., json_schema: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., effective: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., source_effective: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., layers: _Optional[_Iterable[_Union[GatewayConfigSourceLayerViewDTO, _Mapping]]] = ..., origins: _Optional[_Iterable[_Union[GatewayConfigSourceOriginDTO, _Mapping]]] = ..., status: _Optional[_Union[GatewayConfigReloadStatusDTO, _Mapping]] = ..., edit: _Optional[_Union[GatewayConfigSourceEditDTO, _Mapping]] = ..., source_inherited: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., nodes: _Optional[_Iterable[_Union[_config_pb2.ConfigNodeInspectionDTO, _Mapping]]] = ...) -> None: ...

class GatewayConfigSourcePreflightDTO(_message.Message):
    __slots__ = ("document", "candidate", "candidate_digest", "changed_paths")
    DOCUMENT_FIELD_NUMBER: _ClassVar[int]
    CANDIDATE_FIELD_NUMBER: _ClassVar[int]
    CANDIDATE_DIGEST_FIELD_NUMBER: _ClassVar[int]
    CHANGED_PATHS_FIELD_NUMBER: _ClassVar[int]
    document: GatewayConfigSourceDocumentDTO
    candidate: _struct_pb2.Struct
    candidate_digest: str
    changed_paths: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, document: _Optional[_Union[GatewayConfigSourceDocumentDTO, _Mapping]] = ..., candidate: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., candidate_digest: _Optional[str] = ..., changed_paths: _Optional[_Iterable[str]] = ...) -> None: ...

class GatewayConfigEventDTO(_message.Message):
    __slots__ = ("event_seq", "event_id", "config_domain", "candidate_id", "attempt_id", "apply_id", "idempotency_key", "commit_revision", "active_revision", "pending_revision", "source", "result", "activation_scope", "changed_paths", "applied_paths", "deferred_paths", "error", "occurred_at")
    EVENT_SEQ_FIELD_NUMBER: _ClassVar[int]
    EVENT_ID_FIELD_NUMBER: _ClassVar[int]
    CONFIG_DOMAIN_FIELD_NUMBER: _ClassVar[int]
    CANDIDATE_ID_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_ID_FIELD_NUMBER: _ClassVar[int]
    APPLY_ID_FIELD_NUMBER: _ClassVar[int]
    IDEMPOTENCY_KEY_FIELD_NUMBER: _ClassVar[int]
    COMMIT_REVISION_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_REVISION_FIELD_NUMBER: _ClassVar[int]
    PENDING_REVISION_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    RESULT_FIELD_NUMBER: _ClassVar[int]
    ACTIVATION_SCOPE_FIELD_NUMBER: _ClassVar[int]
    CHANGED_PATHS_FIELD_NUMBER: _ClassVar[int]
    APPLIED_PATHS_FIELD_NUMBER: _ClassVar[int]
    DEFERRED_PATHS_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    OCCURRED_AT_FIELD_NUMBER: _ClassVar[int]
    event_seq: int
    event_id: str
    config_domain: str
    candidate_id: str
    attempt_id: str
    apply_id: str
    idempotency_key: str
    commit_revision: int
    active_revision: int
    pending_revision: int
    source: str
    result: str
    activation_scope: str
    changed_paths: _containers.RepeatedScalarFieldContainer[str]
    applied_paths: _containers.RepeatedScalarFieldContainer[str]
    deferred_paths: _containers.RepeatedScalarFieldContainer[str]
    error: str
    occurred_at: str
    def __init__(self, event_seq: _Optional[int] = ..., event_id: _Optional[str] = ..., config_domain: _Optional[str] = ..., candidate_id: _Optional[str] = ..., attempt_id: _Optional[str] = ..., apply_id: _Optional[str] = ..., idempotency_key: _Optional[str] = ..., commit_revision: _Optional[int] = ..., active_revision: _Optional[int] = ..., pending_revision: _Optional[int] = ..., source: _Optional[str] = ..., result: _Optional[str] = ..., activation_scope: _Optional[str] = ..., changed_paths: _Optional[_Iterable[str]] = ..., applied_paths: _Optional[_Iterable[str]] = ..., deferred_paths: _Optional[_Iterable[str]] = ..., error: _Optional[str] = ..., occurred_at: _Optional[str] = ...) -> None: ...

class GatewayConfigEventsDTO(_message.Message):
    __slots__ = ("cursor", "events", "has_more")
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    HAS_MORE_FIELD_NUMBER: _ClassVar[int]
    cursor: int
    events: _containers.RepeatedCompositeFieldContainer[GatewayConfigEventDTO]
    has_more: bool
    def __init__(self, cursor: _Optional[int] = ..., events: _Optional[_Iterable[_Union[GatewayConfigEventDTO, _Mapping]]] = ..., has_more: _Optional[bool] = ...) -> None: ...

class GatewayConfigSourceDTO(_message.Message):
    __slots__ = ("layer", "precedence", "loaded", "source_key", "presence", "layer_revision", "layer_digest", "source_generation", "uri")
    LAYER_FIELD_NUMBER: _ClassVar[int]
    PRECEDENCE_FIELD_NUMBER: _ClassVar[int]
    LOADED_FIELD_NUMBER: _ClassVar[int]
    SOURCE_KEY_FIELD_NUMBER: _ClassVar[int]
    PRESENCE_FIELD_NUMBER: _ClassVar[int]
    LAYER_REVISION_FIELD_NUMBER: _ClassVar[int]
    LAYER_DIGEST_FIELD_NUMBER: _ClassVar[int]
    SOURCE_GENERATION_FIELD_NUMBER: _ClassVar[int]
    URI_FIELD_NUMBER: _ClassVar[int]
    layer: str
    precedence: int
    loaded: bool
    source_key: str
    presence: str
    layer_revision: int
    layer_digest: str
    source_generation: int
    uri: str
    def __init__(self, layer: _Optional[str] = ..., precedence: _Optional[int] = ..., loaded: _Optional[bool] = ..., source_key: _Optional[str] = ..., presence: _Optional[str] = ..., layer_revision: _Optional[int] = ..., layer_digest: _Optional[str] = ..., source_generation: _Optional[int] = ..., uri: _Optional[str] = ...) -> None: ...

class GatewayConfigSourcesDTO(_message.Message):
    __slots__ = ("revision", "sources", "schema_uri", "policy_manifest")
    REVISION_FIELD_NUMBER: _ClassVar[int]
    SOURCES_FIELD_NUMBER: _ClassVar[int]
    SCHEMA_URI_FIELD_NUMBER: _ClassVar[int]
    POLICY_MANIFEST_FIELD_NUMBER: _ClassVar[int]
    revision: str
    sources: _containers.RepeatedCompositeFieldContainer[GatewayConfigSourceDTO]
    schema_uri: str
    policy_manifest: _containers.RepeatedCompositeFieldContainer[_struct_pb2.Struct]
    def __init__(self, revision: _Optional[str] = ..., sources: _Optional[_Iterable[_Union[GatewayConfigSourceDTO, _Mapping]]] = ..., schema_uri: _Optional[str] = ..., policy_manifest: _Optional[_Iterable[_Union[_struct_pb2.Struct, _Mapping]]] = ...) -> None: ...

class GatewayDiagnosticLogDTO(_message.Message):
    __slots__ = ("log_id", "source", "workspace_id", "workspace_name", "service", "label", "status", "tail", "truncated", "line_count", "size_bytes", "updated_at", "error", "position")
    LOG_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_NAME_FIELD_NUMBER: _ClassVar[int]
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    TAIL_FIELD_NUMBER: _ClassVar[int]
    TRUNCATED_FIELD_NUMBER: _ClassVar[int]
    LINE_COUNT_FIELD_NUMBER: _ClassVar[int]
    SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    UPDATED_AT_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    POSITION_FIELD_NUMBER: _ClassVar[int]
    log_id: str
    source: str
    workspace_id: str
    workspace_name: str
    service: str
    label: str
    status: str
    tail: str
    truncated: bool
    line_count: int
    size_bytes: int
    updated_at: str
    error: str
    position: GatewayDiagnosticLogPositionDTO
    def __init__(self, log_id: _Optional[str] = ..., source: _Optional[str] = ..., workspace_id: _Optional[str] = ..., workspace_name: _Optional[str] = ..., service: _Optional[str] = ..., label: _Optional[str] = ..., status: _Optional[str] = ..., tail: _Optional[str] = ..., truncated: _Optional[bool] = ..., line_count: _Optional[int] = ..., size_bytes: _Optional[int] = ..., updated_at: _Optional[str] = ..., error: _Optional[str] = ..., position: _Optional[_Union[GatewayDiagnosticLogPositionDTO, _Mapping]] = ...) -> None: ...

class GatewayDiagnosticLogRangeDTO(_message.Message):
    __slots__ = ("file_id", "start_offset", "end_offset", "start_cursor", "end_cursor")
    FILE_ID_FIELD_NUMBER: _ClassVar[int]
    START_OFFSET_FIELD_NUMBER: _ClassVar[int]
    END_OFFSET_FIELD_NUMBER: _ClassVar[int]
    START_CURSOR_FIELD_NUMBER: _ClassVar[int]
    END_CURSOR_FIELD_NUMBER: _ClassVar[int]
    file_id: str
    start_offset: int
    end_offset: int
    start_cursor: str
    end_cursor: str
    def __init__(self, file_id: _Optional[str] = ..., start_offset: _Optional[int] = ..., end_offset: _Optional[int] = ..., start_cursor: _Optional[str] = ..., end_cursor: _Optional[str] = ...) -> None: ...

class GatewayDiagnosticLogCutDTO(_message.Message):
    __slots__ = ("offset", "codepoint", "cursor")
    OFFSET_FIELD_NUMBER: _ClassVar[int]
    CODEPOINT_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    offset: int
    codepoint: int
    cursor: str
    def __init__(self, offset: _Optional[int] = ..., codepoint: _Optional[int] = ..., cursor: _Optional[str] = ...) -> None: ...

class GatewayDiagnosticLogPositionDTO(_message.Message):
    __slots__ = ("range", "observation_id", "cuts")
    RANGE_FIELD_NUMBER: _ClassVar[int]
    OBSERVATION_ID_FIELD_NUMBER: _ClassVar[int]
    CUTS_FIELD_NUMBER: _ClassVar[int]
    range: GatewayDiagnosticLogRangeDTO
    observation_id: str
    cuts: _containers.RepeatedCompositeFieldContainer[GatewayDiagnosticLogCutDTO]
    def __init__(self, range: _Optional[_Union[GatewayDiagnosticLogRangeDTO, _Mapping]] = ..., observation_id: _Optional[str] = ..., cuts: _Optional[_Iterable[_Union[GatewayDiagnosticLogCutDTO, _Mapping]]] = ...) -> None: ...

class GatewayDiagnosticLogHistoryRequest(_message.Message):
    __slots__ = ("log_id", "workspace_id", "cursor", "direction", "floor_offset")
    LOG_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    DIRECTION_FIELD_NUMBER: _ClassVar[int]
    FLOOR_OFFSET_FIELD_NUMBER: _ClassVar[int]
    log_id: str
    workspace_id: str
    cursor: str
    direction: str
    floor_offset: int
    def __init__(self, log_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., cursor: _Optional[str] = ..., direction: _Optional[str] = ..., floor_offset: _Optional[int] = ...) -> None: ...

class GatewayDiagnosticLogWindowDTO(_message.Message):
    __slots__ = ("gateway_id", "log_id", "workspace_id", "text", "range", "has_newer")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    LOG_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    TEXT_FIELD_NUMBER: _ClassVar[int]
    RANGE_FIELD_NUMBER: _ClassVar[int]
    HAS_NEWER_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    log_id: str
    workspace_id: str
    text: str
    range: GatewayDiagnosticLogRangeDTO
    has_newer: bool
    def __init__(self, gateway_id: _Optional[str] = ..., log_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., text: _Optional[str] = ..., range: _Optional[_Union[GatewayDiagnosticLogRangeDTO, _Mapping]] = ..., has_newer: _Optional[bool] = ...) -> None: ...

class GatewayDiagnosticWorkspaceDTO(_message.Message):
    __slots__ = ("workspace_id", "name", "connection_kind", "status", "managed", "system_default", "connection_error")
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_KIND_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    MANAGED_FIELD_NUMBER: _ClassVar[int]
    SYSTEM_DEFAULT_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_ERROR_FIELD_NUMBER: _ClassVar[int]
    workspace_id: str
    name: str
    connection_kind: str
    status: str
    managed: bool
    system_default: bool
    connection_error: str
    def __init__(self, workspace_id: _Optional[str] = ..., name: _Optional[str] = ..., connection_kind: _Optional[str] = ..., status: _Optional[str] = ..., managed: _Optional[bool] = ..., system_default: _Optional[bool] = ..., connection_error: _Optional[str] = ...) -> None: ...

class GatewayDiagnosticLogSinkDTO(_message.Message):
    __slots__ = ("log_id", "owner_id", "role", "source", "device", "inode")
    LOG_ID_FIELD_NUMBER: _ClassVar[int]
    OWNER_ID_FIELD_NUMBER: _ClassVar[int]
    ROLE_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    DEVICE_FIELD_NUMBER: _ClassVar[int]
    INODE_FIELD_NUMBER: _ClassVar[int]
    log_id: str
    owner_id: str
    role: str
    source: str
    device: str
    inode: str
    def __init__(self, log_id: _Optional[str] = ..., owner_id: _Optional[str] = ..., role: _Optional[str] = ..., source: _Optional[str] = ..., device: _Optional[str] = ..., inode: _Optional[str] = ...) -> None: ...

class GatewayDiagnosticLoggingStateDTO(_message.Message):
    __slots__ = ("service", "pid", "runtime_instance_id", "applied_revision", "level", "pretty", "log_sink")
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    PID_FIELD_NUMBER: _ClassVar[int]
    RUNTIME_INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    APPLIED_REVISION_FIELD_NUMBER: _ClassVar[int]
    LEVEL_FIELD_NUMBER: _ClassVar[int]
    PRETTY_FIELD_NUMBER: _ClassVar[int]
    LOG_SINK_FIELD_NUMBER: _ClassVar[int]
    service: str
    pid: int
    runtime_instance_id: str
    applied_revision: str
    level: str
    pretty: bool
    log_sink: GatewayDiagnosticLogSinkDTO
    def __init__(self, service: _Optional[str] = ..., pid: _Optional[int] = ..., runtime_instance_id: _Optional[str] = ..., applied_revision: _Optional[str] = ..., level: _Optional[str] = ..., pretty: _Optional[bool] = ..., log_sink: _Optional[_Union[GatewayDiagnosticLogSinkDTO, _Mapping]] = ...) -> None: ...

class GatewayDiagnosticProcessDTO(_message.Message):
    __slots__ = ("service", "workspace_ids", "state", "output_mode", "error")
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_IDS_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    OUTPUT_MODE_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    service: str
    workspace_ids: _containers.RepeatedScalarFieldContainer[str]
    state: GatewayDiagnosticLoggingStateDTO
    output_mode: str
    error: str
    def __init__(self, service: _Optional[str] = ..., workspace_ids: _Optional[_Iterable[str]] = ..., state: _Optional[_Union[GatewayDiagnosticLoggingStateDTO, _Mapping]] = ..., output_mode: _Optional[str] = ..., error: _Optional[str] = ...) -> None: ...

class TelemetryRuntimeSettings(_message.Message):
    __slots__ = ("enabled", "sample_ratio", "sample_buffer_limit")
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    SAMPLE_RATIO_FIELD_NUMBER: _ClassVar[int]
    SAMPLE_BUFFER_LIMIT_FIELD_NUMBER: _ClassVar[int]
    enabled: bool
    sample_ratio: float
    sample_buffer_limit: int
    def __init__(self, enabled: _Optional[bool] = ..., sample_ratio: _Optional[float] = ..., sample_buffer_limit: _Optional[int] = ...) -> None: ...

class StatisticsRuntimeSettings(_message.Message):
    __slots__ = ("enabled", "collection_interval_ms")
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    COLLECTION_INTERVAL_MS_FIELD_NUMBER: _ClassVar[int]
    enabled: bool
    collection_interval_ms: int
    def __init__(self, enabled: _Optional[bool] = ..., collection_interval_ms: _Optional[int] = ...) -> None: ...

class RuntimeRequestSample(_message.Message):
    __slots__ = ("kind", "status_code", "duration_ms", "failed")
    KIND_FIELD_NUMBER: _ClassVar[int]
    STATUS_CODE_FIELD_NUMBER: _ClassVar[int]
    DURATION_MS_FIELD_NUMBER: _ClassVar[int]
    FAILED_FIELD_NUMBER: _ClassVar[int]
    kind: str
    status_code: int
    duration_ms: float
    failed: bool
    def __init__(self, kind: _Optional[str] = ..., status_code: _Optional[int] = ..., duration_ms: _Optional[float] = ..., failed: _Optional[bool] = ...) -> None: ...

class RuntimeRequestStatistics(_message.Message):
    __slots__ = ("count", "errors", "duration_ms", "proxy_count", "proxy_errors", "proxy_duration_ms")
    COUNT_FIELD_NUMBER: _ClassVar[int]
    ERRORS_FIELD_NUMBER: _ClassVar[int]
    DURATION_MS_FIELD_NUMBER: _ClassVar[int]
    PROXY_COUNT_FIELD_NUMBER: _ClassVar[int]
    PROXY_ERRORS_FIELD_NUMBER: _ClassVar[int]
    PROXY_DURATION_MS_FIELD_NUMBER: _ClassVar[int]
    count: int
    errors: int
    duration_ms: float
    proxy_count: int
    proxy_errors: int
    proxy_duration_ms: float
    def __init__(self, count: _Optional[int] = ..., errors: _Optional[int] = ..., duration_ms: _Optional[float] = ..., proxy_count: _Optional[int] = ..., proxy_errors: _Optional[int] = ..., proxy_duration_ms: _Optional[float] = ...) -> None: ...

class RuntimeProcessResources(_message.Message):
    __slots__ = ("service", "pid", "rss_bytes", "cpu_seconds", "error")
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    PID_FIELD_NUMBER: _ClassVar[int]
    RSS_BYTES_FIELD_NUMBER: _ClassVar[int]
    CPU_SECONDS_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    service: str
    pid: int
    rss_bytes: int
    cpu_seconds: float
    error: str
    def __init__(self, service: _Optional[str] = ..., pid: _Optional[int] = ..., rss_bytes: _Optional[int] = ..., cpu_seconds: _Optional[float] = ..., error: _Optional[str] = ...) -> None: ...

class RuntimeObservationStatus(_message.Message):
    __slots__ = ("instance_id", "applied_revision", "telemetry", "statistics", "requests", "samples", "processes", "collection_error", "unsupported_metrics")
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    APPLIED_REVISION_FIELD_NUMBER: _ClassVar[int]
    TELEMETRY_FIELD_NUMBER: _ClassVar[int]
    STATISTICS_FIELD_NUMBER: _ClassVar[int]
    REQUESTS_FIELD_NUMBER: _ClassVar[int]
    SAMPLES_FIELD_NUMBER: _ClassVar[int]
    PROCESSES_FIELD_NUMBER: _ClassVar[int]
    COLLECTION_ERROR_FIELD_NUMBER: _ClassVar[int]
    UNSUPPORTED_METRICS_FIELD_NUMBER: _ClassVar[int]
    instance_id: str
    applied_revision: str
    telemetry: TelemetryRuntimeSettings
    statistics: StatisticsRuntimeSettings
    requests: RuntimeRequestStatistics
    samples: _containers.RepeatedCompositeFieldContainer[RuntimeRequestSample]
    processes: _containers.RepeatedCompositeFieldContainer[RuntimeProcessResources]
    collection_error: str
    unsupported_metrics: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, instance_id: _Optional[str] = ..., applied_revision: _Optional[str] = ..., telemetry: _Optional[_Union[TelemetryRuntimeSettings, _Mapping]] = ..., statistics: _Optional[_Union[StatisticsRuntimeSettings, _Mapping]] = ..., requests: _Optional[_Union[RuntimeRequestStatistics, _Mapping]] = ..., samples: _Optional[_Iterable[_Union[RuntimeRequestSample, _Mapping]]] = ..., processes: _Optional[_Iterable[_Union[RuntimeProcessResources, _Mapping]]] = ..., collection_error: _Optional[str] = ..., unsupported_metrics: _Optional[_Iterable[str]] = ...) -> None: ...

class RuntimeObservationApplyRequest(_message.Message):
    __slots__ = ("instance_id", "revision", "telemetry", "statistics")
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    TELEMETRY_FIELD_NUMBER: _ClassVar[int]
    STATISTICS_FIELD_NUMBER: _ClassVar[int]
    instance_id: str
    revision: str
    telemetry: TelemetryRuntimeSettings
    statistics: StatisticsRuntimeSettings
    def __init__(self, instance_id: _Optional[str] = ..., revision: _Optional[str] = ..., telemetry: _Optional[_Union[TelemetryRuntimeSettings, _Mapping]] = ..., statistics: _Optional[_Union[StatisticsRuntimeSettings, _Mapping]] = ...) -> None: ...

class PluginRuntimeObservationDTO(_message.Message):
    __slots__ = ("instance", "observation", "error")
    INSTANCE_FIELD_NUMBER: _ClassVar[int]
    OBSERVATION_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    instance: _service_plugin_pb2.PluginInstanceView
    observation: RuntimeObservationStatus
    error: str
    def __init__(self, instance: _Optional[_Union[_service_plugin_pb2.PluginInstanceView, _Mapping]] = ..., observation: _Optional[_Union[RuntimeObservationStatus, _Mapping]] = ..., error: _Optional[str] = ...) -> None: ...

class GatewayDiagnosticsDTO(_message.Message):
    __slots__ = ("gateway_id", "gateway_name", "gateway_connection_id", "connection_kind", "status", "checked_at", "selected_workspace_id", "selected_log_id", "workspaces", "logs", "processes", "observation", "plugin_observations", "control_directory", "log_directory")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_NAME_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_KIND_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    CHECKED_AT_FIELD_NUMBER: _ClassVar[int]
    SELECTED_WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    SELECTED_LOG_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACES_FIELD_NUMBER: _ClassVar[int]
    LOGS_FIELD_NUMBER: _ClassVar[int]
    PROCESSES_FIELD_NUMBER: _ClassVar[int]
    OBSERVATION_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_OBSERVATIONS_FIELD_NUMBER: _ClassVar[int]
    CONTROL_DIRECTORY_FIELD_NUMBER: _ClassVar[int]
    LOG_DIRECTORY_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_name: str
    gateway_connection_id: str
    connection_kind: str
    status: str
    checked_at: str
    selected_workspace_id: str
    selected_log_id: str
    workspaces: _containers.RepeatedCompositeFieldContainer[GatewayDiagnosticWorkspaceDTO]
    logs: _containers.RepeatedCompositeFieldContainer[GatewayDiagnosticLogDTO]
    processes: _containers.RepeatedCompositeFieldContainer[GatewayDiagnosticProcessDTO]
    observation: RuntimeObservationStatus
    plugin_observations: _containers.RepeatedCompositeFieldContainer[PluginRuntimeObservationDTO]
    control_directory: str
    log_directory: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_name: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., connection_kind: _Optional[str] = ..., status: _Optional[str] = ..., checked_at: _Optional[str] = ..., selected_workspace_id: _Optional[str] = ..., selected_log_id: _Optional[str] = ..., workspaces: _Optional[_Iterable[_Union[GatewayDiagnosticWorkspaceDTO, _Mapping]]] = ..., logs: _Optional[_Iterable[_Union[GatewayDiagnosticLogDTO, _Mapping]]] = ..., processes: _Optional[_Iterable[_Union[GatewayDiagnosticProcessDTO, _Mapping]]] = ..., observation: _Optional[_Union[RuntimeObservationStatus, _Mapping]] = ..., plugin_observations: _Optional[_Iterable[_Union[PluginRuntimeObservationDTO, _Mapping]]] = ..., control_directory: _Optional[str] = ..., log_directory: _Optional[str] = ...) -> None: ...

class GatewayDiagnosticLogQueryScopeDTO(_message.Message):
    __slots__ = ("source", "workspace_ids")
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_IDS_FIELD_NUMBER: _ClassVar[int]
    source: str
    workspace_ids: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, source: _Optional[str] = ..., workspace_ids: _Optional[_Iterable[str]] = ...) -> None: ...

class GatewayDiagnosticLogQueryRequest(_message.Message):
    __slots__ = ("scope", "query", "limit", "cursor", "deadline_at")
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    QUERY_FIELD_NUMBER: _ClassVar[int]
    LIMIT_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    DEADLINE_AT_FIELD_NUMBER: _ClassVar[int]
    scope: GatewayDiagnosticLogQueryScopeDTO
    query: str
    limit: int
    cursor: str
    deadline_at: float
    def __init__(self, scope: _Optional[_Union[GatewayDiagnosticLogQueryScopeDTO, _Mapping]] = ..., query: _Optional[str] = ..., limit: _Optional[int] = ..., cursor: _Optional[str] = ..., deadline_at: _Optional[float] = ...) -> None: ...

class GatewayDiagnosticLogQuerySourceDTO(_message.Message):
    __slots__ = ("log_id", "source", "service", "label", "workspace_ids", "status", "error")
    LOG_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_IDS_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    log_id: str
    source: str
    service: str
    label: str
    workspace_ids: _containers.RepeatedScalarFieldContainer[str]
    status: str
    error: str
    def __init__(self, log_id: _Optional[str] = ..., source: _Optional[str] = ..., service: _Optional[str] = ..., label: _Optional[str] = ..., workspace_ids: _Optional[_Iterable[str]] = ..., status: _Optional[str] = ..., error: _Optional[str] = ...) -> None: ...

class GatewayDiagnosticLogReferenceDTO(_message.Message):
    __slots__ = ("gateway_id", "log_id", "device", "inode", "line_start", "line_end", "content_version", "start_codepoint", "end_codepoint")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    LOG_ID_FIELD_NUMBER: _ClassVar[int]
    DEVICE_FIELD_NUMBER: _ClassVar[int]
    INODE_FIELD_NUMBER: _ClassVar[int]
    LINE_START_FIELD_NUMBER: _ClassVar[int]
    LINE_END_FIELD_NUMBER: _ClassVar[int]
    CONTENT_VERSION_FIELD_NUMBER: _ClassVar[int]
    START_CODEPOINT_FIELD_NUMBER: _ClassVar[int]
    END_CODEPOINT_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    log_id: str
    device: str
    inode: str
    line_start: int
    line_end: int
    content_version: str
    start_codepoint: int
    end_codepoint: int
    def __init__(self, gateway_id: _Optional[str] = ..., log_id: _Optional[str] = ..., device: _Optional[str] = ..., inode: _Optional[str] = ..., line_start: _Optional[int] = ..., line_end: _Optional[int] = ..., content_version: _Optional[str] = ..., start_codepoint: _Optional[int] = ..., end_codepoint: _Optional[int] = ...) -> None: ...

class GatewayDiagnosticLogMatchDTO(_message.Message):
    __slots__ = ("source", "reference", "preview", "preview_start_codepoint")
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    REFERENCE_FIELD_NUMBER: _ClassVar[int]
    PREVIEW_FIELD_NUMBER: _ClassVar[int]
    PREVIEW_START_CODEPOINT_FIELD_NUMBER: _ClassVar[int]
    source: GatewayDiagnosticLogQuerySourceDTO
    reference: GatewayDiagnosticLogReferenceDTO
    preview: str
    preview_start_codepoint: int
    def __init__(self, source: _Optional[_Union[GatewayDiagnosticLogQuerySourceDTO, _Mapping]] = ..., reference: _Optional[_Union[GatewayDiagnosticLogReferenceDTO, _Mapping]] = ..., preview: _Optional[str] = ..., preview_start_codepoint: _Optional[int] = ...) -> None: ...

class GatewayDiagnosticLogQueryResultDTO(_message.Message):
    __slots__ = ("gateway_id", "scope", "query", "items", "sources", "complete", "cursor", "limited_reason", "scanned_sources", "scanned_lines", "scanned_bytes")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    QUERY_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    SOURCES_FIELD_NUMBER: _ClassVar[int]
    COMPLETE_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    LIMITED_REASON_FIELD_NUMBER: _ClassVar[int]
    SCANNED_SOURCES_FIELD_NUMBER: _ClassVar[int]
    SCANNED_LINES_FIELD_NUMBER: _ClassVar[int]
    SCANNED_BYTES_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    scope: GatewayDiagnosticLogQueryScopeDTO
    query: str
    items: _containers.RepeatedCompositeFieldContainer[GatewayDiagnosticLogMatchDTO]
    sources: _containers.RepeatedCompositeFieldContainer[GatewayDiagnosticLogQuerySourceDTO]
    complete: bool
    cursor: str
    limited_reason: str
    scanned_sources: int
    scanned_lines: int
    scanned_bytes: int
    def __init__(self, gateway_id: _Optional[str] = ..., scope: _Optional[_Union[GatewayDiagnosticLogQueryScopeDTO, _Mapping]] = ..., query: _Optional[str] = ..., items: _Optional[_Iterable[_Union[GatewayDiagnosticLogMatchDTO, _Mapping]]] = ..., sources: _Optional[_Iterable[_Union[GatewayDiagnosticLogQuerySourceDTO, _Mapping]]] = ..., complete: _Optional[bool] = ..., cursor: _Optional[str] = ..., limited_reason: _Optional[str] = ..., scanned_sources: _Optional[int] = ..., scanned_lines: _Optional[int] = ..., scanned_bytes: _Optional[int] = ...) -> None: ...

class GatewayDiagnosticLogLocateRequest(_message.Message):
    __slots__ = ("scope", "reference", "include_context")
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    REFERENCE_FIELD_NUMBER: _ClassVar[int]
    INCLUDE_CONTEXT_FIELD_NUMBER: _ClassVar[int]
    scope: GatewayDiagnosticLogQueryScopeDTO
    reference: GatewayDiagnosticLogReferenceDTO
    include_context: bool
    def __init__(self, scope: _Optional[_Union[GatewayDiagnosticLogQueryScopeDTO, _Mapping]] = ..., reference: _Optional[_Union[GatewayDiagnosticLogReferenceDTO, _Mapping]] = ..., include_context: _Optional[bool] = ...) -> None: ...

class GatewayDiagnosticLogLocationDTO(_message.Message):
    __slots__ = ("source", "reference", "text", "window", "selection")
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    REFERENCE_FIELD_NUMBER: _ClassVar[int]
    TEXT_FIELD_NUMBER: _ClassVar[int]
    WINDOW_FIELD_NUMBER: _ClassVar[int]
    SELECTION_FIELD_NUMBER: _ClassVar[int]
    source: GatewayDiagnosticLogQuerySourceDTO
    reference: GatewayDiagnosticLogReferenceDTO
    text: str
    window: GatewayDiagnosticLogWindowDTO
    selection: GatewayDiagnosticLogSelectionDTO
    def __init__(self, source: _Optional[_Union[GatewayDiagnosticLogQuerySourceDTO, _Mapping]] = ..., reference: _Optional[_Union[GatewayDiagnosticLogReferenceDTO, _Mapping]] = ..., text: _Optional[str] = ..., window: _Optional[_Union[GatewayDiagnosticLogWindowDTO, _Mapping]] = ..., selection: _Optional[_Union[GatewayDiagnosticLogSelectionDTO, _Mapping]] = ...) -> None: ...

class GatewayDiagnosticLogSelectionDTO(_message.Message):
    __slots__ = ("start_codepoint", "end_codepoint")
    START_CODEPOINT_FIELD_NUMBER: _ClassVar[int]
    END_CODEPOINT_FIELD_NUMBER: _ClassVar[int]
    start_codepoint: int
    end_codepoint: int
    def __init__(self, start_codepoint: _Optional[int] = ..., end_codepoint: _Optional[int] = ...) -> None: ...

class GatewayDirectoryEntryDTO(_message.Message):
    __slots__ = ("name", "path")
    NAME_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    name: str
    path: str
    def __init__(self, name: _Optional[str] = ..., path: _Optional[str] = ...) -> None: ...

class GatewayMissingDirectoryDTO(_message.Message):
    __slots__ = ("path", "display_path")
    PATH_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_PATH_FIELD_NUMBER: _ClassVar[int]
    path: str
    display_path: str
    def __init__(self, path: _Optional[str] = ..., display_path: _Optional[str] = ...) -> None: ...

class GatewayDirectoryListDTO(_message.Message):
    __slots__ = ("path", "parent_path", "home_path", "entries", "truncated", "limit", "name", "volumes", "display_path", "missing")
    PATH_FIELD_NUMBER: _ClassVar[int]
    PARENT_PATH_FIELD_NUMBER: _ClassVar[int]
    HOME_PATH_FIELD_NUMBER: _ClassVar[int]
    ENTRIES_FIELD_NUMBER: _ClassVar[int]
    TRUNCATED_FIELD_NUMBER: _ClassVar[int]
    LIMIT_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    VOLUMES_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_PATH_FIELD_NUMBER: _ClassVar[int]
    MISSING_FIELD_NUMBER: _ClassVar[int]
    path: str
    parent_path: str
    home_path: str
    entries: _containers.RepeatedCompositeFieldContainer[GatewayDirectoryEntryDTO]
    truncated: bool
    limit: int
    name: str
    volumes: _containers.RepeatedCompositeFieldContainer[GatewayDirectoryEntryDTO]
    display_path: str
    missing: GatewayMissingDirectoryDTO
    def __init__(self, path: _Optional[str] = ..., parent_path: _Optional[str] = ..., home_path: _Optional[str] = ..., entries: _Optional[_Iterable[_Union[GatewayDirectoryEntryDTO, _Mapping]]] = ..., truncated: _Optional[bool] = ..., limit: _Optional[int] = ..., name: _Optional[str] = ..., volumes: _Optional[_Iterable[_Union[GatewayDirectoryEntryDTO, _Mapping]]] = ..., display_path: _Optional[str] = ..., missing: _Optional[_Union[GatewayMissingDirectoryDTO, _Mapping]] = ...) -> None: ...

class WorkspaceIdentityMappingDTO(_message.Message):
    __slots__ = ("legacy_workspace_id", "gateway_id", "workspace_id")
    LEGACY_WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    legacy_workspace_id: str
    gateway_id: str
    workspace_id: str
    def __init__(self, legacy_workspace_id: _Optional[str] = ..., gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ...) -> None: ...

class WorkspaceIdentityRecoveryDTO(_message.Message):
    __slots__ = ("format_version", "migration_id", "registry_gateway_id", "mappings")
    FORMAT_VERSION_FIELD_NUMBER: _ClassVar[int]
    MIGRATION_ID_FIELD_NUMBER: _ClassVar[int]
    REGISTRY_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    MAPPINGS_FIELD_NUMBER: _ClassVar[int]
    format_version: int
    migration_id: str
    registry_gateway_id: str
    mappings: _containers.RepeatedCompositeFieldContainer[WorkspaceIdentityMappingDTO]
    def __init__(self, format_version: _Optional[int] = ..., migration_id: _Optional[str] = ..., registry_gateway_id: _Optional[str] = ..., mappings: _Optional[_Iterable[_Union[WorkspaceIdentityMappingDTO, _Mapping]]] = ...) -> None: ...

class GatewayClientRecoveryDTO(_message.Message):
    __slots__ = ("gateway_id", "workspace_identity")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_IDENTITY_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_identity: WorkspaceIdentityRecoveryDTO
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_identity: _Optional[_Union[WorkspaceIdentityRecoveryDTO, _Mapping]] = ...) -> None: ...

class GatewayHealthDTO(_message.Message):
    __slots__ = ("status", "process_id", "development_restart_available", "gateway_id", "active_workspace")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    PROCESS_ID_FIELD_NUMBER: _ClassVar[int]
    DEVELOPMENT_RESTART_AVAILABLE_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_WORKSPACE_FIELD_NUMBER: _ClassVar[int]
    status: str
    process_id: int
    development_restart_available: bool
    gateway_id: str
    active_workspace: GatewaySearchWorkspaceOwnerDTO
    def __init__(self, status: _Optional[str] = ..., process_id: _Optional[int] = ..., development_restart_available: _Optional[bool] = ..., gateway_id: _Optional[str] = ..., active_workspace: _Optional[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]] = ...) -> None: ...

class GatewayInboundAccessListDTO(_message.Message):
    __slots__ = ("gateway_id", "peers", "items")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    PEERS_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    peers: _containers.RepeatedCompositeFieldContainer[GatewayInboundPeerDTO]
    items: _containers.RepeatedCompositeFieldContainer[GatewayInboundWorkspaceDTO]
    def __init__(self, gateway_id: _Optional[str] = ..., peers: _Optional[_Iterable[_Union[GatewayInboundPeerDTO, _Mapping]]] = ..., items: _Optional[_Iterable[_Union[GatewayInboundWorkspaceDTO, _Mapping]]] = ...) -> None: ...

class GatewayInboundPeerDTO(_message.Message):
    __slots__ = ("connection_id", "peer_gateway_id", "credential_expires_at")
    CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    PEER_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    CREDENTIAL_EXPIRES_AT_FIELD_NUMBER: _ClassVar[int]
    connection_id: str
    peer_gateway_id: str
    credential_expires_at: str
    def __init__(self, connection_id: _Optional[str] = ..., peer_gateway_id: _Optional[str] = ..., credential_expires_at: _Optional[str] = ...) -> None: ...

class GatewayInboundWorkspaceDTO(_message.Message):
    __slots__ = ("workspace_id", "name", "status", "managed", "system_default")
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    MANAGED_FIELD_NUMBER: _ClassVar[int]
    SYSTEM_DEFAULT_FIELD_NUMBER: _ClassVar[int]
    workspace_id: str
    name: str
    status: str
    managed: bool
    system_default: bool
    def __init__(self, workspace_id: _Optional[str] = ..., name: _Optional[str] = ..., status: _Optional[str] = ..., managed: _Optional[bool] = ..., system_default: _Optional[bool] = ...) -> None: ...

class GatewayManagedWorkspaceDTO(_message.Message):
    __slots__ = ("gateway_id", "workspace_id", "name", "status", "removable", "system_default")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    REMOVABLE_FIELD_NUMBER: _ClassVar[int]
    SYSTEM_DEFAULT_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_id: str
    name: str
    status: str
    removable: bool
    system_default: bool
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., name: _Optional[str] = ..., status: _Optional[str] = ..., removable: _Optional[bool] = ..., system_default: _Optional[bool] = ...) -> None: ...

class GatewayManagedWorkspaceListDTO(_message.Message):
    __slots__ = ("gateway_connection_id", "gateway_id", "gateway_name", "connection_kind", "items", "created_workspace_id")
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_NAME_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_KIND_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    CREATED_WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_connection_id: str
    gateway_id: str
    gateway_name: str
    connection_kind: str
    items: _containers.RepeatedCompositeFieldContainer[GatewayManagedWorkspaceDTO]
    created_workspace_id: str
    def __init__(self, gateway_connection_id: _Optional[str] = ..., gateway_id: _Optional[str] = ..., gateway_name: _Optional[str] = ..., connection_kind: _Optional[str] = ..., items: _Optional[_Iterable[_Union[GatewayManagedWorkspaceDTO, _Mapping]]] = ..., created_workspace_id: _Optional[str] = ...) -> None: ...

class GatewayRemoteConnectionSummaryDTO(_message.Message):
    __slots__ = ("gateway_connection_id", "gateway_id", "name", "host", "port", "username", "ssh_config_host", "remote_gateway_port", "config_event_cursor", "config_reload_state", "restart_required", "candidate_ref", "status", "connection_error", "failure_scope", "generation", "attempt", "retry_after_ms", "actions", "registration_id")
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    HOST_FIELD_NUMBER: _ClassVar[int]
    PORT_FIELD_NUMBER: _ClassVar[int]
    USERNAME_FIELD_NUMBER: _ClassVar[int]
    SSH_CONFIG_HOST_FIELD_NUMBER: _ClassVar[int]
    REMOTE_GATEWAY_PORT_FIELD_NUMBER: _ClassVar[int]
    CONFIG_EVENT_CURSOR_FIELD_NUMBER: _ClassVar[int]
    CONFIG_RELOAD_STATE_FIELD_NUMBER: _ClassVar[int]
    RESTART_REQUIRED_FIELD_NUMBER: _ClassVar[int]
    CANDIDATE_REF_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_ERROR_FIELD_NUMBER: _ClassVar[int]
    FAILURE_SCOPE_FIELD_NUMBER: _ClassVar[int]
    GENERATION_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    RETRY_AFTER_MS_FIELD_NUMBER: _ClassVar[int]
    ACTIONS_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_connection_id: str
    gateway_id: str
    name: str
    host: str
    port: int
    username: str
    ssh_config_host: str
    remote_gateway_port: int
    config_event_cursor: int
    config_reload_state: str
    restart_required: bool
    candidate_ref: str
    status: str
    connection_error: str
    failure_scope: str
    generation: int
    attempt: int
    retry_after_ms: int
    actions: _containers.RepeatedScalarFieldContainer[str]
    registration_id: str
    def __init__(self, gateway_connection_id: _Optional[str] = ..., gateway_id: _Optional[str] = ..., name: _Optional[str] = ..., host: _Optional[str] = ..., port: _Optional[int] = ..., username: _Optional[str] = ..., ssh_config_host: _Optional[str] = ..., remote_gateway_port: _Optional[int] = ..., config_event_cursor: _Optional[int] = ..., config_reload_state: _Optional[str] = ..., restart_required: _Optional[bool] = ..., candidate_ref: _Optional[str] = ..., status: _Optional[str] = ..., connection_error: _Optional[str] = ..., failure_scope: _Optional[str] = ..., generation: _Optional[int] = ..., attempt: _Optional[int] = ..., retry_after_ms: _Optional[int] = ..., actions: _Optional[_Iterable[str]] = ..., registration_id: _Optional[str] = ...) -> None: ...

class GatewayResourceDTO(_message.Message):
    __slots__ = ("gateway_connection_id", "gateway_name", "workspace_id", "workspace_name", "connection_kind", "session_id", "session_title", "resource", "gateway_id")
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_NAME_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_NAME_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_KIND_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    SESSION_TITLE_FIELD_NUMBER: _ClassVar[int]
    RESOURCE_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_connection_id: str
    gateway_name: str
    workspace_id: str
    workspace_name: str
    connection_kind: str
    session_id: str
    session_title: str
    resource: _struct_pb2.Struct
    gateway_id: str
    def __init__(self, gateway_connection_id: _Optional[str] = ..., gateway_name: _Optional[str] = ..., workspace_id: _Optional[str] = ..., workspace_name: _Optional[str] = ..., connection_kind: _Optional[str] = ..., session_id: _Optional[str] = ..., session_title: _Optional[str] = ..., resource: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., gateway_id: _Optional[str] = ...) -> None: ...

class GatewayResourceListDTO(_message.Message):
    __slots__ = ("items", "errors")
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    ERRORS_FIELD_NUMBER: _ClassVar[int]
    items: _containers.RepeatedCompositeFieldContainer[GatewayResourceDTO]
    errors: _containers.RepeatedCompositeFieldContainer[GatewayResourceScopeErrorDTO]
    def __init__(self, items: _Optional[_Iterable[_Union[GatewayResourceDTO, _Mapping]]] = ..., errors: _Optional[_Iterable[_Union[GatewayResourceScopeErrorDTO, _Mapping]]] = ...) -> None: ...

class GatewayResourceScopeErrorDTO(_message.Message):
    __slots__ = ("scope_key", "label", "message")
    SCOPE_KEY_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    scope_key: str
    label: str
    message: str
    def __init__(self, scope_key: _Optional[str] = ..., label: _Optional[str] = ..., message: _Optional[str] = ...) -> None: ...

class GatewayRuntimeDesiredWorkspaceSet(_message.Message):
    __slots__ = ("workspace_ids",)
    WORKSPACE_IDS_FIELD_NUMBER: _ClassVar[int]
    workspace_ids: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, workspace_ids: _Optional[_Iterable[str]] = ...) -> None: ...

class GatewayRuntimeGroupRequest(_message.Message):
    __slots__ = ("expected_backend_generation", "expected_workspace_ids", "desired_workspace_ids")
    EXPECTED_BACKEND_GENERATION_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_WORKSPACE_IDS_FIELD_NUMBER: _ClassVar[int]
    DESIRED_WORKSPACE_IDS_FIELD_NUMBER: _ClassVar[int]
    expected_backend_generation: str
    expected_workspace_ids: _containers.RepeatedScalarFieldContainer[str]
    desired_workspace_ids: GatewayRuntimeDesiredWorkspaceSet
    def __init__(self, expected_backend_generation: _Optional[str] = ..., expected_workspace_ids: _Optional[_Iterable[str]] = ..., desired_workspace_ids: _Optional[_Union[GatewayRuntimeDesiredWorkspaceSet, _Mapping]] = ...) -> None: ...

class GatewayRuntimeBlockerDTO(_message.Message):
    __slots__ = ("kind", "resource_id", "session_id", "status", "detail", "workspace_id", "gateway_id")
    KIND_FIELD_NUMBER: _ClassVar[int]
    RESOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    kind: str
    resource_id: str
    session_id: str
    status: str
    detail: str
    workspace_id: str
    gateway_id: str
    def __init__(self, kind: _Optional[str] = ..., resource_id: _Optional[str] = ..., session_id: _Optional[str] = ..., status: _Optional[str] = ..., detail: _Optional[str] = ..., workspace_id: _Optional[str] = ..., gateway_id: _Optional[str] = ...) -> None: ...

class GatewayRuntimeRestartResultDTO(_message.Message):
    __slots__ = ("workspace_id", "status", "forced", "blockers", "workspaces", "backend_generation", "affected_workspace_ids", "gateway_id", "committed_config_candidate_id")
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    FORCED_FIELD_NUMBER: _ClassVar[int]
    BLOCKERS_FIELD_NUMBER: _ClassVar[int]
    WORKSPACES_FIELD_NUMBER: _ClassVar[int]
    BACKEND_GENERATION_FIELD_NUMBER: _ClassVar[int]
    AFFECTED_WORKSPACE_IDS_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    COMMITTED_CONFIG_CANDIDATE_ID_FIELD_NUMBER: _ClassVar[int]
    workspace_id: str
    status: str
    forced: bool
    blockers: _containers.RepeatedCompositeFieldContainer[GatewayRuntimeBlockerDTO]
    workspaces: GatewayWorkspaceListDTO
    backend_generation: str
    affected_workspace_ids: _containers.RepeatedScalarFieldContainer[str]
    gateway_id: str
    committed_config_candidate_id: str
    def __init__(self, workspace_id: _Optional[str] = ..., status: _Optional[str] = ..., forced: _Optional[bool] = ..., blockers: _Optional[_Iterable[_Union[GatewayRuntimeBlockerDTO, _Mapping]]] = ..., workspaces: _Optional[_Union[GatewayWorkspaceListDTO, _Mapping]] = ..., backend_generation: _Optional[str] = ..., affected_workspace_ids: _Optional[_Iterable[str]] = ..., gateway_id: _Optional[str] = ..., committed_config_candidate_id: _Optional[str] = ...) -> None: ...

class GatewayRuntimeStateResultDTO(_message.Message):
    __slots__ = ("workspace_id", "status", "blockers", "workspaces", "backend_generation", "affected_workspace_ids", "gateway_id")
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    BLOCKERS_FIELD_NUMBER: _ClassVar[int]
    WORKSPACES_FIELD_NUMBER: _ClassVar[int]
    BACKEND_GENERATION_FIELD_NUMBER: _ClassVar[int]
    AFFECTED_WORKSPACE_IDS_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    workspace_id: str
    status: str
    blockers: _containers.RepeatedCompositeFieldContainer[GatewayRuntimeBlockerDTO]
    workspaces: GatewayWorkspaceListDTO
    backend_generation: str
    affected_workspace_ids: _containers.RepeatedScalarFieldContainer[str]
    gateway_id: str
    def __init__(self, workspace_id: _Optional[str] = ..., status: _Optional[str] = ..., blockers: _Optional[_Iterable[_Union[GatewayRuntimeBlockerDTO, _Mapping]]] = ..., workspaces: _Optional[_Union[GatewayWorkspaceListDTO, _Mapping]] = ..., backend_generation: _Optional[str] = ..., affected_workspace_ids: _Optional[_Iterable[str]] = ..., gateway_id: _Optional[str] = ...) -> None: ...

class GatewayServiceStatusDTO(_message.Message):
    __slots__ = ("status", "health_path", "local_url", "local_port", "remote_host", "remote_port", "error")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    HEALTH_PATH_FIELD_NUMBER: _ClassVar[int]
    LOCAL_URL_FIELD_NUMBER: _ClassVar[int]
    LOCAL_PORT_FIELD_NUMBER: _ClassVar[int]
    REMOTE_HOST_FIELD_NUMBER: _ClassVar[int]
    REMOTE_PORT_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    status: str
    health_path: str
    local_url: str
    local_port: int
    remote_host: str
    remote_port: int
    error: str
    def __init__(self, status: _Optional[str] = ..., health_path: _Optional[str] = ..., local_url: _Optional[str] = ..., local_port: _Optional[int] = ..., remote_host: _Optional[str] = ..., remote_port: _Optional[int] = ..., error: _Optional[str] = ...) -> None: ...

class GatewaySearchWorkspaceOwnerDTO(_message.Message):
    __slots__ = ("gateway_id", "workspace_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ...) -> None: ...

class GatewayWorkspaceDiscoveryHitDTO(_message.Message):
    __slots__ = ("owner", "name", "navigation_node_id", "breadcrumb_node_ids", "breadcrumb_names")
    OWNER_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    NAVIGATION_NODE_ID_FIELD_NUMBER: _ClassVar[int]
    BREADCRUMB_NODE_IDS_FIELD_NUMBER: _ClassVar[int]
    BREADCRUMB_NAMES_FIELD_NUMBER: _ClassVar[int]
    owner: GatewaySearchWorkspaceOwnerDTO
    name: str
    navigation_node_id: str
    breadcrumb_node_ids: _containers.RepeatedScalarFieldContainer[str]
    breadcrumb_names: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, owner: _Optional[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]] = ..., name: _Optional[str] = ..., navigation_node_id: _Optional[str] = ..., breadcrumb_node_ids: _Optional[_Iterable[str]] = ..., breadcrumb_names: _Optional[_Iterable[str]] = ...) -> None: ...

class GatewayNavigationFolderDiscoveryHitDTO(_message.Message):
    __slots__ = ("name", "navigation_node_id", "breadcrumb_node_ids", "breadcrumb_names")
    NAME_FIELD_NUMBER: _ClassVar[int]
    NAVIGATION_NODE_ID_FIELD_NUMBER: _ClassVar[int]
    BREADCRUMB_NODE_IDS_FIELD_NUMBER: _ClassVar[int]
    BREADCRUMB_NAMES_FIELD_NUMBER: _ClassVar[int]
    name: str
    navigation_node_id: str
    breadcrumb_node_ids: _containers.RepeatedScalarFieldContainer[str]
    breadcrumb_names: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, name: _Optional[str] = ..., navigation_node_id: _Optional[str] = ..., breadcrumb_node_ids: _Optional[_Iterable[str]] = ..., breadcrumb_names: _Optional[_Iterable[str]] = ...) -> None: ...

class GatewayWorkspaceDiscoveryResultsDTO(_message.Message):
    __slots__ = ("gateway_id", "query", "resolved_at", "source", "items", "cursor", "complete", "folders")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    QUERY_FIELD_NUMBER: _ClassVar[int]
    RESOLVED_AT_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    COMPLETE_FIELD_NUMBER: _ClassVar[int]
    FOLDERS_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    query: str
    resolved_at: _timestamp_pb2.Timestamp
    source: str
    items: _containers.RepeatedCompositeFieldContainer[GatewayWorkspaceDiscoveryHitDTO]
    cursor: str
    complete: bool
    folders: _containers.RepeatedCompositeFieldContainer[GatewayNavigationFolderDiscoveryHitDTO]
    def __init__(self, gateway_id: _Optional[str] = ..., query: _Optional[str] = ..., resolved_at: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., source: _Optional[str] = ..., items: _Optional[_Iterable[_Union[GatewayWorkspaceDiscoveryHitDTO, _Mapping]]] = ..., cursor: _Optional[str] = ..., complete: _Optional[bool] = ..., folders: _Optional[_Iterable[_Union[GatewayNavigationFolderDiscoveryHitDTO, _Mapping]]] = ...) -> None: ...

class GatewaySearchScopeDTO(_message.Message):
    __slots__ = ("version", "gateway_id", "resolved_at", "mode", "owners")
    VERSION_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    RESOLVED_AT_FIELD_NUMBER: _ClassVar[int]
    MODE_FIELD_NUMBER: _ClassVar[int]
    OWNERS_FIELD_NUMBER: _ClassVar[int]
    version: int
    gateway_id: str
    resolved_at: _timestamp_pb2.Timestamp
    mode: str
    owners: _containers.RepeatedCompositeFieldContainer[GatewaySearchWorkspaceOwnerDTO]
    def __init__(self, version: _Optional[int] = ..., gateway_id: _Optional[str] = ..., resolved_at: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., mode: _Optional[str] = ..., owners: _Optional[_Iterable[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]]] = ...) -> None: ...

class GatewaySearchScopeRequest(_message.Message):
    __slots__ = ("mode", "origin", "owners", "scope")
    MODE_FIELD_NUMBER: _ClassVar[int]
    ORIGIN_FIELD_NUMBER: _ClassVar[int]
    OWNERS_FIELD_NUMBER: _ClassVar[int]
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    mode: str
    origin: GatewaySearchWorkspaceOwnerDTO
    owners: _containers.RepeatedCompositeFieldContainer[GatewaySearchWorkspaceOwnerDTO]
    scope: GatewaySearchScopeDTO
    def __init__(self, mode: _Optional[str] = ..., origin: _Optional[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]] = ..., owners: _Optional[_Iterable[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]]] = ..., scope: _Optional[_Union[GatewaySearchScopeDTO, _Mapping]] = ...) -> None: ...

class GatewaySearchScopeBranchDTO(_message.Message):
    __slots__ = ("owner", "state", "code", "message")
    OWNER_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    CODE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    owner: GatewaySearchWorkspaceOwnerDTO
    state: str
    code: str
    message: str
    def __init__(self, owner: _Optional[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]] = ..., state: _Optional[str] = ..., code: _Optional[str] = ..., message: _Optional[str] = ...) -> None: ...

class GatewaySearchScopeResolutionDTO(_message.Message):
    __slots__ = ("scope", "branches")
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    BRANCHES_FIELD_NUMBER: _ClassVar[int]
    scope: GatewaySearchScopeDTO
    branches: _containers.RepeatedCompositeFieldContainer[GatewaySearchScopeBranchDTO]
    def __init__(self, scope: _Optional[_Union[GatewaySearchScopeDTO, _Mapping]] = ..., branches: _Optional[_Iterable[_Union[GatewaySearchScopeBranchDTO, _Mapping]]] = ...) -> None: ...

class GatewayUIAssetDTO(_message.Message):
    __slots__ = ("asset_id", "original_filename", "content_type", "size", "sha256", "imported_at", "url")
    ASSET_ID_FIELD_NUMBER: _ClassVar[int]
    ORIGINAL_FILENAME_FIELD_NUMBER: _ClassVar[int]
    CONTENT_TYPE_FIELD_NUMBER: _ClassVar[int]
    SIZE_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    IMPORTED_AT_FIELD_NUMBER: _ClassVar[int]
    URL_FIELD_NUMBER: _ClassVar[int]
    asset_id: str
    original_filename: str
    content_type: str
    size: int
    sha256: str
    imported_at: str
    url: str
    def __init__(self, asset_id: _Optional[str] = ..., original_filename: _Optional[str] = ..., content_type: _Optional[str] = ..., size: _Optional[int] = ..., sha256: _Optional[str] = ..., imported_at: _Optional[str] = ..., url: _Optional[str] = ...) -> None: ...

class GatewayUIAssetListDTO(_message.Message):
    __slots__ = ("items",)
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    items: _containers.RepeatedCompositeFieldContainer[GatewayUIAssetDTO]
    def __init__(self, items: _Optional[_Iterable[_Union[GatewayUIAssetDTO, _Mapping]]] = ...) -> None: ...

class GatewayManagementTargetDTO(_message.Message):
    __slots__ = ("gateway_id", "name", "connection_kind", "gateway_connection_id", "connection_error", "source_owner", "remote_gateway_port", "host", "port", "username", "ssh_config_host", "private_key_path", "configuration_revision", "status", "enabled", "reverse_access_status", "reverse_access_revision", "failure_scope", "generation", "attempt", "retry_after_ms", "actions", "registration_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_KIND_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_ERROR_FIELD_NUMBER: _ClassVar[int]
    SOURCE_OWNER_FIELD_NUMBER: _ClassVar[int]
    REMOTE_GATEWAY_PORT_FIELD_NUMBER: _ClassVar[int]
    HOST_FIELD_NUMBER: _ClassVar[int]
    PORT_FIELD_NUMBER: _ClassVar[int]
    USERNAME_FIELD_NUMBER: _ClassVar[int]
    SSH_CONFIG_HOST_FIELD_NUMBER: _ClassVar[int]
    PRIVATE_KEY_PATH_FIELD_NUMBER: _ClassVar[int]
    CONFIGURATION_REVISION_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    REVERSE_ACCESS_STATUS_FIELD_NUMBER: _ClassVar[int]
    REVERSE_ACCESS_REVISION_FIELD_NUMBER: _ClassVar[int]
    FAILURE_SCOPE_FIELD_NUMBER: _ClassVar[int]
    GENERATION_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    RETRY_AFTER_MS_FIELD_NUMBER: _ClassVar[int]
    ACTIONS_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    name: str
    connection_kind: str
    gateway_connection_id: str
    connection_error: str
    source_owner: str
    remote_gateway_port: int
    host: str
    port: int
    username: str
    ssh_config_host: str
    private_key_path: str
    configuration_revision: str
    status: str
    enabled: bool
    reverse_access_status: str
    reverse_access_revision: str
    failure_scope: str
    generation: int
    attempt: int
    retry_after_ms: int
    actions: _containers.RepeatedScalarFieldContainer[str]
    registration_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., name: _Optional[str] = ..., connection_kind: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ..., connection_error: _Optional[str] = ..., source_owner: _Optional[str] = ..., remote_gateway_port: _Optional[int] = ..., host: _Optional[str] = ..., port: _Optional[int] = ..., username: _Optional[str] = ..., ssh_config_host: _Optional[str] = ..., private_key_path: _Optional[str] = ..., configuration_revision: _Optional[str] = ..., status: _Optional[str] = ..., enabled: _Optional[bool] = ..., reverse_access_status: _Optional[str] = ..., reverse_access_revision: _Optional[str] = ..., failure_scope: _Optional[str] = ..., generation: _Optional[int] = ..., attempt: _Optional[int] = ..., retry_after_ms: _Optional[int] = ..., actions: _Optional[_Iterable[str]] = ..., registration_id: _Optional[str] = ...) -> None: ...

class GatewayManagementDirectoryDTO(_message.Message):
    __slots__ = ("local_gateway_id", "items", "revision", "instance_id", "sequence")
    LOCAL_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    local_gateway_id: str
    items: _containers.RepeatedCompositeFieldContainer[GatewayManagementTargetDTO]
    revision: int
    instance_id: str
    sequence: int
    def __init__(self, local_gateway_id: _Optional[str] = ..., items: _Optional[_Iterable[_Union[GatewayManagementTargetDTO, _Mapping]]] = ..., revision: _Optional[int] = ..., instance_id: _Optional[str] = ..., sequence: _Optional[int] = ...) -> None: ...

class GatewayUserDataSourceDTO(_message.Message):
    __slots__ = ("gateway_id", "connection_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    connection_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., connection_id: _Optional[str] = ...) -> None: ...

class GatewayUserDataResourceDTO(_message.Message):
    __slots__ = ("enabled", "state", "readable", "writable", "reason")
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    READABLE_FIELD_NUMBER: _ClassVar[int]
    WRITABLE_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    enabled: bool
    state: str
    readable: bool
    writable: bool
    reason: str
    def __init__(self, enabled: _Optional[bool] = ..., state: _Optional[str] = ..., readable: _Optional[bool] = ..., writable: _Optional[bool] = ..., reason: _Optional[str] = ...) -> None: ...

class GatewayUserDataStatusDTO(_message.Message):
    __slots__ = ("directory", "source", "memory", "skills", "instructions")
    DIRECTORY_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    MEMORY_FIELD_NUMBER: _ClassVar[int]
    SKILLS_FIELD_NUMBER: _ClassVar[int]
    INSTRUCTIONS_FIELD_NUMBER: _ClassVar[int]
    directory: GatewayManagementDirectoryDTO
    source: GatewayUserDataSourceDTO
    memory: GatewayUserDataResourceDTO
    skills: GatewayUserDataResourceDTO
    instructions: GatewayUserDataResourceDTO
    def __init__(self, directory: _Optional[_Union[GatewayManagementDirectoryDTO, _Mapping]] = ..., source: _Optional[_Union[GatewayUserDataSourceDTO, _Mapping]] = ..., memory: _Optional[_Union[GatewayUserDataResourceDTO, _Mapping]] = ..., skills: _Optional[_Union[GatewayUserDataResourceDTO, _Mapping]] = ..., instructions: _Optional[_Union[GatewayUserDataResourceDTO, _Mapping]] = ...) -> None: ...

class GatewayUserDataImportItemDTO(_message.Message):
    __slots__ = ("operation_id", "kind", "name", "source_text", "target_text", "preview_token", "state", "reason")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    SOURCE_TEXT_FIELD_NUMBER: _ClassVar[int]
    TARGET_TEXT_FIELD_NUMBER: _ClassVar[int]
    PREVIEW_TOKEN_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    kind: str
    name: str
    source_text: str
    target_text: str
    preview_token: str
    state: str
    reason: str
    def __init__(self, operation_id: _Optional[str] = ..., kind: _Optional[str] = ..., name: _Optional[str] = ..., source_text: _Optional[str] = ..., target_text: _Optional[str] = ..., preview_token: _Optional[str] = ..., state: _Optional[str] = ..., reason: _Optional[str] = ...) -> None: ...

class GatewayUserDataImportPreviewDTO(_message.Message):
    __slots__ = ("gateway_id", "target_gateway_id", "connection_id", "items")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    TARGET_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    target_gateway_id: str
    connection_id: str
    items: _containers.RepeatedCompositeFieldContainer[GatewayUserDataImportItemDTO]
    def __init__(self, gateway_id: _Optional[str] = ..., target_gateway_id: _Optional[str] = ..., connection_id: _Optional[str] = ..., items: _Optional[_Iterable[_Union[GatewayUserDataImportItemDTO, _Mapping]]] = ...) -> None: ...

class GatewayUserDataImportConfirmRequest(_message.Message):
    __slots__ = ("operation_id", "preview_token", "replace")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    PREVIEW_TOKEN_FIELD_NUMBER: _ClassVar[int]
    REPLACE_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    preview_token: str
    replace: bool
    def __init__(self, operation_id: _Optional[str] = ..., preview_token: _Optional[str] = ..., replace: _Optional[bool] = ...) -> None: ...

class GatewayUserDataImportResultDTO(_message.Message):
    __slots__ = ("operation_id", "state", "reason", "target_id")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    TARGET_ID_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    state: str
    reason: str
    target_id: str
    def __init__(self, operation_id: _Optional[str] = ..., state: _Optional[str] = ..., reason: _Optional[str] = ..., target_id: _Optional[str] = ...) -> None: ...

class GatewayUserDataFileDTO(_message.Message):
    __slots__ = ("name", "text", "revision", "writable", "reason")
    NAME_FIELD_NUMBER: _ClassVar[int]
    TEXT_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    WRITABLE_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    name: str
    text: str
    revision: str
    writable: bool
    reason: str
    def __init__(self, name: _Optional[str] = ..., text: _Optional[str] = ..., revision: _Optional[str] = ..., writable: _Optional[bool] = ..., reason: _Optional[str] = ...) -> None: ...

class GatewayUserDataFilesDTO(_message.Message):
    __slots__ = ("gateway_id", "target_gateway_id", "kind", "files")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    TARGET_GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    FILES_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    target_gateway_id: str
    kind: str
    files: _containers.RepeatedCompositeFieldContainer[GatewayUserDataFileDTO]
    def __init__(self, gateway_id: _Optional[str] = ..., target_gateway_id: _Optional[str] = ..., kind: _Optional[str] = ..., files: _Optional[_Iterable[_Union[GatewayUserDataFileDTO, _Mapping]]] = ...) -> None: ...

class GatewayUserDataFileSaveRequest(_message.Message):
    __slots__ = ("kind", "name", "text", "revision", "operation_id")
    KIND_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    TEXT_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    kind: str
    name: str
    text: str
    revision: str
    operation_id: str
    def __init__(self, kind: _Optional[str] = ..., name: _Optional[str] = ..., text: _Optional[str] = ..., revision: _Optional[str] = ..., operation_id: _Optional[str] = ...) -> None: ...

class GatewayWorkspaceDTO(_message.Message):
    __slots__ = ("workspace_id", "name", "backend_url", "connection_kind", "status", "active", "managed", "removable", "system_default", "runtime_action", "services", "connection_error", "checked_at", "backend_generation", "affected_workspace_ids", "gateway_id", "parent_workspace", "remote_gateways", "backend_id", "starting")
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    BACKEND_URL_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_KIND_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_FIELD_NUMBER: _ClassVar[int]
    MANAGED_FIELD_NUMBER: _ClassVar[int]
    REMOVABLE_FIELD_NUMBER: _ClassVar[int]
    SYSTEM_DEFAULT_FIELD_NUMBER: _ClassVar[int]
    RUNTIME_ACTION_FIELD_NUMBER: _ClassVar[int]
    SERVICES_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_ERROR_FIELD_NUMBER: _ClassVar[int]
    CHECKED_AT_FIELD_NUMBER: _ClassVar[int]
    BACKEND_GENERATION_FIELD_NUMBER: _ClassVar[int]
    AFFECTED_WORKSPACE_IDS_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    PARENT_WORKSPACE_FIELD_NUMBER: _ClassVar[int]
    REMOTE_GATEWAYS_FIELD_NUMBER: _ClassVar[int]
    BACKEND_ID_FIELD_NUMBER: _ClassVar[int]
    STARTING_FIELD_NUMBER: _ClassVar[int]
    workspace_id: str
    name: str
    backend_url: str
    connection_kind: str
    status: str
    active: bool
    managed: bool
    removable: bool
    system_default: bool
    runtime_action: str
    services: _struct_pb2.Struct
    connection_error: str
    checked_at: str
    backend_generation: str
    affected_workspace_ids: _containers.RepeatedScalarFieldContainer[str]
    gateway_id: str
    parent_workspace: GatewaySearchWorkspaceOwnerDTO
    remote_gateways: _containers.RepeatedCompositeFieldContainer[GatewayRemoteConnectionSummaryDTO]
    backend_id: str
    starting: bool
    def __init__(self, workspace_id: _Optional[str] = ..., name: _Optional[str] = ..., backend_url: _Optional[str] = ..., connection_kind: _Optional[str] = ..., status: _Optional[str] = ..., active: _Optional[bool] = ..., managed: _Optional[bool] = ..., removable: _Optional[bool] = ..., system_default: _Optional[bool] = ..., runtime_action: _Optional[str] = ..., services: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., connection_error: _Optional[str] = ..., checked_at: _Optional[str] = ..., backend_generation: _Optional[str] = ..., affected_workspace_ids: _Optional[_Iterable[str]] = ..., gateway_id: _Optional[str] = ..., parent_workspace: _Optional[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]] = ..., remote_gateways: _Optional[_Iterable[_Union[GatewayRemoteConnectionSummaryDTO, _Mapping]]] = ..., backend_id: _Optional[str] = ..., starting: _Optional[bool] = ...) -> None: ...

class GatewayWorkspaceListDTO(_message.Message):
    __slots__ = ("items", "active_workspace", "directory_cursor")
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_WORKSPACE_FIELD_NUMBER: _ClassVar[int]
    DIRECTORY_CURSOR_FIELD_NUMBER: _ClassVar[int]
    items: _containers.RepeatedCompositeFieldContainer[GatewayWorkspaceDTO]
    active_workspace: GatewaySearchWorkspaceOwnerDTO
    directory_cursor: str
    def __init__(self, items: _Optional[_Iterable[_Union[GatewayWorkspaceDTO, _Mapping]]] = ..., active_workspace: _Optional[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]] = ..., directory_cursor: _Optional[str] = ...) -> None: ...

class PortForwardProcessDTO(_message.Message):
    __slots__ = ("name", "pid")
    NAME_FIELD_NUMBER: _ClassVar[int]
    PID_FIELD_NUMBER: _ClassVar[int]
    name: str
    pid: int
    def __init__(self, name: _Optional[str] = ..., pid: _Optional[int] = ...) -> None: ...

class PortForwardDTO(_message.Message):
    __slots__ = ("forward_id", "protocol", "label", "status", "error", "gateway_id", "listener", "destination", "enabled", "retrying", "service_process", "service_error")
    FORWARD_ID_FIELD_NUMBER: _ClassVar[int]
    PROTOCOL_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    LISTENER_FIELD_NUMBER: _ClassVar[int]
    DESTINATION_FIELD_NUMBER: _ClassVar[int]
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    RETRYING_FIELD_NUMBER: _ClassVar[int]
    SERVICE_PROCESS_FIELD_NUMBER: _ClassVar[int]
    SERVICE_ERROR_FIELD_NUMBER: _ClassVar[int]
    forward_id: str
    protocol: str
    label: str
    status: str
    error: str
    gateway_id: str
    listener: PortForwardEndpoint
    destination: PortForwardEndpoint
    enabled: bool
    retrying: bool
    service_process: PortForwardProcessDTO
    service_error: str
    def __init__(self, forward_id: _Optional[str] = ..., protocol: _Optional[str] = ..., label: _Optional[str] = ..., status: _Optional[str] = ..., error: _Optional[str] = ..., gateway_id: _Optional[str] = ..., listener: _Optional[_Union[PortForwardEndpoint, _Mapping]] = ..., destination: _Optional[_Union[PortForwardEndpoint, _Mapping]] = ..., enabled: _Optional[bool] = ..., retrying: _Optional[bool] = ..., service_process: _Optional[_Union[PortForwardProcessDTO, _Mapping]] = ..., service_error: _Optional[str] = ...) -> None: ...

class PortForwardListDTO(_message.Message):
    __slots__ = ("items", "gateway_id", "revision")
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    items: _containers.RepeatedCompositeFieldContainer[PortForwardDTO]
    gateway_id: str
    revision: int
    def __init__(self, items: _Optional[_Iterable[_Union[PortForwardDTO, _Mapping]]] = ..., gateway_id: _Optional[str] = ..., revision: _Optional[int] = ...) -> None: ...

class PortForwardHostDTO(_message.Message):
    __slots__ = ("host_id", "label", "description", "kind")
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    DESCRIPTION_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    host_id: str
    label: str
    description: str
    kind: str
    def __init__(self, host_id: _Optional[str] = ..., label: _Optional[str] = ..., description: _Optional[str] = ..., kind: _Optional[str] = ...) -> None: ...

class PortForwardHostsDTO(_message.Message):
    __slots__ = ("gateway_id", "items")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    items: _containers.RepeatedCompositeFieldContainer[PortForwardHostDTO]
    def __init__(self, gateway_id: _Optional[str] = ..., items: _Optional[_Iterable[_Union[PortForwardHostDTO, _Mapping]]] = ...) -> None: ...

class ReorderGatewayWorkspacesRequest(_message.Message):
    __slots__ = ("workspaces",)
    WORKSPACES_FIELD_NUMBER: _ClassVar[int]
    workspaces: _containers.RepeatedCompositeFieldContainer[GatewaySearchWorkspaceOwnerDTO]
    def __init__(self, workspaces: _Optional[_Iterable[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]]] = ...) -> None: ...

class SshConnectionOptionDTO(_message.Message):
    __slots__ = ("connection_id", "source", "label", "host", "port", "username", "ssh_config_host", "initial_path")
    CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    HOST_FIELD_NUMBER: _ClassVar[int]
    PORT_FIELD_NUMBER: _ClassVar[int]
    USERNAME_FIELD_NUMBER: _ClassVar[int]
    SSH_CONFIG_HOST_FIELD_NUMBER: _ClassVar[int]
    INITIAL_PATH_FIELD_NUMBER: _ClassVar[int]
    connection_id: str
    source: str
    label: str
    host: str
    port: int
    username: str
    ssh_config_host: str
    initial_path: str
    def __init__(self, connection_id: _Optional[str] = ..., source: _Optional[str] = ..., label: _Optional[str] = ..., host: _Optional[str] = ..., port: _Optional[int] = ..., username: _Optional[str] = ..., ssh_config_host: _Optional[str] = ..., initial_path: _Optional[str] = ...) -> None: ...

class SshConnectionOptionListDTO(_message.Message):
    __slots__ = ("items", "config_path")
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    CONFIG_PATH_FIELD_NUMBER: _ClassVar[int]
    items: _containers.RepeatedCompositeFieldContainer[SshConnectionOptionDTO]
    config_path: str
    def __init__(self, items: _Optional[_Iterable[_Union[SshConnectionOptionDTO, _Mapping]]] = ..., config_path: _Optional[str] = ...) -> None: ...

class UpdateRemoteGatewayRequest(_message.Message):
    __slots__ = ("expected_revision", "name", "connection", "enabled")
    EXPECTED_REVISION_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_FIELD_NUMBER: _ClassVar[int]
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    expected_revision: str
    name: str
    connection: AddRemoteGatewayRequest
    enabled: bool
    def __init__(self, expected_revision: _Optional[str] = ..., name: _Optional[str] = ..., connection: _Optional[_Union[AddRemoteGatewayRequest, _Mapping]] = ..., enabled: _Optional[bool] = ...) -> None: ...

class UpdateReverseGatewayAccessRequest(_message.Message):
    __slots__ = ("expected_revision", "allowed")
    EXPECTED_REVISION_FIELD_NUMBER: _ClassVar[int]
    ALLOWED_FIELD_NUMBER: _ClassVar[int]
    expected_revision: str
    allowed: bool
    def __init__(self, expected_revision: _Optional[str] = ..., allowed: _Optional[bool] = ...) -> None: ...

class RemoteGatewayTestRequest(_message.Message):
    __slots__ = ("connection", "gateway_connection_id")
    CONNECTION_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    connection: AddRemoteGatewayRequest
    gateway_connection_id: str
    def __init__(self, connection: _Optional[_Union[AddRemoteGatewayRequest, _Mapping]] = ..., gateway_connection_id: _Optional[str] = ...) -> None: ...

class RemoteGatewayTestStageDTO(_message.Message):
    __slots__ = ("stage", "status", "elapsed_ms", "detail")
    STAGE_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    ELAPSED_MS_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    stage: str
    status: str
    elapsed_ms: int
    detail: str
    def __init__(self, stage: _Optional[str] = ..., status: _Optional[str] = ..., elapsed_ms: _Optional[int] = ..., detail: _Optional[str] = ...) -> None: ...

class RemoteGatewayTestResultDTO(_message.Message):
    __slots__ = ("stages", "elapsed_ms")
    STAGES_FIELD_NUMBER: _ClassVar[int]
    ELAPSED_MS_FIELD_NUMBER: _ClassVar[int]
    stages: _containers.RepeatedCompositeFieldContainer[RemoteGatewayTestStageDTO]
    elapsed_ms: int
    def __init__(self, stages: _Optional[_Iterable[_Union[RemoteGatewayTestStageDTO, _Mapping]]] = ..., elapsed_ms: _Optional[int] = ...) -> None: ...

class UpdateGatewayWorkspaceRequest(_message.Message):
    __slots__ = ("name", "parent_workspace")
    NAME_FIELD_NUMBER: _ClassVar[int]
    PARENT_WORKSPACE_FIELD_NUMBER: _ClassVar[int]
    name: str
    parent_workspace: GatewaySearchWorkspaceOwnerDTO
    def __init__(self, name: _Optional[str] = ..., parent_workspace: _Optional[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]] = ...) -> None: ...

class WebUIGatewayConsoleSettingsDTO(_message.Message):
    __slots__ = ("view",)
    VIEW_FIELD_NUMBER: _ClassVar[int]
    view: str
    def __init__(self, view: _Optional[str] = ...) -> None: ...

class WebUILayoutSettingsDTO(_message.Message):
    __slots__ = ("workbench_view", "agent_sessions_panel_open", "chat_visible", "auxiliary_visible", "panel_visible", "auxiliary_tab", "auxiliary_tab_order", "main_area_ratios", "bottom_panel_by_workspace", "workspace_preview_visible", "workspace_preview_maximized", "workspace_preview_file_paths", "workspace_preview_active_file_path", "customizations_collapsed", "customizations_height", "panel_height", "content_view")
    WORKBENCH_VIEW_FIELD_NUMBER: _ClassVar[int]
    AGENT_SESSIONS_PANEL_OPEN_FIELD_NUMBER: _ClassVar[int]
    CHAT_VISIBLE_FIELD_NUMBER: _ClassVar[int]
    AUXILIARY_VISIBLE_FIELD_NUMBER: _ClassVar[int]
    PANEL_VISIBLE_FIELD_NUMBER: _ClassVar[int]
    AUXILIARY_TAB_FIELD_NUMBER: _ClassVar[int]
    AUXILIARY_TAB_ORDER_FIELD_NUMBER: _ClassVar[int]
    MAIN_AREA_RATIOS_FIELD_NUMBER: _ClassVar[int]
    BOTTOM_PANEL_BY_WORKSPACE_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_PREVIEW_VISIBLE_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_PREVIEW_MAXIMIZED_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_PREVIEW_FILE_PATHS_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_PREVIEW_ACTIVE_FILE_PATH_FIELD_NUMBER: _ClassVar[int]
    CUSTOMIZATIONS_COLLAPSED_FIELD_NUMBER: _ClassVar[int]
    CUSTOMIZATIONS_HEIGHT_FIELD_NUMBER: _ClassVar[int]
    PANEL_HEIGHT_FIELD_NUMBER: _ClassVar[int]
    CONTENT_VIEW_FIELD_NUMBER: _ClassVar[int]
    workbench_view: str
    agent_sessions_panel_open: bool
    chat_visible: bool
    auxiliary_visible: bool
    panel_visible: bool
    auxiliary_tab: str
    auxiliary_tab_order: _containers.RepeatedScalarFieldContainer[str]
    main_area_ratios: WebUIMainAreaRatiosDTO
    bottom_panel_by_workspace: _struct_pb2.Struct
    workspace_preview_visible: bool
    workspace_preview_maximized: bool
    workspace_preview_file_paths: _containers.RepeatedScalarFieldContainer[str]
    workspace_preview_active_file_path: str
    customizations_collapsed: bool
    customizations_height: int
    panel_height: int
    content_view: str
    def __init__(self, workbench_view: _Optional[str] = ..., agent_sessions_panel_open: _Optional[bool] = ..., chat_visible: _Optional[bool] = ..., auxiliary_visible: _Optional[bool] = ..., panel_visible: _Optional[bool] = ..., auxiliary_tab: _Optional[str] = ..., auxiliary_tab_order: _Optional[_Iterable[str]] = ..., main_area_ratios: _Optional[_Union[WebUIMainAreaRatiosDTO, _Mapping]] = ..., bottom_panel_by_workspace: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., workspace_preview_visible: _Optional[bool] = ..., workspace_preview_maximized: _Optional[bool] = ..., workspace_preview_file_paths: _Optional[_Iterable[str]] = ..., workspace_preview_active_file_path: _Optional[str] = ..., customizations_collapsed: _Optional[bool] = ..., customizations_height: _Optional[int] = ..., panel_height: _Optional[int] = ..., content_view: _Optional[str] = ...) -> None: ...

class WebUIMainAreaRatiosDTO(_message.Message):
    __slots__ = ("agent_sessions", "chat", "workspace_preview", "auxiliary")
    AGENT_SESSIONS_FIELD_NUMBER: _ClassVar[int]
    CHAT_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_PREVIEW_FIELD_NUMBER: _ClassVar[int]
    AUXILIARY_FIELD_NUMBER: _ClassVar[int]
    agent_sessions: float
    chat: float
    workspace_preview: float
    auxiliary: float
    def __init__(self, agent_sessions: _Optional[float] = ..., chat: _Optional[float] = ..., workspace_preview: _Optional[float] = ..., auxiliary: _Optional[float] = ...) -> None: ...

class WebUISessionSidebarSettingsDTO(_message.Message):
    __slots__ = ("filter_mode", "sort_mode", "grouping_mode", "workspace_group_capped", "collapsed_workspace_ids", "collapsed_session_ids", "expanded_root_tree_ids", "collapsed_section_ids")
    FILTER_MODE_FIELD_NUMBER: _ClassVar[int]
    SORT_MODE_FIELD_NUMBER: _ClassVar[int]
    GROUPING_MODE_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_GROUP_CAPPED_FIELD_NUMBER: _ClassVar[int]
    COLLAPSED_WORKSPACE_IDS_FIELD_NUMBER: _ClassVar[int]
    COLLAPSED_SESSION_IDS_FIELD_NUMBER: _ClassVar[int]
    EXPANDED_ROOT_TREE_IDS_FIELD_NUMBER: _ClassVar[int]
    COLLAPSED_SECTION_IDS_FIELD_NUMBER: _ClassVar[int]
    filter_mode: str
    sort_mode: str
    grouping_mode: str
    workspace_group_capped: bool
    collapsed_workspace_ids: _containers.RepeatedScalarFieldContainer[str]
    collapsed_session_ids: _containers.RepeatedScalarFieldContainer[str]
    expanded_root_tree_ids: _containers.RepeatedScalarFieldContainer[str]
    collapsed_section_ids: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, filter_mode: _Optional[str] = ..., sort_mode: _Optional[str] = ..., grouping_mode: _Optional[str] = ..., workspace_group_capped: _Optional[bool] = ..., collapsed_workspace_ids: _Optional[_Iterable[str]] = ..., collapsed_session_ids: _Optional[_Iterable[str]] = ..., expanded_root_tree_ids: _Optional[_Iterable[str]] = ..., collapsed_section_ids: _Optional[_Iterable[str]] = ...) -> None: ...

class WebUISettingsDTO(_message.Message):
    __slots__ = ("layout", "session_sidebar", "workspace_file_tree", "gateway_console")
    LAYOUT_FIELD_NUMBER: _ClassVar[int]
    SESSION_SIDEBAR_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_FILE_TREE_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONSOLE_FIELD_NUMBER: _ClassVar[int]
    layout: WebUILayoutSettingsDTO
    session_sidebar: WebUISessionSidebarSettingsDTO
    workspace_file_tree: WebUIWorkspaceFileTreeSettingsDTO
    gateway_console: WebUIGatewayConsoleSettingsDTO
    def __init__(self, layout: _Optional[_Union[WebUILayoutSettingsDTO, _Mapping]] = ..., session_sidebar: _Optional[_Union[WebUISessionSidebarSettingsDTO, _Mapping]] = ..., workspace_file_tree: _Optional[_Union[WebUIWorkspaceFileTreeSettingsDTO, _Mapping]] = ..., gateway_console: _Optional[_Union[WebUIGatewayConsoleSettingsDTO, _Mapping]] = ...) -> None: ...

class WebUISettingsUpdateDTO(_message.Message):
    __slots__ = ("layout", "session_sidebar", "workspace_file_tree", "gateway_console")
    LAYOUT_FIELD_NUMBER: _ClassVar[int]
    SESSION_SIDEBAR_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_FILE_TREE_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONSOLE_FIELD_NUMBER: _ClassVar[int]
    layout: WebUILayoutSettingsDTO
    session_sidebar: WebUISessionSidebarSettingsDTO
    workspace_file_tree: WebUIWorkspaceFileTreeSettingsDTO
    gateway_console: WebUIGatewayConsoleSettingsDTO
    def __init__(self, layout: _Optional[_Union[WebUILayoutSettingsDTO, _Mapping]] = ..., session_sidebar: _Optional[_Union[WebUISessionSidebarSettingsDTO, _Mapping]] = ..., workspace_file_tree: _Optional[_Union[WebUIWorkspaceFileTreeSettingsDTO, _Mapping]] = ..., gateway_console: _Optional[_Union[WebUIGatewayConsoleSettingsDTO, _Mapping]] = ...) -> None: ...

class WebUIWorkspaceBottomPanelSettingsDTO(_message.Message):
    __slots__ = ("visible", "height", "tab", "terminal_id")
    VISIBLE_FIELD_NUMBER: _ClassVar[int]
    HEIGHT_FIELD_NUMBER: _ClassVar[int]
    TAB_FIELD_NUMBER: _ClassVar[int]
    TERMINAL_ID_FIELD_NUMBER: _ClassVar[int]
    visible: bool
    height: int
    tab: str
    terminal_id: str
    def __init__(self, visible: _Optional[bool] = ..., height: _Optional[int] = ..., tab: _Optional[str] = ..., terminal_id: _Optional[str] = ...) -> None: ...

class WebUIWorkspaceFileTreeSettingsDTO(_message.Message):
    __slots__ = ("expanded_paths_by_workspace",)
    EXPANDED_PATHS_BY_WORKSPACE_FIELD_NUMBER: _ClassVar[int]
    expanded_paths_by_workspace: _struct_pb2.Struct
    def __init__(self, expanded_paths_by_workspace: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ...) -> None: ...

class WorkspaceFolderCreateRequest(_message.Message):
    __slots__ = ("name", "parent_node_id", "position")
    NAME_FIELD_NUMBER: _ClassVar[int]
    PARENT_NODE_ID_FIELD_NUMBER: _ClassVar[int]
    POSITION_FIELD_NUMBER: _ClassVar[int]
    name: str
    parent_node_id: str
    position: int
    def __init__(self, name: _Optional[str] = ..., parent_node_id: _Optional[str] = ..., position: _Optional[int] = ...) -> None: ...

class WorkspaceNavigationBreadcrumbDTO(_message.Message):
    __slots__ = ("revision", "items")
    REVISION_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    revision: str
    items: _containers.RepeatedCompositeFieldContainer[WorkspaceNavigationNodeDTO]
    def __init__(self, revision: _Optional[str] = ..., items: _Optional[_Iterable[_Union[WorkspaceNavigationNodeDTO, _Mapping]]] = ...) -> None: ...

class WorkspaceNavigationNodeDTO(_message.Message):
    __slots__ = ("node_id", "kind", "name", "parent_node_id", "position", "workspace")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    PARENT_NODE_ID_FIELD_NUMBER: _ClassVar[int]
    POSITION_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    kind: str
    name: str
    parent_node_id: str
    position: int
    workspace: GatewaySearchWorkspaceOwnerDTO
    def __init__(self, node_id: _Optional[str] = ..., kind: _Optional[str] = ..., name: _Optional[str] = ..., parent_node_id: _Optional[str] = ..., position: _Optional[int] = ..., workspace: _Optional[_Union[GatewaySearchWorkspaceOwnerDTO, _Mapping]] = ...) -> None: ...

class WorkspaceNavigationNodeUpdateRequest(_message.Message):
    __slots__ = ("name", "parent_node_id", "position")
    NAME_FIELD_NUMBER: _ClassVar[int]
    PARENT_NODE_ID_FIELD_NUMBER: _ClassVar[int]
    POSITION_FIELD_NUMBER: _ClassVar[int]
    name: str
    parent_node_id: str
    position: int
    def __init__(self, name: _Optional[str] = ..., parent_node_id: _Optional[str] = ..., position: _Optional[int] = ...) -> None: ...

class WorkspaceNavigationPlacementRequest(_message.Message):
    __slots__ = ("node_id", "parent_node_id", "mode", "target_node_id")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    PARENT_NODE_ID_FIELD_NUMBER: _ClassVar[int]
    MODE_FIELD_NUMBER: _ClassVar[int]
    TARGET_NODE_ID_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    parent_node_id: str
    mode: str
    target_node_id: str
    def __init__(self, node_id: _Optional[str] = ..., parent_node_id: _Optional[str] = ..., mode: _Optional[str] = ..., target_node_id: _Optional[str] = ...) -> None: ...

class WorkspaceNavigationReorderRequest(_message.Message):
    __slots__ = ("parent_node_id", "node_ids")
    PARENT_NODE_ID_FIELD_NUMBER: _ClassVar[int]
    NODE_IDS_FIELD_NUMBER: _ClassVar[int]
    parent_node_id: str
    node_ids: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, parent_node_id: _Optional[str] = ..., node_ids: _Optional[_Iterable[str]] = ...) -> None: ...

class WorkspaceNavigationTreeDTO(_message.Message):
    __slots__ = ("revision", "nodes")
    REVISION_FIELD_NUMBER: _ClassVar[int]
    NODES_FIELD_NUMBER: _ClassVar[int]
    revision: str
    nodes: _containers.RepeatedCompositeFieldContainer[WorkspaceNavigationNodeDTO]
    def __init__(self, revision: _Optional[str] = ..., nodes: _Optional[_Iterable[_Union[WorkspaceNavigationNodeDTO, _Mapping]]] = ...) -> None: ...

class GatewayResourceSampleDTO(_message.Message):
    __slots__ = ("instance_id", "source", "generation", "at_ms", "precision", "samples", "observed_ms", "cpu_percent", "memory_bytes", "peak_bytes", "process_count")
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    GENERATION_FIELD_NUMBER: _ClassVar[int]
    AT_MS_FIELD_NUMBER: _ClassVar[int]
    PRECISION_FIELD_NUMBER: _ClassVar[int]
    SAMPLES_FIELD_NUMBER: _ClassVar[int]
    OBSERVED_MS_FIELD_NUMBER: _ClassVar[int]
    CPU_PERCENT_FIELD_NUMBER: _ClassVar[int]
    MEMORY_BYTES_FIELD_NUMBER: _ClassVar[int]
    PEAK_BYTES_FIELD_NUMBER: _ClassVar[int]
    PROCESS_COUNT_FIELD_NUMBER: _ClassVar[int]
    instance_id: str
    source: str
    generation: str
    at_ms: int
    precision: str
    samples: int
    observed_ms: float
    cpu_percent: float
    memory_bytes: int
    peak_bytes: int
    process_count: int
    def __init__(self, instance_id: _Optional[str] = ..., source: _Optional[str] = ..., generation: _Optional[str] = ..., at_ms: _Optional[int] = ..., precision: _Optional[str] = ..., samples: _Optional[int] = ..., observed_ms: _Optional[float] = ..., cpu_percent: _Optional[float] = ..., memory_bytes: _Optional[int] = ..., peak_bytes: _Optional[int] = ..., process_count: _Optional[int] = ...) -> None: ...

class GatewayHttpTotalsDTO(_message.Message):
    __slots__ = ("scope", "requests", "failures", "duration_ms", "p50_ms", "p95_ms")
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    REQUESTS_FIELD_NUMBER: _ClassVar[int]
    FAILURES_FIELD_NUMBER: _ClassVar[int]
    DURATION_MS_FIELD_NUMBER: _ClassVar[int]
    P50_MS_FIELD_NUMBER: _ClassVar[int]
    P95_MS_FIELD_NUMBER: _ClassVar[int]
    scope: str
    requests: int
    failures: int
    duration_ms: float
    p50_ms: int
    p95_ms: int
    def __init__(self, scope: _Optional[str] = ..., requests: _Optional[int] = ..., failures: _Optional[int] = ..., duration_ms: _Optional[float] = ..., p50_ms: _Optional[int] = ..., p95_ms: _Optional[int] = ...) -> None: ...

class GatewayHttpHourDTO(_message.Message):
    __slots__ = ("instance_id", "at_ms", "scope", "requests", "failures", "duration_ms", "p50_ms", "p95_ms")
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    AT_MS_FIELD_NUMBER: _ClassVar[int]
    SCOPE_FIELD_NUMBER: _ClassVar[int]
    REQUESTS_FIELD_NUMBER: _ClassVar[int]
    FAILURES_FIELD_NUMBER: _ClassVar[int]
    DURATION_MS_FIELD_NUMBER: _ClassVar[int]
    P50_MS_FIELD_NUMBER: _ClassVar[int]
    P95_MS_FIELD_NUMBER: _ClassVar[int]
    instance_id: str
    at_ms: int
    scope: str
    requests: int
    failures: int
    duration_ms: float
    p50_ms: int
    p95_ms: int
    def __init__(self, instance_id: _Optional[str] = ..., at_ms: _Optional[int] = ..., scope: _Optional[str] = ..., requests: _Optional[int] = ..., failures: _Optional[int] = ..., duration_ms: _Optional[float] = ..., p50_ms: _Optional[int] = ..., p95_ms: _Optional[int] = ...) -> None: ...

class GatewayRuntimeIncidentDTO(_message.Message):
    __slots__ = ("at_ms", "instance_id", "service", "kind", "reason", "exit_code", "signal", "recovered_ms", "log_name", "log_expired")
    AT_MS_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    EXIT_CODE_FIELD_NUMBER: _ClassVar[int]
    SIGNAL_FIELD_NUMBER: _ClassVar[int]
    RECOVERED_MS_FIELD_NUMBER: _ClassVar[int]
    LOG_NAME_FIELD_NUMBER: _ClassVar[int]
    LOG_EXPIRED_FIELD_NUMBER: _ClassVar[int]
    at_ms: int
    instance_id: str
    service: str
    kind: str
    reason: str
    exit_code: int
    signal: str
    recovered_ms: int
    log_name: str
    log_expired: bool
    def __init__(self, at_ms: _Optional[int] = ..., instance_id: _Optional[str] = ..., service: _Optional[str] = ..., kind: _Optional[str] = ..., reason: _Optional[str] = ..., exit_code: _Optional[int] = ..., signal: _Optional[str] = ..., recovered_ms: _Optional[int] = ..., log_name: _Optional[str] = ..., log_expired: _Optional[bool] = ...) -> None: ...

class GatewayDiagnosticHistoryDTO(_message.Message):
    __slots__ = ("gateway_id", "start_ms", "end_ms", "resources", "http", "events", "http_totals", "enabled", "has_more", "coverage_start_ms", "last_sample_ms", "error")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    START_MS_FIELD_NUMBER: _ClassVar[int]
    END_MS_FIELD_NUMBER: _ClassVar[int]
    RESOURCES_FIELD_NUMBER: _ClassVar[int]
    HTTP_FIELD_NUMBER: _ClassVar[int]
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    HTTP_TOTALS_FIELD_NUMBER: _ClassVar[int]
    ENABLED_FIELD_NUMBER: _ClassVar[int]
    HAS_MORE_FIELD_NUMBER: _ClassVar[int]
    COVERAGE_START_MS_FIELD_NUMBER: _ClassVar[int]
    LAST_SAMPLE_MS_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    start_ms: int
    end_ms: int
    resources: _containers.RepeatedCompositeFieldContainer[GatewayResourceSampleDTO]
    http: _containers.RepeatedCompositeFieldContainer[GatewayHttpHourDTO]
    events: _containers.RepeatedCompositeFieldContainer[GatewayRuntimeIncidentDTO]
    http_totals: _containers.RepeatedCompositeFieldContainer[GatewayHttpTotalsDTO]
    enabled: bool
    has_more: bool
    coverage_start_ms: int
    last_sample_ms: int
    error: str
    def __init__(self, gateway_id: _Optional[str] = ..., start_ms: _Optional[int] = ..., end_ms: _Optional[int] = ..., resources: _Optional[_Iterable[_Union[GatewayResourceSampleDTO, _Mapping]]] = ..., http: _Optional[_Iterable[_Union[GatewayHttpHourDTO, _Mapping]]] = ..., events: _Optional[_Iterable[_Union[GatewayRuntimeIncidentDTO, _Mapping]]] = ..., http_totals: _Optional[_Iterable[_Union[GatewayHttpTotalsDTO, _Mapping]]] = ..., enabled: _Optional[bool] = ..., has_more: _Optional[bool] = ..., coverage_start_ms: _Optional[int] = ..., last_sample_ms: _Optional[int] = ..., error: _Optional[str] = ...) -> None: ...

class ClientWindowDTO(_message.Message):
    __slots__ = ("platform", "host", "profile", "capabilities", "browser")
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    HOST_FIELD_NUMBER: _ClassVar[int]
    PROFILE_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    BROWSER_FIELD_NUMBER: _ClassVar[int]
    platform: str
    host: str
    profile: str
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    browser: str
    def __init__(self, platform: _Optional[str] = ..., host: _Optional[str] = ..., profile: _Optional[str] = ..., capabilities: _Optional[_Iterable[str]] = ..., browser: _Optional[str] = ...) -> None: ...

class ClientActionReadyDTO(_message.Message):
    __slots__ = ("channel",)
    CHANNEL_FIELD_NUMBER: _ClassVar[int]
    channel: str
    def __init__(self, channel: _Optional[str] = ...) -> None: ...

class ClientActionRequestDTO(_message.Message):
    __slots__ = ("action_id", "operation_id", "kind", "payload")
    ACTION_ID_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    action_id: str
    operation_id: str
    kind: str
    payload: _struct_pb2.Struct
    def __init__(self, action_id: _Optional[str] = ..., operation_id: _Optional[str] = ..., kind: _Optional[str] = ..., payload: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ...) -> None: ...

class ClientActionReplyDTO(_message.Message):
    __slots__ = ("channel", "action_id", "phase", "result")
    CHANNEL_FIELD_NUMBER: _ClassVar[int]
    ACTION_ID_FIELD_NUMBER: _ClassVar[int]
    PHASE_FIELD_NUMBER: _ClassVar[int]
    RESULT_FIELD_NUMBER: _ClassVar[int]
    channel: str
    action_id: str
    phase: str
    result: _struct_pb2.Struct
    def __init__(self, channel: _Optional[str] = ..., action_id: _Optional[str] = ..., phase: _Optional[str] = ..., result: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ...) -> None: ...

class ClientActionDispatchDTO(_message.Message):
    __slots__ = ("gateway_id", "workspace_id", "operation_id", "kind", "client_ref", "payload")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    CLIENT_REF_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_id: str
    operation_id: str
    kind: str
    client_ref: str
    payload: _struct_pb2.Struct
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., operation_id: _Optional[str] = ..., kind: _Optional[str] = ..., client_ref: _Optional[str] = ..., payload: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ...) -> None: ...
