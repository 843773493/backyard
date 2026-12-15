import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
import { AbstractEditorWithViewState } from '../../upstream/src/vs/workbench/browser/parts/editor/editorWithViewState.js';
import { ITextResourceConfigurationService } from '../../upstream/src/vs/editor/common/services/textResourceConfiguration.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { t } from '../../../shared/core/i18n/index.js';
import { listThreadDirectory } from '../../../web/src/api/session/sessions.js';
import { IActionWidgetService } from '../../upstream/src/vs/platform/actionWidget/browser/actionWidget.js';
import { ActionListItemKind, type IActionListItem } from '../../upstream/src/vs/platform/actionWidget/browser/actionList.js';
import { DisposableStore } from '../../upstream/src/vs/base/common/lifecycle.js';
import { IQuickInputService, type IQuickPickItem } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { CancellationTokenSource } from '../../upstream/src/vs/base/common/cancellation.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { IEditorGroup, IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { ITelemetryService } from '../../upstream/src/vs/platform/telemetry/common/telemetry.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { IStorageService } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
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
import { ChatSurface } from './chatView.js';
import { ThreadFind } from './threadFind.js';
import { showFileTreeMenu } from '../resources/fileOpenMenu.js';
import './thread.css';
import type { LLMRequestLogMatchDTO, TraceMatchDTO } from '../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import type { GatewayWorkspace, Session } from '../../../web/src/types/backend.js';

import type { TurnNavigationTarget } from "../../../web/src/api/session/sessionTurnHistory.js";
import type { TranscriptViewportPosition } from '../../../web/src/components/chat/useTranscriptNavigation.js';

export interface ThreadEditorOptions extends IEditorOptions {
  boxteamSession?: Session;
  boxteamConnectionId?: string;
  boxteamMessage?: TurnNavigationTarget;
  boxteamRequestLog?: LLMRequestLogMatchDTO;
  boxteamTrace?: TraceMatchDTO;
  boxteamLogRecord?: boolean;
  boxteamViewport?: TranscriptViewportPosition;
}

export type ThreadLocation =
  | { kind: 'message'; match: TurnNavigationTarget }
  | { kind: 'request'; match: LLMRequestLogMatchDTO; recordOnly?: boolean }
  | { kind: 'trace'; match: TraceMatchDTO; recordOnly?: boolean }
  | { kind: 'viewport'; position: TranscriptViewportPosition };

type ThreadPaneViewState = ReturnType<ThreadInput['getViewState']> & { threadLocation?: ThreadLocation };

/** 只持有定位引用；历史栈和前进／后退仍由原 HistoryService 管理。 */
class ThreadEditorSelection implements IEditorPaneSelection {
  constructor(readonly location: ThreadLocation) { this.location = structuredClone(location); }
  compare(other: IEditorPaneSelection): EditorPaneSelectionCompareResult {
    if (!(other instanceof ThreadEditorSelection)) return EditorPaneSelectionCompareResult.DIFFERENT;
    // 普通滚动只替换当前记录；原 NAVIGATION／JUMP 事件仍会为 SIMILAR 新建记录。
    return equals(this.location, other.location) ? EditorPaneSelectionCompareResult.IDENTICAL : EditorPaneSelectionCompareResult.SIMILAR;
  }
  restore(options: IEditorOptions): ThreadEditorOptions {
    const { boxteamMessage, boxteamRequestLog, boxteamTrace, boxteamLogRecord, boxteamViewport, ...rest } = options as ThreadEditorOptions;
    const location = structuredClone(this.location);
    switch (location.kind) {
      case 'message': return { ...rest, boxteamMessage: location.match };
      case 'request': return { ...rest, boxteamRequestLog: location.match, boxteamLogRecord: location.recordOnly };
      case 'trace': return { ...rest, boxteamTrace: location.match, boxteamLogRecord: location.recordOnly };
      case 'viewport': return { ...rest, boxteamViewport: location.position };
    }
  }
}

/** 原版只管理编辑器生命周期，完整会话产品由既有 React 组件呈现。 */
export class ThreadPane extends AbstractEditorWithViewState<ThreadPaneViewState> implements IEditorPaneWithSelection {
  static readonly ID = 'boxteam.editor.threadPane';
  override get minimumWidth(): number { return 280; }
  override get minimumHeight(): number { return 220; }
  private root!: HTMLElement;
  private conversation?: ChatSurface;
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
      ? { ...this.current.getViewState(), threadLocation: this.conversation?.captureLocation() } : undefined;
  }
  protected override tracksEditorViewState(input: EditorInput): boolean { return input instanceof ThreadInput && input.restorable; }
  protected override toEditorViewStateResource(input: EditorInput): URI | undefined { return input.resource; }
  protected override tracksDisposedEditorViewState(): boolean {
    // Thread 有稳定 URI 和原生 resolver，关闭后重开仍沿原组的有界 memento 恢复。
    return true;
  }
  private readonly onSelectionChange = (reason: EditorPaneSelectionChangeReason) => this.selectionChanged.fire({ reason });
  get threadTarget(): { input: ThreadInput; conversation: ChatSurface } | undefined {
    return this.current && this.conversation ? { input: this.current, conversation: this.conversation } : undefined;
  }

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
    @IActionWidgetService private readonly actionWidget: IActionWidgetService,
  ) { super(ThreadPane.ID, group, 'threadViewState', telemetry, instantiation, storage, configuration, themes, editors, groups); }

  protected override createEditor(parent: HTMLElement): void {
    this.root = document.createElement('section'); this.root.className = 'boxteam-thread';
    parent.append(this.root);
    this._register(this.contextKeys.createScoped(this.root)).createKey('boxteamThreadFocus', true);
    const acknowledge = (event: Event) => {
      if (event.isTrusted && this.current) threadAttention.acknowledge(this.current.resource.toString());
    };
    this._register(addDisposableListener(this.root, 'pointerdown', acknowledge, true));
    this._register(addDisposableListener(this.root, 'keydown', acknowledge, true));
    this._register(addDisposableListener(this.root, 'wheel', acknowledge, { capture: true, passive: true }));
  }
  override async setInput(input: EditorInput, options: ThreadEditorOptions | undefined, context: IEditorOpenContext, token: CancellationToken): Promise<void> {
    this.find?.dispose(); this.find = undefined;
    this.conversation?.dispose(); this.conversation = undefined; this.current = undefined;
    await super.setInput(input, options, context, token);
    if (token.isCancellationRequested || this.input !== input) return;
    if (input instanceof UnavailableThreadInput) throw createEditorOpenError(input.reason, [toAction({
      id: 'boxteam.thread.removeUnavailableRecord', label: t('thread.restore.removeRecord'), run: () => this.group.closeEditor(input),
    })], { forceMessage: true });
    if (!(input instanceof ThreadInput)) throw new Error(t('thread.restore.invalidInput'));
    if (options?.boxteamConnectionId) input.selectConnection(options.boxteamConnectionId);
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
    this.conversation = new ChatSurface(this.root, input, this.editorService, this.isVisible(), request => showFileTreeMenu(request, input.owner,
      this.menus, this.editorService, this.editorGroupService, this.instantiationService, this.group), this.notifications, this.commands, workspaces, this.instantiationService, this.group.id,
      (anchor, browse) => this.chooseThread(input, anchor, browse), this.onSelectionChange, options?.boxteamSession, presentation);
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
    type Choice = { id: string; action: 'open' | 'browse' | 'more' | 'retry'; title?: string };
    type Row = IActionListItem<Choice>;
    const lifetime = new CancellationTokenSource();
    let query = '';
    let cursor: string | undefined;
    let items: Row[] = [];
    let read: AbortController | undefined;
    const action = (kind: Choice['action'], label: string, description?: string): Row => ({
      kind: ActionListItemKind.Action, label, description, filterText: query, item: { id: ':' + kind, action: kind },
    });
    const status = (label: string): Row => ({ kind: ActionListItemKind.Action, label, disabled: true, hideIcon: true, filterText: query });
    const load = async (value: string, token: CancellationToken, next?: string): Promise<Row[]> => {
      read?.abort();
      const request = new AbortController();
      read = request;
      query = value;
      if (!next) { items = []; cursor = undefined; }
      const release = token.onCancellationRequested(() => request.abort());
      try {
        const page = await listThreadDirectory(0, workspaceRequestKey(owner), owner.sessionId, {
          query: value, cursor: next, recent: value || next ? [] : recent, signal: request.signal,
        });
        if (request.signal.aborted) return [];
        const picked = new Set(items.map(item => item.item?.id));
        for (const thread of [...page.recent, ...page.items]) {
          if (picked.has(thread.thread_id)) continue;
          picked.add(thread.thread_id);
          items.push({ kind: ActionListItemKind.Action, label: thread.kind === 'main' ? t('child.main') : thread.title,
            description: thread.kind === 'main' ? thread.title : thread.thread_id, filterText: value,
            tooltip: thread.thread_id, item: { id: thread.thread_id, action: 'open', title: thread.title },
            group: { title: '', icon: thread.thread_id === owner.threadId ? Codicon.check : Codicon.blank } });
        }
        cursor = page.cursor;
        return [...(items.length ? items : [status(t('thread.archive.noMatches'))]),
          ...(cursor ? [action('more', t('thread.archive.more'))] : []),
          ...(browse ? [action('browse', t('thread.archive.browseThreads'))] : [])];
      } catch (error) {
        if (request.signal.aborted) return [];
        return [status(error instanceof Error ? error.message : String(error)),
          action('retry', t('thread.archive.retry')), ...(browse ? [action('browse', t('thread.archive.browseThreads'))] : [])];
      } finally { release.dispose(); }
    };
    const picker = anchor ? undefined : this.quickInput.createQuickPick<IQuickPickItem & { choice: Choice }>();
    const close = () => picker ? picker.hide() : this.actionWidget.hide();
    const bindings = new DisposableStore();
    const releaseCredential = onGatewayTokenInvalidated(0, close);
    bindings.add(this.editorService.onDidActiveEditorChange(close));
    const finish = () => {
      lifetime.dispose(true); read?.abort(); bindings.dispose(); releaseCredential();
      picker?.dispose();
      if (anchor?.isConnected) anchor.focus();
    };
    const choose = (choice: Choice) => {
      if (choice.action === 'more' || choice.action === 'retry') {
        refresh(query, choice.action === 'more' ? cursor : undefined);
        return;
      }
      const selected = choice.action === 'open' ? items.find(row => row.item?.id === choice.id)?.item : choice;
      if (!selected) return;
      close();
      if (this.current !== input) return;
      if (selected.action === 'browse') browse?.();
      else void this.editorService.openEditor(new ThreadInput({ ...owner, threadId: selected.id, title: selected.title! }),
        threadOpenOptions(owner.gatewayConnectionId, { pinned: true }), this.group).catch(error => this.notifications.error(error));
    };
    const refresh = (value: string, next?: string) => {
      const pending = load(value, lifetime.token, next);
      if (picker) picker.busy = true;
      const activeRead = read;
      void pending.then(rows => {
        if (!lifetime.token.isCancellationRequested && read === activeRead && rows.length > 0) {
          if (picker) {
            picker.busy = false;
            picker.validationMessage = rows.find(row => row.disabled)?.label;
            picker.items = rows.flatMap(row => row.item ? [{
              choice: row.item, label: row.label ?? '', description: typeof row.description === 'string' ? row.description : undefined,
              alwaysShow: true,
            }] : []);
          } else this.actionWidget.updateItems(rows, undefined, { preserveScrollPosition: Boolean(next) });
        }
      });
    };
    if (picker) {
      picker.title = t('thread.host.selectThread');
      picker.placeholder = t('thread.host.selectThreadHint');
      picker.sortByLabel = false;
      bindings.add(picker.onDidHide(finish));
      bindings.add(picker.onDidChangeValue(value => refresh(value)));
      bindings.add(picker.onDidAccept(() => {
        const selected = picker.selectedItems[0];
        if (selected) choose(selected.choice);
      }));
      picker.show();
    } else if (anchor) {
      const width = Math.min(340, anchor.ownerDocument.documentElement.clientWidth - 24);
      this.actionWidget.show('boxteam-thread-picker', false, [status(t('thread.archive.loading'))], {
        onFilter: (value, token) => load(value, token),
        onSelect: choose,
        onHide: finish,
      }, anchor, undefined, undefined, { getWidgetAriaLabel: () => t('thread.host.selectThread') }, {
        widgetClassName: 'boxteam-picker-menu',
        showFilter: true, filterAsCombobox: true, filterPlaceholder: t('thread.host.selectThreadHint'),
        focusFilterOnOpen: true, minWidth: width, maxWidth: width, maxVisibleItems: 10, multipleSelectionSupport: false,
      });
    }
    refresh('');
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
    const explicit: ThreadLocation | undefined = options?.boxteamMessage ? { kind: 'message', match: options.boxteamMessage }
      : options?.boxteamRequestLog ? { kind: 'request', match: options.boxteamRequestLog, recordOnly: options.boxteamLogRecord }
        : options?.boxteamTrace ? { kind: 'trace', match: options.boxteamTrace, recordOnly: options.boxteamLogRecord }
          : options?.boxteamViewport ? { kind: 'viewport', position: options.boxteamViewport } : undefined;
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
