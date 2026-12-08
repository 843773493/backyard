import { setDefaultGatewayWorkspace } from '../../../../web/src/gatewayApi.js';
import { listArchivedSessions } from '../../../../web/src/api/session/sessionCatalogOperations.js';
import { useArchiveFilter, useArchivePage } from './useArchivePage.js';
import { t } from '../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, workspaceOwnerFromKey } from "../../../../web/src/api/workspaceIdentity.js";
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { createPortal } from 'react-dom';
import AgentSessionsPanel, { type SessionNavigationActions } from '../../../../web/src/components/panels/sessionPanels/AgentSessionsPanel.js';
import WarmConfirmProvider, { useWarmConfirm } from '../../../../web/src/components/shell/WarmConfirmProvider.js';
import SessionNameDialog from '../../../../web/src/components/overlays/SessionNameDialog.js';
import ModalDialog from '../../../../web/src/components/overlays/ModalDialog.js';
import SessionContextForkDialog from '../../../../web/src/components/overlays/SessionContextForkDialog.js';
import ChannelBindingDialog from '../../../../web/src/components/workspace/gateway/channels/ChannelBindingDialog.js';
import WorkspaceMigrationDialog from '../../../../web/src/components/workspace/WorkspaceMigrationDialog.js';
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
import type { AddRemoteGatewayConnectionRequest, GatewayRuntimeGroupRequest, GatewayWorkspace, Session } from '../../../../web/src/types/backend.js';
import { IEditorService, ACTIVE_GROUP, SIDE_GROUP } from '../../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { EditorsOrder, type IEditorIdentifier } from '../../../upstream/src/vs/workbench/common/editor.js';
import type { IEditorGroupsService } from '../../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import type { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { IStorageService, WillSaveStateReason } from '../../../upstream/src/vs/platform/storage/common/storage.js';
import type { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { DeferredPromise } from '../../../upstream/src/vs/base/common/async.js';
import { ThreadInput } from '../threadInput.js';
import { threadAttention } from '../threadAttention.js';
import { ThreadPane, type ThreadEditorOptions } from '../threadPane.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { ReactSurface } from '../../react/surface.js';
import { productStyles } from '../../react/productStyles.js';
import { useNavigationRuntime } from './useNavigationRuntime.js';
import { useManagedBackendConfirmation } from '../../../../web/src/hooks/gatewayWorkspace/useManagedBackendConfirmation.js';
import { sessionScopeKey } from '../../../../web/src/state/session/sessionScope.js';
import style from './navigationView.css?text';
import type { CatalogRevealRequest } from '../../../../web/src/hooks/sessionResourceExplorer/useCatalogReveal.js';
import { workspaceActionCommands, type WorkspaceActionHandlers } from '../../search/workspaceActions.js';
import { sessionActionCommands, type SessionAction, type SessionActionHandlers } from '../../search/sessionActions.js';
import type { SessionForkSourceSelection } from '../../../../web/src/hooks/shell/useSessionForkDialog.js';
import { formatDateTime } from '../../../../web/src/utils/format.js';

function NavigationView({ editors, groups, notifications, storage, commands, bindWorkspaceActions, bindSessionActions, bindGatewayActions, bindNavigationActions, catalogReveal, archiveMount, revealFolder }: {
  editors: IEditorService; groups: IEditorGroupsService; notifications: INotificationService;
  storage: IStorageService;
  commands: ICommandService;
  bindWorkspaceActions: (actions?: WorkspaceActionHandlers) => void;
  bindSessionActions: (actions?: SessionActionHandlers) => void;
  bindGatewayActions: (actions?: GatewayNavigationActions) => void;
  bindNavigationActions: (actions?: SessionNavigationActions) => void;
  catalogReveal?: CatalogRevealRequest;
  archiveMount?: HTMLElement;
  revealFolder: (target: GatewayWorkspace, nodeId: string, revision: number) => Promise<void>;
}) {
  const confirm = useWarmConfirm();
  const [archiveWorkspace, setArchiveWorkspace] = useState<string | null>(null);
  const [archiveVersions, setArchiveVersions] = useState<ReadonlyMap<string, number>>(new Map());
  const invalidateArchive = useCallback((key: string) => setArchiveVersions(previous => {
    const next = new Map(previous);
    next.set(key, (previous.get(key) ?? 0) + 1);
    return next;
  }), []);
  const [migrationSourceKey, setMigrationSource] = useState<string | null>(null);
  const [workspaceDetails, setWorkspaceDetails] = useState<WorkspaceDetailsTarget | null>(null);
  const [diagnostic, setDiagnostic] = useState<{ title: string; detail: string } | null>(null);
  const [channelTarget, setChannelTarget] = useState<(GatewayWorkspaceRequestTarget & { session_id: string; entryGatewayId: string; sessionTitle?: string; workspaceName: string }) | null>(null);
  const unreadSessions = useSyncExternalStore(threadAttention.subscribe, threadAttention.unreadSessions);
  const [selectedSessionKey, setSelectedSessionKey] = useState<string | null>(() => {
    const input = editors.activeEditor;
    return input instanceof ThreadInput && input.owner.workspaceKey
      ? sessionScopeKey(input.owner.workspaceKey, input.owner.sessionId) : null;
  });
  const gesture = useRef({ pinned: false, sideBySide: false });
  const openRequests = useRef(new Map<number, symbol>());
  const created = useCallback(async (session: Session, workspaceKey: string | null) => {
    if (!workspaceKey || !session.thread_id) throw new Error(t('navigation.sessions.createdReceiptMissing'));
    await editors.openEditor(new ThreadInput({ ...workspaceContext.ownerFor(workspaceKey, session.workspace_id),
      sessionId: session.session_id, threadId: session.thread_id, title: session.title }), { pinned: true });
  }, [editors]);
  const notifyError = useCallback((message: string) => { notifications.error(message); }, [notifications]);
  const refreshEditors = useCallback(async (target: GatewayWorkspaceRequestTarget, signal: AbortSignal) => {
    const key = gatewayWorkspaceKey(target);
    invalidateArchive(key);
    const snapshot = workspaceContext.getSnapshot();
    const workspace = snapshot.workspaces.find(item => gatewayWorkspaceKey(item) === key);
    if (!workspace || !snapshot.gatewayId) throw new Error(t('navigation.catalog.editorOwnerMissing'));
    const owner = gatewayWorkspaceOwner(workspace);
    const matchingEditors = () => editors.getEditors(EditorsOrder.SEQUENTIAL).filter((entry): entry is IEditorIdentifier & { editor: ThreadInput } =>
      entry.editor instanceof ThreadInput && entry.editor.owner.gatewayId === owner.gatewayId
        && entry.editor.owner.workspaceId === owner.workspaceId);
    const sessionIds = new Set(matchingEditors().map(({ editor }) => editor.owner.sessionId));
    await Promise.all([...sessionIds].map(async sessionId => {
      let session: Session;
      try {
        session = await getSession(0, sessionId, gatewayWorkspaceKey(target), { signal });
      } catch (cause) {
        signal.throwIfAborted();
        if (!isSessionUnavailableError(cause)) throw cause;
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
  }, [editors, storage, invalidateArchive]);
  const runtime = useNavigationRuntime(created, notifyError, refreshEditors);
  const selectionIntent = runtime.selectionIntentRef;
  const { state, setStatus, reportError, setActiveSession, clearActiveSession } = runtime;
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
  const archivedTarget = state.gatewayWorkspaces.find(item => gatewayWorkspaceKey(item) === archiveWorkspace)
    ?? state.gatewayWorkspaces.find(item => gatewayWorkspaceKey(item) === state.activeGatewayWorkspaceId)
    ?? (state.gatewayWorkspaces.length === 1 ? state.gatewayWorkspaces[0] : undefined);
  const archiveKey = archivedTarget ? gatewayWorkspaceKey(archivedTarget) : null;
  const observedArchive = archiveMount && archivedTarget?.status === 'ready' ? archivedTarget : undefined;
  useEffect(() => {
    if (observedArchive) void runtime.catalog.openWorkspace(observedArchive).catch(cause => reportError(String(cause)));
  }, [observedArchive, runtime.catalog, reportError]);
  const openArchive = useCallback((workspaceKey: string) => {
    setArchiveWorkspace(workspaceKey);
    void commands.executeCommand('boxteam.archivedSessions.focus').catch(cause => reportError(String(cause)));
  }, [commands, reportError]);
  const showWorkspaceDetails = useCallback(async (workspaceKey: string) => {
    requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, workspaceKey);
    if (!state.browserViewScope) throw new Error(t('workbench.managementTarget.gatewayNotReady'));
    setWorkspaceDetails({ workspaceKey, entryGatewayId: state.browserViewScope });
  }, [state.gatewayWorkspaces, state.browserViewScope]);
  useEffect(() => onGatewayTokenInvalidated(0, () => {
    setArchiveWorkspace(null);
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
  const backendActions = useManagedBackendConfirmation({ apiPort: 0,
    onStart: runtime.startManagedGatewayWorkspaceBackend, onStop: runtime.stopManagedGatewayWorkspaceBackend,
    onSafeRestart: runtime.safeRestartManagedGatewayWorkspaceBackend, onForceRestart: runtime.forceRestartManagedGatewayWorkspaceBackend,
    onRefresh: runtime.refreshGatewayState });
  useEffect(() => {
    bindWorkspaceActions({ activate: id => runtime.activateGatewayWorkspace(id), reconnect: runtime.reconnectGatewayWorkspace, start: backendActions.start,
      stop: backendActions.stop, safeRestart: backendActions.safeRestart, forceRestart: backendActions.forceRestart, details: showWorkspaceDetails });
    return () => bindWorkspaceActions();
  }, [bindWorkspaceActions, runtime.activateGatewayWorkspace, runtime.reconnectGatewayWorkspace, backendActions.start, backendActions.stop, backendActions.safeRestart, backendActions.forceRestart, showWorkspaceDetails]);
  useEffect(() => {
    bindGatewayActions({ addRemoteGatewayConnection: runtime.addRemoteGatewayConnection, refresh: runtime.refreshGatewayState });
    return () => bindGatewayActions();
  }, [bindGatewayActions, runtime.addRemoteGatewayConnection, runtime.refreshGatewayState]);
  const activateWorkspace = useCallback((id: string) => commands.executeCommand<void>(workspaceActionCommands.activate, workspaceOwnerFromKey(id)), [commands]);
  const reconnectWorkspace = useCallback((id: string) => commands.executeCommand<void>(workspaceActionCommands.reconnect, workspaceOwnerFromKey(id)), [commands]);
  const manageBackend = useCallback((id: string) => commands.executeCommand<void>(workspaceActionCommands.manageBackend, workspaceOwnerFromKey(id)), [commands]);
  const detailsWorkspace = useCallback((id: string) => commands.executeCommand<void>(workspaceActionCommands.details, workspaceOwnerFromKey(id)), [commands]);
  const openWorkspaceSettings = async (workspace: GatewayWorkspace, connectionId?: string) => {
    const current = requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, gatewayWorkspaceOwner(workspace));
    if (current.connection_kind === 'remote_gateway' && !current.remote_gateways.some(connection => connection.gateway_connection_id === connectionId)) {
      throw new Error(t('workbench.workspaceAction.identityChanged'));
    }
    await commands.executeCommand('boxteam.settings.openTarget', { gateway_id: current.gateway_id, name: current.name,
      connection_kind: current.connection_kind, gateway_connection_id: connectionId }, { workspace_id: current.workspace_id });
  };
  const openWorkspaceLogs = async (workspace: GatewayWorkspace, connectionId?: string) => {
    const current = requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, gatewayWorkspaceOwner(workspace));
    if (current.connection_kind === 'remote_gateway' && !current.remote_gateways.some(connection => connection.gateway_connection_id === connectionId)) {
      throw new Error(t('workbench.workspaceAction.identityChanged'));
    }
    await commands.executeCommand('boxteam.gateway.diagnostics', { gateway_id: current.gateway_id, gateway_connection_id: connectionId,
      name: current.name, connection_kind: current.connection_kind }, current.workspace_id);
  };
  useEffect(() => { if (state.status) console.info(t('navigation.statusPrefix'), state.status); }, [state.status]);
  const openSession = useCallback(async (workspaceKey: string, sessionId: string, options = gesture.current) => {
    selectionIntent.current++;
    // 树选择是展示态；点击即反馈，读取失败时仍保留选择，不伪造业务 Session。
    setSelectedSessionKey(sessionScopeKey(workspaceKey, sessionId));
    // 发起组作为原生选组起点，不强制写入锁定组。
    const group = groups.activeGroup.id;
    const preferredGroup = options.sideBySide ? SIDE_GROUP : ACTIVE_GROUP;
    const request = Symbol();
    openRequests.current.set(group, request);
    const session = await setActiveSession(workspaceKey, sessionId);
    // Session DTO 已携带 catalog 冻结的 main Thread，不再串行查询同一身份。
    if (session.session_id !== sessionId || !session.thread_id) throw new Error(t('workbench.session.mainThreadOwnerMismatch'));
    if (openRequests.current.get(group) !== request) return;
    const editorOptions: ThreadEditorOptions = { pinned: options.pinned, sourceGroup: group, boxteamSession: session };
    await editors.openEditor(new ThreadInput({ ...workspaceContext.ownerFor(workspaceKey, session.workspace_id),
      sessionId, threadId: session.thread_id, title: session.title }), editorOptions, preferredGroup);
  }, [editors, groups, setActiveSession, selectionIntent]);
  useEffect(() => {
    let selection: { group: number; editor: typeof editors.activeEditor } | undefined;
    const update = () => {
      const input = editors.activeEditor;
      const group = groups.activeGroup.id;
      // 恢复编辑器也会再次发出活动事件；只有实际 Tab／分组改变才取消目录打开。
      if (selection?.group === group && selection.editor === input) return;
      selectionIntent.current++;
      selection = undefined;
      setSelectedSessionKey(input instanceof ThreadInput && input.owner.workspaceKey
        ? sessionScopeKey(input.owner.workspaceKey, input.owner.sessionId) : null);
      openRequests.current.clear();
      clearActiveSession();
      const pane = editors.activeEditorPane;
      // 冷恢复先撤销旧打开意图，等所属 Pane 完成后才使用已解析的路由。
      if (input instanceof ThreadInput && (!(pane instanceof ThreadPane) || pane.threadTarget?.input !== input)) return;
      selection = { group, editor: input };
      // 原版在 ThreadPane.setInput 完成后发布活动事件，owner 已由所属 Pane 解析。
      if (input instanceof ThreadInput) void setActiveSession(input.owner.workspaceKey, input.owner.sessionId).catch(cause => {
        if (editors.activeEditor === input && groups.activeGroup.id === group) reportError(String(cause));
      });
    };
    update();
    const listener = editors.onDidActiveEditorChange(update);
    return () => listener.dispose();
  }, [editors, groups, setActiveSession, clearActiveSession, reportError, selectionIntent]);
  const actions = useSessionCatalogActions({ apiPort: 0, activeGatewayWorkspaceId: state.activeGatewayWorkspaceId,
    activeSessionId: state.currentSession?.session_id ?? null,
    gatewayWorkspaces: state.gatewayWorkspaces, confirm, setStatus, onError: reportError, sessionCatalogOutboxRuntime: runtime.catalog, activateGatewayWorkspace: runtime.activateGatewayWorkspace,
    createSession: runtime.createSession, openWorkspaceSession: openSession, removeGatewayWorkspace: runtime.removeGatewayWorkspace,
    deleteSession: runtime.deleteSession, renameSession: runtime.renameSession, forkSessionContext: runtime.forkSessionContext,
    readSessionSelectionIntent: () => runtime.selectionIntentRef.current, setSessionParent: runtime.setSessionParent,
    onForkCreated: async (_source, result, intent, notice) => {
      if (notice) notifications.info(notice);
      if (selectionIntent.current !== intent) return;
      const target = requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, { gatewayId: result.target_gateway_id, workspaceId: result.session.workspace_id });
      const editorOptions: ThreadEditorOptions = { pinned: true };
      await editors.openEditor(new ThreadInput({ gatewayId: result.target_gateway_id, workspaceKey: gatewayWorkspaceKey(target), workspaceId: result.session.workspace_id,
        sessionId: result.session.session_id, threadId: result.thread_id,
        title: result.creation_kind === 'new_child_thread' ? result.title : result.session.title }), editorOptions);
    },
  });
  const copySession = useSessionInformationClipboard(0);
  const copyWorkspace = useWorkspaceInformationClipboard(state.gatewayWorkspaces);
  useEffect(() => {
    bindSessionActions({ rename: (id, title, key, assertAccess) => actions.openRenameDialog(id, title, key, assertAccess), delete: actions.removeSession,
      suggestName: (id, title, key, assertAccess) => actions.openRenameDialog(id, title, key, assertAccess, true),
      fork: (id, _title, key, assertAccess, source) => actions.forkSession(key, id, source, { assertAccess }) });
    return () => bindSessionActions();
  }, [bindSessionActions, actions.openRenameDialog, actions.removeSession, actions.forkSession]);
  const runSessionAction = (action: SessionAction, sessionId: string, _title: string, workspaceKey: string) => {
    void commands.executeCommand(sessionActionCommands[action], { owner: workspaceOwnerFromKey(workspaceKey), sessionId })
      .catch(cause => reportError(String(cause)));
  };
  return <div className="native-session-navigation" onClickCapture={event => { gesture.current = { pinned: event.detail > 1, sideBySide: event.altKey }; }}>
    <AgentSessionsPanel onActionsChange={bindNavigationActions} catalogReveal={catalogReveal} apiPort={0} sessions={state.sessions} currentSessionId={state.currentSession?.session_id ?? ''}
      currentSessionWorkspaceId={state.currentSessionWorkspaceId}
      selectedSessionKey={selectedSessionKey}
      onSelectSession={id => { if (state.activeGatewayWorkspaceId) void openSession(state.activeGatewayWorkspaceId, id).catch(cause => reportError(String(cause))); }}
      onRenameSession={(...args) => runSessionAction('rename', ...args)}
      onSuggestSessionName={(...args) => runSessionAction('suggestName', ...args)}
      onDeleteSession={(...args) => runSessionAction('delete', ...args)} onSetSessionParent={actions.changeSessionParent}
      onForkSessionContext={(workspaceKey, sessionId) => commands.executeCommand(sessionActionCommands.fork, { owner: workspaceOwnerFromKey(workspaceKey), sessionId })}
      onArchiveSession={(key, sessionId) => runtime.setSessionArchived(key, sessionId, true)}
      onOpenArchivedSessions={openArchive}
      onBindChannel={async (workspaceKey, sessionId) => {
        const route = requireGatewayWorkspaceRequestTarget(state.gatewayWorkspaces, workspaceKey);
        if (!state.browserViewScope) throw new Error(t('channels.identityChanged'));
        if (route.status !== 'ready') throw new Error(t('workbench.sessionAction.workspaceUnavailable', route.status));
        setChannelTarget({ gateway_id: route.gateway_id, workspace_id: route.workspace_id,
          session_id: sessionId, entryGatewayId: state.browserViewScope, sessionTitle: state.sessions.find(item => item.session_id === sessionId && item.workspace_id === route.workspace_id)?.title, workspaceName: route.name });
      }}
      onStatusChange={setStatus} onError={reportError} onOpenDiagnostic={(title, detail) => setDiagnostic({ title, detail })}
      isOpen workspaceName={state.workspaceName ?? ''} gatewayWorkspaces={state.gatewayWorkspaces} gatewayWorkspacesStale={state.gatewayWorkspacesStale}
      activeGatewayWorkspaceId={state.activeGatewayWorkspaceId} removingGatewayWorkspaceIds={state.removingGatewayWorkspaceIds}
      workspaceSwitching={state.workspaceSwitching} onActivateWorkspace={activateWorkspace} onSetWorkspaceParent={runtime.setWorkspaceParent}
      onRefreshWorkspaceSessions={runtime.refreshGatewayWorkspaceSessions} onRemoveWorkspace={actions.removeWorkspace}
      onSetDefaultWorkspace={setDefaultWorkspace} onMigrateWorkspace={setMigrationSource}
      onAddWorkspace={runtime.addManagedGatewayWorkspace} onOpenGatewayControl={() => {
        void commands.executeCommand('boxteam.gateway.connections').catch(cause => reportError(String(cause)));
      }}
      workspaceDetails={workspaceDetails} onCloseWorkspaceDetails={() => setWorkspaceDetails(current => current === workspaceDetails ? null : current)}
      onOpenWorkspaceDetails={detailsWorkspace} onOpenWorkspaceSettings={openWorkspaceSettings} onOpenWorkspaceLogs={openWorkspaceLogs}
      onReconnectWorkspace={reconnectWorkspace} onManageBackend={manageBackend}
      onRenameWorkspace={runtime.renameGatewayWorkspace}
      onCopySessionInformation={copySession} onCopyWorkspaceInformation={copyWorkspace} onSelectWorkspaceSession={openSession}
      onPinSession={(workspaceKey, sessionId) => { void openSession(workspaceKey, sessionId, { pinned: true, sideBySide: gesture.current.sideBySide }).catch(cause => reportError(String(cause))); }}
      sessionAttachmentSummaries={state.sessionAttachmentSummaries}
      activeJobIdsBySession={state.activeJobIdsBySession} unreadSessionKeys={unreadSessions}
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
      {state.gatewayWorkspaces.length > 1 ? <select aria-label={t('thread.archive.workspace')} value={archiveKey ?? ''}
        onChange={event => setArchiveWorkspace(event.currentTarget.value)}>
        {!archiveKey && <option value="" disabled>{t('thread.archive.workspace')}</option>}
        {state.gatewayWorkspaces.map(workspace => {
          const key = gatewayWorkspaceKey(workspace);
          return <option key={key} value={key}>{workspace.name}</option>;
        })}
      </select> : null}
      {archiveKey && archivedTarget?.status === 'ready' ? <ArchivedSessionList key={archiveKey} target={archivedTarget}
        revision={archiveVersions.get(archiveKey)}
        onOpen={sessionId => void openSession(archiveKey, sessionId, { pinned: true, sideBySide: false }).catch(cause => reportError(String(cause)))}
        onRestore={sessionId => void runtime.setSessionArchived(archiveKey, sessionId, false).catch(cause => reportError(String(cause)))}
        onDelete={(sessionId, title) => runSessionAction('delete', sessionId, title, archiveKey)}
      /> : <p>{archivedTarget ? t('workbench.sessionAction.workspaceUnavailable', archivedTarget.status)
        : t(state.isBootstrapping ? 'thread.archive.loadingSessions' : 'thread.archive.noWorkspace')}</p>}
    </section>, archiveMount) : null}
    {migrationSource ? <WorkspaceMigrationDialog key={migrationSourceKey} apiPort={0} source={migrationSource}
      workspaces={state.gatewayWorkspaces} onClose={() => setMigrationSource(null)}
      onReveal={(target, nodeId, revision) => { void revealFolder(target, nodeId, revision).catch(cause => reportError(String(cause))); }} /> : null}
    <SessionNameDialog key={actions.nameDialog ? JSON.stringify([actions.nameDialog.workspaceId, actions.nameDialog.sessionId]) : undefined} open={actions.nameDialog !== null} title={t('navigation.sessions.rename')} label={t('navigation.sessions.name')} initialValue={actions.nameDialog?.initialTitle ?? ''}
      confirmText={t('navigation.save')} submitting={actions.nameDialogSubmitting} error={actions.nameDialogError}
      suggest={actions.nameDialog?.suggest} onCancel={actions.closeNameDialog} onSubmit={actions.submitNameDialog} />
    <SessionContextForkDialog state={actions.forkDialog} workspaces={state.gatewayWorkspaces} onCancel={actions.closeForkDialog} onSubmit={actions.submitForkDialog} onSelectionChange={actions.updateForkDialogSelection} />
    {channelTarget ? <ChannelBindingDialog key={JSON.stringify(channelTarget)} target={channelTarget} onClose={() => setChannelTarget(null)} /> : null}
    {diagnostic ? <ModalDialog className="workspace-dialog" aria-label={diagnostic.title}
      initialFocus="button" onClose={() => setDiagnostic(null)}>
      <header className="workspace-dialog-header">
        <h2>{diagnostic.title}</h2>
        <button type="button" className="workspace-dialog-icon-button" aria-label={t('navigation.diagnostic.close')}
          onClick={() => setDiagnostic(null)}><span className="codicon codicon-close" aria-hidden="true" /></button>
      </header>
      <pre className="native-navigation-diagnostic">{diagnostic.detail}</pre>
    </ModalDialog> : null}
  </div>;
}

function ArchivedSessionList({ target, revision, onOpen, onRestore, onDelete }: {
  target: GatewayWorkspaceRequestTarget;
  revision?: number;
  onOpen: (sessionId: string) => void;
  onRestore: (sessionId: string) => void;
  onDelete: (sessionId: string, title: string) => void;
}) {
  const { filter: archiveFilter, setFilter: setArchiveFilter, query: archiveQuery } = useArchiveFilter();
  const readArchive = useCallback((cursor: string | undefined, signal: AbortSignal) =>
    listArchivedSessions(0, target, { query: archiveQuery, cursor, signal }), [target, archiveQuery]);
  const archive = useArchivePage(true, revision, readArchive);
  return <>
    <input type="search" className="archive-filter" aria-label={t('thread.archive.searchSessions')}
      placeholder={t('thread.archive.searchSessions')} value={archiveFilter} maxLength={512}
      onChange={event => setArchiveFilter(event.currentTarget.value)} />
    {archive.loading && archive.items.length === 0 ? <p role="status">{t('thread.archive.loadingSessions')}</p> : null}
    {archive.error ? <p className="bt-error-notice" role="alert">{archive.error} <button type="button" className="button-with-icon bt-error-action" onClick={() => void archive.read()}>{t('thread.archive.retry')}</button></p> : null}
    {!archive.loading && !archive.error && archive.items.length === 0 ? <p>{t(archiveQuery ? 'thread.archive.noSessionMatches' : 'thread.archive.noSessions')}</p> : null}
    {archive.items.map(item => <div className="archive-session-row row-with-actions" key={item.node_id}>
      <button type="button" className="button-with-icon" title={[
        item.archive_parent_path ? `${item.archive_parent_path} / ${item.name}` : item.name,
        item.archived_at ? t('thread.archive.archivedAt', formatDateTime(item.archived_at)) : null,
      ].filter(Boolean).join('\n')}
        onClick={() => onOpen(item.node_id)}>
        <span className="codicon codicon-archive" aria-hidden="true" /><span>{item.name}</span>
        {item.archive_parent_path ? <small>{item.archive_parent_path}</small> : null}
      </button>
      <button type="button" className="row-end-action" title={t('thread.archive.restoreSession')} aria-label={t('thread.archive.restoreSession')}
        onClick={() => onRestore(item.node_id)}>
        <span className="codicon codicon-discard" aria-hidden="true" />
      </button>
      <button type="button" className="row-end-action" title={t('navigation.sessions.delete')} aria-label={t('navigation.sessions.delete')}
        onClick={() => onDelete(item.node_id, item.name)}>
        <span className="codicon codicon-trash" aria-hidden="true" />
      </button>
    </div>)}
    {archive.cursor ? <button type="button" disabled={archive.loading} onClick={() => void archive.read(archive.cursor)}>{t('thread.archive.more')}</button> : null}
  </>;
}

export interface GatewayNavigationActions {
  addRemoteGatewayConnection: (payload: AddRemoteGatewayConnectionRequest) => Promise<void>;
  refresh: () => Promise<void>;
}

export class NavigationSurface {
  private navigationActions?: SessionNavigationActions;
  private catalogReveal?: CatalogRevealRequest;
  private archiveMount?: HTMLElement;
  private readonly surface: ReactSurface;
  private readonly render: (request?: CatalogRevealRequest) => void;
  private gatewayActions?: GatewayNavigationActions;
  private gatewayReady?: DeferredPromise<GatewayNavigationActions>;
  private reveal?: AbortController;
  private workspaceActions?: WorkspaceActionHandlers;
  private actionsReady?: DeferredPromise<WorkspaceActionHandlers>;
  private sessionActions?: SessionActionHandlers;
  private sessionActionsReady?: DeferredPromise<SessionActionHandlers>;
  constructor(container: HTMLElement, editors: IEditorService, groups: IEditorGroupsService, notifications: INotificationService, storage: IStorageService, commands: ICommandService,
    onDiagnostic?: (message: string) => void) {
    this.surface = new ReactSurface(container, [...productStyles, style], onDiagnostic);
    const bindWorkspaceActions = (actions?: WorkspaceActionHandlers) => {
      this.workspaceActions = actions;
      if (actions && this.actionsReady) { void this.actionsReady.complete(actions); this.actionsReady = undefined; }
    };
    const bindSessionActions = (actions?: SessionActionHandlers) => {
      this.sessionActions = actions;
      if (actions && this.sessionActionsReady) { void this.sessionActionsReady.complete(actions); this.sessionActionsReady = undefined; }
    };
    const bindGatewayActions = (actions?: GatewayNavigationActions) => {
      this.gatewayActions = actions;
      if (actions && this.gatewayReady) { void this.gatewayReady.complete(actions); this.gatewayReady = undefined; }
    };
    const bindNavigationActions = (actions?: SessionNavigationActions) => { this.navigationActions = actions; };
    this.render = (catalogReveal = this.catalogReveal) => { this.catalogReveal = catalogReveal; this.surface.render(<WarmConfirmProvider><NavigationView editors={editors} groups={groups}
      notifications={notifications} storage={storage} commands={commands} bindWorkspaceActions={bindWorkspaceActions} bindSessionActions={bindSessionActions}
      bindGatewayActions={bindGatewayActions} bindNavigationActions={bindNavigationActions} catalogReveal={catalogReveal}
      archiveMount={this.archiveMount}
      revealFolder={(target, nodeId, revision) => this.revealFolder(target, nodeId, true, revision)} /></WarmConfirmProvider>); };
    this.render();
  }
  focus(): void { this.surface.focus('.session-resource-main-action, button'); }
  attach(container: HTMLElement): void { this.surface.attach(container); }
  mountArchive(container: HTMLElement): HTMLElement { return this.surface.portalMount(container); }
  showArchive(mount?: HTMLElement): void {
    this.archiveMount = mount;
    this.render();
  }
  async runNavigationAction(action: keyof SessionNavigationActions): Promise<void> {
    if (!this.navigationActions) throw new Error(t('workbench.workspaceAction.navigationUnavailable'));
    await this.navigationActions[action]();
  }
  async runWorkspaceAction(action: keyof WorkspaceActionHandlers, workspaceKey: string, assertAccess: () => void, request?: GatewayRuntimeGroupRequest): Promise<void> {
    if (!this.workspaceActions) await (this.actionsReady ??= new DeferredPromise<WorkspaceActionHandlers>()).p;
    assertAccess();
    if (!this.workspaceActions) throw new Error(t('navigation.workspace.navigationClosedAction'));
    await this.workspaceActions[action](workspaceKey, request);
  }
  async runGatewayAction(action: 'refresh' | AddRemoteGatewayConnectionRequest, assertAccess: () => void): Promise<void> {
    if (!this.gatewayActions) await (this.gatewayReady ??= new DeferredPromise<GatewayNavigationActions>()).p;
    assertAccess();
    if (!this.gatewayActions) throw new Error(t('workbench.workspaceAction.navigationUnavailable'));
    if (action === 'refresh') await this.gatewayActions.refresh();
    else await this.gatewayActions.addRemoteGatewayConnection(action);
  }
  async runSessionAction(action: SessionAction, sessionId: string, title: string, workspaceKey: string, assertAccess: () => void, source?: SessionForkSourceSelection): Promise<void> {
    if (!this.sessionActions) await (this.sessionActionsReady ??= new DeferredPromise<SessionActionHandlers>()).p;
    assertAccess();
    if (!this.sessionActions) throw new Error(t('navigation.sessions.navigationClosedAction'));
    await this.sessionActions[action](sessionId, title, workspaceKey, assertAccess, source);
  }
  revealFolder(target: GatewayWorkspaceRequestTarget, nodeId: string, focus: boolean, minimumCatalogRevision?: number): Promise<void> {
    this.reveal?.abort(new Error(t('navigation.catalog.revealSuperseded')));
    const controller = this.reveal = new AbortController();
    return new Promise<void>((complete, fail) => {
      controller.signal.addEventListener('abort', () => fail(controller.signal.reason), { once: true });
      this.render({ target, nodeId, focus, minimumCatalogRevision, signal: controller.signal, complete, fail });
    }).finally(() => {
      controller.abort();
      if (this.reveal === controller) this.reveal = undefined;
    });
  }
  dispose(): void {
    this.navigationActions = undefined;
    this.reveal?.abort(new Error(t('navigation.sessions.navigationClosed')));
    if (this.actionsReady) void this.actionsReady.error(new Error(t('navigation.workspace.navigationClosedAction')));
    if (this.sessionActionsReady) void this.sessionActionsReady.error(new Error(t('navigation.sessions.navigationClosedAction')));
    if (this.gatewayReady) void this.gatewayReady.error(new Error(t('workbench.workspaceAction.navigationUnavailable')));
    this.gatewayActions = undefined;
    this.sessionActions = undefined;
    this.workspaceActions = undefined;
    this.surface.dispose();
  }
}
