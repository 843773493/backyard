// Gateway JSON 类型适配层。
// 字段结构来自 gateway/v2/public.proto；这里补回 JSON API 的 null 约定和字符串枚举。
import type * as GatewayProtocol from "./protocol_generated/backyard/gateway/v2/public";
import type { ConfigSourceLayer } from "./protocol";

type OptionalFields<T> = T extends readonly (infer Item)[]
  ? OptionalFields<Item>[]
  : T extends object
    ? { [Key in keyof T]: undefined extends T[Key]
      ? OptionalFields<Exclude<T[Key], undefined>> | undefined
      : OptionalFields<T[Key]> }
    : T;

// HTTP 的显式 null 仅在具名边界补回，不复制公开字段及其值类型。
type NullableOptionalFields<T, Keys extends keyof T = keyof T> = {
  [Key in keyof T]: Key extends Keys
    ? undefined extends T[Key] ? T[Key] | null : T[Key]
    : T[Key];
};

export type ActivateGatewayWorkspaceResultDTO = Omit<OptionalFields<GatewayProtocol.ActivateGatewayWorkspaceResultDTO>, "active_workspace"> & {
  active_workspace: GatewayProtocol.GatewaySearchWorkspaceOwnerDTO;
};
export type AddLocalWorkspaceRequest = OptionalFields<GatewayProtocol.AddLocalWorkspaceRequest>;
export type AddRemoteGatewayRequest = OptionalFields<GatewayProtocol.AddRemoteGatewayRequest>;
export type CreateFederationManagedWorkspaceRequest = OptionalFields<GatewayProtocol.CreateFederationManagedWorkspaceRequest>;
export type CreateGatewayManagedWorkspaceRequest = Omit<
  OptionalFields<GatewayProtocol.CreateGatewayManagedWorkspaceRequest>,
  "name" | "gateway_connection_id"
> & {
  name?: string | null;
  gateway_connection_id?: string | null;
};
export type PortForwardEndpoint = Omit<OptionalFields<GatewayProtocol.PortForwardEndpoint>, "address"> & { address: string };
export type CreatePortForwardRequest = Omit<OptionalFields<GatewayProtocol.CreatePortForwardRequest>, "label" | "listener" | "destination" | "protocol"> & {
  listener: PortForwardEndpoint;
  destination: PortForwardEndpoint;
  protocol: "tcp" | "http" | "https";
  label?: string | null;
};
export type DevelopmentRuntimeRestartDTO = OptionalFields<GatewayProtocol.DevelopmentRuntimeRestartDTO>;
export type GatewayClientRecoveryDTO = NullableOptionalFields<OptionalFields<GatewayProtocol.GatewayClientRecoveryDTO>, "workspace_identity">;
export type GatewayConfigSourceDTO = Omit<
  OptionalFields<GatewayProtocol.GatewayConfigSourceDTO>,
  | "uri"
  | "layer"
  | "source_key"
  | "presence"
  | "layer_revision"
  | "layer_digest"
  | "source_generation"
> & {
  uri: string | null;
  layer: ConfigSourceLayer;
  source_key: string | null;
  presence: "present" | "absent";
  layer_revision: number | null;
  layer_digest: string | null;
  source_generation: number | null;
};
export type GatewayConfigSourcesDTO = Omit<
  OptionalFields<GatewayProtocol.GatewayConfigSourcesDTO>,
  "schema_uri" | "sources" | "policy_manifest"
> & {
  schema_uri: string | null;
  sources: GatewayConfigSourceDTO[];
  policy_manifest: Record<string, unknown>[];
};
export type GatewayDiagnosticLogDTO = OptionalFields<GatewayProtocol.GatewayDiagnosticLogDTO>;
export type GatewayDiagnosticWorkspaceDTO = OptionalFields<GatewayProtocol.GatewayDiagnosticWorkspaceDTO>;
type GatewayDiagnosticLogSinkDTO = Omit<OptionalFields<GatewayProtocol.GatewayDiagnosticLogSinkDTO>, "log_id"> & {
  log_id: string | null;
};
type GatewayDiagnosticLoggingStateDTO = Omit<OptionalFields<GatewayProtocol.GatewayDiagnosticLoggingStateDTO>, "applied_revision" | "log_sink"> & {
  applied_revision: string | null;
  log_sink: GatewayDiagnosticLogSinkDTO | null;
};
type GatewayDiagnosticProcessDTO = Omit<OptionalFields<GatewayProtocol.GatewayDiagnosticProcessDTO>, "state" | "error"> & {
  state: GatewayDiagnosticLoggingStateDTO | null;
  error: string | null;
};
type RuntimeProcessResourcesDTO = NullableOptionalFields<
  OptionalFields<GatewayProtocol.RuntimeProcessResources>,
  "rss_bytes" | "cpu_seconds" | "error"
>;
type RuntimeObservationStatusDTO = Omit<
  NullableOptionalFields<
    OptionalFields<GatewayProtocol.RuntimeObservationStatus>,
    "requests" | "collection_error"
  >,
  "processes"
> & {
  processes: RuntimeProcessResourcesDTO[];
};
type PluginRuntimeObservationDTO = Omit<
  NullableOptionalFields<OptionalFields<GatewayProtocol.PluginRuntimeObservationDTO>, "error">,
  "instance" | "observation"
> & {
  instance: NullableOptionalFields<
    OptionalFields<NonNullable<GatewayProtocol.PluginRuntimeObservationDTO["instance"]>>, "workspace_id"
  >;
  observation: RuntimeObservationStatusDTO | null;
};
export type GatewayDiagnosticsDTO = Omit<OptionalFields<GatewayProtocol.GatewayDiagnosticsDTO>, "processes" | "observation" | "plugin_observations"> & {
  processes: GatewayDiagnosticProcessDTO[];
  observation: RuntimeObservationStatusDTO | null;
  plugin_observations: PluginRuntimeObservationDTO[];
};
export type GatewayDirectoryEntryDTO = OptionalFields<GatewayProtocol.GatewayDirectoryEntryDTO>;
export type GatewayDirectoryListDTO = OptionalFields<GatewayProtocol.GatewayDirectoryListDTO>;
export type GatewayHealthDTO = OptionalFields<GatewayProtocol.GatewayHealthDTO>;
export type GatewayInboundAccessListDTO = OptionalFields<GatewayProtocol.GatewayInboundAccessListDTO>;
export type GatewayInboundPeerDTO = OptionalFields<GatewayProtocol.GatewayInboundPeerDTO>;
export type GatewayInboundWorkspaceDTO = OptionalFields<GatewayProtocol.GatewayInboundWorkspaceDTO>;
export type GatewayManagedWorkspaceDTO = OptionalFields<GatewayProtocol.GatewayManagedWorkspaceDTO>;
export type GatewayManagedWorkspaceListDTO = OptionalFields<GatewayProtocol.GatewayManagedWorkspaceListDTO>;
export type GatewayRemoteConnectionSummaryDTO = NullableOptionalFields<
  GatewayProtocol.GatewayRemoteConnectionSummaryDTO,
  "ssh_config_host" | "config_event_cursor" | "config_reload_state" | "candidate_ref"
>;
export type GatewayRuntimeBlockerDTO = OptionalFields<GatewayProtocol.GatewayRuntimeBlockerDTO>;
export type GatewayRuntimeRestartResultDTO = OptionalFields<GatewayProtocol.GatewayRuntimeRestartResultDTO>;
export type GatewayRuntimeStateResultDTO = OptionalFields<GatewayProtocol.GatewayRuntimeStateResultDTO>;
export type GatewayServiceStatusDTO = OptionalFields<GatewayProtocol.GatewayServiceStatusDTO>;
export type GatewayUIAssetDTO = OptionalFields<GatewayProtocol.GatewayUIAssetDTO>;
export type GatewayUIAssetListDTO = Omit<OptionalFields<GatewayProtocol.GatewayUIAssetListDTO>, "items"> & {
  items?: GatewayUIAssetDTO[];
};
export type GatewayWorkspaceDTO = Omit<OptionalFields<GatewayProtocol.GatewayWorkspaceDTO>, "backend_generation" | "parent_workspace" | "connection_kind" | "status" | "runtime_action" | "remote_gateways"> & {
  backend_generation?: string | null;
  parent_workspace?: GatewayProtocol.GatewaySearchWorkspaceOwnerDTO | null;
  connection_kind: "local" | "remote_gateway";
  status: "ready" | "offline";
  runtime_action: "start_managed_backend" | "safe_restart_managed_backend" | "force_restart_managed_backend" | "reconnect_remote_gateway" | "probe_external_backend";
  remote_gateways: GatewayRemoteConnectionSummaryDTO[];
};
export type GatewayWorkspaceListDTO = Omit<OptionalFields<GatewayProtocol.GatewayWorkspaceListDTO>, "active_workspace" | "items"> & {
  active_workspace: GatewayProtocol.GatewaySearchWorkspaceOwnerDTO | null;
  items: GatewayWorkspaceDTO[];
};

export type GatewayConfigReloadStatusDTO = Omit<
  NullableOptionalFields<GatewayProtocol.GatewayConfigReloadStatusDTO>, "reason" | "layer_digests"
> & {
  reason?: "invalid_config" | "restart_required" | "apply_failed" | "conflict" | "rejected" | "recovery_required" | null;
  layer_digests: Record<string, string | null>;
};
export type PortForwardDTO = Omit<OptionalFields<GatewayProtocol.PortForwardDTO>, "listener" | "destination" | "protocol" | "label" | "status" | "error" | "service_process" | "service_error"> & {
  listener: PortForwardEndpoint;
  destination: PortForwardEndpoint;
  protocol: "http" | "https" | "tcp";
  label: string | null;
  status: "starting" | "active" | "error" | "stopped";
  error: string | null;
  service_process?: GatewayProtocol.PortForwardProcessDTO | null;
  service_error?: "connection_refused" | "connection_timeout" | "connection_failed" | null;
};
export type PortForwardListDTO = Omit<GatewayProtocol.PortForwardListDTO, "items"> & { items: PortForwardDTO[] };
export type PortForwardHostsDTO = OptionalFields<GatewayProtocol.PortForwardHostsDTO>;
export type ReorderGatewayWorkspacesRequest = OptionalFields<GatewayProtocol.ReorderGatewayWorkspacesRequest>;
export type SshConnectionOptionDTO = OptionalFields<GatewayProtocol.SshConnectionOptionDTO>;
export type SshConnectionOptionListDTO = OptionalFields<GatewayProtocol.SshConnectionOptionListDTO>;
export type UpdateGatewayWorkspaceRequest = Omit<OptionalFields<GatewayProtocol.UpdateGatewayWorkspaceRequest>, "name" | "parent_workspace"> & {
  name?: string | null;
  parent_workspace?: GatewayProtocol.GatewaySearchWorkspaceOwnerDTO | null;
};
export type WebUIGatewayConsoleSettingsDTO = OptionalFields<GatewayProtocol.WebUIGatewayConsoleSettingsDTO>;
export type WebUIMainAreaRatiosDTO = OptionalFields<GatewayProtocol.WebUIMainAreaRatiosDTO>;
export type WebUIWorkspaceBottomPanelSettingsDTO = Omit<
  OptionalFields<GatewayProtocol.WebUIWorkspaceBottomPanelSettingsDTO>,
  "tab" | "terminal_id"
> & {
  tab?: "terminal" | "output" | "ports" | "persistent_tasks" | "mcp";
  terminal_id?: string | null;
};
export type WebUILayoutSettingsDTO = Omit<
  OptionalFields<GatewayProtocol.WebUILayoutSettingsDTO>,
  | "workbench_view"
  | "auxiliary_tab"
  | "auxiliary_tab_order"
  | "main_area_ratios"
  | "bottom_panel_by_workspace"
  | "workspace_preview_file_paths"
  | "workspace_preview_active_file_path"
  | "content_view"
  | "queue_dispatch_policy_default"
> & {
  workbench_view?: "sessions" | "gateway" | null;
  auxiliary_tab?: "changes" | "files" | "goal" | "resources" | "debug" | null;
  auxiliary_tab_order?: Array<"changes" | "files" | "goal" | "resources" | "debug"> | null;
  main_area_ratios?: WebUIMainAreaRatiosDTO | null;
  bottom_panel_by_workspace?: Record<string, WebUIWorkspaceBottomPanelSettingsDTO> | null;
  workspace_preview_file_paths?: string[] | null;
  workspace_preview_active_file_path?: string | null;
  content_view?: "default" | "events" | "requests" | "changes" | "resources" | "agent" | null;
  queue_dispatch_policy_default?: "after_execution" | "after_execution_interrupt" | null;
};
export type WebUISessionSidebarSettingsDTO = Omit<
  OptionalFields<GatewayProtocol.WebUISessionSidebarSettingsDTO>,
  "filter_mode" | "sort_mode" | "grouping_mode"
> & {
  filter_mode?: "all" | "current" | "attachments" | "agent" | "named";
  sort_mode?: "created" | "updated";
  grouping_mode?: "workspace" | "time";
};
export type WebUISettingsDTO = OptionalFields<GatewayProtocol.WebUISettingsDTO>;
export type WebUISettingsUpdateDTO = OptionalFields<GatewayProtocol.WebUISettingsUpdateDTO>;
export type WebUISettingsUpdate = WebUISettingsUpdateDTO;
export type WebUIWorkspaceFileTreeSettingsDTO = OptionalFields<GatewayProtocol.WebUIWorkspaceFileTreeSettingsDTO>;

export type GatewayResourceDTO = NullableOptionalFields<
  OptionalFields<GatewayProtocol.GatewayResourceDTO>, "session_id" | "session_title"
>;
export type GatewayResourceListDTO = OptionalFields<GatewayProtocol.GatewayResourceListDTO>;
export type GatewayResourceScopeErrorDTO = OptionalFields<GatewayProtocol.GatewayResourceScopeErrorDTO>;
export type WorkspaceNavigationNodeDTO = Omit<OptionalFields<GatewayProtocol.WorkspaceNavigationNodeDTO>, "kind" | "parent_node_id" | "workspace"> & {
  kind: "workspace_folder" | "workspace_ref";
  parent_node_id?: string | null;
  workspace?: GatewayProtocol.GatewaySearchWorkspaceOwnerDTO | null;
};
export type WorkspaceFolderCreateRequest = Omit<OptionalFields<GatewayProtocol.WorkspaceFolderCreateRequest>, "parent_node_id" | "position"> & {
  parent_node_id?: string | null;
  position?: number | null;
};
export type WorkspaceNavigationNodeUpdateRequest = Omit<OptionalFields<GatewayProtocol.WorkspaceNavigationNodeUpdateRequest>, "name" | "parent_node_id" | "position"> & {
  name?: string | null;
  parent_node_id?: string | null;
  position?: number | null;
};
export type WorkspaceNavigationPlacementRequest = Omit<OptionalFields<GatewayProtocol.WorkspaceNavigationPlacementRequest>, "parent_node_id" | "mode" | "target_node_id"> & {
  parent_node_id?: string | null;
  mode: "before" | "after" | "last";
  target_node_id?: string | null;
};
export type WorkspaceNavigationTreeDTO = OptionalFields<GatewayProtocol.WorkspaceNavigationTreeDTO>;
