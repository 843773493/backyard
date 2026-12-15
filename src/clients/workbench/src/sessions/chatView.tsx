import type { TurnMessageMatchDTO } from '../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
import { ForkOriginActions, OpenForkSourceContext } from "../../../web/src/components/chat/ForkOriginActions.js";
import { TranscriptVisibilityContext } from "../../../web/src/components/chat/TranscriptViewContext.js";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import { useTraceNavigation } from '../../../web/src/hooks/runtime/useTraceNavigation.js';
import { useRequestLogNavigation } from '../../../web/src/hooks/runtime/useRequestLogNavigation.js';
import type { TranscriptViewportController } from '../../../web/src/components/chat/useTranscriptVirtualScroller.js';
import type { TranscriptViewportPosition, TranscriptViewportChangeReason } from '../../../web/src/components/chat/useTranscriptNavigation.js';
import { transcriptNodePosition } from '../../../web/src/components/chat/useTranscriptNavigation.js';
import { nodeKey, type TranscriptNodeKey } from '../../../web/src/state/timeline/transcriptNodes.js';
import { EditorPaneSelectionChangeReason } from '../../upstream/src/vs/workbench/common/editor.js';
import type { ThreadLocation } from './threadPane.js';
import { DisposableStore, toDisposable, type IDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import ContentViewSlots from '../../../web/src/components/shell/ContentViewSlots.js';
import Composer, { ComposerUserPreferencesContext } from '../../../web/src/components/composer/Composer.js';
import type { ModelPickerRequest } from '../../../web/src/state/modelPlanState.js';
import { ComposerModelPicker } from './modelPicker.js';
import { ComposerDiagnosticsContext } from '../../../web/src/components/composer/ComposerDiagnosticsContext.js';
import { ThreadSystemNoticeContext } from '../../../web/src/components/composer/ThreadSystemNotices.js';
import type { ThreadSystemNotice } from '../../../web/src/state/threadStatus.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { IStorageService, StorageScope, StorageTarget } from '../../upstream/src/vs/platform/storage/common/storage.js';
import type { ComposerDraftController } from '../../../web/src/hooks/composer/useComposerDraft.js';
import WarmConfirmProvider from '../../../web/src/components/shell/WarmConfirmProvider.js';
import TooltipButton from '../../../web/src/components/overlays/TooltipButton.js';
import { ComposerContext } from '../../../web/src/hooks/app/appContext.js';
import { useThreadSessionRuntime, type ThreadSessionSeed } from '../../../web/src/hooks/session/useThreadSessionRuntime.js';
import { useSessionTeams } from '../../../web/src/hooks/session/useSessionTeams.js';
import { useSessionControl } from '../../../web/src/hooks/session/useSessionDirectory.js';
import { useChildThreadLoader } from '../../../web/src/hooks/session/useChildThreadLoader.js';
import { getSession } from '../../../web/src/api.js';
import { getSessionTurnBootstrap } from '../../../web/src/api/session/sessionTurnHistory.js';
import { browserGatewayId, getBrowserUiSettings } from '../../../web/src/hooks/settings/browserUiSettings.js';
import type { GatewayWorkspace, Session, WebUiLayoutSettings } from '../../../web/src/types/backend.js';
import { gateway } from '../workspace/agentApi.js';
import { ThreadInput, threadOpenOptions } from './threadInput.js';
import type { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { ReactSurface } from '../react/surface.js';
import { ResourceView, reportResourceStatus } from './resourceView.js';
import { WorkspaceCodePreviewContext, type WorkspaceCodePreviewRenderer } from '../../../web/src/components/workspace/preview/WorkspaceCodePreview.js';
import { createCodePreviewRenderer } from './codePreview.js';
import { ChatItemActions } from './itemActions.js';
import { ChatHoverContext, ChatItemMenuContext, ContextNoticeContinuationContext, OpenChatItemContentContext, OpenModelRequestContext, TranscriptEditorContext,
  type ChatItemMenuRequest } from '../../../web/src/components/chat/itemContextMenu.js';
import { ChatItemMenu } from './chatItemMenu.js';
import type { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { productStyles } from '../react/productStyles.js';
import viewStyle from './chatView.css?text';
import { WorkspaceFileReferenceProvider } from '../../../web/src/components/workspace/WorkspaceFileReferenceContext.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { withWorkspaceFileConnection, workspaceFileUri } from '../workspace/workspaceFiles.js';
import { COPY_RESOURCE_URI } from '../resources/resourceActions.js';
import { useWorkspacePreviewTabs } from '../../../web/src/hooks/workspace/useWorkspacePreviewTabs.js';
import { resizeThreadResources } from '../../../web/src/layout/workbenchLayout.js';
import { installPointerDrag } from '../../../web/src/utils/pointerDrag.js';
import type { ShowFileTreeMenu } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTreeContextMenu.js';
import { threadHistoryCache, type ThreadHistoryOwner } from '../../../web/src/state/threadHistoryCache.js';
import type { SessionTurnTimeline } from '../../../web/src/state/session/turnTimeline.js';
import { HttpRequestError } from '../../../web/src/api/http.js';
import { CachedThreadHistory } from './cachedThreadHistory.js';
import ThreadStatusBar from '../../../web/src/components/composer/ThreadStatusBar.js';
import type { SessionForkSourceSelection } from '../../../web/src/hooks/shell/useSessionForkDialog.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { sessionActionCommands } from '../search/sessionActions.js';
import { taskActionCommand } from '../persistentTasks/actions.js';
import type { TaskViewIntent } from '../../../web/src/components/workspace/persistentTasks/PersistentTasks.js';
import { IMcpService } from '../../upstream/src/vs/workbench/contrib/mcp/common/mcpTypes.js';
import { WorkspaceMcpService } from '../mcp/service.js';


type SearchNavigation = Exclude<ThreadLocation, { kind: 'viewport' }>;
interface ThreadViewportController extends TranscriptViewportController {
  capturePresentation(): () => void;
  showConversation(preview?: boolean): void;
}

function ThreadConversation({ input, seed, active, editors, groupId, commands, notifications, mcp, onPickModel, onUpdate, showFileTreeMenu, onError, navigation, onViewportReady, onDraftReady, onPositionChange, onCloseNavigation, onLocateSystemNotice, toolbar }: {
  input: ThreadInput; seed: ThreadSessionSeed; active: boolean; editors: IEditorService; groupId: number; onUpdate: () => void;
  commands: ICommandService; notifications: INotificationService; mcp: WorkspaceMcpService;
  onPickModel(request: ModelPickerRequest): Promise<void>;
  showFileTreeMenu: ShowFileTreeMenu;
  onError: (message: string) => void;
  navigation?: SearchNavigation;
  onViewportReady: (controller: ThreadViewportController | undefined) => void;
  onDraftReady: (controller: ComposerDraftController | undefined) => void;
  onPositionChange: (position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => void;
  onCloseNavigation: () => void;
  onLocateSystemNotice: (key: TranscriptNodeKey) => void;
  toolbar: (archived?: boolean, report?: ReactNode, deleted?: boolean) => ReactNode;
}) {
  const owner = input.owner;
  const requestKey = workspaceRequestKey(owner);
  const messageNavigation = navigation?.kind === 'message' ? navigation.match : undefined;
  const requestLogNavigation = navigation?.kind === 'request' ? navigation.match : undefined;
  const traceNavigation = navigation?.kind === 'trace' ? navigation.match : undefined;
  const [selectedSystemNotice, setSelectedSystemNotice] = useState<ThreadSystemNotice>();
  const [navigationNotice, setNavigationNotice] = useState<ThreadSystemNotice>();
  const openSystemNotice = useCallback((notice: ThreadSystemNotice) => setSelectedSystemNotice({ ...notice }), []);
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
  const [teamId, setTeamId] = useState<string>();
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
  const stopResize = useRef<(() => void) | null>(null);
  useEffect(() => () => stopResize.current?.(), []);
  const onSessionCreated = useCallback(async (session: Session, workspaceKey: string | null) => {
    if (workspaceKey !== requestKey || session.workspace_id !== owner.workspaceId || !session.thread_id) throw new Error(t('thread.host.newSessionOwnerMismatch'));
    await editors.openEditor(new ThreadInput({ ...owner, sessionId: session.session_id, threadId: session.thread_id, title: session.title }), threadOpenOptions(owner.gatewayConnectionId, { pinned: true, sourceGroup: groupId }));
  }, [owner, requestKey, editors, groupId]);
  const runtime = useThreadSessionRuntime({ owner, seed, active, onSessionCreated, onError });
  const persistFilePreview = useCallback((layout: WebUiLayoutSettings) => { input.filePreviewLayout = layout; }, [input]);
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
  useEffect(() => {
    // 自动命名等运行时回执已进入会话镜像，只更新宿主标签，不回送给同一运行时。
    if (state.currentSession) input.rememberSession(state.currentSession);
  }, [input, state.currentSession]);
  const [replayFeedback, setReplayFeedback] = useState<{ owner: typeof owner; notice: ThreadSystemNotice }>();
  const replay = actions.replayTurn;
  const replayWithFeedback = useCallback(async (...args: Parameters<typeof replay>) => {
    await replay(...args);
    const [messageId, action] = args;
    const message = t(action === 'edit_and_continue' ? 'chat.status.editRewind'
      : action === 'regenerate' ? 'chat.status.regenerateRewind' : 'chat.status.retryRewind');
    setReplayFeedback({ owner, notice: { id: `replay:${messageId}`, kind: 'feedback', message } });
  }, [owner, replay]);
  useEffect(() => {
    if (!replayFeedback) return;
    const timer = setTimeout(() => setReplayFeedback(undefined), 7000);
    return () => clearTimeout(timer);
  }, [replayFeedback]);
  const { availability } = runtime;
  const { archive } = availability;
  const readOnlyComposer = archive ? {
    message: archive.message,
    action: archive.restore ? {
      label: t(archive.restore === 'session' ? 'thread.archive.restoreSession' : 'thread.archive.restoreThread'),
      run: () => {
        const restore = archive.restore === 'session'
          ? runtime.lifecycle.setSessionArchived(requestKey, owner.sessionId, false)
          : runtime.setArchived(owner.threadId, false);
        void restore.catch(error => onError(String(error)));
      },
    } : undefined,
  } : undefined;
  const composerUnavailable = availability.connection ? {
    message: availability.connection.message,
    accessDenied: availability.accessDenied,
    onRetry: availability.connection.status === 'failed' || availability.connection.status === 'denied' ? availability.retry : undefined,
  } : undefined;
  const threadsVisible = active && input.resourcesVisible && input.resourceTab === 'threads';
  const [archiveScope, setArchiveScope] = useState(false);
  const control = useSessionControl(0, requestKey, owner.sessionId, active && !timeline?.restoredFromCache && !availability.deletion);
  const showThreads = threadsVisible && !archiveScope && availability.archived === null;
  const reportThread = owner.threadId !== seed.session.thread_id ? owner.threadId : undefined;
  const children = useChildThreadLoader(showThreads || reportThread ? control : null, showThreads ? undefined : reportThread);
  const teams = useSessionTeams(control, input.resourcesVisible && input.resourceTab === 'teams');
  const reportTurn = children.threads.find(item => item.thread_id === owner.threadId && item.report_status !== 'unknown')?.report_turn_id;
  const currentChildTitle = state.threadSelection?.display_title;
  useEffect(() => { if (currentChildTitle) input.refreshChildTitle(currentChildTitle); }, [input, currentChildTitle]);
  const openTeam = (id: string) => {
    setTeamId(id); input.resourcesVisible = true; input.resourceTab = 'teams'; onUpdate();
  };
  const [mcpAuthorizationHref, setMcpAuthorizationHref] = useState<string>();
  const observeMcpAuthorization = active && !readOnlyComposer && !composerUnavailable;
  useEffect(() => {
    setMcpAuthorizationHref(undefined);
    if (!observeMcpAuthorization) return;
    const subscription = mcp.observeAuthorization(requestKey, setMcpAuthorizationHref);
    return () => subscription.dispose();
  }, [mcp, observeMcpAuthorization, requestKey]);
  const requestNavigation = useRequestLogNavigation(0, requestKey, owner.sessionId, requestLogNavigation);
  const traceLocation = useTraceNavigation(0, requestKey, owner.sessionId, owner.threadId, traceNavigation);
  const [outlinePreview, setOutlinePreview] = useState(false);
  const contentView = outlinePreview || navigation?.kind === 'message' ? 'default' : traceLocation ? 'events' : requestNavigation ? 'requests' : state.contentView;
  const savePosition = useCallback((position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => {
    if (reason !== 'layout') runtime.views.saveSessionViewState(position);
    if (contentView === 'default') onPositionChange(position, reason);
  }, [runtime.views.saveSessionViewState, onPositionChange, contentView]);
  const showConversation = useCallback((preview = false) => {
    if (preview) { setOutlinePreview(true); return; }
    if (state.contentView !== 'default') void content.switchContentView('default').catch((error: unknown) => onError(String(error)));
    setOutlinePreview(false);
  }, [content.switchContentView, onError, state.contentView]);
  const connectViewport = useCallback((controller: TranscriptViewportController | undefined) => {
    onViewportReady(controller ? { ...controller,
      // 隐藏聊天时不把零尺寸 DOM 当作阅读位置；仍保留 controller 供大纲临时预览。
      capture: () => contentView === 'default' ? controller.capture() : undefined,
      capturePresentation: () => () => setOutlinePreview(outlinePreview),
      showConversation,
    } : undefined);
  }, [contentView, onViewportReady, outlinePreview, showConversation]);
  const fork = (source: SessionForkSourceSelection) => {
    void commands.executeCommand(sessionActionCommands.fork, { owner: { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, gatewayConnectionId: owner.gatewayConnectionId },
      sessionId: owner.sessionId, source }).catch(cause => onError(String(cause)));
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
    onManageConfiguration: (kind: 'agents' | 'modelPlans', id: string, modelId?: string, revealAgentTools?: boolean) => {
      void commands.executeCommand(`boxteam.settings.${kind}`,
        { gatewayId: owner.gatewayId, workspaceId: owner.workspaceId, gatewayConnectionId: owner.gatewayConnectionId }, id, modelId, revealAgentTools)
        .catch(error => onError(error instanceof Error ? error.message : String(error)));
    },
  }), [runtime.composerValue, onPickModel, commands, owner.gatewayId, owner.workspaceId, owner.gatewayConnectionId, onError]);
  return <ContextNoticeContinuationContext.Provider value={history.loadMoreContext}><ComposerContext.Provider value={composerValue}>
    <TranscriptEditorContext.Provider value={transcriptEditor}>
    <WorkspaceFileReferenceProvider apiPort={0} workspaceId={requestKey} onOpen={async reference => {
      const root = resourceFileRootUri(reference.path);
      if (!root) throw new Error(t('thread.host.referenceRootMissing'));
      await editors.openEditor({ resource: withWorkspaceFileConnection(workspaceFileUri(owner, reference.path, root), owner.gatewayConnectionId), options: {
        sourceGroup: groupId,
        selection: reference.selection ? { startLineNumber: reference.selection.startLine, startColumn: reference.selection.startColumn ?? 1,
          endLineNumber: reference.selection.endLine, endColumn: 1 } : undefined,
      } });
    }} onCopyUri={async path => {
      const root = resourceFileRootUri(path);
      if (!root) throw new Error(t('thread.host.referenceRootMissing'));
      await commands.executeCommand(COPY_RESOURCE_URI, workspaceFileUri(owner, path, root));
    }} onOpenInFiles={(file, reference) => {
      input.selectedAttachment = undefined;
      input.resourcesVisible = true; input.resourceTab = 'files';
      filePreview.openWorkspaceFileReference(file, reference);
      onUpdate();
    }}>
    <div className="native-thread-content">{toolbar(availability.archived !== null, reportTurn
      ? <TooltipButton type="button" className="button-with-icon" aria-label={t('child.report')} tooltip={t('child.report')}
          onClick={() => onLocateSystemNotice(nodeKey({ kind: 'turn', id: reportTurn }, 'header'))}>
          <span className="codicon codicon-file" aria-hidden="true" />
        </TooltipButton> : undefined, Boolean(availability.deletion))}
    <div className={`native-thread-layout${input.resourcesVisible ? ' has-resources' : ''}${maximizingBrowser ? ' browser-maximized' : ''}`}><div className="native-thread-conversation" style={{ flexGrow: input.resourcesVisible ? 1 - splitRatio : 1 }}>
      {!timeline?.restoredFromCache && (contentView === 'agent' || contentView === 'requests') ? <div className="native-inspection-scope" role="note">
        {t(contentView === 'agent' ? 'thread.host.mainContextScope' : 'thread.host.requestScope', state.currentSession?.title ?? owner.title)}
      </div> : null}
      <ThreadSystemNoticeContext.Provider value={openSystemNotice}>
      {timeline?.restoredFromCache ? <CachedThreadHistory owner={owner} timeline={timeline} />
        : <ContentViewSlots error={null} isBootstrapping={false} onRetryGatewayState={async () => { history.refreshTurnHistory(); }}
        contentView={contentView} apiPort={0} workspaceId={requestKey}
        session={state.currentSession} sessionId={owner.sessionId} hasActiveSession activeSessionCacheKey={runtime.scopeKey}
        expandedDetails={state.expandDetails}
        agentStateJsonl={state.agentStateJsonl} agentStateMessageCount={state.agentStateMessageCount}
        agentStateLoadedAt={state.agentStateLoadedAt} agentStateLoading={state.agentStateLoading} agentStateError={state.agentStateError}
        receivedEvents={runtime.receivedEvents} activeTraceHistory={runtime.traceHistory}
        onLoadOlderTraceHistory={runtime.traces.loadOlder} onRetryTraceHistory={runtime.traces.refresh}
        requestLogs={state.llmRequestLogs} requestLogsLoading={state.llmRequestLogsLoading}
        requestLogsError={state.llmRequestLogsError} requestLogsLoadedAt={state.llmRequestLogsLoadedAt}
        traceNavigation={traceLocation && { ...traceLocation, recordOnly: navigation?.kind === 'trace' && navigation.recordOnly }} onCloseTraceNavigation={onCloseNavigation}
        requestLogNavigation={requestNavigation && { ...requestNavigation, recordOnly: navigation?.kind === 'request' && navigation.recordOnly }} onCloseRequestLogNavigation={onCloseNavigation}
        onRetryRequestLogs={() => { void content.refreshLLMRequestLogs(owner.sessionId); }}
        conversations={runtime.transcriptConversations} activeTurnTimeline={timeline}
        sessionViewStates={state.sessionViewStates}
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
        onForkConversation={availability.history ? undefined : point => {
          if (point.workspaceId !== requestKey || point.sessionId !== owner.sessionId || point.threadId !== owner.threadId) throw new Error(t('thread.host.forkOwnerMismatch'));
          fork(point);
        }}
        onOpenAttachment={(_sessionId, value) => {
          input.selectedAttachment = { file_id: value.file_id, directory_uri: value.directory_uri,
            name: value.name ?? undefined, content_type: value.content_type ?? undefined };
          filePreview.setVisible(false);
          input.resourcesVisible = true; input.resourceTab = 'files'; onUpdate();
        }} />}
      </ThreadSystemNoticeContext.Provider>
      <Composer readOnly={readOnlyComposer} unavailable={composerUnavailable} threadId={owner.threadId} onDraftReady={onDraftReady}
        onReplayTurn={availability.submit === null ? replayWithFeedback : undefined}
        status={{ conversations: runtime.conversations, timeline,
          echoOperationId: runtime.echoOperationId,
          historySync: timeline && (timeline.error || timeline.restoredFromCache)
            ? { error: timeline.error, onRetry: history.refreshTurnHistory, cached: timeline.restoredFromCache } : undefined,
          systemNotices: { selected: selectedSystemNotice,
            notices: [navigationNotice, replayFeedback?.owner === owner ? replayFeedback.notice : undefined]
              .filter(notice => notice !== undefined),
            onLocate: onLocateSystemNotice, onInspectContext: () => {
              setOutlinePreview(false);
              onCloseNavigation();
              void content.switchContentView('agent').catch((error: unknown) => onError(String(error)));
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
          mcpAuthorizationHref: observeMcpAuthorization ? mcpAuthorizationHref : undefined,
          threadOwner: { port: 0, workspaceKey: requestKey, sessionId: owner.sessionId, threadId: owner.threadId },
          active, queueActions: { onClear: actions.clearPendingRequests,
            onRemove: actions.removePendingRequest, onChangePolicy: actions.updatePendingRequestPolicy, onReorder: actions.reorderPendingRequests } }} />
    </div>{input.resourcesVisible && !maximizingBrowser ? <button type="button" className="layout-sash" aria-label={t('thread.host.resizeResources')}
      role="separator" aria-orientation="vertical" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(splitRatio * 100)}
      title={t('thread.host.resizeResourcesHint')} onDoubleClick={() => updateSplitRatio(showingBrowser ? 0.73 : 0.42)}
      onKeyDown={event => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key) || event.ctrlKey || event.altKey || event.metaKey) return;
        event.preventDefault(); event.stopPropagation();
        const layout = event.currentTarget.parentElement!;
        const leftWidth = layout.querySelector<HTMLElement>('.native-thread-conversation')!.getBoundingClientRect().width;
        const rightWidth = layout.querySelector<HTMLElement>('.native-thread-resources')!.getBoundingClientRect().width;
        const deltaX = event.key === 'Home' ? -leftWidth : event.key === 'End' ? rightWidth : event.key === 'ArrowLeft' ? -20 : 20;
        const ratio = resizeThreadResources({ leftWidth, rightWidth, deltaX });
        updateSplitRatio(ratio);
      }}
      onLostPointerCapture={() => stopResize.current?.()}
      onPointerDown={event => {
        event.preventDefault(); stopResize.current?.();
        // 拖动越过远端 iframe 时仍由外层分隔线接收事件。
        event.currentTarget.setPointerCapture(event.pointerId);
        const layout = event.currentTarget.parentElement!;
        const leftWidth = layout.querySelector<HTMLElement>('.native-thread-conversation')!.getBoundingClientRect().width;
        const rightWidth = layout.querySelector<HTMLElement>('.native-thread-resources')!.getBoundingClientRect().width;
        const startX = event.clientX;
        stopResize.current = installPointerDrag('is-layout-resizing', move => {
          const ratio = resizeThreadResources({ leftWidth, rightWidth, deltaX: move.clientX - startX });
          updateSplitRatio(ratio);
        }, () => { stopResize.current = null; }, event.currentTarget.ownerDocument);
      }} /> : null}
      <ResourceView input={input} runtime={runtime} editors={editors} groupId={groupId} commands={commands} notifications={notifications} active={active} attachment={input.selectedAttachment ?? null} filePreview={filePreview} ratio={splitRatio} onBrowserViewChange={setBrowserView} onUpdate={onUpdate} showFileTreeMenu={showFileTreeMenu} onError={onError}
        childrenSnapshot={children} archiveScope={archiveScope} onToggleArchiveScope={() => setArchiveScope(value => !value)}
        teams={teams} teamId={teamId} onSelectTeam={setTeamId}
        taskIntent={taskIntent} onForkThread={(threadId, point) => fork({ ...point, threadId })} /></div></div>
    </WorkspaceFileReferenceProvider>
    </TranscriptEditorContext.Provider></ComposerContext.Provider></ContextNoticeContinuationContext.Provider>;
}

function ChatView({ input, initialSession, initialWorkspaces, presentation, active, editors, groupId, commands, notifications, mcp, onPickModel, onUpdate, showFileTreeMenu, onError, onChooseThread, navigation, onViewportReady, onDraftReady, onPositionChange, onCloseNavigation, onLocateSystemNotice }: { input: ThreadInput; initialSession?: Session; initialWorkspaces: GatewayWorkspace[]; presentation: ReturnType<ThreadInput['getPresentation']>; active: boolean; editors: IEditorService; groupId: number; commands: ICommandService; notifications: INotificationService; mcp: WorkspaceMcpService; onPickModel(request: ModelPickerRequest): Promise<void>; onUpdate: () => void; showFileTreeMenu: ShowFileTreeMenu; onError: (message: string) => void; onChooseThread: (anchor: HTMLElement, browse: () => void) => void; navigation?: SearchNavigation; onViewportReady: (controller: ThreadViewportController | undefined) => void; onDraftReady: (controller: ComposerDraftController | undefined) => void; onPositionChange: (position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => void; onCloseNavigation: () => void; onLocateSystemNotice: (key: TranscriptNodeKey) => void }) {
  const owner = input.owner;
  const requestKey = workspaceRequestKey(owner);
  const { gatewayId, workspaceId, sessionId, threadId, workspaceKey } = owner;
  const subscribeLabel = useCallback((notify: () => void) => {
    const subscription = input.onDidChangeLabel(notify);
    return () => subscription.dispose();
  }, [input]);
  const title = useSyncExternalStore(subscribeLabel, () => input.getName());
  const [seed, setSeed] = useState<ThreadSessionSeed | null>(() => presentation ? {
    ...presentation,
    history: threadHistoryCache.readLoadedWindow({ gatewayId, workspaceId, sessionId, threadId },
      JSON.stringify([workspaceKey, sessionId, threadId])),
  } : null);
  const [error, setError] = useState<string | null>(null);
  const [cached, setCached] = useState<SessionTurnTimeline | null>(null);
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
      if (!disposed) onError(t('thread.host.readCacheFailed', String(cause)));
      return null;
    });
    const initialize = async () => {
      // 历史首读与宿主初始化并行；沿原 seed 挂载 Composer，不等待历史响应才能输入。
      const bootstrap = getSessionTurnBootstrap(0, owner.sessionId, requestKey, controller.signal, owner.threadId).then(value => {
        if (value.session.session_id !== owner.sessionId || value.session.workspace_id !== owner.workspaceId
          || value.thread_id !== owner.threadId) throw new Error(t('thread.host.initializeOwnerMismatch'));
        return value;
      });
      const seed = Promise.all([
        // 目录点击的权威 Session 只用于首次初始化；URI、恢复和重试仍真实读取。
        attempt === 0 && initialSession ? initialSession : getSession(0, owner.sessionId, requestKey),
        // 首次复用所属 Pane 刚校验的真实目录；显式重试仍重读登记。
        attempt === 0 ? initialWorkspaces : gateway.workspaces(false, controller.signal).then(result => result.items), getBrowserUiSettings(0), browserGatewayId(0),
      ]).then(async ([session, workspaces, settings, browserViewScope]) => {
        if (session.session_id !== owner.sessionId || session.workspace_id !== owner.workspaceId) throw new Error(t('thread.host.initializeOwnerMismatch'));
        const history = await cacheLoad;
        if (!disposed) {
          input.rememberPresentation(session, browserViewScope);
          setSeed({ session, bootstrap, workspaces, settings, browserViewScope, history });
        }
      });
      // 首读可能先于挂载失败；原历史 owner 消费同一拒绝并保留只读缓存及重试出口。
      await Promise.all([seed, bootstrap.catch(() => undefined)]);
    };
    void initialize().catch(async (cause: unknown) => {
      // 已删除的会话不能继续显示浏览器旧记录，清除镜像后明确显示后端错误。
      if (cause instanceof HttpRequestError && (cause.status === 404 || cause.status === 410)) {
        await cacheLoad;
        if (!disposed) setCached(null);
        if (cacheOwner) await threadHistoryCache.remove(cacheOwner).catch((failure: unknown) => {
          if (!disposed) onError(t('thread.host.clearCacheFailed', String(failure)));
        });
      }
      if (!disposed) setError(cause instanceof Error ? cause.message : String(cause));
    });
    return () => { disposed = true; controller.abort(); };
  }, [input, owner, initialSession, initialWorkspaces, presentation, attempt, requestKey, onError]);
  const retry = () => setAttempt(value => value + 1);
  const toolbar = (archived = Boolean(seed?.session.archived_at), report?: ReactNode, deleted = false) => <header className="native-thread-toolbar" role="toolbar" aria-label={t('thread.host.toolbar')}>
    <button type="button" className="native-thread-picker button-with-icon" data-compact-label=""
      title={archived ? `${title} · ${t('thread.archive.archived')}` : t('thread.host.selectThread')}
      aria-label={t('thread.host.selectThread')} aria-description={archived ? t('thread.archive.archived') : undefined}
      aria-haspopup="listbox" onClick={event => onChooseThread(event.currentTarget, () => {
        input.resourcesVisible = true; input.resourceTab = 'threads'; onUpdate();
      })}>
      <span className="codicon codicon-comment-discussion" aria-hidden="true" /><span className="button-label">{title}</span>
      {archived ? <span className="codicon codicon-archive" aria-hidden="true" /> : null}
      <span className="codicon codicon-chevron-down" aria-hidden="true" />
    </button>
    {!deleted && seed && <ForkOriginActions workspaceId={requestKey} sessionId={owner.sessionId} threadId={owner.threadId} />}
    {!deleted && report}
    <button type="button" className="button-with-icon" title={t('thread.host.toggleResources')} aria-label={t('thread.host.toggleResources')} aria-expanded={input.resourcesVisible}
      onClick={() => { input.resourcesVisible = !input.resourcesVisible; onUpdate(); }}>
      <span className="codicon codicon-layout-sidebar-right" aria-hidden="true" />
    </button>
  </header>;
  return <div className="thread-history-host">
    {seed ? <WarmConfirmProvider><ThreadConversation input={input} seed={seed} active={active} editors={editors} groupId={groupId} commands={commands} notifications={notifications} mcp={mcp} onPickModel={onPickModel} onUpdate={onUpdate} showFileTreeMenu={showFileTreeMenu} onError={onError} navigation={navigation} onViewportReady={onViewportReady} onDraftReady={onDraftReady} onPositionChange={onPositionChange} onCloseNavigation={onCloseNavigation} onLocateSystemNotice={onLocateSystemNotice} toolbar={toolbar} /></WarmConfirmProvider>
      : <div className="native-thread-conversation">{toolbar()}{cached && <CachedThreadHistory owner={owner} timeline={cached} />}
        <ThreadStatusBar conversations={[]} timeline={null} activeJobId={null} active={active} backendBlocked
          availability={{ message: error ? t(cached ? 'thread.host.syncFailed' : 'thread.host.initializeFailed', error)
            : t(cached ? 'thread.status.cached' : 'thread.host.restoring'),
            action: error ? { label: t('thread.connection.retry'), run: retry } : undefined }} /></div>}</div>;
}

const composerInterruptPreference = 'boxteam.composer.interruptByDefault';
const composerSteerPreference = 'boxteam.composer.steerOnEnter';

export class ChatSurface {
  private readonly log: ILogService;
  private readonly mcp: WorkspaceMcpService;
  private readonly storage: IStorageService;
  private readonly preferenceBindings = new DisposableStore();
  private readonly setDefaultStopAction = (action: 'pause' | 'interrupt') =>
    this.storage.store(composerInterruptPreference, action === 'interrupt' ? true : undefined, StorageScope.PROFILE, StorageTarget.MACHINE);
  private readonly setDefaultEnterAction = (action: 'queue' | 'steer') =>
    this.storage.store(composerSteerPreference, action === 'steer' ? true : undefined, StorageScope.PROFILE, StorageTarget.MACHINE);
  private readonly surface: ReactSurface;
  private readonly renderCodePreview: WorkspaceCodePreviewRenderer;
  private readonly modelPicker: ComposerModelPicker;
  private readonly itemMenu: ChatItemMenu;
  private readonly itemActions: ChatItemActions;
  private active: boolean;
  private location?: ThreadLocation;
  private findMatch?: TurnMessageMatchDTO;
  private viewport?: ThreadViewportController;
  private draft?: ComposerDraftController;
  private previewGeneration = 0;
  private previewPosition?: TranscriptViewportPosition;
  private pendingNavigation?: { position: TranscriptViewportPosition; preview: boolean };
  constructor(container: HTMLElement, private readonly input: ThreadInput, private readonly editors: IEditorService, visible: boolean,
    private readonly showFileTreeMenu: ShowFileTreeMenu,
    private readonly notifications: INotificationService,
    private readonly commands: ICommandService,
    private readonly initialWorkspaces: GatewayWorkspace[],
    instantiation: IInstantiationService,
    private readonly groupId: number,
    private readonly onChooseThread: (anchor: HTMLElement, browse: () => void) => void,
    private readonly onSelectionChange: (reason: EditorPaneSelectionChangeReason) => void,
    private readonly initialSession?: Session,
    private readonly presentation?: ReturnType<ThreadInput['getPresentation']>) {
    const mcp = instantiation.invokeFunction(accessor => accessor.get(IMcpService));
    if (!(mcp instanceof WorkspaceMcpService)) throw new Error(t('workbench.mcp.sharedOwnerRequired'));
    this.mcp = mcp;
    this.log = instantiation.invokeFunction(accessor => accessor.get(ILogService));
    this.storage = instantiation.invokeFunction(accessor => accessor.get(IStorageService));
    this.preferenceBindings.add(this.storage.onDidChangeValue(StorageScope.PROFILE, undefined, this.preferenceBindings)(({ key }) => {
      if (key === composerInterruptPreference || key === composerSteerPreference) this.render();
    }));
    this.renderCodePreview = createCodePreviewRenderer(instantiation);
    this.modelPicker = instantiation.createInstance(ComposerModelPicker);
    this.itemMenu = instantiation.createInstance(ChatItemMenu);
    this.itemActions = instantiation.createInstance(ChatItemActions);
    this.surface = new ReactSurface(container, [...productStyles, viewStyle], message => this.log.error(message));
    this.active = visible; this.render();
  }
  captureDraft(): ComposerDraftController {
    if (!this.draft) throw new Error(t('thread.host.draftNotReady'));
    return this.draft;
  }
  update(): void { this.render(); }
  getLocation(): ThreadLocation | undefined { return this.location; }
  captureLocation(): ThreadLocation | undefined {
    if (this.location && this.location.kind !== 'viewport') return this.location;
    const position = this.previewPosition ?? this.viewport?.capture();
    return position && (position.follow_latest || position.reading_anchor)
      ? { kind: 'viewport', position: { ...this.location?.position, ...position } }
      : this.location;
  }
  revealLocation(location: ThreadLocation, reason = EditorPaneSelectionChangeReason.NAVIGATION): void {
    this.clearFindMatch();
    // 在真正跳转前刷新来源位置；预览期间使用已捕获的原位置。
    if (reason === EditorPaneSelectionChangeReason.NAVIGATION && (!this.location || this.location.kind === 'viewport')) {
      const position = this.previewPosition ?? this.viewport?.capture();
      if (position) {
        this.location = { kind: 'viewport', position };
        this.onSelectionChange(EditorPaneSelectionChangeReason.USER);
      }
    }
    this.location = structuredClone(location);
    this.previewPosition = undefined;
    this.pendingNavigation = undefined;
    this.onSelectionChange(reason);
    if (location.kind === 'viewport') {
      // 原 viewState 恢复只还原阅读位置；不能切走已有日志页或触发主动定位提示。
      const restoring = reason === EditorPaneSelectionChangeReason.PROGRAMMATIC;
      if (this.viewport) {
        if (!restoring) this.viewport.showConversation();
        this.viewport.navigate(location.position, restoring);
      } else this.pendingNavigation = { position: location.position, preview: restoring };
    } else if (location.kind === 'message') this.viewport?.showConversation();
    this.render();
  }
  revealFindMatch(match: TurnMessageMatchDTO): void {
    this.location = undefined;
    this.previewPosition = undefined;
    this.pendingNavigation = undefined;
    this.findMatch = match;
    this.viewport?.showConversation();
    this.render();
  }
  clearFindMatch(): void {
    if (!this.findMatch) return;
    this.findMatch = undefined;
    this.viewport?.cancel();
    this.render();
  }
  private readonly onCloseNavigation = () => {
    this.findMatch = undefined;
    this.location = undefined;
    this.pendingNavigation = undefined;
    const position = this.viewport?.capture();
    if (position) this.onPositionChange(position, 'layout');
    this.render();
  };
  setVisible(visible: boolean): void { if (!visible) { this.itemMenu.hide(); this.modelPicker.hide(); } this.active = visible; this.render(); }
  captureViewState(): IDisposable {
    const position = this.requireViewport().capture();
    this.previewPosition = position;
    const restore = this.requireViewport().capturePresentation();
    return toDisposable(() => {
      // 原 Provider 随后才释放旧预览；恢复属于新导航，不能被旧释放动作取消。
      ++this.previewGeneration;
      this.previewPosition = undefined;
      if (position) {
        if (this.viewport) this.viewport.navigate(position, true);
        else this.pendingNavigation = { position, preview: true };
      }
      restore();
    });
  }
  revealTurn(turnId: string, preview = false): IDisposable {
    return this.revealTranscriptNode(nodeKey({ kind: 'turn', id: turnId }, 'header'), preview);
  }
  private revealTranscriptNode(key: TranscriptNodeKey, preview = false): IDisposable {
    const generation = ++this.previewGeneration;
    const position = transcriptNodePosition(key);
    const viewport = this.requireViewport();
    if (preview) { viewport.showConversation(true); viewport.navigate(position, true); }
    else this.revealLocation({ kind: 'viewport', position });
    return toDisposable(() => { if (generation === this.previewGeneration) this.viewport?.cancel(); });
  }
  private readonly onLocateSystemNotice = (key: TranscriptNodeKey) => { this.revealTranscriptNode(key); };
  private requireViewport(): ThreadViewportController {
    if (!this.viewport) throw new Error(t('thread.host.viewportNotReady'));
    return this.viewport;
  }
  private configurationControl?: 'providers' | 'agents';
  private readonly onDraftReady = (controller: ComposerDraftController | undefined) => {
    this.draft = controller;
    if (controller && this.configurationControl) this.focusConfigurationControl(this.configurationControl);
  };
  private readonly onViewportReady = (controller: ThreadViewportController | undefined) => {
    this.viewport = controller;
    if (!controller) return;
    if (this.pendingNavigation) {
      const { position, preview } = this.pendingNavigation; this.pendingNavigation = undefined;
      if (!preview) controller.showConversation();
      controller.navigate(position, preview);
    } else if (this.findMatch || this.location?.kind === 'message') controller.showConversation();
    else if (!this.location) {
      const position = controller.capture();
      if (position) this.onPositionChange(position, 'layout');
    }
  };
  private readonly onPositionChange = (position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => {
    // 定位完成和布局保持不覆盖精确 Item／日志引用；普通滚动只更新原历史当前项。
    if (reason !== 'scroll' && this.location && this.location.kind !== 'viewport') return;
    const wasNavigation = this.location && this.location.kind !== 'viewport';
    this.location = { kind: 'viewport', position };
    this.onSelectionChange(EditorPaneSelectionChangeReason.PROGRAMMATIC);
    if (wasNavigation) this.render();
  };
  focus(): void { this.surface.focus('textarea'); }
  focusConfigurationControl(kind: 'providers' | 'agents'): void {
    this.configurationControl = this.surface.focus(kind === 'providers' ? '.composer-model-pill' : '.composer-agent-button') ? undefined : kind;
  }
  dispose(): void { this.preferenceBindings.dispose(); this.modelPicker.dispose(); this.itemMenu.dispose(); this.itemActions.dispose(); this.viewport?.cancel(); this.viewport = undefined; this.draft = undefined; this.surface.dispose(); }
  private readonly onPickModel = (request: ModelPickerRequest) => this.modelPicker.show(this.input.owner, request);
  private readonly onUpdate = () => this.render();
  private readonly onError = (message: string) => this.notifications.error(t('thread.host.ownerError', this.input.owner.title, this.input.owner.sessionId, this.input.owner.threadId, message));
  private readonly reportComposerDiagnostic = (message: string) => this.log.error(
    `[workspace=${this.input.owner.workspaceId} session=${this.input.owner.sessionId} thread=${this.input.owner.threadId}] ${message}`);
  private readonly showItemMenu = (request: ChatItemMenuRequest): void => {
    if (!request.target) { this.itemMenu.show(request); return; }
    this.itemMenu.show({ ...request, actions: [...request.actions, ...this.itemActions.actions(request, this.input.owner, this.groupId, (result, owner) => {
      if (owner.sessionId !== this.input.owner.sessionId || owner.threadId !== this.input.owner.threadId) {
        const options: import('./threadPane.js').ThreadEditorOptions = { boxteamLogRecord: true,
          ...(result.request_log ? { boxteamRequestLog: result.request_log } : { boxteamTrace: result.trace }) };
        void this.editors.openEditor(new ThreadInput(owner), options, this.groupId).catch((cause: unknown) => this.onError(String(cause)));
      } else if (result.request_log) this.revealLocation({ kind: 'request', match: result.request_log, recordOnly: true });
      else if (result.trace) this.revealLocation({ kind: 'trace', match: result.trace, recordOnly: true });
    })] });
  };
  private readonly openItemContent = (target: NonNullable<ChatItemMenuRequest['target']>, contentName?: string): void => {
    const owner = { ...this.input.owner, sessionId: target.sessionId, threadId: target.threadId };
    void this.itemActions.openContent(owner, this.groupId, target, contentName).catch(cause => this.onError(String(cause)));
  };
  private readonly openModelRequest: NonNullable<React.ContextType<typeof OpenModelRequestContext>> = target =>
    this.itemActions.openModelRequest(this.input.owner, this.groupId, target);
  private readonly openForkSource = (uri: string, label?: string) => this.itemActions.openForkSource(uri, this.groupId, label);
  private render(): void {
    const navigation: SearchNavigation | undefined = this.findMatch ? { kind: 'message', match: this.findMatch }
      : this.location?.kind === 'viewport' ? undefined : this.location;
    this.surface.render(<ComposerUserPreferencesContext.Provider value={{
      defaultStopAction: this.storage.getBoolean(composerInterruptPreference, StorageScope.PROFILE, false) ? 'interrupt' : 'pause',
      defaultEnterAction: this.storage.getBoolean(composerSteerPreference, StorageScope.PROFILE, false) ? 'steer' : 'queue',
      setDefaultStopAction: this.setDefaultStopAction,
      setDefaultEnterAction: this.setDefaultEnterAction,
    }}>
      <OpenForkSourceContext.Provider value={this.openForkSource}><TranscriptVisibilityContext.Provider value={this.active}><ChatHoverContext.Provider value={this.itemMenu.bindHover}><OpenModelRequestContext.Provider value={this.openModelRequest}><ChatItemMenuContext.Provider value={this.showItemMenu}><OpenChatItemContentContext.Provider value={this.openItemContent}><ComposerDiagnosticsContext.Provider value={this.reportComposerDiagnostic}><WorkspaceCodePreviewContext.Provider value={this.renderCodePreview}><ChatView input={this.input} initialSession={this.initialSession} initialWorkspaces={this.initialWorkspaces} presentation={this.presentation} editors={this.editors} groupId={this.groupId} commands={this.commands} notifications={this.notifications} mcp={this.mcp} onPickModel={this.onPickModel} active={this.active} onUpdate={this.onUpdate} showFileTreeMenu={this.showFileTreeMenu} onError={this.onError} onChooseThread={this.onChooseThread} navigation={navigation} onViewportReady={this.onViewportReady} onDraftReady={this.onDraftReady} onPositionChange={this.onPositionChange} onCloseNavigation={this.onCloseNavigation} onLocateSystemNotice={this.onLocateSystemNotice} /></WorkspaceCodePreviewContext.Provider></ComposerDiagnosticsContext.Provider></OpenChatItemContentContext.Provider></ChatItemMenuContext.Provider></OpenModelRequestContext.Provider></ChatHoverContext.Provider></TranscriptVisibilityContext.Provider></OpenForkSourceContext.Provider>
    </ComposerUserPreferencesContext.Provider>);
  }
}
