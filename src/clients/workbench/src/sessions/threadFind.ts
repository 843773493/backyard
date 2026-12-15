import { addDisposableListener, getActiveElement, getWindow, isHTMLElement } from '../../upstream/src/vs/base/browser/dom.js';
import { ActionBar } from '../../upstream/src/vs/base/browser/ui/actionbar/actionbar.js';
import { InputBox } from '../../upstream/src/vs/base/browser/ui/inputbox/inputBox.js';
import { Action, toAction } from '../../upstream/src/vs/base/common/actions.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { ThemeIcon } from '../../upstream/src/vs/base/common/themables.js';
import type { IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { defaultInputBoxStyles } from '../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { t } from '../../../shared/core/i18n/index.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { searchThreadHistoryMessages } from '../../../web/src/api/session/sessionTurnHistory.js';
import { workspaceRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import type { TurnMessageMatchDTO, TurnMessageSearchAnchor } from '../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import type { ChatSurface } from './chatView.js';
import { ThreadInput } from './threadInput.js';

const scopes = [
  ['user', 'thread.find.user'],
  ['final', 'thread.find.final'],
  ['assistant', 'thread.find.assistant'],
] as const;
type Scope = typeof scopes[number][0];
type Direction = 'before' | 'after';

export class ThreadFind extends Disposable {
  private readonly root: HTMLElement;
  private readonly box: InputBox;
  private readonly status: HTMLElement;
  private readonly previous: Action;
  private readonly next: Action;
  private readonly scopes = new Set<Scope>(scopes.map(([scope]) => scope));
  private readonly window: Window;
  private returnFocus?: HTMLElement;
  private timer?: number;
  private pending?: AbortController;
  private composing = false;
  private initialAnchor?: TurnMessageSearchAnchor;
  private hit?: TurnMessageMatchDTO;
  private continuation?: { direction: Direction; cursor: string };

  constructor(container: HTMLElement, private readonly input: ThreadInput,
    private readonly conversation: ChatSurface, private readonly menus: IContextMenuService) {
    super();
    const document = container.ownerDocument;
    this.window = getWindow(container);
    this.root = document.createElement('div');
    this.root.className = 'boxteam-thread-find';
    this.root.setAttribute('role', 'search');
    this.root.setAttribute('aria-label', t('thread.find.title'));
    this.root.hidden = true;
    const field = document.createElement('div');
    field.className = 'boxteam-thread-find-field';
    this.box = this._register(new InputBox(field, undefined, {
      ariaLabel: t('thread.find.title'), placeholder: t('thread.find.placeholder'),
      inputBoxStyles: defaultInputBoxStyles,
    }));
    this.status = document.createElement('span');
    this.status.className = 'boxteam-thread-find-status';
    this.status.setAttribute('role', 'status');
    const controls = document.createElement('div');
    const actions = this._register(new ActionBar(controls));
    const action = (id: string, label: string, icon: ThemeIcon, run: () => void, enabled = true) =>
      this._register(new Action(id, t(label), ThemeIcon.asClassName(icon), enabled, async () => run()));
    this.previous = action('thread.find.previous', 'thread.find.previous', Codicon.arrowUp, () => this.step('before'), false);
    this.next = action('thread.find.next', 'thread.find.next', Codicon.arrowDown, () => this.step('after'), false);
    actions.push([this.previous, this.next,
      action('thread.find.filters', 'thread.find.filters', Codicon.settingsGear,
        () => this.openFilters(controls.querySelector<HTMLElement>('.codicon-settings-gear') ?? controls)),
      action('thread.find.close', 'thread.find.close', Codicon.close, () => this.hide(true)),
    ], { icon: true, label: false });
    this.root.append(field, this.status, controls);
    container.prepend(this.root);

    this._register(this.box.onDidChange(() => { if (!this.composing) this.reset(); }));
    this._register(addDisposableListener(this.box.inputElement, 'compositionstart', () => {
      this.composing = true;
      this.cancel();
    }));
    this._register(addDisposableListener(this.box.inputElement, 'compositionend', () => {
      this.composing = false;
      this.reset();
    }));
    this._register(addDisposableListener(this.root, 'keydown', event => {
      if (event.isComposing) return;
      if (event.key === 'Escape') this.hide(true);
      else if (event.key === 'Enter' && event.target === this.box.inputElement) {
        this.step(event.shiftKey || this.timer !== undefined ? 'before' : this.continuation?.direction ?? 'after');
      } else return;
      event.preventDefault();
      event.stopPropagation();
    }, true));
    this._register(ThreadInput.onDidChangeRoute(changed => {
      if (changed === this.input) this.hide();
    }));
    const release = onGatewayTokenInvalidated(0, () => this.hide());
    this._register({ dispose: release });
  }

  show(): void {
    if (this.root.hidden) {
      const active = getActiveElement();
      this.returnFocus = isHTMLElement(active) && active !== this.root.ownerDocument.body
        ? active : undefined;
      this.root.hidden = false;
      this.reset();
    }
    this.box.focus();
    this.box.select();
  }

  hide(restoreFocus = false): void {
    if (this.root.hidden) return;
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
    this.hide();
    this.root.remove();
    super.dispose();
  }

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

  private reset(): void {
    if (this.root.hidden) return;
    this.cancel();
    this.initialAnchor = this.anchorAtViewport();
    this.hit = this.continuation = undefined;
    this.conversation.clearFindMatch();
    const valid = Boolean(this.box.value) && Array.from(this.box.value).length <= 512;
    this.previous.enabled = this.next.enabled = valid;
    this.setStatus(valid || !this.box.value ? '' : t('thread.find.queryLimit'));
    if (valid) this.timer = this.window.setTimeout(() => this.step('before'), 200);
  }

  private openFilters(anchor: HTMLElement): void {
    this.menus.showContextMenu({
      getAnchor: () => anchor,
      getActions: () => scopes.map(([scope, label]) => toAction({
        id: 'thread.find.scope.' + scope, label: t(label), checked: this.scopes.has(scope),
        enabled: !this.scopes.has(scope) || this.scopes.size > 1,
        run: () => {
          if (this.root.hidden) return;
          if (!this.scopes.delete(scope)) this.scopes.add(scope);
          this.reset();
        },
      })),
      onHide: () => { if (!this.root.hidden) this.box.focus(); },
    });
  }

  private step(direction: Direction): void {
    if (this.root.hidden || this.composing || this.pending || !this.next.enabled) return;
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
        query: this.box.value, limit: 1, cursor,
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
        this.setStatus(t('thread.find.error', error instanceof Error ? error.message : String(error)));
      }
    } finally {
      if (this.pending === request) this.pending = undefined;
    }
  }
}
