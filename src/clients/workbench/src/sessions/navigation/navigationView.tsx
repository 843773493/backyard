import type { IInstantiationService } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import TooltipButton from "../../../../web/src/components/overlays/TooltipButton.js";
import { workspaceLabels } from '../../../../web/src/components/workspace/workspaceOptions.js';
import PanelFeedback from '../../../../web/src/components/feedback/PanelFeedback.js';
import ListFeedback from '../../../../web/src/components/feedback/ListFeedback.js';
import type { ShowForkWorkspaceMenu } from '../../../../web/src/components/overlays/SessionForkDestination.js';
import { setDefaultGatewayWorkspace } from '../../../../web/src/gatewayApi.js';
import { listArchivedSessions, streamSessionCatalogSnapshots } from '../../../../web/src/api/session/sessionCatalogOperations.js';
import { useArchiveFilter, useArchivePage } from './useArchivePage.js';
import { t } from '../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, workspaceOwnerFromKey, workspaceRequestKey, workspaceRequestTargetFromKey } from "../../../../web/src/api/workspaceIdentity.js";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { createPortal } from 'react-dom';
import AgentSessionsPanel, { type SessionNavigationActions } from '../../../../web/src/components/panels/sessionPanels/AgentSessionsPanel.js';
import WarmConfirmProvider, { useWarmConfirm } from '../../../../web/src/components/shell/WarmConfirmProvider.js';
import SessionNameDialog from '../../../../web/src/components/overlays/SessionNameDialog.js';
import NavigationDiagnosticDialog from './NavigationDiagnosticDialog.js';
import SessionContextForkDialog from '../../../../web/src/components/overlays/SessionContextForkDialog.js';
import ChannelBindingDialog from '../../../../web/src/components/workspace/gateway/channels/ChannelBindingDialog.js';
import SessionCopyDialog from '../../../../web/src/components/workspace/SessionCopyDialog.js';
import type { WorkspaceDetailsTarget } from '../../../../web/src/components/workspace/WorkspaceDetailsDialog.js';
import { useSessionCatalogActions } from '../../../../web/src/hooks/shell/useSessionCatalogActions.js';
import { useSessionInformationClipboard } from '../../../../web/src/hooks/session/useSessionInformationClipboard.js';
import { useWorkspaceInformationClipboard } from '../../../../web/src/hooks/workspace/useWorkspaceInformationClipboard.js';
import { resolveAgentSessionsPreferences } from '../../../../web/src/state/uiSettings/preferences.js';
import { gatewayWorkspaceOwner, requireGatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import type { GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import { getSession } from '../../../../web/src/api.js';
import { isSessionUnavailableError } from '../../../../web/src/api/session/sessions.js';
import { onGatewayTokenInvalidated } from '../../../../web/src/api/http.js';
import type { GatewayWorkspace, Session } from '../../../../web/src/types/backend.js';
import type { SessionCatalogSnapshot } from '../../../../web/src/api/session/sessionCatalogOperations.js';
import { IEditorService, ACTIVE_GROUP, SIDE_GROUP } from '../../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { EditorsOrder, type IEditorIdentifier } from '../../../upstream/src/vs/workbench/common/editor.js';
import { appendToThread } from '../composerActions.js';
import { getSessionCatalogBreadcrumb } from '../../../../web/src/api/session/sessionCatalog.js';
import { GroupDirection, type IEditorGroupsService } from '../../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import type { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { IStorageService, WillSaveStateReason } from '../../../upstream/src/vs/platform/storage/common/storage.js';
import type { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { ILayoutService } from '../../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { DeferredPromise } from '../../../upstream/src/vs/base/common/async.js';
import { threadOpenOptions, ThreadInput } from '../threadInput.js';
import { threadAttention } from '../threadAttention.js';
import { ThreadPane, type ThreadEditorOptions } from '../threadPane.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { ReactSurface } from '../../react/surface.js';
import { SearchDropdown } from '../../controls/searchDropdown.js';
import { productStyles } from '../../react/productStyles.js';
import { useNavigationRuntime } from './useNavigationRuntime.js';
import { parseSessionDeepLink, type SessionDeepLink } from './sessionDeepLink.js';
import { sessionScopeKey } from '../../../../web/src/state/session/sessionScope.js';
import style from './navigationView.css?text';
import type { CatalogRevealRequest } from '../../../../web/src/hooks/sessionResourceExplorer/useCatalogReveal.js';
import { workspaceActionCommands, type WorkspaceActionHandlers } from '../../search/workspaceActions.js';
import { sessionActionCommands, type SessionAction, type SessionActionHandlers, type SessionActionInvocation } from '../../search/sessionActions.js';
import { formatDateTime } from '../../../../web/src/utils/format.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';

function NavigationView({ instantiation, onStale, editors, groups, notifications, storage, commands, bindWorkspaceActions, bindSessionActions, bindNavigationActions, catalogReveal, archiveMount, archiveMenu, showForkWorkspaceMenu, revealFolder }: {
  instantiation: IInstantiationService;
  editors: IEditorService; groups: IEditorGroupsService; notifications: INotificationService;
  storage: IStorageService;
  commands: ICommandService;
  bindWorkspaceActions: (actions?: WorkspaceActionHandlers) => void;
  bindSessionActions: (actions?: SessionActionHandlers) => void;
  onStale?: (stale: boolean) => void;
  bindNavigationActions: (actions?: SessionNavigationActions) => void;
  catalogReveal?: CatalogRevealRequest;
  archiveMount?: HTMLElement;
  archiveMenu: SearchDropdown;
  showForkWorkspaceMenu: ShowForkWorkspaceMenu;
  revealFolder: (target: GatewayWorkspaceRequestTarget, nodeId: string, revision: number) => Promise<void>;
}) {
  const confirm = useWarmConfirm();
  const [archiveLocation, setArchiveLocation] = useState<{ id: string; route: string }>();
  const [archiveRequestKey, setArchiveRequestKey] = useState<string | null>(null);
  const [migrationSourceKey, setMigrationSource] = useState<string | null>(null);
  const [workspaceDetails, setWorkspaceDetails] = useState<WorkspaceDetailsTarget | null>(null);
  const [diagnostic, setDiagnostic] = useState<{ title: string; detail: string } | null>(null);
  const [channelTarget, setChannelTarget] = useState<(GatewayWorkspaceRequestTarget & { session_id: string; entryGatewayId: string; sessionTitle?: string; workspaceName: string }) | null>(null);
  const sessionActivity = useSyncExternalStore(threadAttention.subscribe, threadAttention.activity);
  const [selectedSessionKey, setSelectedSessionKey] = useState<string | null>(() => {
    const input = editors.activeEditor;
    return input instanceof ThreadInput && input.owner.workspaceKey
      ? sessionScopeKey(input.owner.workspaceKey, input.owner.sessionId) : null;
  });
  const gesture = useRef<{ pinned: boolean; sideBySide: boolean; preserveFocus?: boolean }>({ pinned: false, sideBySide: false });
  const openRequests = useRef(new Map<number, symbol>());
  const created = useCallback(async (session: Session, workspaceKey: string | null) => {
    if (!workspaceKey || !session.thread_id) throw new Error(t('navigation.sessions.createdReceiptMissing'));
    await editors.openEditor(new ThreadInput({ ...workspaceContext.ownerFor(workspaceKey, session.workspace_id),
      sessionId: session.session_id, threadId: session.thread_id, title: session.title }), { pinned: true });
  }, [editors]);
  const notifyError = useCallback((message: string) => { notifications.error(message); }, [notifications]);
  const refreshEditors = useCallback(async (target: GatewayWorkspaceRequestTarget, signal: AbortSignal,
    update?: NonNullable<SessionCatalogSnapshot['node_update']>) => {
    const key = gatewayWorkspaceKey(target);
    const snapshot = workspaceContext.getSnapshot();
    const workspace = snapshot.workspaces.find(item => gatewayWorkspaceKey(item) === key);
    if (!workspace || !snapshot.gatewayId) throw new Error(t('navigation.catalog.editorOwnerMissing'));
    const owner = gatewayWorkspaceOwner(workspace);
    const matchingEditors = () => editors.getEditors(EditorsOrder.SEQUENTIAL).filter((entry): entry is IEditorIdentifier & { editor: ThreadInput } =>
      entry.editor instanceof ThreadInput && entry.editor.owner.gatewayId === owner.gatewayId
        && entry.editor.owner.workspaceId === owner.workspaceId);
    if (update) {
      const session = update.node.session;
      if (session) {
        if (session.workspace_id !== owner.workspaceId || session.session_id !== update.node.node_id) {
          throw new Error(t('navigation.catalog.editorOwnerMismatch', target.workspace_id, update.node.node_id));
        }
        signal.throwIfAborted();
        for (const { editor } of matchingEditors()) {
          if (editor.owner.sessionId === session.session_id) editor.refreshSession(session);
        }
      }
      return;
    }
    const sessionIds = new Set(matchingEditors().map(({ editor }) => editor.owner.sessionId));
    await Promise.all([...sessionIds].map(async sessionId => {
      let session: Session;
      try {
        session = await getSession(0, sessionId, workspaceRequestKey(target), { signal });
      } catch (cause) {
        signal.throwIfAborted();
        if (!isSessionUnavailableError(cause)) throw cause;
        threadAttention.removeUnread(key, sessionId);
        // 逻辑删除已撤销业务准入；物理排空未完成也须关闭全部所属 Thread 标签。
        const deleted = matchingEditors().filter(({ editor }) => editor.owner.sessionId === sessionId);
        // 先把已删除 owner 从原版恢复布局中排除并提交，才能关闭可见标签；卸载时无法等待 IndexedDB。
        for (const { editor } of deleted) editor.restorable = false;
        await storage.flush(WillSaveStateReason.SHUTDOWN);
        await editors.closeEditors(deleted);
        return;
      }
      signal.throwIfAborted();
      if (session.session_id !== sessionId || session.workspace_id !== owner.workspaceId) {
        throw new Error(t('navigation.catalog.editorOwnerMismatch', target.workspace_id, sessionId));
      }
      for (const { editor } of matchingEditors()) {
        if (editor.owner.sessionId === sessionId) editor.refreshSession(session);
      }
    }));
  }, [editors, storage]);
  const runtime = useNavigationRuntime(created, notifyError, refreshEditors);
  const selectionIntent = runtime.selectionIntentRef;
  const { state, setStatus, reportError, setActiveSession, clearActiveSession, currentSessionConnectionId } = runtime;
  const stale = state.gatewayWorkspacesStale && state.gatewayWorkspaces.length > 0;
  useEffect(() => onStale?.(stale), [onStale, stale]);
  const migrationSource = state.gatewayWorkspaces.find(item => gatewayWorkspaceKey(item) === migrationSourceKey);
  const setDefaultWorkspace = async (workspaceKey: string) => {
    const target = requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, workspaceKey);
    const current = state.gatewayWorkspaces.find(item =>
      item.gateway_id === target.gateway_id && item.connection_kind === 'local' && item.system_default);
    if (!current) throw new Error(t('navigation.workspace.defaultMissing'));
    if (!await confirm({
      title: t('navigation.workspace.setDefault'),
      message: t('navigation.workspace.confirmDefault', current.name, target.name),
      confirmText: t('navigation.workspace.setDefault'), danger: false,
    })) return;
    await setDefaultGatewayWorkspace(0, workspaceKey, current.workspace_id);
    setStatus(t('navigation.workspace.defaultChanged', target.name));
  };
  const archivedTarget = useMemo(() => archiveRequestKey ? workspaceRequestTargetFromKey(archiveRequestKey) : undefined, [archiveRequestKey]);
  const labelWorkspace = workspaceLabels(state.gatewayWorkspaces);
  const archiveOptions = state.gatewayWorkspaces.flatMap(workspace => [
    { id: gatewayWorkspaceKey(workspace), label: labelWorkspace(workspace), description: undefined },
    ...workspace.remote_gateways.map(connection => ({
      id: workspaceRequestKey({ ...workspace, gateway_connection_id: connection.gateway_connection_id }),
      label: labelWorkspace(workspace), description: connection.name,
    })),
  ]);
  const archiveSelection = archiveOptions.find(option => option.id === archiveRequestKey);
  useEffect(() => {
    if (!archiveMount || archiveRequestKey) return;
    const initial = state.activeGatewayWorkspaceId
      ?? (state.gatewayWorkspaces.length === 1 ? gatewayWorkspaceKey(state.gatewayWorkspaces[0]) : null);
    if (initial) setArchiveRequestKey(current => current ?? initial);
  }, [archiveMount, archiveRequestKey, state.activeGatewayWorkspaceId, state.gatewayWorkspaces]);
  const openArchive = useCallback((workspaceKey: string, gatewayConnectionId?: string, id?: string) => {
    const route = workspaceRequestKey({ ...workspaceOwnerFromKey(workspaceKey), gatewayConnectionId });
    setArchiveLocation(id ? { id, route } : undefined);
    setArchiveRequestKey(route);
    void commands.executeCommand('backyard.archivedSessions.focus').catch(cause => reportError(String(cause)));
  }, [commands, reportError]);
  const revealRequest = useMemo(() => catalogReveal?.kind === 'session' ? {
    ...catalogReveal, onArchived: () => openArchive(gatewayWorkspaceKey(catalogReveal.target),
      catalogReveal.target.gateway_connection_id, catalogReveal.nodeId),
  } : catalogReveal, [catalogReveal, openArchive]);
  const showWorkspaceDetails = useCallback(async (workspaceKey: string) => {
    requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, workspaceKey);
    if (!state.browserViewScope) throw new Error(t('workbench.managementTarget.gatewayNotReady'));
    setWorkspaceDetails({ workspaceKey, entryGatewayId: state.browserViewScope });
  }, [state.gatewayWorkspaces, state.browserViewScope]);
  useEffect(() => onGatewayTokenInvalidated(0, () => {
    setArchiveRequestKey(null);
    setWorkspaceDetails(null);
    setMigrationSource(null);
    setChannelTarget(null);
  }), []);
  useEffect(() => {
    if (workspaceDetails && state.browserViewScope !== workspaceDetails.entryGatewayId) setWorkspaceDetails(null);
  }, [state.browserViewScope, workspaceDetails]);
  useEffect(() => {
    if (channelTarget && state.browserViewScope !== channelTarget.entryGatewayId) setChannelTarget(null);
  }, [state.browserViewScope, channelTarget]);
  useEffect(() => {
    bindWorkspaceActions({ activate: id => runtime.activateGatewayWorkspace(id), reconnect: runtime.reconnectGatewayWorkspace, details: showWorkspaceDetails });
    return () => bindWorkspaceActions();
  }, [bindWorkspaceActions, runtime.activateGatewayWorkspace, runtime.reconnectGatewayWorkspace, showWorkspaceDetails]);
  const activateWorkspace = useCallback((id: string) => commands.executeCommand<void>(workspaceActionCommands.activate, workspaceOwnerFromKey(id)), [commands]);
  const reconnectWorkspace = useCallback((id: string) => commands.executeCommand<void>(workspaceActionCommands.reconnect, workspaceOwnerFromKey(id)), [commands]);
  const manageBackend = useCallback((id: string) => commands.executeCommand<void>(workspaceActionCommands.manageBackend, workspaceOwnerFromKey(id)), [commands]);
  const detailsWorkspace = useCallback((id: string) => commands.executeCommand<void>(workspaceActionCommands.details, workspaceOwnerFromKey(id)), [commands]);
  const openWorkspaceSettings = async (workspace: GatewayWorkspace, connectionId?: string) => {
    const current = requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, gatewayWorkspaceOwner(workspace));
    await commands.executeCommand('backyard.settings.openTarget', { gateway_id: current.gateway_id, name: current.name,
      connection_kind: current.connection_kind, gateway_connection_id: connectionId }, { workspace_id: current.workspace_id });
  };
  const openWorkspaceLogs = async (workspace: GatewayWorkspace, connectionId?: string) => {
    const current = requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, gatewayWorkspaceOwner(workspace));
    await commands.executeCommand('backyard.gateway.diagnostics', { gateway_id: current.gateway_id, gateway_connection_id: connectionId,
      name: current.name, connection_kind: current.connection_kind }, current.workspace_id);
  };
  useEffect(() => { if (state.status) console.info(t('navigation.statusPrefix'), state.status); }, [state.status]);
  const openSession = useCallback(async (requestKey: string, sessionId: string, options = gesture.current, acknowledge = false, destination?: number) => {
    const target = workspaceRequestTargetFromKey(requestKey);
    const workspaceKey = gatewayWorkspaceKey(target);
    const gatewayConnectionId = target.gateway_connection_id;
    selectionIntent.current++;
    // 树选择是展示态；点击即反馈，读取失败时仍保留选择，不伪造业务 Session。
    setSelectedSessionKey(sessionScopeKey(workspaceKey, sessionId));
    // 发起组作为原生选组起点，不强制写入锁定组。
    const group = destination ?? groups.activeGroup.id;
    const preferredGroup = destination ?? (options.sideBySide ? SIDE_GROUP : ACTIVE_GROUP);
    const request = Symbol();
    openRequests.current.set(group, request);
    const session = await setActiveSession(workspaceKey, sessionId, gatewayConnectionId);
    // Session DTO 已携带 catalog 冻结的 main Thread，不再串行查询同一身份。
    if (session.session_id !== sessionId || !session.thread_id) throw new Error(t('workbench.session.mainThreadOwnerMismatch'));
    if (destination !== undefined && !groups.getGroup(destination)) throw new Error(t("quickAccess.resource.invokingGroupClosed"));
    if (openRequests.current.get(group) !== request) return;
    const editorOptions: ThreadEditorOptions = { pinned: options.pinned, preserveFocus: options.preserveFocus, sourceGroup: group, backyardSession: session };
    const input = new ThreadInput({ ...workspaceContext.ownerFor(workspaceKey, session.workspace_id), gatewayConnectionId,
      sessionId, threadId: session.thread_id, title: session.title });
    const pane = await editors.openEditor(input, threadOpenOptions(gatewayConnectionId, editorOptions), preferredGroup);
    if (pane && acknowledge) threadAttention.acknowledge(input.owner);
  }, [editors, groups, setActiveSession, selectionIntent]);
  const initialDeepLink = useRef<{ parsed: boolean; value: SessionDeepLink | null }>({ parsed: false, value: null });
  const deepLinkOpened = useRef(false);
  useEffect(() => {
    if (!initialDeepLink.current.parsed) {
      initialDeepLink.current.parsed = true;
      try { initialDeepLink.current.value = parseSessionDeepLink(window.location.href); }
      catch (cause) { reportError(`会话链接无效：${String(cause)}`); return; }
    }
    const link = initialDeepLink.current.value;
    if (!link || deepLinkOpened.current || state.isBootstrapping) return;
    const target = state.gatewayWorkspaces.find(workspace => workspace.gateway_id === link.gatewayId
      && workspace.workspace_id === link.workspaceId);
    if (!target) { deepLinkOpened.current = true; reportError(`会话链接的工作区未登记：${link.workspaceId}`); return; }
    if (link.gatewayConnectionId && !target.remote_gateways.some(connection => connection.gateway_connection_id === link.gatewayConnectionId)) {
      deepLinkOpened.current = true; reportError(`会话链接的连接不可用：${link.gatewayConnectionId}`); return;
    }
    deepLinkOpened.current = true;
    const requestKey = workspaceRequestKey({ gateway_id: link.gatewayId, workspace_id: link.workspaceId,
      gateway_connection_id: link.gatewayConnectionId });
    void openSession(requestKey, link.sessionId, { pinned: true, sideBySide: false })
      .catch(cause => reportError(`打开会话链接失败：${String(cause)}`));
  }, [state.isBootstrapping, state.gatewayWorkspaces, openSession, reportError]);
  useEffect(() => {
    let selection: { group: number; editor: typeof editors.activeEditor; connection?: string } | undefined;
    const update = () => {
      const input = editors.activeEditor;
      const group = groups.activeGroup.id;
      // 恢复编辑器也会再次发出活动事件；只有实际 Tab／分组改变才取消目录打开。
      const connection = input instanceof ThreadInput ? input.owner.gatewayConnectionId : undefined;
      if (selection?.group === group && selection.editor === input && selection.connection === connection) return;
      selectionIntent.current++;
      selection = undefined;
      setSelectedSessionKey(input instanceof ThreadInput && input.owner.workspaceKey
        ? sessionScopeKey(input.owner.workspaceKey, input.owner.sessionId) : null);
      openRequests.current.clear();
      clearActiveSession();
      const pane = editors.activeEditorPane;
      // 冷恢复先撤销旧打开意图，等所属 Pane 完成后才使用已解析的路由。
      if (input instanceof ThreadInput && (!(pane instanceof ThreadPane) || pane.threadTarget?.input !== input)) return;
      selection = { group, editor: input, connection };
      // 原版在 ThreadPane.setInput 完成后发布活动事件，owner 已由所属 Pane 解析。
      if (input instanceof ThreadInput) void setActiveSession(input.owner.workspaceKey, input.owner.sessionId, input.owner.gatewayConnectionId).catch(cause => {
        if (editors.activeEditor === input && groups.activeGroup.id === group) reportError(String(cause));
      });
    };
    update();
    const listener = editors.onDidActiveEditorChange(update);
    const routeChanged = ThreadInput.onDidChangeRoute(input => {
      if (editors.activeEditor === input) {
        void setActiveSession(input.owner.workspaceKey, input.owner.sessionId, input.owner.gatewayConnectionId)
          .catch(cause => { if (editors.activeEditor === input) reportError(String(cause)); });
      }
    });
    return () => { listener.dispose(); routeChanged.dispose(); };
  }, [editors, groups, setActiveSession, clearActiveSession, reportError, selectionIntent]);
  const sessionActionOwner = (workspaceKey: string) => ({
    ...workspaceOwnerFromKey(workspaceKey),
    gatewayConnectionId: workspaceKey === state.currentSessionWorkspaceId ? currentSessionConnectionId : undefined,
  });
  const openNavigationSession = (workspaceKey: string, sessionId: string, options?: typeof gesture.current) =>
    openSession(workspaceRequestKey(sessionActionOwner(workspaceKey)), sessionId, options, true);
  const actions = useSessionCatalogActions({ apiPort: 0, activeGatewayWorkspaceId: state.activeGatewayWorkspaceId,
    activeSessionId: state.currentSession?.session_id ?? null,
    gatewayWorkspaces: state.gatewayWorkspaces, confirm, setStatus, onError: reportError, sessionCatalogOutboxRuntime: runtime.catalog, activateGatewayWorkspace: runtime.activateGatewayWorkspace,
    createSession: runtime.createSession, openWorkspaceSession: openNavigationSession, removeGatewayWorkspace: async (workspace, group, force) => {
      await runtime.removeGatewayWorkspace(workspace, group, force);
      threadAttention.removeUnread(workspace);
    },
    deleteSession: async (sessionId, workspace) => {
      await runtime.deleteSession(sessionId, workspace);
      if (workspace) threadAttention.removeUnread(gatewayWorkspaceKey(workspaceRequestTargetFromKey(workspace)), sessionId);
    }, renameSession: runtime.renameSession, forkSessionContext: runtime.forkSessionContext,
    readSessionSelectionIntent: () => runtime.selectionIntentRef.current, setSessionParent: runtime.setSessionParent,
    onForkCreated: async (sourceKey, result, intent, notice) => {
      if (notice) notifications.info(notice);
      if (selectionIntent.current !== intent) return;
      const target = requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, { gatewayId: result.target_gateway_id, workspaceId: result.session.workspace_id });
      const source = workspaceRequestTargetFromKey(sourceKey);
      const gatewayConnectionId = source.gateway_id === target.gateway_id
        ? source.gateway_connection_id : undefined;
      const editorOptions: ThreadEditorOptions = { pinned: true, backyardSession: result.session };
      await editors.openEditor(new ThreadInput({ gatewayId: result.target_gateway_id, workspaceKey: gatewayWorkspaceKey(target), workspaceId: result.session.workspace_id,
        sessionId: result.session.session_id, threadId: result.thread_id, gatewayConnectionId,
        title: result.creation_kind === 'new_child_thread' ? result.title : result.session.title }), threadOpenOptions(gatewayConnectionId, editorOptions));
    },
  });
  const copySession = useSessionInformationClipboard(0);
  const copyWorkspace = useWorkspaceInformationClipboard(state.gatewayWorkspaces);
  useEffect(() => {
    bindSessionActions({ rename: actions.openRenameDialog, delete: actions.removeSession,
      fork: (id, key, assertAccess, source) => actions.forkSession(key, id, source, { assertAccess }) });
    return () => bindSessionActions();
  }, [bindSessionActions, actions.openRenameDialog, actions.removeSession, actions.forkSession]);
  const runSessionAction = (action: SessionAction, sessionId: string, _title: string, workspaceKey: string) => {
    void commands.executeCommand(sessionActionCommands[action], { owner: sessionActionOwner(workspaceKey), sessionId })
      .catch(cause => reportError(String(cause)));
  };
  return <div className="native-session-navigation" onClickCapture={event => {
    // 单击树行预览后保留键盘焦点，双击、回车和行尾打开按钮仍进入编辑器。
    gesture.current = { pinned: event.detail > 1, sideBySide: event.altKey,
      preserveFocus: event.detail === 1 && !event.altKey && (event.target as Element).closest('.session-resource-main-action') !== null };
  }}>
    <AgentSessionsPanel onActionsChange={bindNavigationActions} catalogReveal={revealRequest} apiPort={0} sessions={state.sessions} currentSessionId={state.currentSession?.session_id ?? ''}
      currentSessionWorkspaceId={state.currentSessionWorkspaceId}
      currentSessionConnectionId={currentSessionConnectionId}
      selectedSessionKey={selectedSessionKey}
      onSelectSession={id => { if (state.activeGatewayWorkspaceId) void openNavigationSession(state.activeGatewayWorkspaceId, id).catch(cause => reportError(String(cause))); }}
      onRenameSession={(...args) => runSessionAction('rename', ...args)}
      onDeleteSession={(...args) => runSessionAction('delete', ...args)}
      onSetSessionParent={(key, id, parent) => actions.changeSessionParent(workspaceRequestKey(sessionActionOwner(key)), id, parent)}
      onForkSessionContext={(workspaceKey, sessionId) => commands.executeCommand(sessionActionCommands.fork, { owner: sessionActionOwner(workspaceKey), sessionId })}
      catalogActions={{
        markRead: (workspace, ids) => threadAttention.removeUnread(workspace, ids),
        attach: (value, check) => instantiation.invokeFunction(accessor => appendToThread(accessor, async () => {
          check(); return value;
        }, null)),
        openGroup: async (route, ids) => {
          const group = groups.addGroup(groups.activeGroup, GroupDirection.RIGHT);
          for (const id of ids) await openSession(route, id, { pinned: true, sideBySide: false }, false, group.id);
        },
        archive: (route, id, nodeRevision) => runtime.setSessionArchived(route, id, true, { nodeRevision }),
        deleteSession: async (route, id, revision) => {
          await runtime.deleteSession(id, route, revision);
          threadAttention.removeUnread(gatewayWorkspaceKey(workspaceRequestTargetFromKey(route)), id);
        },
      }}
      onArchiveSession={(key, sessionId) => runtime.setSessionArchived(workspaceRequestKey(sessionActionOwner(key)), sessionId, true)}
      onOpenArchivedSessions={openArchive}
      onBindChannel={async (workspaceKey, sessionId) => {
        const route = requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, sessionActionOwner(workspaceKey));
        if (!state.browserViewScope) throw new Error(t('channels.identityChanged'));
        if (!route.starting && route.status !== 'ready') throw new Error(t('workbench.sessionAction.workspaceUnavailable', route.status));
        setChannelTarget({ gateway_id: route.gateway_id, workspace_id: route.workspace_id,
          session_id: sessionId, entryGatewayId: state.browserViewScope, sessionTitle: state.sessions.find(item => item.session_id === sessionId && item.workspace_id === route.workspace_id)?.title, workspaceName: route.name });
      }}
      onStatusChange={setStatus} onError={reportError} onOpenDiagnostic={(title, detail) => setDiagnostic({ title, detail })}
      isOpen workspaceName={state.workspaceName ?? ''} gatewayWorkspaces={state.gatewayWorkspaces}
      activeGatewayWorkspaceId={state.activeGatewayWorkspaceId} removingGatewayWorkspaceIds={state.removingGatewayWorkspaceIds}
      workspaceSwitching={state.workspaceSwitching} onActivateWorkspace={activateWorkspace} onSetWorkspaceParent={runtime.setWorkspaceParent}
      onRemoveWorkspace={actions.removeWorkspace}
      onSetDefaultWorkspace={setDefaultWorkspace} onMigrateWorkspace={setMigrationSource}
      onAddWorkspace={runtime.addManagedGatewayWorkspace} onOpenGatewayControl={() => {
        void commands.executeCommand('backyard.gateway.connections').catch(cause => reportError(String(cause)));
      }}
      workspaceDetails={workspaceDetails} onCloseWorkspaceDetails={() => setWorkspaceDetails(current => current === workspaceDetails ? null : current)}
      onOpenWorkspaceDetails={detailsWorkspace} onOpenWorkspaceSettings={openWorkspaceSettings} onOpenWorkspaceLogs={openWorkspaceLogs}
      onReconnectWorkspace={reconnectWorkspace} onManageBackend={manageBackend}
      onRenameWorkspace={runtime.renameGatewayWorkspace}
      onCopySessionInformation={copySession} onCopyWorkspaceInformation={copyWorkspace} onSelectWorkspaceSession={openNavigationSession}
      onPinSession={(workspaceKey, sessionId) => { void openNavigationSession(workspaceKey, sessionId, { pinned: true, sideBySide: gesture.current.sideBySide }).catch(cause => reportError(String(cause))); }}
      sessionAttachmentSummaries={state.sessionAttachmentSummaries}
      runningSessionKeys={sessionActivity.running} unreadSessionKeys={sessionActivity.attention}
      onCreateSession={actions.createSessionInCatalog}
      onCreateSessionFolder={actions.createSessionFolder} onSessionFolderDeleted={async workspaceKey => {
        await runtime.refreshGatewayWorkspaceSessions(workspaceKey); actions.invalidateSessionCatalog(workspaceKey);
      }}
      catalogRefreshVersions={actions.sessionCatalogRefreshVersions} sessionCatalogOutboxRuntime={runtime.catalog}
      sessionCatalogOutboxSnapshot={runtime.catalogSnapshot} flexRatio={1}
      preferences={resolveAgentSessionsPreferences(state.uiSettings)} onPreferencesChange={updater => {
        void runtime.updateUiSettings(current => ({ session_sidebar: updater(current.session_sidebar) })).catch(cause => reportError(String(cause)));
      }} />
    {archiveMount ? createPortal(<section className="archive-session-list" aria-label={t('thread.archive.sessions')}>
      {archiveOptions.length > 1 ? <button type="button" className="archive-workspace-select"
        aria-label={t('thread.archive.workspace')} aria-description={archiveSelection?.label}
        aria-haspopup="listbox" aria-expanded={false}
        onClick={event => archiveMenu.toggle(event.currentTarget, {
          label: t('thread.archive.workspace'), searchLabel: t('workbench.workspace.search'),
          items: archiveOptions, selected: archiveRequestKey ?? undefined,
          onSelect: ({ id }) => {
            const snapshot = workspaceContext.getSnapshot();
            const choice = workspaceRequestTargetFromKey(id);
            const workspace = snapshot.workspaces.find(item => gatewayWorkspaceKey(item) === gatewayWorkspaceKey(choice));
            if (snapshot.gatewayId !== state.browserViewScope || !workspace || choice.gateway_connection_id
              && !workspace.remote_gateways.some(connection => connection.gateway_connection_id === choice.gateway_connection_id)) {
              reportError(t('workbench.managementTarget.accessChanged'));
              return;
            }
            setArchiveLocation(undefined);
            setArchiveRequestKey(id);
          },
        })}>
        <span>{archiveSelection ? [archiveSelection.label, archiveSelection.description].filter(Boolean).join(' · ') : t('thread.archive.workspace')}</span>
        <span className="codicon codicon-chevron-down" aria-hidden="true" />
      </button> : null}
      {archiveRequestKey && archivedTarget ? <ArchivedSessionList key={archiveRequestKey} target={archivedTarget}
        reveal={archiveLocation?.route === archiveRequestKey ? archiveLocation : undefined}
        onOpen={sessionId => void openSession(archiveRequestKey, sessionId, { pinned: true, sideBySide: false }).catch(cause => reportError(String(cause)))}
        onRestore={(sessionId, observed) => runtime.setSessionArchived(archiveRequestKey, sessionId, false, observed)}
        onDelete={sessionId => {
          const owner = { ...gatewayWorkspaceOwner(archivedTarget), gatewayConnectionId: archivedTarget.gateway_connection_id };
          void commands.executeCommand(sessionActionCommands.delete, { owner, sessionId }).catch(cause => reportError(String(cause)));
        }}
      /> : <p>{t(state.isBootstrapping ? 'thread.archive.loadingSessions' : 'thread.archive.noWorkspace')}</p>}
    </section>, archiveMount) : null}
    {migrationSource ? <SessionCopyDialog key={migrationSourceKey} apiPort={0} source={migrationSource}
      workspaces={state.gatewayWorkspaces} onClose={() => setMigrationSource(null)}
      onReveal={(target, nodeId, revision) => { void revealFolder(target, nodeId, revision).catch(cause => reportError(String(cause))); }} /> : null}
    <SessionNameDialog key={actions.nameDialog ? JSON.stringify([actions.nameDialog.workspaceId, actions.nameDialog.sessionId]) : undefined} open={actions.nameDialog !== null} title={t('navigation.sessions.rename')} label={t('navigation.sessions.name')} initialValue={actions.nameDialog?.initialTitle ?? ''}
      confirmText={t('navigation.save')} submitting={actions.nameDialogSubmitting} error={actions.nameDialogError}
      suggest={actions.nameDialog?.suggest} onCancel={actions.closeNameDialog} onSubmit={actions.submitNameDialog} />
    <SessionContextForkDialog state={actions.forkDialog} workspaces={state.gatewayWorkspaces} showWorkspaceMenu={showForkWorkspaceMenu} onCancel={actions.closeForkDialog} onSubmit={actions.submitForkDialog} onSelectionChange={actions.updateForkDialogSelection} />
    {channelTarget ? <ChannelBindingDialog key={JSON.stringify(channelTarget)} target={channelTarget} onClose={() => setChannelTarget(null)} /> : null}
    {diagnostic && <NavigationDiagnosticDialog {...diagnostic} onClose={() => setDiagnostic(null)} />}
  </div>;
}

function ArchivedSessionList({ target, onOpen, onRestore, onDelete, reveal }: {
  reveal?: { id: string };
  target: GatewayWorkspaceRequestTarget;
  onOpen: (sessionId: string) => void;
  onRestore: (sessionId: string, observed: { catalogRevision: number; nodeRevision: number }) => Promise<void>;
  onDelete: (sessionId: string) => void;
}) {
  const { filter: archiveFilter, setFilter: setArchiveFilter, query: archiveQuery } = useArchiveFilter();
  const [checked, setChecked] = useState(new Map<string, number>());
  const [restoring, setRestoring] = useState(false);
  const [outcomes, setOutcomes] = useState<string[]>([]);
  useEffect(() => { if (reveal) setArchiveFilter(reveal.id); }, [reveal, setArchiveFilter]);
  const [expectedRevision, setExpectedRevision] = useState(0);
  const [reconnects, setReconnects] = useState(0);
  const [observationError, setObservationError] = useState<string>();
  const [observationAttempt, setObservationAttempt] = useState(0);
  const observedRevision = useRef<number>();
  const invalidatedRevision = useRef<number>();
  const pageRevision = useRef<number>();
  const readArchive = useCallback(async (cursor: string | undefined, signal: AbortSignal) => {
    const page = await listArchivedSessions(0, target, { query: archiveQuery, cursor, signal });
    signal.throwIfAborted();
    pageRevision.current = page.catalog_revision;
    if (invalidatedRevision.current !== undefined && invalidatedRevision.current > page.catalog_revision) {
      setExpectedRevision(invalidatedRevision.current);
    }
    return { ...page, items: page.items.map(item => ({ ...item, catalogRevision: page.catalog_revision })) };
  }, [target, archiveQuery]);
  const archive = useArchivePage(true, JSON.stringify([workspaceRequestKey(target), archiveQuery]),
    `${expectedRevision}:${reconnects}`, readArchive);
  useEffect(() => {
    const controller = new AbortController();
    let connected = false;
    let reconnecting = false;
    void streamSessionCatalogSnapshots(0, target, {
      signal: controller.signal,
      onConnected: () => {
        reconnecting = connected;
        connected = true;
      },
      onSnapshot: snapshot => {
        if (snapshot.workspace_id !== target.workspace_id) throw new Error(t('workbench.panel.ownerChanged'));
        const previous = observedRevision.current ?? pageRevision.current;
        observedRevision.current = snapshot.catalog_revision;
        // 活动节点的连续插入只推进目录水位，归档列表仍然有效。
        if (!reconnecting && previous !== undefined && (snapshot.catalog_revision === previous
          || (snapshot.catalog_revision === previous + 1 && (snapshot.session_insertion || snapshot.node_update?.replace_existing === false)))) return;
        invalidatedRevision.current = snapshot.catalog_revision;
        if (pageRevision.current !== undefined && snapshot.catalog_revision > pageRevision.current) {
          setExpectedRevision(snapshot.catalog_revision);
        } else if (reconnecting) {
          setReconnects(current => current + 1);
        }
        reconnecting = false;
      },
    }).catch(cause => {
      if (!controller.signal.aborted) setObservationError(errorMessage(cause));
    });
    return () => controller.abort();
  }, [target, observationAttempt]);
  const selected = archive.items.filter(item => checked.get(item.node_id) === item.node_revision);
  useEffect(() => {
    if (selected.length !== checked.size) setChecked(new Map(selected.map(item => [item.node_id, item.node_revision])));
  }, [selected.length, checked]);
  const restore = async (items: typeof archive.items) => {
    if (restoring) return;
    setRestoring(true);
    setOutcomes([]);
    try {
      // 归档列表可能隔着未选分组，按真实祖先路径排序，不依赖标题或归档时间。
      const planned = [];
      for (const item of items) {
        try {
          const path = await getSessionCatalogBreadcrumb(0, target, item.node_id, { requireCurrent: true });
          planned.push({ item, depth: path.items.length });
        } catch (error) { setOutcomes(rows => [...rows, item.name + " · " + errorMessage(error)]); }
      }
      for (const { item } of planned.sort((a, b) => a.depth - b.depth)) {
        try {
          await onRestore(item.node_id, { nodeRevision: item.node_revision, catalogRevision: invalidatedRevision.current !== undefined
            && invalidatedRevision.current > item.catalogRevision ? item.catalogRevision
            : Math.max(item.catalogRevision, observedRevision.current ?? 0) });
          setOutcomes(rows => [...rows, item.name + " · " + t("tree.done")]);
        } catch (error) { setOutcomes(rows => [...rows, item.name + " · " + errorMessage(error)]); }
      }
    } finally { setRestoring(false); }
  };
  const failure = archive.error ?? observationError;
  const retry = () => {
    if (observationError) {
      setObservationError(undefined);
      setObservationAttempt(current => current + 1);
    }
    void archive.read();
  };
  return <>
    <div className="archive-search panel-toolbar">
      <input type="search" className="panel-search-input" aria-label={t('thread.archive.searchSessions')}
        placeholder={t('thread.archive.searchSessions')} value={archiveFilter} maxLength={512}
        onChange={event => setArchiveFilter(event.currentTarget.value)} />
      {failure && archive.items.length > 0 && <PanelFeedback message={failure} retry={retry} retrying={archive.loading} />}
    </div>
    {!!selected.length && <button type="button" disabled={restoring} onClick={() => void restore(selected)}>
      {t("tree.restoreBatch", selected.length)}</button>}
    <div className="archive-results panel-scroll-body">
      <div aria-live="polite">{outcomes.map((value, index) => <div key={index}>{value}</div>)}</div>
      {!archive.items.length && (failure ? <ListFeedback kind="error" message={failure} retry={retry} retrying={archive.loading} />
        : archive.loading ? <ListFeedback kind="loading" message={t('thread.archive.loadingSessions')} />
        : <ListFeedback kind="empty" icon="archive" message={t(archiveQuery ? 'thread.archive.noSessionMatches' : 'thread.archive.noSessions')} />)}
      {archive.items.map(item => <div className="archive-session-row row-with-actions" key={item.node_id}>
        <input type="checkbox" disabled={restoring} aria-label={t("tree.sessionSelection", item.name)}
          checked={checked.get(item.node_id) === item.node_revision}
          onChange={event => {
            const next = new Map(checked);
            if (event.currentTarget.checked) next.set(item.node_id, item.node_revision);
            else next.delete(item.node_id);
            setChecked(next);
          }} />
        <TooltipButton type="button" className="button-with-icon" tooltipMode="list" tooltip={[
          item.name, item.archive_parent_path && t('thread.archive.originalLocation', item.archive_parent_path),
          item.archived_at ? t('thread.archive.archivedAt', formatDateTime(item.archived_at)) : null,
        ].filter(Boolean).join('\n')}
          onClick={() => onOpen(item.node_id)}>
          <span className="codicon codicon-archive" aria-hidden="true" /><span className="resource-label">{item.name}</span>
          {item.archive_parent_path ? <small className="resource-label">{item.archive_parent_path}</small> : null}
        </TooltipButton>
        <TooltipButton type="button" className="row-end-action" tooltip={t('thread.archive.restoreSession')} aria-label={t('thread.archive.restoreSession')}
          disabled={restoring} onClick={() => void restore([item])}>
          <span className="codicon codicon-discard" aria-hidden="true" />
        </TooltipButton>
        <TooltipButton type="button" className="row-end-action" tooltip={t('navigation.sessions.delete')} aria-label={t('navigation.sessions.delete')}
          onClick={() => onDelete(item.node_id)}>
          <span className="codicon codicon-trash" aria-hidden="true" />
        </TooltipButton>
      </div>)}
      {archive.cursor ? <button type="button" disabled={archive.loading} onClick={() => void archive.read(archive.cursor,
        (observedRevision.current ?? 0) > (pageRevision.current ?? 0))}>{t('thread.archive.more')}</button> : null}
    </div>
  </>;
}

export class NavigationSurface {
  private onStale?: (stale: boolean) => void;
  private navigationActions?: SessionNavigationActions;
  private catalogReveal?: CatalogRevealRequest;
  private archiveMount?: HTMLElement;
  private readonly surface: ReactSurface;
  private readonly archiveMenu: SearchDropdown;
  private readonly render: (request?: CatalogRevealRequest) => void;
  private reveal?: AbortController;
  private workspaceActions?: WorkspaceActionHandlers;
  private actionsReady?: DeferredPromise<WorkspaceActionHandlers>;
  private sessionActions?: SessionActionHandlers;
  private sessionActionsReady?: DeferredPromise<SessionActionHandlers>;
  constructor(container: HTMLElement, editors: IEditorService, groups: IEditorGroupsService, notifications: INotificationService, storage: IStorageService, commands: ICommandService,
    instantiation: IInstantiationService, onDiagnostic?: (message: string) => void) {
    this.archiveMenu = new SearchDropdown(instantiation.invokeFunction(accessor => accessor.get(ILayoutService)));
    this.surface = instantiation.createInstance(ReactSurface, container, [...productStyles, style], onDiagnostic);
    const showForkWorkspaceMenu: ShowForkWorkspaceMenu = (anchor, options) =>
      this.surface.openSearchDropdown<(typeof options.items)[number]>(anchor, { ...options, searchLabel: t('workbench.workspace.search') });
    const bindWorkspaceActions = (actions?: WorkspaceActionHandlers) => {
      this.workspaceActions = actions;
      if (actions && this.actionsReady) { void this.actionsReady.complete(actions); this.actionsReady = undefined; }
    };
    const bindSessionActions = (actions?: SessionActionHandlers) => {
      this.sessionActions = actions;
      if (actions && this.sessionActionsReady) { void this.sessionActionsReady.complete(actions); this.sessionActionsReady = undefined; }
    };
    const bindNavigationActions = (actions?: SessionNavigationActions) => { this.navigationActions = actions; };
    this.render = (catalogReveal = this.catalogReveal) => { this.catalogReveal = catalogReveal; this.surface.render(<WarmConfirmProvider><NavigationView instantiation={instantiation} onStale={this.onStale} editors={editors} groups={groups}
      notifications={notifications} storage={storage} commands={commands} bindWorkspaceActions={bindWorkspaceActions} bindSessionActions={bindSessionActions}
      bindNavigationActions={bindNavigationActions} catalogReveal={catalogReveal}
      archiveMount={this.archiveMount} archiveMenu={this.archiveMenu} showForkWorkspaceMenu={showForkWorkspaceMenu}
      revealFolder={(target, nodeId, revision) => this.revealNode(target, nodeId, true, revision)} /></WarmConfirmProvider>); };
    this.render();
  }
  focus(): void { this.surface.focus('.session-resource-main-action, button'); }
  attach(container: HTMLElement, onStale: (stale: boolean) => void) {
    this.onStale = onStale;
    this.surface.attach(container);
    this.render();
    return () => {
      if (this.onStale !== onStale) return;
      this.onStale = undefined;
      this.render();
    };
  }
  mountArchive(container: HTMLElement): HTMLElement { return this.surface.portalMount(container); }
  showArchive(mount?: HTMLElement): void {
    if (!mount) this.archiveMenu.close();
    this.archiveMount = mount;
    this.render();
  }
  async runNavigationAction(action: keyof SessionNavigationActions): Promise<void> {
    if (!this.navigationActions) throw new Error(t('workbench.workspaceAction.navigationUnavailable'));
    await this.navigationActions[action]();
  }
  async runWorkspaceAction(action: keyof WorkspaceActionHandlers, workspaceKey: string, assertAccess: () => void): Promise<void> {
    if (!this.workspaceActions) await (this.actionsReady ??= new DeferredPromise<WorkspaceActionHandlers>()).p;
    assertAccess();
    if (!this.workspaceActions) throw new Error(t('navigation.workspace.navigationClosedAction'));
    await this.workspaceActions[action](workspaceKey);
  }
  async runSessionAction(request: SessionActionInvocation): Promise<void> {
    if (!this.sessionActions) await (this.sessionActionsReady ??= new DeferredPromise<SessionActionHandlers>()).p;
    const { action, sessionId, workspaceKey, assertAccess } = request;
    assertAccess();
    if (!this.sessionActions) throw new Error(t('navigation.sessions.navigationClosedAction'));
    if (action === 'fork') await this.sessionActions.fork(sessionId, workspaceKey, assertAccess, request.source);
    else await this.sessionActions[action](sessionId, request.title, workspaceKey, assertAccess);
  }
  revealNode(target: GatewayWorkspaceRequestTarget, nodeId: string, focus: boolean, minimumCatalogRevision?: number, sessionSignal?: AbortSignal): Promise<void> {
    this.reveal?.abort(new Error(t('navigation.catalog.revealSuperseded')));
    const controller = this.reveal = new AbortController();
    const cancel = () => controller.abort(sessionSignal?.reason);
    sessionSignal?.addEventListener('abort', cancel, { once: true });
    return new Promise<void>((complete, fail) => {
      controller.signal.addEventListener('abort', () => fail(controller.signal.reason), { once: true });
      this.render({ target, nodeId, focus, minimumCatalogRevision, kind: sessionSignal ? 'session' : 'folder', signal: controller.signal, complete, fail });
    }).finally(() => {
      sessionSignal?.removeEventListener('abort', cancel);
      controller.abort();
      if (this.reveal === controller) this.reveal = undefined;
    });
  }
  dispose(): void {
    this.navigationActions = undefined;
    this.reveal?.abort(new Error(t('navigation.sessions.navigationClosed')));
    if (this.actionsReady) void this.actionsReady.error(new Error(t('navigation.workspace.navigationClosedAction')));
    if (this.sessionActionsReady) void this.sessionActionsReady.error(new Error(t('navigation.sessions.navigationClosedAction')));
    this.sessionActions = undefined;
    this.workspaceActions = undefined;
    this.archiveMenu.dispose();
    this.surface.dispose();
  }
}
