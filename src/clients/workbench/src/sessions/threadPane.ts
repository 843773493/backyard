import { errorSummary } from '../../../web/src/utils/errorMessage.js';
import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
import { AbstractEditorWithViewState } from '../../upstream/src/vs/workbench/browser/parts/editor/editorWithViewState.js';
import { ITextResourceConfigurationService } from '../../upstream/src/vs/editor/common/services/textResourceConfiguration.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { t } from '../../../shared/core/i18n/index.js';
import { listThreadDirectory } from '../../../web/src/api/session/sessions.js';
import { SearchDropdown, type DropdownContent, type SearchDropdownChoice } from '../controls/searchDropdown.js';
import { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { DisposableStore } from '../../upstream/src/vs/base/common/lifecycle.js';
import { IQuickInputService, type IQuickPickItem } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { IEditorGroup, IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { ITelemetryService } from '../../upstream/src/vs/platform/telemetry/common/telemetry.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { IStorageService } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { ILifecycleService } from '../../upstream/src/vs/workbench/services/lifecycle/common/lifecycle.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IContextKeyService } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { Dimension } from '../../upstream/src/vs/base/browser/dom.js';
import { toAction } from '../../upstream/src/vs/base/common/actions.js';
import { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { EditorInput } from '../../upstream/src/vs/workbench/common/editor/editorInput.js';
import { IEditorOptions } from '../../upstream/src/vs/platform/editor/common/editor.js';
import { createEditorOpenError, IEditorOpenContext, IEditorPaneSelection, IEditorPaneSelectionChangeEvent, IEditorPaneWithSelection, EditorPaneSelectionChangeReason, EditorPaneSelectionCompareResult, EditorsOrder } from '../../upstream/src/vs/workbench/common/editor.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { equals } from '../../upstream/src/vs/base/common/objects.js';
import { threadOpenOptions, ThreadInput, UnavailableThreadInput } from './threadInput.js';
import { threadAttention } from './threadAttention.js';
import { addDisposableListener } from '../../upstream/src/vs/base/browser/dom.js';
import { ThreadEditorSurface } from './threadEditorSurface.js';
import type { DisclosureOverrides } from '../../../web/src/state/timeline/transcriptNodes.js';
import { ThreadFind } from './threadFind.js';
import { showFileTreeMenu } from '../resources/fileOpenMenu.js';
import './thread.css';
import type { LLMRequestLogMatchDTO, TraceMatchDTO } from '@backyard/protocol/json/workspace/v2/public';
import type { GatewayWorkspace, Session } from '../../../web/src/types/backend.js';

import type { TurnNavigationTarget } from "../../../web/src/api/session/sessionTurnHistory.js";
import type { TranscriptViewportPosition } from '../../../web/src/components/chat/useTranscriptNavigation.js';

export interface ThreadEditorOptions extends IEditorOptions {
  backyardSession?: Session;
  backyardConnectionId?: string;
  backyardMessage?: TurnNavigationTarget;
  backyardRequestLog?: LLMRequestLogMatchDTO;
  backyardTrace?: TraceMatchDTO;
  backyardLogRecord?: boolean;
  backyardViewport?: TranscriptViewportPosition;
}

export type ThreadLocation =
  | { kind: 'message'; match: TurnNavigationTarget }
  | { kind: 'request'; match: LLMRequestLogMatchDTO; recordOnly?: boolean }
  | { kind: 'trace'; match: TraceMatchDTO; recordOnly?: boolean }
  | { kind: 'viewport'; position: TranscriptViewportPosition };

type ThreadPaneViewState = ReturnType<ThreadInput['getViewState']> & {
  threadLocation?: ThreadLocation;
  disclosures?: DisclosureOverrides;
  processAnchors?: TranscriptViewportPosition['processAnchors'];
};

/** 只持有定位引用；历史栈和前进／后退仍由原 HistoryService 管理。 */
class ThreadEditorSelection implements IEditorPaneSelection {
  constructor(readonly location: ThreadLocation) { this.location = structuredClone(location); }
  compare(other: IEditorPaneSelection): EditorPaneSelectionCompareResult {
    if (!(other instanceof ThreadEditorSelection)) return EditorPaneSelectionCompareResult.DIFFERENT;
    // 普通滚动只替换当前记录；原 NAVIGATION／JUMP 事件仍会为 SIMILAR 新建记录。
    return equals(this.location, other.location) ? EditorPaneSelectionCompareResult.IDENTICAL : EditorPaneSelectionCompareResult.SIMILAR;
  }
  restore(options: IEditorOptions): ThreadEditorOptions {
    const { backyardMessage, backyardRequestLog, backyardTrace, backyardLogRecord, backyardViewport, ...rest } = options as ThreadEditorOptions;
    const location = structuredClone(this.location);
    switch (location.kind) {
      case 'message': return { ...rest, backyardMessage: location.match };
      case 'request': return { ...rest, backyardRequestLog: location.match, backyardLogRecord: location.recordOnly };
      case 'trace': return { ...rest, backyardTrace: location.match, backyardLogRecord: location.recordOnly };
      case 'viewport': return { ...rest, backyardViewport: location.position };
    }
  }
}

/** 原版只管理编辑器生命周期，完整会话产品由既有 React 组件呈现。 */
export class ThreadPane extends AbstractEditorWithViewState<ThreadPaneViewState> implements IEditorPaneWithSelection {
  static readonly ID = 'backyard.editor.threadPane';
  override get minimumWidth(): number { return 280; }
  override get minimumHeight(): number { return 220; }
  private root!: HTMLElement;
  private conversation?: ThreadEditorSurface;
  private find?: ThreadFind;
  private current?: ThreadInput;
  private readonly selectionChanged = this._register(new Emitter<IEditorPaneSelectionChangeEvent>());
  readonly onDidChangeSelection = this.selectionChanged.event;
  getSelection(): IEditorPaneSelection | undefined {
    const location = this.conversation?.getLocation();
    return location && new ThreadEditorSelection(location);
  }
  protected override computeEditorViewState(resource: URI): ThreadPaneViewState | undefined {
    return this.current?.resource.toString() === resource.toString()
      ? { ...this.current.getViewState(), threadLocation: this.conversation?.captureLocation(), disclosures: this.conversation?.captureDisclosures(),
          processAnchors: this.conversation?.captureProcessAnchors() } : undefined;
  }
  protected override tracksEditorViewState(input: EditorInput): boolean { return input instanceof ThreadInput && input.restorable; }
  protected override toEditorViewStateResource(input: EditorInput): URI | undefined { return input.resource; }
  protected override tracksDisposedEditorViewState(): boolean {
    // Thread 有稳定 URI 和原生 resolver，关闭后重开仍沿原组的有界 memento 恢复。
    return true;
  }
  private readonly onSelectionChange = (reason: EditorPaneSelectionChangeReason) => this.selectionChanged.fire({ reason });
  get threadTarget(): { input: ThreadInput; conversation: ThreadEditorSurface } | undefined {
    return this.current && this.conversation ? { input: this.current, conversation: this.conversation } : undefined;
  }

  private readonly threadDropdown: SearchDropdown;

  constructor(group: IEditorGroup,
    @ITelemetryService telemetry: ITelemetryService,
    @IThemeService themes: IThemeService,
    @IStorageService storage: IStorageService,
    @ITextResourceConfigurationService configuration: ITextResourceConfigurationService,
    @IEditorService editors: IEditorService,
    @IContextMenuService private readonly menus: IContextMenuService,
    @IContextKeyService private readonly contextKeys: IContextKeyService,
    @IEditorGroupsService groups: IEditorGroupsService,
    @IInstantiationService instantiation: IInstantiationService,
    @INotificationService private readonly notifications: INotificationService,
    @ICommandService private readonly commands: ICommandService,
    @IQuickInputService private readonly quickInput: IQuickInputService,
    @ILayoutService layout: ILayoutService,
    @ILifecycleService lifecycle: ILifecycleService,
  ) {
    super(ThreadPane.ID, group, 'threadViewState', telemetry, instantiation, storage, configuration, themes, editors, groups);
    this.threadDropdown = this._register(new SearchDropdown(layout));
    // 窗口确认关闭后，先保存阅读状态并释放 Thread 观察，避免把连接目录销毁误报为撤权。
    this._register(lifecycle.onWillShutdown(() => this.clearInput()));
  }

  protected override createEditor(parent: HTMLElement): void {
    this.root = document.createElement('section'); this.root.className = 'backyard-thread';
    parent.append(this.root);
    this._register(this.contextKeys.createScoped(this.root)).createKey('backyardThreadFocus', true);
    const acknowledge = (event: Event) => {
      if (event.isTrusted && this.current) threadAttention.acknowledge(this.current.owner);
    };
    this._register(addDisposableListener(this.root, 'pointerdown', acknowledge, true));
    this._register(addDisposableListener(this.root, 'keydown', acknowledge, true));
    this._register(addDisposableListener(this.root, 'wheel', acknowledge, { capture: true, passive: true }));
  }
  override async setInput(input: EditorInput, options: ThreadEditorOptions | undefined, context: IEditorOpenContext, token: CancellationToken): Promise<void> {
    this.threadDropdown.close();
    this.find?.dispose(); this.find = undefined;
    this.conversation?.dispose(); this.conversation = undefined; this.current = undefined;
    await super.setInput(input, options, context, token);
    if (token.isCancellationRequested || this.input !== input) return;
    if (input instanceof UnavailableThreadInput) throw createEditorOpenError(input.reason, [toAction({
      id: 'backyard.thread.removeUnavailableRecord', label: t('thread.restore.removeRecord'), run: () => this.group.closeEditor(input),
    })], { forceMessage: true });
    if (!(input instanceof ThreadInput)) throw new Error(t('thread.restore.invalidInput'));
    if (options?.backyardConnectionId) input.selectConnection(options.backyardConnectionId);
    const presentation = options?.forceReload || context.newInGroup ? undefined : input.getPresentation();
    let workspaces: GatewayWorkspace[];
    try { workspaces = presentation?.workspaces ?? (await input.resolveOwner()).workspaces; }
    catch (error) { throw createEditorOpenError(error instanceof Error ? error : String(error), [], { forceMessage: true }); }
    if (token.isCancellationRequested || this.input !== input) return;
    input.observeModelPlans();
    this.current = input;
    // 来源／资源入口只传部分展示选项，不能因此丢掉同组保存的阅读位置。
    const viewState = { ...this.loadEditorViewState(input, context), ...options?.viewState };
    input.restoreViewState({ ...input.getViewState(), ...viewState });
    this.root.dataset.threadId = input.owner.threadId; this.root.dataset.sessionId = input.owner.sessionId;
    this.root.dataset.workspaceId = input.owner.workspaceId;
    this.conversation = new ThreadEditorSurface(this.root, input, this.editorService, this.isVisible(), request => showFileTreeMenu(request, input.owner,
      this.menus, this.editorService, this.editorGroupService, this.instantiationService, this.group, { pane: this, target: this.threadTarget }), this.notifications, this.commands, workspaces, this.instantiationService, this.group.id,
      (anchor, browse) => this.chooseThread(input, anchor, browse), this.onSelectionChange, options?.backyardSession, presentation, viewState.disclosures, viewState.processAnchors);
    this.applyLocation({ ...options, viewState });
  }
  openThreadQuickPick(): void {
    if (this.current) this.chooseThread(this.current);
  }
  openFind(): void {
    if (!this.current || !this.conversation || !this.isVisible()) return;
    this.find ??= this.instantiationService.createInstance(ThreadFind, this.root, this.current, this.conversation);
    this.find.show();
  }

  private chooseThread(input: ThreadInput, anchor?: HTMLElement, browse?: () => void): void {
    const { owner } = input;
    const recent = [...new Set(this.group.getEditors(EditorsOrder.MOST_RECENTLY_ACTIVE)
      .filter((editor): editor is ThreadInput => editor instanceof ThreadInput
        && editor.owner.gatewayId === owner.gatewayId && editor.owner.workspaceId === owner.workspaceId
        && editor.owner.sessionId === owner.sessionId)
      .map(editor => editor.owner.threadId))].slice(0, 6);
    type Choice = SearchDropdownChoice & { action: 'open' | 'browse' | 'more' | 'retry'; title?: string };
    const action = (kind: Choice['action'], label: string): Choice => ({ id: ':' + kind, action: kind, label });
    const browseChoice = browse ? [action('browse', t('thread.archive.browseThreads'))] : [];
    const picker = anchor ? undefined : this.quickInput.createQuickPick<IQuickPickItem & { choice: Choice }>();
    const close = () => { if (picker) picker.hide(); else this.threadDropdown.close(anchor); };
    const bindings = new DisposableStore();
    bindings.add({ dispose: onGatewayTokenInvalidated(0, close) });
    bindings.add(this.editorService.onDidActiveEditorChange(close));
    let query = '', cursor: string | undefined;
    let items: Choice[] = [];
    let read: AbortController | undefined;
    let update: ((content: DropdownContent<Choice>, preserveScroll?: boolean) => void) | undefined;
    const finish = () => { read?.abort(); bindings.dispose(); picker?.dispose(); };
    const choose = (choice: Choice) => {
      if (choice.action === 'more' || choice.action === 'retry') {
        void refresh(query, choice.action === 'more' ? cursor : undefined);
        return;
      }
      close();
      if (this.current !== input) return;
      if (choice.action === 'browse') browse?.();
      else void this.editorService.openEditor(new ThreadInput({ ...owner, threadId: choice.id, title: choice.title! }),
        threadOpenOptions(owner.gatewayConnectionId, { pinned: true }), this.group).catch(error => this.notifications.error(errorSummary(error)));
    };
    const publish = (rows: Choice[], message?: string, preserveScroll = false) => {
      if (picker) {
        picker.items = rows.map(choice => ({ choice, label: choice.label, description: choice.description, alwaysShow: true }));
        picker.validationMessage = message;
      } else update?.({ items: rows, selected: owner.threadId, message }, preserveScroll);
    };
    const refresh = async (value: string, next?: string) => {
      read?.abort();
      const request = read = new AbortController();
      query = value;
      if (!next) {
        items = [];
        cursor = undefined;
        publish([], t('thread.archive.loading'));
      }
      if (picker) picker.busy = true;
      try {
        const page = await listThreadDirectory(0, workspaceRequestKey(owner), owner.sessionId, {
          query: value, cursor: next, recent: value || next ? [] : recent, signal: request.signal,
        });
        if (request.signal.aborted) return;
        const picked = new Set(items.map(item => item.id));
        for (const thread of [...page.recent, ...page.items]) {
          if (picked.has(thread.thread_id)) continue;
          picked.add(thread.thread_id);
          items.push({ id: thread.thread_id, action: 'open', title: thread.title,
            label: thread.kind === 'main' ? t('child.main') : thread.title,
            description: thread.kind === 'main' ? thread.title : thread.thread_id });
        }
        cursor = page.cursor;
        publish([...items, ...(cursor ? [action('more', t('thread.archive.more'))] : []), ...browseChoice],
          items.length ? undefined : t('thread.archive.noMatches'), Boolean(next));
      } catch (error) {
        if (request.signal.aborted) return;
        publish([action('retry', t('thread.archive.retry')), ...browseChoice], errorSummary(error));
      } finally {
        if (picker && !request.signal.aborted) picker.busy = false;
      }
    };
    if (picker) {
      picker.title = t('thread.host.selectThread');
      picker.placeholder = t('thread.host.selectThreadHint');
      picker.sortByLabel = false;
      bindings.add(picker.onDidHide(finish));
      bindings.add(picker.onDidChangeValue(value => void refresh(value)));
      bindings.add(picker.onDidAccept(() => {
        const selected = picker.selectedItems[0];
        if (selected) choose(selected.choice);
      }));
      picker.show();
    } else if (anchor) {
      update = this.threadDropdown.toggle<Choice>(anchor, {
        label: t('thread.host.selectThread'), searchLabel: t('thread.host.selectThreadHint'),
        items: [], selected: owner.threadId, width: 340,
        onSearch: value => void refresh(value),
        keepOpen: choice => choice.action === 'more' || choice.action === 'retry',
        onSelect: choose, onHide: finish,
      });
      if (!update) { finish(); return; }
    }
    void refresh('');
  }
  override setOptions(options: ThreadEditorOptions | undefined): void {
    super.setOptions(options);
    if (!this.current) return;
    if (options?.viewState) {
      this.current.restoreViewState({ ...this.current.getViewState(), ...options.viewState });
      this.conversation?.update();
    }
    this.applyLocation(options);
  }
  private applyLocation(options?: ThreadEditorOptions): void {
    const saved = (options?.viewState as Partial<ThreadPaneViewState> | undefined)?.threadLocation;
    const explicit: ThreadLocation | undefined = options?.backyardMessage ? { kind: 'message', match: options.backyardMessage }
      : options?.backyardRequestLog ? { kind: 'request', match: options.backyardRequestLog, recordOnly: options.backyardLogRecord }
        : options?.backyardTrace ? { kind: 'trace', match: options.backyardTrace, recordOnly: options.backyardLogRecord }
          : options?.backyardViewport ? { kind: 'viewport', position: options.backyardViewport } : undefined;
    const location = explicit ?? saved;
    if (location) this.conversation?.revealLocation(location,
      explicit ? EditorPaneSelectionChangeReason.NAVIGATION : EditorPaneSelectionChangeReason.PROGRAMMATIC);
  }

  protected override setEditorVisible(visible: boolean): void {
    if (!visible) this.find?.close();
    super.setEditorVisible(visible); this.conversation?.setVisible(visible);
  }
  override clearInput(): void {
    // 原基类必须在释放 React 与阅读控制器之前取得当前快照。
    super.clearInput();
    this.find?.dispose(); this.find = undefined;
    this.conversation?.dispose(); this.conversation = undefined; this.current = undefined;
    if (this.root) {
      delete this.root.dataset.workspaceId;
      delete this.root.dataset.sessionId;
      delete this.root.dataset.threadId;
    }
  }
  override layout(dimension: Dimension): void { this.root.style.width = `${dimension.width}px`; this.root.style.height = `${dimension.height}px`; }
  override focus(): void { this.conversation?.focus(); }
  override dispose(): void { this.clearInput(); super.dispose(); }
}
