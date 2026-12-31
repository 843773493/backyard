import { createRoot, type Root } from 'react-dom/client';
import type { ReactNode } from 'react';
import { OverlayRootContext } from '../../../web/src/components/overlays/OverlayRootContext.js';
import AppErrorBoundary from '../../../web/src/components/shell/AppErrorBoundary.js';
import { ComposerDiagnosticsContext } from '../../../web/src/components/composer/ComposerDiagnosticsContext.js';
import { SearchDropdownContext, type SearchDropdownChoice, type SearchDropdownOptions } from '../../../web/src/components/overlays/SearchDropdownField.js';
import { getShadowRoot } from '../../upstream/src/vs/base/browser/dom.js';
import { Gesture } from '../../upstream/src/vs/base/browser/touch.js';
import { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { SearchDropdown } from '../controls/searchDropdown.js';
import searchMenuStyle from '../controls/searchDropdown.css?text';
import searchInputStyle from '../../upstream/src/vs/base/browser/ui/inputbox/inputBox.css?text';
import contextViewStyle from '../../upstream/src/vs/base/browser/ui/contextview/contextview.css?text';
import feedbackStyle from '../../../web/src/components/feedback/feedback.css?text';
import actionButton from '@backyard/ui/action-button.css?text';
import baseStyle from './surface.css?text';
import themeStyle from '../../../web/src/styles/foundation/theme.css?text';
import codiconStyle from '../../node_modules/@vscode/codicons/dist/codicon.css?text';

/** 每个编辑器实例拥有自己的 React 根和浮层，业务样式不会进入原版工作台。 */
export class ReactSurface {
  private readonly root: Root;
  private readonly overlay: HTMLElement;
  private readonly host: HTMLElement;
  private readonly touchExclusion: ReturnType<typeof Gesture.ignoreTarget>;
  readonly content: HTMLElement;
  private readonly sheets = new WeakMap<Document, CSSStyleSheet>();
  private readonly dropdown: SearchDropdown;

  constructor(container: HTMLElement, private readonly styles: readonly string[],
    private readonly onDiagnostic: ((message: string) => void) | undefined,
    @ILayoutService layout: Pick<ILayoutService, 'getContainer' | 'onDidLayoutContainer' | '_serviceBrand'>) {
    if (!layout) throw new Error('ReactSurface 缺少工作台布局服务');
    this.dropdown = new SearchDropdown(layout);
    const document = container.ownerDocument;
    this.host = document.createElement('div');
    this.overlay = document.createElement('div');
    this.host.className = 'backyard-react-surface';
    this.host.style.cssText = 'display:block;position:relative;min-width:0;height:100%';
    // 上游工作台根节点会取消 wheel 默认行为；React 产品区域使用浏览器原生滚动。
    this.host.addEventListener('wheel', event => event.stopPropagation(), { passive: true });
    // 面板容器将触摸转换为工作台手势并取消原生 click，React 子树自行处理触屏。
    this.touchExclusion = Gesture.ignoreTarget(this.host);
    const shadow = this.host.attachShadow({ mode: 'open' });
    const mount = document.createElement('div');
    this.content = mount;
    mount.className = 'react-session-content';
    this.overlay.className = 'react-session-overlays';
    shadow.append(mount, this.overlay);
    this.attach(container);
    this.root = createRoot(mount);
  }

  private style(shadow: ShadowRoot): void {
    const document = shadow.ownerDocument;
    let sheet = this.sheets.get(document);
    if (!sheet) {
      sheet = new document.defaultView!.CSSStyleSheet();
      // 构造样式表归所属文档。字体由工作台注册，ShadowRoot 只复用图标类。
      sheet.replaceSync([themeStyle.replaceAll(':root', ':host'), baseStyle, feedbackStyle, actionButton,
        codiconStyle.slice(codiconStyle.indexOf('.codicon')), ...this.styles,
        contextViewStyle, searchInputStyle, searchMenuStyle].join('\n'));
      this.sheets.set(document, sheet);
    }
    shadow.adoptedStyleSheets = [sheet];
  }

  attach(container: HTMLElement): void {
    this.dropdown.close();
    container.replaceChildren(this.host);
    this.style(this.host.shadowRoot!);
  }

  portalMount(container: HTMLElement): HTMLElement {
    const document = container.ownerDocument;
    const host = document.createElement('div');
    host.className = 'backyard-portal-surface';
    host.style.height = '100%';
    host.addEventListener('wheel', event => event.stopPropagation(), { passive: true });
    const shadow = host.attachShadow({ mode: 'open' });
    const mount = document.createElement('div');
    mount.className = 'react-session-content';
    shadow.append(mount);
    container.replaceChildren(host);
    this.style(shadow);
    return mount;
  }

  readonly openSearchDropdown = <T extends SearchDropdownChoice>(anchor: HTMLButtonElement, options: SearchDropdownOptions<T>) => {
    // 原生模态框位于浏览器顶层，浮层随触发按钮留在同一个模态框。
    const dialog = anchor.closest('dialog') ?? getShadowRoot(anchor)?.host.closest('dialog');
    this.dropdown.toggle(anchor, { ...options, container: dialog ?? undefined });
    return () => this.dropdown.close(anchor);
  };

  render(children: ReactNode): void {
    this.root.render(<ComposerDiagnosticsContext.Provider value={this.onDiagnostic ?? console.error}>
      <AppErrorBoundary onDiagnostic={this.onDiagnostic}>
        <OverlayRootContext.Provider value={this.overlay}>
          <SearchDropdownContext.Provider value={this.openSearchDropdown}>{children}</SearchDropdownContext.Provider>
        </OverlayRootContext.Provider>
      </AppErrorBoundary>
    </ComposerDiagnosticsContext.Provider>);
  }

  focus(selector: string): boolean {
    const element = this.host.shadowRoot?.querySelector<HTMLElement>(selector);
    element?.focus();
    return Boolean(element && this.host.shadowRoot?.activeElement === element);
  }

  dispose(): void { this.root.unmount(); this.dropdown.dispose(); this.touchExclusion.dispose(); this.host.remove(); }
}
