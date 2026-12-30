import { t } from '../../../../shared/core/i18n/index.js';
import type { PluginBinding, PluginInventoryResultDTO, PluginPackageManifest, PluginSourceArtifact, PluginTarget } from '@backyard/protocol/json/gateway/v2/service_plugin';
import type { GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import { errorDiagnostic } from '../../../../web/src/utils/errorMessage.js';
import type { IDialogService } from '../../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { ProgressLocation, type IProgressService } from '../../../upstream/src/vs/platform/progress/common/progress.js';
import type { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { readPluginBindings, setPluginBindings, type Scope } from '../../settings/sources/pluginConfiguration.js';
import { gateway } from '../../workspace/agentApi.js';
import type { createManagementTargetLifecycle } from '../../workspace/managementTarget.js';
import { installPluginAcquisition, pluginGatewayLabel, readPluginCatalog } from './pluginInstallation.js';
import { comparePluginUpdateCandidates } from './pluginInventory.js';

type Acquisition = { source_id: string; catalog_revision: string; source_base_url: string;
  source_query: string; source_cursor?: string; artifact: PluginSourceArtifact };
type Candidate = { version: string; manifest?: PluginPackageManifest; acquisition?: Acquisition; bundledCurrent?: boolean };

/** 只对现有绑定规划更新；安装目录和配置仍分别由原 owner 核验和提交。 */
export async function updatePlugins(target: PluginTarget, scope: Scope, workspace: GatewayWorkspaceRequestTarget | undefined,
  scopeLabel: string, lifecycle: ReturnType<typeof createManagementTargetLifecycle>, checkSelection: () => void,
  { dialogs, notifications, progress, quickInput }: {
    dialogs: IDialogService; notifications: INotificationService; progress: IProgressService; quickInput: IQuickInputService;
  }): Promise<void> {
  const { check, signal, token } = lifecycle;
  const pluginScope = scope === 'gateway' ? 'gateway' : 'workspace';
  const contains = (manifest: PluginPackageManifest, binding: PluginBinding) =>
    manifest.plugins.some(plugin => plugin.id === binding.plugin_id && plugin.instance_scope === pluginScope);
  const inventory = async () => {
    const result = await gateway.request<PluginInventoryResultDTO>('/api/gateway/service-plugins/inventory',
      { method: 'POST', target, body: JSON.stringify({ ...target, compatible_only: true }), signal });
    if (result.gateway_id !== target.gateway_id) throw new Error(t('plugins.inventoryOwnerMismatch'));
    return result;
  };
  const failures: string[] = [];
  const skipped: string[] = [];
  const { plan, configuredSources } = await progress.withProgress({
    location: ProgressLocation.Notification, title: t('plugins.checkingUpdates', scopeLabel),
  }, async () => {
    const bindings = await readPluginBindings(scope, workspace ?? target, signal);
    const plan: { binding: PluginBinding; candidate: Candidate }[] = [];
    if (!bindings.length) return { plan, configuredSources: undefined };
    const snapshot = await inventory();
    const sources = snapshot.sources?.entries.filter(source => source.enabled) ?? [];
    const packages = new Map<string, PluginBinding[]>();
    for (const binding of bindings) {
      const group = packages.get(binding.package_id) ?? [];
      group.push(binding);
      packages.set(binding.package_id, group);
    }
    for (const [packageId, group] of packages) {
      if (snapshot.packages.some(item => item.bundled_state === 'current' && item.manifest?.package_id === packageId
        && item.manifest.plugins.some(plugin => plugin.workspace_host_contract_version !== undefined))) {
        skipped.push(packageId);
        continue;
      }
      const candidates = new Map<string, Candidate>();
      const historical = new Set<string>();
      for (const { manifest, bundled_state } of snapshot.packages) {
        if (manifest?.package_id !== packageId) continue;
        if (bundled_state === 'historical') historical.add(manifest.version);
        else candidates.set(manifest.version, { version: manifest.version, manifest, bundledCurrent: bundled_state === 'current' });
      }
      const current = [...candidates.values()].find(candidate => candidate.bundledCurrent);
      const isUpdate = (candidate: Candidate, binding: PluginBinding) => candidate.version !== binding.package_version
        && comparePluginUpdateCandidates(candidate, { version: binding.package_version,
          bundledCurrent: current?.version === binding.package_version }) < 0;
      const conflicts = new Set<string>();
      for (const source of sources) {
        if (!source.base_url) {
          failures.push(`${packageId} · ${source.source_id}: ${t('plugins.sourceEndpointMissing', source.source_id)}`);
          continue;
        }
        let cursor: string | undefined, revision: string | undefined;
        const pages = new Set<string>();
        const artifacts: Acquisition[] = [];
        try {
          do {
            check();
            const page = await readPluginCatalog(target, source.source_id, packageId, cursor, revision, signal, true);
            revision = page.catalog_revision;
            for (const artifact of page.items) {
              if (artifact.package_id === packageId && !historical.has(artifact.package_version) && group.some(binding =>
                candidates.has(artifact.package_version) || isUpdate({ version: artifact.package_version }, binding))) {
                artifacts.push({ source_id: source.source_id, catalog_revision: revision, source_base_url: source.base_url,
                  source_query: packageId, source_cursor: cursor, artifact });
              }
            }
            cursor = page.next_cursor;
            if (cursor) {
              if (pages.has(cursor) || pages.size >= 100) throw new Error(t('plugins.updateCatalogPagination'));
              pages.add(cursor);
            }
          } while (cursor);
        } catch (error) {
          check();
          failures.push(`${packageId} · ${source.source_id}: ${errorDiagnostic(error)}`);
          continue;
        }
        for (const acquisition of artifacts) {
          const { package_version: version, digest } = acquisition.artifact;
          const previous = candidates.get(version);
          if (!previous) candidates.set(version, { version, acquisition });
          else if (previous.acquisition && previous.acquisition.artifact.digest !== digest
            && JSON.stringify(previous.acquisition.artifact.target) === JSON.stringify(acquisition.artifact.target)) conflicts.add(version);
        }
      }
      for (const version of conflicts) {
        candidates.delete(version);
        failures.push(t('plugins.updateArtifactConflict', `${packageId}@${version}`));
      }
      const newest = [...candidates.values()].sort(comparePluginUpdateCandidates);
      for (const binding of group) {
        const candidate = newest.find(item => isUpdate(item, binding)
          && (!item.manifest || contains(item.manifest, binding)));
        if (candidate) plan.push({ binding, candidate });
      }
    }
    return { plan, configuredSources: sources.length > 0 };
  });
  checkSelection();
  check();
  if (skipped.length) notifications.info(t('plugins.updatesFollowApplication', skipped.join(t('plugins.listSeparator'))));
  if (!plan.length) {
    const message = t(configuredSources === undefined ? 'plugins.updateNoBindings' : configuredSources ? 'plugins.updateNoCandidates' : 'plugins.updateNoSources');
    if (failures.length) await dialogs.warn(message, failures.join('\n'));
    else notifications.info(message);
    return;
  }
  const owner = `${pluginGatewayLabel(target)} · ${scopeLabel}`;
  const preview = (item: typeof plan[number]) => `${item.binding.package_id}/${item.binding.plugin_id} · ${item.binding.package_version} → ${item.candidate.version}`;
  const switchable = plan.some(item => !item.binding.pinned);
  const downloadable = plan.some(item => item.candidate.acquisition);
  if (!switchable && !downloadable) {
    await dialogs.info(t('plugins.updateAllPinned', owner), [...plan.map(preview), ...failures].join('\n'));
    return;
  }
  const { result: mode } = await dialogs.prompt<'update' | 'install'>({
    type: 'info', message: t('plugins.updateConfirm', owner),
    detail: [t('plugins.updateConfirmDescription'), ...plan.map(item => preview(item)
      + (item.binding.pinned ? ` · ${t('plugins.versionPinned')}` : '')
      + (item.candidate.manifest ? ` · ${t('plugins.updateAlreadyInstalled')}` : '')), ...failures].join('\n'),
    buttons: [
      ...(switchable ? [{ label: t('plugins.updateAll'), run: () => 'update' as const }] : []),
      ...(downloadable ? [{ label: t('plugins.installOnly'), run: () => 'install' as const }] : []),
    ],
    cancelButton: true,
  });
  if (!mode) return;
  checkSelection();
  check();
  const selected = plan.filter(item => mode === 'install' || !item.binding.pinned);
  const installs = new Set(selected.flatMap(({ candidate }) => candidate.acquisition ? [candidate.acquisition] : []));
  const failed = new Set<Acquisition>();
  const results: string[] = [];
  for (const acquisition of installs) {
    check();
    try {
      await installPluginAcquisition(target, { ...acquisition, path: '', development_directory: false }, progress, notifications, check);
    } catch (error) {
      failed.add(acquisition);
      failures.push(`${acquisition.artifact.package_id}@${acquisition.artifact.package_version}: ${errorDiagnostic(error)}`);
    }
  }
  check();
  if (mode === 'update') {
    const published = installs.size
      ? (await inventory()).packages.flatMap(item => item.manifest ? [item.manifest] : []) : [];
    const changes = selected.flatMap(({ binding, candidate }) => {
      if (candidate.acquisition && failed.has(candidate.acquisition)) return [];
      const manifest = candidate.manifest ?? published.find(item => item.package_id === binding.package_id && item.version === candidate.version);
      if (!manifest || !contains(manifest, binding)) {
        failures.push(t('plugins.updateMissingPlugin', binding.package_id, binding.plugin_id, candidate.version));
        return [];
      }
      return [{ package_id: binding.package_id, plugin_id: binding.plugin_id, enabled: binding.enabled,
        package_version: candidate.version, fromVersion: binding.package_version }];
    });
    if (changes.length) {
      const applied = await setPluginBindings(scope, target, workspace, quickInput, changes, 'preserve', check, token, signal);
      for (const { binding, configuration } of applied ?? []) {
        const line = `${binding.package_id}/${binding.plugin_id}@${binding.package_version} · ${typeof configuration === 'string' ? configuration : errorDiagnostic(configuration)}`;
        (typeof configuration === 'string' ? results : failures).push(line);
      }
    }
    if (results.length && scope !== 'defaults') results.push(t('plugins.saveNotRuntime'));
  }
  const detail = [...results, ...failures].join('\n');
  if (failures.length) await dialogs.warn(t('plugins.updateIncomplete', owner), detail);
  else if (results.length) await dialogs.info(t('plugins.updateResults', owner), detail);
}
