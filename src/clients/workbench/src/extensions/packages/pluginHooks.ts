import type { PluginHookAuthorization, PluginHookAuthorizations, ServicePluginManifest } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { t } from '../../../../shared/core/i18n/index.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';
import { append, $, clearNode } from '../../../upstream/src/vs/base/browser/dom.js';
import { Button } from '../../../upstream/src/vs/base/browser/ui/button/button.js';
import { DisposableStore } from '../../../upstream/src/vs/base/common/lifecycle.js';
import type { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { defaultButtonStyles } from '../../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { gateway } from '../../workspace/agentApi.js';
import type { PluginEditorInput } from './pluginEditor.js';
import type { PluginScope } from './pluginScope.js';

export function renderPluginHooks(overview: HTMLElement, input: PluginEditorInput, plugin: ServicePluginManifest, digest: string,
  state: PluginScope, lifetime: DisposableStore, notifications: INotificationService): void {
  const hooks = plugin.contributes?.hooks;
  const workspace = input.workspace;
  if (!hooks?.length || !workspace || input.scope !== 'workspace') return;
  const target = { package_id: input.packageId, package_version: input.version, plugin_id: input.pluginId, package_digest: digest };
  const { signal } = state.lifecycle;
  const section = append(overview, $('section.service-plugin-hooks'));
  append(section, $('h2')).textContent = t('plugins.hooksTitle', input.version);
  const rows = append(section, $('div'));
  const controls = lifetime.add(new DisposableStore());
  let pending = false;
  let grants: PluginHookAuthorizations | undefined;
  let failure: string | undefined;

  function render(): void {
    controls.clear();
    clearNode(rows);
    if (failure) append(rows, $('p', { role: 'alert' })).textContent = failure;
    for (const hook of hooks!) {
      const grant = grants?.items.find(item => item.package_id === target.package_id && item.plugin_id === target.plugin_id
        && item.package_version === target.package_version && item.package_digest === digest && item.hook?.id === hook.id);
      const check = hook.event === 'tool.before';
      const tool = check || hook.event === 'tool.finished';
      const fields = ['version', 'hook_id', 'event', 'workspace_id', 'session_id', 'thread_id', 'operation_id'];
      if (tool) fields.push('tool_id');
      if (hook.event.endsWith('.finished')) fields.push('status');
      if (hook.event === 'thread.created' || hook.event === 'input.accepted') fields.push('source');
      const row = append(rows, $('section'));
      append(row, $('h3')).textContent = [hook.event, hook.id, hook.service_id].join(' · ');
      append(row, $('p')).textContent = hook.purpose;
      append(row, $('p')).textContent = check ? t('plugins.hookCheck') : t('plugins.hookObserve');
      if (tool) append(row, $('p')).textContent = t('plugins.hookTools', hook.tool_ids.join(', ') || t('plugins.hookAllTools'));
      append(row, $('p.service-plugin-owner')).textContent = t('plugins.hookFields', fields.join(', '));
      if (!grants) continue;
      const enabled = grant?.state === 'enabled';
      const actions = append(row, $('div.service-plugin-hook-actions'));
      append(actions, $('span')).textContent = enabled ? t('plugins.enabledState') : grant ? t('plugins.disabledState') : t('plugins.hookNotGranted');
      function action(label: string, next: string): void {
        const button = controls.add(new Button(actions, { ...defaultButtonStyles, secondary: true }));
        button.label = label;
        button.enabled = !pending;
        controls.add(button.onDidClick(() => void request({ ...target, hook, state: next })));
      }
      action(enabled ? t('plugins.disableAction') : t('plugins.hookGrant'), enabled ? 'disabled' : 'enabled');
      if (grant) action(t('plugins.hookRevoke'), 'revoked');
    }
  }

  async function request(change?: PluginHookAuthorization): Promise<void> {
    if (pending || signal.aborted) return;
    pending = true;
    failure = undefined;
    render();
    try {
      grants = await gateway.request<PluginHookAuthorizations>('/api/v1/plugin-hooks', change
        ? { signal, method: 'POST', body: JSON.stringify(change) }
        : { signal }, workspace);
    } catch (error) {
      if (!signal.aborted) {
        failure = errorMessage(error);
        notifications.error(failure);
      }
    } finally {
      pending = false;
      if (!signal.aborted && !controls.isDisposed) render();
    }
  }
  void request();
}
