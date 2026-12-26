import { errorSummary } from '../../../web/src/utils/errorMessage.js';
import { addDisposableListener, getActiveElement, getWindow, isHTMLElement } from '../../upstream/src/vs/base/browser/dom.js';
import { ActionsOrientation, ActionBar } from '../../upstream/src/vs/base/browser/ui/actionbar/actionbar.js';
import { AnchorAlignment } from '../../upstream/src/vs/base/browser/ui/contextview/contextview.js';
import { CheckboxActionViewItem } from '../../upstream/src/vs/base/browser/ui/toggle/toggle.js';
import { Action } from '../../upstream/src/vs/base/common/actions.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { DisposableStore } from '../../upstream/src/vs/base/common/lifecycle.js';
import { SimpleButton } from '../../upstream/src/vs/editor/contrib/find/browser/findWidget.js';
import { IAccessibilityService } from '../../upstream/src/vs/platform/accessibility/common/accessibility.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { IContextKeyService } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IContextViewService, type IOpenContextView } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { IKeybindingService } from '../../upstream/src/vs/platform/keybinding/common/keybinding.js';
import { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { defaultCheckboxStyles } from '../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { SimpleFindWidget } from '../../upstream/src/vs/workbench/contrib/codeEditor/browser/find/simpleFindWidget.js';
import { t } from '../../../shared/core/i18n/index.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { searchThreadHistoryMessages } from '../../../web/src/api/session/sessionTurnHistory.js';
import { workspaceRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import type { TurnMessageMatchDTO, TurnMessageSearchAnchor } from '@backyard/protocol/json/workspace/v2/public';
import type { ThreadEditorSurface } from './threadEditorSurface.js';
import { ThreadInput } from './threadInput.js';

const scopes = [
  ['user', 'thread.find.user'],
  ['final', 'thread.find.final'],
  ['assistant', 'thread.find.assistant'],
] as const;
type Scope = typeof scopes[number][0];
type Direction = 'before' | 'after';

export class ThreadFind extends SimpleFindWidget {
  private readonly root: HTMLElement;
  private readonly status: HTMLElement;
  private readonly filters: SimpleButton;
  private readonly scopes = new Set<Scope>(scopes.map(([scope]) => scope));
  private readonly window: Window;
  private filterView?: IOpenContextView;
  private returnFocus?: HTMLElement;
  private timer?: number;
  private pending?: AbortController;
  private composing = false;
  private initialAnchor?: TurnMessageSearchAnchor;
  private hit?: TurnMessageMatchDTO;
  private continuation?: { direction: Direction; cursor: string };

  constructor(container: HTMLElement, private readonly input: ThreadInput,
    private readonly conversation: ThreadEditorSurface,
    @IContextViewService private readonly contextViews: IContextViewService,
    @IContextKeyService contextKeys: IContextKeyService,
    @IHoverService hover: IHoverService,
    @IKeybindingService keybindings: IKeybindingService,
    @IConfigurationService configuration: IConfigurationService,
    @IAccessibilityService accessibility: IAccessibilityService,
    @ILayoutService private readonly layoutService: ILayoutService,
  ) {
    super({ checkImeCompletionState: true, showCommonFindToggles: false },
      contextViews, contextKeys, hover, keybindings, configuration, accessibility);
    this.window = getWindow(container);
    this.root = this.getDomNode();
    this.root.classList.add('backyard-thread-find');
    this.root.setAttribute('role', 'search');
    this.root.setAttribute('aria-label', t('thread.find.title'));
    this.root.hidden = true;
    const field = this.getFindInputDomNode();
    this.status = container.ownerDocument.createElement('span');
    this.status.className = 'backyard-thread-find-status';
    this.status.setAttribute('role', 'status');
    this.filters = this._register(new SimpleButton({
      label: t('thread.find.filters'), icon: Codicon.settingsGear, onTrigger: () => this.toggleFilters(),
    }, hover));
    this.filters.domNode.setAttribute('aria-expanded', 'false');
    field.after(this.status);
    // 原生查找浮层的最后一个控件是关闭按钮。
    field.parentElement!.lastElementChild!.before(this.filters.domNode);
    container.append(this.root);

    this._register(addDisposableListener(field, 'compositionstart', () => {
      this.composing = true;
      this.cancel();
    }));
    this._register(addDisposableListener(field, 'compositionend', () => {
      this.composing = false;
    }, true));
    this._register(addDisposableListener(field, 'keydown', event => {
      if (event.isComposing || event.key !== 'Enter') return;
      this.step(event.shiftKey || this.timer !== undefined ? 'before' : this.continuation?.direction ?? 'after');
      event.preventDefault();
      event.stopPropagation();
    }, true));
    this._register(ThreadInput.onDidChangeRoute(changed => {
      if (changed === this.input) this.close();
    }));
    const release = onGatewayTokenInvalidated(0, () => this.close());
    this._register({ dispose: release });
  }

  override show(): void {
    const opening = this.root.hidden;
    if (opening) {
      const active = getActiveElement();
      this.returnFocus = isHTMLElement(active) && active !== this.root.ownerDocument.body
        ? active : undefined;
      this.root.hidden = false;
    }
    this.filterView?.close();
    this.reveal(undefined, false);
    if (opening) this.findFirst();
  }

  override hide(): void { this.close(true); }

  close(restoreFocus = false): void {
    if (this.root.hidden) return;
    this.filterView?.close();
    super.hide(false);
    this.root.hidden = true;
    this.composing = false;
    this.cancel();
    this.conversation.clearFindMatch();
    if (restoreFocus) {
      if (this.returnFocus?.isConnected) this.returnFocus.focus();
      else this.conversation.focus();
    }
    this.returnFocus = undefined;
  }

  override dispose(): void {
    this.close();
    super.dispose();
  }

  override find(previous: boolean): void { this.step(previous ? 'before' : 'after'); }
  override findFirst(): void { this.updateButtons(this.reset()); }
  protected override _onInputChanged(): boolean { return this.reset(); }
  protected override _onFocusTrackerFocus(): void {}
  protected override _onFocusTrackerBlur(): void {}
  protected override _onFindInputFocusTrackerFocus(): void {}
  protected override _onFindInputFocusTrackerBlur(): void {}
  protected override async _getResultCount(): Promise<undefined> { return undefined; }

  private cancel(): void {
    this.window.clearTimeout(this.timer);
    this.timer = undefined;
    this.pending?.abort();
    this.pending = undefined;
  }

  private anchorAtViewport(): TurnMessageSearchAnchor | undefined {
    const location = this.conversation.captureLocation();
    if (location?.kind === 'message') {
      const { match } = location;
      const item = 'item_id' in match ? match.item_id : match.reference?.item_id;
      if (item) return { item_id: item };
    }
    if (location?.kind !== 'viewport' || location.position.follow_latest) return;
    const source = location.position.reading_anchor?.node_key.source_ref;
    if (source?.kind === 'item') return { item_id: source.id };
    if (source?.kind === 'turn') return { turn_id: source.id };
  }

  private reset(): boolean {
    if (this.root.hidden) return false;
    this.cancel();
    this.initialAnchor = this.anchorAtViewport();
    this.hit = this.continuation = undefined;
    this.conversation.clearFindMatch();
    const valid = this.queryIsValid();
    this.setStatus(valid || !this.inputValue ? '' : t('thread.find.queryLimit'));
    if (valid) this.timer = this.window.setTimeout(() => this.step('before'), 200);
    return valid;
  }

  private toggleFilters(): void {
    if (this.filterView) {
      this.filterView.close();
      this.filters.focus();
      return;
    }
    const trigger = this.filters.domNode;
    const label = t('thread.find.filters');
    let bar: ActionBar;
    trigger.setAttribute('aria-expanded', 'true');
    this.filterView = this.contextViews.showContextView({
      getAnchor: () => trigger,
      anchorAlignment: AnchorAlignment.RIGHT,
      render: container => {
        const disposables = new DisposableStore();
        const panel = container.appendChild(container.ownerDocument.createElement('div'));
        panel.className = 'backyard-thread-find-filters';
        bar = disposables.add(new ActionBar(panel, {
          ariaLabel: label,
          orientation: ActionsOrientation.VERTICAL,
          actionViewItemProvider: action => new CheckboxActionViewItem(undefined, action, {
            checkboxStyles: defaultCheckboxStyles, label: true,
          }),
        }));
        const actions = scopes.map(([scope, title]) => {
          const action = disposables.add(new Action('thread.find.scope.' + scope, t(title), undefined, true, async () => {
            if (action.checked) this.scopes.add(scope);
            else this.scopes.delete(scope);
            updateAvailability();
            this.findFirst();
          }));
          action.checked = this.scopes.has(scope);
          return action;
        });
        const updateAvailability = () => {
          for (const action of actions) action.enabled = !action.checked || this.scopes.size > 1;
        };
        updateAvailability();
        bar.push(actions);
        disposables.add(addDisposableListener(container.ownerDocument, 'pointerdown', event => {
          const target = event.composedPath();
          if (!target.includes(panel) && !target.includes(trigger)) this.filterView?.close();
        }, true));
        disposables.add(addDisposableListener(container.ownerDocument, 'keyup', event => {
          const path = event.composedPath();
          if (event.key !== 'Escape' || event.isComposing || (!path.includes(panel) && !path.includes(this.root))) return;
          event.preventDefault();
          event.stopPropagation();
          this.filterView?.close();
          this.filters.focus();
        }, true));
        return disposables;
      },
      focus: () => bar.focus(),
      onHide: () => {
        this.filterView = undefined;
        trigger.setAttribute('aria-expanded', 'false');
      },
    }, this.layoutService.getContainer(this.window));
  }

  private queryIsValid(): boolean {
    return Boolean(this.inputValue) && Array.from(this.inputValue).length <= 512;
  }

  private step(direction: Direction): void {
    if (this.root.hidden || this.composing || this.pending || !this.queryIsValid()) return;
    this.cancel();
    void this.search(direction);
  }

  private setStatus(message: string): void {
    this.status.textContent = message;
  }

  private async search(direction: Direction): Promise<void> {
    const request = new AbortController();
    this.pending = request;
    const { owner } = this.input;
    const cursor = this.continuation?.direction === direction ? this.continuation.cursor : undefined;
    const reference = this.hit?.reference;
    const anchor = reference ? {
      item_id: reference.item_id, codepoint: direction === 'before' ? reference.start_codepoint : reference.end_codepoint,
    } : this.initialAnchor;
    this.setStatus(t('thread.find.searching'));
    try {
      const result = await searchThreadHistoryMessages(0, owner.sessionId, owner.threadId, {
        query: this.inputValue, limit: 1, cursor,
        navigation: { direction, scopes: [...this.scopes], anchor: cursor ? undefined : anchor },
      }, workspaceRequestKey(owner), request.signal);
      if (request.signal.aborted) return;
      const hit = result.items[0];
      this.continuation = !hit && result.cursor ? { direction, cursor: result.cursor } : undefined;
      if (hit) {
        this.hit = hit;
        this.conversation.revealFindMatch(hit);
        this.setStatus(t('thread.find.match'));
      } else if (this.continuation) {
        this.setStatus(t(direction === 'before' ? 'thread.find.moreBefore' : 'thread.find.moreAfter'));
      } else if (result.complete) {
        this.setStatus(t(direction === 'before' ? 'thread.find.noEarlier' : 'thread.find.noLater'));
      } else {
        this.setStatus(t('thread.find.itemLimit'));
      }
    } catch (error) {
      if (!request.signal.aborted) {
        this.continuation = undefined;
        this.setStatus(t('thread.find.error', errorSummary(error)));
      }
    } finally {
      if (this.pending === request) this.pending = undefined;
    }
  }
}
