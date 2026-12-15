import { gatewayWorkspaceKey, workspaceRequestKey, workspaceRequestTargetFromKey } from "../../../web/src/api/workspaceIdentity.js";
import { BROWSE_BROWSER_CAPTURES, CHOOSE_BROWSER_HTML, OPEN_BROWSER_EDITOR } from "../resources/browserEditor.js";
import { t } from '../../../shared/core/i18n/index.js';
import { sessionActionCommands } from '../search/sessionActions.js';
import { useWarmConfirm } from '../../../web/src/components/shell/WarmConfirmProvider.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { copyTextToClipboard } from '../../../web/src/utils/clipboard.js';
import { useThreadDeletion } from '../../../web/src/hooks/session/useThreadDeletion.js';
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
import { withWorkspaceFileConnection, workspaceFileUri } from '../workspace/workspaceFiles.js';
import { ThreadInput, threadOpenOptions } from './threadInput.js';
import type { AttachmentRef } from '../../../web/src/types/backend.js';
import type { ChildThreadForkPoint } from '../../../web/src/components/panels/sessionPanels/ChildThreadConversation.js';
import { SIDE_GROUP, type IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { INotificationService, IStatusHandle } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { resourceActionCommand } from '../resources/runtimeActions.js';
import { TaskView } from './taskView.js';
import type { TaskViewIntent } from '../../../web/src/components/workspace/persistentTasks/PersistentTasks.js';
import { ThreadDebugSummary } from '../debug/threadSummary.js';
import { useArchiveFilter, useArchivePage } from './navigation/useArchivePage.js';
import ChildThreadPanel, { ChildThreadRowButton } from '../../../web/src/components/panels/sessionPanels/ChildThreadPanel.js';
import type { useChildThreadLoader } from '../../../web/src/hooks/session/useChildThreadLoader.js';
import { changeChildThreadMembership, controlTeamTask, createSessionTeam, listTeamMembershipChanges, listThreadDirectory } from '../../../web/src/api/session/sessions.js';
import { useChildThreadConversation } from '../../../web/src/hooks/sessionTurnHistory/useChildThreadConversation.js';
import WorkspaceFilePreviewArea from '../../../web/src/components/workspace/WorkspaceFilePreviewArea.js';
import type { useWorkspacePreviewTabs } from '../../../web/src/hooks/workspace/useWorkspacePreviewTabs.js';
import type { ShowFileTreeMenu } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTreeContextMenu.js';
import type { ResourceAction, ResourceThreadRef } from '../../../web/src/api/workspaceResources.js';

type Runtime = ReturnType<typeof useThreadSessionRuntime>;
const resourceTab: Record<ThreadInput['resourceTab'], WorkspaceAuxiliaryTab> = { files: 'files', tasks: 'goal', connections: 'resources', threads: 'threads', debug: 'debug' };
export function reportResourceStatus(message: string): void { console.info('会话资源：', message); }

function registerFileDropTarget(element: HTMLElement): () => void {
  const registration = registerInputDropTarget(element);
  return () => registration.dispose();
}

/** 复用会话文件树与资源界面，原生编辑器按需读取 Git 差异。 */
export function ResourceView({ input, runtime, editors, groupId, commands, notifications, active, attachment, filePreview, ratio, onUpdate, showFileTreeMenu, taskIntent, onForkThread, onError,
  childrenSnapshot: children, archiveScope, onToggleArchiveScope, teamFilter, onTeamFilterChange, onBrowserViewChange }: {
  input: ThreadInput; runtime: Runtime; editors: IEditorService; groupId: number; commands: ICommandService; active: boolean; attachment: AttachmentRef | null; ratio: number; onUpdate: () => void;
  notifications: INotificationService;
  filePreview: ReturnType<typeof useWorkspacePreviewTabs>;
  showFileTreeMenu: ShowFileTreeMenu;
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
  const requestKey = workspaceRequestKey(owner);
  const { state, content } = runtime;
  const workspaceName = state.gatewayWorkspaces.find(item => gatewayWorkspaceKey(item) === owner.workspaceKey)?.name ?? '';
  const tab = resourceTab[input.resourceTab];
  const [order, setOrder] = useState<WorkspaceAuxiliaryTab[]>(['files', 'goal', 'debug', 'resources', 'threads']);
  const resourceTabs = useMemo(() => orderedWorkspaceTabs(order), [order]);
  const [search, setSearch] = useState(false);
  const [collapse, setCollapse] = useState(0);
  const [fileTreeSettingsVersion, setFileTreeSettingsVersion] = useState(0);
  const [expanded, setExpanded] = useState(input.fileTreeExpandedPaths);
  const persistExpanded = (paths: string[]) => { input.fileTreeExpandedPaths = paths; setExpanded(paths); };
  const [selectionPreview, setPreview] = useState<{ kind: 'terminal' | 'browser'; id: string; followWindow: boolean } | null>(null);
  const { sessionId, threadId } = owner;
  const thread = useMemo(() => ({ session_id: sessionId, thread_id: threadId }), [sessionId, threadId]);
  const preview = useMemo<WorkspaceRuntimePreviewTab | null>(() => {
    if (!selectionPreview) return null;
    const { kind, id, followWindow } = selectionPreview;
    const attachUrl = buildGatewayAttachUrl(kind, requestKey, id, true, thread);
    const base = { path: `${kind}://${id}`, name: id, attachUrl: followWindow ? `${attachUrl}#follow-window` : attachUrl };
    return kind === 'terminal' ? { ...base, previewType: kind, terminalId: id } : { ...base, previewType: kind, browserId: id };
  }, [selectionPreview, requestKey, thread]);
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
  const visible = input.resourcesVisible && active;
  const [markdownSource, setMarkdownSource] = useState(false);
  const filePreviewVisible = tab === 'files' && filePreview.visible;
  const threadsVisible = visible && tab === 'threads';
  const selection = state.threadSelection;
  const sessionArchived = runtime.availability.archived === "session";
  const showDirectory = archiveScope || sessionArchived;
  const { filter, setFilter, query } = useArchiveFilter();
  const readArchive = useCallback((cursor: string | undefined, signal: AbortSignal) =>
    listThreadDirectory(0, requestKey, owner.sessionId, { scope: archiveScope ? 'archived' : 'all', query, cursor, signal }),
    [requestKey, owner.sessionId, archiveScope, query]);
  const archive = useArchivePage(threadsVisible && showDirectory && runtime.availability.connection === null,
    `${selection?.session_node_revision}:${selection?.thread_catalog_revision}`, readArchive);
  const { setArchived } = runtime;
  const confirm = useWarmConfirm();
  const { deletion, submit, retry } = useThreadDeletion(requestKey, owner.sessionId);
  const confirmingDeletion = useRef(false);
  const removeThread = async (threadId: string, title: string) => {
    if (confirmingDeletion.current || deletion?.submitting || deletion?.unknown || deletion?.receipt?.state === 'deleting') return;
    confirmingDeletion.current = true;
    try {
      const { session_node_revision, thread_catalog_revision } = runtime.availability.requireAction('delete');
      if (!await confirm({ title: t('thread.deletion.action'), message: t('thread.deletion.confirm', title),
        confirmText: t('navigation.delete'), danger: true })) return;
      runtime.availability.requireAction('delete');
      let parentProgress: IStatusHandle | undefined;
      await submit({ threadId, title, request: {
        operation_id: `op_${crypto.randomUUID().replaceAll('-', '')}`,
        expected_session_node_revision: session_node_revision, expected_thread_catalog_revision: thread_catalog_revision,
      } }, receipt => {
        parentProgress?.close();
        // 所属会话逻辑删除时，主侧栏会关闭其全部编辑器。
        if (receipt.parent_settlement === 'pending') {
          parentProgress = notifications.status(`${title} · ${t('thread.deletion.parent')}`);
        } else if (receipt.parent_settlement === 'settled') {
          notifications.info(`${title} · ${t('thread.deletion.parentCompleted')}`);
        } else {
          notifications.error(`${title} · ${receipt.error_detail ?? t('thread.deletion.rejected')}`);
        }
      });
    } catch (error) {
      onError(errorMessage(error));
    } finally {
      confirmingDeletion.current = false;
    }
  };
  const removeSession = () => commands.executeCommand<void>(sessionActionCommands.delete, {
    owner: { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, gatewayConnectionId: owner.gatewayConnectionId },
    sessionId: owner.sessionId,
  });
  const committedThread = deletion?.receipt?.committed_revision != null ? deletion.threadId : undefined;
  const deleteFeedback = deletion ? <div className="panel-feedback" role={deletion.error || deletion.receipt?.error_detail ? 'alert' : 'status'}>
    <span>{deletion.title} · {deletion.error ?? deletion.receipt?.error_detail ?? t(
      deletion.receipt?.state === 'completed' ? 'thread.deletion.completed'
        : deletion.receipt?.state === 'deleting' ? 'thread.deletion.deleting'
          : deletion.receipt?.state === 'parent_deletion'
            ? deletion.receipt.parent_settlement === 'settled' ? 'thread.deletion.parentCompleted' : 'thread.deletion.parent'
            : deletion.receipt?.state === 'rejected' ? 'thread.deletion.rejected' : 'thread.deletion.submitting',
    )}</span>
    {deletion.unknown || (deletion.receipt?.state === 'deleting' && (deletion.receipt.error_detail || deletion.error))
      || (deletion.receipt?.parent_settlement === 'pending' && deletion.error)
      ? <button type="button" className="button-with-icon bt-error-action"
          disabled={deletion.submitting} onClick={retry}>{t('thread.archive.retry')}</button> : null}
  </div> : null;
  const archiveButton = <div className="child-thread-team-actions">
    <button type="button" className="child-thread-team-control button-with-icon" aria-pressed={archiveScope}
      onClick={onToggleArchiveScope}>
      <span className="codicon codicon-archive" aria-hidden="true" />
      {t(archiveScope ? 'thread.archive.showActive' : 'thread.archive.threads')}
    </button>
    {deleteFeedback}
  </div>;
  const loadMembershipChanges = useCallback((teamId: string, signal: AbortSignal) =>
    listTeamMembershipChanges(0, requestKey, owner.sessionId, teamId, signal), [requestKey, owner.sessionId]);
  const childConversation = useChildThreadConversation({ apiPort: 0, workspaceId: requestKey, sessionId: owner.sessionId,
    threads: children.threads, enabled: threadsVisible });
  useSessionResourceObservation({ apiPort: 0, active: visible && tab === 'resources', workspaceRequestKey: requestKey,
    sessionId: owner.sessionId, refresh: content.refreshSessionResources, onStatusChange: reportResourceStatus });
  const openRuntime = (kind: 'terminal' | 'browser', id: string, created = false) => {
    setBrowserMaximized(false);
    setPreview({ kind, id, followWindow: kind === 'browser' && created });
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
      await commands.executeCommand(resourceActionCommand(action), { owner: { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, gatewayConnectionId: owner.gatewayConnectionId },
        resource: { resource_id: id, owner_revision: revision }, thread: target });
    } finally { await content.refreshSessionResources(owner.sessionId, { force: true }); }
  };
  const openThread = (threadId: string, title: string) => {
    void editors.openEditor(new ThreadInput({ ...owner, threadId, title }), threadOpenOptions(owner.gatewayConnectionId, {
      pinned: true,
    }), groupId).catch((cause: unknown) => onError(String(cause)));
  };
  if (browser) return <div className="native-thread-resources native-thread-browser" style={{ flexGrow: ratio }}>
    {active ? <WorkspaceRuntimePreviewArea tab={browser} onClose={async () => setPreview(null)}
      browserWorkspaceTarget={requestKey}
      onChooseBrowserHtml={() => commands.executeCommand<string | undefined>(CHOOSE_BROWSER_HTML, owner, workspaceRequestTargetFromKey(requestKey))}
      onBrowseBrowserCaptures={() => void commands.executeCommand(BROWSE_BROWSER_CAPTURES, owner, workspaceRequestTargetFromKey(requestKey))}
      onOpenBrowserEditor={() => void commands.executeCommand(OPEN_BROWSER_EDITOR, owner, browser.browserId, thread, groupId, workspaceRequestTargetFromKey(requestKey))
        .then(opened => { if (opened) setPreview(current => current === selectionPreview ? null : current); })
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
    {filePreviewVisible ? <WorkspaceFilePreviewArea visible flexRatio={1} apiPort={0}
      workspaceId={requestKey} workspaceName={workspaceName}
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
        void editors.openEditor({ resource: withWorkspaceFileConnection(workspaceFileUri(owner, path, root), owner.gatewayConnectionId), options: {
          pinned: true, sourceGroup: groupId, sideBySideDirection: 'right',
          selection: selection ? { startLineNumber: selection.startLine, startColumn: selection.startColumn ?? 1,
            endLineNumber: selection.endLine } : undefined,
        } }, SIDE_GROUP).catch((cause: unknown) => onError(String(cause)));
      }}
      onClose={() => { if (filePreview.activePath) void filePreview.closeWorkspaceFilePreview(filePreview.activePath); }} /> : null}
    <WorkspaceAuxiliaryPanel visible={visible} flexRatio={1} tab={tab} apiPort={0} workspaceId={requestKey}
      workspaceFileTreeReady={visible} registerFileDropTarget={registerFileDropTarget} workspaceName={workspaceName}
      sessionId={owner.sessionId} activeFilePath={filePreview.activePath}
      searchOpen={search} collapseVersion={collapse} settingsVersion={fileTreeSettingsVersion}
      expandedFileTreePaths={expanded} onExpandedFileTreePathsChange={persistExpanded}
      onToggleSearch={() => setSearch(value => !value)} onCollapseAll={() => setCollapse(value => value + 1)}
      onOpenFile={filePreview.openWorkspaceFilePreview} showFileTreeMenu={showFileTreeMenu} onStatusChange={reportResourceStatus}
      attachmentPreview={attachment ? <WorkspaceAttachmentPreview attachment={attachment} apiPort={0} workspaceId={requestKey} sessionId={owner.sessionId} threadId={owner.threadId}
        onDirectoryShortcutUpdated={() => setFileTreeSettingsVersion(value => value + 1)} /> : null}
      taskPanel={<TaskView owner={owner} sessionId={owner.sessionId} editors={editors} active={visible && tab === 'goal'} intent={taskIntent} />}
      runtimePreview={preview?.previewType === 'terminal' ? <WorkspaceRuntimePreviewArea tab={preview} onClose={async () => setPreview(null)} /> : null}
      debugPanel={visible && tab === 'debug' ? <ThreadDebugSummary
        key={JSON.stringify([owner.workspaceKey, owner.sessionId, owner.threadId])} owner={owner} commands={commands} /> : null}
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
          {archive.items.filter(row => row.thread_id !== committedThread).map(row => <article className="child-thread-item" role="listitem" key={row.thread_id} data-thread-id={row.thread_id}>
            <div className="child-thread-row">
              <ChildThreadRowButton type="button" className="child-thread-main button-with-icon"
                tooltip={`${row.title}\n${t(sessionArchived ? 'thread.archive.sessionArchived' : 'thread.archive.threadArchived')}\n${row.thread_id}`}
                aria-current={row.thread_id === owner.threadId ? 'page' : undefined} onClick={() => openThread(row.thread_id, row.title)}
                actions={() => [
                  { id: 'forkThread', label: t('child.fork'), tooltip: t('child.fork'), run: () => onForkThread(row.thread_id, {}) },
                  { id: 'copyThreadId', label: t('resources.copyId'), tooltip: t('resources.copyId'), run: () => copyTextToClipboard(row.thread_id) },
                  ...(runtime.availability.childArchive === null && row.archived_at ? [{
                    id: 'restoreThread', label: t('thread.archive.restoreThread'), tooltip: t('thread.archive.restoreThread'), run: () => setArchived(row.thread_id, false),
                  }] : []),
                  ...(runtime.availability.delete === null ? row.kind === 'main' ? [{
                    id: 'deleteSession', label: t('navigation.sessions.permanentlyDelete'), tooltip: t('navigation.sessions.permanentlyDelete'), run: removeSession,
                  }] : [{
                    id: 'deleteThread', label: t('thread.deletion.action'), tooltip: t('thread.deletion.action'), run: () => removeThread(row.thread_id, row.title),
                  }] : []),
                ]}>
                <span className={`child-thread-icon codicon ${row.archived_at ? 'codicon-archive' : 'codicon-git-branch'}`} aria-hidden="true" />
                <span className="child-thread-copy"><strong>{row.kind === 'main' ? t('child.main') : row.title}</strong></span>
                <span className="child-thread-status">
                  <span className="child-thread-status-label">{t(sessionArchived ? 'thread.archive.sessionArchived' : 'thread.archive.threadArchived')}</span>
                </span>
              </ChildThreadRowButton>
            </div>
          </article>)}
        </div>
        {archive.cursor ? <button type="button" disabled={archive.loading} onClick={() => void archive.read(archive.cursor)}>{t('thread.archive.more')}</button> : null}
      </section> : <ChildThreadPanel {...children} threads={children.threads.filter(row => row.thread_id !== committedThread)}
        archiveButton={archiveButton}
        onDeleteThread={runtime.availability.delete === null ? removeThread : undefined}
        onDeleteSession={runtime.availability.delete === null ? removeSession : undefined}
        onArchiveThread={runtime.availability.childArchive === null ? threadId => setArchived(threadId, true) : undefined} sessionId={owner.sessionId}
        teamFilter={teamFilter} onTeamFilterChange={onTeamFilterChange}
        onCreateTeam={async name => {
          try {
            const team = await createSessionTeam(0, requestKey, owner.sessionId, { name });
            onTeamFilterChange(team.team_id);
          } finally {
            await children.refresh({ silent: true });
          }
        }}
        loadMembershipChanges={threadsVisible ? loadMembershipChanges : undefined}
        submissionScope={threadsVisible ? { port: 0, owner: { workspaceKey: requestKey, sessionId: owner.sessionId },
          onAccepted: () => { void children.refresh({ silent: true }); } } : undefined}
        onTaskControl={async (teamId, taskId, action, executionId) => {
          try {
            await controlTeamTask(0, requestKey, owner.sessionId, teamId, taskId, action, executionId);
          } finally {
            await children.refresh({ silent: true });
          }
        }}
        onMembershipChange={async (threadId, teamId, action) => {
          try {
            await changeChildThreadMembership(0, requestKey, owner.sessionId, threadId, teamId, action);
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
        loadedAt={state.sessionResourcesLoadedAt} sessionId={owner.sessionId} workspaceKey={owner.workspaceKey} mainThread={thread}
        activePreviewPath={preview?.path ?? null} onRefresh={() => void content.refreshSessionResources(owner.sessionId)}
        onControl={(kind, id, action) => (kind === 'terminal' || kind === 'browser') && action === 'cancel'
          ? controlOwnerResource(id, 'stop') : content.controlSessionResource(kind, id, action)}
        onOpenTerminalPreview={id => openRuntime('terminal', id)} onOpenBrowserPreview={id => openRuntime('browser', id)}
        onCloseResourcePreview={async () => setPreview(null)}
        onOwnerControl={controlOwnerResource}
        onCreateConnection={async (kind, target) => {
          if (target.session_id !== owner.sessionId || target.thread_id !== owner.threadId) throw new Error(t('thread.resources.connectionOwnerMismatch'));
          const created = await createSessionConnection(0, requestKey, target, kind, { width: 1120, height: 900 });
          const result = await content.refreshSessionResources(owner.sessionId, { force: true });
          if (result !== 'loaded') throw new Error(t('thread.resources.connectionRefreshIncomplete'));
          openRuntime(created.kind, created.resourceId, true);
        }} />} />
    </div>
  </div>;
}
