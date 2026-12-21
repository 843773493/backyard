import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
import { RunOnceScheduler } from '../../upstream/src/vs/base/common/async.js';
import { addDisposableListener, append, $, getActiveElement } from '../../upstream/src/vs/base/browser/dom.js';
import type { IContextMenuDelegate } from '../../upstream/src/vs/base/browser/contextmenu.js';
import { getDefaultHoverDelegate } from '../../upstream/src/vs/base/browser/ui/hover/hoverDelegateFactory.js';
import { ActionBar } from '../../upstream/src/vs/base/browser/ui/actionbar/actionbar.js';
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
import { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import type { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { defaultInputBoxStyles } from '../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { ViewPane, ViewPaneShowActions, type IViewPaneOptions } from '../../upstream/src/vs/workbench/browser/parts/views/viewPane.js';
import { IViewDescriptorService } from '../../upstream/src/vs/workbench/common/views.js';
import { t } from '../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey, gatewayWorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import { browserViewKey, readBrowserView, subscribeBrowserViews, updateBrowserView } from '../../../web/src/state/browserViewStore.js';
import type { NodeDebugConfigurationDTO, NodeDebugConfigurationsSnapshotDTO, NodeDebugRunReferenceDTO } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import { workspaceHeader } from '../../../web/src/api/http.js';
import { consumeRealtimeSubscription } from '../../../web/src/api/stream/realtime.js';
import { defineRealtimeEvent, RealtimeProtocolError } from '../../../../shared/realtime.js';
import { validateNodeDebugConfigurationsSnapshotDTO } from '../../../../shared/sseRuntimeValidators.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { gateway } from '../workspace/agentApi.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import type { DebugTarget } from './adapter.js';
import { breakpointSelectionLabel, onBreakpointSelectionChanged } from './breakpoints.js';
import { appendSearchTrigger, SearchDropdown } from '../controls/searchDropdown.js';
import './configurationPane.css';

export const CONFIGURATION_VIEW_ID = 'backyard.debug.configurations';
export const CONFIGURATION_ACTION = 'backyard.debug.workspaceConfigurationAction';
export const workspaceConfigurations = '/api/v1/debug/node/workspace/configurations';
export type ConfigurationAction = 'import' | 'export' | 'create' | 'edit' | 'copy' | 'delete' | 'start' | 'attach' | 'restart' | 'breakpoints';

interface Row {
  owner: DebugTarget;
  configuration: NodeDebugConfigurationDTO;
  run?: NodeDebugRunReferenceDTO;
}

export async function listWorkspaceConfigurations(owner: DebugTarget, signal?: AbortSignal) {
  const [configurations, runs] = await Promise.all([
    gateway.request<NodeDebugConfigurationDTO[]>(workspaceConfigurations, { signal }, workspaceRequestKey(owner)),
    gateway.request<NodeDebugRunReferenceDTO[]>('/api/v1/debug/node/runs', { signal }, workspaceRequestKey(owner)),
  ]);
  return { configurations, runs: workspaceRunsByConfiguration(runs) };
}

function workspaceRunsByConfiguration(runs: NodeDebugRunReferenceDTO[]) {
  return new Map(runs.flatMap(run => run.configuration_id ? [[run.configuration_id, run] as const] : []));
}

function debugWorkspaceChoices({ workspaces, gatewayId }: ReturnType<typeof workspaceContext.getSnapshot>) {
  return workspaces.flatMap(workspace => {
    const workspaceKey = gatewayWorkspaceKey(workspace);
    const owner: DebugTarget = { ...gatewayWorkspaceOwner(workspace), workspaceKey, title: workspace.name };
    const routes = workspace.remote_gateways;
    return routes.length ? routes.map(connection => ({
      owner: { ...owner, gatewayConnectionId: connection.gateway_connection_id },
      label: workspace.name, description: connection.name,
    })) : [{ owner, label: workspace.name, description: workspace.gateway_id === gatewayId
      ? t('workbench.debug.localGateway') : workspace.connection_kind }];
  });
}

export async function pickDebugWorkspace(quick: IQuickInputService, activeKey?: string) {
  const snapshot = await workspaceContext.ensureReady();
  const options = debugWorkspaceChoices(snapshot);
  const activeItem = options.find(option => workspaceRequestKey(option.owner) === (activeKey ?? snapshot.activeId));
  return (await quick.pick(options, { title: t('workbench.debug.chooseWorkspace'), matchOnDescription: true, activeItem }))?.owner;
}

interface Template { pin: HTMLElement; name: HTMLElement; status: HTMLElement; bar: ActionBar; lifetime: DisposableStore }

export class DebugConfigurationPane extends ViewPane {
  private owner?: DebugTarget;
  private rows: Row[] = [];
  private list?: WorkbenchList<Row>;
  private root?: HTMLElement;
  private workspaceTrigger?: ReturnType<typeof appendSearchTrigger>;
  private readonly workspaceMenu: SearchDropdown;
  private filter?: InputBox;
  private status?: HTMLElement;
  private breakpointStatus?: HTMLElement;
  private request?: AbortController;
  private pending = false;
  private pins = new Set<string>();
  private revealConfiguration?: string;
  private readonly search = this._register(new RunOnceScheduler(() => void this.refresh(), 180));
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
    @ILayoutService layout: ILayoutService,
    @ICommandService private readonly commands: ICommandService,
  ) {
    super({ ...options, showActions: ViewPaneShowActions.Always }, keybindings, menus, configuration, contexts, views, instantiation, opener, themes, hover);
    this.workspaceMenu = this._register(new SearchDropdown(layout));
    this._register(this.onDidChangeBodyVisibility(visible => {
      if (visible) void this.refresh();
      else { this.workspaceMenu.close(); this.search.cancel(); this.request?.abort(); this.request = undefined; }
    }));
    this._register(onBreakpointSelectionChanged(() => this.renderBreakpointStatus()));
    this._register({ dispose: subscribeBrowserViews(key => {
      const owner = this.owner;
      if (owner && key === this.pinKey(owner)) {
        void this.readPins(owner).catch(error => {
          this.failure = errorMessage(error);
          this.renderStatus();
        });
      }
    }) });
    this._register({ dispose: () => this.request?.abort() });
  }

  protected override renderBody(container: HTMLElement): void {
    super.renderBody(container);
    this.root = container;
    container.classList.add('backyard-debug-configurations');
    const tools = append(container, $('.debug-config-tools'));
    const { button } = this.workspaceTrigger = appendSearchTrigger(tools, t('workbench.debug.chooseWorkspace'));
    this._register(addDisposableListener(button, 'click', () => void this.changeWorkspace(button)));
    const searchLabel = t('workbench.debug.searchConfigurations');
    this.filter = this._register(new InputBox(tools, undefined, { inputBoxStyles: defaultInputBoxStyles, placeholder: searchLabel, ariaLabel: searchLabel }));
    this._register(this.filter.onDidChange(() => {
      this.request?.abort();
      this.pending = true;
      this.renderStatus();
      if (this.list) this.list.scrollTop = 0;
      this.search.schedule();
    }));
    this.status = append(container, $('.debug-config-status'));
    this.status.setAttribute('role', 'status');
    const listNode = this.listNode = append(container, $('.debug-config-list'));
    this.breakpointStatus = append(container, $('.debug-config-focus'));
    this.breakpointStatus.setAttribute('role', 'status');
    this.list = this._register(this.instantiation.createInstance(WorkbenchList<Row>, 'BackyardDebugConfigurations', listNode,
      { getHeight: () => 26, getTemplateId: () => 'configuration' }, [this.renderer()], {
        identityProvider: { getId: row => row.configuration.configuration_id },
        accessibilityProvider: { getWidgetAriaLabel: () => t('workbench.debug.workspace'),
          getAriaLabel: row => [row.configuration.name, this.pins.has(row.configuration.configuration_id) ? t('workbench.debug.configurationPinned') : '',
            row.configuration.script_path, this.runLabel(row)].filter(Boolean).join(', ') },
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
      if (!target) { this.owner = undefined; this.rows = []; this.pending = false; this.renderRows(); return; }
      const owner = this.owner = { ...gatewayWorkspaceOwner(target), workspaceKey: gatewayWorkspaceKey(target), title: target.name,
        gatewayConnectionId: this.owner?.gatewayConnectionId };
      await this.readPins(owner);
      if (request.signal.aborted) return;
      const query = new URLSearchParams({ query: this.filter?.value.trim() ?? '' });
      void consumeRealtimeSubscription(0, () => ({
        path: `/api/v1/debug/node/configuration-events?${query}`,
        headers: workspaceHeader(workspaceRequestKey(owner)),
      }), {
        signal: request.signal,
        onDisconnected: () => {
          if (request.signal.aborted) return;
          this.pending = true;
          this.renderStatus();
        },
        events: { configurations: defineRealtimeEvent(data => {
          if (!validateNodeDebugConfigurationsSnapshotDTO(data)) throw new RealtimeProtocolError('工作区调试方案快照格式无效');
          return data as NodeDebugConfigurationsSnapshotDTO;
        }, snapshot => {
          if (request.signal.aborted) return;
          const runs = workspaceRunsByConfiguration(snapshot.runs);
          this.rows = snapshot.configurations.map(configuration => ({ configuration, owner, run: runs.get(configuration.configuration_id) }));
          this.pending = false;
          this.renderRows();
        }) },
      }).catch(error => this.refreshFailed(request, error));
    } catch (error) {
      this.refreshFailed(request, error);
    }
  }

  private refreshFailed(request: AbortController, error: unknown): void {
    if (request.signal.aborted) return;
    this.failure = errorMessage(error);
    this.rows = [];
    this.pending = false;
    this.renderRows();
  }

  async create(): Promise<void> { await this.perform('create'); }
  async import(): Promise<void> { await this.perform('import'); }

  async showWorkspace(owner: DebugTarget, configurationId?: string): Promise<void> {
    const gatewayId = workspaceContext.getSnapshot().gatewayId;
    if (gatewayId) await updateBrowserView<string>(browserViewKey(gatewayId, 'debug.workspace'), () => owner.workspaceKey);
    const changed = !this.owner || workspaceRequestKey(this.owner) !== workspaceRequestKey(owner);
    this.revealConfiguration = configurationId;
    this.owner = owner;
    if (changed) {
      this.rows = [];
      this.pins.clear();
    }
    if (this.filter && (changed || configurationId)) this.filter.value = '';
    this.search.cancel();
    this.renderRows();
    await this.refresh();
  }

  private async changeWorkspace(anchor: HTMLButtonElement): Promise<void> {
    try {
      anchor.focus({ preventScroll: true });
      const snapshot = await workspaceContext.ensureReady();
      if (!anchor.isConnected || !this.isBodyVisible() || getActiveElement() !== anchor) return;
      const items = debugWorkspaceChoices(snapshot).map(item => ({ ...item, id: workspaceRequestKey(item.owner) }));
      this.workspaceMenu.toggle(anchor, {
        label: t('workbench.debug.chooseWorkspace'), searchLabel: t('workbench.workspace.search'), items,
        selected: this.owner ? workspaceRequestKey(this.owner) : snapshot.activeId ?? undefined,
        onSelect: ({ id }) => {
          const current = workspaceContext.getSnapshot();
          const choice = current.gatewayId === snapshot.gatewayId
            ? debugWorkspaceChoices(current).find(item => workspaceRequestKey(item.owner) === id) : undefined;
          if (!choice) this.showWorkspaceError(new Error(t('workbench.managementTarget.accessChanged')));
          else if (!this.owner || workspaceRequestKey(this.owner) !== id) {
            void this.showWorkspace(choice.owner).catch(error => this.showWorkspaceError(error));
          }
        },
      });
    } catch (error) { this.showWorkspaceError(error); }
  }

  private showWorkspaceError(error: unknown): void {
    this.failure = errorMessage(error);
    this.renderStatus();
  }

  private pinKey(owner: DebugTarget): string {
    return browserViewKey(owner.gatewayId, 'debug.configurationPins', owner.workspaceId);
  }

  private async readPins(owner: DebugTarget): Promise<void> {
    const pins = await readBrowserView<string[]>(this.pinKey(owner));
    if (!this.owner || workspaceRequestKey(this.owner) !== workspaceRequestKey(owner)) return;
    this.pins = new Set(pins);
    this.renderRows();
  }

  private async togglePin(row: Row): Promise<void> {
    const { owner, configuration } = row;
    if (!this.owner || workspaceRequestKey(this.owner) !== workspaceRequestKey(owner)) return;
    const id = configuration.configuration_id;
    try {
      const pinned = !this.pins.has(id);
      await updateBrowserView<string[]>(this.pinKey(owner), current => {
        const pins = new Set(current);
        if (pinned) pins.add(id);
        else pins.delete(id);
        return pins.size ? [...pins] : undefined;
      });
    } catch (error) {
      this.failure = errorMessage(error);
      this.renderStatus();
    }
  }

  private async perform(action: ConfigurationAction, row?: Row): Promise<void> {
    const owner = row?.owner ?? this.owner;
    if (!owner || !this.owner || this.busy || this.pending || workspaceRequestKey(owner) !== workspaceRequestKey(this.owner)) return;
    this.busy = true;
    this.failure = '';
    this.renderStatus();
    try {
      await this.commands.executeCommand<boolean>(CONFIGURATION_ACTION, action, owner, row?.configuration, row?.run);
    } catch (error) {
      if (this.owner && workspaceRequestKey(owner) === workspaceRequestKey(this.owner)) {
        void this.refresh();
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
      toAction({ id: 'pin', label: t(this.pins.has(row.configuration.configuration_id)
        ? 'workbench.debug.unpinConfiguration' : 'workbench.debug.pinConfiguration'), run: () => this.togglePin(row) }),
      new Separator(),
      action('edit', 'workbench.debug.editConfiguration'), action('copy', 'workbench.debug.copyConfiguration'),
      action('export', 'debug.config.exportJson'), action('delete', 'workbench.debug.deleteConfiguration'),
    ] });
  }

  private renderer(): IListRenderer<Row, Template> {
    return {
      templateId: 'configuration',
      renderTemplate: container => {
        const item = append(container, $('.debug-config-row'));
        return { pin: append(item, $('span.codicon.codicon-pinned')), name: append(item, $('.debug-config-name')), status: append(item, $('.debug-config-run')),
          bar: new ActionBar(append(item, $('.debug-config-actions'))), lifetime: new DisposableStore() };
      },
      renderElement: (row, _index, item) => {
        item.lifetime.clear();
        item.pin.hidden = !this.pins.has(row.configuration.configuration_id);
        item.pin.setAttribute('aria-hidden', 'true');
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

  private renderRows(): void {
    const { list } = this;
    if (!list) return;
    const isPinned = (row: Row) => this.pins.has(row.configuration.configuration_id);
    const rows = [...this.rows.filter(isPinned), ...this.rows.filter(row => !isPinned(row))];
    const focused = list.getFocusedElements()[0]?.configuration.configuration_id;
    const selected = list.getSelectedElements()[0]?.configuration.configuration_id;
    const scroll = list.scrollTop;
    const index = (id?: string) => rows.flatMap((row, i) => row.configuration.configuration_id === id ? [i] : []);
    const reveal = index(this.revealConfiguration);
    list.splice(0, list.length, rows);
    list.setFocus(reveal.length ? reveal : index(focused));
    list.setSelection(reveal.length ? reveal : index(selected));
    list.scrollTop = scroll;
    if (reveal.length) {
      list.reveal(reveal[0]);
      this.revealConfiguration = undefined;
    }
    this.renderStatus(rows.length);
  }

  private renderStatus(rowCount = this.list?.length): void {
    const { status, workspaceTrigger } = this;
    if (!status || !workspaceTrigger) return;
    const name = this.owner?.title ?? t('workbench.debug.chooseWorkspace');
    workspaceTrigger.text.textContent = name;
    workspaceTrigger.button.setAttribute('aria-label', t('workbench.debug.workspaceScope', name));
    status.textContent = this.failure || (this.pending ? t('debug.panel.loading')
      : this.busy ? t('workbench.debug.configurationApplying')
      : !this.owner ? t('workbench.debug.chooseWorkspace')
      : rowCount ? '' : t(this.filter?.value.trim() ? 'workbench.debug.noMatchingConfigurations' : 'workbench.debug.noConfigurations'));
    status.classList.toggle('debug-config-error', Boolean(this.failure));
    status.hidden = !status.textContent;
    this.layoutList();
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
