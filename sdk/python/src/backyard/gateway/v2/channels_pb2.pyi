from google.protobuf import struct_pb2 as _struct_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ChannelGatewayTarget(_message.Message):
    __slots__ = ("gateway_id", "gateway_connection_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GATEWAY_CONNECTION_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    gateway_connection_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., gateway_connection_id: _Optional[str] = ...) -> None: ...

class ChannelFailureDTO(_message.Message):
    __slots__ = ("code", "message", "retryable")
    CODE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    RETRYABLE_FIELD_NUMBER: _ClassVar[int]
    code: str
    message: str
    retryable: bool
    def __init__(self, code: _Optional[str] = ..., message: _Optional[str] = ..., retryable: _Optional[bool] = ...) -> None: ...

class ChannelProviderIdentity(_message.Message):
    __slots__ = ("package_id", "package_version", "plugin_id", "provider_id")
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_ID_FIELD_NUMBER: _ClassVar[int]
    package_id: str
    package_version: str
    plugin_id: str
    provider_id: str
    def __init__(self, package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., plugin_id: _Optional[str] = ..., provider_id: _Optional[str] = ...) -> None: ...

class ChannelCredentialField(_message.Message):
    __slots__ = ("key", "label", "required", "secret")
    KEY_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    REQUIRED_FIELD_NUMBER: _ClassVar[int]
    SECRET_FIELD_NUMBER: _ClassVar[int]
    key: str
    label: str
    required: bool
    secret: bool
    def __init__(self, key: _Optional[str] = ..., label: _Optional[str] = ..., required: _Optional[bool] = ..., secret: _Optional[bool] = ...) -> None: ...

class ChannelProviderDTO(_message.Message):
    __slots__ = ("identity", "name", "service_id", "contract_version", "registration_methods", "capabilities", "runtime_state", "instance_id", "registration_id", "failure", "credential_fields")
    IDENTITY_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    SERVICE_ID_FIELD_NUMBER: _ClassVar[int]
    CONTRACT_VERSION_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_METHODS_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    RUNTIME_STATE_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_ID_FIELD_NUMBER: _ClassVar[int]
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    CREDENTIAL_FIELDS_FIELD_NUMBER: _ClassVar[int]
    identity: ChannelProviderIdentity
    name: str
    service_id: str
    contract_version: int
    registration_methods: _containers.RepeatedScalarFieldContainer[str]
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    runtime_state: str
    instance_id: str
    registration_id: str
    failure: ChannelFailureDTO
    credential_fields: _containers.RepeatedCompositeFieldContainer[ChannelCredentialField]
    def __init__(self, identity: _Optional[_Union[ChannelProviderIdentity, _Mapping]] = ..., name: _Optional[str] = ..., service_id: _Optional[str] = ..., contract_version: _Optional[int] = ..., registration_methods: _Optional[_Iterable[str]] = ..., capabilities: _Optional[_Iterable[str]] = ..., runtime_state: _Optional[str] = ..., instance_id: _Optional[str] = ..., registration_id: _Optional[str] = ..., failure: _Optional[_Union[ChannelFailureDTO, _Mapping]] = ..., credential_fields: _Optional[_Iterable[_Union[ChannelCredentialField, _Mapping]]] = ...) -> None: ...

class ChannelAccountDTO(_message.Message):
    __slots__ = ("account_id", "provider", "platform_identity", "tenant_id", "display_name", "registration_method", "connect_enabled", "connection_state", "revision", "credentials_configured", "failure")
    ACCOUNT_ID_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_IDENTITY_FIELD_NUMBER: _ClassVar[int]
    TENANT_ID_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_NAME_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_METHOD_FIELD_NUMBER: _ClassVar[int]
    CONNECT_ENABLED_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_STATE_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    CREDENTIALS_CONFIGURED_FIELD_NUMBER: _ClassVar[int]
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    account_id: str
    provider: ChannelProviderIdentity
    platform_identity: str
    tenant_id: str
    display_name: str
    registration_method: str
    connect_enabled: bool
    connection_state: str
    revision: str
    credentials_configured: bool
    failure: ChannelFailureDTO
    def __init__(self, account_id: _Optional[str] = ..., provider: _Optional[_Union[ChannelProviderIdentity, _Mapping]] = ..., platform_identity: _Optional[str] = ..., tenant_id: _Optional[str] = ..., display_name: _Optional[str] = ..., registration_method: _Optional[str] = ..., connect_enabled: _Optional[bool] = ..., connection_state: _Optional[str] = ..., revision: _Optional[str] = ..., credentials_configured: _Optional[bool] = ..., failure: _Optional[_Union[ChannelFailureDTO, _Mapping]] = ...) -> None: ...

class ChannelChatIdentity(_message.Message):
    __slots__ = ("provider", "account_id", "tenant_id", "conversation_kind", "conversation_id", "topic_id")
    PROVIDER_FIELD_NUMBER: _ClassVar[int]
    ACCOUNT_ID_FIELD_NUMBER: _ClassVar[int]
    TENANT_ID_FIELD_NUMBER: _ClassVar[int]
    CONVERSATION_KIND_FIELD_NUMBER: _ClassVar[int]
    CONVERSATION_ID_FIELD_NUMBER: _ClassVar[int]
    TOPIC_ID_FIELD_NUMBER: _ClassVar[int]
    provider: ChannelProviderIdentity
    account_id: str
    tenant_id: str
    conversation_kind: str
    conversation_id: str
    topic_id: str
    def __init__(self, provider: _Optional[_Union[ChannelProviderIdentity, _Mapping]] = ..., account_id: _Optional[str] = ..., tenant_id: _Optional[str] = ..., conversation_kind: _Optional[str] = ..., conversation_id: _Optional[str] = ..., topic_id: _Optional[str] = ...) -> None: ...

class ChannelChatDTO(_message.Message):
    __slots__ = ("identity", "display_name", "last_sender_name", "preview", "observed_at", "trigger_kind")
    IDENTITY_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_NAME_FIELD_NUMBER: _ClassVar[int]
    LAST_SENDER_NAME_FIELD_NUMBER: _ClassVar[int]
    PREVIEW_FIELD_NUMBER: _ClassVar[int]
    OBSERVED_AT_FIELD_NUMBER: _ClassVar[int]
    TRIGGER_KIND_FIELD_NUMBER: _ClassVar[int]
    identity: ChannelChatIdentity
    display_name: str
    last_sender_name: str
    preview: str
    observed_at: str
    trigger_kind: str
    def __init__(self, identity: _Optional[_Union[ChannelChatIdentity, _Mapping]] = ..., display_name: _Optional[str] = ..., last_sender_name: _Optional[str] = ..., preview: _Optional[str] = ..., observed_at: _Optional[str] = ..., trigger_kind: _Optional[str] = ...) -> None: ...

class ChannelBindingTarget(_message.Message):
    __slots__ = ("gateway_id", "workspace_id", "session_id", "thread_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    THREAD_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_id: str
    session_id: str
    thread_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., session_id: _Optional[str] = ..., thread_id: _Optional[str] = ...) -> None: ...

class ChannelBindingDTO(_message.Message):
    __slots__ = ("chat", "target", "revision", "created_at", "updated_at")
    CHAT_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    UPDATED_AT_FIELD_NUMBER: _ClassVar[int]
    chat: ChannelChatIdentity
    target: ChannelBindingTarget
    revision: int
    created_at: str
    updated_at: str
    def __init__(self, chat: _Optional[_Union[ChannelChatIdentity, _Mapping]] = ..., target: _Optional[_Union[ChannelBindingTarget, _Mapping]] = ..., revision: _Optional[int] = ..., created_at: _Optional[str] = ..., updated_at: _Optional[str] = ...) -> None: ...

class ChannelRegistrationCandidateDTO(_message.Message):
    __slots__ = ("platform_identity", "tenant_id", "display_name")
    PLATFORM_IDENTITY_FIELD_NUMBER: _ClassVar[int]
    TENANT_ID_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_NAME_FIELD_NUMBER: _ClassVar[int]
    platform_identity: str
    tenant_id: str
    display_name: str
    def __init__(self, platform_identity: _Optional[str] = ..., tenant_id: _Optional[str] = ..., display_name: _Optional[str] = ...) -> None: ...

class ChannelRegistrationFlowDTO(_message.Message):
    __slots__ = ("flow_id", "provider", "registration_method", "status", "next_action", "authorization_uri", "qr_code_data", "next_poll_at", "expires_at", "candidate", "failure")
    FLOW_ID_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_METHOD_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    NEXT_ACTION_FIELD_NUMBER: _ClassVar[int]
    AUTHORIZATION_URI_FIELD_NUMBER: _ClassVar[int]
    QR_CODE_DATA_FIELD_NUMBER: _ClassVar[int]
    NEXT_POLL_AT_FIELD_NUMBER: _ClassVar[int]
    EXPIRES_AT_FIELD_NUMBER: _ClassVar[int]
    CANDIDATE_FIELD_NUMBER: _ClassVar[int]
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    flow_id: str
    provider: ChannelProviderIdentity
    registration_method: str
    status: str
    next_action: str
    authorization_uri: str
    qr_code_data: str
    next_poll_at: str
    expires_at: str
    candidate: ChannelRegistrationCandidateDTO
    failure: ChannelFailureDTO
    def __init__(self, flow_id: _Optional[str] = ..., provider: _Optional[_Union[ChannelProviderIdentity, _Mapping]] = ..., registration_method: _Optional[str] = ..., status: _Optional[str] = ..., next_action: _Optional[str] = ..., authorization_uri: _Optional[str] = ..., qr_code_data: _Optional[str] = ..., next_poll_at: _Optional[str] = ..., expires_at: _Optional[str] = ..., candidate: _Optional[_Union[ChannelRegistrationCandidateDTO, _Mapping]] = ..., failure: _Optional[_Union[ChannelFailureDTO, _Mapping]] = ...) -> None: ...

class ChannelDeliveryDTO(_message.Message):
    __slots__ = ("source_message_id", "chat", "operation_id", "turn_id", "status", "sent_segments", "total_segments", "updated_at", "failure", "platform_message_ids", "target", "binding_revision", "direction")
    SOURCE_MESSAGE_ID_FIELD_NUMBER: _ClassVar[int]
    CHAT_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    TURN_ID_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    SENT_SEGMENTS_FIELD_NUMBER: _ClassVar[int]
    TOTAL_SEGMENTS_FIELD_NUMBER: _ClassVar[int]
    UPDATED_AT_FIELD_NUMBER: _ClassVar[int]
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_MESSAGE_IDS_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    BINDING_REVISION_FIELD_NUMBER: _ClassVar[int]
    DIRECTION_FIELD_NUMBER: _ClassVar[int]
    source_message_id: str
    chat: ChannelChatIdentity
    operation_id: str
    turn_id: str
    status: str
    sent_segments: int
    total_segments: int
    updated_at: str
    failure: ChannelFailureDTO
    platform_message_ids: _containers.RepeatedScalarFieldContainer[str]
    target: ChannelBindingTarget
    binding_revision: int
    direction: str
    def __init__(self, source_message_id: _Optional[str] = ..., chat: _Optional[_Union[ChannelChatIdentity, _Mapping]] = ..., operation_id: _Optional[str] = ..., turn_id: _Optional[str] = ..., status: _Optional[str] = ..., sent_segments: _Optional[int] = ..., total_segments: _Optional[int] = ..., updated_at: _Optional[str] = ..., failure: _Optional[_Union[ChannelFailureDTO, _Mapping]] = ..., platform_message_ids: _Optional[_Iterable[str]] = ..., target: _Optional[_Union[ChannelBindingTarget, _Mapping]] = ..., binding_revision: _Optional[int] = ..., direction: _Optional[str] = ...) -> None: ...

class ChannelSnapshotDTO(_message.Message):
    __slots__ = ("gateway_id", "revision", "configuration_revision", "writable_source_keys", "providers", "accounts", "chats", "bindings", "deliveries", "flows")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    CONFIGURATION_REVISION_FIELD_NUMBER: _ClassVar[int]
    WRITABLE_SOURCE_KEYS_FIELD_NUMBER: _ClassVar[int]
    PROVIDERS_FIELD_NUMBER: _ClassVar[int]
    ACCOUNTS_FIELD_NUMBER: _ClassVar[int]
    CHATS_FIELD_NUMBER: _ClassVar[int]
    BINDINGS_FIELD_NUMBER: _ClassVar[int]
    DELIVERIES_FIELD_NUMBER: _ClassVar[int]
    FLOWS_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    revision: str
    configuration_revision: str
    writable_source_keys: _containers.RepeatedScalarFieldContainer[str]
    providers: _containers.RepeatedCompositeFieldContainer[ChannelProviderDTO]
    accounts: _containers.RepeatedCompositeFieldContainer[ChannelAccountDTO]
    chats: _containers.RepeatedCompositeFieldContainer[ChannelChatDTO]
    bindings: _containers.RepeatedCompositeFieldContainer[ChannelBindingDTO]
    deliveries: _containers.RepeatedCompositeFieldContainer[ChannelDeliveryDTO]
    flows: _containers.RepeatedCompositeFieldContainer[ChannelRegistrationFlowDTO]
    def __init__(self, gateway_id: _Optional[str] = ..., revision: _Optional[str] = ..., configuration_revision: _Optional[str] = ..., writable_source_keys: _Optional[_Iterable[str]] = ..., providers: _Optional[_Iterable[_Union[ChannelProviderDTO, _Mapping]]] = ..., accounts: _Optional[_Iterable[_Union[ChannelAccountDTO, _Mapping]]] = ..., chats: _Optional[_Iterable[_Union[ChannelChatDTO, _Mapping]]] = ..., bindings: _Optional[_Iterable[_Union[ChannelBindingDTO, _Mapping]]] = ..., deliveries: _Optional[_Iterable[_Union[ChannelDeliveryDTO, _Mapping]]] = ..., flows: _Optional[_Iterable[_Union[ChannelRegistrationFlowDTO, _Mapping]]] = ...) -> None: ...

class ChannelRegistrationReceiptDTO(_message.Message):
    __slots__ = ("flow_id", "snapshot")
    FLOW_ID_FIELD_NUMBER: _ClassVar[int]
    SNAPSHOT_FIELD_NUMBER: _ClassVar[int]
    flow_id: str
    snapshot: ChannelSnapshotDTO
    def __init__(self, flow_id: _Optional[str] = ..., snapshot: _Optional[_Union[ChannelSnapshotDTO, _Mapping]] = ...) -> None: ...

class ChannelSnapshotRequest(_message.Message):
    __slots__ = ("target",)
    TARGET_FIELD_NUMBER: _ClassVar[int]
    target: ChannelGatewayTarget
    def __init__(self, target: _Optional[_Union[ChannelGatewayTarget, _Mapping]] = ...) -> None: ...

class ChannelConfigMutation(_message.Message):
    __slots__ = ("source_key", "expected_configuration_revision", "operation_id")
    SOURCE_KEY_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_CONFIGURATION_REVISION_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    source_key: str
    expected_configuration_revision: str
    operation_id: str
    def __init__(self, source_key: _Optional[str] = ..., expected_configuration_revision: _Optional[str] = ..., operation_id: _Optional[str] = ...) -> None: ...

class ChannelNetworkProxy(_message.Message):
    __slots__ = ("proxy_url",)
    PROXY_URL_FIELD_NUMBER: _ClassVar[int]
    proxy_url: str
    def __init__(self, proxy_url: _Optional[str] = ...) -> None: ...

class ChannelRegistrationFlowRequest(_message.Message):
    __slots__ = ("target", "action", "provider", "flow_id", "registration_method", "credentials", "network_proxy", "config", "account_id")
    class CredentialsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    TARGET_FIELD_NUMBER: _ClassVar[int]
    ACTION_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_FIELD_NUMBER: _ClassVar[int]
    FLOW_ID_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_METHOD_FIELD_NUMBER: _ClassVar[int]
    CREDENTIALS_FIELD_NUMBER: _ClassVar[int]
    NETWORK_PROXY_FIELD_NUMBER: _ClassVar[int]
    CONFIG_FIELD_NUMBER: _ClassVar[int]
    ACCOUNT_ID_FIELD_NUMBER: _ClassVar[int]
    target: ChannelGatewayTarget
    action: str
    provider: ChannelProviderIdentity
    flow_id: str
    registration_method: str
    credentials: _containers.ScalarMap[str, str]
    network_proxy: ChannelNetworkProxy
    config: ChannelConfigMutation
    account_id: str
    def __init__(self, target: _Optional[_Union[ChannelGatewayTarget, _Mapping]] = ..., action: _Optional[str] = ..., provider: _Optional[_Union[ChannelProviderIdentity, _Mapping]] = ..., flow_id: _Optional[str] = ..., registration_method: _Optional[str] = ..., credentials: _Optional[_Mapping[str, str]] = ..., network_proxy: _Optional[_Union[ChannelNetworkProxy, _Mapping]] = ..., config: _Optional[_Union[ChannelConfigMutation, _Mapping]] = ..., account_id: _Optional[str] = ...) -> None: ...

class ChannelAccountMutationRequest(_message.Message):
    __slots__ = ("target", "action", "account_id", "expected_account_revision", "config")
    TARGET_FIELD_NUMBER: _ClassVar[int]
    ACTION_FIELD_NUMBER: _ClassVar[int]
    ACCOUNT_ID_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_ACCOUNT_REVISION_FIELD_NUMBER: _ClassVar[int]
    CONFIG_FIELD_NUMBER: _ClassVar[int]
    target: ChannelGatewayTarget
    action: str
    account_id: str
    expected_account_revision: str
    config: ChannelConfigMutation
    def __init__(self, target: _Optional[_Union[ChannelGatewayTarget, _Mapping]] = ..., action: _Optional[str] = ..., account_id: _Optional[str] = ..., expected_account_revision: _Optional[str] = ..., config: _Optional[_Union[ChannelConfigMutation, _Mapping]] = ...) -> None: ...

class ChannelBindingMutationRequest(_message.Message):
    __slots__ = ("target", "action", "chat", "binding_target", "expected_revision")
    TARGET_FIELD_NUMBER: _ClassVar[int]
    ACTION_FIELD_NUMBER: _ClassVar[int]
    CHAT_FIELD_NUMBER: _ClassVar[int]
    BINDING_TARGET_FIELD_NUMBER: _ClassVar[int]
    EXPECTED_REVISION_FIELD_NUMBER: _ClassVar[int]
    target: ChannelGatewayTarget
    action: str
    chat: ChannelChatIdentity
    binding_target: ChannelBindingTarget
    expected_revision: int
    def __init__(self, target: _Optional[_Union[ChannelGatewayTarget, _Mapping]] = ..., action: _Optional[str] = ..., chat: _Optional[_Union[ChannelChatIdentity, _Mapping]] = ..., binding_target: _Optional[_Union[ChannelBindingTarget, _Mapping]] = ..., expected_revision: _Optional[int] = ...) -> None: ...

class ChannelTextLimits(_message.Message):
    __slots__ = ("max_segment_characters",)
    MAX_SEGMENT_CHARACTERS_FIELD_NUMBER: _ClassVar[int]
    max_segment_characters: int
    def __init__(self, max_segment_characters: _Optional[int] = ...) -> None: ...

class ChannelProviderRegistration(_message.Message):
    __slots__ = ("provider_id", "service_id", "registration_id", "registration_methods", "capabilities", "text_limits", "credential_fields")
    PROVIDER_ID_FIELD_NUMBER: _ClassVar[int]
    SERVICE_ID_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_ID_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_METHODS_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    TEXT_LIMITS_FIELD_NUMBER: _ClassVar[int]
    CREDENTIAL_FIELDS_FIELD_NUMBER: _ClassVar[int]
    provider_id: str
    service_id: str
    registration_id: str
    registration_methods: _containers.RepeatedScalarFieldContainer[str]
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    text_limits: ChannelTextLimits
    credential_fields: _containers.RepeatedCompositeFieldContainer[ChannelCredentialField]
    def __init__(self, provider_id: _Optional[str] = ..., service_id: _Optional[str] = ..., registration_id: _Optional[str] = ..., registration_methods: _Optional[_Iterable[str]] = ..., capabilities: _Optional[_Iterable[str]] = ..., text_limits: _Optional[_Union[ChannelTextLimits, _Mapping]] = ..., credential_fields: _Optional[_Iterable[_Union[ChannelCredentialField, _Mapping]]] = ...) -> None: ...

class ChannelProviderRegistrationsDTO(_message.Message):
    __slots__ = ("instance_id", "providers")
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    PROVIDERS_FIELD_NUMBER: _ClassVar[int]
    instance_id: str
    providers: _containers.RepeatedCompositeFieldContainer[ChannelProviderRegistration]
    def __init__(self, instance_id: _Optional[str] = ..., providers: _Optional[_Iterable[_Union[ChannelProviderRegistration, _Mapping]]] = ...) -> None: ...

class ChannelRuntimeTarget(_message.Message):
    __slots__ = ("gateway_id", "package_id", "package_version", "plugin_id", "instance_id", "provider_id", "service_id", "registration_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLUGIN_ID_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_ID_FIELD_NUMBER: _ClassVar[int]
    SERVICE_ID_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    package_id: str
    package_version: str
    plugin_id: str
    instance_id: str
    provider_id: str
    service_id: str
    registration_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., package_id: _Optional[str] = ..., package_version: _Optional[str] = ..., plugin_id: _Optional[str] = ..., instance_id: _Optional[str] = ..., provider_id: _Optional[str] = ..., service_id: _Optional[str] = ..., registration_id: _Optional[str] = ...) -> None: ...

class ChannelRegistrationFlowCallRequest(_message.Message):
    __slots__ = ("target", "action", "flow_id", "registration_method", "credentials", "network_proxy")
    class CredentialsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    TARGET_FIELD_NUMBER: _ClassVar[int]
    ACTION_FIELD_NUMBER: _ClassVar[int]
    FLOW_ID_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_METHOD_FIELD_NUMBER: _ClassVar[int]
    CREDENTIALS_FIELD_NUMBER: _ClassVar[int]
    NETWORK_PROXY_FIELD_NUMBER: _ClassVar[int]
    target: ChannelRuntimeTarget
    action: str
    flow_id: str
    registration_method: str
    credentials: _containers.ScalarMap[str, str]
    network_proxy: ChannelNetworkProxy
    def __init__(self, target: _Optional[_Union[ChannelRuntimeTarget, _Mapping]] = ..., action: _Optional[str] = ..., flow_id: _Optional[str] = ..., registration_method: _Optional[str] = ..., credentials: _Optional[_Mapping[str, str]] = ..., network_proxy: _Optional[_Union[ChannelNetworkProxy, _Mapping]] = ...) -> None: ...

class ChannelRegistrationMaterial(_message.Message):
    __slots__ = ("account", "parameters", "credentials")
    class CredentialsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    ACCOUNT_FIELD_NUMBER: _ClassVar[int]
    PARAMETERS_FIELD_NUMBER: _ClassVar[int]
    CREDENTIALS_FIELD_NUMBER: _ClassVar[int]
    account: ChannelRegistrationCandidateDTO
    parameters: _struct_pb2.Struct
    credentials: _containers.ScalarMap[str, str]
    def __init__(self, account: _Optional[_Union[ChannelRegistrationCandidateDTO, _Mapping]] = ..., parameters: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., credentials: _Optional[_Mapping[str, str]] = ...) -> None: ...

class ChannelRegistrationFlowCallResult(_message.Message):
    __slots__ = ("flow", "material")
    FLOW_FIELD_NUMBER: _ClassVar[int]
    MATERIAL_FIELD_NUMBER: _ClassVar[int]
    flow: ChannelRegistrationFlowDTO
    material: ChannelRegistrationMaterial
    def __init__(self, flow: _Optional[_Union[ChannelRegistrationFlowDTO, _Mapping]] = ..., material: _Optional[_Union[ChannelRegistrationMaterial, _Mapping]] = ...) -> None: ...

class ChannelRuntimeAccountConfiguration(_message.Message):
    __slots__ = ("account_id", "provider_id", "platform_identity", "tenant_id", "display_name", "registration_method", "connect_enabled", "parameters", "credentials")
    class CredentialsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    ACCOUNT_ID_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_ID_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_IDENTITY_FIELD_NUMBER: _ClassVar[int]
    TENANT_ID_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_NAME_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_METHOD_FIELD_NUMBER: _ClassVar[int]
    CONNECT_ENABLED_FIELD_NUMBER: _ClassVar[int]
    PARAMETERS_FIELD_NUMBER: _ClassVar[int]
    CREDENTIALS_FIELD_NUMBER: _ClassVar[int]
    account_id: str
    provider_id: str
    platform_identity: str
    tenant_id: str
    display_name: str
    registration_method: str
    connect_enabled: bool
    parameters: _struct_pb2.Struct
    credentials: _containers.ScalarMap[str, str]
    def __init__(self, account_id: _Optional[str] = ..., provider_id: _Optional[str] = ..., platform_identity: _Optional[str] = ..., tenant_id: _Optional[str] = ..., display_name: _Optional[str] = ..., registration_method: _Optional[str] = ..., connect_enabled: _Optional[bool] = ..., parameters: _Optional[_Union[_struct_pb2.Struct, _Mapping]] = ..., credentials: _Optional[_Mapping[str, str]] = ...) -> None: ...

class ChannelAccountRuntimeStatus(_message.Message):
    __slots__ = ("account_id", "connection_state", "failure")
    ACCOUNT_ID_FIELD_NUMBER: _ClassVar[int]
    CONNECTION_STATE_FIELD_NUMBER: _ClassVar[int]
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    account_id: str
    connection_state: str
    failure: ChannelFailureDTO
    def __init__(self, account_id: _Optional[str] = ..., connection_state: _Optional[str] = ..., failure: _Optional[_Union[ChannelFailureDTO, _Mapping]] = ...) -> None: ...

class ChannelAccountReconcileRequest(_message.Message):
    __slots__ = ("target", "configuration_revision", "accounts", "network_proxy")
    TARGET_FIELD_NUMBER: _ClassVar[int]
    CONFIGURATION_REVISION_FIELD_NUMBER: _ClassVar[int]
    ACCOUNTS_FIELD_NUMBER: _ClassVar[int]
    NETWORK_PROXY_FIELD_NUMBER: _ClassVar[int]
    target: ChannelRuntimeTarget
    configuration_revision: str
    accounts: _containers.RepeatedCompositeFieldContainer[ChannelRuntimeAccountConfiguration]
    network_proxy: ChannelNetworkProxy
    def __init__(self, target: _Optional[_Union[ChannelRuntimeTarget, _Mapping]] = ..., configuration_revision: _Optional[str] = ..., accounts: _Optional[_Iterable[_Union[ChannelRuntimeAccountConfiguration, _Mapping]]] = ..., network_proxy: _Optional[_Union[ChannelNetworkProxy, _Mapping]] = ...) -> None: ...

class ChannelAccountReconcileResult(_message.Message):
    __slots__ = ("instance_id", "registration_id", "provider_id", "configuration_revision", "accounts")
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_ID_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_ID_FIELD_NUMBER: _ClassVar[int]
    CONFIGURATION_REVISION_FIELD_NUMBER: _ClassVar[int]
    ACCOUNTS_FIELD_NUMBER: _ClassVar[int]
    instance_id: str
    registration_id: str
    provider_id: str
    configuration_revision: str
    accounts: _containers.RepeatedCompositeFieldContainer[ChannelAccountRuntimeStatus]
    def __init__(self, instance_id: _Optional[str] = ..., registration_id: _Optional[str] = ..., provider_id: _Optional[str] = ..., configuration_revision: _Optional[str] = ..., accounts: _Optional[_Iterable[_Union[ChannelAccountRuntimeStatus, _Mapping]]] = ...) -> None: ...

class ChannelRuntimeConversation(_message.Message):
    __slots__ = ("tenant_id", "conversation_kind", "conversation_id", "topic_id", "display_name")
    TENANT_ID_FIELD_NUMBER: _ClassVar[int]
    CONVERSATION_KIND_FIELD_NUMBER: _ClassVar[int]
    CONVERSATION_ID_FIELD_NUMBER: _ClassVar[int]
    TOPIC_ID_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_NAME_FIELD_NUMBER: _ClassVar[int]
    tenant_id: str
    conversation_kind: str
    conversation_id: str
    topic_id: str
    display_name: str
    def __init__(self, tenant_id: _Optional[str] = ..., conversation_kind: _Optional[str] = ..., conversation_id: _Optional[str] = ..., topic_id: _Optional[str] = ..., display_name: _Optional[str] = ...) -> None: ...

class ChannelRuntimeSender(_message.Message):
    __slots__ = ("sender_id", "display_name", "is_self", "is_bot")
    SENDER_ID_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_NAME_FIELD_NUMBER: _ClassVar[int]
    IS_SELF_FIELD_NUMBER: _ClassVar[int]
    IS_BOT_FIELD_NUMBER: _ClassVar[int]
    sender_id: str
    display_name: str
    is_self: bool
    is_bot: bool
    def __init__(self, sender_id: _Optional[str] = ..., display_name: _Optional[str] = ..., is_self: _Optional[bool] = ..., is_bot: _Optional[bool] = ...) -> None: ...

class ChannelInboundMessage(_message.Message):
    __slots__ = ("source_message_id", "platform_event_type", "occurred_at", "conversation", "sender", "text", "trigger_kind", "mention_verified", "historical")
    SOURCE_MESSAGE_ID_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_EVENT_TYPE_FIELD_NUMBER: _ClassVar[int]
    OCCURRED_AT_FIELD_NUMBER: _ClassVar[int]
    CONVERSATION_FIELD_NUMBER: _ClassVar[int]
    SENDER_FIELD_NUMBER: _ClassVar[int]
    TEXT_FIELD_NUMBER: _ClassVar[int]
    TRIGGER_KIND_FIELD_NUMBER: _ClassVar[int]
    MENTION_VERIFIED_FIELD_NUMBER: _ClassVar[int]
    HISTORICAL_FIELD_NUMBER: _ClassVar[int]
    source_message_id: str
    platform_event_type: str
    occurred_at: str
    conversation: ChannelRuntimeConversation
    sender: ChannelRuntimeSender
    text: str
    trigger_kind: str
    mention_verified: bool
    historical: bool
    def __init__(self, source_message_id: _Optional[str] = ..., platform_event_type: _Optional[str] = ..., occurred_at: _Optional[str] = ..., conversation: _Optional[_Union[ChannelRuntimeConversation, _Mapping]] = ..., sender: _Optional[_Union[ChannelRuntimeSender, _Mapping]] = ..., text: _Optional[str] = ..., trigger_kind: _Optional[str] = ..., mention_verified: _Optional[bool] = ..., historical: _Optional[bool] = ...) -> None: ...

class ChannelRuntimeEventDTO(_message.Message):
    __slots__ = ("instance_id", "registration_id", "provider_id", "stream_id", "sequence", "event_id", "occurred_at", "kind", "account_id", "message", "account_status")
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_ID_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_ID_FIELD_NUMBER: _ClassVar[int]
    STREAM_ID_FIELD_NUMBER: _ClassVar[int]
    SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    EVENT_ID_FIELD_NUMBER: _ClassVar[int]
    OCCURRED_AT_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    ACCOUNT_ID_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    ACCOUNT_STATUS_FIELD_NUMBER: _ClassVar[int]
    instance_id: str
    registration_id: str
    provider_id: str
    stream_id: str
    sequence: int
    event_id: str
    occurred_at: str
    kind: str
    account_id: str
    message: ChannelInboundMessage
    account_status: ChannelAccountRuntimeStatus
    def __init__(self, instance_id: _Optional[str] = ..., registration_id: _Optional[str] = ..., provider_id: _Optional[str] = ..., stream_id: _Optional[str] = ..., sequence: _Optional[int] = ..., event_id: _Optional[str] = ..., occurred_at: _Optional[str] = ..., kind: _Optional[str] = ..., account_id: _Optional[str] = ..., message: _Optional[_Union[ChannelInboundMessage, _Mapping]] = ..., account_status: _Optional[_Union[ChannelAccountRuntimeStatus, _Mapping]] = ...) -> None: ...

class ChannelOutboundSegment(_message.Message):
    __slots__ = ("delivery_id", "segment_index", "text", "source_sequence")
    DELIVERY_ID_FIELD_NUMBER: _ClassVar[int]
    SEGMENT_INDEX_FIELD_NUMBER: _ClassVar[int]
    TEXT_FIELD_NUMBER: _ClassVar[int]
    SOURCE_SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    delivery_id: str
    segment_index: int
    text: str
    source_sequence: int
    def __init__(self, delivery_id: _Optional[str] = ..., segment_index: _Optional[int] = ..., text: _Optional[str] = ..., source_sequence: _Optional[int] = ...) -> None: ...

class ChannelSendRequest(_message.Message):
    __slots__ = ("target", "account_id", "conversation", "source_message_id", "segment")
    TARGET_FIELD_NUMBER: _ClassVar[int]
    ACCOUNT_ID_FIELD_NUMBER: _ClassVar[int]
    CONVERSATION_FIELD_NUMBER: _ClassVar[int]
    SOURCE_MESSAGE_ID_FIELD_NUMBER: _ClassVar[int]
    SEGMENT_FIELD_NUMBER: _ClassVar[int]
    target: ChannelRuntimeTarget
    account_id: str
    conversation: ChannelRuntimeConversation
    source_message_id: str
    segment: ChannelOutboundSegment
    def __init__(self, target: _Optional[_Union[ChannelRuntimeTarget, _Mapping]] = ..., account_id: _Optional[str] = ..., conversation: _Optional[_Union[ChannelRuntimeConversation, _Mapping]] = ..., source_message_id: _Optional[str] = ..., segment: _Optional[_Union[ChannelOutboundSegment, _Mapping]] = ...) -> None: ...

class ChannelSendEventDTO(_message.Message):
    __slots__ = ("instance_id", "registration_id", "provider_id", "delivery_id", "request_id", "sequence", "kind", "platform_message_id", "failure")
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_ID_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_ID_FIELD_NUMBER: _ClassVar[int]
    DELIVERY_ID_FIELD_NUMBER: _ClassVar[int]
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    SEQUENCE_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_MESSAGE_ID_FIELD_NUMBER: _ClassVar[int]
    FAILURE_FIELD_NUMBER: _ClassVar[int]
    instance_id: str
    registration_id: str
    provider_id: str
    delivery_id: str
    request_id: str
    sequence: int
    kind: str
    platform_message_id: str
    failure: ChannelFailureDTO
    def __init__(self, instance_id: _Optional[str] = ..., registration_id: _Optional[str] = ..., provider_id: _Optional[str] = ..., delivery_id: _Optional[str] = ..., request_id: _Optional[str] = ..., sequence: _Optional[int] = ..., kind: _Optional[str] = ..., platform_message_id: _Optional[str] = ..., failure: _Optional[_Union[ChannelFailureDTO, _Mapping]] = ...) -> None: ...

class ChannelReplyTarget(_message.Message):
    __slots__ = ("chat", "binding_revision")
    CHAT_FIELD_NUMBER: _ClassVar[int]
    BINDING_REVISION_FIELD_NUMBER: _ClassVar[int]
    chat: ChannelChatIdentity
    binding_revision: int
    def __init__(self, chat: _Optional[_Union[ChannelChatIdentity, _Mapping]] = ..., binding_revision: _Optional[int] = ...) -> None: ...

class ChannelThreadContextRequest(_message.Message):
    __slots__ = ("owner", "source_operation_id")
    OWNER_FIELD_NUMBER: _ClassVar[int]
    SOURCE_OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    owner: ChannelBindingTarget
    source_operation_id: str
    def __init__(self, owner: _Optional[_Union[ChannelBindingTarget, _Mapping]] = ..., source_operation_id: _Optional[str] = ...) -> None: ...

class ChannelThreadContextDTO(_message.Message):
    __slots__ = ("owner", "bindings", "source", "source_message_id", "source_sender", "display_names")
    class DisplayNamesEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    OWNER_FIELD_NUMBER: _ClassVar[int]
    BINDINGS_FIELD_NUMBER: _ClassVar[int]
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    SOURCE_MESSAGE_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_SENDER_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_NAMES_FIELD_NUMBER: _ClassVar[int]
    owner: ChannelBindingTarget
    bindings: _containers.RepeatedCompositeFieldContainer[ChannelBindingDTO]
    source: ChannelReplyTarget
    source_message_id: str
    source_sender: ChannelRuntimeSender
    display_names: _containers.ScalarMap[str, str]
    def __init__(self, owner: _Optional[_Union[ChannelBindingTarget, _Mapping]] = ..., bindings: _Optional[_Iterable[_Union[ChannelBindingDTO, _Mapping]]] = ..., source: _Optional[_Union[ChannelReplyTarget, _Mapping]] = ..., source_message_id: _Optional[str] = ..., source_sender: _Optional[_Union[ChannelRuntimeSender, _Mapping]] = ..., display_names: _Optional[_Mapping[str, str]] = ...) -> None: ...

class ChannelMessageSendRequest(_message.Message):
    __slots__ = ("owner", "source_operation_id", "operation_id", "text", "target", "timeout_ms", "recovery", "steering_operation_ids", "unique_binding_revision")
    OWNER_FIELD_NUMBER: _ClassVar[int]
    SOURCE_OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    TEXT_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_MS_FIELD_NUMBER: _ClassVar[int]
    RECOVERY_FIELD_NUMBER: _ClassVar[int]
    STEERING_OPERATION_IDS_FIELD_NUMBER: _ClassVar[int]
    UNIQUE_BINDING_REVISION_FIELD_NUMBER: _ClassVar[int]
    owner: ChannelBindingTarget
    source_operation_id: str
    operation_id: str
    text: str
    target: ChannelReplyTarget
    timeout_ms: int
    recovery: bool
    steering_operation_ids: _containers.RepeatedScalarFieldContainer[str]
    unique_binding_revision: int
    def __init__(self, owner: _Optional[_Union[ChannelBindingTarget, _Mapping]] = ..., source_operation_id: _Optional[str] = ..., operation_id: _Optional[str] = ..., text: _Optional[str] = ..., target: _Optional[_Union[ChannelReplyTarget, _Mapping]] = ..., timeout_ms: _Optional[int] = ..., recovery: _Optional[bool] = ..., steering_operation_ids: _Optional[_Iterable[str]] = ..., unique_binding_revision: _Optional[int] = ...) -> None: ...

class ChannelMessageSendResult(_message.Message):
    __slots__ = ("binding", "delivery")
    BINDING_FIELD_NUMBER: _ClassVar[int]
    DELIVERY_FIELD_NUMBER: _ClassVar[int]
    binding: ChannelBindingDTO
    delivery: ChannelDeliveryDTO
    def __init__(self, binding: _Optional[_Union[ChannelBindingDTO, _Mapping]] = ..., delivery: _Optional[_Union[ChannelDeliveryDTO, _Mapping]] = ...) -> None: ...
