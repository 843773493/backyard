import type { PluginPresentationImageRequest, ServicePluginManifest } from '@backyard/protocol/json/gateway/v2/service_plugin';
import type { ChannelProviderIdentity } from '@backyard/protocol/json/gateway/v2/channels';
import { t } from '../../../../shared/core/i18n/index.js';
import { requestGatewayContent } from '../../../../web/src/api/http.js';
import { watchChannelSnapshot } from '../../../../web/src/api/gateway/channels.js';
import { channelState } from '../../../../web/src/components/workspace/gateway/channels/presentation.js';
import { workspaceRequestKey } from '../../../../web/src/api/workspaceIdentity.js';
import { resolveSetupSkill } from '../../../../web/src/api/composerReferences.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';
import { $, append, clearNode } from '../../../upstream/src/vs/base/browser/dom.js';
import { Button } from '../../../upstream/src/vs/base/browser/ui/button/button.js';
import { DisposableStore } from '../../../upstream/src/vs/base/common/lifecycle.js';
import type { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import type { IInstantiationService } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { defaultButtonStyles } from '../../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import { isDark } from '../../../upstream/src/vs/platform/theme/common/theme.js';
import type { IThemeService } from '../../../upstream/src/vs/platform/theme/common/themeService.js';
import { appendToThread } from '../../sessions/composerActions.js';
import type { PluginEditorInput } from './pluginEditor.js';
import type { PluginScope } from './pluginScope.js';

export function renderPluginPresentation(overview: HTMLElement, icon: HTMLElement, input: PluginEditorInput,
  plugin: ServicePluginManifest, digest: string, state: PluginScope, lifetime: DisposableStore,
  instantiation: IInstantiationService, commands: ICommandService, themes: IThemeService): void {
  const items = plugin.contributes;
  const view = items?.presentation;
  if (!items || !view) return;
  const { signal } = state.lifecycle;
  const identity = { package_id: input.packageId, plugin_id: input.pluginId, package_version: input.version };
  const section = append(overview, $('section.plugin-presentation'));
  const report = (cause: unknown) => {
    if (!signal.aborted) append(section, $('p', { role: 'alert' })).textContent = errorMessage(cause);
  };
  const paragraph = (text?: string) => { if (text) append(section, $('p')).textContent = text; };
  paragraph(view.description);
  paragraph([view.developer, ...view.categories, ...view.keywords.map(word => '#' + word)].filter(Boolean).join(' · '));
  paragraph(view.capabilities.join(' · '));
  for (const [link, label] of [[view.help_url, t('plugins.presentation.help')], [view.privacy_url, t('plugins.presentation.privacy')]] as const) {
    if (link && /^https?:\/\//.test(link)) {
      append(section, $('a', { href: link, target: '_blank', rel: 'noopener noreferrer' })).textContent = label;
    }
  }

  // 图片按用户当前打开的版本读取。关闭或切版即丢弃迟到结果并释放对象地址。
  const urls = new Map<string, Promise<string>>();
  const current = () => !signal.aborted && state.inventory?.packages.some(pkg => pkg.digest === digest
    && pkg.manifest?.package_id === input.packageId && pkg.manifest.version === input.version);
  const imageUrl = (image: string) => {
    let url = urls.get(image);
    if (!url) {
      const body: PluginPresentationImageRequest = { ...state.target, ...identity, digest, image };
      url = requestGatewayContent(0, '/api/gateway/service-plugins/presentation-image',
        { method: 'POST', target: state.target, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal },
        response => response.blob()).then(blob => {
          if (!current()) throw new Error(t('plugins.operationTargetChanged'));
          const result = URL.createObjectURL(blob);
          lifetime.add({ dispose: () => URL.revokeObjectURL(result) });
          return result;
        });
      urls.set(image, url);
    }
    return url;
  };
  const iconPath = () => isDark(themes.getColorTheme().type) && view.dark_icon || view.icon;
  const updateIcon = () => {
    const path = iconPath();
    if (!path) return;
    void imageUrl(path).then(src => {
      if (current() && iconPath() === path) {
        clearNode(icon);
        append(icon, $('img.plugin-presentation-icon', { src, alt: '' }));
      }
    }).catch(report);
  };
  updateIcon();
  if (view.dark_icon) lifetime.add(themes.onDidColorThemeChange(updateIcon));
  if (view.screenshots.length) {
    const gallery = append(section, $('details'));
    append(gallery, $('summary')).textContent = t('plugins.presentation.screenshots', view.screenshots.length);
    gallery.addEventListener('toggle', () => {
      for (const [i, path] of view.screenshots.entries()) {
        const image = append(gallery, $('img', { alt: t('plugins.presentation.screenshot', i + 1) })) as HTMLImageElement;
        void imageUrl(path).then(url => { if (current()) image.src = url; }).catch(report);
      }
    }, { once: true, signal });
  }
  append(section, $('h3')).textContent = t('plugins.presentation.dependencies');
  paragraph(items.skills.map(item => item.id).join(' · '));
  paragraph([...new Set(items.skills.flatMap(item => item.tool_bindings.map(tool => tool.tool_id)))].join(' · '));
  paragraph(items.services.map(item => item.service_id + ' (' + item.service_type + ')').join(' · '));
  const status = append(section, $('p', { role: 'status' }));
  const button = (label: string, run: () => Promise<unknown>) => {
    const control = lifetime.add(new Button(section, { ...defaultButtonStyles, secondary: true }));
    control.label = label;
    lifetime.add(control.onDidClick(() => { if (current()) void run().catch(report); }));
    return control;
  };
  if (view.channel_ids.length) {
    const rows = append(section, $('div'));
    void watchChannelSnapshot(state.target, signal, snapshot => {
      if (!current()) return;
      clearNode(rows);
      for (const id of view.channel_ids) {
        const matches = (p?: ChannelProviderIdentity) => p?.provider_id === id && p.package_id === input.packageId
          && p.plugin_id === input.pluginId && p.package_version === input.version;
        const provider = snapshot.providers.find(item => matches(item.identity));
        const accounts = snapshot.accounts.filter(item => matches(item.provider));
        append(rows, $('p')).textContent = [provider?.name ?? id, channelState(provider?.runtime_state ?? 'unavailable'),
          provider?.failure?.message, accounts.length ? accounts.map(account => account.display_name + ' · '
            + (account.failure?.message ?? channelState(account.connection_state))).join(', ') : t('plugins.presentation.noAccount')].filter(Boolean).join(' · ');
      }
    }).catch(report);
    button(t('channels.title'), () => commands.executeCommand('backyard.settings.channels', { ...state.target,
      name: state.target.gateway_id, connection_kind: state.target.gateway_connection_id ? 'remote_gateway' : 'local' }));
  }
  if (input.scope === 'defaults') return;
  const appendDraft = (text: string, setupId?: string) => instantiation.invokeFunction(appendToThread,
    async (_check, owner) => {
      const skill = setupId ? await resolveSetupSkill(0, workspaceRequestKey(owner), { ...identity, package_digest: digest,
        workspace_id: input.workspace?.workspace_id, contribution_id: setupId }, signal) : undefined;
      if (!current()) throw new Error(t('plugins.operationTargetChanged'));
      return skill ? { text, skill } : text;
    }, null, owner => owner.gatewayId === state.target.gateway_id && owner.gatewayConnectionId === state.target.gateway_connection_id
      && (!input.workspace || owner.workspaceId === input.workspace.workspace_id));
  for (const example of view.examples) {
    paragraph(example);
    button(t('plugins.presentation.draft'), () => appendDraft(example));
  }
  const setup = view.setup_skill_id && button(t('plugins.presentation.setup'), () =>
    appendDraft(t('plugins.presentation.prompt', plugin.name), view.setup_skill_id));
  const update = () => {
    const binding = state.binding(input.packageId, plugin.id);
    const slot = state.slot(input.packageId, plugin.id);
    const selected = binding?.enabled && binding.package_version === input.version;
    status.textContent = !current() ? t('plugins.operationTargetChanged')
      : !selected ? state.configurationLabel(input.packageId, plugin.id)
      : state.actualLabel(slot, Boolean(plugin.runtime || plugin.workspace_host_contract_version));
    if (setup) setup.enabled = Boolean(current() && selected && !state.error);
  };
  lifetime.add(state.onDidChange(update));
  update();
}
