import { BROWSE_BROWSER_CAPTURES, CHOOSE_BROWSER_HTML, OPEN_BROWSER_EDITOR } from "../resources/browserEditor.js";
import { gatewayWorkspaceKey } from "../../../web/src/api/workspaceIdentity.js";
import { t } from '../../../shared/core/i18n/index.js';
import { registerInputDropTarget } from '../../upstream/src/vs/workbench/browser/dnd.js';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import WorkspaceEditorHeader, { orderedWorkspaceTabs } from '../../../web/src/components/workspace/WorkspaceEditorHeader.js';
import WorkspaceAuxiliaryPanel, { type WorkspaceAuxiliaryTab } from '../../../web/src/components/workspace/WorkspaceAuxiliaryPanel.js';
import ResourcePanel from '../../../web/src/components/panels/resourceTree/ResourcePanel.js';
import WorkspaceAttachmentPreview from '../../../web/src/components/workspace/preview/WorkspaceAttachmentPreview.js';
import WorkspaceRuntimePreviewArea, { type WorkspaceRuntimePreviewTab } from '../../../web/src/components/workspace/WorkspaceRuntimePreviewArea.js';
import { useThreadSessionRuntime } from '../../../web/src/hooks/session/useThreadSessionRuntime.js';
import { useSessionResourceObservation } from '../../../web/src/hooks/session/useSessionResourceLoader.js';
import { resourceThreadAssociations } from '../../../web/src/state/display/workspaceResourceDisplay.js';
import { createSessionConnection } from '../../../web/src/api/gateway/sessionConnections.js';
import { buildGatewayAttachUrl } from '../../../web/src/utils/attachUrls.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { workspaceFileUri } from '../workspace/workspaceFiles.js';
import { changeFileUri } from '../resources/readonlyDocuments.js';
import { ThreadInput } from './threadInput.js';
import type { AttachmentRef, InternalDisplayProvenance } from '../../../web/src/types/backend.js';
import type { ChildThreadForkPoint } from '../../../web/src/components/panels/sessionPanels/ChildThreadConversation.js';
import { SIDE_GROUP, type IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { resourceActionCommand } from '../resources/runtimeActions.js';
import { TaskView } from './taskView.js';
import type { TaskViewIntent } from '../../../web/src/components/workspace/persistentTasks/PersistentTasks.js';
import NodeDebugWorkbench from '../../../web/src/components/nodeDebug/NodeDebugWorkbench.js';
import { useNodeDebugController } from '../../../web/src/hooks/nodeDebug/useNodeDebugController.js';
import { revealWorkspaceFileEntry } from '../../../web/src/api/workspaceFilesystem.js';
import { sendTeamExecutionSteer } from '../../../web/src/api/session/sessionMessages.js';
import { useArchiveFilter, useArchivePage } from './navigation/useArchivePage.js';
import ChildThreadPanel, { ChildThreadRowButton } from '../../../web/src/components/panels/sessionPanels/ChildThreadPanel.js';
import type { useChildThreadLoader } from '../../../web/src/hooks/session/useChildThreadLoader.js';
import { changeChildThreadMembership, controlTeamTask, createSessionTeam, listTeamMembershipChanges, listThreadDirectory } from '../../../web/src/api/session/sessions.js';
import { useChildThreadConversation } from '../../../web/src/hooks/sessionTurnHistory/useChildThreadConversation.js';
import WorkspaceFilePreviewArea from '../../../web/src/components/workspace/WorkspaceFilePreviewArea.js';
import type { useWorkspacePreviewTabs } from '../../../web/src/hooks/workspace/useWorkspacePreviewTabs.js';
import type { FileOpenMenuHandler } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTreeContextMenu.js';
import type { ResourceAction, ResourceThreadRef } from '../../../web/src/api/workspaceResources.js';

type Runtime = ReturnType<typeof useThreadSessionRuntime>;
const resourceTab: Record<ThreadInput['resourceTab'], WorkspaceAuxiliaryTab> = { files: 'files', changes: 'changes', tasks: 'goal', connections: 'resources', threads: 'threads', debug: 'debug' };
export function reportResourceStatus(message: string): void { console.info('会话资源：', message); }

function registerFileDropTarget(element: HTMLElement): () => void {
  const registration = registerInputDropTarget(element);
  return () => registration.dispose();
}

/** 文件树、变更审阅和资源操作均使用旧前端完整组件。 */
export function ResourceView({ input, runtime, editors, groupId, commands, active, attachment, filePreview, ratio, onUpdate, onFileOpenMenu, reportRequest, taskIntent, onForkThread, onError,
  childrenSnapshot: children, archiveScope, onToggleArchiveScope, teamFilter, onTeamFilterChange, onBrowserViewChange }: {
  input: ThreadInput; runtime: Runtime; editors: IEditorService; groupId: number; commands: ICommandService; active: boolean; attachment: AttachmentRef | null; ratio: number; onUpdate: () => void;
  filePreview: ReturnType<typeof useWorkspacePreviewTabs>;
  onFileOpenMenu: FileOpenMenuHandler;
  reportRequest: InternalDisplayProvenance | null;
  taskIntent?: TaskViewIntent;
  onForkThread: (threadId: string, point: ChildThreadForkPoint) => void;
  onError: (message: string) => void;
  childrenSnapshot: ReturnType<typeof useChildThreadLoader>;
  archiveScope: boolean;
  onToggleArchiveScope: () => void;
  teamFilter: string;
  onTeamFilterChange: (filter: string) => void;
  onBrowserViewChange: (view: "closed" | "shown" | "maximized") => void;
}) {
  const owner = input.owner;
  const { state, content } = runtime;
  const tab = resourceTab[input.resourceTab];
  const [order, setOrder] = useState<WorkspaceAuxiliaryTab[]>(['files', 'changes', 'goal', 'debug', 'resources', 'threads']);
  const resourceTabs = useMemo(() => orderedWorkspaceTabs(order), [order]);
  const [search, setSearch] = useState(false);
  const [collapse, setCollapse] = useState(0);
  const [fileTreeSettingsVersion, setFileTreeSettingsVersion] = useState(0);
  const [expanded, setExpanded] = useState(input.fileTreeExpandedPaths);
  const persistExpanded = (paths: string[]) => { input.fileTreeExpandedPaths = paths; setExpanded(paths); };
  const [preview, setPreview] = useState<WorkspaceRuntimePreviewTab | null>(null);
  const [browserMaximized, setBrowserMaximized] = useState(false);
  const focusResourceTab = useRef(false);
  const browser = tab === 'resources' && input.resourcesVisible && preview?.previewType === 'browser' ? preview : null;
  useEffect(() => {
    if (!browser) focusResourceTab.current = false;
    onBrowserViewChange(browser ? browserMaximized ? 'maximized' : 'shown' : 'closed');
  }, [browser, browserMaximized, onBrowserViewChange]);
  const selectTab = (value: WorkspaceAuxiliaryTab) => {
    input.resourceTab = value === 'goal' ? 'tasks' : value === 'resources' ? 'connections' : value;
    onUpdate();
  };
  const thread = { session_id: owner.sessionId, thread_id: owner.threadId };
  const visible = input.resourcesVisible && active;
  const [markdownSource, setMarkdownSource] = useState(false);
  const filePreviewVisible = tab === 'files' && filePreview.visible;
  const debug = useNodeDebugController({ apiPort: 0, workspaceId: owner.workspaceKey, sessionId: owner.sessionId,
    threadId: owner.threadId, enabled: visible && tab === 'debug', onStatusChange: reportResourceStatus });
  const threadsVisible = visible && tab === 'threads';
  const selection = state.threadSelection;
  const sessionArchived = Boolean(selection?.session_archived_at);
  const showDirectory = archiveScope || sessionArchived;
  const { filter, setFilter, query } = useArchiveFilter();
  const readArchive = useCallback((cursor: string | undefined, signal: AbortSignal) =>
    listThreadDirectory(0, owner.workspaceKey, owner.sessionId, { scope: archiveScope ? 'archived' : 'all', query, cursor, signal }),
    [owner.workspaceKey, owner.sessionId, archiveScope, query]);
  const archive = useArchivePage(threadsVisible && showDirectory && runtime.archiveConfirmed,
    `${selection?.session_node_revision}:${selection?.thread_catalog_revision}`, readArchive);
  const { setArchived } = runtime;
  const archiveButton = <div className="child-thread-team-actions">
    <button type="button" className="child-thread-team-control button-with-icon" aria-pressed={archiveScope}
      onClick={onToggleArchiveScope}>
      <span className="codicon codicon-archive" aria-hidden="true" />
      {t(archiveScope ? 'thread.archive.showActive' : 'thread.archive.threads')}
    </button>
  </div>;
  const loadMembershipChanges = useCallback((teamId: string, signal: AbortSignal) =>
    listTeamMembershipChanges(0, owner.workspaceKey, owner.sessionId, teamId, signal), [owner.workspaceKey, owner.sessionId]);
  const childConversation = useChildThreadConversation({ apiPort: 0, workspaceId: owner.workspaceKey, sessionId: owner.sessionId,
    threads: children.threads, enabled: threadsVisible });
  const { selectThreadForOwner } = childConversation;
  useEffect(() => {
    if (!reportRequest) return;
    if (reportRequest.source_session_id !== owner.sessionId || !reportRequest.source_thread_id || !reportRequest.source_turn_id) throw new Error(t('thread.resources.reportOwnerMismatch'));
    selectThreadForOwner({ workspaceId: owner.workspaceKey, sessionId: owner.sessionId }, reportRequest.source_thread_id, 'report', reportRequest.source_turn_id);
  }, [reportRequest, owner.workspaceKey, owner.sessionId, selectThreadForOwner]);
  useEffect(() => {
    if (!visible) return;
    if (tab === 'changes') void content.refreshSessionChanges(owner.sessionId, input.selectedChangesetId);
  }, [tab, visible, owner.sessionId, input.selectedChangesetId, content.refreshSessionChanges]);
  useSessionResourceObservation({ apiPort: 0, active: visible && tab === 'resources', workspaceId: owner.workspaceKey,
    sessionId: owner.sessionId, refresh: content.refreshSessionResources, onStatusChange: reportResourceStatus });
  const openRuntime = (kind: 'terminal' | 'browser', id: string, created = false) => {
    const path = `${kind}://${id}`;
    const attachUrl = buildGatewayAttachUrl(kind, owner.workspaceKey, id, true, thread);
    const base = { path, name: id, attachUrl: kind === 'browser' && created ? `${attachUrl}#follow-window` : attachUrl };
    setBrowserMaximized(false);
    setPreview(kind === 'terminal' ? { ...base, previewType: kind, terminalId: id } : { ...base, previewType: kind, browserId: id });
    input.resourceTab = 'connections'; onUpdate();
  };
  const resourceItems = state.sessionResources.filter(item => {
    if (item.kind === 'terminal' || item.kind === 'browser') return resourceThreadAssociations(item).some(candidate => candidate.session_id === owner.sessionId && candidate.thread_id === owner.threadId);
    return item.metadata.thread_id === owner.threadId || (!item.metadata.thread_id && state.currentSession?.thread_id === owner.threadId);
  });
  const controlOwnerResource = async (id: string, action: ResourceAction, target: ResourceThreadRef = thread) => {
    const revision = resourceItems.find(item => item.resource_id === id)?.metadata.owner_revision;
    try {
      if (typeof revision !== 'number') throw new Error(t('thread.resources.revisionMissing'));
      await commands.executeCommand(resourceActionCommand(action), { owner: { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId },
        resource: { resource_id: id, owner_revision: revision }, thread: target });
    } finally { await content.refreshSessionResources(owner.sessionId, { force: true }); }
  };
  const openThread = (threadId: string, title: string, debug = false) => {
    void editors.openEditor(new ThreadInput({ ...owner, threadId, title }), {
      pinned: true, ...(debug ? { viewState: { resourcesVisible: true, resourceTab: 'debug' } } : {}),
    }, groupId).catch((cause: unknown) => onError(String(cause)));
  };
  if (browser) return <div className="native-thread-resources native-thread-browser" style={{ flexGrow: ratio }}>
    {active ? <WorkspaceRuntimePreviewArea tab={browser} onClose={async () => setPreview(null)}
      onChooseBrowserHtml={() => commands.executeCommand<string | undefined>(CHOOSE_BROWSER_HTML, owner)}
      onBrowseBrowserCaptures={() => void commands.executeCommand(BROWSE_BROWSER_CAPTURES, owner)}
      onOpenBrowserEditor={() => void commands.executeCommand(OPEN_BROWSER_EDITOR, owner, browser.browserId, thread, groupId)
        .then(opened => { if (opened) setPreview(current => current === browser ? null : current); })
        .catch((cause: unknown) => onError(String(cause)))}
      browserView={{ maximized: browserMaximized, resourceTabs,
        onToggleMaximized: () => setBrowserMaximized(value => !value),
        onSelectResourceTab: value => {
          focusResourceTab.current = true;
          setBrowserMaximized(false);
          if (value === 'resources') setPreview(null);
          selectTab(value);
        } }} /> : null}
  </div>;
  return <div className="native-thread-resources" hidden={!input.resourcesVisible} style={{ flexGrow: ratio }}>
    <WorkspaceEditorHeader auxiliaryTab={tab} tabOrder={order} focusSelectedTab={focusResourceTab.current}
      onReorderAuxiliaryTabs={setOrder} onSelectAuxiliaryTab={selectTab} />
    {filePreviewVisible ? <button type="button" className="native-file-tree-back" onClick={() => filePreview.setVisible(false)}>
      <span className="codicon codicon-arrow-left" aria-hidden="true" />{t('workspace.preview.backToTree')}
    </button> : null}
    <div className={`workspace-editor-body${filePreviewVisible ? ' has-shared-preview' : ''}`}>
    {filePreviewVisible ? <WorkspaceFilePreviewArea context="files" visible flexRatio={1} apiPort={0}
      workspaceId={owner.workspaceKey} workspaceName={state.gatewayWorkspaces.find(item => gatewayWorkspaceKey(item) === owner.workspaceKey)?.name ?? ''}
      sessionTitle={state.currentSession?.title ?? owner.title} tabs={filePreview.tabs} activePath={filePreview.activePath}
      loadingPath={filePreview.loadingPath} error={filePreview.error} editingPath={filePreview.editingPath}
      draftContent={filePreview.draftContent} savingPath={filePreview.savingPath} hasUnsavedEdit={filePreview.hasUnsavedEdit}
      markdownSourceVisible={markdownSource} onMarkdownSourceChange={setMarkdownSource}
      onBeginEdit={filePreview.beginWorkspaceFileEdit} onDraftChange={filePreview.setDraftContent}
      onCancelEdit={() => void filePreview.cancelWorkspaceFileEdit()} onSaveEdit={filePreview.saveWorkspaceFileEdit}
      onOpenWorkspacePath={async (path, fragment) => {
        if (fragment) setMarkdownSource(false);
        await filePreview.openWorkspaceFilePath(path, fragment);
      }}
      onOpenInEditor={(path, selection) => {
        const root = resourceFileRootUri(path);
        if (!root) { onError(t('workbench.fileMenu.rootMissing')); return; }
        void editors.openEditor({ resource: workspaceFileUri(owner, path, root), options: {
          pinned: true, sourceGroup: groupId, sideBySideDirection: 'right',
          selection: selection ? { startLineNumber: selection.startLine, startColumn: selection.startColumn ?? 1,
            endLineNumber: selection.endLine } : undefined,
        } }, SIDE_GROUP).catch((cause: unknown) => onError(String(cause)));
      }}
      onClose={() => { if (filePreview.activePath) void filePreview.closeWorkspaceFilePreview(filePreview.activePath); }} /> : null}
    <WorkspaceAuxiliaryPanel visible={input.resourcesVisible} flexRatio={1} tab={tab} apiPort={0} workspaceId={owner.workspaceKey}
      workspaceFileTreeReady={visible} registerFileDropTarget={registerFileDropTarget} workspaceName={state.gatewayWorkspaces.find(item => gatewayWorkspaceKey(item) === owner.workspaceKey)?.name ?? ''}
      sessionId={owner.sessionId} sessionTitle={state.currentSession?.title ?? owner.title} activeFilePath={filePreview.activePath}
      sessionChangesets={state.sessionChangesets} selectedChangesetId={state.selectedChangesetId} activeChangeset={state.activeChangeset}
      sessionChangesLoading={state.sessionChangesLoading} sessionChangesError={state.sessionChangesError} sessionChangesLoadedAt={state.sessionChangesLoadedAt}
      searchOpen={search} collapseVersion={collapse} settingsVersion={fileTreeSettingsVersion}
      expandedFileTreePaths={expanded} onExpandedFileTreePathsChange={persistExpanded}
      onToggleSearch={() => setSearch(value => !value)} onCollapseAll={() => setCollapse(value => value + 1)}
      onSelectSessionChangeset={id => {
        if (input.selectedChangesetId === id) void content.refreshSessionChanges(owner.sessionId, id);
        else { input.selectedChangesetId = id; onUpdate(); }
      }}
      onRefreshSessionChanges={() => void content.refreshSessionChanges(owner.sessionId, state.selectedChangesetId, { refreshList: true })}
      onReviewSessionChangeFile={content.reviewSessionChangeFile}
      onOpenSessionChangeFile={file => {
        const id = state.selectedChangesetId;
        if (!id) { onError(t('thread.resources.changesNotLoaded')); return; }
        void editors.openEditor({ original: { resource: changeFileUri(owner, id, file, 'before') }, modified: { resource: changeFileUri(owner, id, file, 'after') }, label: file.file_path, options: { pinned: true, sourceGroup: groupId } }).catch((cause: unknown) => onError(t('thread.resources.openChangesFailed', String(cause))));
      }}
      onOpenFile={filePreview.openWorkspaceFilePreview} onFileOpenMenu={onFileOpenMenu} onStatusChange={reportResourceStatus}
      attachmentPreview={attachment ? <WorkspaceAttachmentPreview attachment={attachment} apiPort={0} workspaceId={owner.workspaceKey} sessionId={owner.sessionId} threadId={owner.threadId}
        onDirectoryShortcutUpdated={() => setFileTreeSettingsVersion(value => value + 1)} /> : null}
      taskPanel={<TaskView owner={owner} sessionId={owner.sessionId} editors={editors} active={visible && tab === 'goal'} intent={taskIntent} />}
      runtimePreview={preview?.previewType === 'terminal' ? <WorkspaceRuntimePreviewArea tab={preview} onClose={async () => setPreview(null)} /> : null}
      debugPanel={<NodeDebugWorkbench apiPort={0} workspaceId={owner.workspaceKey} sessionId={owner.sessionId}
        threadId={owner.threadId} mainThreadId={state.currentSession?.thread_id ?? null} activeFilePath={null}
        nodeDebugController={debug} sessions={state.currentSession ? [state.currentSession] : []} compact
        onSelectThread={threadId => openThread(threadId, threadId, true)}
        onOpenWorkspacePath={async path => {
          const file = await revealWorkspaceFileEntry(0, path, owner.workspaceKey);
          const root = resourceFileRootUri(file.path);
          if (!root) throw new Error(t('thread.resources.debugRootMissing'));
          await editors.openEditor({ resource: workspaceFileUri(owner, file.path, root), options: { sourceGroup: groupId } });
        }} onStatusChange={reportResourceStatus} />}
      threadPanel={showDirectory ? <section className="panel-view child-thread-panel" aria-busy={archive.loading} aria-label={t('child.panel')}>
        {archiveButton}
        <input type="search" className="archive-filter" aria-label={t('thread.archive.searchThreads')}
          placeholder={t('thread.archive.searchThreads')} value={filter} maxLength={512}
          onChange={event => setFilter(event.currentTarget.value)} />
        {archive.error ? <div className="panel-feedback" role="alert">{archive.error}
          <button type="button" className="button-with-icon bt-error-action" onClick={() => void archive.read()}>{t('thread.archive.retry')}</button>
        </div> : null}
        {archive.items.length === 0 && !archive.loading && !archive.error ? <div className="empty-state">
          {t(archiveScope && !query ? 'thread.archive.noThreads' : 'thread.archive.noMatches')}
        </div> : null}
        <div className="child-thread-list" role="list">
          {archive.items.map(row => <article className="child-thread-item" role="listitem" key={row.thread_id} data-thread-id={row.thread_id}>
            <div className="child-thread-row">
              <ChildThreadRowButton type="button" className="child-thread-main button-with-icon" title={row.thread_id}
                aria-current={row.thread_id === owner.threadId ? 'page' : undefined} onClick={() => openThread(row.thread_id, row.title)}
                actions={!sessionArchived && row.archived_at ? () => [{
                  id: 'restoreThread', label: t('thread.archive.restoreThread'), tooltip: t('thread.archive.restoreThread'), run: () => setArchived(row.thread_id, false),
                }] : undefined}>
                <span className={`child-thread-icon codicon ${row.archived_at ? 'codicon-archive' : 'codicon-git-branch'}`} aria-hidden="true" />
                <span className="child-thread-copy"><strong>{row.kind === 'main' ? t('child.main') : row.title}</strong></span>
                <span className="child-thread-status">{t(sessionArchived ? 'thread.archive.sessionArchived' : 'thread.archive.threadArchived')}</span>
              </ChildThreadRowButton>
            </div>
          </article>)}
        </div>
        {archive.cursor ? <button type="button" disabled={archive.loading} onClick={() => void archive.read(archive.cursor)}>{t('thread.archive.more')}</button> : null}
      </section> : <ChildThreadPanel {...children} archiveButton={archiveButton}
        onArchiveThread={runtime.archiveConfirmed ? threadId => setArchived(threadId, true) : undefined} sessionId={owner.sessionId}
        teamFilter={teamFilter} onTeamFilterChange={onTeamFilterChange}
        onCreateTeam={async name => {
          try {
            const team = await createSessionTeam(0, owner.workspaceKey, owner.sessionId, { name });
            onTeamFilterChange(team.team_id);
          } finally {
            await children.refresh({ silent: true });
          }
        }}
        loadMembershipChanges={threadsVisible ? loadMembershipChanges : undefined}
        submissionScope={threadsVisible ? { port: 0, owner: { workspaceKey: owner.workspaceKey, sessionId: owner.sessionId },
          onAccepted: () => { void children.refresh({ silent: true }); } } : undefined}
        onTaskControl={async (teamId, taskId, action, executionId) => {
          try {
            await controlTeamTask(0, owner.workspaceKey, owner.sessionId, teamId, taskId, action, executionId);
          } finally {
            await children.refresh({ silent: true });
          }
        }}
        onTaskSteer={async (teamId, threadId, executionId, text) => {
          try {
            await sendTeamExecutionSteer(0, { workspaceKey: owner.workspaceKey, sessionId: owner.sessionId, threadId }, executionId, text, [], teamId);
          } catch (error: unknown) {
            await children.refresh({ silent: true });
            throw error;
          }
        }}
        onMembershipChange={async (threadId, teamId, action) => {
          try {
            await changeChildThreadMembership(0, owner.workspaceKey, owner.sessionId, threadId, teamId, action);
          } finally {
            await children.refresh({ silent: true });
          }
        }}
        mainThreadId={state.currentSession?.thread_id ?? null} activeThreadId={owner.threadId}
        conversation={childConversation} onRefresh={() => { void children.refresh(); }}
        onOpenMainThread={() => { if (state.currentSession?.thread_id) openThread(state.currentSession.thread_id, state.currentSession.title); }}
        onOpenThread={child => openThread(child.thread_id, child.title ?? child.thread_id)}
        onForkFromThread={onForkThread} />}
      resourcePanel={<ResourcePanel inlinePreview resources={resourceItems} loading={state.sessionResourcesLoading} error={state.sessionResourcesError}
        loadedAt={state.sessionResourcesLoadedAt} sessionId={owner.sessionId} workspaceId={owner.workspaceKey} mainThread={thread}
        activePreviewPath={preview?.path ?? null} onRefresh={() => void content.refreshSessionResources(owner.sessionId)}
        onControl={(kind, id, action) => (kind === 'terminal' || kind === 'browser') && action === 'cancel'
          ? controlOwnerResource(id, 'stop') : content.controlSessionResource(kind, id, action)}
        onOpenTerminalPreview={id => openRuntime('terminal', id)} onOpenBrowserPreview={id => openRuntime('browser', id)}
        onCloseResourcePreview={async () => setPreview(null)}
        onOwnerControl={controlOwnerResource}
        onCreateConnection={async (kind, target) => {
          if (target.session_id !== owner.sessionId || target.thread_id !== owner.threadId) throw new Error(t('thread.resources.connectionOwnerMismatch'));
          const created = await createSessionConnection(0, owner.workspaceKey, target, kind, { width: 1120, height: 900 });
          const result = await content.refreshSessionResources(owner.sessionId, { force: true });
          if (result !== 'loaded') throw new Error(t('thread.resources.connectionRefreshIncomplete'));
          openRuntime(created.kind, created.resourceId, true);
        }} />} />
    </div>
  </div>;
}
