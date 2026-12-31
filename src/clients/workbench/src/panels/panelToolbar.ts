import { gatewayRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import { workspaceLabels } from '../../../web/src/components/workspace/workspaceOptions.js';
import { getActiveElement, isHTMLElement } from '../../upstream/src/vs/base/browser/dom.js';
import { AnchorAlignment } from '../../upstream/src/vs/base/browser/ui/contextview/contextview.js';
import { Disposable, DisposableStore, MutableDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { ThemeIcon } from '../../upstream/src/vs/base/common/themables.js';
import { CommandsRegistry } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { MenuId, MenuRegistry, MenuItemAction } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { IActionViewItemService } from '../../upstream/src/vs/platform/actions/browser/actionViewItemService.js';
import { MenuEntryActionViewItem } from '../../upstream/src/vs/platform/actions/browser/menuEntryActionViewItem.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { t } from '../../../shared/core/i18n/index.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import type { PanelToolbarControl } from '../../../web/src/components/panels/bottomPanel/PanelToolbar.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { createManagementTargetLifecycle, listManagementTargets, managementGateway, managementWorkspace,
  managementTargetDisplayName, onDidChangePanelManagementTarget, selectManagementTarget, type ManagementTarget } from '../workspace/managementTarget.js';
import { gatewayDiagnosticsWorkspaceScoped, gatewayServicePanels } from './gatewayServiceScope.js';
import { SearchDropdown } from '../controls/searchDropdown.js';
import './panelToolbar.css';

const changed = new Emitter<string>();
const products = new Map<string, { owner: object; controls: readonly PanelToolbarControl[] }>();

/** 产品公布当前动作；原生菜单在结构或状态变化时更新。 */
export function publishPanelToolbar(owner: object, viewId: string, controls: readonly PanelToolbarControl[]): void {
  products.set(viewId, { owner, controls }); changed.fire(viewId);
}
export function releasePanelToolbar(owner: object): void {
  for (const [viewId, product] of products) {
    if (product.owner === owner) { products.delete(viewId); changed.fire(viewId); }
  }
}
const selectTargetCommand = 'backyard.panel.selectTarget';
const selectWorkspaceCommand = 'backyard.panel.selectWorkspace';
// 原生窗口、插件等通道有明确来源，不为它们增加与当前内容无关的范围选择。
const workspaceScopeWhen = ContextKeyExpr.or(
  ...['terminal', 'backyard.browser', 'backyard.persistentTasks', 'backyard.mcp', gatewayServicePanels.runtime]
    .map(id => ContextKeyExpr.equals('activePanel', id)),
  ContextKeyExpr.and(ContextKeyExpr.equals('activePanel', gatewayServicePanels.diagnostics), gatewayDiagnosticsWorkspaceScoped),
  ContextKeyExpr.and(ContextKeyExpr.equals('activePanel', 'workbench.panel.output'),
    ContextKeyExpr.equals('backyardOutputWorkspaceScoped', true)),
);
const targetScopeWhen = ContextKeyExpr.or(workspaceScopeWhen, ContextKeyExpr.equals('activePanel', gatewayServicePanels.diagnostics),
  ContextKeyExpr.equals('activePanel', gatewayServicePanels.channels));

/** 鼠标和键盘均由原生动作运行器执行，触发按钮同时是菜单锚点。 */
class ScopeActionViewItem extends MenuEntryActionViewItem {
  onLabelRendered?: (label: HTMLElement) => void;

  override onClick(event: MouseEvent): Promise<void> {
    if (this.action.enabled) this.focus();
    return super.onClick(event);
  }

  protected override updateLabel(): void {
    super.updateLabel();
    if (!this.label) return;
    this.label.classList.add('backyard-panel-scope');
    this.label.dataset.scopeCommand = this.action.id;
    this.label.setAttribute('aria-haspopup', 'listbox');
    this.label.setAttribute('aria-expanded', 'false');
    const icon = document.createElement('span');
    icon.className = `scope-icon codicon codicon-${this.action.id === selectTargetCommand ? 'remote' : this.action.id.endsWith('.product.terminal') ? 'terminal' : 'folder'}`;
    const text = document.createElement('span'); text.className = 'scope-label'; text.textContent = this.action.label;
    const arrow = document.createElement('span'); arrow.className = 'codicon codicon-chevron-down';
    this.label.replaceChildren(icon, text, arrow);
    this.onLabelRendered?.(this.label);
  }
}

/** 面板范围走 PanelTitle，产品走各自 ViewTitle；选择器与分体按钮由原版菜单工厂生成。 */
class PanelToolbar extends Disposable {
  private readonly scopeMenu = this._register(new DisposableStore());
  private readonly scopePicker = this._register(new MutableDisposable<DisposableStore>());
  private readonly scopeDropdown: SearchDropdown;
  private readonly productDropdown: SearchDropdown;
  private productDropdownOwner?: { viewId: string; controlId: string };
  private readonly productMenus = new Map<string, { owner: object; signature: string; menu: DisposableStore }>();
  private scopeSignature = '';
  constructor(
    @ILayoutService layout: ILayoutService,
    @INotificationService private readonly notifications: INotificationService,
    @IActionViewItemService private readonly actionViews: IActionViewItemService,
  ) {
    super();
    this.scopeDropdown = this._register(new SearchDropdown(layout));
    this.productDropdown = this._register(new SearchDropdown(layout));
    this._register(changed.event(viewId => this.updateProduct(viewId)));
    this._register({ dispose: () => { for (const item of this.productMenus.values()) item.menu.dispose(); this.productMenus.clear(); } });
    this._register(onDidChangePanelManagementTarget(() => this.updateScope()));
    this._register({ dispose: workspaceContext.subscribe(() => this.updateScope()) });
    for (const id of [selectTargetCommand, selectWorkspaceCommand]) {
      this._register(actionViews.register(MenuId.PanelTitle, id,
        (action, options, instantiation) => action instanceof MenuItemAction ? instantiation.createInstance(ScopeActionViewItem, action, options) : undefined));
      this._register(CommandsRegistry.registerCommand(id, () => this.openScopePicker(id)));
    }
    const targetCommand = { id: selectTargetCommand,
      title: { value: t('workbench.panel.selectTarget'), original: actionTitles['workbench.panel.selectTarget'] } };
    this._register(MenuRegistry.addCommand(targetCommand));
    this._register(MenuRegistry.appendMenuItem(MenuId.CommandPalette, { command: targetCommand }));
    this.updateScope();
    for (const viewId of products.keys()) this.updateProduct(viewId);
  }

  private async openScopePicker(id: string): Promise<void> {
    const focused = getActiveElement();
    const anchor = isHTMLElement(focused) && focused.dataset.scopeCommand === id ? focused : undefined;
    if (anchor?.getAttribute('aria-expanded') === 'true') {
      this.scopeDropdown.close();
      return;
    }
    const lifetime = createManagementTargetLifecycle(t('workbench.managementTarget.accessChanged'));
    const picker = this.scopePicker.value = new DisposableStore();
    picker.add(lifetime);
    const release = () => { if (this.scopePicker.value === picker) this.scopePicker.clear(); };
    let shown = false;
    try {
      const target = managementGateway('panel');
      const choices = id === selectTargetCommand
        ? await this.targetChoices(target, lifetime.signal)
        : this.workspaceChoices(target);
      if (picker.isDisposed || anchor && (!anchor.isConnected || getActiveElement() !== anchor)) return;
      lifetime.check();
      const targetPicker = id === selectTargetCommand;
      picker.add(lifetime.token.onCancellationRequested(() => this.scopeDropdown.close()));
      this.scopeDropdown.toggle(anchor ?? { x: window.innerWidth / 2, y: 40 }, {
        label: t(targetPicker ? 'workbench.panel.selectTarget' : 'workbench.panel.selectWorkspace'),
        searchLabel: t(targetPicker ? 'workbench.managementTarget.search' : 'workbench.workspace.search'),
        align: AnchorAlignment.RIGHT, items: choices,
        selected: choices.find(choice => choice.checked)?.id,
        onHide: didSelect => { if (!didSelect) release(); },
        onSelect: choice => {
          try { lifetime.check(); choice.select(); }
          catch (error) { this.notifications.error(error); }
          finally { release(); }
        },
      });
      shown = true;
    } catch (error) {
      if (!picker.isDisposed) throw error;
    } finally {
      if (!shown && this.scopePicker.value === picker) {
        anchor?.setAttribute('aria-expanded', 'false');
        release();
      }
    }
  }

  private async targetChoices(current: ManagementTarget, signal: AbortSignal) {
    const targets = await listManagementTargets(signal);
    if (!targets.length) throw new Error(t('gateway.connections.invalidDirectory'));
    return targets.map(target => ({
      id: gatewayRequestKey(target),
      label: managementTargetDisplayName(target), description: target.connection_error ?? target.gateway_connection_id,
      checked: sameTarget(target, current),
      select: () => selectManagementTarget('panel', target),
    }));
  }

  private workspaceChoices(target: ManagementTarget) {
    const items = workspaceContext.getSnapshot().workspaces.filter(item => item.gateway_id === target.gateway_id);
    if (!items.length) throw new Error(t('plugins.noWorkspaces'));
    let selected: string | undefined;
    try { selected = managementWorkspace('panel', target).workspace_id; } catch { /* 允许替换已移除的工作区。 */ }
    const label = workspaceLabels(items);
    return items.map(item => ({
      id: item.workspace_id, label: label(item),
      checked: selected === item.workspace_id,
      select: () => {
        if (!sameTarget(managementGateway('panel'), target)) throw new Error(t('workbench.panel.ownerChanged'));
        managementWorkspace('panel', target, item.workspace_id);
      },
    }));
  }

  private updateScope(): void {
    const snapshot = workspaceContext.getSnapshot();
    if (!snapshot.gatewayId) return;
    const target = managementGateway('panel');
    let workspace;
    try { workspace = managementWorkspace('panel', target); } catch { /* 内容区显示范围错误，标题保留选择入口。 */ }
    const targetLabel = managementTargetDisplayName(target);
    const items = snapshot.workspaces.filter(item => item.gateway_id === target.gateway_id);
    const workspaceLabel = workspace ? workspaceLabels(items)(workspace) : t('workbench.panel.workspace');
    const available = items.length > 0;
    const signature = JSON.stringify([target, workspace?.workspace_id, workspaceLabel, available]);
    if (signature === this.scopeSignature) return;
    this.scopeDropdown.close();
    this.scopeSignature = signature; this.scopeMenu.clear();
    this.scopeMenu.add(MenuRegistry.appendMenuItem(MenuId.PanelTitle, {
      command: { id: selectTargetCommand, title: targetLabel,
        tooltip: `${t('workbench.panel.selectTarget')} · ${targetLabel}` }, when: targetScopeWhen, group: 'navigation', order: -2,
    }));
    this.scopeMenu.add(MenuRegistry.appendMenuItem(MenuId.PanelTitle, {
      command: { id: selectWorkspaceCommand, title: workspaceLabel,
        tooltip: `${t('workbench.panel.selectWorkspace')} · ${workspaceLabel}\n${workspace?.workspace_id ?? ''}`,
        precondition: available ? undefined : ContextKeyExpr.false() }, when: workspaceScopeWhen, group: 'navigation', order: -1,
    }));
  }

  private updateProduct(viewId: string): void {
    const current = products.get(viewId);
    // 搜索选项在弹出时从原产品读取；运行状态更新不重建未变化的原生按钮。
    const signature = JSON.stringify(current?.controls.map(control => control.kind === 'select' && control.search
      ? [control.id, control.label, control.primary, control.disabled]
      : control));
    const previous = this.productMenus.get(viewId);
    if (current && previous?.owner === current.owner && signature === previous.signature) return;
    const open = this.productDropdownOwner;
    if (open?.viewId === viewId && (current?.owner !== previous?.owner || !current?.controls.some(control =>
      control.id === open.controlId && control.kind === 'select' && control.search && !control.disabled))) {
      this.productDropdown.close();
    }
    previous?.menu.dispose(); this.productMenus.delete(viewId);
    if (!current) return;
    const productMenu = new DisposableStore();
    this.productMenus.set(viewId, { owner: current.owner, signature, menu: productMenu });
    for (const [index, control] of current.controls.entries()) {
      const id = `${viewId}.product.${control.id}`;
      const activeControl = () => { const latest = products.get(viewId); return latest?.owner === current.owner ? latest.controls.find(item => item.id === control.id) : undefined; };
      const group = control.primary ? 'navigation' : '2_product_' + (control.group ?? 0);
      const when = ContextKeyExpr.equals('view', viewId);
      if (control.kind === 'select' && control.search) {
        productMenu.add(this.actionViews.register(MenuId.ViewTitle, id,
          (action, options, instantiation) => {
            if (!(action instanceof MenuItemAction)) return undefined;
            const item = instantiation.createInstance(ScopeActionViewItem, action, options);
            item.onLabelRendered = label => queueMicrotask(() => {
              // 原工具栏先渲染动作，再把按钮插入 DOM。
              if (label.isConnected && this.productDropdownOwner?.viewId === viewId && this.productDropdownOwner.controlId === control.id) {
                this.productDropdown.replaceAnchor(label);
              }
            });
            return item;
          }));
        productMenu.add(CommandsRegistry.registerCommand(id, () => {
          const focused = getActiveElement();
          const latest = activeControl();
          if (latest?.kind !== 'select' || latest.disabled || !latest.search ||
            !isHTMLElement(focused) || focused.dataset.scopeCommand !== id) return;
          const items = latest.options.map(option => ({ id: option.value, label: option.label }));
          const fixed = latest.search.fixed?.map(option => ({ id: option.value, label: option.label }));
          this.productDropdown.toggle(focused, {
            label: latest.label, searchLabel: latest.search.label, align: AnchorAlignment.RIGHT, items, fixed, selected: latest.value,
            onHide: () => { this.productDropdownOwner = undefined; },
            onSelect: ({ id: value }) => {
              const owner = activeControl();
              if (owner?.kind === 'select' && !owner.disabled &&
                (owner.options.some(option => option.value === value) || owner.search?.fixed?.some(option => option.value === value))) {
                owner.onChange(value);
              }
            },
          });
          if (focused.getAttribute('aria-expanded') === 'true') this.productDropdownOwner = { viewId, controlId: control.id };
        }));
        productMenu.add(MenuRegistry.appendMenuItem(MenuId.ViewTitle, {
          command: { id, title: control.label, precondition: control.disabled ? ContextKeyExpr.false() : undefined },
          when, group, order: index,
        }));
      } else if (control.kind === 'select' || control.alternatives?.length) {
        const submenu = MenuId.for(`${id}.choices`);
        productMenu.add(MenuRegistry.appendMenuItem(MenuId.ViewTitle, {
          submenu, title: control.label, isSelection: control.kind === 'select',
          isSplitButton: control.kind === 'action' ? true : undefined,
          when, group, order: index,
        }));
        const options = control.kind === 'select' ? control.options : [{ label: control.label }, ...control.alternatives!];
        options.forEach((option, optionIndex) => {
          // 同一主动作切换单按钮和分体按钮时保持命令 ID，原生工具栏更新前的点击也交给当前面板。
          const optionId = control.kind === 'action' && optionIndex === 0
            ? id : `${id}.${'value' in option ? encodeURIComponent(option.value) : optionIndex}`;
          productMenu.add(CommandsRegistry.registerCommand(optionId, () => {
            const latest = activeControl();
            if (!latest || latest.disabled) return;
            if (latest.kind === 'select' && 'value' in option) return latest.onChange(option.value);
            if (latest.kind === 'action') return optionIndex === 0 ? latest.run() : latest.alternatives?.[optionIndex - 1]?.run();
          }));
          productMenu.add(MenuRegistry.appendMenuItem(submenu, { command: {
            id: optionId, title: option.label, icon: control.kind === 'action' && optionIndex === 0 ? ThemeIcon.fromId(control.icon ?? 'add') : undefined,
            precondition: control.disabled ? ContextKeyExpr.false() : undefined,
            toggled: control.kind === 'select' && 'value' in option ? { condition: option.value === control.value ? ContextKeyExpr.true() : ContextKeyExpr.false() } : undefined,
          }, group: 'navigation', order: optionIndex }));
        });
      } else {
        productMenu.add(CommandsRegistry.registerCommand(id, () => { const latest = activeControl(); if (latest?.kind === 'action' && !latest.disabled) return latest.run(); }));
        productMenu.add(MenuRegistry.appendMenuItem(MenuId.ViewTitle, {
          command: { id, title: control.label, tooltip: control.tooltip,
            toggled: control.checked === undefined ? undefined : { condition: control.checked ? ContextKeyExpr.true() : ContextKeyExpr.false() }, icon: ThemeIcon.fromId(control.icon ?? 'gear'), precondition: control.disabled ? ContextKeyExpr.false() : undefined },
          when, group, order: index,
        }));
      }
    }
  }
}

function sameTarget(left: ManagementTarget, right: ManagementTarget): boolean {
  return left.gateway_id === right.gateway_id && left.gateway_connection_id === right.gateway_connection_id;
}

registerWorkbenchContribution2('backyard.panelToolbar', PanelToolbar, WorkbenchPhase.AfterRestored);
