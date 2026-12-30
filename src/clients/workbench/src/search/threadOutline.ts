import { errorSummary } from '../../../web/src/utils/errorMessage.js';
import { formatNumber, t } from '../../../shared/core/i18n/index.js';
import { HoverPosition } from '../../upstream/src/vs/base/browser/ui/hover/hoverWidget.js';
import { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { escapeIcons } from '../../upstream/src/vs/base/common/iconLabels.js';
import { Disposable, toDisposable, type IDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import type { ITreeRenderer } from '../../upstream/src/vs/base/browser/ui/tree/tree.js';
import type { FuzzyScore } from '../../upstream/src/vs/base/common/filters.js';
import type { IEditorPane } from '../../upstream/src/vs/workbench/common/editor.js';
import { IOutlineService, type IOutline, type IOutlineCreator, type IOutlineListConfig, type OutlineChangeEvent, OutlineTarget } from '../../upstream/src/vs/workbench/services/outline/browser/outline.js';
import { workspaceRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import { loadSessionHistory } from '../../../web/src/api/session/sessionTurnHistory.js';
import { ThreadPane } from '../sessions/threadPane.js';

import type { TurnSummary } from '../../../web/src/types/backend.js';
import { formatLocalTimestamp } from '../../../web/src/utils/format.js';
import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr, IContextKeyService, RawContextKey } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IStorageService, StorageScope, StorageTarget } from '../../upstream/src/vs/platform/storage/common/storage.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { ThreadInput } from '../sessions/threadInput.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';

const onlyMine = new RawContextKey<boolean>('backyard.outline.onlyMine', false);
registerAction2(class extends Action2 {
  constructor() {
    super({ id: 'backyard.outline.toggleOnlyMine', icon: Codicon.filter, toggled: onlyMine,
      title: { value: t('quickAccess.outline.filter'), original: actionTitles['quickAccess.outline.filter'] },
      menu: { id: MenuId.ViewTitle, group: 'navigation', when: ContextKeyExpr.and(
        ContextKeyExpr.equals('view', 'outline'), ContextKeyExpr.equals('activeEditor', ThreadInput.ID)) } });
  }
  run(accessor: ServicesAccessor) {
    const storage = accessor.get(IStorageService);
    storage.store(onlyMine.key, !storage.getBoolean(onlyMine.key, StorageScope.PROFILE, false),
      StorageScope.PROFILE, StorageTarget.MACHINE);
  }
});

const icons = { user: 'comment', channel: 'broadcast', goal: 'target', persistent_task: 'calendar', delegation: 'organization',
  communication: 'comment-discussion', result: 'reply', terminal: 'terminal', follow_up: 'history',
  seed: 'play', unknown: 'circle-outline', hidden: 'eye-closed' };
function outlineEntry(turn: TurnSummary): ThreadOutlineEntry {
  const input = turn.input_summary;
  const source = input?.terminal_id ? 'terminal' : input?.source ?? 'hidden';
  const kind = Object.hasOwn(icons, source) ? source as keyof typeof icons : 'unknown';
  const name = input?.source_name || t(`quickAccess.outline.${kind}`);
  const preview = input?.preview.replace(/\s+/g, ' ').trim();
  const text = preview ? preview + (input?.truncated ? '…' : '')
    : input?.attachment_count ? t('quickAccess.outline.attachments', formatNumber(input.attachment_count)) : '';
  const title = !text ? name : kind === 'user' ? text : `${name} · ${text}`;
  return { turnId: turn.turn_id, ordinal: turn.ordinal, title, icon: icons[kind], turn,
    label: t('quickAccess.outline.turn', formatNumber(turn.ordinal), title) };
}

interface ThreadOutlineEntry {
  readonly turn?: TurnSummary;
  readonly title?: string;
  readonly icon?: string;
  readonly turnId?: string;
  readonly ordinal: number;
  readonly label: string;
}

const PAGE_TURNS = 20;

/** 只保留本次大纲的有界标题引用；正文与定位仍交原历史 owner。 */
class ThreadOutline extends Disposable implements IOutline<ThreadOutlineEntry> {
  readonly outlineKind = 'backyard-thread';
  private readonly changed = this._register(new Emitter<OutlineChangeEvent>());
  readonly onDidChange = this.changed.event;
  private readonly controller = new AbortController();
  private entries: ThreadOutlineEntry[] = [];
  private cursor?: string;
  private hasBefore = false;
  private loading = false;
  private error?: string;
  private restart = false;
  private readonly continuation: ThreadOutlineEntry = { ordinal: -1, label: t('quickAccess.outline.loadEarlier') };
  private refreshPending = false;
  private reading?: string;
  private filtered = false;
  private canPreview = false;
  private readonly target: NonNullable<ThreadPane['threadTarget']>;
  readonly config: IOutlineListConfig<ThreadOutlineEntry>;

  constructor(private readonly pane: ThreadPane, token: CancellationToken, mode: OutlineTarget, storage: IStorageService, hover: IHoverService) {
    super();
    const target = pane.threadTarget;
    if (!target) throw new Error(t('quickAccess.outline.editorNotReady'));
    this.target = target;
    this._register(toDisposable(() => this.controller.abort()));
    this._register(token.onCancellationRequested(() => this.dispose()));
    this._register(ThreadInput.onDidChangeRoute(input => { if (input === target.input) this.dispose(); }));
    if (mode === OutlineTarget.OutlinePane) {
      this.filtered = storage.getBoolean(onlyMine.key, StorageScope.PROFILE, false);
      this._register(storage.onDidChangeValue(StorageScope.PROFILE, onlyMine.key, this._store)(() => {
        this.filtered = storage.getBoolean(onlyMine.key, StorageScope.PROFILE, false);
        this.changed.fire({});
      }));
      this._register(target.input.onDidChangeOutline(() => {
        if (this.loading) this.refreshPending = true;
        else void this.load(true);
      }));
      this.reading = target.conversation.readingTurn;
      this._register(pane.onDidChangeSelection(() => {
        const reading = target.conversation.readingTurn;
        if (reading === this.reading) return;
        this.reading = reading;
        this.changed.fire({ affectOnlyActiveElement: true });
      }));
    }
    const compare = (a: ThreadOutlineEntry, b: ThreadOutlineEntry) => a.ordinal - b.ordinal;
    // 固定高度列表的 refresh 不重绘行。阅读位置变化只更新已挂载模板，保留焦点和悬停。
    const renderer: ITreeRenderer<ThreadOutlineEntry, FuzzyScore, {
      row: HTMLElement; hover?: IDisposable; reading?: IDisposable;
    }> = {
      templateId: 'backyard-thread-outline',
      renderTemplate: container => {
        const row = container.ownerDocument.createElement('div');
        row.className = 'backyard-outline-row';
        container.append(row);
        return { row };
      },
      renderElement: ({ element: entry }, _index, template) => {
        template.hover?.dispose();
        template.hover = undefined;
        const { row } = template;
        row.replaceChildren();
        template.reading?.dispose();
        const markReading = () => row.classList.toggle('reading', !!entry.turnId && (this.reading === 'latest'
          ? entry === this.entries.at(-1) : entry.turnId === this.reading));
        markReading();
        template.reading = this.onDidChange(markReading);
        if (entry.turn) {
          const number = row.ownerDocument.createElement('span');
          number.textContent = formatNumber(entry.ordinal);
          const icon = row.ownerDocument.createElement('span');
          icon.className = 'codicon codicon-' + entry.icon;
          icon.setAttribute('aria-hidden', 'true');
          row.append(number, icon);
          const { turn } = entry;
          template.hover = hover.setupDelayedHover(row, () => {
            const content = row.ownerDocument.createElement('div');
            content.className = 'backyard-outline-hover';
            const heading = row.ownerDocument.createElement('div');
            heading.textContent = t('quickAccess.outline.turn', formatNumber(entry.ordinal), formatLocalTimestamp(turn.created_at));
            const body = row.ownerDocument.createElement('div');
            body.textContent = entry.title ?? '';
            content.append(heading, body);
            return { content, position: { hoverPosition: HoverPosition.RIGHT } };
          });
        }
        const text = row.ownerDocument.createElement('span');
        text.textContent = entry.title ?? this.moreLabel;
        row.append(text);
      },
      disposeTemplate: template => {
        template.hover?.dispose();
        template.reading?.dispose();
      },
    };
    this.config = {
      delegate: { getHeight: () => 22, getTemplateId: () => renderer.templateId }, renderers: [renderer],
      comparator: { compareByPosition: compare, compareByType: compare, compareByName: (a, b) => a.label.localeCompare(b.label) },
      options: { multipleSelectionSupport: false, identityProvider: { getId: entry => entry.turnId ?? 'continue' },
        twistieAdditionalCssClass: () => 'backyard-outline-leaf',
        accessibilityProvider: { getAriaLabel: entry => entry.label, getWidgetAriaLabel: () => t('quickAccess.outline.ariaLabel') },
        keyboardNavigationLabelProvider: { getKeyboardNavigationLabel: entry => entry.label } },
      treeDataSource: { getChildren: element => element === this ? this.visibleEntries : [] },
      breadcrumbsDataSource: { getBreadcrumbElements: () => [] },
      quickPickDataSource: { getQuickPickElements: () => this.visibleEntries.map(entry => ({
        element: entry, label: entry.turnId ? `$(${entry.icon}) ${escapeIcons(entry.label)}`
          : `$(history) ${this.moreLabel}`,
        description: [this.coverage, !entry.turnId ? this.error : undefined].filter(Boolean).join(' · '),
        ariaLabel: entry.label, acceptInPlace: !entry.turnId,
      })) },
    };
  }
  get uri() { return this.target.input.resource; }
  get isEmpty() { return this.visibleEntries.length === 0; }
  get activeElement() {
    const entry = this.reading === 'latest' ? this.entries.at(-1) : this.entries.find(item => item.turnId === this.reading);
    return this.filtered && entry?.turn?.input_summary?.source !== 'user' ? undefined : entry;
  }
  private get moreLabel() {
    return this.error ? t('quickAccess.outline.retry') : this.loading ? t('quickAccess.outline.loadingEarlier') : t('quickAccess.outline.loadEarlier');
  }
  private get visibleEntries() {
    const entries = this.filtered ? this.entries.filter(item => item.turn?.input_summary?.source === 'user') : this.entries;
    return this.hasBefore || this.error ? [...entries, this.continuation] : entries;
  }
  private get coverage() {
    return t(this.error ? 'quickAccess.outline.failedCoverage'
      : this.hasBefore ? 'quickAccess.outline.partialCoverage' : 'quickAccess.outline.completeCoverage', formatNumber(this.entries.length));
  }
  private isTarget() { return this.pane.threadTarget?.conversation === this.target.conversation; }
  private isCurrent() { return !this.controller.signal.aborted && this.isTarget(); }

  async load(refresh = false): Promise<void> {
    if (this.loading || !this.isCurrent()) return;
    this.loading = true;
    this.error = undefined;
    this.changed.fire({});
    try {
      const { owner } = this.target.input;
      const cursor = this.restart || refresh ? undefined : this.cursor;
      const page = await loadSessionHistory(0, owner.sessionId, {
        direction: cursor ? 'before' : 'tail', cursor, turns: PAGE_TURNS, include: ['input_preview'],
      }, workspaceRequestKey(owner), this.controller.signal, owner.threadId);
      if (!this.isCurrent()) return;
      if (page.thread_id !== owner.threadId) throw new Error(t('quickAccess.outline.ownerMismatch'));
      const next = (page.summaries ?? []).map(outlineEntry);
      // 尾部更新只替换重叠范围。没有共同轮次时从新视图重建，避免拼出虚假的连续历史。
      const overlap = refresh && next.length ? this.entries.findIndex(item => item.turnId === next[0].turnId) : -1;
      if (cursor) this.entries = [...next, ...this.entries];
      else if (overlap > 0 && page.has_before) this.entries = [...this.entries.slice(0, overlap), ...next];
      else this.entries = next;
      if (overlap <= 0 || !page.has_before) {
        this.cursor = page.before_cursor ?? undefined;
        this.hasBefore = page.has_before ?? false;
      }
      if (this.hasBefore && !this.cursor) throw new Error(t('quickAccess.outline.cursorMissing'));
      this.restart = false;
    } catch (error) {
      if (this.controller.signal.aborted) return;
      this.error = errorSummary(error);
      this.restart = true;
    } finally {
      this.loading = false;
      if (this.isCurrent()) {
        this.changed.fire({});
        if (this.refreshPending) { this.refreshPending = false; void this.load(true); }
      }
    }
  }
  showContextMenu(entry: ThreadOutlineEntry, source: HTMLElement, anchor: HTMLElement | { x: number; y: number }) {
    if (entry.turn && this.isCurrent()) this.target.conversation.showOutlineMenu(entry.turn, source, anchor);
  }
  reveal(entry: ThreadOutlineEntry, _options: unknown, sideBySide: boolean): void | Promise<void> {
    // 原 Provider 先关闭浮层并释放大纲，再调用已接受动作；只读请求取消不撤回该动作。
    if (!this.isTarget()) return;
    if (!entry.turnId) { void this.load(); return; }
    if (sideBySide) return this.target.conversation.openTurnToSide(entry.turnId);
    this.target.conversation.revealTurn(entry.turnId);
  }
  preview(entry: ThreadOutlineEntry): IDisposable {
    return this.canPreview && this.isCurrent() && entry.turnId ? this.target.conversation.revealTurn(entry.turnId, true) : Disposable.None;
  }
  captureViewState(): IDisposable {
    // 首屏可能先取得大纲、后挂载正文。缺少可恢复的起点时只允许明确接受，不移动阅读位置。
    const state = this.target.conversation.captureViewState();
    this.canPreview = !!state;
    return state ?? Disposable.None;
  }
}

export class ThreadOutlineCreator extends Disposable implements IOutlineCreator<ThreadPane, ThreadOutlineEntry> {
  constructor(@IOutlineService outline: IOutlineService, @IStorageService private readonly storage: IStorageService,
    @IContextKeyService context: IContextKeyService, @IHoverService private readonly hover: IHoverService) {
    super();
    const enabled = onlyMine.bindTo(context);
    const sync = () => enabled.set(storage.getBoolean(onlyMine.key, StorageScope.PROFILE, false));
    sync();
    this._register(storage.onDidChangeValue(StorageScope.PROFILE, onlyMine.key, this._store)(sync));
    this._register(outline.registerOutlineCreator(this));
  }
  matches(candidate: IEditorPane): candidate is ThreadPane { return candidate instanceof ThreadPane; }
  async createOutline(editor: ThreadPane, _target: OutlineTarget, token: CancellationToken): Promise<IOutline<ThreadOutlineEntry> | undefined> {
    const target = editor.threadTarget;
    if (!target || token.isCancellationRequested) return undefined;
    const outline = new ThreadOutline(editor, token, _target, this.storage, this.hover);
    await outline.load();
    if (token.isCancellationRequested || editor.threadTarget?.conversation !== target.conversation) { outline.dispose(); return undefined; }
    return outline;
  }
}
