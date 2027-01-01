from __future__ import annotations

from collections.abc import Callable, Mapping

from backyard.gateway.v2 import (
    channels_pb2,
    plugin_commands_pb2,
    secrets_pb2,
    service_plugin_pb2,
)
from backyard.gateway.v2 import public_pb2 as gateway_public_pb2
from backyard.gateway.v2 import (
    skill_sources_pb2 as gateway_skill_sources_pb2,
)
from backyard.search.v1 import public_pb2 as search_public_pb2
from backyard.workspace.message.v1 import message_stream_pb2
from backyard.workspace.v2 import (
    file_events_pb2,
    public_pb2,
    skill_sources_pb2,
    trace_pb2,
)
from backyard_plugin_sdk.commands import (
    PluginCommandCancelDTO,
    PluginCommandContribution,
    PluginCommandDescriptor,
    PluginCommandEventDTO,
    PluginCommandRegistration,
    PluginCommandRegistrationsDTO,
    PluginInstanceStatus,
    PluginRuntimeIdentity,
    PluginServiceContribution,
    PluginServiceDescriptor,
    PluginShutdownDTO,
)
from google.protobuf.descriptor import Descriptor
from google.protobuf.descriptor_pool import Default, DescriptorPool
from pydantic.json_schema import JsonSchemaValue

from app.protocol.schema import assert_public_schema
from app.schemas.gateway import channels as channel_schemas
from app.schemas.gateway.plugin_commands import (
    PluginCommandCallRequest,
    PluginCommandCancelRequest,
    PluginCommandInstanceRequest,
    PluginCommandPublication,
    PluginCommandSnapshotDTO,
    PluginContributionTarget,
)
from app.schemas.gateway.plugin_installation import (
    FrozenPluginInstallArtifact,
    InstallPluginRequest,
    PluginInstallOperationDTO,
    PluginInstallOperationRequest,
    PluginInventoryResultDTO,
    PluginShareCatalogDTO,
    PluginShareCatalogRequest,
    PluginShareSelection,
    PluginShareTemplateDTO,
    PluginSourceArtifact,
    PluginSourceCatalogDTO,
    PluginSourceCatalogRequest,
    PluginSourceConfig,
    PluginSourceStatusDTO,
)
from app.schemas.gateway.plugin_private_inputs import (
    PluginPrivateInputReference,
    PluginPrivateInputWriteRequest,
)
from app.schemas.gateway.service_plugin import (
    InstalledPluginPackageDTO,
    PluginBinding,
    PluginChannelContribution,
    PluginConfigurationFieldsRequest,
    PluginConfigurationSchemaDTO,
    PluginConfigurationSchemasDTO,
    PluginConfigurationSchemasRequest,
    PluginContributions,
    PluginDebuggerContribution,
    PluginExtensionRequirement,
    PluginInstanceView,
    PluginKeybindingContribution,
    PluginMenuContribution,
    PluginPackageManifest,
    PluginRuntimeStatusDTO,
    PluginSkillContribution,
    PluginSlotStatusDTO,
    PluginTarget,
    PluginToolBinding,
    PluginUninstallRequest,
    PluginUninstallResultDTO,
    RestartPluginRequest,
    ReverseDesktopBindingDTO,
    ReverseDesktopChannelDTO,
    ReverseDesktopDirectoryDTO,
    ServicePluginManifest,
    WorkspacePluginConfigurationDTO,
)

# HTTP 根登记完整消息名，在发布时从本次 descriptor 解析；新增消息不依赖旧生成绑定。
# 信封合并及中断别名仍在原具名投影中核对。
MESSAGE_STREAM_HTTP_JSON_DESCRIPTORS: dict[str, str] = {
    f"MessageStream{suffix}DTO": f"{message_stream_pb2.DESCRIPTOR.package}.{message}"
    for suffix, message in (
        ("Failure", "StreamFailure"),
        ("BlockSnapshot", "MessageBlockSnapshot"),
        ("ToolExecutionSnapshot", "ToolExecutionSnapshot"),
        ("ToolCall", "ToolCall"),
        ("ModelCallSnapshot", "ModelCallSnapshot"),
        ("Activity", "Activity"),
        ("ResourceRef", "ResourceRef"),
        ("ActiveState", "ActiveState"),
        ("InterruptState", "InterruptState"),
        ("RecoveryState", "RecoveryState"),
    )
}

# 只登记已迁齐的 HTTP 公开模型，嵌套字段由 descriptor 递归校验。
HTTP_JSON_DESCRIPTORS: Mapping[str, str] = {
    name: f"{public_pb2.DESCRIPTOR.package}.{name}"
    for name in (
        "AgentDTO", "ModelPlansDTO", "WorkspaceDefaultAgentUpdateRequest", "WorkspaceDefaultModelPlanUpdateRequest",
        "PendingRequestReorderRequest", "PendingRequestWithdrawalRequest", "PendingRequestWithdrawalDTO",
        "UserQuestionDTO", "UserQuestionSummaryDTO", "UserQuestionPageDTO",
        "ThreadActivityNotice", "ThreadActivityNoticePage", "ThreadNoticeScope", "ThreadNoticeState",
        "ResourceNavigationRequest", "ResourceNavigationResultDTO", "ComposerSkillDTO",
        "ThreadItemInspectionRequest", "ThreadItemInspectionDTO",
        "WorkspaceDTO", "WorkspaceContextDTO", "WorkspaceIndexStatusDTO", "WorkspaceIndexRebuildDTO",
        "WorkspaceFileRootsDTO", "WorkspaceFileReferencesRequest", "WorkspaceFileReferencesDTO",
        "WorkspaceFileReferenceTargetDTO",
        "WorkspaceFileWatchRequest", "WorkspaceFileListDTO", "WorkspaceFileContentDTO", "WorkspaceDirectoryRevisionDTO",
        "WorkspaceFileUpdateRequest", "WorkspaceFileCreateRequest", "WorkspaceFilePasteRequest",
        "WorkspaceFileCopyRequest", "WorkspaceFileRelocationRequest",
        "WorkspaceFilePlacementRequest", "WorkspaceFilePlacementPreview",
        "WorkspaceFileOperationReceiptDTO", "WorkspaceFileOperationStatusDTO",
        "WorkspaceFileRevealDTO", "FileTreeShortcutRequest", "SessionFileTreeSettingsDTO",
        "TextMutationRequest", "TextMutationTransferDTO",
        "NodeDebugCapabilitiesDTO", "NodeDebugDebuggerContributionsDTO",
        "NodeDebugStateDTO", "NodeDebugConfigurationDTO",
        "NodeDebugBreakpointPatchRequest", "NodeDebugRunReferenceDTO",
        "NodeDebugConfigurationDraftRequest", "NodeDebugStartRequest",
        "WorkspaceResourceDTO", "WorkspaceResourceListDTO", "TerminalResourceCreateRequest", "TerminalAppearanceRequest",
        "BrowserResourceCreateRequest", "BrowserResourceOperationRequest",
        "WorkspaceResourceCommandRequest", "ResourceTransportGrantDTO",
        "SessionResourceDTO", "SessionResourceListDTO", "SessionResourceControlRequest", "SessionResourceControlResultDTO",
        "JobDTO", "StepDTO", "JobControlRequest", "JobControlResponseDTO",
        "ThreadExecutionControlDTO", "PendingRequestListDTO",
        "SessionGoalDTO", "SessionGoalSetRequest", "SessionGoalClearRequest",
        "SessionGoalSnapshotDTO", "SessionGoalOperationResultDTO",
        "MessageRunRequest", "ComposerInputAccepted", "MessageSubmissionResultDTO",
        "ExecutionSteerReceiptDTO", "PendingInputSteerRequest",
        "SessionForkRequest", "SessionForkSourcePointDTO", "SessionForkResultDTO", "SessionForkOriginDTO",
        "SessionForkTransferRequest", "SessionForkTransferResultDTO",
        "SessionCreateRequest", "SessionCreatedDTO", "SessionDTO", "SessionInformationSnapshotDTO",
        "TeamCreateRequest", "TeamBoardDTO", "ChildThreadListDTO", "SessionTeamDirectoryDTO",
        "ThreadSelectionDTO", "ThreadSelectionUpdateRequest", "ThreadArchiveRequest",
        "ArchiveOperationDTO", "ThreadArchiveResultDTO", "ThreadDeleteRequest", "ThreadDeleteResultDTO",
        "SessionThreadSearchResultsDTO", "SessionThreadDirectoryDTO",
        "SessionCatalogPageDTO", "SessionCatalogBreadcrumbDTO",
        "SessionCatalogSearchResultsDTO", "SessionCatalogExportDTO",
        "SessionCatalogVersionDTO", "NavigationSnapshotDTO", "SessionCatalogSyncDTO",
        "HistorySourceDirectoryRequest", "HistorySourceDirectoryPage",
        "WorkspaceSearchCapabilitiesDTO", "WorkspaceSearchRequest", "WorkspaceSearchResultDTO",
        "SessionTurnBootstrapDTO", "TurnHistoryLoadRequest", "TurnHistoryPageDTO", "ThreadAttachmentListDTO", "TurnToolResultDTO", "ThreadToolResultListDTO",
        "TurnMessageSearchRequest", "TurnMessageSearchResultsDTO",
        "WorkspaceMessageSearchResultsDTO",
        "LLMRequestLogSummaryDTO", "LLMRequestLogSummaryPageDTO", "LLMRequestLogReferenceDTO", "LLMRequestLogLocationDTO", "WorkspaceLLMRequestLogSearchResultsDTO",
        "TraceReferenceDTO", "TraceLocationDTO", "WorkspaceTraceSearchResultsDTO",
        "WorkspaceGitChangeDTO", "WorkspaceGitParentDTO", "WorkspaceGitRepositoryDTO", "WorkspaceGitStatusDTO",
        "WorkspaceGitUnsafeRepositoryDTO",
        "WorkspaceGitComparisonDTO",
        "WorkspaceGitLocalActionRequest", "WorkspaceGitLocalActionDTO", "WorkspaceGitBranchesDTO", "WorkspaceGitHeadDTO",
        "WorkspaceGitStashesDTO", "WorkspaceGitWorktreesDTO",
        "WorkspaceGitHistoryRefsDTO", "WorkspaceGitHistoryPageDTO", "WorkspaceGitHistoryChangesDTO",
        "WorkspaceGitHistoryAncestorDTO", "WorkspaceGitTimelineDTO", "WorkspaceGitBlameDTO",
        "WorkspaceGitNetworkOptionsDTO", "WorkspaceGitNetworkRequest", "WorkspaceGitNetworkDTO", "WorkspaceGitNetworkStartedDTO",
        "WorkspaceGitRemoteTagsDTO",
        "WorkspaceGitCloneRequest",
        "SessionContextReadRequest", "SessionContextReadResultDTO", "SessionContextSearchRequest", "SessionContextSearchResultDTO",
        "SessionSkillUntrackRequest", "SessionSkillUntrackResultDTO",
        "McpServerDTO", "McpConnectionOperationDTO", "McpConnectionRequestDTO",
        "McpAuthorizationDTO", "McpAuthorizationCallbackDTO",
        "McpRegistrationRequestDTO", "McpRegistrationResponseDTO",
        "McpPrivateHeaderRefDTO", "McpPrivateHeaderWriteRequestDTO", "McpPrivateHeaderWriteResponseDTO",
        "McpServerListResponseDTO", "McpConnectionOperationListResponseDTO",
        "McpConnectionOperationResponseDTO", "McpAuthorizationResponseDTO",
        "ToolDTO", "ToolSelectionPatchRequest", "ToolTestStartRequest", "ToolTestRunDTO", "ToolTestRunListDTO", "ToolTestHistoryDTO",
        "PersistentTaskCreateRequest", "PersistentTaskUpdateRequest", "PersistentTaskControlRequest",
        "PersistentTaskCheckRequest", "PersistentTaskNotificationRequest",
        "PersistentTaskDTO", "PersistentTaskListDTO", "PersistentTaskRunDTO",
        "PersistentTaskRunListDTO", "PersistentTaskRunDetailDTO",
        "RuntimeStatusDTO", "RuntimeDrainResultDTO", "UiSnapshotResultDTO",
        "CompactionCatalogStateDTO", "CompactionCatalogStatusDTO",
        "CompactionCatalogFetchRequest", "CompactionCatalogFetchDTO",
        "CompactionCatalogPreviewRequest", "CompactionCatalogMatchDTO", "CompactionCatalogPreviewDTO",
        "CompactionCatalogAdoptRequest", "CompactionCatalogMutationDTO",
        "ConfigSourceEditRequest", "ConfigSourceDocumentDTO", "ConfigSourcePreflightDTO", "ConfigEventDTO",
        "ConfigDefinitionCopyDTO", "ConfigDefinitionCopyEditDTO",
        "ConfigDefinitionSourcesDTO", "ConfigDefinitionSyncExportDTO", "ConfigDefinitionSyncRequest", "ConfigDefinitionSyncPreviewDTO",
        "LlmDiscoverRequest", "LlmDiscoverResultDTO", "LlmModelCatalogDTO", "LlmProvidersDTO",
        "LlmTestRequest", "LlmTestStartDTO", "LlmTestDeltaDTO", "LlmTestResultDTO",
    )
} | {
    name: f"{skill_sources_pb2.DESCRIPTOR.package}.{name}"
    for name in ("SkillSourceMetadataDTO", "SkillSourcesMetadataDTO", "LocalSkillMetadataDTO", "LocalSkillsMetadataDTO")
} | MESSAGE_STREAM_HTTP_JSON_DESCRIPTORS

GATEWAY_HTTP_JSON_DESCRIPTORS: Mapping[str, str] = {
    name: f"{gateway_public_pb2.DESCRIPTOR.package}.{name}"
    for name in (
        "ClientWindowDTO", "ClientActionReplyDTO", "ClientActionDispatchDTO",
        "GatewayManagementDirectoryDTO", "GatewayManagementTargetDTO", "UpdateReverseGatewayAccessRequest",
        "GatewayUserDataStatusDTO", "GatewayUserDataSourceDTO", "GatewayUserDataResourceDTO",
        "GatewayUserDataImportItemDTO", "GatewayUserDataImportPreviewDTO", "GatewayUserDataImportConfirmRequest",
        "GatewayUserDataImportResultDTO", "GatewayUserDataFilesDTO", "GatewayUserDataFileDTO", "GatewayUserDataFileSaveRequest",
        "GatewayDirectoryListDTO", "NativeDirectoryBindRequest",
        "NativeDirectoryBindingDTO", "NativeDirectoryResolveDTO",
        "GatewayResourceAddressRequest", "GatewayThreadAddressRequest", "GatewayResourceAddressDTO",
        "GatewayManagedWorkspaceListDTO", "CreateGatewayManagedWorkspaceRequest",
        "CreateFederationManagedWorkspaceRequest",
        "SshConnectionOptionListDTO", "AddRemoteGatewayRequest", "UpdateRemoteGatewayRequest",
        "RemoteGatewayTestRequest", "RemoteGatewayTestResultDTO",
        "PortForwardListDTO", "CreatePortForwardRequest",
        "PortForwardHostsDTO",
        "GatewayHealthDTO", "GatewayDiagnosticsDTO", "DevelopmentRuntimeRestartDTO", "GatewayClientRecoveryDTO",
        "GatewayDiagnosticLogQueryRequest", "GatewayDiagnosticLogQueryResultDTO",
        "GatewayDiagnosticLogLocateRequest", "GatewayDiagnosticLogLocationDTO",
        "GatewayDiagnosticLogHistoryRequest", "GatewayDiagnosticLogWindowDTO",
        "GatewayDiagnosticHistoryDTO",
        "GatewayServiceStatusDTO", "GatewayRuntimeBlockerDTO",
        "GatewayConfigSourcesDTO", "GatewayConfigReloadStatusDTO", "GatewayConfigEventsDTO",
        "GatewayConfigPendingHealthProofRequest", "GatewayConfigPendingDiscardRequest",
        "GatewayConfigSourceEditRequest", "GatewayConfigSourceDocumentDTO", "GatewayConfigSourcePreflightDTO",
        "FederationProtocolManifestDTO", "FederationWorkspaceListDTO", "GatewayInboundAccessListDTO",
        "GatewayWorkspaceListDTO", "GatewayRuntimeStateResultDTO", "GatewayRuntimeRestartResultDTO",
        "GatewayResourceListDTO",
        "GatewayWorkspaceDiscoveryResultsDTO",
        "GatewaySearchScopeRequest", "GatewaySearchScopeResolutionDTO",
        "AddLocalWorkspaceRequest", "UpdateGatewayWorkspaceRequest", "ReorderGatewayWorkspacesRequest",
        "ActivateGatewayWorkspaceResultDTO", "WorkspaceFolderCreateRequest", "WorkspaceNavigationNodeUpdateRequest",
        "WorkspaceNavigationPlacementRequest", "WorkspaceNavigationReorderRequest",
        "WorkspaceNavigationTreeDTO", "WorkspaceNavigationBreadcrumbDTO",
    )
} | {name: f"{search_public_pb2.DESCRIPTOR.package}.{name}" for name in ("FederatedSearchRequest", "FederatedSearchEventDTO", "GatewayContextSearchRequest", "GatewayContextSearchResultDTO")}


GATEWAY_HTTP_JSON_DESCRIPTORS = dict(GATEWAY_HTTP_JSON_DESCRIPTORS) | {
    name: f"{secrets_pb2.DESCRIPTOR.package}.{name}" for name in (
        "SecretBinding", "SecretBindings", "SecretMetadataDTO", "GatewaySecretsDTO", "GatewaySecretDTO",
        "CreateSecretRequest", "UpdateSecretRequest",
    )
}

# 插件合同从独立 proto 文件生成；Pydantic 只保留业务校验，不重复维护跨语言字段结构。
GATEWAY_HTTP_JSON_DESCRIPTORS = dict(GATEWAY_HTTP_JSON_DESCRIPTORS) | {
    name: f"{service_plugin_pb2.DESCRIPTOR.package}.{name}"
    for name in (
        "PluginTarget", "InstallPluginRequest", "PluginUninstallRequest", "RestartPluginRequest",
        "ReverseDesktopChannelDTO", "ReverseDesktopDirectoryDTO", "ReverseDesktopBindingDTO",
        "PluginPrivateInputReference", "PluginPrivateInputWriteRequest",
        "PluginConfigurationFieldsRequest", "PluginConfigurationSchemasRequest", "PluginConfigurationSchemasDTO",
        "InstalledPluginPackageDTO", "PluginInventoryResultDTO", "PluginRuntimeStatusDTO",
        "PluginSlotStatusDTO", "PluginUninstallResultDTO",
        "PluginShareSelection", "PluginShareCatalogRequest", "PluginShareCatalogDTO", "PluginShareTemplateDTO",
        "PluginSourceCatalogRequest", "PluginSourceCatalogDTO", "PluginInstallOperationRequest", "PluginInstallOperationDTO",
    )
}

GATEWAY_HTTP_JSON_DESCRIPTORS = dict(GATEWAY_HTTP_JSON_DESCRIPTORS) | {
    name: f"{plugin_commands_pb2.DESCRIPTOR.package}.{name}"
    for name in ("PluginCommandCallRequest", "PluginCommandCancelRequest", "PluginCommandCancelDTO",
                 "PluginCommandInstanceRequest", "PluginCommandRegistrationsDTO",
                 "PluginContributionTarget", "PluginCommandSnapshotDTO", "PluginCommandEventDTO")
}

GATEWAY_HTTP_JSON_DESCRIPTORS = dict(GATEWAY_HTTP_JSON_DESCRIPTORS) | {
    name: f"{gateway_skill_sources_pb2.DESCRIPTOR.package}.{name}"
    for name in ("PluginSkillSourceDTO", "GatewaySkillSourceEntryDTO", "GatewaySkillSourcesDTO",
                 "GatewaySkillPublicationRequest", "GatewaySkillPublicationDTO",
                 "GatewaySkillSourceMetadataDTO", "GatewaySkillSourcesMetadataDTO")
}

GATEWAY_HTTP_JSON_DESCRIPTORS = dict(GATEWAY_HTTP_JSON_DESCRIPTORS) | {
    name: f"{channels_pb2.DESCRIPTOR.package}.{name}"
    for name in ("ChannelSnapshotRequest", "ChannelSnapshotDTO", "ChannelRegistrationFlowRequest",
                 "ChannelRegistrationReceiptDTO",
                 "ChannelAccountMutationRequest", "ChannelBindingMutationRequest")
}

HTTP_JSON_DESCRIPTORS = dict(HTTP_JSON_DESCRIPTORS) | {
    name: f"{gateway_skill_sources_pb2.DESCRIPTOR.package}.{name}"
    for name in ("GatewaySkillSourceMetadataDTO", "GatewaySkillSourcesMetadataDTO")
}

SSE_JSON_DESCRIPTORS: Mapping[str, Descriptor] = {
    "PluginInventoryResultDTO": service_plugin_pb2.DESCRIPTOR.message_types_by_name["PluginInventoryResultDTO"],
    "ChannelSnapshotDTO": channels_pb2.DESCRIPTOR.message_types_by_name["ChannelSnapshotDTO"],
    "UserQuestionSummaryDTO": public_pb2.DESCRIPTOR.message_types_by_name["UserQuestionSummaryDTO"],
    "ThreadNoticeState": public_pb2.DESCRIPTOR.message_types_by_name["ThreadNoticeState"],
    "ThreadCompactionStatusDTO": public_pb2.DESCRIPTOR.message_types_by_name["ThreadCompactionStatusDTO"],
    "PluginCommandSnapshotDTO": plugin_commands_pb2.DESCRIPTOR.message_types_by_name["PluginCommandSnapshotDTO"],
    "PluginRuntimeStatusDTO": service_plugin_pb2.DESCRIPTOR.message_types_by_name["PluginRuntimeStatusDTO"],
    "ConfigEventDTO": public_pb2.DESCRIPTOR.message_types_by_name["ConfigEventDTO"],
    "FederatedSearchEventDTO": search_public_pb2.DESCRIPTOR.message_types_by_name["FederatedSearchEventDTO"],
    "SessionDirectoryChangeDTO": public_pb2.DESCRIPTOR.message_types_by_name["SessionDirectoryChangeDTO"],
    "WorkspaceResourceChangesDTO": public_pb2.DESCRIPTOR.message_types_by_name["WorkspaceResourceChangesDTO"],
    "NavigationSnapshotDTO": public_pb2.DESCRIPTOR.message_types_by_name["NavigationSnapshotDTO"],
    "TraceEventDTO": trace_pb2.DESCRIPTOR.message_types_by_name["TraceEvent"],
    "WorkspaceFileChangeBatchDTO": file_events_pb2.DESCRIPTOR.message_types_by_name["WorkspaceFileChangeBatch"],
    "SseErrorDTO": file_events_pb2.DESCRIPTOR.message_types_by_name["SseError"],
    "PersistentTaskListDTO": public_pb2.DESCRIPTOR.message_types_by_name["PersistentTaskListDTO"],
    "PersistentTaskChangedDTO": public_pb2.DESCRIPTOR.message_types_by_name["PersistentTaskChangedDTO"],
    **{name: public_pb2.DESCRIPTOR.message_types_by_name[name] for name in (
        "ThreadExecutionControlDTO", "PendingRequestListDTO",
        "McpServerListResponseDTO", "McpConnectionOperationListResponseDTO", "McpConnectionOperationResponseDTO",
        "NodeDebugStateDTO", "ToolTestRunDTO",
    )},
    **{name: gateway_public_pb2.DESCRIPTOR.message_types_by_name[name] for name in ("ClientActionReadyDTO", "ClientActionRequestDTO")},
    "GatewayDiagnosticHistoryDTO": gateway_public_pb2.DESCRIPTOR.message_types_by_name["GatewayDiagnosticHistoryDTO"],
    "GatewayDiagnosticLogDTO": gateway_public_pb2.DESCRIPTOR.message_types_by_name["GatewayDiagnosticLogDTO"],
    "GatewayManagementDirectoryDTO": gateway_public_pb2.DESCRIPTOR.message_types_by_name["GatewayManagementDirectoryDTO"],
    "GatewayUserDataStatusDTO": gateway_public_pb2.DESCRIPTOR.message_types_by_name["GatewayUserDataStatusDTO"],
    "GatewayWorkspaceListDTO": gateway_public_pb2.DESCRIPTOR.message_types_by_name["GatewayWorkspaceListDTO"],
    "GatewayConfigEventDTO": gateway_public_pb2.DESCRIPTOR.message_types_by_name["GatewayConfigEventDTO"],
}

_SSE_DESCRIPTORS: Mapping[str, Descriptor] = {
    **SSE_JSON_DESCRIPTORS,
    "PluginCommandEventDTO": plugin_commands_pb2.DESCRIPTOR.message_types_by_name["PluginCommandEventDTO"],
}


def protobuf_message_name_for_model(model_name: str) -> str | None:
    descriptor = _SSE_DESCRIPTORS.get(model_name)
    return descriptor.full_name if descriptor is not None else None


def _runtime_service_projection(schema: JsonSchemaValue, message: Descriptor) -> JsonSchemaValue | None:
    """运行描述省略 wire 中的可选展示字段，路由仍按原字段逐项核对。"""
    if (message.full_name != "backyard.gateway.v2.PluginServiceContribution"
            or schema.get("title") != PluginServiceDescriptor.__name__):
        return schema
    ui = message.fields_by_name.get("ui")
    if ui is None or not ui.has_presence:
        raise ValueError("运行服务投影要求 wire 的 ui 为可选字段")
    assert_public_schema(schema, message,
        root_fields={name: field for name, field in message.fields_by_name.items() if name not in {"ui", "observations"}})
    return None


def _assert_http_schemas(
    document: JsonSchemaValue, descriptors: Mapping[str, str], pool: DescriptorPool | None,
    *, message_adapter: Callable[[JsonSchemaValue, Descriptor], JsonSchemaValue | None] | None = None,
) -> None:
    """两类服务共用同一结构检查，嵌套字段仍由 descriptor 递归推导。"""
    components = document["components"]
    schemas = components["schemas"]
    # 先核对全部根，避免较早的嵌套引用将缺失模型误报成 KeyError。
    for name in descriptors:
        if name not in schemas:
            raise ValueError(f"公开 HTTP 结构未被导出: {name}")
    descriptor_pool = pool if pool is not None else Default()
    for name, message_name in descriptors.items():
        descriptor = descriptor_pool.FindMessageTypeByName(message_name)
        assert_public_schema({**schemas[name], "components": components}, descriptor, message_adapter=message_adapter)


def assert_gateway_http_schemas(document: JsonSchemaValue, pool: DescriptorPool | None = None) -> None:
    """核对 Gateway 控制面公开结构，保留原生目录输入及 URI 业务校验。"""
    _assert_http_schemas(document, GATEWAY_HTTP_JSON_DESCRIPTORS, pool, message_adapter=_runtime_service_projection)
    descriptor_pool = pool if pool is not None else Default()
    for name in channels_pb2.DESCRIPTOR.message_types_by_name:
        model = getattr(channel_schemas, name)
        message = descriptor_pool.FindMessageTypeByName(f"backyard.gateway.v2.{name}")
        assert_public_schema(model.model_json_schema(), message, message_adapter=_runtime_service_projection)
    for model in (
        PluginExtensionRequirement, PluginServiceContribution, PluginServiceDescriptor, PluginRuntimeIdentity,
        PluginToolBinding, PluginSkillContribution,
        PluginCommandContribution, PluginCommandDescriptor, PluginMenuContribution, PluginKeybindingContribution,
        PluginDebuggerContribution, PluginChannelContribution, PluginContributions,
        ServicePluginManifest, PluginPackageManifest, PluginBinding, PluginInstanceStatus, PluginTarget,
        ReverseDesktopChannelDTO, ReverseDesktopDirectoryDTO, ReverseDesktopBindingDTO,
        InstallPluginRequest, PluginUninstallRequest, RestartPluginRequest,
        PluginPrivateInputReference, PluginPrivateInputWriteRequest,
        PluginConfigurationFieldsRequest, PluginConfigurationSchemasRequest, PluginConfigurationSchemaDTO, PluginConfigurationSchemasDTO,
        PluginInstanceView, InstalledPluginPackageDTO, PluginSourceStatusDTO, PluginInventoryResultDTO,
        PluginShareSelection, PluginShareCatalogRequest, PluginShareCatalogDTO, PluginShareTemplateDTO,
        PluginSourceConfig, PluginSourceArtifact, PluginSourceCatalogRequest, PluginSourceCatalogDTO,
        FrozenPluginInstallArtifact, PluginInstallOperationRequest, PluginInstallOperationDTO,
        PluginSlotStatusDTO, PluginRuntimeStatusDTO, PluginShutdownDTO, PluginUninstallResultDTO,
        WorkspacePluginConfigurationDTO,
        PluginCommandCallRequest, PluginCommandCancelRequest, PluginCommandCancelDTO,
        PluginCommandInstanceRequest, PluginCommandRegistration, PluginCommandRegistrationsDTO,
        PluginCommandEventDTO,
        PluginContributionTarget, PluginCommandPublication, PluginCommandSnapshotDTO,
    ):
        message = descriptor_pool.FindMessageTypeByName(f"backyard.gateway.v2.{model.__name__}")
        assert_public_schema(model.model_json_schema(), message, message_adapter=_runtime_service_projection)
    name = "GatewayRuntimeGroupRequest"
    components = document["components"]
    schemas = components["schemas"]
    if name not in schemas:
        raise ValueError(f"公开 HTTP 结构未被导出: {name}")
    descriptor = gateway_public_pb2.DESCRIPTOR.message_types_by_name[name]
    if pool is not None:
        descriptor = pool.FindMessageTypeByName(descriptor.full_name)
    # HTTP 的可空数组保留原外形；仅在此投影到保留 presence 的 proto 包装消息。
    # 不忽略根或包装消息的成员，其余字段仍由 descriptor 递归核对。
    properties = {
        field: {"type": "object", "properties": {"workspace_ids": value}}
        if field == "desired_workspace_ids" else value
        for field, value in schemas[name]["properties"].items()
    }
    assert_public_schema({**schemas[name], "properties": properties, "components": components}, descriptor)


def assert_public_http_schemas(document: JsonSchemaValue, pool: DescriptorPool | None = None) -> None:
    """核对真实 OpenAPI 组件，保留原模型的业务约束和 HTTP 外形。"""
    _assert_http_schemas(document, HTTP_JSON_DESCRIPTORS, pool)
    components = document["components"]
    schemas = components["schemas"]
    _assert_message_stream_snapshot(schemas, components, pool)
    # Thread 的三个动作模型共用一份协议，逐分支核对类型，合并核对字段覆盖。
    control = document["paths"]["/api/v1/workspaces/{workspace_id}/jobs/control"]["post"]
    control_schema = control["requestBody"]["content"]["application/json"]["schema"]
    control_descriptor = public_pb2.ThreadExecutionControlRequest.DESCRIPTOR
    if pool is not None:
        control_descriptor = pool.FindMessageTypeByName(control_descriptor.full_name)
    assert_public_schema({**control_schema, "components": components}, control_descriptor)
    # REST 的 action + params 是既有业务外形；只在此把外形投影到 proto oneof，
    # 动作成员、公共字段及嵌套参数仍由本次 descriptor 推导，不另维护字段表。
    descriptor = public_pb2.DESCRIPTOR.message_types_by_name["NodeDebugActionRequest"]
    if pool is not None:
        descriptor = pool.FindMessageTypeByName(descriptor.full_name)
    actions = {field.name for field in descriptor.oneofs_by_name["action"].fields}
    common = set(descriptor.fields_by_name) - actions
    action_operation = document["paths"]["/api/v1/workspaces/{workspace_id}/debug/node/action"]["post"]
    action_schema = action_operation["requestBody"]["content"]["application/json"]["schema"]
    discriminator = action_schema["discriminator"]
    mapping = discriminator["mapping"]
    if discriminator["propertyName"] != "action" or mapping.keys() != actions:
        raise ValueError("Node Debug HTTP 动作与 proto oneof 成员不一致")
    if {branch["$ref"] for branch in action_schema["oneOf"]} != set(mapping.values()):
        raise ValueError("Node Debug HTTP 动作分支与 discriminator 不一致")
    branches = []
    for action, reference in mapping.items():
        properties = schemas[reference.rsplit("/", 1)[1]]["properties"]
        if set(properties) != common | {"action", "params"}:
            raise ValueError(f"Node Debug HTTP 动作字段与 proto 不一致: {action}")
        declared = properties["action"]
        labels = declared.get("enum", [declared["const"]] if "const" in declared else [])
        if set(labels) != {name for name, target in mapping.items() if target == reference}:
            raise ValueError(f"Node Debug HTTP 动作标签与 discriminator 不一致: {action}")
        branches.append({"type": "object", "properties": {
            **{name: properties[name] for name in common}, action: properties["params"],
        }})
    assert_public_schema({"oneOf": branches, "components": components}, descriptor)


def _assert_message_stream_snapshot(
    schemas: JsonSchemaValue, components: JsonSchemaValue, pool: DescriptorPool | None,
) -> None:
    """HTTP 根展平事件定位字段，并把旧 wire 中断别名对应到现行嵌套字段。"""
    name = "MessageStreamSnapshotDTO"
    if name not in schemas:
        raise ValueError(f"公开 HTTP 结构未被导出: {name}")
    snapshot = message_stream_pb2.DESCRIPTOR.message_types_by_name["StreamSnapshot"]
    event = message_stream_pb2.DESCRIPTOR.message_types_by_name["MessageStreamEvent"]
    if pool is not None:
        snapshot = pool.FindMessageTypeByName(snapshot.full_name)
        event = pool.FindMessageTypeByName(event.full_name)
    fields = dict(snapshot.fields_by_name)
    fields.update({
        field: event.fields_by_name[field]
        for field in ("session_id", "thread_id", "turn_id", "turn_stream_id")
    })
    # 不跳过旧 wire 字段；从同一公开中断对象取外形，仍核其真实 descriptor 类型。
    interrupt = schemas["MessageStreamInterruptStateDTO"]["properties"]
    aliases = {"interrupt_request_id": "request_id", "interrupt_status": "status"}
    if set(aliases) & schemas[name]["properties"].keys():
        raise ValueError("消息流 HTTP 根不接受 wire 中断别名，必须使用 interrupt_state")
    properties = {
        **schemas[name]["properties"],
        **{wire: interrupt[public] for wire, public in aliases.items()},
    }
    assert_public_schema(
        {**schemas[name], "properties": properties, "components": components},
        snapshot, root_fields=fields,
    )
