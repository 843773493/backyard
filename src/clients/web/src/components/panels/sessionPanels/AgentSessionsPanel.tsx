import { formatNumber, t } from '../../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey } from "../../../api/workspaceIdentity";
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type {
  AddManagedGatewayWorkspaceRequest,
  GatewayWorkspace,
  Session,
  WebUiSessionSidebarSettings,
} from '../../../types/backend';
import type { SessionAttachmentSummary } from '../../../types/frontend';
import { sessionScopeKey } from '../../../state/session/sessionScope';
import type { AgentSessionsPreferences } from '../../../state/uiSettings/preferences';
import {
  stableUiSettingIds,
  toggleUiSettingId,
} from '../../../state/uiSettings/preferences';
import AgentSessionsContextMenus, {
  type SessionContextMenu,
  type WorkspaceContextMenu,
} from '../../agentSessions/AgentSessionsContextMenus';
import AgentSessionsSessionTree from '../../agentSessions/AgentSessionsSessionTree';
import { useAgentSessionsTreeState } from '../../agentSessions/useAgentSessionsTreeState';
import WorkspaceRenameDialog from '../../workspace/WorkspaceRenameDialog';
import WorkspaceDetailsDialog, { type WorkspaceDetailsTarget } from '../../workspace/WorkspaceDetailsDialog';
import WorkspaceAddDialog from '../../workspace/WorkspaceAddDialog';
import WarmActionDialog from '../../overlays/WarmActionDialog';
import type {
  SessionCatalogOutboxRuntime,
  SessionCatalogOutboxSnapshot,
} from '../../../hooks/session/sessionCatalogOutboxRuntime';
import {
  WORKSPACE_SECTION_RECENT_LIMIT,
  buildTimeSections,
  buildWorkspaceSections,
  sortSessions,
} from '../../agentSessions/agentSessionsUtils';
import type { SessionResourceExplorerActions } from '../../agentSessions/SessionResourceExplorer';
import { errorMessage, isErrorReported } from "../../../utils/errorMessage";
import type { CatalogRevealRequest } from '../../../hooks/sessionResourceExplorer/useCatalogReveal';

const SessionResourceExplorer = React.lazy(
  () => import('../../agentSessions/SessionResourceExplorer'),
);

/** 导航只公布操作，标题栏与右键菜单由原生 Workbench 承载。 */
export interface SessionNavigationActions extends SessionResourceExplorerActions {
  createSession: () => Promise<void>;
  search: () => void;
  addWorkspace: () => void;
}

interface AgentSessionsPanelProps {
  onActionsChange: (actions?: SessionNavigationActions) => void;
  catalogReveal?: CatalogRevealRequest;
  apiPort: number;
  sessions: Session[];
  currentSessionId: string;
  currentSessionWorkspaceId: string | null;
  currentSessionConnectionId?: string;
  selectedSessionKey: string | null;
  onSelectSession: (sessionId: string) => void;
  onRenameSession: (sessionId: string, currentTitle: string, workspaceId: string) => void;
  onSuggestSessionName?: (sessionId: string, currentTitle: string, workspaceId: string) => void;
  onDeleteSession: (sessionId: string, currentTitle: string, workspaceId: string) => void;
  onSetSessionParent: (
    workspaceId: string,
    sessionId: string,
    parentSessionId: string | null,
  ) => Promise<void>;
  onForkSessionContext: (
    workspaceId: string,
    sourceSessionId: string,
  ) => Promise<void>;
  onArchiveSession?: (workspaceId: string, sessionId: string) => Promise<void>;
  onOpenArchivedSessions?: (workspaceId: string, gatewayConnectionId?: string) => void;
  onBindChannel?: (workspaceKey: string, sessionId: string) => Promise<void>;
  onStatusChange: (message: string) => void;
  onError: (message: string) => void;
  onOpenDiagnostic: (title: string, detail: string) => void;
  isOpen: boolean;
  workspaceName: string;
  gatewayWorkspaces: GatewayWorkspace[];
  gatewayWorkspacesStale: boolean;
  activeGatewayWorkspaceId: string | null;
  removingGatewayWorkspaceIds: ReadonlySet<string>;
  workspaceSwitching: boolean;
  onActivateWorkspace: (workspaceId: string) => Promise<void>;
  onSetWorkspaceParent: (
    workspaceId: string,
    parentWorkspaceId: string | null,
  ) => Promise<void>;
  onRefreshWorkspaceSessions: (workspaceId: string) => Promise<void>;
  onRemoveWorkspace: (workspaceId: string, workspaceName: string) => void;
  onAddWorkspace: (payload: AddManagedGatewayWorkspaceRequest) => Promise<void>;
  onOpenGatewayControl: () => void;
  workspaceDetails: WorkspaceDetailsTarget | null;
  onCloseWorkspaceDetails: () => void;
  onOpenWorkspaceDetails: (workspaceKey: string) => Promise<void>;
  onOpenWorkspaceSettings: (workspace: GatewayWorkspace, connectionId?: string) => Promise<void>;
  onOpenWorkspaceLogs: (workspace: GatewayWorkspace, connectionId?: string) => Promise<void>;
  onReconnectWorkspace: (workspaceId: string) => Promise<void>;
  onManageBackend: (workspaceId: string) => Promise<void>;
  onSetDefaultWorkspace?: (workspaceId: string) => Promise<void>;
  onMigrateWorkspace?: (workspaceId: string) => void;
  onRenameWorkspace: (workspaceId: string, name: string) => Promise<string>;
  onCopySessionInformation: (
    workspaceId: string,
    sessionId: string,
  ) => Promise<void>;
  onCopyWorkspaceInformation: (workspaceId: string) => Promise<void>;
  onSelectWorkspaceSession: (workspaceId: string, sessionId: string) => void | Promise<void>;
  onPinSession?: (workspaceId: string, sessionId: string) => void;
  sessionAttachmentSummaries: Map<string, SessionAttachmentSummary>;
  runningSessionKeys: ReadonlySet<string>;
  unreadSessionKeys: ReadonlySet<string>;
  onCreateSession: (workspaceId?: string | null, parentNodeId?: string) => Promise<void>;
  onCreateSessionFolder: (
    workspaceId: string,
    parentNodeId: string | null,
    name: string,
  ) => Promise<void>;
  onSessionFolderDeleted: (
    workspaceId: string,
    deletedCurrentSession: boolean,
  ) => Promise<void>;
  catalogRefreshVersions: ReadonlyMap<string, number>;
  sessionCatalogOutboxRuntime?: SessionCatalogOutboxRuntime | null;
  sessionCatalogOutboxSnapshot?: SessionCatalogOutboxSnapshot;

  flexRatio: number;
  preferences: AgentSessionsPreferences;
  onPreferencesChange: (
    updater: (
      current: WebUiSessionSidebarSettings,
    ) => Partial<WebUiSessionSidebarSettings>,
  ) => void;
}

export default function AgentSessionsPanel({
  onActionsChange,
  catalogReveal,
  apiPort,
  sessions,
  currentSessionId,
  currentSessionWorkspaceId,
  currentSessionConnectionId,
  selectedSessionKey,
  onSelectSession,
  onRenameSession,
  onSuggestSessionName,
  onDeleteSession,
  onSetSessionParent,
  onForkSessionContext,
  onBindChannel, onArchiveSession, onOpenArchivedSessions,
  onStatusChange,
  onError,
  onOpenDiagnostic,
  isOpen,
  workspaceName,
  gatewayWorkspaces,
  gatewayWorkspacesStale,
  activeGatewayWorkspaceId,
  removingGatewayWorkspaceIds,
  workspaceSwitching,
  onActivateWorkspace,
  onSetWorkspaceParent,
  onRefreshWorkspaceSessions,
  onRemoveWorkspace,
  onAddWorkspace,
  onOpenGatewayControl,
  workspaceDetails,
  onCloseWorkspaceDetails,
  onOpenWorkspaceDetails,
  onOpenWorkspaceSettings,
  onOpenWorkspaceLogs,
  onReconnectWorkspace,
  onManageBackend,
  onSetDefaultWorkspace,
  onMigrateWorkspace,
  onRenameWorkspace,
  onCopySessionInformation,
  onCopyWorkspaceInformation,
  onSelectWorkspaceSession,
  onPinSession,
  sessionAttachmentSummaries,
  runningSessionKeys,
  unreadSessionKeys,
  onCreateSession,
  onCreateSessionFolder,
  onSessionFolderDeleted,
  catalogRefreshVersions,
  sessionCatalogOutboxRuntime,
  sessionCatalogOutboxSnapshot,

  flexRatio,
  preferences,
  onPreferencesChange,
}: AgentSessionsPanelProps) {
  const [contextMenu, setContextMenu] = useState<SessionContextMenu | null>(null);
  const [workspaceContextMenu, setWorkspaceContextMenu] =
    useState<WorkspaceContextMenu | null>(null);
  const [renamingWorkspace, setRenamingWorkspace] =
    useState<GatewayWorkspace | null>(null);
  const [sessionFolderDialog, setSessionFolderDialog] = useState<{
    workspaceId: string;
    parentNodeId: string | null;
    locationName: string;
  } | null>(null);
  const [searchOpen, setSearchOpen] = useState(false);
  const [workspaceAdd, setWorkspaceAdd] = useState<{ parentNodeId?: string } | null>(null);
  const openWorkspaceAdd = useCallback((parentNodeId?: string) => setWorkspaceAdd({ parentNodeId }), []);
  const [searchQuery, setSearchQuery] = useState('');
  const searchInput = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (catalogReveal) { setSearchOpen(false); setSearchQuery(''); }
  }, [catalogReveal]);
  const filterMode = preferences.filterMode;
  const sortMode = preferences.sortMode;
  const groupingMode = preferences.groupingMode;
  const workspaceGroupCapped = preferences.workspaceGroupCapped;
  const collapsedSectionIds = useMemo(
    () => new Set(preferences.collapsedSectionIds),
    [preferences.collapsedSectionIds],
  );
  const {
    collapsedSessionIds,
    expandedRootTreeIds,
    toggleSession,
    toggleRootList,
  } = useAgentSessionsTreeState({
    preferences,
    onPreferencesChange,
  });
  const treeActions = useRef<SessionResourceExplorerActions>();
  useEffect(() => {
    const tree = (): SessionResourceExplorerActions => {
      if (!treeActions.current) throw new Error(t('workbench.workspaceAction.navigationUnavailable'));
      return treeActions.current;
    };
    onActionsChange({
      createSession: () => onCreateSession(),
      search: () => { setSearchOpen(true); searchInput.current?.focus(); },
      addWorkspace: openWorkspaceAdd,
      refresh: () => tree().refresh(),
      collapseAll: () => tree().collapseAll(),
    });
    return () => onActionsChange();
  }, [onActionsChange, onCreateSession, openWorkspaceAdd]);
  const filteredSessions = useMemo(() => {
    const normalizedQuery = searchQuery.trim().toLocaleLowerCase();
    const matchingSessions = sessions.filter((session) => {
      if (filterMode === 'current' && session.session_id !== currentSessionId) {
        return false;
      }
      if (
        filterMode === 'attachments' &&
        !sessionAttachmentSummaries.get(sessionScopeKey(activeGatewayWorkspaceId, session.session_id))?.count
      ) {
        return false;
      }
      if (filterMode === 'named' && session.title_source === 'default') {
        return false;
      }
      if (!normalizedQuery) {
        return true;
      }
      return `${session.title} ${session.session_id}`
        .toLocaleLowerCase()
        .includes(normalizedQuery);
    });
    if (
      currentSessionId &&
      !matchingSessions.some((session) => session.session_id === currentSessionId)
    ) {
      const currentSession = sessions.find(
        (session) => session.session_id === currentSessionId,
      );
      return currentSession ? [currentSession, ...matchingSessions] : matchingSessions;
    }
    return matchingSessions;
  }, [
    activeGatewayWorkspaceId,
    currentSessionId,
    filterMode,
    searchQuery,
    sessionAttachmentSummaries,
    sessions,
  ]);
  const sortedFilteredSessions = useMemo(
    () => sortSessions(filteredSessions, sortMode),
    [filteredSessions, sortMode],
  );
  const sessionSections = useMemo(
    () =>
      groupingMode === 'workspace'
        ? buildWorkspaceSections(sortedFilteredSessions, workspaceName, workspaceGroupCapped)
        : buildTimeSections(sortedFilteredSessions, sortMode),
    [groupingMode, sortMode, sortedFilteredSessions, workspaceGroupCapped, workspaceName],
  );
  const matchingSessionCount = filteredSessions.length;

  useEffect(() => {
    if (!isOpen) {
      setContextMenu(null);
      setWorkspaceContextMenu(null);
    }
  }, [isOpen]);

  const openSessionMenu = (
    session: Session,
    workspaceId: string,
    x: number,
    y: number,
  ) => {
    setWorkspaceContextMenu(null);
    setContextMenu({
      sessionId: session.session_id,
      workspaceId,
      title: session.title || '',
      parentSessionId: session.parent_session_id ?? null,
      x,
      y,
    });
  };
  const openWorkspaceMenu = (workspace: GatewayWorkspace & { gateway_connection_id?: string }, x: number, y: number) => {
    setContextMenu(null);
    setWorkspaceContextMenu({
      workspaceId: gatewayWorkspaceKey(workspace),
      gatewayConnectionId: workspace.gateway_connection_id,
      name: workspace.name,
      removable: workspace.removable && !workspace.system_default,
      isDefault: workspace.connection_kind === "local" && workspace.system_default,
      canSetDefault: workspace.connection_kind === "local" && workspace.managed && workspace.status === "ready",
      canMigrate: workspace.connection_kind === "local" && workspace.managed,
      canManageBackend: workspace.managed && workspace.runtime_action !== "reconnect_remote_gateway",
      status: workspace.status,
      x,
      y,
    });
  };
  const createCatalogSession = (workspaceId: string, locationName: string, parentNodeId?: string) => {
    void onCreateSession(workspaceId, parentNodeId).then(() => {
      onStatusChange(t(parentNodeId ? 'navigation.sessions.createdInFolder' : 'navigation.sessions.createdInWorkspace', locationName));
    }).catch((error: unknown) => {
      if (!isErrorReported(error)) onError(t('navigation.sessions.createInWorkspaceFailed', workspaceId, errorMessage(error)));
    });
  };
  const toggleWorkspaceGroupCapping = (capped: boolean) => {
    onPreferencesChange(() => ({ workspace_group_capped: capped }));
  };
  const toggleSessionSection = (sectionId: string) => {
    onPreferencesChange((current) => ({
      collapsed_section_ids: stableUiSettingIds(
        toggleUiSettingId(current.collapsed_section_ids, sectionId),
      ),
    }));
  };
  return (
    <aside
      className={`agent-sessions-panel${isOpen ? '' : ' preserve-mounted-hidden'}`}
      hidden={!isOpen}
      style={{ flexBasis: 0, flexGrow: flexRatio }}
      data-bt-surface="chrome"
    >
      <div className="agent-sessions-panel-shell">
        <div className="panel-body agent-sessions-panel-body">
          {searchOpen ? (
            <label className="sessions-search-box">
              <input
                ref={searchInput}
                autoFocus
                type="search"
                value={searchQuery}
                onChange={(event) => setSearchQuery(event.target.value)}
                placeholder={t('navigation.search.placeholder')}
                aria-label={t('navigation.search.findSessions')}
                onKeyDown={event => { if (event.key === 'Escape') { setSearchOpen(false); setSearchQuery(''); } }}
              />
            </label>
          ) : null}
          {gatewayWorkspacesStale && gatewayWorkspaces.length > 0 ? (
            // 刷新失败时保留旧列表仅作过渡展示，必须显式告知「这份结构可能已过期」，
            // 不能让用户把陈旧的工作区结构当成当前权威数据。
            <div className="agent-sessions-stale-notice bt-error-notice" role="alert">
              <span className="codicon codicon-warning" aria-hidden="true" />
              <span>{t('navigation.workspace.staleStructure')}</span>
            </div>
          ) : null}

          <React.Suspense fallback={null}>
            <SessionResourceExplorer
              onActionsChange={actions => { treeActions.current = actions; }}
              catalogReveal={catalogReveal}
              apiPort={apiPort}
              workspaces={gatewayWorkspaces}
              activeWorkspaceId={activeGatewayWorkspaceId}
              currentSessionId={currentSessionId}
              currentSessionWorkspaceId={currentSessionWorkspaceId}
              currentSessionConnectionId={currentSessionConnectionId}
              selectedSessionKey={selectedSessionKey}
              searchOpen={searchOpen}
              searchQuery={searchQuery}
              workspaceSwitching={workspaceSwitching}
              removingWorkspaceIds={removingGatewayWorkspaceIds}
              onActivateWorkspace={onActivateWorkspace}
              onSetWorkspaceParent={onSetWorkspaceParent}
              onRefreshWorkspaceSessions={onRefreshWorkspaceSessions}
              onCreateCatalogSession={createCatalogSession}
              onSessionFolderDeleted={onSessionFolderDeleted}
              catalogRefreshVersions={catalogRefreshVersions}
              sessionCatalogOutboxRuntime={sessionCatalogOutboxRuntime}
              sessionCatalogOutboxSnapshot={sessionCatalogOutboxSnapshot}
              onSelectSession={onSelectWorkspaceSession}
              onCloseSearch={() => { setSearchOpen(false); setSearchQuery(''); }}
              onPinSession={onPinSession}
              onStatusChange={onStatusChange}
              onOpenDiagnostic={onOpenDiagnostic}
              onOpenWorkspaceMenu={openWorkspaceMenu}
              onOpenSessionMenu={openSessionMenu}
              runningSessionKeys={runningSessionKeys}
              unreadSessionKeys={unreadSessionKeys}
              onRequestAddWorkspace={openWorkspaceAdd}
              onOpenConnectionManager={onOpenGatewayControl}
              onReconnectWorkspace={onReconnectWorkspace}
              onManageBackend={onManageBackend}
            />
          </React.Suspense>

          {gatewayWorkspaces.length === 0 && matchingSessionCount > 0 ? (
            <section className="agent-sessions-section agent-sessions-list-section">
              {sessionSections.map((section) => {
                const collapsed = collapsedSectionIds.has(section.id);
                return (
                  <section className="agent-sessions-session-section" key={section.id}>
                    <button
                      type="button"
                      className={`agent-sessions-section-title${collapsed ? ' collapsed' : ''}`}
                      aria-expanded={!collapsed}
                      onClick={() => toggleSessionSection(section.id)}
                    >
                      <span
                        className={`codicon agent-sessions-section-chevron codicon-chevron-${collapsed ? "right" : "down"}`}
                        aria-hidden="true"
                      />
                      <span className="agent-sessions-section-label">{section.label}</span>
                    </button>
                    {!collapsed ? (
                      <>
                        <AgentSessionsSessionTree
                          sessions={section.sessions}
                          sortMode={sortMode}
                          currentSessionId={currentSessionId}
                          active
                          workspaceId={
                            activeGatewayWorkspaceId
                          }
                          runningSessionKeys={runningSessionKeys}
                          unreadSessionKeys={unreadSessionKeys}
                          treeId={`section:${section.id}`}
                          collapsedSessionIds={collapsedSessionIds}
                          showAllRoots={expandedRootTreeIds.has(
                            `section:${section.id}`,
                          )}
                          onSelectSession={onSelectSession}
                          onToggleSession={toggleSession}
                          onToggleShowAllRoots={toggleRootList}
                          onOpenMenu={(session, x, y) =>
                            openSessionMenu(
                              session,
                              activeGatewayWorkspaceId ?? (() => { throw new Error(t('navigation.sessions.menuOwnerMissing')); })(),
                              x,
                              y,
                            )
                          }
                        />
                        {groupingMode === 'workspace' && section.showMoreCount > 0 ? (
                          <button
                            type="button"
                            className="session-show-more-button"
                            onClick={() => toggleWorkspaceGroupCapping(false)}
                          >
                            {t('navigation.sessions.showAllRemaining', formatNumber(section.showMoreCount))}
                          </button>
                        ) : null}
                        {groupingMode === 'workspace' &&
                        !workspaceGroupCapped &&
                        section.totalCount > WORKSPACE_SECTION_RECENT_LIMIT ? (
                          <button
                            type="button"
                            className="session-show-more-button"
                            onClick={() => toggleWorkspaceGroupCapping(true)}
                          >
                            {t('navigation.filter.recentOnly')}
                          </button>
                        ) : null}
                      </>
                    ) : null}
                  </section>
                );
              })}
            </section>
          ) : null}
        </div>
        <AgentSessionsContextMenus
          sessionMenu={contextMenu}
          workspaceMenu={workspaceContextMenu}
          onCloseSessionMenu={() => setContextMenu(null)}
          onCloseWorkspaceMenu={() => setWorkspaceContextMenu(null)}
          onRenameSession={onRenameSession}
          onSuggestSessionName={onSuggestSessionName}
          onDeleteSession={onDeleteSession}
          onUnbindSession={(sessionId, workspaceId) => {
            void onSetSessionParent(workspaceId, sessionId, null).catch(
              (error: unknown) => {
                if (isErrorReported(error)) return;
                const message = errorMessage(error);
                onError(t('navigation.sessions.unbindFailed', workspaceId, sessionId, message));
              },
            );
          }}
          onBindClipboardSession={(sessionId, parentSessionId, workspaceId) =>
            onSetSessionParent(workspaceId, sessionId, parentSessionId)
          }
          onForkSessionContext={onForkSessionContext}
          onBindChannel={onBindChannel}
          onArchiveSession={onArchiveSession} onOpenArchivedSessions={onOpenArchivedSessions}
          onCreateCatalogSession={createCatalogSession}
          canCreateChildSession={!!contextMenu && !workspaceSwitching && !removingGatewayWorkspaceIds.has(contextMenu.workspaceId)
            && gatewayWorkspaces.some(workspace => gatewayWorkspaceKey(workspace) === contextMenu.workspaceId && workspace.status === "ready")}
          onRequestCreateSessionFolder={(workspaceId, parentNodeId, locationName) => {
            setSessionFolderDialog({ workspaceId, parentNodeId, locationName });
          }}
          onCopySessionInformation={onCopySessionInformation}
          onRenameWorkspace={(workspaceId) => {
            const workspace = gatewayWorkspaces.find(
              (candidate) => gatewayWorkspaceKey(candidate) === workspaceId,
            );
            if (!workspace) {
              onError(t('navigation.workspace.renameUnknown', workspaceId));
              return;
            }
            setRenamingWorkspace(workspace);
          }}
          onCopyWorkspaceInformation={onCopyWorkspaceInformation}
          onOpenWorkspaceDetails={onOpenWorkspaceDetails}
          onRemoveWorkspace={onRemoveWorkspace}
          onSetDefaultWorkspace={onSetDefaultWorkspace}
          onMigrateWorkspace={onMigrateWorkspace}
          onManageBackend={onManageBackend}
          onStatusChange={onStatusChange}
          onError={onError}
        />
        <WorkspaceRenameDialog
          workspace={renamingWorkspace}
          onClose={() => setRenamingWorkspace(null)}
          onSubmit={onRenameWorkspace}
        />
        {workspaceDetails ? <WorkspaceDetailsDialog key={workspaceDetails.workspaceKey} target={workspaceDetails}
          workspaces={gatewayWorkspaces} onClose={onCloseWorkspaceDetails} onOpen={onActivateWorkspace}
          onRename={setRenamingWorkspace} onRemove={onRemoveWorkspace}
          onOpenSettings={onOpenWorkspaceSettings} onOpenLogs={onOpenWorkspaceLogs} /> : null}
        <WorkspaceAddDialog
          open={workspaceAdd !== null}
          apiPort={apiPort}
          workspaces={gatewayWorkspaces}
          onClose={() => setWorkspaceAdd(null)}
          onOpenConnectionManager={onOpenGatewayControl}
          onAdd={payload => onAddWorkspace({ ...payload, navigation_parent_node_id: workspaceAdd?.parentNodeId })}
        />
        <WarmActionDialog
          open={sessionFolderDialog !== null}
          title={t('navigation.folder.newSessionFolder')}
          description={sessionFolderDialog
            ? t('navigation.folder.createLocation', sessionFolderDialog.locationName)
            : undefined}
          inputLabel={t('navigation.folder.name')}
          initialValue={t('navigation.folder.newName')}
          confirmText={t('navigation.create')}
          onClose={() => setSessionFolderDialog(null)}
          onConfirm={async (name) => {
            if (!sessionFolderDialog) {
              throw new Error(t('navigation.folder.createTargetExpired'));
            }
            if (sessionFolderDialog.workspaceId !== activeGatewayWorkspaceId) {
              await onActivateWorkspace(sessionFolderDialog.workspaceId);
            }
            await onCreateSessionFolder(
              sessionFolderDialog.workspaceId,
              sessionFolderDialog.parentNodeId,
              name,
            );
            onStatusChange(t('navigation.folder.createPending', name));
          }}
        />
      </div>
    </aside>
  );
}
