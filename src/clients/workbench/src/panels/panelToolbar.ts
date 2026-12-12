import { getActiveElement, isHTMLElement } from '../../upstream/src/vs/base/browser/dom.js';
import { AnchorAlignment } from '../../upstream/src/vs/base/browser/ui/contextview/contextview.js';
import { toAction } from '../../upstream/src/vs/base/common/actions.js';
import { Disposable, DisposableStore, MutableDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { ThemeIcon } from '../../upstream/src/vs/base/common/themables.js';
import { CommandsRegistry } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { MenuId, MenuRegistry, MenuItemAction } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { IActionViewItemService } from '../../upstream/src/vs/platform/actions/browser/actionViewItemService.js';
import { MenuEntryActionViewItem } from '../../upstream/src/vs/platform/actions/browser/menuEntryActionViewItem.js';
import { ContextKeyExpr } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IContextMenuService, IContextViewService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { t } from '../../../shared/core/i18n/index.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import type { PanelToolbarControl } from '../../../web/src/components/panels/bottomPanel/PanelToolbar.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { createManagementTargetLifecycle, listManagementTargets, managementGateway, managementWorkspace,
  managementTargetDisplayName, onDidChangePanelManagementTarget, selectManagementTarget, type ManagementTarget } from '../workspace/managementTarget.js';
import { gatewayDiagnosticsWorkspaceScoped, gatewayServicePanels } from './gatewayServiceScope.js';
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
const selectTargetCommand = 'boxteam.panel.selectTarget';
const selectWorkspaceCommand = 'boxteam.panel.selectWorkspace';
// 原生窗口、插件等通道有明确来源，不为它们增加与当前内容无关的范围选择。
const workspaceScopeWhen = ContextKeyExpr.or(
  ...['terminal', 'boxteam.browser', 'boxteam.persistentTasks', 'boxteam.mcp', gatewayServicePanels.runtime]
    .map(id => ContextKeyExpr.equals('activePanel', id)),
  ContextKeyExpr.and(ContextKeyExpr.equals('activePanel', gatewayServicePanels.diagnostics), gatewayDiagnosticsWorkspaceScoped),
  ContextKeyExpr.and(ContextKeyExpr.equals('activePanel', 'workbench.panel.output'),
    ContextKeyExpr.equals('boxteamOutputWorkspaceScoped', true)),
);
const targetScopeWhen = ContextKeyExpr.or(workspaceScopeWhen, ContextKeyExpr.equals('activePanel', gatewayServicePanels.diagnostics));

/** 鼠标和键盘均由原生动作运行器执行，触发按钮同时是菜单锚点。 */
class ScopeActionViewItem extends MenuEntryActionViewItem {
  override onClick(event: MouseEvent): Promise<void> {
    if (this.action.enabled) this.focus();
    return super.onClick(event);
  }

  protected override updateLabel(): void {
    super.updateLabel();
    if (!this.label) return;
    this.label.classList.add('boxteam-panel-scope');
    this.label.dataset.scopeCommand = this.action.id;
    this.label.setAttribute('aria-haspopup', 'menu');
    this.label.setAttribute('aria-expanded', 'false');
    const icon = document.createElement('span');
    icon.className = `scope-icon codicon codicon-${this.action.id === selectWorkspaceCommand ? 'folder' : 'remote'}`;
    const text = document.createElement('span'); text.className = 'scope-label'; text.textContent = this.action.label;
    const arrow = document.createElement('span'); arrow.className = 'codicon codicon-chevron-down';
    this.label.replaceChildren(icon, text, arrow);
  }
}

/** 面板范围走 PanelTitle，产品走各自 ViewTitle；选择器与分体按钮由原版菜单工厂生成。 */
class PanelToolbar extends Disposable {
  private readonly scopeMenu = this._register(new DisposableStore());
  private readonly scopePicker = this._register(new MutableDisposable<DisposableStore>());
  private readonly productMenus = new Map<string, { owner: object; signature: string; menu: DisposableStore }>();
  private scopeSignature = '';
  constructor(
    @IContextMenuService private readonly menus: IContextMenuService,
    @IContextViewService private readonly contextView: IContextViewService,
    @IActionViewItemService actionViews: IActionViewItemService,
  ) {
    super();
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
      this.contextView.hideContextView(true);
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
      const actions = choices.map(choice => {
        const label = choices.some(other => other !== choice && other.label === choice.label)
          ? `${choice.label} · ${choice.detail}` : choice.label;
        return toAction({
          id, label: label.replaceAll('&', '&&'), checked: choice.checked,
          run: () => {
            if (picker.isDisposed) return;
            try { lifetime.check(); choice.select(); } finally { release(); }
          },
        });
      });
      anchor?.setAttribute('aria-expanded', 'true');
      const closeOnCancel = picker.add(lifetime.token.onCancellationRequested(() => this.contextView.hideContextView(true)));
      const selected = actions.findIndex(action => action.checked);
      this.menus.showContextMenu({
        getAnchor: () => anchor ?? { x: window.innerWidth / 2, y: 40 },
        getActions: () => actions,
        autoSelectItem: selected < 0 ? true : selected,
        anchorAlignment: AnchorAlignment.RIGHT,
        getCheckedActionsRepresentation: () => 'radio',
        onHide: didCancel => {
          closeOnCancel.dispose();
          anchor?.setAttribute('aria-expanded', 'false');
          // 系统菜单可能在窗口回焦后才执行选中项，由选项释放访问范围。
          if (didCancel) release();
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
      label: managementTargetDisplayName(target), detail: target.gateway_connection_id ?? target.gateway_id,
      checked: sameTarget(target, current),
      select: () => selectManagementTarget('panel', target),
    }));
  }

  private workspaceChoices(target: ManagementTarget) {
    const items = workspaceContext.getSnapshot().workspaces.filter(item => item.gateway_id === target.gateway_id);
    if (!items.length) throw new Error(t('plugins.noWorkspaces'));
    let selected: string | undefined;
    try { selected = managementWorkspace('panel', target).workspace_id; } catch { /* 允许替换已移除的工作区。 */ }
    return items.map(item => ({
      label: item.name, detail: item.workspace_id, checked: selected === item.workspace_id,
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
    const targetLabel = managementTargetDisplayName(target), workspaceLabel = workspace?.name ?? t('workbench.panel.workspace');
    const available = snapshot.workspaces.some(item => item.gateway_id === target.gateway_id);
    const signature = JSON.stringify([target, workspace?.workspace_id, workspaceLabel, available]);
    if (signature === this.scopeSignature) return;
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
    // 函数由原产品持有；只有菜单结构／状态变化才重建原生动作。
    const signature = JSON.stringify(current?.controls);
    const previous = this.productMenus.get(viewId);
    if (current && previous?.owner === current.owner && signature === previous.signature) return;
    previous?.menu.dispose(); this.productMenus.delete(viewId);
    if (!current) return;
    const productMenu = new DisposableStore();
    this.productMenus.set(viewId, { owner: current.owner, signature, menu: productMenu });
    for (const [index, control] of current.controls.entries()) {
      const id = `${viewId}.product.${control.id}`;
      const activeControl = () => { const latest = products.get(viewId); return latest?.owner === current.owner ? latest.controls.find(item => item.id === control.id) : undefined; };
      const group = control.primary ? 'navigation' : '2_product';
      const when = ContextKeyExpr.equals('view', viewId);
      if (control.kind === 'select' || control.alternatives?.length) {
        const submenu = MenuId.for(`${id}.choices`);
        productMenu.add(MenuRegistry.appendMenuItem(MenuId.ViewTitle, {
          submenu, title: control.label, isSelection: control.kind === 'select',
          isSplitButton: control.kind === 'action' ? true : undefined,
          when, group, order: index,
        }));
        const options = control.kind === 'select' ? control.options : [{ label: control.label }, ...control.alternatives!];
        options.forEach((option, optionIndex) => {
          const optionId = `${id}.${'value' in option ? encodeURIComponent(option.value) : optionIndex}`;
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
          command: { id, title: control.label, tooltip: control.tooltip, icon: ThemeIcon.fromId(control.icon ?? 'gear'), precondition: control.disabled ? ContextKeyExpr.false() : undefined },
          when, group, order: index,
        }));
      }
    }
  }
}

function sameTarget(left: ManagementTarget, right: ManagementTarget): boolean {
  return left.gateway_id === right.gateway_id && left.gateway_connection_id === right.gateway_connection_id;
}

registerWorkbenchContribution2('boxteam.panelToolbar', PanelToolbar, WorkbenchPhase.AfterRestored);
