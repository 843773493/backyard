import { addDisposableListener, getActiveWindow, getWindow, isHTMLElement } from '../../upstream/src/vs/base/browser/dom.js';
import { InputBox } from '../../upstream/src/vs/base/browser/ui/inputbox/inputBox.js';
import { type AnchorAlignment, type AnchorPosition, ContextView, ContextViewDOMPosition, type IAnchor } from '../../upstream/src/vs/base/browser/ui/contextview/contextview.js';
import type { IDelayedHoverOptions, IHoverWidget } from '../../upstream/src/vs/base/browser/ui/hover/hover.js';
import { HoverPosition } from '../../upstream/src/vs/base/browser/ui/hover/hoverWidget.js';
import { Disposable, DisposableStore, MutableDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import type { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import type { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { defaultInputBoxStyles } from '../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import type { SearchDropdownChoice, SearchDropdownOptions } from '../../../web/src/components/overlays/SearchDropdownField.js';
import { t } from '../../../shared/core/i18n/index.js';
import './searchDropdown.css';

const visibleItemLimit = 8;
let nextListId = 0;

export type { SearchDropdownChoice };

export type DropdownContent<T extends SearchDropdownChoice> = Pick<SearchDropdownOptions<T>, 'fixed' | 'items' | 'selected'> & {
  message?: string;
  actions?: readonly { label: string; run(): void }[];
};

type DropdownOptions<T extends SearchDropdownChoice> = SearchDropdownOptions<T> & DropdownContent<T> & {
  align?: AnchorAlignment;
  position?: AnchorPosition;
  container?: HTMLElement;
  width?: number;
  onSearch?(query: string): void;
  searchText?(item: T): string;
  keepOpen?(item: T): boolean;
  hover?(item: T): IDelayedHoverOptions | undefined;
  onHide?(didSelect: boolean): void;
};

export function appendSearchTrigger(container: HTMLElement, label: string) {
  const doc = container.ownerDocument;
  const button = doc.createElement('button');
  button.type = 'button';
  button.className = 'backyard-search-trigger';
  button.setAttribute('aria-label', label);
  button.setAttribute('aria-haspopup', 'listbox');
  button.setAttribute('aria-expanded', 'false');
  const text = doc.createElement('span');
  text.textContent = label;
  const arrow = doc.createElement('span');
  arrow.className = 'codicon codicon-chevron-down';
  arrow.setAttribute('aria-hidden', 'true');
  button.append(text, arrow);
  container.append(button);
  return { button, text };
}

export class SearchDropdown extends Disposable {
  private view?: ContextView;
  private anchor?: HTMLElement;

  constructor(private readonly layout: Pick<ILayoutService, 'getContainer' | 'onDidLayoutContainer'>, private readonly hoverService?: IHoverService) { super(); }

  toggle<T extends SearchDropdownChoice>(anchor: HTMLElement | IAnchor, options: DropdownOptions<T>):
    ((content: DropdownContent<T>, preserveScroll?: boolean) => void) | undefined {
    const trigger = isHTMLElement(anchor) ? anchor : undefined;
    if (trigger && this.anchor === trigger) {
      this.close();
      return;
    }
    this.close();
    this.anchor = trigger;
    const container = options.container ?? this.layout.getContainer(trigger ? getWindow(trigger) : getActiveWindow());
    const doc = container.ownerDocument;
    const anchorRect = () => {
      const current = this.anchor;
      if (!current) return anchor;
      const { x, y, width, height } = current.getBoundingClientRect();
      const { scrollX, scrollY } = getWindow(current);
      return { x: x + scrollX, y: y + scrollY, width, height };
    };
    const create = (tag: 'div' | 'span', className: string, parent: HTMLElement) => {
      const element = doc.createElement(tag);
      element.className = className;
      parent.append(element);
      return element;
    };
    const listId = `backyard-search-dropdown-list-${nextListId++}`;
    let update: ((content: DropdownContent<T>, preserveScroll?: boolean) => void) | undefined;
    let focusTarget: HTMLElement;
    let restoreFocus = false;
    let didSelect = false;
    const close = (restore: boolean) => { restoreFocus = restore; this.close(); };
    const select = (item: T) => {
      if (item.disabled) return;
      didSelect = true;
      if (!options.keepOpen?.(item)) close(true);
      options.onSelect(item);
    };
    trigger?.setAttribute('aria-expanded', 'true');
    // 使用同窗口的原生浮层，避免设置列表清理其他建议菜单时关闭这个选择器。
    const view = this.view = new ContextView(container, ContextViewDOMPosition.FIXED);
    view.show({
      getAnchor: anchorRect,
      anchorAlignment: options.align,
      anchorPosition: options.position,
      render: host => {
        const listeners = new DisposableStore();
        const rowHover = listeners.add(new MutableDisposable<IHoverWidget>());
        const popup = create('div', 'backyard-search-dropdown', host);
        const width = options.width ?? trigger?.getBoundingClientRect().width;
        if (width !== undefined) popup.style.setProperty('--search-dropdown-anchor-width', `${width}px`);
        popup.style.setProperty('--search-dropdown-visible-items', String(visibleItemLimit));
        const search = create('div', 'search-dropdown-input', popup);
        const input = listeners.add(new InputBox(search, undefined, {
          ariaLabel: options.searchLabel, placeholder: options.searchLabel, inputBoxStyles: defaultInputBoxStyles,
        }));
        const field = input.inputElement;
        field.setAttribute('role', 'combobox');
        field.setAttribute('aria-autocomplete', 'list');
        field.setAttribute('aria-expanded', 'true');
        field.setAttribute('aria-controls', listId);
        const list = create('div', 'search-dropdown-list', popup);
        list.id = listId;
        list.setAttribute('role', 'listbox');
        list.setAttribute('aria-label', options.label);
        const scroll = create('div', 'search-dropdown-scroll', list);
        list.tabIndex = -1;
        const empty = create('div', 'search-dropdown-empty', popup);
        empty.setAttribute('role', 'status');
        const actions = create('div', 'search-dropdown-actions', popup);
        let content: DropdownContent<T> = options;
        let pinned: HTMLElement | undefined;
        let composing = false;
        let filterValue = '';

        let rows: { item: T; element: HTMLElement }[] = [];
        let active = -1;
        const activate = (index: number) => {
          rows[active]?.element.classList.remove('is-active');
          active = index;
          const element = rows[index]?.element;
          if (!element) { focusTarget.removeAttribute('aria-activedescendant'); return; }
          element.classList.add('is-active');
          focusTarget.setAttribute('aria-activedescendant', element.id);
          element.scrollIntoView({ block: 'nearest' });
        };
        const showHover = (item: T, target: HTMLElement, focus: boolean) => {
          const hover = options.hover?.(item);
          if (!hover || !this.hoverService) return false;
          rowHover.clear();
          const detail = { ...hover, target, container: popup, position: { hoverPosition: HoverPosition.RIGHT } };
          rowHover.value = focus ? this.hoverService.showInstantHover(detail, true)
            : this.hoverService.showDelayedHover(detail, {});
          return !!rowHover.value;
        };
        const row = (parent: HTMLElement, item: T) => {
          const element = create('div', 'search-dropdown-option', parent);
          element.id = `${listId}-${rows.length}`;
          element.setAttribute('role', 'option');
          const selected = item.id === content.selected;
          element.setAttribute('aria-selected', String(selected));
          if (item.disabled) element.setAttribute('aria-disabled', 'true');
          create('span', selected ? 'codicon codicon-check' : 'codicon', element).setAttribute('aria-hidden', 'true');
          create('span', 'search-dropdown-label', element).textContent = item.label;
          if (item.description) create('span', 'search-dropdown-description', element).textContent = item.description;
          element.onpointerdown = event => { if (event.pointerType === 'mouse') event.preventDefault(); };
          element.onclick = () => select(item);
          if (options.hover) element.onmouseenter = () => { showHover(item, element, false); };
          rows.push({ item, element });
        };
        const renderRows = (preserveScroll = false) => {
          const query = filterValue.trim().toLocaleLowerCase();
          const matches = query && !options.onSearch ? content.items.filter(item =>
            [item.label, item.description, item.id, options.searchText?.(item)].join(' ').toLocaleLowerCase().includes(query)) : content.items;
          const previous = preserveScroll ? rows[active]?.item.id : undefined;
          const scrollTop = preserveScroll ? scroll.scrollTop : 0;
          const fixed = content.fixed ?? [];
          const lastTarget = focusTarget;
          const needsFocus = lastTarget?.matches(':focus');
          search.hidden = !options.onSearch && content.items.length <= visibleItemLimit && !filterValue;
          focusTarget = search.hidden ? list : field;
          if (lastTarget && lastTarget !== focusTarget) {
            lastTarget.removeAttribute('aria-activedescendant');
            if (needsFocus) focusTarget.focus({ preventScroll: true });
          }
          rowHover.clear();
          rows = [];
          pinned?.remove();
          pinned = undefined;
          if (fixed.length) {
            const section = pinned = create('div', 'search-dropdown-fixed', list);
            list.prepend(section);
            fixed.forEach(item => row(section, item));
          }
          scroll.replaceChildren();
          matches.forEach(item => row(scroll, item));
          empty.hidden = !content.message && (matches.length > 0 || (!query && fixed.length > 0));
          empty.textContent = content.message ?? t('configuration.catalog.noMatches');
          if (actions.matches(':focus-within')) focusTarget.focus({ preventScroll: true });
          actions.replaceChildren();
          for (const action of content.actions ?? []) {
            const control = doc.createElement('button');
            control.type = 'button';
            control.textContent = action.label;
            control.onclick = action.run;
            actions.append(control);
          }
          scroll.scrollTop = scrollTop;
          active = -1;
          activate(previous !== undefined && rows.some(({ item }) => item.id === previous && !item.disabled)
            ? rows.findIndex(({ item }) => item.id === previous)
            : query ? rows.findIndex(({ item }, index) => index >= fixed.length && !item.disabled)
              : options.focusSelected ? rows.findIndex(({ item }) => item.id === content.selected && !item.disabled) : -1);
          view.layout();
        };
        update = (next, preserveScroll) => {
          if (this.view !== view) return;
          content = next;
          if (!composing) renderRows(preserveScroll);
        };
        renderRows();
        const applyFilter = (value: string) => {
          if (composing || value === filterValue) return;
          filterValue = value;
          if (options.onSearch) options.onSearch(value);
          else renderRows();
        };
        listeners.add(input.onDidChange(applyFilter));
        listeners.add(addDisposableListener(field, 'compositionstart', () => { composing = true; }));
        listeners.add(addDisposableListener(field, 'compositionend', () => {
          composing = false;
          if (input.value === filterValue) renderRows(true);
          else applyFilter(input.value);
        }));
        listeners.add(this.layout.onDidLayoutContainer(event => { if (getWindow(event.container) === getWindow(container)) view.layout(); }));
        if (options.container) listeners.add(addDisposableListener(options.container, 'scroll', event => {
          if (!popup.contains(event.target as Node)) view.layout();
        }, true));
        listeners.add(addDisposableListener(popup, 'pointerdown', event => event.stopPropagation()));
        listeners.add(addDisposableListener(popup, 'wheel', event => event.stopPropagation(), { passive: true }));
        const closeOutside = (event: Event) => {
          const path = event.composedPath();
          if (!path.includes(popup) && (!this.anchor || !path.includes(this.anchor))) close(false);
        };
        listeners.add(addDisposableListener(doc, 'pointerdown', closeOutside, true));
        listeners.add(addDisposableListener(doc, 'focusin', closeOutside, true));
        listeners.add(addDisposableListener(popup, 'keydown', event => {
          if (composing || event.isComposing || event.defaultPrevented) return;
          if (event.key === 'Escape') close(true);
          else if (event.target !== focusTarget) return;
          else if (event.key === 'Tab') { if (!actions.childElementCount || event.shiftKey) close(true); return; }
          else if (event.key === 'ArrowRight' && rows[active]
            && (focusTarget !== field || field.selectionEnd === field.value.length)) {
            if (!showHover(rows[active].item, rows[active].element, true)) return;
          } else if (event.key === 'Enter') {
            if (rows[active]) select(rows[active].item);
          } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            const step = event.key === 'ArrowDown' ? 1 : -1;
            const start = active < 0 && step === -1 ? rows.length : active;
            for (let index = start + step; index >= 0 && index < rows.length; index += step) {
              if (!rows[index].item.disabled) { activate(index); break; }
            }
          } else return;
          event.preventDefault();
          event.stopPropagation();
        }));
        return listeners;
      },
      focus: () => {
        focusTarget.focus({ preventScroll: true });
        view.layout();
      },
      onHide: () => {
        const current = this.anchor;
        this.anchor = undefined;
        current?.setAttribute('aria-expanded', 'false');
        if (restoreFocus && current?.isConnected) current.focus({ preventScroll: true });
        options.onHide?.(didSelect);
      },
    });
    return update;
  }

  replaceAnchor(trigger: HTMLElement): void {
    if (!this.view || !this.anchor || getWindow(trigger) !== getWindow(this.anchor)) return;
    this.anchor.setAttribute('aria-expanded', 'false');
    this.anchor = trigger;
    trigger.setAttribute('aria-expanded', 'true');
    this.view.layout();
  }

  close(anchor?: HTMLElement): boolean {
    const view = this.view;
    if (!view || (anchor && this.anchor !== anchor)) return false;
    this.view = undefined;
    view.dispose();
    return true;
  }

  override dispose(): void { this.close(); super.dispose(); }
}
