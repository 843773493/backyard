import { t } from '../../../../shared/core/i18n/index.js';
import { DEFAULT_API_REQUEST_TIMEOUT_MS } from '../../../../web/src/api/http.js';
import type { InstallPluginRequest, PluginInstallOperationDTO, PluginInventoryResultDTO, PluginSourceCatalogDTO, PluginTarget, PluginUninstallResultDTO } from '../../../../web/src/types/protocol_generated/backyard/gateway/v2/service_plugin.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';
import { timeout } from '../../../upstream/src/vs/base/common/async.js';
import { generateUuid } from '../../../upstream/src/vs/base/common/uuid.js';
import type { ServicesAccessor } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { IProgressService, ProgressLocation } from '../../../upstream/src/vs/platform/progress/common/progress.js';
import { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { gateway, GatewayRequestError } from '../../workspace/agentApi.js';
import { createManagementTargetLifecycle, managementGateway } from '../../workspace/managementTarget.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';

type Acquisition = Omit<InstallPluginRequest, keyof PluginTarget | 'operation_id'>;
const activePluginInstallations = new Map<string, Promise<void>>();
export const pluginGatewayLabel = (target: PluginTarget) => t('plugins.nativeGateway', target.gateway_id, target.gateway_connection_id ? t('plugins.connectionSuffix', target.gateway_connection_id) : '');

function requireInstallationOwner(target: PluginTarget, operationId: string, operation: PluginInstallOperationDTO): PluginInstallOperationDTO {
  if (operation.gateway_id !== target.gateway_id || operation.operation_id !== operationId) {
    throw new Error(t('plugins.installationOwnerMismatch', operationId));
  }
  return operation;
}

export async function installPackageFromView(quickInput: IQuickInputService, notifications: INotificationService,
  progress: IProgressService, target: PluginTarget, expectedEntryGatewayId?: string): Promise<void> {
  target = { ...target };
  const lifecycle = createManagementTargetLifecycle(t('plugins.installationTargetChanged'), expectedEntryGatewayId);
  const { check, signal, token } = lifecycle;
  try {
    const type = await quickInput.pick([...(target.gateway_id === lifecycle.entryGatewayId
      ? [{ label: t('plugins.zipFile'), kind: 'zip' }, { label: t('plugins.developmentDirectory'), kind: 'directory' }] : []),
      { label: t('plugins.customSource'), kind: 'source' }, { label: t('plugins.queryInstallation'), kind: 'query' }],
      { title: t('plugins.installationTitle', pluginGatewayLabel(target)), canPickMany: false }, token);
    check();
    if (!type) return;
    if (type.kind === 'query') {
      const operationId = await quickInput.input({ title: t('plugins.operationIdPrompt'), prompt: target.gateway_id }, token);
      check();
      if (operationId) await observeInstallation(progress, notifications, target, operationId);
      return;
    }
    let acquisition: Acquisition;
    if (type.kind === 'source') {
      const inventory = await gateway.request<PluginInventoryResultDTO>('/api/gateway/service-plugins/inventory',
        { method: 'POST', body: JSON.stringify(target), signal });
      check();
      const sources = inventory.sources?.entries.filter(source => source.enabled) ?? [];
      if (!sources.length) { notifications.info(t('plugins.emptySources')); return; }
      const source = await quickInput.pick(sources.map(source => ({ label: source.source_id, source })),
        { title: t('plugins.chooseSource'), canPickMany: false }, token);
      check();
      if (!source) return;
      const query = await quickInput.input({ title: t('plugins.searchPackages'), prompt: source.source.source_id }, token);
      check();
      if (query === undefined) return;
      let cursor: string | undefined, selected: PluginSourceCatalogDTO['items'][number] | undefined, revision: string | undefined;
      while (!selected) {
        const page = await readPluginCatalog(target, source.source.source_id, query, cursor, revision, signal);
        check();
        revision = page.catalog_revision;
        const items = page.items.map(artifact => ({ label: `${artifact.package_id}@${artifact.package_version}`,
          description: artifact.target ? `${artifact.target.os}/${artifact.target.architecture} · ${artifact.target.system_baseline}` : t('plugins.declarativePackage'), artifact }));
        const choice = await quickInput.pick([...items, ...(page.next_cursor ? [{ label: t('plugins.nextPage'), description: '', artifact: undefined }] : [])],
          { title: items.length ? t('plugins.chooseArtifact') : t('plugins.noMatchingPackages'), canPickMany: false }, token);
        check();
        if (!choice) return;
        if (choice.artifact) selected = choice.artifact;
        else cursor = page.next_cursor;
      }
      acquisition = { source_id: source.source.source_id, catalog_revision: revision, artifact: selected,
        development_directory: false, path: '' };
    } else {
      const path = await quickInput.input({ title: t('plugins.nativePathPrompt'), prompt: pluginGatewayLabel(target),
        placeHolder: type.kind === 'directory' ? '/path/to/plugin-directory' : '/path/to/plugin.zip', validateInput: async value =>
          value.trim() && !value.startsWith('/') && !/^[A-Za-z]:[\\/]/.test(value) && !/^\\\\/.test(value) ? t('plugins.nativePathRequired') : null }, token);
      check();
      if (!path) return;
      acquisition = { path, development_directory: type.kind === 'directory', artifact: undefined };
    }
    await installPluginAcquisition(target, acquisition, progress, notifications, check);
  } finally {
    lifecycle.dispose();
  }
}

export async function readPluginCatalog(target: PluginTarget, sourceId: string, query: string, cursor: string | undefined,
  revision: string | undefined, signal: AbortSignal, compatibleOnly = false): Promise<PluginSourceCatalogDTO> {
  const page = await gateway.request<PluginSourceCatalogDTO>('/api/gateway/service-plugins/source-catalog',
    { method: 'POST', body: JSON.stringify({ ...target, source_id: sourceId, query, cursor,
      ...(compatibleOnly ? { compatible_only: true } : {}) }), signal });
  if (page.gateway_id !== target.gateway_id || page.source_id !== sourceId) throw new Error(t('plugins.catalogOwnerMismatch'));
  if (!page.catalog_revision) throw new Error(t('plugins.catalogRevisionMissing'));
  if (revision !== undefined && page.catalog_revision !== revision) {
    throw new Error(t('plugins.catalogRevisionChanged', revision, page.catalog_revision));
  }
  return page;
}

function installationKey(target: PluginTarget, acquisition: Acquisition): string {
  const artifact = acquisition.artifact;
  return JSON.stringify([
    target.gateway_id, target.gateway_connection_id ?? null,
    acquisition.source_id ?? null, acquisition.catalog_revision ?? null,
    artifact ?? [acquisition.development_directory, acquisition.path, acquisition.expected_digest ?? null],
  ]);
}

export async function installPluginAcquisition(target: PluginTarget, acquisition: Acquisition,
  progress: IProgressService, notifications: INotificationService, check: () => void): Promise<void> {
  check();
  const key = installationKey(target, acquisition);
  let pending = activePluginInstallations.get(key);
  if (!pending) {
    pending = Promise.resolve().then(async () => {
      // 受理后只追踪原操作，不撤销或重放安装。
      check();
      const operationId = generateUuid();
      let operation: PluginInstallOperationDTO;
      try {
        operation = requireInstallationOwner(target, operationId, await gateway.request<PluginInstallOperationDTO>(
          '/api/gateway/service-plugins/install',
          { method: 'POST', body: JSON.stringify({ ...target, ...acquisition, operation_id: operationId }) }));
      } catch (error) {
        if (error instanceof GatewayRequestError && error.status >= 400 && error.status < 500 && error.status !== 408) throw error;
        try { operation = await readInstallation(target, operationId); }
        catch (queryError) {
          throw new AggregateError([error, queryError], t('plugins.installationResponseUnknown', errorMessage(error), errorMessage(queryError), operationId, target.gateway_id));
        }
      }
      await observeInstallation(progress, notifications, target, operationId, operation);
    });
    activePluginInstallations.set(key, pending);
  } else {
    notifications.info(t('plugins.installationAlreadyPending'));
  }
  try { await pending; }
  finally {
    if (activePluginInstallations.get(key) === pending) activePluginInstallations.delete(key);
  }
}

async function readInstallation(target: PluginTarget, operationId: string): Promise<PluginInstallOperationDTO> {
  const operation = await gateway.request<PluginInstallOperationDTO>('/api/gateway/service-plugins/install-operation',
    { method: 'POST', body: JSON.stringify({ ...target, operation_id: operationId }) });
  return requireInstallationOwner(target, operationId, operation);
}

function installationFailureText(target: PluginTarget, operation: PluginInstallOperationDTO): string {
  const artifact = operation.artifact;
  const status = operation.status === 'cancelled' ? t('plugins.cancelled')
    : operation.status === 'unknown' ? t('plugins.unknown') : t('plugins.failed');
  if (!artifact) {
    return t('plugins.failureMissingArtifact', status)
      + t('plugins.targetGatewayLine', target.gateway_id, target.gateway_connection_id ? t('plugins.connectionSuffix', target.gateway_connection_id) : '')
      + t('plugins.operationErrorLines', operation.operation_id, operation.error?.trim() || t('plugins.noGatewayDetails'))
      + t('plugins.queryMissingArtifact');
  }
  const packageIdentity = `${artifact.package_id}@${artifact.package_version}`;
  const runtimeTarget = artifact.target;
  const requiredEnvironment = runtimeTarget
    ? `${runtimeTarget.os}/${runtimeTarget.architecture} · ${runtimeTarget.system_baseline}`
      + (runtimeTarget.node ? ` · Node ${runtimeTarget.node.version}/ABI ${runtimeTarget.node.abi}` : '')
      + (runtimeTarget.python ? ` · Python ${runtimeTarget.python.version}/ABI ${runtimeTarget.python.abi}` : '')
    : t('plugins.noRuntimeDeclared');
  const error = operation.error?.trim();
  const nextStep = operation.status === 'unknown'
    ? t('plugins.unknownInstallationNext')
    : operation.status === 'cancelled'
      ? t('plugins.cancelledInstallationNext')
      : t('plugins.failedInstallationNext');
  return t('plugins.installationFailure', status, packageIdentity, target.gateway_id)
    + `${target.gateway_connection_id ? t('plugins.connectionSuffix', target.gateway_connection_id) : ''}`
    + t('plugins.operationRuntimeLines', operation.operation_id, requiredEnvironment)
    + t('plugins.errorNextLines', error || t('plugins.noGatewayDetails'), nextStep);
}

async function observeInstallation(progress: IProgressService, notifications: INotificationService,
  target: PluginTarget, operationId: string, initial?: PluginInstallOperationDTO): Promise<void> {
  await progress.withProgress({ location: ProgressLocation.Notification,
    title: t('plugins.installProgressTitle', pluginGatewayLabel(target), operationId), cancellable: true }, async reporter => {
    const deadline = performance.now() + DEFAULT_API_REQUEST_TIMEOUT_MS;
    let operation = initial ?? await readInstallation(target, operationId);
    while (operation.status === 'pending' || operation.status === 'running') {
      reporter.report({ message: operation.cancel_requested ? t('plugins.settlingCancellation') : t('plugins.installing') });
      if (performance.now() >= deadline) throw new Error(t('plugins.installationTimeout', operationId));
      await timeout(300);
      operation = await readInstallation(target, operationId);
    }
    if (operation.status !== 'succeeded') throw new Error(installationFailureText(target, operation));
    if (!operation.artifact?.package_id || !operation.artifact.package_version) {
      throw new Error(t('plugins.successArtifactMissing', pluginGatewayLabel(target), operationId));
    }
    notifications.info(t('plugins.installationSucceeded', pluginGatewayLabel(target), operation.artifact.package_id, operation.artifact.package_version));
  }, () => { void gateway.request('/api/gateway/service-plugins/cancel-install',
    { method: 'POST', body: JSON.stringify({ ...target, operation_id: operationId }) })
    .catch(error => notifications.error(t('plugins.cancellationUnknown', operationId, errorMessage(error)))); });
}

export async function installServicePluginPackage(accessor: ServicesAccessor, explicitTarget?: PluginTarget): Promise<void> {
  const quickInput = accessor.get(IQuickInputService), notifications = accessor.get(INotificationService);
  const progress = accessor.get(IProgressService);
  const frozen = explicitTarget ? { ...explicitTarget } : undefined;
  await workspaceContext.ensureReady();
  const target = frozen ?? managementGateway('extensions');
  await installPackageFromView(quickInput, notifications, progress,
    { gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id });
}

export async function uninstallPackageFromView(quickInput: IQuickInputService, notifications: INotificationService, target: PluginTarget,
  packageId: string, version: string, lifecycle: ReturnType<typeof createManagementTargetLifecycle>): Promise<void> {
  target = { ...target };
  lifecycle.check();
  const confirm = await quickInput.pick([{ label: t('plugins.cancel'), accept: false }, { label: t('plugins.uninstallPackage'), accept: true,
    description: t('plugins.uninstallConfirmationDetail', packageId, version, pluginGatewayLabel(target)) }],
  { title: t('plugins.uninstallTitle', pluginGatewayLabel(target)), canPickMany: false }, lifecycle.token);
  lifecycle.check();
  if (!confirm?.accept) return;
  const result = await gateway.request<PluginUninstallResultDTO>('/api/gateway/service-plugins/uninstall', {
    method: 'POST', body: JSON.stringify({ ...target, package_id: packageId, package_version: version }),
  });
  if (!result.uninstalled || result.package_id !== packageId || result.package_version !== version) {
    throw new Error(t('plugins.uninstallReceiptMismatch', pluginGatewayLabel(target), packageId, version));
  }
  notifications.info(t('plugins.uninstalled', pluginGatewayLabel(target), packageId, version));
}
