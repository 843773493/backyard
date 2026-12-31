import { registerFileDropTarget } from '../resources/fileDrop.js';
import type { useSessionTeams } from '../../../web/src/hooks/session/useSessionTeams.js';
import { HtmlPreview } from '../resources/htmlPreview.js';
import { fileTreeWidth } from '../../../web/src/layout/workbenchLayout.js';
import { ThreadSash } from './threadSash.js';
import PanelFeedback from '../../../web/src/components/feedback/PanelFeedback.js';
import { gatewayWorkspaceKey, workspaceRequestKey, workspaceRequestTargetFromKey } from "../../../web/src/api/workspaceIdentity.js";
import { BROWSE_BROWSER_CAPTURES, CHOOSE_BROWSER_HTML, OPEN_BROWSER_EDITOR } from "../resources/browserEditor.js";
import { t } from '../../../shared/core/i18n/index.js';
import { sessionActionCommands } from '../search/sessionActions.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { useThreadDeletion } from '../../../web/src/hooks/session/useThreadDeletion.js';
import WarmActionDialog from '../../../web/src/components/overlays/WarmActionDialog.js';
import type { ThreadDeleteTargetDTO } from '@backyard/protocol/json/workspace/v2/public';
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore, type ComponentProps, type ReactElement } from 'react';
import SessionResourceTabs, { orderedResourceTabs } from '../../../web/src/components/workspace/SessionResourceTabs.js';
import SessionResourcePanel, { type SessionResourceTab } from '../../../web/src/components/workspace/SessionResourcePanel.js';
import ResourcePanel from '../../../web/src/components/panels/resourceTree/ResourcePanel.js';
import WorkspaceAttachmentPreview from '../../../web/src/components/workspace/preview/WorkspaceAttachmentPreview.js';
import WorkspaceRuntimePreviewArea, { type WorkspaceRuntimePreviewTab } from '../../../web/src/components/workspace/WorkspaceRuntimePreviewArea.js';
import type { useThreadActionAvailability } from '../../../web/src/hooks/session/useThreadActionAvailability.js';
import type { useSessionResourceLoader } from '../../../web/src/hooks/session/useSessionResourceLoader.js';
import type { AppState } from '../../../web/src/types/frontend.js';
import { useSessionResourceObservation } from '../../../web/src/hooks/session/useSessionResourceLoader.js';
import { createSessionConnection } from '../../../web/src/api/gateway/sessionConnections.js';
import { buildGatewayAttachUrl } from '../../../web/src/utils/attachUrls.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { withWorkspaceFileConnection, workspaceFileUri } from '../workspace/workspaceFiles.js';
import { transcriptNodePosition } from '../../../web/src/components/chat/useTranscriptNavigation.js';
import { nodeKey } from '../../../web/src/state/timeline/transcriptNodes.js';
import { ThreadInput, threadOpenOptions } from './threadInput.js';
import { threadAttention } from './threadAttention.js';
import type { AttachmentRef } from '../../../web/src/types/backend.js';
import type { SessionForkSourceSelection } from '../../../web/src/types/frontend.js';
import { SIDE_GROUP, type IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { INotificationService, IStatusHandle } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { resourceActionCommand } from '../resources/runtimeActions.js';
import { TaskView } from './taskView.js';
import type { TaskViewIntent } from '../../../web/src/components/workspace/persistentTasks/PersistentTaskPanel.js';
import { ThreadDebugSummary } from '../debug/threadSummary.js';
import { useArchiveFilter, useArchivePage } from './navigation/useArchivePage.js';
import ChildThreadPanel from '../../../web/src/components/panels/sessionPanels/ChildThreadPanel.js';
import { ArchivedThreadDirectory } from '../../../web/src/components/panels/sessionPanels/ArchivedThreadDirectory.js';
import SessionTeamPanel from '../../../web/src/components/panels/sessionPanels/SessionTeamPanel.js';
import { listThreadDirectory } from '../../../web/src/api/session/sessions.js';
import { useInlineThreadConversation } from '../../../web/src/hooks/session/useInlineThreadConversation.js';
import WorkspaceFilePreviewArea from '../../../web/src/components/workspace/WorkspaceFilePreviewArea.js';
import type { useWorkspacePreviewTabs } from '../../../web/src/hooks/workspace/useWorkspacePreviewTabs.js';
import type { ShowFileTreeMenu } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTreeContextMenu.js';
import type { WorkspaceFileTreeReveal } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTree.js';
import type { ResourceAction, ResourceThreadRef } from '../../../web/src/api/workspaceResources.js';

export function useResourceStatus(notifications: INotificationService) {
  return useCallback((message: string) => {
    notifications.status(message, { hideAfter: 2400 });
  }, [notifications]);
}

function ThreadDeleteTree({ targets }: { targets: readonly ThreadDeleteTargetDTO[] }) {
  const children = new Map<string | undefined, ThreadDeleteTargetDTO[]>();
  for (const target of targets) {
    const parent = target.parent_thread_id ?? undefined;
    const siblings = children.get(parent);
    if (siblings) siblings.push(target);
    else children.set(parent, [target]);
  }
  const render = (parent?: string): ReactElement | undefined => {
    const siblings = children.get(parent);
    return siblings && <ul>{siblings.map(child =>
      <li key={child.thread_id}>{child.title}{render(child.thread_id)}</li>)}</ul>;
  };
  return render();
}

export function ResourceView({ input, state, availability, setArchived, refreshSessionResources, controlSessionResource, editors, groupId, commands, notifications, active, editorVisible, attachment, filePreview, fileTreeReveal, ratio, onUpdate, showFileTreeMenu, taskIntent, onForkThread, onError,
  childrenSnapshot: children, archiveScope, onToggleArchiveScope, teams, teamId, onSelectTeam, onBrowserViewChange }: {
  state: Pick<AppState, 'gatewayWorkspaces' | 'threadSelection' | 'currentSession' | 'sessionResources'
    | 'sessionResourcesLoading' | 'sessionResourcesError' | 'sessionResourcesLoadedAt'>;
  availability: Pick<ReturnType<typeof useThreadActionAvailability>, 'archived' | 'connection' | 'requireAction' | 'childArchive' | 'delete'>;
  setArchived: (threadId: string, archived: boolean) => Promise<void>;
  refreshSessionResources: ReturnType<typeof useSessionResourceLoader>['refreshSessionResources'];
  controlSessionResource: ReturnType<typeof useSessionResourceLoader>['controlSessionResource'];
  input: ThreadInput; editors: IEditorService; groupId: number; commands: ICommandService; active: boolean; editorVisible: boolean; attachment: AttachmentRef | null; ratio: number; onUpdate: () => void;
  notifications: INotificationService;
  filePreview: ReturnType<typeof useWorkspacePreviewTabs>;
  fileTreeReveal?: WorkspaceFileTreeReveal;
  showFileTreeMenu: ShowFileTreeMenu;
  taskIntent?: TaskViewIntent;
  onForkThread: (threadId: string, point: SessionForkSourceSelection) => void;
  onError: (message: string) => void;
  childrenSnapshot: Pick<ComponentProps<typeof ChildThreadPanel>, 'threads' | 'mainActivity' | 'loaded' | 'error' | 'loading'> & { refresh(): void };
  archiveScope: boolean;
  onToggleArchiveScope: () => void;
  teams: ReturnType<typeof useSessionTeams>;
  teamId?: string;
  onSelectTeam: (id: string) => void;
  onBrowserViewChange: (view: "closed" | "shown" | "maximized") => void;
}) {
  const owner = input.owner;
  const requestKey = workspaceRequestKey(owner);
  const workspaceName = state.gatewayWorkspaces.find(item => gatewayWorkspaceKey(item) === owner.workspaceKey)?.name ?? '';
  const reportResourceStatus = useResourceStatus(notifications);
  const tab = input.resourceTab;
  const [order, setOrder] = useState<SessionResourceTab[]>(['files', 'tasks', 'debug', 'connections', 'threads', 'teams']);
  const resourceTabs = useMemo(() => orderedResourceTabs(order), [order]);
  const [search, setSearch] = useState(false);
  const [collapse, setCollapse] = useState(0);
  const [fileTreeSettingsVersion, setFileTreeSettingsVersion] = useState(0);
  const [expanded, setExpanded] = useState(input.fileTreeExpandedPaths);
  const persistExpanded = (paths: string[]) => { input.fileTreeExpandedPaths = paths; setExpanded(paths); };
  const [selectionPreview, setPreview] = useState<{ kind: 'terminal' | 'browser'; id: string; followWindow: boolean; pageId?: string } | null>(null);
  const { sessionId, threadId } = owner;
  const thread = useMemo(() => ({ session_id: sessionId, thread_id: threadId }), [sessionId, threadId]);
  const preview = useMemo<WorkspaceRuntimePreviewTab | null>(() => {
    if (!selectionPreview) return null;
    const { kind, id, followWindow } = selectionPreview;
    const attachUrl = buildGatewayAttachUrl(kind, requestKey, id, true) + (selectionPreview.pageId ? `&pageId=${encodeURIComponent(selectionPreview.pageId)}` : "");
    const base = { path: `${kind}://${id}`, name: id, attachUrl: followWindow ? `${attachUrl}#follow-window` : attachUrl };
    return kind === 'terminal' ? { ...base, previewType: kind, terminalId: id } : { ...base, previewType: kind, browserId: id };
  }, [selectionPreview, requestKey]);
  const [browserMaximized, setBrowserMaximized] = useState(false);
  const focusResourceTab = useRef(false);
  const browser = tab === 'connections' && input.resourcesVisible && preview?.previewType === 'browser' ? preview : null;
  useEffect(() => {
    if (!browser) focusResourceTab.current = false;
    onBrowserViewChange(browser ? browserMaximized ? 'maximized' : 'shown' : 'closed');
  }, [browser, browserMaximized, onBrowserViewChange]);
  const selectTab = (value: SessionResourceTab) => {
    input.resourceTab = value;
    onUpdate();
  };
  const visible = input.resourcesVisible && editorVisible;
  const unreadThreads = useSyncExternalStore(threadAttention.subscribe, () =>
    visible && tab === 'threads' ? threadAttention.unreadThreads(owner) : undefined);
  const observing = visible && active;
  const [treeWidth, setTreeWidth] = useState(input.fileTreeWidth);
  const resizeTree = (width?: number) => { input.fileTreeWidth = width; setTreeWidth(width); };
  const [markdownSource, setMarkdownSource] = useState(false);
  const filePreviewVisible = tab === 'files' && filePreview.visible;
  const threadsVisible = visible && tab === 'threads';
  const selection = state.threadSelection;
  const sessionArchived = availability.archived === "session";
  const showDirectory = archiveScope || sessionArchived;
  const { filter, setFilter, query } = useArchiveFilter();
  const readArchive = useCallback((cursor: string | undefined, signal: AbortSignal) =>
    listThreadDirectory(0, requestKey, owner.sessionId, { scope: archiveScope ? 'archived' : 'all', query, cursor, signal }),
    [requestKey, owner.sessionId, archiveScope, query]);
  const archive = useArchivePage(active && threadsVisible && showDirectory && availability.connection === null,
    JSON.stringify([requestKey, owner.sessionId, archiveScope, query]), `${selection?.session_node_revision}:${selection?.thread_catalog_revision}`, readArchive);
  const { deletion, submit, retry, dismissPreview } = useThreadDeletion(requestKey, owner.sessionId);
  const removeThread = async (threadId: string, title: string, previewOperationId?: string) => {
    try {
      const { session_node_revision, thread_catalog_revision } = availability.requireAction('delete');
      let parentProgress: IStatusHandle | undefined;
      await submit({ threadId, title, request: {
        operation_id: `op_${crypto.randomUUID().replaceAll('-', '')}`,
        expected_session_node_revision: session_node_revision, expected_thread_catalog_revision: thread_catalog_revision,
        preview_operation_id: previewOperationId,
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
    }
  };
  const removeSession = () => commands.executeCommand<void>(sessionActionCommands.delete, {
    owner: { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, gatewayConnectionId: owner.gatewayConnectionId },
    sessionId: owner.sessionId,
  });
  const committedThreads = new Set(deletion?.receipt?.committed_revision != null
    ? [deletion.threadId, ...deletion.receipt.impact_tree.map(target => target.thread_id)] : []);
  const deletePreview = deletion?.receipt?.state === 'confirmation_required' ? deletion.receipt : undefined;
  const deleteFeedback = deletion && !deletePreview ? <PanelFeedback
    kind={deletion.error || deletion.receipt?.error_detail || deletion.receipt?.state === 'rejected' ? 'error' : 'info'}
    message={deletion.title + ' · ' + (deletion.error ?? deletion.receipt?.error_detail ?? t(
      deletion.receipt?.state === 'completed' ? 'thread.deletion.completed'
        : deletion.receipt?.state === 'deleting' ? 'thread.deletion.deleting'
          : deletion.receipt?.state === 'parent_deletion'
            ? deletion.receipt.parent_settlement === 'settled' ? 'thread.deletion.parentCompleted' : 'thread.deletion.parent'
            : deletion.receipt?.state === 'rejected' ? 'thread.deletion.rejected' : 'thread.deletion.submitting',
    ))}
    retry={deletion.unknown || (deletion.receipt?.state === 'deleting' && (deletion.receipt.error_detail || deletion.error))
      || (deletion.receipt?.parent_settlement === 'pending' && deletion.error)
      ? retry : undefined} retrying={deletion.submitting} /> : null;
  const archiveButton = <>
    <button type="button" className="button-with-icon panel-action" aria-pressed={archiveScope}
      onClick={onToggleArchiveScope}>
      <span className="codicon codicon-archive" aria-hidden="true" />
      {t(archiveScope ? 'thread.archive.showActive' : 'thread.archive.threads')}
    </button>
    {deleteFeedback}
  </>;
  const childConversation = useInlineThreadConversation({ apiPort: 0, workspaceId: requestKey, sessionId: owner.sessionId,
    threads: children.threads, enabled: active && threadsVisible && !showDirectory });
  useSessionResourceObservation({ apiPort: 0, active: observing && tab === 'connections', workspaceRequestKey: requestKey,
    sessionId: owner.sessionId, refresh: refreshSessionResources, onStatusChange: reportResourceStatus });
  const openRuntime = (kind: 'terminal' | 'browser', id: string, created = false, pageId?: string) => {
    setBrowserMaximized(false);
    setPreview({ kind, id, pageId, followWindow: kind === 'browser' && created });
    input.resourceTab = 'connections'; onUpdate();
  };
  const resourceItems = state.sessionResources.filter(item => {
    if (item.kind === 'terminal' || item.kind === 'browser') {
      const source = item.metadata.source_thread as ResourceThreadRef | null;
      return source?.session_id === owner.sessionId && source.thread_id === owner.threadId;
    }
    return item.metadata.thread_id === owner.threadId || (!item.metadata.thread_id && state.currentSession?.thread_id === owner.threadId);
  });
  const controlOwnerResource = async (id: string, action: ResourceAction) => {
    const revision = resourceItems.find(item => item.resource_id === id)?.metadata.owner_revision;
    try {
      if (typeof revision !== 'number') throw new Error(t('thread.resources.revisionMissing'));
      const result = await commands.executeCommand(resourceActionCommand(action), { owner: { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, gatewayConnectionId: owner.gatewayConnectionId },
        resource: { resource_id: id, owner_revision: revision } });
      if (!result) return false as const;
    } catch (error) {
      await refreshSessionResources(owner.sessionId, { force: true });
      throw error;
    }
  };
  const openThread = (threadId: string, title: string, turnId?: string) => {
    void editors.openEditor(new ThreadInput({ ...owner, threadId, title }), threadOpenOptions(owner.gatewayConnectionId, {
      pinned: true,
      backyardViewport: turnId ? transcriptNodePosition(nodeKey({ kind: 'turn', id: turnId }, 'header')) : undefined,
    }), groupId).catch((cause: unknown) => onError(errorMessage(cause)));
  };
  if (browser) return <div className="native-thread-resources native-thread-browser" style={{ flexGrow: ratio }}>
    {editorVisible ? <WorkspaceRuntimePreviewArea tab={browser} onClose={async () => setPreview(null)}
      browserWorkspaceTarget={requestKey}
      onChooseBrowserHtml={() => commands.executeCommand<string | undefined>(CHOOSE_BROWSER_HTML, owner, workspaceRequestTargetFromKey(requestKey))}
      onBrowseBrowserCaptures={() => void commands.executeCommand(BROWSE_BROWSER_CAPTURES, owner, workspaceRequestTargetFromKey(requestKey))}
      onOpenBrowserEditor={() => void commands.executeCommand(OPEN_BROWSER_EDITOR, owner, browser.browserId, groupId, workspaceRequestTargetFromKey(requestKey))
        .then(opened => { if (opened) setPreview(current => current === selectionPreview ? null : current); })
        .catch((cause: unknown) => onError(errorMessage(cause)))}
      browserView={{ maximized: browserMaximized, resourceTabs,
        onToggleMaximized: () => setBrowserMaximized(value => !value),
        onSelectResourceTab: value => {
          focusResourceTab.current = true;
          setBrowserMaximized(false);
          if (value === 'connections') setPreview(null);
          selectTab(value);
        } }} /> : null}
  </div>;
  return <div className="native-thread-resources" hidden={!input.resourcesVisible} style={{ flexGrow: ratio }}>
    {active && threadsVisible && deletePreview && deletion ? <WarmActionDialog key={deletePreview.operation_id} open danger
      title={t('thread.deletion.confirmCascade')} confirmText={t('thread.deletion.action')}
      onClose={() => dismissPreview(deletePreview.operation_id)}
      onConfirm={() => removeThread(deletePreview.thread_id, deletion.title, deletePreview.operation_id)}>
      <ThreadDeleteTree targets={deletePreview.impact_tree} />
    </WarmActionDialog> : null}
    <SessionResourceTabs auxiliaryTab={tab} tabOrder={order} focusSelectedTab={focusResourceTab.current}
      onReorderAuxiliaryTabs={setOrder} onSelectAuxiliaryTab={selectTab} />
    {filePreviewVisible ? <button type="button" className="native-file-tree-back" onClick={() => filePreview.setVisible(false)}>
      <span className="codicon codicon-arrow-left" aria-hidden="true" />{t('workspace.preview.backToTree')}
    </button> : null}
    <div className={`workspace-editor-body${filePreviewVisible ? ' has-shared-preview' : ''}`}
      style={treeWidth === undefined ? undefined : { '--thread-tree-width': `${treeWidth}px` } as React.CSSProperties}>
    {filePreviewVisible ? <WorkspaceFilePreviewArea visible flexRatio={1} apiPort={0}
      workspaceId={requestKey} workspaceName={workspaceName}
      sessionTitle={state.currentSession?.title ?? owner.title} tabs={filePreview.tabs} activePath={filePreview.activePath}
      loadingPath={filePreview.loadingPath} error={filePreview.error} editingPath={filePreview.editingPath}
      draftContent={filePreview.draftContent} savingPath={filePreview.savingPath} hasUnsavedEdit={filePreview.hasUnsavedEdit}
      renderHtml={(path, revision) => editorVisible && input.resourcesVisible && <HtmlPreview
        key={JSON.stringify([requestKey, thread, path, revision])} workspace={requestKey} thread={thread} path={path} onError={onError} />}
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
        } }, SIDE_GROUP).catch((cause: unknown) => onError(errorMessage(cause)));
      }}
      onClose={() => { if (filePreview.activePath) void filePreview.closeWorkspaceFilePreview(filePreview.activePath); }} /> : null}
    {filePreviewVisible ? <ThreadSash label={t('workspace.preview.resizeTree')} onReset={() => resizeTree()}
      onResize={({ leftWidth, rightWidth, deltaX }) => resizeTree(fileTreeWidth(leftWidth + rightWidth, rightWidth - deltaX))} /> : null}
    <SessionResourcePanel visible={visible} flexRatio={1} tab={tab} apiPort={0} workspaceId={requestKey}
      workspaceFileTreeReady={observing} registerFileDropTarget={registerFileDropTarget} workspaceName={workspaceName}
      sessionId={owner.sessionId} activeFilePath={filePreviewVisible ? filePreview.activePath : fileTreeReveal?.path ?? filePreview.activePath}
      fileTreeReveal={fileTreeReveal}
      searchOpen={search} collapseVersion={collapse} settingsVersion={fileTreeSettingsVersion}
      expandedFileTreePaths={expanded} onExpandedFileTreePathsChange={persistExpanded}
      onToggleSearch={() => setSearch(value => !value)} onCollapseAll={() => setCollapse(value => value + 1)}
      onOpenFile={filePreview.openWorkspaceFilePreview} showFileTreeMenu={showFileTreeMenu} onStatusChange={reportResourceStatus}
      attachmentPreview={attachment ? <WorkspaceAttachmentPreview key={JSON.stringify([requestKey, owner.sessionId, owner.threadId, attachment.file_id])} attachment={attachment} apiPort={0} workspaceId={requestKey} sessionId={owner.sessionId} threadId={owner.threadId}
        onDirectoryShortcutUpdated={() => setFileTreeSettingsVersion(value => value + 1)} /> : null}
      taskPanel={<TaskView owner={owner} sessionId={owner.sessionId} editors={editors} active={observing && tab === 'tasks'} intent={taskIntent} reading={input.taskReading} />}
      runtimePreview={preview?.previewType === 'terminal' ? <WorkspaceRuntimePreviewArea tab={preview} onClose={async () => setPreview(null)} /> : null}
      debugPanel={<ThreadDebugSummary
        key={JSON.stringify([requestKey, owner.sessionId, owner.threadId])} owner={owner}
        active={observing && tab === 'debug'} commands={commands} />}
      teamPanel={visible && tab === 'teams' ? <SessionTeamPanel {...teams} workspaceId={requestKey} sessionId={owner.sessionId}
        teamId={teamId} onSelect={onSelectTeam} onOpenThread={openThread} /> : null}
      threadPanel={showDirectory ? <ArchivedThreadDirectory archive={archive} archiveButton={archiveButton}
        filter={filter} setFilter={setFilter} emptyArchive={archiveScope && !query} committedThreads={committedThreads}
        sessionArchived={sessionArchived} activeThreadId={owner.threadId} openThread={openThread}
        forkThread={id => onForkThread(id, {})} restoreThread={availability.childArchive === null ? id => setArchived(id, false) : undefined}
        canDelete={availability.delete === null} removeSession={removeSession} removeThread={removeThread} /> : <ChildThreadPanel {...children} threads={children.threads.filter(row => !committedThreads.has(row.thread_id))}
        archiveButton={archiveButton}
        onDeleteThread={availability.delete === null ? removeThread : undefined}
        onDeleteSession={availability.delete === null ? removeSession : undefined}
        onArchiveThread={availability.childArchive === null ? threadId => setArchived(threadId, true) : undefined} sessionId={owner.sessionId}
        mainThreadId={state.currentSession?.thread_id ?? null} activeThreadId={owner.threadId} unreadThreads={unreadThreads}
        conversation={childConversation} onRefresh={() => { void children.refresh(); }}
        onOpenMainThread={() => { if (state.currentSession?.thread_id) openThread(state.currentSession.thread_id, state.currentSession.title); }}
        onOpenThread={child => openThread(child.thread_id, child.title ?? child.thread_id)}
        onForkFromThread={onForkThread} />}
      resourcePanel={<ResourcePanel inlinePreview resources={resourceItems} loading={state.sessionResourcesLoading} error={state.sessionResourcesError}
        loadedAt={state.sessionResourcesLoadedAt} sessionId={owner.sessionId} workspaceKey={owner.workspaceKey} currentThread={thread}
        activePreviewPath={preview?.path ?? null} onRefresh={() => void refreshSessionResources(owner.sessionId)}
        onControl={(kind, id, action) => (kind === 'terminal' || kind === 'browser') && (action === 'cancel' || action === 'delete')
          ? controlOwnerResource(id, action === 'cancel' ? 'stop' : 'delete') : controlSessionResource(kind, id, action)}
        onOpenTerminalPreview={id => openRuntime('terminal', id)} onOpenBrowserPreview={(id, pageId) => openRuntime('browser', id, false, pageId)}
        onCloseResourcePreview={async (kind, id) => setPreview(current => current?.kind === kind && current.id === id ? null : current)}
        onOwnerControl={async (id, action) => { await controlOwnerResource(id, action); }}
        onCreateConnection={async (kind, target) => {
          if (target.session_id !== owner.sessionId || target.thread_id !== owner.threadId) throw new Error(t('thread.resources.connectionOwnerMismatch'));
          const created = await createSessionConnection(0, requestKey, target, kind, { width: 1120, height: 900 });
          const result = await refreshSessionResources(owner.sessionId, { force: true });
          if (result !== 'loaded') throw new Error(t('thread.resources.connectionRefreshIncomplete'));
          openRuntime(created.kind, created.resourceId, true);
        }} />} />
    </div>
  </div>;
}
