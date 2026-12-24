import type { TurnMessageMatchDTO } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import { OpenForkSourceContext } from "../../../web/src/components/chat/ForkOriginActions.js";
import { TranscriptVisibilityContext } from "../../../web/src/components/chat/TranscriptViewContext.js";
import { t } from '../../../shared/core/i18n/index.js';
import type { TranscriptViewportPosition, TranscriptViewportChangeReason } from '../../../web/src/components/chat/useTranscriptNavigation.js';
import { transcriptNodePosition } from '../../../web/src/components/chat/useTranscriptNavigation.js';
import { nodeKey, type TranscriptNodeKey, type DisclosureOverrides } from '../../../web/src/state/timeline/transcriptNodes.js';
import { EditorPaneSelectionChangeReason } from '../../upstream/src/vs/workbench/common/editor.js';
import type { ThreadLocation } from './threadPane.js';
import { DisposableStore, toDisposable, type IDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { ComposerUserPreferencesContext } from '../../../web/src/components/composer/Composer.js';
import type { ModelPickerRequest } from '../../../web/src/state/modelPlanState.js';
import { ComposerModelPicker } from './modelPicker.js';
import { bindComposerTextMenu } from './composerTextMenu.js';
import { ComposerDiagnosticsContext } from '../../../web/src/components/composer/ComposerDiagnosticsContext.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { IStorageService, StorageScope, StorageTarget } from '../../upstream/src/vs/platform/storage/common/storage.js';
import type { ComposerEditorController } from '../../../web/src/hooks/composer/useComposerInputHistory.js';
import type { GatewayWorkspace, Session } from '../../../web/src/types/backend.js';
import { ThreadInput } from './threadInput.js';
import type { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import type { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { ReactSurface } from '../react/surface.js';
import { WorkspaceCodePreviewContext, type WorkspaceCodePreviewRenderer } from '../../../web/src/components/workspace/preview/WorkspaceCodePreview.js';
import { createCodePreviewRenderer } from './codePreview.js';
import { ChatItemActions } from './itemActions.js';
import { ChatHoverContext, ChatItemMenuContext, OpenChatItemContentContext, OpenModelRequestContext, type ChatItemMenuRequest } from '../../../web/src/components/chat/itemContextMenu.js';
import { ChatItemMenu } from './chatItemMenu.js';
import type { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { productStyles } from '../react/productStyles.js';
import viewStyle from './chatView.css?text';
import type { ShowFileTreeMenu } from '../../../web/src/components/workspace/fileTree/WorkspaceFileTreeContextMenu.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IMcpService } from '../../upstream/src/vs/workbench/contrib/mcp/common/mcpTypes.js';
import { WorkspaceMcpService } from '../mcp/service.js';

import { ThreadEditorView, type SearchNavigation, type ThreadViewportController } from './threadEditorView.js';

const composerInterruptPreference = 'backyard.composer.interruptByDefault';
const composerSteerPreference = 'backyard.composer.steerOnEnter';

export class ThreadEditorSurface {
  private readonly log: ILogService;
  private readonly mcp: WorkspaceMcpService;
  private readonly storage: IStorageService;
  private readonly bindings = new DisposableStore();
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
  private draft?: ComposerEditorController;
  private previewGeneration = 0;
  private disclosures?: DisclosureOverrides;
  captureDisclosures(): DisclosureOverrides | undefined { return this.disclosures; }
  private processAnchors?: TranscriptViewportPosition['processAnchors'];
  captureProcessAnchors(): TranscriptViewportPosition['processAnchors'] { return this.processAnchors; }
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
    private readonly presentation?: ReturnType<ThreadInput['getPresentation']>,
    private readonly initialDisclosures?: DisclosureOverrides,
    private readonly initialProcessAnchors?: TranscriptViewportPosition['processAnchors']) {
    this.disclosures = initialDisclosures;
    this.processAnchors = initialProcessAnchors;
    const mcp = instantiation.invokeFunction(accessor => accessor.get(IMcpService));
    if (!(mcp instanceof WorkspaceMcpService)) throw new Error(t('workbench.mcp.sharedOwnerRequired'));
    this.mcp = mcp;
    this.log = instantiation.invokeFunction(accessor => accessor.get(ILogService));
    this.storage = instantiation.invokeFunction(accessor => accessor.get(IStorageService));
    this.bindings.add(this.storage.onDidChangeValue(StorageScope.PROFILE, undefined, this.bindings)(({ key }) => {
      if (key === composerInterruptPreference || key === composerSteerPreference) this.render();
    }));
    this.renderCodePreview = createCodePreviewRenderer(instantiation);
    this.modelPicker = instantiation.createInstance(ComposerModelPicker);
    this.itemMenu = instantiation.createInstance(ChatItemMenu);
    this.itemActions = instantiation.createInstance(ChatItemActions);
    const layout = instantiation.invokeFunction(accessor => accessor.get(ILayoutService));
    this.surface = new ReactSurface(container, [...productStyles, viewStyle], message => this.log.error(message), layout);
    const document = container.ownerDocument;
    const visibilityChanged = () => this.render();
    document.addEventListener('visibilitychange', visibilityChanged);
    this.bindings.add(toDisposable(() => document.removeEventListener('visibilitychange', visibilityChanged)));
    this.bindings.add(bindComposerTextMenu(instantiation, this.surface.content, () => this.draft?.recallRecent));
    this.active = visible; this.render();
  }
  captureDraft(): ComposerEditorController {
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
  private readonly readViewportPosition = () => this.pendingNavigation?.position ?? this.previewPosition
    ?? (this.location?.kind === 'viewport' ? this.location.position : undefined);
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
  setVisible(visible: boolean): void {
    if (!visible && this.active) {
      this.location = this.captureLocation();
      this.itemMenu.hide();
      this.modelPicker.hide();
    }
    this.active = visible;
    this.render();
  }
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
  private readonly onDraftReady = (controller: ComposerEditorController | undefined) => {
    this.draft = controller;
    if (controller && this.configurationControl) this.focusConfigurationControl(this.configurationControl);
  };
  private readonly onViewportReady = (controller: ThreadViewportController | undefined, resumed?: boolean) => {
    this.viewport = controller;
    if (!controller) return;
    if (this.pendingNavigation) {
      const { position, preview } = this.pendingNavigation; this.pendingNavigation = undefined;
      if (!preview) controller.showConversation();
      controller.navigate(position, preview);
    } else if (this.findMatch || this.location?.kind === 'message') controller.showConversation();
    else if (resumed && this.location?.kind === 'viewport') controller.navigate(this.location.position, true);
    else if (!this.location) {
      const position = controller.capture();
      if (position) this.onPositionChange(position, 'layout');
    }
  };
  private readonly onPositionChange = (position: TranscriptViewportPosition, reason: TranscriptViewportChangeReason) => {
    if (position.disclosures) this.disclosures = position.disclosures;
    if (position.processAnchors) this.processAnchors = position.processAnchors;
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
  dispose(): void { this.bindings.dispose(); this.modelPicker.dispose(); this.itemMenu.dispose(); this.itemActions.dispose(); this.viewport?.cancel(); this.viewport = undefined; this.draft = undefined; this.surface.dispose(); }
  private readonly onPickModel = (request: ModelPickerRequest) => this.modelPicker.show(this.input.owner, request);
  private readonly onUpdate = () => this.render();
  private readonly onError = (message: string) => this.notifications.error(t('thread.host.ownerError', this.input.owner.title, this.input.owner.sessionId, this.input.owner.threadId, message));
  private readonly reportComposerDiagnostic = (message: string) => this.log.error(
    `[workspace=${this.input.owner.workspaceId} session=${this.input.owner.sessionId} thread=${this.input.owner.threadId}] ${message}`);
  private readonly closeItemMenu = () => { this.itemMenu.hide(); };
  private readonly showItemMenu = (request: ChatItemMenuRequest): void => {
    if (!request.target) { this.itemMenu.show(request); return; }
    this.itemMenu.show({ ...request, actions: [...request.actions, ...this.itemActions.actions(request, this.input.owner, this.groupId, (result, owner) => {
      if (owner.sessionId !== this.input.owner.sessionId || owner.threadId !== this.input.owner.threadId) {
        const options: import('./threadPane.js').ThreadEditorOptions = { backyardLogRecord: true,
          ...(result.request_log ? { backyardRequestLog: result.request_log } : { backyardTrace: result.trace }) };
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
    const visible = this.active && this.surface.content.ownerDocument.visibilityState === 'visible';
    const navigation: SearchNavigation | undefined = this.findMatch ? { kind: 'message', match: this.findMatch }
      : this.location?.kind === 'viewport' ? undefined : this.location;
    this.surface.render(<ComposerUserPreferencesContext.Provider value={{
      defaultStopAction: this.storage.getBoolean(composerInterruptPreference, StorageScope.PROFILE, false) ? 'interrupt' : 'pause',
      defaultEnterAction: this.storage.getBoolean(composerSteerPreference, StorageScope.PROFILE, false) ? 'steer' : 'queue',
      setDefaultStopAction: this.setDefaultStopAction,
      setDefaultEnterAction: this.setDefaultEnterAction,
    }}>
      <OpenForkSourceContext.Provider value={this.openForkSource}><TranscriptVisibilityContext.Provider value={visible}><ChatHoverContext.Provider value={this.itemMenu.bindHover}><OpenModelRequestContext.Provider value={this.openModelRequest}><ChatItemMenuContext.Provider value={this.showItemMenu}><OpenChatItemContentContext.Provider value={this.openItemContent}><ComposerDiagnosticsContext.Provider value={this.reportComposerDiagnostic}><WorkspaceCodePreviewContext.Provider value={this.renderCodePreview}><ThreadEditorView input={this.input} initialDisclosures={this.initialDisclosures} initialProcessAnchors={this.initialProcessAnchors} initialSession={this.initialSession} initialWorkspaces={this.initialWorkspaces} presentation={this.presentation} editors={this.editors} groupId={this.groupId} commands={this.commands} notifications={this.notifications} mcp={this.mcp} onPickModel={this.onPickModel} active={visible} editorVisible={this.active} onUpdate={this.onUpdate} showFileTreeMenu={this.showFileTreeMenu} onError={this.onError} onChooseThread={this.onChooseThread} navigation={navigation} readViewportPosition={this.readViewportPosition} onViewportReady={this.onViewportReady} onDraftReady={this.onDraftReady} onPositionChange={this.onPositionChange} onCloseNavigation={this.onCloseNavigation} onLocateSystemNotice={this.onLocateSystemNotice} onCloseItemMenu={this.closeItemMenu} /></WorkspaceCodePreviewContext.Provider></ComposerDiagnosticsContext.Provider></OpenChatItemContentContext.Provider></ChatItemMenuContext.Provider></OpenModelRequestContext.Provider></ChatHoverContext.Provider></TranscriptVisibilityContext.Provider></OpenForkSourceContext.Provider>
    </ComposerUserPreferencesContext.Provider>);
  }
}
