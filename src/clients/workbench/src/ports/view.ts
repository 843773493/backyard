import * as dom from '../../upstream/src/vs/base/browser/dom.js';
import { Separator, SubmenuAction, toAction, type IAction } from '../../upstream/src/vs/base/common/actions.js';
import { ViewPane, type IViewPaneOptions } from '../../upstream/src/vs/workbench/browser/parts/views/viewPane.js';
import { WorkbenchTable } from '../../upstream/src/vs/platform/list/browser/listService.js';
import { IKeybindingService } from '../../upstream/src/vs/platform/keybinding/common/keybinding.js';
import { IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { IContextKeyService } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { IViewDescriptorService } from '../../upstream/src/vs/workbench/common/views.js';
import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IOpenerService } from '../../upstream/src/vs/platform/opener/common/opener.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { IClipboardService } from '../../upstream/src/vs/platform/clipboard/common/clipboardService.js';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { ILayoutService } from '../../upstream/src/vs/platform/layout/browser/layoutService.js';
import type { IProgressRunner } from '../../upstream/src/vs/platform/progress/common/progress.js';
import { t } from '../../../shared/core/i18n/index.js';
import { publishPanelToolbar, releasePanelToolbar } from '../panels/panelToolbar.js';
import { ADD, PortModel, newDraft, type Row } from './model.js';
import { PortRenderer, describeRule, formatEndpoint, gridColumns, type GridDelegate, type Side } from './renderer.js';
import { createElement } from 'react';
import { ReactSurface } from '../react/surface.js';
import { PortEditor } from './editor.js';
import workspaceStyle from '../../../web/src/styles/workspace/workspaceDialogs.css?text';
import panelStyle from '../../../web/src/styles/foundation/panelShared.css?text';
import editorStyle from './editor.css?text';
import './view.css';

/** 两端 Host 都归规则本身；视图不读取导航工作区或面板范围。 */
export class PortsView extends ViewPane implements GridDelegate {
  readonly model = this._register(new PortModel());
  private table?: WorkbenchTable<Row>;
  private tableNode?: HTMLElement;
  private status?: HTMLElement;
  private progress?: IProgressRunner;
  private editorMount?: HTMLElement;
  private editor?: ReactSurface;
  private editorOpen = false;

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
    @IClipboardService private readonly clipboard: IClipboardService,
    @IDialogService private readonly dialogs: IDialogService,
    @ILayoutService private readonly workbenchLayout: ILayoutService,
  ) {
    super(options, keybindings, menus, configuration, contexts, views, instantiation, opener, themes, hover);
    this._register(this.model.onDidChange(() => this.update()));
    this._register(this.onDidChangeBodyVisibility(visible => this.model.setVisible(visible)));
    this._register({ dispose: () => { this.progress?.done(); releasePanelToolbar(this); } });
  }

  protected override renderBody(container: HTMLElement): void {
    super.renderBody(container);
    container.classList.add('host-ports-view');
    this.status = dom.append(container, dom.$('.host-ports-status'));
    this.status.setAttribute('role', 'alert');
    this.status.hidden = true;
    this.tableNode = dom.append(container, dom.$('.host-ports-table'));
    this.editorMount = dom.append(container, dom.$('.host-ports-editor-mount'));
    const columns = gridColumns();
    const renderers = columns.map(column => new PortRenderer(column.templateId, this, this.hover));
    this.table = this._register(this.instantiation.createInstance(WorkbenchTable<Row>, 'HostPortForwarding', this.tableNode,
      { headerRowHeight: 26, getHeight: () => 26 }, columns, renderers, {
        identityProvider: { getId: row => row.id }, multipleSelectionSupport: true,
        accessibilityProvider: { getWidgetAriaLabel: () => t('hostPorts.title'), getAriaLabel: row => row.id === ADD ? t('hostPorts.add')
          : `${this.model.name(row.id)}\n${describeRule(this.model, row.id)}` },
        keyboardNavigationLabelProvider: { getKeyboardNavigationLabel: row => row.id === ADD ? t('hostPorts.add') : this.model.values(row.id).label },
      }));
    this._register(this.table.onContextMenu(event => {
      const id = event.element?.id;
      this.menus.showContextMenu({ getAnchor: () => event.anchor, getActions: () => this.menu(id) });
    }));
    this._register(this.table.onMouseClick(event => { if (event.element?.id === ADD) this.openEditor(); }));
    this._register(this.table.onMouseDblClick(event => {
      const id = event.element?.id;
      if (id && id !== ADD && !(event.browserEvent.target instanceof Element && event.browserEvent.target.closest('.port-grid-action'))) {
        this.openEditor(id);
      }
    }));
    this._register(dom.addDisposableListener(this.tableNode, 'keydown', event => this.keydown(event)));
    this.update();
    this.model.setVisible(this.isBodyVisible());
  }
  override focus(): void { super.focus(); this.table?.domFocus(); }
  protected override layoutBody(height: number, width: number): void {
    super.layoutBody(height, width);
    this.table?.layout(Math.max(26, height), width);
  }
  private update(): void {
    if (!this.table) return;
    const focused = this.table.getFocusedElements().map(row => row.id);
    const selected = this.table.getSelectedElements().map(row => row.id);
    const scrollTop = this.table.scrollTop;
    const rows = this.model.rows;
    this.table.splice(0, this.table.length, rows);
    this.table.setFocus(rows.flatMap((row, index) => focused.includes(row.id) ? [index] : []));
    this.table.setSelection(rows.flatMap((row, index) => selected.includes(row.id) ? [index] : []));
    this.table.scrollTop = scrollTop;
    if (this.status) {
      const error = [this.model.loadError, this.model.observationError].filter(Boolean).join('\n');
      this.status.hidden = !error;
      this.status.textContent = error;
    }
    if (this.model.loading) this.progress ??= this.getProgressIndicator().show(true, 800);
    else { this.progress?.done(); this.progress = undefined; }
    publishPanelToolbar(this, this.id, [
      { id: 'add', kind: 'action', primary: true, icon: 'add', label: t('hostPorts.add'), disabled: this.model.hosts.length === 0, run: () => this.openEditor() },
      { id: 'refresh', kind: 'action', primary: true, icon: 'refresh', label: t('hostPorts.refresh'), disabled: this.model.loading || this.model.busy.size > 0, run: () => this.model.refresh(true) },
    ]);
  }

  private openEditor(id?: string): void {
    if (!this.editorMount || this.editorOpen || !this.model.hosts.length) return;
    if (id && (this.model.busy.has(id) || !this.model.item(id))) return;
    this.editor ??= this._register(new ReactSurface(this.editorMount, [panelStyle, workspaceStyle, editorStyle], undefined, this.workbenchLayout));
    this.editorOpen = true;
    this.editor.render(createElement(PortEditor, { model: this.model, id,
      initial: id ? this.model.values(id) : newDraft(),
      onClose: () => { this.editorOpen = false; this.editor?.render(null); },
    }));
  }

  private action(id: string, label: string, icon: string, run: () => unknown, enabled = true): IAction {
    return toAction({ id: `backyard.ports.${id}`, label, class: `codicon codicon-${icon}`, enabled,
      run: async () => { await run(); } });
  }
  toggleAction(id: string): IAction {
    const item = this.model.item(id), busy = this.model.busy.has(id);
    return this.action('toggle', t(item?.enabled ? 'hostPorts.stop' : 'hostPorts.start'),
      busy || item?.retrying || item?.status === 'starting' ? 'loading codicon-modifier-spin' : this.model.error(id) || item?.status === 'error' ? 'error' : item?.status === 'active' ? 'circle-filled' : 'circle-outline',
      () => this.model.toggle(id), !busy);
  }
  private endpoints(id: string, side?: Side): string {
    const values = this.model.values(id);
    return side ? formatEndpoint(this.model, values, side)
      : `${formatEndpoint(this.model, values, 'listener')} → ${formatEndpoint(this.model, values, 'destination')}`;
  }
  menuAction(id: string, anchor: HTMLElement): IAction {
    return this.action('more', t('hostPorts.more'), 'ellipsis',
      () => this.menus.showContextMenu({ getAnchor: () => anchor, getActions: () => this.menu(id) }));
  }
  private menu(id?: string): IAction[] {
    if (!id || id === ADD) return [this.action('add', t('hostPorts.add'), 'add', () => this.openEditor(), this.model.hosts.length > 0)];
    const enabled = !this.model.busy.has(id);
    const actions: IAction[] = [
      this.toggleAction(id),
      this.action('restart', t('hostPorts.restart'), 'debug-restart', () => this.model.restart(id), enabled),
      new Separator(),
      this.action('edit', t('hostPorts.edit'), 'edit', () => this.openEditor(id), enabled && this.model.hosts.length > 0),
      this.action('details', t('hostPorts.showDetails'), 'info', () => this.dialogs.info(this.model.name(id), describeRule(this.model, id))),
      new SubmenuAction('backyard.ports.copy', t('hostPorts.copyAddress'), [
        this.action('copy.listener', t('hostPorts.copyListener'), 'copy', () => this.clipboard.writeText(this.endpoints(id, 'listener'))),
        this.action('copy.destination', t('hostPorts.copyDestination'), 'copy', () => this.clipboard.writeText(this.endpoints(id, 'destination'))),
        this.action('copy.rule', t('hostPorts.copyRule'), 'copy', () => this.clipboard.writeText(this.endpoints(id))),
      ]),
    ];
    if (this.model.error(id)) actions.push(this.action('error.copy', t('hostPorts.copyError'), 'copy', () => this.clipboard.writeText(this.model.error(id))));
    actions.push(new Separator(), this.action('delete', t('hostPorts.delete'), 'trash', () => this.model.remove(id), enabled));
    return actions;
  }
  private keydown(event: KeyboardEvent): void {
    if (event.isComposing) return;
    const selected = this.table?.getSelectedElements() ?? [];
    const rows = selected.length ? selected : this.table?.getFocusedElements() ?? [];
    const ids = rows.map(row => row.id).filter(id => id !== ADD);
    if (event.key === 'F2' && ids.length === 1) { event.preventDefault(); this.openEditor(ids[0]); }
    else if (event.key === 'Delete' && ids.length) { event.preventDefault(); for (const id of ids) void this.model.remove(id); }
    else if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'c' && ids.length) { event.preventDefault(); void this.clipboard.writeText(ids.map(id => this.endpoints(id)).join('\n')); }
    else if (event.key === 'Enter' && rows.some(row => row.id === ADD)) { event.preventDefault(); this.openEditor(); }
  }
}
