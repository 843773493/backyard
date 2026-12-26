import type { PluginInventoryResultDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { t } from '../../../shared/core/i18n/index.js';
import type { ClientActionContext } from '../../../web/src/api/clientActions.js';
import type { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import type { IProgressService } from '../../upstream/src/vs/platform/progress/common/progress.js';
import type { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { installPluginAcquisition } from '../extensions/packages/pluginInstallation.js';
import { localPluginMatches } from '../extensions/packages/pluginInventory.js';
import { gateway, GatewayRequestError } from '../workspace/agentApi.js';
import { createManagementTargetLifecycle } from '../workspace/managementTarget.js';
import { readPluginBindingState, setPluginBindings } from './sources/pluginConfiguration.js';

export interface PackageServices {
  quick: IQuickInputService;
  notifications: INotificationService;
  progress: IProgressService;
}

type Data = Record<string, unknown>;

export async function managePackage(request: Data, context: ClientActionContext, confirm: (detail: string) => Promise<boolean>,
  services: PackageServices): Promise<Data> {
  const { action, digest, plugin_id, query = '' } = request;
  const gateway_id = context.headers.get('X-Backyard-Target-Gateway-Id');
  const workspace_id = context.headers.get('X-Backyard-Workspace-Id');
  if (!gateway_id || !workspace_id) return { state: 'unsupported' };
  const target = { gateway_id, gateway_connection_id: context.headers.get('X-Backyard-Gateway-Connection-Id') ?? undefined };
  const workspace = { ...target, workspace_id };
  const lifetime = createManagementTargetLifecycle(t('plugins.installationTargetChanged'), undefined, target, context.signal);
  const { signal, check, token } = lifetime;
  const inventory = async () => {
    const result = await gateway.request<PluginInventoryResultDTO>('/api/gateway/service-plugins/inventory',
      { method: 'POST', target, signal, body: JSON.stringify({ ...target, compatible_only: true }) });
    check();
    return result;
  };
  try {
    if (action === 'search_packages') {
      if (typeof query !== 'string' || query.length > 128 || Object.keys(request).some(k => k !== 'action' && k !== 'query'))
        return { state: 'invalid' };
      if (!await confirm(t('plugins.assistedSearch'))) return { state: 'cancelled' };
      const catalog = await inventory();
      const bindings = await readPluginBindingState('workspace', workspace, signal);
      check();
      const items: Data[] = [];
      for (const scope of ['workspace', 'gateway']) {
        for (const match of localPluginMatches(catalog, scope === 'workspace' ? bindings.active : [], scope, query)) {
          if (items.length === 20) return { state: 'read', items, truncated: true };
          const { manifest, plugin } = match;
          const installed = catalog.packages.find(p => p.manifest?.package_id === manifest.package_id && p.manifest.version === manifest.version);
          items.push({ package_id: manifest.package_id, version: manifest.version, plugin_id: plugin.id, scope,
            skills: plugin.contributes?.skills.slice(0, 20).map(skill => skill.id),
            source: installed ? 'installed' : 'runtime', digest: match.digest ?? 'sha256:' + installed!.digest,
            installed: !!installed, enabled: scope === 'workspace' ? bindings.active.some(b => b.package_id === manifest.package_id
              && b.package_version === manifest.version && b.plugin_id === plugin.id && b.enabled) : undefined });
        }
      }
      return { state: 'read', items, catalog_errors: catalog.runtime_catalog?.errors.length };
    }
    if (typeof digest !== 'string' || !/^sha256:[a-f0-9]{64}$/.test(digest)) return { state: 'invalid' };
    const catalog = await inventory();
    if (action === 'install_package' && Object.keys(request).length === 2) {
      const candidates = catalog.runtime_catalog?.items.filter(item => item.digest === digest);
      const manifest = candidates?.[0]?.manifest;
      if (!manifest || candidates?.length !== 1) return { state: 'conflict' };
      if (!await confirm([t('plugins.assistedInstall'), manifest.package_id + '@' + manifest.version, digest].join('\n')))
        return { state: 'cancelled' };
      await context.begin();
      check();
      try {
        await installPluginAcquisition(target, { runtime_digest: digest, path: '', development_directory: false, artifact: undefined },
          services.progress, services.notifications, check);
      } catch (error) {
        services.notifications.error(error instanceof Error ? error : String(error));
        return { state: error instanceof GatewayRequestError && [403, 404, 409, 422].includes(error.status) ? 'rejected' : 'unknown' };
      }
      const installed = (await inventory()).packages.some(p => p.manifest?.package_id === manifest.package_id
        && p.manifest.version === manifest.version && 'sha256:' + p.digest === digest);
      return { state: installed ? 'applied' : 'unknown', installed, digest, activation_requested: false };
    }
    if (action !== 'enable_plugin' || typeof plugin_id !== 'string' || Object.keys(request).length !== 3) return { state: 'invalid' };
    const manifest = catalog.packages.find(p => 'sha256:' + p.digest === digest)?.manifest;
    const plugin = manifest?.plugins.find(item => item.id === plugin_id);
    // 含代码或其他贡献的插件留给原管理界面，不能借启用 Skill 同时批准执行。
    if (!manifest || !plugin || plugin.instance_scope !== 'workspace' || plugin.runtime || plugin.workspace_host_contract_version
      || !plugin.contributes?.skills.length || plugin.requires.some(r => r.extension_point !== 'skills')) return { state: 'unsupported' };
    const { package_id, version: package_version } = manifest;
    if (!await confirm([t('plugins.assistedEnable'), package_id + '@' + package_version, plugin_id, digest,
      ...plugin.contributes.skills.map(skill => skill.id)].join('\n'))) return { state: 'cancelled' };
    await context.begin();
    check();
    const result = await setPluginBindings('workspace', target, workspace, services.quick,
      [{ package_id, package_version, plugin_id, enabled: true }], true, check, token, signal);
    if (!result) return { state: 'cancelled' };
    if (result[0].configuration instanceof Error) {
      services.notifications.error(result[0].configuration);
      return { state: 'unknown' };
    }
    const bindings = await readPluginBindingState('workspace', workspace, signal);
    check();
    const enabled = bindings.active.some(b => b.package_id === package_id && b.package_version === package_version
      && b.plugin_id === plugin_id && b.enabled);
    return { state: enabled ? 'applied' : 'not_effective', enabled, restart_required: bindings.restartRequired };
  } finally { lifetime.dispose(); }
}
