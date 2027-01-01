import { errorSummary } from '../../../web/src/utils/errorMessage.js';
import PanelFeedback from '../../../web/src/components/feedback/PanelFeedback.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { awaitWithAbort } from '../../../web/src/utils/abortable.js';
import { workspaceRequestKey, workspaceRequestTargetFromKey } from "../../../web/src/api/workspaceIdentity.js";
import { createWorkspaceBrowser } from '../../../web/src/api/workspaceResources.js';
import { ForkOriginActions } from "../../../web/src/components/chat/ForkOriginActions.js";
import { OpenHistoricalNoticeContext, TranscriptControlContext, TranscriptProcessRetentionContext, TranscriptVisibilityContext } from "../../../web/src/components/chat/TranscriptViewContext.js";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import { useTraceNavigation } from '../../../web/src/hooks/runtime/useTraceNavigation.js';
import { useRequestLogNavigation } from '../../../web/src/hooks/runtime/useRequestLogNavigation.js';
import { readerAddress } from '../../../web/src/components/chat/transcriptItems.js';
import type { TranscriptViewportController } from '../../../web/src/components/chat/useTranscriptVirtualScroller.js';
import type { TranscriptViewportPosition, TranscriptViewportChangeReason } from '../../../web/src/components/chat/useTranscriptNavigation.js';
import { nodeKey, type TranscriptNodeKey, type DisclosureOverrides } from '../../../web/src/state/timeline/transcriptNodes.js';
import type { ThreadLocation } from './threadPane.js';
import ContentViewSlots from '../../../web/src/components/shell/ContentViewSlots.js';
import Composer from '../../../web/src/components/composer/Composer.js';
import type { ModelPickerRequest } from '../../../web/src/state/modelPlanState.js';
import { threadHistoryAvailability, type ThreadStatusAvailability, type ThreadSystemNotice } from '../../../web/src/state/threadStatus.js';
import type { ComposerEditorController } from "../../../web/src/hooks/composer/useComposerInputHistory.js";
import WarmConfirmProvider from '../../../web/src/components/shell/WarmConfirmProvider.js';
import TooltipButton from '../../../web/src/components/overlays/TooltipButton.js';
import SessionStatusIcon from '../../../web/src/components/agentSessions/SessionStatusIcon.js';
import { ComposerContext } from '../../../web/src/hooks/app/appContext.js';
import { useThreadSessionRuntime, type ThreadSessionSeed } from '../../../web/src/hooks/session/useThreadSessionRuntime.js';
import { useSessionTeams } from '../../../web/src/hooks/session/useSessionTeams.js';
import { useChildThreadLoader } from '../../../web/src/hooks/session/useChildThreadLoader.js';
import { getSession } from '../../../web/src/api.js';
import { browserGatewayId, getBrowserUiSettings } from '../../../web/src/hooks/settings/browserUiSettings.js';
import type { GatewayWorkspace, Session, WebUiLayoutSettings } from '../../../web/src/types/backend.js';
import { gateway } from '../workspace/agentApi.js';
import { ThreadInput, threadOpenOptions } from './threadInput.js';
import type { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { ResourceView, useResourceStatus } from './resourceView.js';
import { ContextNoticeContinuationContext, TranscriptEditorContext } from '../../../web/src/components/chat/itemContextMenu.js';
import { WorkspaceFileReferenceProvider } from '../../../web/src/components/workspace/WorkspaceFileReferenceContext.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { withWorkspaceFileConnection, workspaceFileUri } from '../workspace/workspaceFiles.js';
import { COPY_RESOURCE_URI } from '../resources/resourceActions.js';
import { OPEN_BROWSER_EDITOR } from '../resources/browserEditor.js';
import { useWorkspacePreviewTabs } from '../../../web/src/hooks/workspace/useWorkspacePreviewTabs.js';
import { resizeThreadResources } from '../../../web/src/layout/workbenchLayout.js';
import { ThreadSash } from './threadSash.js';
import type { ShowFileTreeMenu } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTreeContextMenu.js';
import type { WorkspaceFileTreeReveal } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTree.js';
import { threadHistoryCache, type ThreadHistoryOwner } from '../../../web/src/state/threadHistoryCache.js';
import type { SessionTurnTimeline } from '../../../web/src/state/session/turnTimeline.js';
import { HttpRequestError } from '../../../web/src/api/http.js';
import { CachedThreadHistory } from './cachedThreadHistory.js';
import ThreadStatusBar from '../../../web/src/components/composer/ThreadStatusBar.js';
import type { SessionForkSourceSelection } from '../../../web/src/types/frontend.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { sessionActionCommands } from '../search/sessionActions.js';
import { taskActionCommand } from '../persistentTasks/actions.js';
import type { TaskViewIntent } from '../../../web/src/components/workspace/persistentTasks/PersistentTaskPanel.js';
import { WorkspaceMcpService } from '../mcp/service.js';
import { McpToolReferenceContext } from '../../../web/src/components/chat/ToolRow.js';
import { McpReference } from '../mcp/reference.js';
import { TabFocus } from '../../upstream/src/vs/editor/browser/config/tabFocus.js';



export type SearchNavigation = Exclude<ThreadLocation, { kind: 'viewport' }>;
export interface ThreadViewportController extends TranscriptViewportController {
  capturePresentation(): () => void;
  showConversation(preview?: boolean): void;
}

function ThreadConversation({ input, onQuestionsRevealed, initialDisclosures, initialProcessAnchors, seed, active, editorVisible, editors, groupId, commands, notifications, mcp, onPickModel, onUpdate, showFileTreeMenu, onError, navigation, readViewportPosition, onViewportReady, onDraftReady, onPositionChange, onCloseNavigation, onLocateSystemNotice, onCloseItemMenu, toolbar, selectedSystemNotice, clearSystemNotice }: {
  input: ThreadInput; onQuestionsRevealed?: () => void; initialDisclosures?: DisclosureOverrides; initialProcessAnchors?: TranscriptViewportPosition['processAnchors']; seed: ThreadSessionSeed; active: boolean; editorVisible: boolean; editors: IEditorService; groupId: number; onUpdate: () => void;
  commands: ICommandService; notifications: INotificationService; mcp: WorkspaceMcpService;
  onPickModel(request: ModelPickerRequest): Promise<void>;
  showFileTreeMenu: ShowFileTreeMenu;
  onError: (error: unknown) => void;
  navigation?: SearchNavigation;
  readViewportPosition: () => TranscriptViewportPosition | undefined; onViewportReady: (controller: ThreadViewportController | undefined, resumed?: boolean) => void;
  onDraftReady: (controller: ComposerEditorController | undefined) => void;
  onPositionChange: (position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => void;
  onCloseNavigation: () => void;
  onLocateSystemNotice: (key: TranscriptNodeKey) => void;
  onCloseItemMenu: () => void;
  toolbar: (archived?: boolean, report?: ReactNode, deleted?: boolean) => ReactNode;
  selectedSystemNotice?: ThreadSystemNotice;
  clearSystemNotice: () => void;
}) {
  const owner = input.owner;
  const requestKey = workspaceRequestKey(owner);
  const messageNavigation = navigation?.kind === 'message' ? navigation.match : undefined;
  const requestLogNavigation = navigation?.kind === 'request' ? navigation.match : undefined;
  const traceNavigation = navigation?.kind === 'trace' ? navigation.match : undefined;
  const [navigationNotice, setNavigationNotice] = useState<ThreadSystemNotice>();
  const [taskIntent, setTaskIntent] = useState<TaskViewIntent>();
  const taskIntentSequence = useRef(0);
  useEffect(() => {
    if (!input.resourcesVisible || input.resourceTab !== 'tasks') setTaskIntent(undefined);
  }, [input.resourcesVisible, input.resourceTab]);
  const openTasks = (intent: TaskViewIntent) => {
    setTaskIntent(intent);
    input.resourcesVisible = true;
    input.resourceTab = 'tasks';
    onUpdate();
  };
  useEffect(() => {
    const subscription = input.onDidRequestTask(({ taskId, groupId: target }) => {
      if (target !== groupId) return;
      openTasks({ action: 'details', taskId, sequence: ++taskIntentSequence.current });
    });
    return () => subscription.dispose();
  }, [groupId, input, onUpdate]);
  const [teamId, setTeamId] = useState<string>();
  const [control, setControl] = useState<import('../../../web/src/types/backend.js').ThreadExecutionControlDTO | null>(null);
  const [resourceRatio, setResourceRatio] = useState(input.resourceRatio);
  const [browserRatio, setBrowserRatio] = useState(0.73);
  const [browserView, setBrowserView] = useState<'closed' | 'shown' | 'maximized'>('closed');
  const showingBrowser = input.resourcesVisible && browserView !== 'closed';
  const maximizingBrowser = showingBrowser && browserView === 'maximized';
  const splitRatio = showingBrowser ? browserRatio : resourceRatio;
  const updateSplitRatio = (next: number) => {
    if (showingBrowser) setBrowserRatio(next);
    else { input.resourceRatio = next; setResourceRatio(next); }
  };
  const onSessionCreated = useCallback(async (session: Session, workspaceKey: string | null) => {
    if (workspaceKey !== requestKey || session.workspace_id !== owner.workspaceId || !session.thread_id) throw new Error(t('thread.host.newSessionOwnerMismatch'));
    await editors.openEditor(new ThreadInput({ ...owner, sessionId: session.session_id, threadId: session.thread_id, title: session.title }), threadOpenOptions(owner.gatewayConnectionId, { pinned: true, sourceGroup: groupId }));
  }, [owner, requestKey, editors, groupId]);
  const [outlinePreview, setOutlinePreview] = useState(false);
  const requestViewVisible = active && !maximizingBrowser && !outlinePreview && !messageNavigation;
  const requestNavigation = useRequestLogNavigation(0, requestKey, owner.sessionId, requestLogNavigation, requestViewVisible);
  const traceLocation = useTraceNavigation(0, requestKey, owner.sessionId, owner.threadId, traceNavigation);
  const viewOverride = outlinePreview || messageNavigation ? 'default' : traceLocation ? 'events' : requestNavigation ? 'requests' : undefined;
  const readInitialAnchor = useCallback(() => {
    const position = readViewportPosition();
    if (!position?.reading_anchor || position.follow_latest) return;
    const address = readerAddress(position.reading_anchor.node_key);
    if (address?.item) return { anchor_item_id: address.item.item_id };
    if (address?.turnId) return { anchor_turn_id: address.turnId, anchor_context: address.context };
  }, [readViewportPosition]);
  const runtime = useThreadSessionRuntime({ owner, seed, active, editorVisible, viewOverride, readInitialAnchor,
    conversationCovered: maximizingBrowser, onSessionCreated, onError });
  const reportResourceStatus = useResourceStatus(notifications);
  const persistFilePreview = useCallback((layout: WebUiLayoutSettings) => { input.filePreviewLayout = layout; }, [input]);
  const [fileTreeReveal, setFileTreeReveal] = useState<WorkspaceFileTreeReveal>();
  const filePreview = useWorkspacePreviewTabs({ apiPort: 0, workspaceId: requestKey,
    settingsLoaded: runtime.state.uiSettingsLoaded, restoredLayout: input.filePreviewLayout,
    onPersistLayout: persistFilePreview, onStatusChange: reportResourceStatus });
  const transcriptEditor = useMemo(() => ({
    openAttachment: async (attachment: { file_id: string; name?: string | null }) => {
      const root = resourceFileRootUri(attachment.file_id);
      if (!root) throw new Error(t('thread.host.referenceRootMissing'));
      await editors.openEditor({ resource: withWorkspaceFileConnection(workspaceFileUri(owner, attachment.file_id, root), owner.gatewayConnectionId),
        label: attachment.name ?? undefined, options: { sourceGroup: groupId, pinned: true } });
    },
    openCode: async (source: string, language?: string) => {
      await editors.openEditor({ resource: undefined, forceUntitled: true, contents: source, languageId: language,
        options: { sourceGroup: groupId, pinned: true } });
    },
  }), [editors, groupId, owner]);
  const { acceptSession } = runtime;
  useEffect(() => {
    const subscription = input.onDidRefreshSession(acceptSession);
    if (input.latestSession) acceptSession(input.latestSession);
    return () => subscription.dispose();
  }, [input, acceptSession]);
  const { timeline, history, actions, state, content } = runtime;
  // 浏览较早窗口时，latestTurn 仍指向尾部。只跟踪领取和结算边界，流式正文变化不刷新大纲。
  const tail = timeline?.latestTurn;
  const runningJob = state.activeJobIdsByThreadScope.get(runtime.scopeKey);
  const outlineReady = active && timeline?.phase === 'ready' && !timeline.restoredFromCache;
  useEffect(() => {
    if (outlineReady) input.updateOutlineTail(runningJob ?? tail?.turn_id, runningJob ? 'running' : tail?.status);
  }, [input, outlineReady, runningJob, tail?.turn_id, tail?.status]);
  useEffect(() => {
    // 自动命名等运行时回执已进入会话镜像，只更新宿主标签，不回送给同一运行时。
    if (state.currentSession) input.rememberSession(state.currentSession);
  }, [input, state.currentSession]);
  const [replayFeedback, setReplayFeedback] = useState<{ owner: typeof owner; notice: ThreadSystemNotice }>();
  const replay = actions.replayTurn;
  const replayWithFeedback = useCallback(async (...args: Parameters<typeof replay>) => {
    await replay(...args);
    const [turnId, action] = args;
    const message = t(action === 'edit_and_continue' ? 'chat.status.editRewind'
      : action === 'regenerate' ? 'chat.status.regenerateRewind' : 'chat.status.retryRewind');
    setReplayFeedback({ owner, notice: { id: `replay:${turnId}`, kind: 'feedback', message } });
  }, [owner, replay]);
  useEffect(() => {
    if (!replayFeedback) return;
    const timer = setTimeout(() => setReplayFeedback(undefined), 7000);
    return () => clearTimeout(timer);
  }, [replayFeedback]);
  const { availability } = runtime;
  const { archive, accessDenied } = availability;
  const resourcesVisible = input.resourcesVisible && !accessDenied;
  const invalidatedMenu = accessDenied || availability.submit !== null;
  useLayoutEffect(() => {
    if (invalidatedMenu) onCloseItemMenu();
  }, [invalidatedMenu, onCloseItemMenu]);
  useLayoutEffect(() => {
    if (!accessDenied) return;
    clearSystemNotice();
    setNavigationNotice(undefined);
    setReplayFeedback(undefined);
  }, [accessDenied, clearSystemNotice]);
  const hasConfirmedHistory = timeline?.historyViewRevision != null && !timeline.restoredFromCache;
  const retryRecovery = () => {
    if (!timeline?.recoveryError) return;
    void history.retryRecovery(timeline.generation, () => availability.requireAction("write")).then(retried => {
      if (retried === undefined) return;
      setReplayFeedback({ owner, notice: { id: "recovery:" + timeline.generation, kind: "feedback",
        message: t(retried ? "thread.sync.recoverySent" : "thread.sync.recoverySkipped") } });
    }).catch(onError);
  };
  const historyAvailability = runtime.transcriptVisible ? threadHistoryAvailability({ cached: Boolean(timeline?.restoredFromCache),
    initializing: !hasConfirmedHistory && !history.windowReady,
    error: timeline?.recoveryError ?? timeline?.error,
    retry: timeline?.recoveryError ? retryRecovery : history.refreshTurnHistory,
    retryLabel: timeline?.recoveryError ? t("thread.sync.retryRecovery") : undefined }) : undefined;
  const connection = availability.connection;
  const composerAvailability: ThreadStatusAvailability | undefined = archive ? {
    kind: 'archived',
    message: archive.message,
    action: archive.restore ? {
      label: t(archive.restore === 'session' ? 'thread.archive.restoreSession' : 'thread.archive.restoreThread'),
      run: () => {
        const restore = archive.restore === 'session'
          ? runtime.lifecycle.setSessionArchived(requestKey, owner.sessionId, false)
          : runtime.setArchived(owner.threadId, false);
        void restore.catch(onError);
      },
    } : undefined,
  } : connection && (connection.status !== 'checking' || !hasConfirmedHistory && historyAvailability?.kind !== 'cached') ? {
    kind: 'connection',
    message: connection.message,
    action: connection.status === 'failed' || connection.status === 'denied'
      ? { label: t('thread.connection.retry'), run: availability.retry } : undefined,
  } : historyAvailability;
  const showingThreads = input.resourcesVisible && input.resourceTab === 'threads';
  const [archiveScope, setArchiveScope] = useState(false);
  const canObserveDirectory = active && !accessDenied && !timeline?.restoredFromCache && !availability.deletion;
  const showThreads = !accessDenied && showingThreads && !archiveScope && availability.archived === null;
  const reportThread = !accessDenied && owner.threadId !== seed.session.thread_id ? owner.threadId : undefined;
  const directorySource = { port: 0, workspaceId: requestKey, sessionId: owner.sessionId };
  const children = useChildThreadLoader(directorySource, canObserveDirectory && Boolean(showThreads || reportThread),
    showThreads ? undefined : reportThread);
  const teams = useSessionTeams(directorySource, canObserveDirectory && input.resourcesVisible && input.resourceTab === 'teams', true, teamId);
  const reportTurn = children.threads.find(item => item.thread_id === owner.threadId && item.report_status !== 'unknown')?.report_turn_id;
  const currentChildTitle = state.threadSelection?.display_title;
  useEffect(() => { if (currentChildTitle) input.refreshChildTitle(currentChildTitle); }, [input, currentChildTitle]);
  const openTeam = (id: string) => {
    setTeamId(id); input.resourcesVisible = true; input.resourceTab = 'teams'; onUpdate();
  };
  const [mcpAuthorization, setMcpAuthorization] = useState<{ key: string; href: string; confirmed: boolean }>();
  const showMcpAuthorization = !availability.archived && !archive && !accessDenied;
  const observeMcpAuthorization = active && showMcpAuthorization && !connection;
  useLayoutEffect(() => {
    if (!showMcpAuthorization) setMcpAuthorization(undefined);
    else if (!observeMcpAuthorization) setMcpAuthorization(previous => previous?.confirmed
      ? { ...previous, confirmed: false } : previous);
  }, [showMcpAuthorization, observeMcpAuthorization]);
  useEffect(() => {
    if (!observeMcpAuthorization) return;
    const subscription = mcp.observeAuthorization(requestKey, (href, confirmed) => {
      setMcpAuthorization(previous => {
        if (href) return previous?.key === requestKey && previous.href === href && previous.confirmed === confirmed
          ? previous : { key: requestKey, href, confirmed };
        if (confirmed || previous?.key !== requestKey) return undefined;
        return previous.confirmed ? { ...previous, confirmed: false } : previous;
      });
    });
    return () => subscription.dispose();
  }, [mcp, observeMcpAuthorization, requestKey]);
  const contentView = viewOverride ?? state.contentView;
  const savePosition = useCallback((position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => {
    if (contentView === 'default') onPositionChange(position, reason);
  }, [onPositionChange, contentView]);
  const showConversation = useCallback((preview = false) => {
    if (preview) { setOutlinePreview(true); return; }
    if (state.contentView !== 'default') void content.switchContentView('default').catch(onError);
    setOutlinePreview(false);
  }, [content.switchContentView, onError, state.contentView]);
  const suspendedViewport = useRef(false);
  useLayoutEffect(() => {
    // 最小化只暂停观察。已挂载的阅读位置不需要再次执行原生标签页恢复。
    if (!runtime.retainsTranscript) suspendedViewport.current = true;
  }, [runtime.retainsTranscript]);
  const connectViewport = useCallback((controller: TranscriptViewportController | undefined) => {
    const resumed = Boolean(controller && runtime.transcriptVisible && suspendedViewport.current);
    if (resumed) suspendedViewport.current = false;
    onViewportReady(controller ? { ...controller,
      // 隐藏聊天时不把零尺寸 DOM 当作阅读位置；仍保留 controller 供大纲临时预览。
      capture: () => contentView === 'default' ? controller.capture() : undefined,
      capturePresentation: () => () => setOutlinePreview(outlinePreview),
      showConversation,
    } : undefined, resumed);
  }, [contentView, onViewportReady, outlinePreview, runtime.transcriptVisible, showConversation]);
  const fork = (source: SessionForkSourceSelection) => {
    void commands.executeCommand(sessionActionCommands.fork, { owner: { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, gatewayConnectionId: owner.gatewayConnectionId },
      sessionId: owner.sessionId, source }).catch(onError);
  };
  useEffect(() => { if (state.status) console.info('会话状态：', state.status); }, [state.status]);
  useEffect(() => {
    if (state.contentView !== 'resources') return;
    input.resourceTab = 'connections';
    input.resourcesVisible = true;
    onUpdate();
  }, [input, onUpdate, state.contentView]);
  const composerValue = useMemo(() => ({
    ...runtime.composerValue,
    onPickModel,
    onManageConfiguration: (kind: 'agents' | 'modelPlans' | 'voice', id: string, modelId?: string, revealAgentTools?: boolean) => {
      void commands.executeCommand(`backyard.settings.${kind}`,
        { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, gatewayConnectionId: owner.gatewayConnectionId }, id, modelId, revealAgentTools)
        .catch(onError);
    },
  }), [runtime.composerValue, onPickModel, commands, owner.gatewayId, owner.workspaceId, owner.gatewayConnectionId, onError]);
  return <ContextNoticeContinuationContext.Provider value={history.loadMoreContext}><ComposerContext.Provider value={composerValue}>
    <TranscriptEditorContext.Provider value={transcriptEditor}>
    <WorkspaceFileReferenceProvider apiPort={0} workspaceId={requestKey} onOpenInEditor={async reference => {
      const root = resourceFileRootUri(reference.path);
      if (!root) throw new Error(t('thread.host.referenceRootMissing'));
      await editors.openEditor({ resource: withWorkspaceFileConnection(workspaceFileUri(owner, reference.path, root), owner.gatewayConnectionId), options: {
        sourceGroup: groupId,
        selection: reference.selection ? { startLineNumber: reference.selection.startLine, startColumn: reference.selection.startColumn ?? 1,
          endLineNumber: reference.selection.endLine, endColumn: 1 } : undefined,
      } });
    }} onCopyUri={async (path, selection) => {
      const root = resourceFileRootUri(path);
      if (!root) throw new Error(t('thread.host.referenceRootMissing'));
      await commands.executeCommand(COPY_RESOURCE_URI, workspaceFileUri(owner, path, root), undefined, selection);
    }} onOpenBrowser={async url => {
      const thread = { session_id: owner.sessionId, thread_id: owner.threadId };
      const browser = await createWorkspaceBrowser(0, requestKey, thread, 'thread', undefined, url);
      await commands.executeCommand(OPEN_BROWSER_EDITOR, owner, browser.resource_id, groupId, workspaceRequestTargetFromKey(requestKey));
    }} onOpenInFiles={(file, reference) => {
      input.selectedAttachment = undefined;
      input.resourcesVisible = true; input.resourceTab = 'files';
      filePreview.openWorkspaceFileReference(file, reference);
      onUpdate();
    }} onRevealInFiles={target => {
      input.selectedAttachment = undefined;
      input.resourcesVisible = true; input.resourceTab = 'files';
      filePreview.setVisible(false);
      setFileTreeReveal({ ...target, missing: () => onError(t('workbench.files.revealMissing', target.path)) });
      onUpdate();
    }}>
    <div className="native-thread-content">{toolbar(availability.archived !== null, !accessDenied && reportTurn
      ? <TooltipButton type="button" className="button-with-icon" aria-label={t('child.report')} tooltip={t('child.report')}
          onClick={() => onLocateSystemNotice(nodeKey({ kind: 'turn', id: reportTurn }, 'header'))}>
          <span className="codicon codicon-file" aria-hidden="true" />
        </TooltipButton> : undefined, Boolean(availability.deletion) || accessDenied)}
    {!showThreads && reportThread && children.error && <PanelFeedback message={t('child.loadFailed', children.error)}
      retry={children.refresh} retrying={children.loading} />}
    <div className={`native-thread-layout${resourcesVisible ? ' has-resources' : ''}${resourcesVisible && maximizingBrowser ? ' browser-maximized' : ''}`}><div className="native-thread-conversation" style={{ flexGrow: resourcesVisible ? 1 - splitRatio : 1 }}>
      {!accessDenied && (contentView === 'agent' || contentView === 'requests') ? <div className="native-inspection-scope" role="note">
        {t(contentView === 'agent' ? 'thread.host.mainContextScope' : 'thread.host.requestScope', state.currentSession?.title ?? owner.title)}
      </div> : null}
      <TranscriptControlContext.Provider value={control}>
      <TranscriptVisibilityContext.Provider value={runtime.transcriptVisible}>
      <McpToolReferenceContext.Provider value={reference => <McpReference reference={reference}
        requestKey={requestKey} service={mcp} commands={commands} active={observeMcpAuthorization} />}>
      <TranscriptProcessRetentionContext.Provider value={runtime.retainProcess}>
      {accessDenied ? null : <ContentViewSlots error={null} isBootstrapping={false} onRetryGatewayState={async () => { history.refreshTurnHistory(); }}
        cachedConversation={timeline?.restoredFromCache ? <CachedThreadHistory owner={owner} timeline={timeline} /> : undefined}
        contentView={contentView} apiPort={0} workspaceId={requestKey}
        session={state.currentSession} sessionId={owner.sessionId} hasActiveSession activeSessionCacheKey={runtime.scopeKey}
        expandedDetails={state.expandDetails}
        agentStateToolDiagnostics={state.agentStateToolDiagnostics} agentStateJsonl={state.agentStateJsonl} agentStateMessageCount={state.agentStateMessageCount}
        agentStateLoadedAt={state.agentStateLoadedAt} agentStateLoading={state.agentStateLoading} agentStateError={state.agentStateError}
        receivedEvents={runtime.receivedEvents} activeTraceHistory={runtime.traceHistory}
        onLoadOlderTraceHistory={runtime.traces.loadOlder} onRetryTraceHistory={runtime.traces.refresh}
        requestViewVisible={requestViewVisible}
        requestLogs={state.llmRequestLogs} requestLogsLoading={state.llmRequestLogsLoading}
        requestLogsError={state.llmRequestLogsError} requestLogsLoadedAt={state.llmRequestLogsLoadedAt}
        traceNavigation={traceLocation && { ...traceLocation, recordOnly: navigation?.kind === 'trace' && navigation.recordOnly }} onCloseTraceNavigation={onCloseNavigation}
        requestLogNavigation={requestNavigation && { ...requestNavigation, recordOnly: navigation?.kind === 'request' && navigation.recordOnly }} onCloseRequestLogNavigation={onCloseNavigation}
        onRetryRequestLogs={() => { void content.refreshLLMRequestLogs(owner.sessionId); }}
        onLoadOlderRequestLogs={state.llmRequestLogsNextCursor ? () => {
          void content.refreshLLMRequestLogs(owner.sessionId, state.llmRequestLogsNextCursor!);
        } : undefined}
        conversations={runtime.conversations} activeTurnTimeline={timeline} historyWindowReady={history.windowReady}
        initialDisclosures={initialDisclosures} initialProcessAnchors={initialProcessAnchors}
        onLoadAroundTurn={history.loadAroundTurn} onLoadNewerMessages={history.loadNewerTurns} onLoadLatestMessages={history.loadLatestTurns} onLoadOlderMessages={history.loadOlderTurns}
        messageNavigation={messageNavigation}
        onCloseMessageNavigation={onCloseNavigation}
        onNavigationNoticeChange={setNavigationNotice}
        onViewportReady={connectViewport}
        onViewStateChange={savePosition} onViewStateRestoreStatus={runtime.setStatus}
        onLoadTurnDetails={history.loadTurnDetails}
        onRetainTurnBodies={history.retainTurnBodies}
        onLoadAgentStateMessageRawContent={content.loadAgentStateMessageRawContent}
        onReplayTurn={availability.submit === null ? replayWithFeedback : undefined}
        // 已挂载的历史选点由 Fork 预检核实，Thread 实时订阅仍在确认时也可以提交预检。
        onForkConversation={availability.deletion ? undefined : point => {
          if (point.workspaceId !== requestKey || point.sessionId !== owner.sessionId || point.threadId !== owner.threadId) throw new Error(t('thread.host.forkOwnerMismatch'));
          fork(point);
        }}
        onOpenAttachment={(_sessionId, value) => {
          input.selectedAttachment = { file_id: value.file_id, directory_uri: value.directory_uri,
            name: value.name ?? undefined, content_type: value.content_type ?? undefined };
          filePreview.setVisible(false);
          input.resourcesVisible = true; input.resourceTab = 'files'; onUpdate();
        }} />}
      </TranscriptProcessRetentionContext.Provider>
      </McpToolReferenceContext.Provider>
      </TranscriptVisibilityContext.Provider>
      </TranscriptControlContext.Provider>
      <Composer onControlChange={setControl} accessDenied={accessDenied} historyReadBlocked={availability.history !== null} threadId={owner.threadId} onDraftReady={onDraftReady}
        predictionEvent={runtime.composerPredictionEvent} tabMovesFocus={() => TabFocus.getTabFocusMode()}
        onReplayTurn={availability.submit === null ? replayWithFeedback : undefined}
        status={{ onQuestionsRevealed, conversations: accessDenied ? [] : runtime.conversations, timeline: accessDenied ? null : timeline,
          availability: composerAvailability,
          systemNotices: { selected: accessDenied ? undefined : selectedSystemNotice,
            onCloseHistoricalNotice: clearSystemNotice,
            notices: [navigationNotice, replayFeedback?.owner === owner ? replayFeedback.notice : undefined]
              .filter(notice => notice !== undefined),
            onLocate: onLocateSystemNotice, onInspectContext: () => {
              setOutlinePreview(false);
              onCloseNavigation();
              void content.switchContentView('agent').catch(onError);
            } },
          teams: { items: teams.data?.items ?? [], onOpen: openTeam, error: teams.error },
          tasks: { ...runtime.persistentTasks,
            onManage: () => openTasks({ action: 'list', sequence: ++taskIntentSequence.current }),
            onAction: async (task, action) => {
              if (action === 'details' || action === 'history' || action === 'edit') {
                openTasks({ action, task, sequence: ++taskIntentSequence.current });
                return;
              }
              await commands.executeCommand(taskActionCommand(action), {
                owner: { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, gatewayConnectionId: owner.gatewayConnectionId }, task,
              });
            },
          },
          mcpAuthorizationHref: showMcpAuthorization && mcpAuthorization?.key === requestKey ? mcpAuthorization.href : undefined,
          mcpAuthorizationPending: !mcpAuthorization?.confirmed,
          threadOwner: { port: 0, workspaceKey: requestKey, sessionId: owner.sessionId, threadId: owner.threadId },
          active, queueActions: { onWithdraw: actions.withdrawPendingRequests,
            onSteer: actions.steerPendingInput, onReorder: actions.reorderPendingRequests, onLoadMore: actions.loadPendingQueuePage } }} />
    </div>{resourcesVisible && !maximizingBrowser ? <ThreadSash label={t('thread.host.resizeResources')}
      onReset={() => updateSplitRatio(showingBrowser ? 0.73 : 0.42)}
      onResize={sizes => updateSplitRatio(resizeThreadResources(sizes))} /> : null}
      {!accessDenied && <ResourceView input={input} state={state} availability={availability} setArchived={runtime.setArchived}
        refreshSessionResources={content.refreshSessionResources} controlSessionResource={content.controlSessionResource} editors={editors} groupId={groupId} commands={commands} notifications={notifications} active={active} editorVisible={editorVisible} attachment={input.selectedAttachment ?? null} filePreview={filePreview} fileTreeReveal={fileTreeReveal} ratio={splitRatio} onBrowserViewChange={setBrowserView} onUpdate={onUpdate} showFileTreeMenu={showFileTreeMenu} onError={onError}
        childrenSnapshot={children} archiveScope={archiveScope} onToggleArchiveScope={() => setArchiveScope(value => !value)}
        teams={teams} teamId={teamId} onSelectTeam={setTeamId}
        taskIntent={taskIntent} onForkThread={(threadId, point) => fork({ ...point, threadId })} />}</div></div>
    </WorkspaceFileReferenceProvider>
    </TranscriptEditorContext.Provider></ComposerContext.Provider></ContextNoticeContinuationContext.Provider>;
}

export function ThreadEditorView({ input, onQuestionsRevealed, initialDisclosures, initialProcessAnchors, initialSession, initialWorkspaces, presentation, active, editorVisible, editors, groupId, commands, notifications, mcp, onPickModel, onUpdate, showFileTreeMenu, onError, onChooseThread, navigation, readViewportPosition, onViewportReady, onDraftReady, onPositionChange, onCloseNavigation, onLocateSystemNotice, onCloseItemMenu }: { input: ThreadInput; onQuestionsRevealed?: () => void; initialDisclosures?: DisclosureOverrides; initialProcessAnchors?: TranscriptViewportPosition['processAnchors']; initialSession?: Session; initialWorkspaces: GatewayWorkspace[]; presentation: ReturnType<ThreadInput['getPresentation']>; active: boolean; editorVisible: boolean; editors: IEditorService; groupId: number; commands: ICommandService; notifications: INotificationService; mcp: WorkspaceMcpService; onPickModel(request: ModelPickerRequest): Promise<void>; onUpdate: () => void; showFileTreeMenu: ShowFileTreeMenu; onError: (error: unknown) => void; onChooseThread: (anchor: HTMLElement, browse: () => void) => void; navigation?: SearchNavigation; readViewportPosition: () => TranscriptViewportPosition | undefined; onViewportReady: (controller: ThreadViewportController | undefined, resumed?: boolean) => void; onDraftReady: (controller: ComposerEditorController | undefined) => void; onPositionChange: (position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => void; onCloseNavigation: () => void; onLocateSystemNotice: (key: TranscriptNodeKey) => void; onCloseItemMenu: () => void }) {
  const owner = input.owner;
  const requestKey = workspaceRequestKey(owner);
  const { gatewayId, workspaceId, sessionId, threadId, workspaceKey } = owner;
  const subscribeLabel = useCallback((notify: () => void) => {
    const subscription = input.onDidChangeLabel(notify);
    return () => subscription.dispose();
  }, [input]);
  const title = useSyncExternalStore(subscribeLabel, () => input.getName());
  const icon = useSyncExternalStore(subscribeLabel, () => input.getIcon().id);
  const activityDescription = useSyncExternalStore(subscribeLabel, () => input.activityDescription);
  const [seed, setSeed] = useState<ThreadSessionSeed | null>(() => presentation ? {
    ...presentation,
    history: threadHistoryCache.readLoadedWindow({ gatewayId, workspaceId, sessionId, threadId },
      JSON.stringify([workspaceKey, sessionId, threadId])),
  } : null);
  const [error, setError] = useState<string | null>(null);
  const [readDenied, setReadDenied] = useState(false);
  const [cached, setCached] = useState<SessionTurnTimeline | null>(null);
  const [selectedSystemNotice, setSelectedSystemNotice] = useState<ThreadSystemNotice>();
  const openHistoricalNotice = useCallback((notice: ThreadSystemNotice) => setSelectedSystemNotice({ ...notice }), []);
  const clearSystemNotice = useCallback(() => setSelectedSystemNotice(undefined), []);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (presentation) return;
    let disposed = false;
    const controller = new AbortController();
    let cacheOwner: ThreadHistoryOwner | undefined;
    setError(null);
    const cacheLoad = Promise.resolve().then(async () => {
      cacheOwner = { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, sessionId: owner.sessionId, threadId: owner.threadId };
      const timeline = await threadHistoryCache.read(cacheOwner, JSON.stringify([owner.workspaceKey, owner.sessionId, owner.threadId]));
      if (!disposed) setCached(timeline);
      return timeline;
    }).catch((cause: unknown) => {
      if (!disposed) onError(new Error(t('thread.host.readCacheFailed', errorSummary(cause)), { cause: cause }));
      return null;
    });
    const initialize = async () => {
      await Promise.all([
        // 目录点击的权威 Session 只用于首次初始化；URI、恢复和重试仍真实读取。
        attempt === 0 && initialSession ? initialSession : getSession(0, owner.sessionId, requestKey, { signal: controller.signal }),
        // 首次复用所属 Pane 已校验的目录；显式重试沿共享入口刷新。
        attempt === 0 ? initialWorkspaces : awaitWithAbort(workspaceContext.refreshDirectory(), controller.signal)
          .then(() => gateway.workspaces(false, controller.signal)).then(result => result.items), getBrowserUiSettings(0), browserGatewayId(0),
      ]).then(async ([session, workspaces, settings, browserViewScope]) => {
        if (session.session_id !== owner.sessionId || session.workspace_id !== owner.workspaceId) throw new Error(t('thread.host.initializeOwnerMismatch'));
        const history = await cacheLoad;
        if (!disposed) {
          input.rememberPresentation(session, browserViewScope);
          setSeed({ session, workspaces, settings, browserViewScope, history });
        }
      });
    };
    void initialize().catch(async (cause: unknown) => {
      const denied = cause instanceof HttpRequestError && (cause.status === 401 || cause.status === 403);
      // 读取授权撤销或目标已删除时，清除原历史镜像。
      if (cause instanceof HttpRequestError && (denied || cause.status === 404 || cause.status === 410)) {
        if (!disposed) {
          setReadDenied(true);
          clearSystemNotice();
          onCloseItemMenu();
        }
        await cacheLoad;
        if (!disposed) setCached(null);
        if (cacheOwner) await threadHistoryCache.remove(cacheOwner).catch((failure: unknown) => {
          if (!disposed) onError(new Error(t('thread.host.clearCacheFailed', errorSummary(failure)), { cause: failure }));
        });
      }
      if (!disposed) setError(cause instanceof Error ? cause.message : String(cause));
    });
    return () => { disposed = true; controller.abort(); };
  }, [input, owner, initialSession, initialWorkspaces, presentation, attempt, requestKey, onError, onCloseItemMenu, clearSystemNotice]);
  const retry = () => setAttempt(value => value + 1);
  const toolbar = (archived = Boolean(seed?.session.archived_at), report?: ReactNode, deleted = false) => <header className="native-thread-toolbar" role="toolbar" aria-label={t('thread.host.toolbar')}>
    <TooltipButton type="button" className="native-thread-picker button-with-icon" data-compact-label=""
      tooltip={[archived ? `${title} · ${t('thread.archive.archived')}` : t('thread.host.selectThread'), activityDescription].filter(Boolean).join(' · ')}
      aria-label={t('thread.host.selectThread')} aria-description={[archived && t('thread.archive.archived'), activityDescription].filter(Boolean).join(' · ') || undefined}
      aria-haspopup="listbox" onClick={event => onChooseThread(event.currentTarget, () => {
        input.resourcesVisible = true; input.resourceTab = 'threads'; onUpdate();
      })}>
      <SessionStatusIcon iconClass={`codicon-${icon}`} {...input.activity} />
      <span className="button-label">{title}</span>
      {archived ? <span className="codicon codicon-archive" aria-hidden="true" /> : null}
      <span className="codicon codicon-chevron-down" aria-hidden="true" />
    </TooltipButton>
    {!deleted && seed && <ForkOriginActions workspaceId={requestKey} sessionId={owner.sessionId} threadId={owner.threadId} />}
    {!deleted && report}
    <button type="button" className="button-with-icon" title={t('thread.host.toggleResources')} aria-label={t('thread.host.toggleResources')} aria-expanded={input.resourcesVisible}
      onClick={() => { input.resourcesVisible = !input.resourcesVisible; onUpdate(); }}>
      <span className="codicon codicon-layout-sidebar-right" aria-hidden="true" />
    </button>
  </header>;
  return <OpenHistoricalNoticeContext.Provider value={openHistoricalNotice}><div className="thread-history-host">
    {seed ? <WarmConfirmProvider><ThreadConversation input={input} onQuestionsRevealed={onQuestionsRevealed} initialDisclosures={initialDisclosures} initialProcessAnchors={initialProcessAnchors} seed={seed} active={active} editorVisible={editorVisible} editors={editors} groupId={groupId} commands={commands} notifications={notifications} mcp={mcp} onPickModel={onPickModel} onUpdate={onUpdate} showFileTreeMenu={showFileTreeMenu} onError={onError} navigation={navigation} readViewportPosition={readViewportPosition} onViewportReady={onViewportReady} onDraftReady={onDraftReady} onPositionChange={onPositionChange} onCloseNavigation={onCloseNavigation} onLocateSystemNotice={onLocateSystemNotice} onCloseItemMenu={onCloseItemMenu} toolbar={toolbar} selectedSystemNotice={selectedSystemNotice} clearSystemNotice={clearSystemNotice} /></WarmConfirmProvider>
      : <div className="native-thread-conversation">{toolbar()}{!readDenied && cached && <CachedThreadHistory owner={owner} timeline={cached} />}
        <ThreadStatusBar conversations={[]} timeline={null} activeJobId={null} active={active} backendBlocked
          systemNotices={{ selected: readDenied ? undefined : selectedSystemNotice, onCloseHistoricalNotice: clearSystemNotice }}
          availability={threadHistoryAvailability({ cached: Boolean(cached && !readDenied), initializing: true, error, retry })} />
      </div>}</div></OpenHistoricalNoticeContext.Provider>;
}
