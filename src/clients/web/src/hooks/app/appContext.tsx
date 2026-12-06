import type { ProcessDetailSelection } from "../../api/session/sessionTurnHistory";
import type { LoadAroundTurn } from "../../api/session/sessionTurnHistory";
import React, { createContext, useContext } from "react";
import type { TurnHistoryInclude } from "../../api/session/sessionTurnHistory";
import type {
  AddManagedGatewayWorkspaceRequest,
  AddRemoteGatewayConnectionRequest,
  GatewayRuntimeRestartResult,
  GatewayRuntimeGroupRequest,
  AttachmentRef,
  MessageReplayRequest,
  QueueDispatchPolicy,
  SessionResourceAction,
  SessionResourceKind,
  SessionFileChange,
  Session,
  SessionCompactResult,
  SessionForkRequest,
  SessionForkResult,
  SessionGoal,
  SessionGoalUpdateRequest,
  SessionChangesetList,
  WebUiSettings,
  WebUiSettingsUpdate,
} from "../../types/backend";
import type {
  AppState,
  ConversationContentView,
} from "../../types/frontend";
import type { SessionViewStatePayload } from "../session/useSessionViewState";
import type { ComposerStateSnapshot } from "../../state/composerState";
import type { ModelPickerRequest } from "../../state/modelPicker";
import type { SessionCreationOptions } from "../../api/session/sessions";
import type {
  SessionCatalogOutboxRuntime,
  SessionCatalogOutboxSnapshot,
} from "../session/sessionCatalogOutboxRuntime";
import type { SessionResourceRefreshResult } from "../session/useSessionResourceLoader";

export interface AppContextType {
  state: AppState;
  sessionCatalogOutboxRuntime: SessionCatalogOutboxRuntime;
  sessionCatalogOutboxSnapshot: SessionCatalogOutboxSnapshot;
  setStatus: (text: string) => void;
  sendMessage: (
    content: string,
    attachments?: AttachmentRef[],
    queueDispatchPolicy?: QueueDispatchPolicy,
    executionId?: string,
    skillRefs?: string[],
  ) => Promise<void>;
  removePendingRequest: (messageId: string) => Promise<void>;
  clearPendingRequests: () => Promise<void>;
  updatePendingRequestPolicy: (
    messageId: string,
    queueDispatchPolicy: QueueDispatchPolicy,
    expectedThreadRevision?: number,
  ) => Promise<void>;
  loadAroundTurn: LoadAroundTurn;
  loadNewerMessages: () => Promise<void>;
  loadOlderMessages: () => Promise<void>;
  loadTurnDetails: (
    turnIds: string[],
    requestIdentity?: string | null,
    refreshAfterInFlight?: boolean,
    include?: TurnHistoryInclude[],
    toolCallIds?: string[],
    selection?: ProcessDetailSelection,
  ) => Promise<void>;
  loadAgentStateMessageRawContent: (
    sessionId: string,
    messageId: string,
  ) => Promise<string>;
  refreshTurnHistory: () => void;
  loadOlderTraceHistory: () => Promise<number>;
  refreshTraceHistory: () => Promise<void>;
  /** 重新读取当前会话的 LLM 请求响应日志；请求视图加载失败的重试入口复用同一实现。 */
  refreshLLMRequestLogs: (sessionId: string) => Promise<void>;
  replayTurn: (
    targetMessageId: string,
    action: MessageReplayRequest["action"],
    displayContent: string,
    content?: string,
    attachments?: AttachmentRef[],
    skillRefs?: string[],
  ) => Promise<void>;
  compactSession: () => Promise<SessionCompactResult>;
  refreshGoal: () => Promise<SessionGoal | null>;
  updateGoal: (
    payload: SessionGoalUpdateRequest,
    target?: { sessionId: string; threadId: string; workspaceId: string | null },
  ) => Promise<SessionGoal>;
  clearGoal: (
    target?: { sessionId: string; threadId: string; workspaceId: string | null },
    expectedControlRevision?: number,
  ) => Promise<void>;
  switchAgent: (agentId: string) => Promise<void>;
  switchModelPlan: (modelPlanId?: string | null) => Promise<void>;
  selectSession: (sessionId: string) => void;
  selectWorkspaceSession: (
    workspaceId: string,
    sessionId: string,
    sessionOverride?: Session,
  ) => void;
  openWorkspaceSession: (workspaceId: string, sessionId: string, expectedSelectionIntent?: number) => Promise<void>;
  readSessionSelectionIntent: () => number;
  createSession: (
    title?: string,
    workspaceId?: string | null,
    folderId?: string | null,
    options?: SessionCreationOptions,
  ) => Promise<Session>;
  forkSessionContext: (
    workspaceId: string,
    sourceSessionId: string,
    request: SessionForkRequest,
  ) => Promise<SessionForkResult>;
  renameSession: (
    sessionId: string,
    title: string,
    workspaceId?: string | null,
  ) => Promise<void>;
  deleteSession: (
    sessionId: string,
    workspaceId?: string | null,
  ) => Promise<void>;
  setSessionParent: (
    workspaceId: string,
    sessionId: string,
    parentSessionId: string | null,
  ) => Promise<void>;
  refreshSessionResources: (
    sessionId: string,
    options?: { silent?: boolean; force?: boolean },
  ) => Promise<SessionResourceRefreshResult>;
  controlSessionResource: (
    kind: SessionResourceKind,
    resourceId: string,
    action: SessionResourceAction,
  ) => Promise<void>;
  loadSessionChangesets: (sessionId: string) => Promise<SessionChangesetList>;
  refreshSessionChanges: (
    sessionId: string,
    changesetId?: string | null,
    options?: { refreshList?: boolean },
  ) => Promise<void>;
  reviewSessionChangeFile: (
    file: SessionFileChange,
    reviewed: boolean,
  ) => Promise<void>;
  toggleAgentSessionsPanel: () => void;
  toggleExpandDetails: (expand: boolean) => void;
  switchContentView: (view: ConversationContentView) => void;
  activateGatewayWorkspace: (
    workspaceId: string,
    preferredSessionId?: string | null,
  ) => Promise<void>;
  refreshGatewayState: () => Promise<void>;
  reconnectGatewayWorkspace: (workspaceId: string) => Promise<void>;
  safeRestartManagedGatewayWorkspaceBackend: (
    workspaceId: string,
    groupRequest?: GatewayRuntimeGroupRequest,
  ) => Promise<GatewayRuntimeRestartResult>;
  forceRestartManagedGatewayWorkspaceBackend: (
    workspaceId: string,
    groupRequest?: GatewayRuntimeGroupRequest,
  ) => Promise<GatewayRuntimeRestartResult>;
  startManagedGatewayWorkspaceBackend: (workspaceId: string, groupRequest?: GatewayRuntimeGroupRequest) => Promise<void>;
  stopManagedGatewayWorkspaceBackend: (workspaceId: string, groupRequest?: GatewayRuntimeGroupRequest) => Promise<void>;
  probeExternalGatewayWorkspace: (workspaceId: string) => Promise<void>;
  addManagedGatewayWorkspace: (
    payload: AddManagedGatewayWorkspaceRequest,
  ) => Promise<void>;
  addRemoteGatewayConnection: (
    payload: AddRemoteGatewayConnectionRequest,
  ) => Promise<void>;
  removeGatewayWorkspace: (workspaceId: string, groupRequest?: GatewayRuntimeGroupRequest, force?: boolean) => Promise<void>;
  renameGatewayWorkspace: (workspaceId: string, name: string) => Promise<string>;
  setGatewayWorkspaceParent: (
    workspaceId: string,
    parentWorkspaceId: string | null,
  ) => Promise<void>;
  refreshGatewayWorkspaceSessions: (workspaceId: string) => Promise<void>;
  reorderGatewayWorkspaces: (workspaceIds: string[]) => Promise<void>;
  copySessionInformation: (workspaceId: string, sessionId: string) => Promise<void>;
  copyWorkspaceInformation: (workspaceId: string) => Promise<void>;
  updateUiSettings: (
    input: WebUiSettingsUpdate | ((current: WebUiSettings) => WebUiSettingsUpdate),
  ) => Promise<void>;
  saveSessionViewState: (payload: SessionViewStatePayload) => void;
}

type HotReloadContextStore = {
  appContext?: React.Context<AppContextType | null>;
  composerContext?: React.Context<ComposerContextType | null>;
};

// Vite 热更新会分别重载 Provider 和消费者模块；复用 Context 身份，避免
// 旧 AppShell 读取到新 AppProvider 之外的 Context。生产构建不依赖这段状态。
const hotReloadContextStore = (import.meta as ImportMeta & { hot?: { data: HotReloadContextStore } }).hot?.data;
// 与 ComposerContext 同形显式导出：测试需要直接用真实 Provider 注入 AppState，
// 而不是替换整个 hooks 模块（bun 的 mock.module 是进程级且不可撤销）。
export const AppContext: React.Context<AppContextType | null> = hotReloadContextStore?.appContext
  ?? createContext<AppContextType | null>(null);
if (hotReloadContextStore) {
  hotReloadContextStore.appContext = AppContext;
}

type ComposerContextActions = Pick<
  AppContextType,
  | "setStatus"
  | "sendMessage"
  | "refreshTurnHistory"
  | "compactSession"
  | "refreshGoal"
  | "updateGoal"
  | "clearGoal"
  | "switchAgent"
  | "switchModelPlan"
  | "switchContentView"
  | "createSession"
  | "renameSession"
  | "updateUiSettings"
>;

export interface ComposerContextType extends ComposerContextActions {
  state: ComposerStateSnapshot;
  getLatestAssistantContent: () => string | null;
  onPickModel?: (request: ModelPickerRequest) => Promise<void>;
  onManageConfiguration?: (kind: "agents" | "modelPlans", id: string, modelId?: string, revealAgentTools?: boolean) => void;
}

export const ComposerContext: React.Context<ComposerContextType | null> = hotReloadContextStore?.composerContext
  ?? createContext<ComposerContextType | null>(null);
if (hotReloadContextStore) {
  hotReloadContextStore.composerContext = ComposerContext;
}

export function useAppState() {
  const ctx = useContext(AppContext);
  if (!ctx) {
    throw new Error("useAppState must be used within AppProvider");
  }
  return ctx;
}

export function useComposerState() {
  const ctx = useContext(ComposerContext);
  if (!ctx) {
    throw new Error("useComposerState must be used within AppProvider");
  }
  return ctx;
}
