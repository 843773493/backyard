import * as dom from '../../upstream/src/vs/base/browser/dom.js';
import { ActionBar } from '../../upstream/src/vs/base/browser/ui/actionbar/actionbar.js';
import { getDefaultHoverDelegate } from '../../upstream/src/vs/base/browser/ui/hover/hoverDelegateFactory.js';
import type { ITableColumn, ITableRenderer } from '../../upstream/src/vs/base/browser/ui/table/table.js';
import type { IAction } from '../../upstream/src/vs/base/common/actions.js';
import { DisposableStore } from '../../upstream/src/vs/base/common/lifecycle.js';
import type { IHoverService } from '../../upstream/src/vs/platform/hover/browser/hover.js';
import { t } from '../../../shared/core/i18n/index.js';
import { ADD, type Draft, type PortModel, type Row } from './model.js';

type Column = 'state' | 'label' | 'route' | 'actions';
export type Side = 'listener' | 'destination';
export interface GridDelegate {
  model: PortModel;
  toggleAction(id: string): IAction;
  menuAction(id: string, anchor: HTMLElement): IAction;
}
interface Template { root: HTMLElement; label: HTMLElement; actions?: ActionBar; lifetime: DisposableStore; cell: DisposableStore }

export function gridColumns(): (ITableColumn<Row, Row> & { templateId: Column })[] {
  return [
    { label: '', weight: 28, minimumWidth: 28, maximumWidth: 28, templateId: 'state', project: row => row },
    { label: t('hostPorts.name'), tooltip: t('hostPorts.nameHint'), weight: 100, minimumWidth: 102, templateId: 'label', project: row => row },
    { label: t('hostPorts.route'), tooltip: t('hostPorts.routeHint'), weight: 400, minimumWidth: 112, templateId: 'route', project: row => row },
    { label: '', weight: 30, minimumWidth: 30, maximumWidth: 30, templateId: 'actions', project: row => row },
  ];
}

export function formatEndpoint(model: PortModel, values: Draft, side: Side): string {
  const address = values[`${side}Address`];
  return `${model.hostLabel(values[`${side}Host`])} · ${address.includes(':') ? `[${address}]` : address}:${values[`${side}Port`] || '—'}`;
}

export function describeRule(model: PortModel, id: string): string {
  const values = model.values(id);
  const item = model.item(id);
  const process = item?.service_process;
  return [
    `${t('hostPorts.entry')}: ${formatEndpoint(model, values, 'listener')}`,
    `${t('hostPorts.target')}: ${formatEndpoint(model, values, 'destination')}`,
    `${t('hostPorts.protocol')}: ${values.protocol.toUpperCase()}`,
    model.error(id) || (process ? `${t('hostPorts.details')}: ${t('hostPorts.processName', process.name, process.pid)}`
      : item?.status === 'active' ? t('hostPorts.processUnavailable') : ''),
  ].filter(Boolean).join('\n');
}

/** 同一张虚拟表随面板宽度压缩端点摘要。 */
export class PortRenderer implements ITableRenderer<Row, Template> {
  readonly templateId: Column;
  constructor(
    field: Column, private readonly owner: GridDelegate, private readonly hover: IHoverService,
  ) { this.templateId = field; }

  renderTemplate(container: HTMLElement): Template {
    const root = dom.append(container, dom.$(`.port-grid-cell.port-grid-${this.templateId}`));
    const label = dom.append(root, dom.$('span.port-grid-label'));
    const lifetime = new DisposableStore();
    const actions = this.templateId === 'state' || this.templateId === 'actions'
      ? lifetime.add(new ActionBar(dom.append(root, dom.$('.port-grid-action')))) : undefined;
    return { root, label, actions, lifetime, cell: lifetime.add(new DisposableStore()) };
  }

  renderElement(row: Row, _index: number, template: Template): void {
    const column = this.templateId;
    const { model } = this.owner;
    template.cell.clear(); template.actions?.clear(); template.label.replaceChildren();
    template.root.dataset.portId = row.id;
    template.root.dataset.field = column;
    template.root.classList.toggle('port-grid-add', row.id === ADD);
    if (row.id === ADD) {
      if (column === 'label') template.label.textContent = t('hostPorts.add');
      return;
    }
    const item = model.item(row.id);
    const error = model.error(row.id);
    const state = t(`hostPorts.${model.busy.has(row.id) ? 'starting' : item?.retrying ? 'retrying' : item?.status ?? 'stopped'}`);
    if (column === 'state') {
      template.actions!.push(this.owner.toggleAction(row.id), { icon: true, label: false });
      this.showHover(template, template.root, `${state}\n${error || t('hostPorts.stateHint')}`);
    } else if (column === 'actions') {
      template.actions!.push(this.owner.menuAction(row.id, template.actions!.domNode), { icon: true, label: false });
    } else if (column === 'label') {
      const name = model.name(row.id);
      const title = dom.append(template.label, dom.$('span.port-rule-name', undefined, name));
      this.showHover(template, title, `${name}\n\n${t('hostPorts.nameHint')}`);
      if (error || item?.retrying) {
        const badge = dom.append(template.label, dom.$('small.port-rule-status', undefined, item?.retrying ? state : t('hostPorts.error')));
        this.showHover(template, badge, error || state);
      }
    } else {
      const values = model.values(row.id);
      dom.append(template.label, dom.$('span.port-route-entry-caption', undefined, t('hostPorts.entry')));
      this.renderEndpoint(template.label, values, 'listener');
      dom.append(template.label, dom.$('span.port-route-arrow.codicon.codicon-arrow-right', { 'aria-hidden': 'true' }));
      this.renderEndpoint(template.label, values, 'destination');
      this.showHover(template, template.label, describeRule(model, row.id));
    }
  }

  private renderEndpoint(label: HTMLElement, values: Draft, side: Side): void {
    const endpoint = dom.append(label, dom.$(`span.port-route-endpoint.port-route-${side}`));
    const address = values[`${side}Address`];
    dom.append(endpoint, dom.$('span.port-route-host', undefined, this.owner.model.hostLabel(values[`${side}Host`])));
    dom.append(endpoint, dom.$('span.port-route-address', undefined, address.includes(':') ? `[${address}]` : address));
    dom.append(endpoint, dom.$('span.port-route-port', undefined, `:${values[`${side}Port`] || '—'}`));
  }

  private showHover(template: Template, element: HTMLElement, content: string): void {
    template.cell.add(this.hover.setupManagedHover(getDefaultHoverDelegate('mouse'), element, content));
  }

  disposeElement(_element: Row, _index: number, template: Template): void { template.cell.clear(); }
  disposeTemplate(template: Template): void { template.lifetime.dispose(); }
}
