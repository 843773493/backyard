import { append, $ } from '../../upstream/src/vs/base/browser/dom.js';
import type { IContextMenuDelegate } from '../../upstream/src/vs/base/browser/contextmenu.js';
import { getDefaultHoverDelegate } from '../../upstream/src/vs/base/browser/ui/hover/hoverDelegateFactory.js';
import { ActionBar } from '../../upstream/src/vs/base/browser/ui/actionbar/actionbar.js';
import { Button } from '../../upstream/src/vs/base/browser/ui/button/button.js';
import { InputBox } from '../../upstream/src/vs/base/browser/ui/inputbox/inputBox.js';
import type { IListRenderer } from '../../upstream/src/vs/base/browser/ui/list/list.js';
import { Separator, toAction, type IAction } from '../../upstream/src/vs/base/common/actions.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { DisposableStore } from '../../upstream/src/vs/base/common/lifecycle.js';
import { ThemeIcon } from '../../upstream/src/vs/base/common/themables.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { IContextKeyService } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IKeybindingService } from '../../upstream/src/vs/platform/keybinding/common/keybinding.js';
import { WorkbenchList } from '../../upstream/src/vs/platform/list/browser/listService.js';
import { IOpenerService } from '../../upstream/src/vs/platform/opener/common/opener.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { defaultButtonStyles, defaultInputBoxStyles } from '../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { ViewPane, ViewPaneShowActions, type IViewPaneOptions } from '../../upstream/src/vs/workbench/browser/parts/views/viewPane.js';
import { IViewDescriptorService } from '../../upstream/src/vs/workbench/common/views.js';
import { t } from '../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, gatewayWorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import { browserViewKey, readBrowserView, updateBrowserView } from '../../../web/src/state/browserViewStore.js';
import type { NodeDebugConfigurationDTO, NodeDebugRunReferenceDTO } from '../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { gateway } from '../workspace/agentApi.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { IDebugService } from '../../upstream/src/vs/workbench/contrib/debug/common/debug.js';
import type { DebugTarget, PluginDebugConfiguration } from './adapter.js';
import { breakpointSelectionLabel, onBreakpointSelectionChanged, workspaceBreakpointConfiguration } from './breakpoints.js';
import './configurationPane.css';

export const CONFIGURATION_VIEW_ID = 'boxteam.debug.configurations';
export const CONFIGURATION_ACTION = 'boxteam.debug.workspaceConfigurationAction';
export const workspaceConfigurations = '/api/v1/debug/node/workspace/configurations';
export type ConfigurationAction = 'create' | 'edit' | 'copy' | 'delete' | 'start' | 'attach' | 'restart' | 'breakpoints';

interface Row {
  owner: DebugTarget;
  configuration: NodeDebugConfigurationDTO;
  run?: NodeDebugRunReferenceDTO;
}

export async function listWorkspaceConfigurations(owner: DebugTarget, signal?: AbortSignal) {
  const [configurations, runs] = await Promise.all([
    gateway.request<NodeDebugConfigurationDTO[]>(workspaceConfigurations, { signal }, owner.workspaceKey),
    gateway.request<NodeDebugRunReferenceDTO[]>('/api/v1/debug/node/runs', { signal }, owner.workspaceKey),
  ]);
  return { configurations, runs: new Map(runs.filter(run => run.status === 'paused' || run.status === 'running')
    .map(run => [run.configuration_id, run])) };
}

export async function pickDebugWorkspace(quick: IQuickInputService, activeKey?: string) {
  const { workspaces, gatewayId, activeId } = await workspaceContext.ensureReady();
  const options = workspaces.map(workspace => {
    const workspaceKey = gatewayWorkspaceKey(workspace);
    return { owner: { ...gatewayWorkspaceOwner(workspace), workspaceKey, title: workspace.name },
      label: workspace.name, description: workspace.gateway_id === gatewayId ? t('workbench.debug.localGateway')
        : workspace.remote_gateways.find(remote => remote.gateway_id === workspace.gateway_id)?.name ?? workspace.connection_kind };
  });
  const activeItem = options.find(option => option.owner.workspaceKey === (activeKey ?? activeId));
  return (await quick.pick(options, { title: t('workbench.debug.chooseWorkspace'), matchOnDescription: true, activeItem }))?.owner;
}

interface Template { name: HTMLElement; status: HTMLElement; bar: ActionBar; lifetime: DisposableStore }

export class DebugConfigurationPane extends ViewPane {
  private owner?: DebugTarget;
  private rows: Row[] = [];
  private list?: WorkbenchList<Row>;
  private root?: HTMLElement;
  private workspaceButton?: Button;
  private filter?: InputBox;
  private status?: HTMLElement;
  private breakpointStatus?: HTMLElement;
  private request?: AbortController;
  private pending = false;
  private busy = false;
  private failure = '';
  private listNode?: HTMLElement;
  private width?: number;

  constructor(options: IViewPaneOptions,
    @IKeybindingService keybindings: IKeybindingService,
    @IContextMenuService private readonly menus: IContextMenuService,
    @IConfigurationService configuration: IConfigurationService,
    @IContextKeyService contexts: IContextKeyService,
    @IViewDescriptorService views: IViewDescriptorService,
    @IInstantiationService private readonly instantiation: IInstantiationService,
    @IOpenerService opener: IOpenerService,
    @IThemeService themes: IThemeService,
    @IHoverService private readonly hover: IHoverService,
    @IQuickInputService private readonly quick: IQuickInputService,
    @ICommandService private readonly commands: ICommandService,
    @IDebugService debug: IDebugService,
  ) {
    super({ ...options, showActions: ViewPaneShowActions.Always }, keybindings, menus, configuration, contexts, views, instantiation, opener, themes, hover);
    this._register(this.onDidChangeBodyVisibility(visible => {
      if (visible) void this.refresh();
      else { this.request?.abort(); this.request = undefined; }
    }));
    this._register(debug.onDidEndSession(({ session, restart }) => {
      const run = (session.configuration as Partial<PluginDebugConfiguration>).pluginDebug;
      if (!restart && !this.busy && run && run.owner.workspaceKey === this.owner?.workspaceKey) void this.refresh();
    }));
    this._register(onBreakpointSelectionChanged(() => {
      this.renderBreakpointStatus();
      if (this.adoptBreakpointConfiguration()) this.renderRows();
    }));
    this._register({ dispose: () => this.request?.abort() });
  }

  protected override renderBody(container: HTMLElement): void {
    super.renderBody(container);
    this.root = container;
    container.classList.add('boxteam-debug-configurations');
    const tools = append(container, $('.debug-config-tools'));
    this.workspaceButton = this._register(new Button(tools, { ...defaultButtonStyles, secondary: true }));
    this.workspaceButton.element.classList.add('debug-config-workspace');
    this.workspaceButton.element.setAttribute('aria-haspopup', 'listbox');
    this._register(this.workspaceButton.onDidClick(() => void this.changeWorkspace()));
    const searchLabel = t('workbench.debug.searchConfigurations');
    this.filter = this._register(new InputBox(tools, undefined, { inputBoxStyles: defaultInputBoxStyles, placeholder: searchLabel, ariaLabel: searchLabel }));
    this._register(this.filter.onDidChange(() => this.renderRows(false)));
    this.status = append(container, $('.debug-config-status'));
    this.status.setAttribute('role', 'status');
    const listNode = this.listNode = append(container, $('.debug-config-list'));
    this.breakpointStatus = append(container, $('.debug-config-focus'));
    this.breakpointStatus.setAttribute('role', 'status');
    this.list = this._register(this.instantiation.createInstance(WorkbenchList<Row>, 'BoxTeamDebugConfigurations', listNode,
      { getHeight: () => 26, getTemplateId: () => 'configuration' }, [this.renderer()], {
        identityProvider: { getId: row => row.configuration.configuration_id },
        accessibilityProvider: { getWidgetAriaLabel: () => t('workbench.debug.workspace'),
          getAriaLabel: row => [row.configuration.name, row.configuration.script_path, this.runLabel(row)].filter(Boolean).join(', ') },
        keyboardNavigationLabelProvider: { getKeyboardNavigationLabel: row => row.configuration.name },
        multipleSelectionSupport: false,
      }));
    this._register(this.list.onContextMenu(event => { if (event.element) this.rowMenu(event.element, event.anchor); }));
    this._register(this.list.onDidOpen(event => {
      if (event.element && (event.browserEvent?.type === 'keydown' || event.browserEvent?.type === 'dblclick')
        && !(event.browserEvent?.target instanceof Element && event.browserEvent.target.closest('.monaco-action-bar'))) {
        void this.perform(event.element.run ? 'attach' : 'start', event.element);
      }
    }));
    this.renderRows();
    this.renderBreakpointStatus();
    if (this.isBodyVisible() && !this.request) void this.refresh();
  }

  override focus(): void { super.focus(); this.filter?.focus(); }

  protected override layoutBody(height: number, width: number): void {
    super.layoutBody(height, width);
    this.width = width;
    this.layoutList();
  }

  async refresh(): Promise<void> {
    if (!this.root || !this.isBodyVisible()) return;
    this.request?.abort();
    const request = this.request = new AbortController();
    this.pending = true;
    this.failure = '';
    this.renderStatus();
    try {
      const { gatewayId, workspaces, activeId } = await workspaceContext.ensureReady();
      if (request.signal.aborted) return;
      const stored = !this.owner && gatewayId ? await readBrowserView<string>(browserViewKey(gatewayId, 'debug.workspace')) : undefined;
      if (request.signal.aborted) return;
      const key = this.owner?.workspaceKey ?? stored ?? activeId;
      const target = workspaces.find(item => gatewayWorkspaceKey(item) === key)
        ?? (!this.owner && !stored ? workspaces[0] : undefined);
      if (!target) { this.owner = undefined; this.rows = []; return; }
      const owner = this.owner = { ...gatewayWorkspaceOwner(target), workspaceKey: gatewayWorkspaceKey(target), title: target.name };
      const { configurations, runs } = await listWorkspaceConfigurations(owner, request.signal);
      if (request.signal.aborted) return;
      this.rows = configurations.map(configuration => ({ configuration, owner, run: runs.get(configuration.configuration_id) }));
      this.adoptBreakpointConfiguration();
    } catch (error) {
      if (!request.signal.aborted) { this.failure = errorMessage(error); this.rows = []; }
    } finally {
      if (!request.signal.aborted) { this.pending = false; this.renderRows(); }
    }
  }

  async create(): Promise<void> { await this.perform('create'); }

  private async changeWorkspace(): Promise<void> {
    try {
      const owner = await pickDebugWorkspace(this.quick, this.owner?.workspaceKey);
      if (!owner) return;
      const gatewayId = workspaceContext.getSnapshot().gatewayId;
      // 先提交浏览器展示偏好，避免用户切换后立即刷新时回到默认工作区。
      if (gatewayId) await updateBrowserView<string>(browserViewKey(gatewayId, 'debug.workspace'), () => owner.workspaceKey);
      if (owner.workspaceKey === this.owner?.workspaceKey) return;
      this.owner = owner;
      this.rows = [];
      this.renderRows();
      await this.refresh();
    } catch (error) {
      this.failure = errorMessage(error);
      this.renderRows();
    }
  }

  private async perform(action: ConfigurationAction, row?: Row): Promise<void> {
    const owner = row?.owner ?? this.owner;
    if (!owner || this.busy || this.pending || owner.workspaceKey !== this.owner?.workspaceKey) return;
    this.busy = true;
    this.failure = '';
    this.renderStatus();
    try {
      const changed = await this.commands.executeCommand<boolean>(CONFIGURATION_ACTION, action, owner, row?.configuration, row?.run);
      if (changed && owner.workspaceKey === this.owner?.workspaceKey) await this.refresh();
    } catch (error) {
      if (owner.workspaceKey === this.owner?.workspaceKey) {
        await this.refresh();
        this.failure = errorMessage(error);
      }
    } finally {
      this.busy = false;
      this.renderStatus();
    }
  }

  private runLabel(row: Row): string {
    return row.run ? t(row.run.status === 'paused' ? 'workbench.debug.runPaused' : 'workbench.debug.runRunning') : '';
  }

  private action(row: Row, id: ConfigurationAction, label: string, icon?: ThemeIcon): IAction {
    return toAction({ id, label, class: icon && ThemeIcon.asClassName(icon), run: () => this.perform(id, row) });
  }

  private rowMenu(row: Row, anchor: ReturnType<IContextMenuDelegate['getAnchor']>): void {
    const action = (id: ConfigurationAction, label: Parameters<typeof t>[0]) => this.action(row, id, t(label));
    this.menus.showContextMenu({ getAnchor: () => anchor, getActions: () => [
      action(row.run ? 'attach' : 'start', row.run ? 'workbench.debug.attachExisting' : 'workbench.debug.launchOrAttach'),
      ...(row.run ? [action('restart', 'workbench.debug.restartRun')] : [action('attach', 'workbench.debug.attachExisting')]),
      action('breakpoints', 'workbench.debug.chooseBreakpoints'),
      new Separator(),
      action('edit', 'workbench.debug.editConfiguration'), action('copy', 'workbench.debug.copyConfiguration'),
      action('delete', 'workbench.debug.deleteConfiguration'),
    ] });
  }

  private renderer(): IListRenderer<Row, Template> {
    return {
      templateId: 'configuration',
      renderTemplate: container => {
        const item = append(container, $('.debug-config-row'));
        return { name: append(item, $('.debug-config-name')), status: append(item, $('.debug-config-run')),
          bar: new ActionBar(append(item, $('.debug-config-actions'))), lifetime: new DisposableStore() };
      },
      renderElement: (row, _index, item) => {
        item.lifetime.clear();
        item.name.textContent = row.configuration.name;
        item.status.textContent = this.runLabel(row);
        item.lifetime.add(this.hover.setupManagedHover(getDefaultHoverDelegate('mouse'), item.name,
          [row.configuration.name, row.configuration.script_path, this.runLabel(row)].filter(Boolean).join('\n')));
        item.bar.clear();
        item.bar.push([
          this.action(row, row.run ? 'attach' : 'start', t(row.run ? 'workbench.debug.attachExisting' : 'workbench.debug.launchOrAttach'),
            row.run ? Codicon.debugDisconnect : Codicon.debugStart),
          toAction({ id: 'menu', class: ThemeIcon.asClassName(Codicon.ellipsis),
            label: t('workbench.debug.configurationActions'), run: () => this.rowMenu(row, item.bar.domNode) }),
        ], { icon: true, label: false });
      },
      disposeElement: (_row, _index, item) => { item.lifetime.clear(); item.bar.clear(); },
      disposeTemplate: item => { item.lifetime.dispose(); item.bar.dispose(); },
    };
  }

  private renderRows(keepPosition = true): void {
    const { list } = this;
    if (!list) return;
    const query = this.filter?.value.trim().toLocaleLowerCase() ?? '';
    const rows = this.rows.filter(({ configuration }) => !query
      || [configuration.name, configuration.script_path].some(value => value?.toLocaleLowerCase().includes(query)));
    const focused = list.getFocusedElements()[0]?.configuration.configuration_id;
    const selected = list.getSelectedElements()[0]?.configuration.configuration_id;
    const scroll = keepPosition ? list.scrollTop : 0;
    list.splice(0, list.length, rows);
    const index = (id?: string) => rows.flatMap((row, i) => row.configuration.configuration_id === id ? [i] : []);
    list.setFocus(index(focused));
    list.setSelection(index(selected));
    list.scrollTop = scroll;
    this.renderStatus(rows.length);
  }

  private renderStatus(rowCount = this.list?.length): void {
    const { status, workspaceButton } = this;
    if (!status || !workspaceButton) return;
    workspaceButton.label = this.owner?.title ?? t('workbench.debug.chooseWorkspace');
    workspaceButton.setTitle(t('workbench.debug.chooseWorkspace'));
    workspaceButton.element.setAttribute('aria-label', t('workbench.debug.workspaceScope', workspaceButton.label));
    status.textContent = this.failure || (this.pending ? t('debug.panel.loading')
      : this.busy ? t('workbench.debug.configurationApplying')
      : !this.owner ? t('workbench.debug.chooseWorkspace')
      : rowCount ? '' : t(this.filter?.value.trim() ? 'workbench.debug.noMatchingConfigurations' : 'workbench.debug.noConfigurations'));
    status.classList.toggle('debug-config-error', Boolean(this.failure));
    status.hidden = !status.textContent;
    this.layoutList();
  }

  private adoptBreakpointConfiguration(): boolean {
    const snapshot = workspaceBreakpointConfiguration(this.owner?.workspaceKey);
    if (!snapshot) return false;
    const index = this.rows.findIndex(row => row.configuration.configuration_id === snapshot.configuration_id
      && (row.configuration.revision ?? 0) < (snapshot.revision ?? 0));
    if (index < 0) return false;
    this.rows[index] = { ...this.rows[index], configuration: snapshot };
    return true;
  }

  private renderBreakpointStatus(): void {
    const selected = breakpointSelectionLabel();
    if (!this.breakpointStatus) return;
    this.breakpointStatus.textContent = selected
      ? `${t('workbench.debug.breakpointScopeLabel', selected.name)} · ${selected.owner}`
      : t('workbench.debug.selectBreakpointConfiguration');
    this.layoutList();
  }

  private layoutList(): void {
    if (!this.root || !this.listNode || this.width === undefined) return;
    this.root.classList.toggle('debug-config-compact', this.width < 245);
    this.list?.layout(this.listNode.clientHeight, this.width);
  }
}
