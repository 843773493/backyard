"""Gateway 通道控制面、插件 listener 与会话桥接共用的有类型合同。"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    JsonValue,
    SecretStr,
    TypeAdapter,
    model_validator,
)
from typing_extensions import TypeAliasType

from app.schemas.canonical_params import (
    CanonicalGatewayId,
    CanonicalSessionId,
    CanonicalThreadId,
    CanonicalWorkspaceId,
)

ProviderRuntimeState = Literal[
    "installed", "starting", "ready", "stopping", "stopped", "failed", "unavailable",
]
AccountConnectionState = Literal[
    "saved", "connecting", "connected", "stopping", "stopped", "failed", "unavailable",
]
ConversationKind = Literal["direct", "group"]
ChannelTriggerKind = Literal["direct_text", "group_mention_text"]
RegistrationFlowStatus = Literal[
    "waiting", "save_ready", "saved", "expired", "rejected", "cancelled", "failed",
]
RegistrationNextAction = Literal["poll", "confirm", "done"]
DeliveryStatus = Literal[
    "preparing", "forwarding", "accepted", "not_received", "sending",
    "sent", "partial", "failed", "cancelled", "unknown",
]


class _ChannelValue(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        hide_input_in_errors=True,
    )


class ChannelGatewayTarget(_ChannelValue):
    gateway_id: CanonicalGatewayId
    gateway_connection_id: str | None = Field(default=None, min_length=1)


class ChannelFailureDTO(_ChannelValue):
    code: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=4096)
    retryable: bool = False


class ChannelProviderIdentity(_ChannelValue):
    package_id: str = Field(min_length=1)
    # 卸载后的遗留账号没有可解析的当前版本；空串只用于这类不可用投影。
    package_version: str
    plugin_id: str = Field(min_length=1)
    provider_id: str = Field(min_length=1)

    @property
    def stable_key(self) -> tuple[str, str, str]:
        """包版本不参与账号、聊天和绑定的稳定身份。"""

        return self.package_id, self.plugin_id, self.provider_id


class ChannelCredentialField(_ChannelValue):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]*$", max_length=64)
    label: str = Field(min_length=1, max_length=120)
    required: bool
    secret: bool


class ChannelProviderDTO(_ChannelValue):
    identity: ChannelProviderIdentity
    name: str = Field(min_length=1)
    service_id: str = Field(min_length=1)
    contract_version: int = Field(gt=0)
    registration_methods: list[Literal["qr", "credentials"]] = Field(min_length=1)
    capabilities: list[ChannelTriggerKind] = Field(min_length=1)
    credential_fields: list[ChannelCredentialField] = Field(default_factory=list)
    runtime_state: ProviderRuntimeState
    instance_id: str | None = Field(default=None, min_length=1)
    registration_id: str | None = Field(default=None, min_length=1)
    failure: ChannelFailureDTO | None = None


class ChannelAccountDTO(_ChannelValue):
    account_id: str = Field(min_length=1)
    provider: ChannelProviderIdentity
    platform_identity: str = Field(min_length=1)
    tenant_id: str | None = Field(default=None, min_length=1)
    display_name: str = Field(min_length=1)
    registration_method: Literal["qr", "credentials"]
    connect_enabled: bool
    connection_state: AccountConnectionState
    revision: str = Field(min_length=1)
    credentials_configured: bool
    failure: ChannelFailureDTO | None = None


class ChannelChatIdentity(_ChannelValue):
    provider: ChannelProviderIdentity
    account_id: str = Field(min_length=1)
    tenant_id: str | None = Field(default=None, min_length=1)
    conversation_kind: ConversationKind
    conversation_id: str = Field(min_length=1)
    topic_id: str | None = Field(default=None, min_length=1)

    @property
    def stable_key(self) -> tuple[str, str, str, str, str, str, str]:
        return (
            *self.provider.stable_key,
            self.account_id,
            self.tenant_id or "",
            self.conversation_kind,
            self.conversation_id + "\0" + (self.topic_id or ""),
        )


class ChannelChatDTO(_ChannelValue):
    identity: ChannelChatIdentity
    display_name: str = Field(min_length=1)
    last_sender_name: str | None = Field(default=None, min_length=1)
    preview: str = Field(max_length=1000)
    observed_at: str = Field(min_length=1)
    trigger_kind: ChannelTriggerKind


class ChannelBindingTarget(_ChannelValue):
    gateway_id: CanonicalGatewayId
    workspace_id: CanonicalWorkspaceId
    session_id: CanonicalSessionId
    thread_id: CanonicalThreadId


class ChannelBindingRequestTarget(_ChannelValue):
    """绑定输入允许空 thread；写入前必须由 Backend 解析为真实 main thread。"""

    gateway_id: CanonicalGatewayId
    workspace_id: CanonicalWorkspaceId
    session_id: CanonicalSessionId
    thread_id: str

    def persisted(self, thread_id: str) -> ChannelBindingTarget:
        return ChannelBindingTarget(
            gateway_id=self.gateway_id,
            workspace_id=self.workspace_id,
            session_id=self.session_id,
            thread_id=TypeAdapter(CanonicalThreadId).validate_python(thread_id),
        )


def channel_reference(owner: ChannelBindingTarget, revision: int) -> str:
    """绑定代次在整个 Gateway 内单调递增。附加目标指纹，防止跨端复制同号引用。"""
    from hashlib import blake2s

    scope = blake2s(owner.model_dump_json().encode(), digest_size=6).hexdigest()
    return f"ch{scope}-{revision:x}"


class ChannelBindingDTO(_ChannelValue):
    chat: ChannelChatIdentity
    target: ChannelBindingTarget
    revision: int = Field(ge=1)
    created_at: str = Field(min_length=1)
    updated_at: str = Field(min_length=1)


    @property
    def reference(self) -> str:
        return channel_reference(self.target, self.revision)


class ChannelRegistrationCandidateDTO(_ChannelValue):
    platform_identity: str = Field(min_length=1)
    tenant_id: str | None = Field(default=None, min_length=1)
    display_name: str = Field(min_length=1)


class ChannelRegistrationFlowDTO(_ChannelValue):
    flow_id: str = Field(min_length=1)
    provider: ChannelProviderIdentity
    registration_method: Literal["qr", "credentials"]
    status: RegistrationFlowStatus
    next_action: RegistrationNextAction
    authorization_uri: HttpUrl | None = None
    qr_code_data: str | None = Field(default=None, min_length=1)
    next_poll_at: str | None = Field(default=None, min_length=1)
    expires_at: str | None = Field(default=None, min_length=1)
    candidate: ChannelRegistrationCandidateDTO | None = None
    failure: ChannelFailureDTO | None = None


class ChannelDeliveryDTO(_ChannelValue):
    source_message_id: str | None = Field(default=None, min_length=1)
    chat: ChannelChatIdentity
    operation_id: str = Field(min_length=1)
    turn_id: str | None = Field(default=None, min_length=1)
    status: DeliveryStatus
    sent_segments: int = Field(ge=0)
    total_segments: int = Field(ge=0)
    updated_at: str = Field(min_length=1)
    failure: ChannelFailureDTO | None = None
    platform_message_ids: list[str] = Field(default_factory=list)
    # 仅快照展开所属记录的冻结目标，KV 和工具结果不重复保存。
    target: ChannelBindingTarget | None = Field(default=None, exclude_if=lambda value: value is None)
    binding_revision: int | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)
    direction: Literal["inbound", "outbound"] | None = Field(default=None, exclude_if=lambda value: value is None)


class ChannelSnapshotDTO(_ChannelValue):
    gateway_id: CanonicalGatewayId
    revision: str = Field(pattern=r"^(?:0|[1-9][0-9]*)$")
    configuration_revision: str = Field(min_length=1)
    writable_source_keys: list[str]
    providers: list[ChannelProviderDTO]
    accounts: list[ChannelAccountDTO]
    chats: list[ChannelChatDTO]
    bindings: list[ChannelBindingDTO]
    deliveries: list[ChannelDeliveryDTO]
    flows: list[ChannelRegistrationFlowDTO]


class ChannelRegistrationReceiptDTO(_ChannelValue):
    flow_id: str = Field(min_length=1)
    snapshot: ChannelSnapshotDTO


class ChannelSnapshotRequest(_ChannelValue):
    target: ChannelGatewayTarget


class ChannelConfigMutation(_ChannelValue):
    source_key: str = Field(min_length=1)
    expected_configuration_revision: str = Field(min_length=1)
    operation_id: str = Field(min_length=1, max_length=200)


ChannelCredentials = TypeAliasType(
    "ChannelCredentials", dict[str, Annotated[SecretStr, Field(min_length=1)]]
)


def check_channel_credentials(fields: list[ChannelCredentialField], keys: set[str]) -> None:
    allowed = {field.key for field in fields}
    required = {field.key for field in fields if field.required}
    if keys - allowed or required - keys:
        raise ValueError("通道凭据输入缺少必填字段或包含未声明字段")


class ChannelNetworkProxy(_ChannelValue):
    proxy_url: SecretStr | None = Field(default=None, repr=False)


class ChannelRegistrationFlowRequest(_ChannelValue):
    target: ChannelGatewayTarget
    action: Literal["begin", "poll", "cancel", "save"]
    provider: ChannelProviderIdentity | None = None
    flow_id: str | None = Field(default=None, min_length=1)
    registration_method: Literal["qr", "credentials"] | None = None
    credentials: ChannelCredentials | None = Field(default=None, repr=False)
    network_proxy: ChannelNetworkProxy | None = None
    config: ChannelConfigMutation | None = None
    account_id: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def action_fields_match(self) -> Self:
        if self.action == "begin":
            if self.provider is None or self.registration_method is None or self.flow_id is not None or self.config is not None:
                raise ValueError("begin 必须提供 provider／registration_method，且不能提供 flow_id／config")
            if self.registration_method == "credentials" and self.credentials is None:
                raise ValueError("credentials 注册必须提供应用凭据")
            if self.registration_method == "qr" and self.credentials:
                raise ValueError("扫码注册不接受手工凭据")
        else:
            if self.flow_id is None:
                raise ValueError(f"{self.action} 必须提供 flow_id")
            if self.credentials or self.network_proxy is not None or self.registration_method is not None:
                raise ValueError(f"{self.action} 不接受新的注册凭据、代理或方法")
            if self.action == "save" and self.config is None:
                raise ValueError("save 必须提供配置 CAS")
            if self.action != "save" and self.config is not None:
                raise ValueError(f"{self.action} 不接受配置写入参数")
        return self


class ChannelAccountMutationRequest(_ChannelValue):
    target: ChannelGatewayTarget
    action: Literal["start", "stop", "delete"]
    account_id: str = Field(min_length=1)
    expected_account_revision: str = Field(min_length=1)
    config: ChannelConfigMutation


class ChannelBindingMutationRequest(_ChannelValue):
    target: ChannelGatewayTarget
    action: Literal["bind", "unbind"]
    chat: ChannelChatIdentity
    binding_target: ChannelBindingRequestTarget | None = None
    expected_revision: int = Field(ge=0)

    @model_validator(mode="after")
    def binding_fields_match(self) -> Self:
        if self.action == "bind" and self.binding_target is None:
            raise ValueError("bind 必须提供 binding_target")
        if self.action == "unbind" and self.binding_target is not None:
            raise ValueError("unbind 不接受 binding_target")
        return self


class ChannelTextLimits(_ChannelValue):
    max_segment_characters: int = Field(gt=0)


class ChannelProviderRegistration(_ChannelValue):
    provider_id: str = Field(min_length=1)
    service_id: str = Field(min_length=1)
    registration_id: str = Field(min_length=1)
    registration_methods: list[Literal["qr", "credentials"]] = Field(min_length=1)
    capabilities: list[ChannelTriggerKind] = Field(min_length=1)
    credential_fields: list[ChannelCredentialField] = Field(default_factory=list)
    text_limits: ChannelTextLimits


class ChannelProviderRegistrationsDTO(_ChannelValue):
    instance_id: str = Field(min_length=1)
    providers: list[ChannelProviderRegistration]


class ChannelRuntimeTarget(_ChannelValue):
    gateway_id: CanonicalGatewayId
    package_id: str = Field(min_length=1)
    package_version: str = Field(min_length=1)
    plugin_id: str = Field(min_length=1)
    instance_id: str = Field(min_length=1)
    provider_id: str = Field(min_length=1)
    service_id: str = Field(min_length=1)
    registration_id: str = Field(min_length=1)


class ChannelRegistrationFlowCallRequest(_ChannelValue):
    target: ChannelRuntimeTarget
    action: Literal["begin", "poll", "cancel", "confirm"]
    flow_id: str = Field(min_length=1)
    registration_method: Literal["qr", "credentials"] | None = None
    credentials: ChannelCredentials | None = Field(default=None, repr=False)
    network_proxy: ChannelNetworkProxy | None = None


class ChannelRegistrationMaterial(_ChannelValue):
    account: ChannelRegistrationCandidateDTO
    parameters: dict[str, JsonValue]
    credentials: ChannelCredentials = Field(repr=False)


class ChannelRegistrationFlowCallResult(_ChannelValue):
    flow: ChannelRegistrationFlowDTO
    material: ChannelRegistrationMaterial | None = None


class ChannelRuntimeAccountConfiguration(_ChannelValue):
    account_id: str = Field(min_length=1)
    provider_id: str = Field(min_length=1)
    platform_identity: str = Field(min_length=1)
    tenant_id: str | None = Field(default=None, min_length=1)
    display_name: str = Field(min_length=1)
    registration_method: Literal["qr", "credentials"]
    connect_enabled: bool
    parameters: dict[str, JsonValue]
    credentials: ChannelCredentials = Field(repr=False)


class ChannelAccountRuntimeStatus(_ChannelValue):
    account_id: str = Field(min_length=1)
    connection_state: Literal["connecting", "connected", "stopping", "stopped", "failed"]
    failure: ChannelFailureDTO | None = None


class ChannelAccountReconcileRequest(_ChannelValue):
    target: ChannelRuntimeTarget
    configuration_revision: str = Field(min_length=1)
    accounts: list[ChannelRuntimeAccountConfiguration]
    network_proxy: ChannelNetworkProxy | None = None


class ChannelAccountReconcileResult(_ChannelValue):
    instance_id: str = Field(min_length=1)
    registration_id: str = Field(min_length=1)
    provider_id: str = Field(min_length=1)
    configuration_revision: str = Field(min_length=1)
    accounts: list[ChannelAccountRuntimeStatus]


class ChannelRuntimeConversation(_ChannelValue):
    tenant_id: str | None = Field(default=None, min_length=1)
    conversation_kind: ConversationKind
    conversation_id: str = Field(min_length=1)
    topic_id: str | None = Field(default=None, min_length=1)
    display_name: str = Field(min_length=1)


class ChannelRuntimeSender(_ChannelValue):
    sender_id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    is_self: bool
    is_bot: bool


class ChannelInboundMessage(_ChannelValue):
    source_message_id: str = Field(min_length=1)
    platform_event_type: str = Field(min_length=1)
    occurred_at: str = Field(min_length=1)
    conversation: ChannelRuntimeConversation
    sender: ChannelRuntimeSender
    text: str
    trigger_kind: ChannelTriggerKind
    mention_verified: bool
    historical: bool


class ChannelRuntimeEventDTO(_ChannelValue):
    instance_id: str = Field(min_length=1)
    registration_id: str = Field(min_length=1)
    provider_id: str = Field(min_length=1)
    stream_id: str = Field(min_length=1)
    sequence: int = Field(ge=1)
    event_id: str = Field(min_length=1)
    occurred_at: str = Field(min_length=1)
    kind: Literal["message", "account_status"]
    account_id: str = Field(min_length=1)
    message: ChannelInboundMessage | None = None
    account_status: ChannelAccountRuntimeStatus | None = None

    @model_validator(mode="after")
    def payload_matches_kind(self) -> Self:
        if (self.kind == "message") != (self.message is not None):
            raise ValueError("message 事件必须且只能携带 message")
        if (self.kind == "account_status") != (self.account_status is not None):
            raise ValueError("account_status 事件必须且只能携带 account_status")
        if self.account_status is not None and self.account_status.account_id != self.account_id:
            raise ValueError("账号状态事件的 account_id 不一致")
        return self


class ChannelOutboundSegment(_ChannelValue):
    delivery_id: str = Field(min_length=1)
    segment_index: int = Field(ge=0)
    text: str = Field(min_length=1)
    source_sequence: int | None = Field(default=None, ge=1)


class ChannelSendRequest(_ChannelValue):
    target: ChannelRuntimeTarget
    account_id: str = Field(min_length=1)
    conversation: ChannelRuntimeConversation
    source_message_id: str | None = Field(default=None, min_length=1)
    segment: ChannelOutboundSegment


class ChannelSendEventDTO(_ChannelValue):
    instance_id: str = Field(min_length=1)
    registration_id: str = Field(min_length=1)
    provider_id: str = Field(min_length=1)
    delivery_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    sequence: int = Field(ge=1)
    kind: Literal["started", "sent", "failed"]
    platform_message_id: str | None = Field(default=None, min_length=1)
    failure: ChannelFailureDTO | None = None

    @model_validator(mode="after")
    def terminal_payload_matches(self) -> Self:
        if self.kind == "started" and (self.platform_message_id is not None or self.failure is not None):
            raise ValueError("started 不接受终态字段")
        if self.kind == "sent" and self.failure is not None:
            raise ValueError("sent 不接受 failure")
        if self.kind == "failed" and self.failure is None:
            raise ValueError("failed 必须提供 failure")
        return self


class ChannelReplyTarget(_ChannelValue):
    chat: ChannelChatIdentity
    binding_revision: int = Field(ge=1)


class ChannelThreadContextRequest(_ChannelValue):
    owner: ChannelBindingTarget
    source_operation_id: str = Field(min_length=1)


class ChannelThreadContextDTO(_ChannelValue):
    owner: ChannelBindingTarget
    bindings: list[ChannelBindingDTO]
    source: ChannelReplyTarget | None = None
    source_message_id: str | None = Field(default=None, min_length=1)
    source_sender: ChannelRuntimeSender | None = None
    display_names: dict[str, str] = Field(default_factory=dict)


class ChannelMessageSendRequest(ChannelThreadContextRequest):
    steering_operation_ids: list[str] = Field(default_factory=list)
    unique_binding_revision: int | None = Field(default=None, ge=1)
    recovery: bool = False
    timeout_ms: int | None = Field(default=None, gt=0)
    operation_id: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1)
    target: ChannelReplyTarget | None = None


class ChannelMessageSendResult(_ChannelValue):
    binding: ChannelBindingDTO
    delivery: ChannelDeliveryDTO


__all__ = [name for name in globals() if name.startswith("Channel")]
