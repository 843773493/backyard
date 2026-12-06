// 该文件是前端业务类型适配层，封装后端实际返回结构。
// 本目录业务代码统一从这里导入类型；后端 DTO 直接别名到生成文件，避免手写协议漂移。
import type {
  SessionGoalDTO as ProtocolSessionGoalDTO,
  SessionGoalSnapshotDTO as ProtocolSessionGoalSnapshotDTO,
  SessionGoalOperationResultDTO as ProtocolSessionGoalOperationResultDTO,
  WorkspaceResourceDTO,
  SessionCatalogNodeDTO,
  SessionCatalogPageDTO,
  SessionCatalogBreadcrumbDTO,
  SessionCatalogSearchResultDTO,
  SessionCatalogSearchResultsDTO,
  SessionCatalogExportDTO,
  ThreadExecutionControlDTO as ProtocolThreadExecutionControlDTO,
} from "./protocol_generated/boxteam/workspace/v2/public";
import type { ConfigSourceDTO, ConfigSourcesDTO, Session, SessionResource } from "./protocol";

export type {
  LLMRequestLogSummaryDTO,
} from "./protocol_generated/boxteam/workspace/v2/public";

export type ThreadExecutionControlDTO = Omit<ProtocolThreadExecutionControlDTO, "job_id" | "execution_id" | "state"> & {
  job_id: string | null;
  execution_id: string | null;
  state: "idle" | "running" | "pausing" | "paused";
};

export type {
  ExecutionSteerRequest,
  ToolApproval,
  ToolApprovalAction,
  ToolApprovalDecision,
  ToolApprovalDecisionType,
  ToolApprovalSubmitRequest,
  ToolApprovalCommand,
  Agent,
  ModelReference,
  ConfiguredModel,
  ModelPlan,
  ModelPlans,
  AgentStateMessages,
  ConfigSourceDTO,
  ConfigSourcesDTO,
  ConfigSourceLayer,
  ControlAction,
  ControlScope,
  ChildThreadStatus,
  ChildThreadList,
  ChildThreadSummary,
  ExtensionCatalogBindingAudit,
  DeleteSessionResult,
  Job,
  JobControlRequest,
  JobControlResponse,
  JobDispatchSnapshot,
  JobStatus,
  LLMRequestLogRecordDTO,
  Message,
  MessageCreateRequest,
  MessageReplayAccepted,
  MessageReplayRequest,
  MessageRunAccepted,
  ComposerDelivery,
  ComposerInputAccepted,
  MessageRunRequest,
  PendingRequest,
  PendingRequestList,
  PendingRequestPolicyUpdateRequest,
  RunMode,
  RunOptions,
  Session,
  SessionMainThread,
  SessionSkillUntrackResult,
  SessionCompactResult,
  SessionForkRequest,
  SessionForkResult,
  SessionForkOrigin,
  SessionForkSourcePoint,
  SessionForkMode,
  SessionForkCreationKind,
  SessionForkResourceAction,
  SessionForkResourceChoice,
  SessionForkOwnerReference,
  SessionInformationSnapshot,
  InternalDisplayProvenance,
  InternalExecutionDisplayItem,
  InternalExecutionHistory,
  InternalExecutionStatus,
  SessionResource,
  SessionResourceControlResult,
  SessionResourceList,
  ThreadSelectionDTO,
  ThreadSelectionUpdateRequest,
  SessionTurnBootstrap,
  StaleTurnCursorError,
  StaleTurnReferenceError,
  TurnActivityStats,
  TurnAttachment,
  TurnDetail,
  TurnDetailBatch,
  TurnDetailBatchRequest,
  TurnHistoryLoadRequest,
  TurnHistoryPage,
  TurnJobSummary,
  TurnPage,
  TurnResponseItem,
  TurnResponseSource,
  TurnSummary,
  TurnThinkingBlock,
  TurnUserMessage,
  TurnUserMessageSummary,
  FileTreeShortcut,
  FileTreeShortcutRequest,
  SessionFileTreeSettings,
  WorkspaceFileContent,
  WorkspaceDirectoryKey,
  WorkspaceDirectoryRevision,
  WorkspaceFileMutationIntent,
  WorkspaceFileOperationReceipt,
  WorkspaceFileOperationStatus,
  WorkspaceFileCopyRequest,
  WorkspaceFileCreateRequest,
  WorkspaceFileList,
  WorkspaceFileNode,
  WorkspaceFilePasteRequest,
  WorkspaceFileReveal,
  WorkspaceFileStreamBatch,
  WorkspaceFileStreamChange,
  WorkspaceFileUpdateRequest,
  WorkspaceFileWatchRequest,
  WorkspaceInfo,
  NodeDebugAction,
  NodeDebugActionCommand,
  NodeDebugActionRequest,
  NodeDebugActionRecord,
  NodeDebugBreakpoint,
  NodeDebugBreakpointRequest,
  NodeDebugCapabilities,
  NodeDebugConfiguration,
  NodeDebugConfigurationActivateRequest,
  NodeDebugConfigurationCopyRequest,
  NodeDebugConfigurationCreateRequest,
  NodeDebugConfigurationImportRequest,
  NodeDebugConfigurationSummary,
  NodeDebugConfigurationUpdateRequest,
  NodeDebugEvaluation,
  NodeDebugLaunchProfile,
  NodeDebugStackFrame,
  NodeDebugStartRequest,
  NodeDebugState,
} from "./protocol";
export type {
  NodeDebugVariableDTO as NodeDebugVariable,
} from "./protocol_generated/boxteam/workspace/v2/public";
export type { AttachmentRef } from "./protocol";
export type QueueDispatchPolicy =
  | "after_execution"

  | "after_execution_interrupt";

export type SessionGoalStatus =
  | "active"
  | "paused"
  | "blocked"
  | "usage_limited"
  | "budget_limited"
  | "complete";

export type SessionGoal = Omit<ProtocolSessionGoalDTO,
  "status" | "token_budget" | "tokens_used" | "time_used_seconds" | "revision" | "created_at" | "updated_at"> & {
  status: SessionGoalStatus;
  token_budget: number | null;
  tokens_used: number;
  time_used_seconds: number;
  revision: number;
  created_at: string;
  updated_at: string;
};
export type SessionGoalSnapshotDTO = Omit<ProtocolSessionGoalSnapshotDTO, "goal"> & { goal?: SessionGoal | null };
export type SessionGoalOperationResultDTO = Omit<ProtocolSessionGoalOperationResultDTO, "goal"> & { goal?: SessionGoal | null };

export type SessionGoalUpdateRequest = {
  objective?: string;
  status?: SessionGoalStatus;
  token_budget?: number | null;
  replace?: boolean;
  expected_control_revision?: number;
};

export type SessionGoalWriteRequest = SessionGoalUpdateRequest & {
  operation_id: string;
  expected_control_revision: number;
};
export type {
  MessageDTO,
  SessionInformationSnapshotDTO,
  SessionDTO,
  SessionResourceDTO,
  SessionResourceListDTO,
  SessionResourceControlResultDTO,
  TurnDetailBatchDTO,
  TurnDetailDTO,
  TurnHistoryPageDTO,
  TurnPageDTO,
  TurnSummaryDTO,
  WorkspaceFileListDTO,
  WorkspaceFileNodeDTO,
} from "./protocol";
import type { TraceEventDTO } from "../protocol/jsonTypes";
import type {
  LLMRequestLogRecordDTO,
  SessionChangesSummaryDTO,
  SessionChangesetDTO,
  SessionChangesetListDTO,
  SessionChangesetListItemDTO,
  SessionFileChangeDTO,
  SessionFileReviewResultDTO,
} from "./protocol_generated/boxteam/workspace/v2/public";
import type {
  AddLocalWorkspaceRequest as GeneratedAddLocalWorkspaceRequest,
  AddRemoteGatewayRequest as GeneratedAddRemoteGatewayRequest,
  CreateFederationManagedWorkspaceRequest as GeneratedCreateFederationManagedWorkspaceRequest,
  CreateGatewayManagedWorkspaceRequest as GeneratedCreateGatewayManagedWorkspaceRequest,
  DevelopmentRuntimeRestartDTO,
  GatewayConfigReloadStatusDTO,
  GatewayConfigSourceDTO,
  GatewayConfigSourcesDTO,
  GatewayDiagnosticLogDTO,
  GatewayDiagnosticWorkspaceDTO,
  GatewayDiagnosticsDTO,
  GatewayDirectoryEntryDTO,
  GatewayDirectoryListDTO,
  GatewayHealthDTO,
  GatewayInboundAccessListDTO,
  GatewayInboundPeerDTO,
  GatewayInboundWorkspaceDTO,
  GatewayManagedWorkspaceDTO,
  GatewayManagedWorkspaceListDTO,
  GatewayRemoteConnectionSummaryDTO,
  GatewayRuntimeBlockerDTO,
  GatewayRuntimeRestartResultDTO,
  GatewayRuntimeStateResultDTO,
  GatewayServiceStatusDTO,
  GatewayUIAssetDTO,
  GatewayUIAssetListDTO,
  GatewayWorkspaceDTO,
  GatewayWorkspaceListDTO,
  PortForwardDTO,
  PortForwardListDTO,
  ReorderGatewayWorkspacesRequest as GeneratedReorderGatewayWorkspacesRequest,
  SshConnectionOptionDTO,
  SshConnectionOptionListDTO,
  UpdateGatewayWorkspaceRequest as GeneratedUpdateGatewayWorkspaceRequest,
  WebUIGatewayConsoleSettingsDTO,
  WebUILayoutSettingsDTO,
  WebUIMainAreaRatiosDTO,
  WebUISessionSidebarSettingsDTO,
  WebUISettingsDTO,
  WebUISettingsUpdateDTO,
  WebUIWorkspaceBottomPanelSettingsDTO,
  WebUIWorkspaceFileTreeSettingsDTO,
} from "./gatewayProtocol";
export type { ActivateGatewayWorkspaceResultDTO, GatewayClientRecoveryDTO } from "./gatewayProtocol";
import type {
  GatewayResourceDTO,
  GatewayResourceListDTO,
  GatewayResourceScopeErrorDTO,
  WorkspaceNavigationNodeDTO,
  WorkspaceFolderCreateRequest as GeneratedWorkspaceFolderCreateRequest,
  WorkspaceNavigationNodeUpdateRequest as GeneratedWorkspaceNavigationNodeUpdateRequest,
  WorkspaceNavigationPlacementRequest as GeneratedWorkspaceNavigationPlacementRequest,
  WorkspaceNavigationTreeDTO,
} from "./gatewayProtocol";
export type { TraceEventDTO as SessionStreamEvent } from "../protocol/jsonTypes";
// Session SSE 已切换到 Protobuf adapter；旧 JSON DTO 仅作为业务兼容返回类型保留。

export type LLMRequestLogRecord = Omit<
  LLMRequestLogRecordDTO,
  "request" | "response" | "upstream"
> & {
  request: Record<string, unknown>;
  response: Record<string, unknown>;
  upstream: Record<string, unknown>;
};

type TraceRaw = NonNullable<TraceEventDTO["raw"]> & {
  part_id?: string | null;
  payload?: Record<string, unknown>;
  session_id?: string;
  agent_id?: string | null;
  step_id?: string | null;
};

export interface TraceEvent
  extends Omit<TraceEventDTO, "session_id" | "phase" | "title" | "content" | "raw"> {
  session_id: string;
  phase?: TraceEventDTO["phase"];
  title?: string;
  content?: string;
  agent_id?: string | null;
  payload?: Record<string, unknown>;
  raw?: TraceRaw;
}

export type SessionChangesSummary = Required<SessionChangesSummaryDTO>;

export type SessionChangesetKind = "all" | "turn";
export type SessionFileChangeKind = "create" | "edit" | "delete";

export type SessionChangesetListItem = Omit<
  SessionChangesetListItemDTO,
  "is_default" | "summary"
> & {
  is_default: boolean;
  summary: SessionChangesSummary;
};

export type SessionChangesetList = Omit<SessionChangesetListDTO, "items"> & {
  items: SessionChangesetListItem[];
};

export type SessionFileChange = Omit<
  SessionFileChangeDTO,
  "additions" | "deletions" | "reviewed" | "tool_call_ids" | "turn_ids"
> & {
  kind: SessionFileChangeKind;
  additions: number;
  deletions: number;
  reviewed: boolean;
  tool_call_ids: string[];
  turn_ids: string[];
};

export type SessionChangeset = Omit<
  SessionChangesetDTO,
  "status" | "summary" | "files"
> & {
  change_kind: SessionChangesetKind;
  status: "ready";
  summary: SessionChangesSummary;
  files: SessionFileChange[];
};

export type SessionFileReviewResult = SessionFileReviewResultDTO;

export interface APIResponse<T> {
  code: number;
  message: string;
  data: T | null;
  request_id: string;
}

export interface CursorPage<T> {
  items: T[];
  next_cursor?: string | null;
  has_more?: boolean;
}

export interface SessionActivity {
  event_seq: number;
  event_id: string;
  session_id: string;
  status: "completed" | "failed" | "cancelled" | string;
  summary: string;
  occurred_at: string;
}

type DeepRequired<T> = T extends null
  ? null
  : T extends readonly (infer Item)[]
    ? DeepRequired<Item>[]
    : T extends object
      ? { [Key in keyof T]-?: DeepRequired<Exclude<T[Key], undefined>> }
      : T;

export type AddLocalWorkspaceRequest = GeneratedAddLocalWorkspaceRequest;
export type AddRemoteGatewayRequest = GeneratedAddRemoteGatewayRequest;
export type CreateFederationManagedWorkspaceRequest =
  GeneratedCreateFederationManagedWorkspaceRequest;
export type WorkspaceFolderCreateRequest = GeneratedWorkspaceFolderCreateRequest;
export type WorkspaceNavigationNodeUpdateRequest =
  GeneratedWorkspaceNavigationNodeUpdateRequest;
export type WorkspaceNavigationPlacementRequest =
  GeneratedWorkspaceNavigationPlacementRequest;

export type GatewayWorkspace = Omit<Required<GatewayWorkspaceDTO>, "backend_id" | "backend_generation" | "parent_workspace" | "runtime_action" | "config_reload" | "connection_error"> & {
  backend_id?: GatewayWorkspaceDTO["backend_id"];
  backend_generation?: string | null;
  parent_workspace?: GatewayWorkspaceDTO["parent_workspace"];
  runtime_action?: GatewayWorkspaceDTO["runtime_action"];
  config_reload?: GatewayConfigReloadStatus;
  connection_error?: string | null;
};
export type GatewayConfigReloadStatus = GatewayConfigReloadStatusDTO & Required<
  Pick<GatewayConfigReloadStatusDTO, "available" | "restart_required">
>;
export type GatewayConfigSource = GatewayConfigSourceDTO;
export type GatewayConfigSources = GatewayConfigSourcesDTO;
export type WorkspaceConfigSource = ConfigSourceDTO;
export type WorkspaceConfigSources = ConfigSourcesDTO;
export type GatewayRemoteConnectionSummary = GatewayRemoteConnectionSummaryDTO;
export type GatewayServiceStatus = GatewayServiceStatusDTO;
export type GatewayWorkspaceList = Omit<
  Required<GatewayWorkspaceListDTO>,
  "items"
> & {
  items: GatewayWorkspace[];
};

export type GatewayResourceScopeError = GatewayResourceScopeErrorDTO;
export type GatewayResourceItem = Omit<GatewayResourceDTO, "resource"> & {
  resource: WorkspaceResourceDTO;
};
export type GatewayResourceList = Omit<GatewayResourceListDTO, "items" | "errors"> & {
  items: GatewayResourceItem[];
  errors: GatewayResourceScopeError[];
};
export type GatewayDiagnosticLog = DeepRequired<GatewayDiagnosticLogDTO>;
export type GatewayDiagnosticWorkspace = DeepRequired<GatewayDiagnosticWorkspaceDTO>;
export type GatewayDiagnostics = DeepRequired<GatewayDiagnosticsDTO>;

export type GatewayPortForwardProtocol = PortForwardDTO["protocol"];
export type GatewayPortForwardStatus = PortForwardDTO["status"];
export type GatewayPortForward = PortForwardDTO;
export type GatewayPortForwardList = PortForwardListDTO;
export type CreateGatewayPortForwardRequest = import("./gatewayProtocol").CreatePortForwardRequest;


export type GatewayManagedWorkspace = Required<GatewayManagedWorkspaceDTO>;
export type GatewayManagedWorkspaceList = Omit<
  Required<GatewayManagedWorkspaceListDTO>,
  "gateway_connection_id" | "items"
> & {
  gateway_connection_id?: string | null;
  items: GatewayManagedWorkspace[];
};
export type AddManagedGatewayWorkspaceRequest =
  GeneratedCreateGatewayManagedWorkspaceRequest;
export type GatewayInboundPeer = Required<GatewayInboundPeerDTO>;
export type GatewayInboundWorkspace = Required<GatewayInboundWorkspaceDTO>;
export type GatewayInboundAccessList = Omit<
  Required<GatewayInboundAccessListDTO>,
  "peers" | "items"
> & {
  peers: GatewayInboundPeer[];
  items: GatewayInboundWorkspace[];
};

export interface GatewayDeviceConnection {
  connection_id: string;
  device_name: string;
  status: "authorized" | "expired";
  credential_expires_at: string;
}

export interface GatewayDeviceConnectionList {
  items: GatewayDeviceConnection[];
}

export interface GatewayDeviceAccessAddress {
  url: string;
  label: string;
  is_loopback: boolean;
}

export interface GatewayDeviceAccessAddressList {
  items: GatewayDeviceAccessAddress[];
}

export interface GatewayDeviceConnectionInfo {
  gateway_url: string;
  federation_token: string;
  request_header: string;
  manifest_url: string;
  workspaces_url: string;
}

export interface CreatedGatewayDeviceConnection {
  connection: GatewayDeviceConnection;
  connection_info: GatewayDeviceConnectionInfo;
}

export interface GatewayRuntimeGroupRequest {
  expected_backend_generation: string;
  expected_workspace_ids: string[];
  desired_workspace_ids?: string[];
}

export type GatewayRuntimeBlocker = Required<GatewayRuntimeBlockerDTO>;
export type GatewayRuntimeRestartResult = Omit<
  Required<GatewayRuntimeRestartResultDTO>,
  "blockers" | "workspaces"
> & {
  blockers: GatewayRuntimeBlocker[];
  workspaces: GatewayWorkspaceList;
};
export type GatewayRuntimeStateResult = Omit<
  Required<GatewayRuntimeStateResultDTO>,
  "blockers" | "workspaces"
> & {
  blockers: GatewayRuntimeBlocker[];
  workspaces: GatewayWorkspaceList;
};
export type GatewayHealth = GatewayHealthDTO;
export type DevelopmentRuntimeRestartResult = DevelopmentRuntimeRestartDTO;

interface AddRemoteGatewayConnectionRequestBase {
  name?: string | null;
  remote_gateway_port: number;
}

export interface AddRemoteGatewayConnectionFromConnectionRequest
  extends AddRemoteGatewayConnectionRequestBase {
  connection_id: string;
}

export interface AddRemoteGatewayConnectionFromConfigRequest
  extends AddRemoteGatewayConnectionRequestBase {
  ssh_config_host: string;
}

export interface AddRemoteGatewayConnectionManualRequest
  extends AddRemoteGatewayConnectionRequestBase {
  host: string;
  port: number;
  username: string;
  private_key_path: string;
}

export type AddRemoteGatewayConnectionRequest =
  | AddRemoteGatewayConnectionFromConnectionRequest
  | AddRemoteGatewayConnectionFromConfigRequest
  | AddRemoteGatewayConnectionManualRequest;

export type UpdateGatewayWorkspaceRequest = GeneratedUpdateGatewayWorkspaceRequest;
export type ReorderGatewayWorkspacesRequest = GeneratedReorderGatewayWorkspacesRequest;

export type WebUiMainAreaRatios = DeepRequired<WebUIMainAreaRatiosDTO>;

export type WebUiBottomPanelTab = NonNullable<WebUIWorkspaceBottomPanelSettingsDTO["tab"]>;


export type WebUiWorkspaceBottomPanelSettings =
  WebUIWorkspaceBottomPanelSettingsDTO;

export type WebUiLayoutSettings = Omit<
  WebUILayoutSettingsDTO,
  "auxiliary_tab_order" | "main_area_ratios" | "workspace_preview_file_paths"
> & {
  main_area_ratios?: WebUiMainAreaRatios | null;
  auxiliary_tab_order?: Array<
    "changes" | "files" | "goal" | "resources" | "debug"
  > | null;
  workspace_preview_file_paths?: string[] | null;
};

export type WebUiSessionSidebarSettings =
  DeepRequired<WebUISessionSidebarSettingsDTO>;

export type WebUiWorkspaceFileTreeSettings =
  DeepRequired<WebUIWorkspaceFileTreeSettingsDTO>;

export type WebUiGatewayConsoleSettings = WebUIGatewayConsoleSettingsDTO;

export type GatewayUiAsset = DeepRequired<GatewayUIAssetDTO>;
export type GatewayUiAssetList = Omit<
  DeepRequired<GatewayUIAssetListDTO>,
  "items"
> & {
  items: GatewayUiAsset[];
};

export type WebUiSettings = Omit<
  DeepRequired<WebUISettingsDTO>,
  "layout" | "session_sidebar" | "workspace_file_tree" | "gateway_console"
> & {
  layout: WebUiLayoutSettings;
  session_sidebar: WebUiSessionSidebarSettings;
  workspace_file_tree: WebUiWorkspaceFileTreeSettings;
  gateway_console: WebUiGatewayConsoleSettings;
};

export type WebUiSettingsUpdate = Omit<
  WebUISettingsUpdateDTO,
  "layout" | "session_sidebar" | "workspace_file_tree" | "gateway_console"
> & {
  layout?: WebUiLayoutSettings | null;
  session_sidebar?: Partial<WebUiSessionSidebarSettings> | null;
  workspace_file_tree?: Partial<WebUiWorkspaceFileTreeSettings> | null;
  gateway_console?: Partial<WebUiGatewayConsoleSettings> | null;
};

export type GatewayDirectoryEntry = Required<GatewayDirectoryEntryDTO>;

export type GatewayDirectoryList = Omit<
  Required<GatewayDirectoryListDTO>,
  "parent_path" | "display_path" | "missing"
> & {
  parent_path?: string | null;
  display_path?: string | null;
  missing?: GatewayDirectoryListDTO["missing"] | null;
};

export type WorkspaceNavigationNode = DeepRequired<WorkspaceNavigationNodeDTO>;

export type WorkspaceNavigationTree = Omit<
  DeepRequired<WorkspaceNavigationTreeDTO>,
  "nodes"
> & {
  nodes: WorkspaceNavigationNode[];
};

// Proto presence 在现行 HTTP JSON 中允许省略或 null；枚举与 Session 的业务窄化仍留本层。
type CatalogJsonFields<T> = {
  [K in keyof T as undefined extends T[K] ? never : K]: T[K];
} & {
  [K in keyof T as undefined extends T[K] ? K : never]?: T[K] | null;
};

export type SessionCatalogNode = Omit<CatalogJsonFields<SessionCatalogNodeDTO>, "kind" | "state" | "session"> & {
  kind: "folder" | "session";
  state: "active" | "deleting";
  session?: Session | null;
};

export type SessionCatalogPage = Omit<CatalogJsonFields<SessionCatalogPageDTO>, "items"> & {
  items: SessionCatalogNode[];
};

export type SessionCatalogBreadcrumb = Omit<SessionCatalogBreadcrumbDTO, "items"> & {
  items: SessionCatalogNode[];
};

export type SessionCatalogSearchResult = Omit<SessionCatalogSearchResultDTO, "node" | "breadcrumb"> & {
  node: SessionCatalogNode;
  breadcrumb: SessionCatalogNode[];
};

export type SessionCatalogSearchResults = Omit<CatalogJsonFields<SessionCatalogSearchResultsDTO>, "items"> & {
  items: SessionCatalogSearchResult[];
};

export type SessionCatalogExport = Omit<SessionCatalogExportDTO, "items"> & {
  items: SessionCatalogNode[];
};

export type SshConnectionOption = SshConnectionOptionDTO;

export type SshConnectionOptionList = Omit<
  Required<SshConnectionOptionListDTO>,
  "items"
> & {
  items: SshConnectionOption[];
};

export type SessionResourceKind = SessionResource["kind"];
export type SessionResourceAction = SessionResource["available_actions"][number];

export type { SessionGenerationPreviewRequest, SessionGenerationPreviewDTO } from "./protocol";
