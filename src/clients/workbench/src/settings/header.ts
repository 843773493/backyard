import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { t } from '../../../shared/core/i18n/index.js';
import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { Link } from '../../upstream/src/vs/platform/opener/browser/link.js';
import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { ITargetSettingsContext } from './scope.js';
import { ConfigurationSourceOwner, sourceStatus } from './sources/sourceOwner.js';
import { createManagementTargetLifecycle } from '../workspace/managementTarget.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { createElement, type ChangeEvent } from 'react';
import { ReactSurface } from '../react/surface.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { errorSummary } from '../../../web/src/utils/errorMessage.js';
import TooltipButton from '../../../web/src/components/overlays/TooltipButton.js';
import configurationStyles from '../../../web/src/components/settings/configurationEntities.css?text';

/** 原设置树之外只补充业务来源与保存状态；窗口设置不渲染此区域。 */
export class SettingsContextHeader extends Disposable {
  private readonly statusDetail = document.createElement('div');
  private readonly warning = document.createElement('div');
  private readonly inheritance?: ReactSurface;
  constructor(private readonly element: HTMLElement, private readonly layout: () => void,
    @ITargetSettingsContext private readonly context: ITargetSettingsContext,
    @INotificationService private readonly notifications: INotificationService,
    @IQuickInputService private readonly quick: IQuickInputService,
    @ICommandService private readonly commands: ICommandService,
    @IInstantiationService private readonly instantiation: IInstantiationService,
    @ILogService private readonly log: ILogService) {
    super();
    this.element.className = 'settings-context-label';
    this.element.style.cssText = 'font-size:13px;line-height:20px;overflow-wrap:anywhere';
    const source = this.context.target;
    if (source) {
      const content = document.createElement('div');
      this.element.append(content);
      const status = document.createElement('details'); content.append(status);
      const summary = document.createElement('summary');
      summary.setAttribute('aria-label', t('workbench.settings.configurationStatus'));
      summary.style.cssText = 'display:flex;align-items:center;gap:4px;cursor:pointer;list-style:none;color:var(--bkyd-text-muted)';
      const chevron = document.createElement('span'); chevron.className = 'codicon codicon-chevron-right';
      const label = document.createElement('span'); label.textContent = t('workbench.settings.configurationStatus');
      summary.append(chevron, label);
      status.addEventListener('toggle', () => {
        chevron.className = status.open ? 'codicon codicon-chevron-down' : 'codicon codicon-chevron-right';
        this.layout();
      });
      this.statusDetail.style.whiteSpace = 'pre-line';
      status.append(summary, this.statusDetail, this.warning);
      const inheritance = document.createElement('div');
      status.append(inheritance);
      this.inheritance = this._register(new ReactSurface(inheritance, [configurationStyles], diagnostic => this.log.error(diagnostic)));
      const location = { ...source.location };
      this._register(this.instantiation.createInstance(Link, status, { label: t('settings.editor.sourceLocations'), href: '#' }, {
        opener: () => this.run(async () => {
          await workspaceContext.ensureReady();
          if (this._store.isDisposed) return;
          const lifetime = this._register(createManagementTargetLifecycle(t('workbench.settings.reopenSource')));
          try {
            const listed = await new ConfigurationSourceOwner(location).list(lifetime.signal);
            lifetime.check();
            await this.quick.pick([
              { label: location.source_key, detail: listed.sources.find(item => item.source_key === location.source_key)?.uri ?? t('gateway.storage.unreported') },
              { label: t('settings.editor.sourceSchema'), detail: listed.schema_uri ?? t('gateway.storage.unreported') },
            ], { title: t('settings.editor.sourceLocations'), prompt: t('gateway.storage.sourceBoundary', location.gateway_id,
              location.workspace_id ?? 'Gateway') }, lifetime.token);
          } finally { this._store.delete(lifetime); }
        }),
      }));
    } else this.element.style.display = 'none';
    this.update();
  }
  private run(action: () => Promise<unknown>): void {
    action().catch(error => { if (!this._store.isDisposed) this.notifications.error(error); });
  }
  update(): void {
    const source = this.context.target;
    if (!source) return;
    this.statusDetail.textContent = t('settings.editor.header', source.location.gateway_id, source.location.workspace_id ?? 'Gateway',
      sourceStatus(source.document), source.document.writable ? '' : t('settings.editor.readOnlySuffix'));
    const pending = source.unconfirmedSubmission;
    if (pending) this.statusDetail.textContent += '\n' + t('settings.editor.originalSaveUnknown', pending);
    const unbound = source.unboundPluginParameters()?.map(plugin => {
      const identity = `${plugin.packageId}/${plugin.pluginId}`;
      return t(plugin.installation === 'declared' ? 'settings.editor.installedUnbound'
        : plugin.installation === 'unknown' ? 'settings.editor.unboundManifestUnavailable' : 'settings.editor.declarationUnavailable', identity);
    });
    const warning = unbound === undefined ? t('settings.editor.invalidSourceUnbound')
      : unbound.length ? t('settings.editor.unboundEditHint', unbound.join(t('settings.source.observationSeparator'))) : '';
    this.warning.textContent = warning;
    this.warning.hidden = !warning;
    let draft: Record<string, unknown>;
    try { draft = source.readDraft(); } catch (error) {
      this.inheritance?.render(createElement('p', { role: 'alert' }, errorSummary(error)));
      this.layout(); return;
    }
    const writable = source.document.writable;
    const nodes = source.document.nodes;
    const children = new Map<string | undefined, typeof nodes>();
    for (const node of nodes) {
      const parent = node.parent_id ?? undefined;
      const siblings = children.get(parent);
      if (siblings) siblings.push(node); else children.set(parent, [node]);
    }
    const tree = (parentId: string | undefined): ReturnType<typeof createElement> => createElement('ul', {},
      ...(children.get(parentId) ?? []).map(node => createElement('li', { key: node.node_id },
        createElement(TooltipButton, { type: 'button', disabled: !node.source_uri, tooltip: node.reference,
          'aria-current': node.source_key === source.location.source_key ? 'true' : undefined,
          onClick: () => this.run(() => this.commands.executeCommand('backyard.settings.openSource', {
            location: { ...source.location, source_key: node.source_key }, definitionPath: node.definition_path,
          })) }, node.source_key + node.definition_path),
        children.has(node.node_id) ? tree(node.node_id) : null)));
    this.inheritance?.render(createElement('div', { className: 'configuration-source-inheritance' },
      createElement('details', { onToggle: () => this.layout() }, createElement('summary', {}, t('configuration.node.tree')), tree(undefined)),
      createElement('label', { className: 'configuration-entity-field' }, t('configuration.node.parent'),
        createElement('input', { value: typeof draft.extends === 'string' ? draft.extends : '', disabled: !writable,
          onChange: (event: ChangeEvent<HTMLInputElement>) => source.editDocumentPaths([
            { path: ['extends'], value: event.target.value || undefined },
          ]) }))));
    this.layout();
  }
}
