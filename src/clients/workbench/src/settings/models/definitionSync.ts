import { t } from '../../../../shared/core/i18n/index.js';
import { workspaceLabels } from '../../../../web/src/components/workspace/workspaceOptions.js';
import type { IDialogService } from '../../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { listManagementTargets, managementTargetDisplayName, createManagementTargetLifecycle } from '../../workspace/managementTarget.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import type { SourceSettings } from '../sources/editor.js';
import { ConfigurationSourceOwner, settingsSourceScope } from '../sources/sourceOwner.js';

export async function syncDefinitions(source: SourceSettings, kind: 'providers' | 'model_plans' | 'agents',
  quick: IQuickInputService, dialogs: IDialogService, lifetime: ReturnType<typeof createManagementTargetLifecycle>,
  checkView: () => void): Promise<boolean> {
  const document = source.document;
  if (!('workspace_id' in document)) throw new Error(t('configuration.entities.workspaceRequired'));
  const key = source.workspaceDraftKey(document);
  const check = () => {
    checkView();
    const current = source.document;
    if (!('workspace_id' in current) || !current.writable || source.saving || source.pendingSubmission
      || source.workspaceDraftKey(current) !== key || current.active_revision !== document.active_revision
      || current.active_digest !== document.active_digest) throw new Error(t('configuration.sync.changed'));
  };
  const { signal, token } = lifetime;
  check();
  const [targets, directory] = await Promise.all([listManagementTargets(signal), workspaceContext.readDirectory(signal)]);
  check();
  const target = await quick.pick(targets.map(target => ({
    label: managementTargetDisplayName(target), description: target.gateway_connection_id ?? target.gateway_id,
    detail: target.status ? t(`gateway.connections.status.${target.status}`) : target.connection_error ?? undefined, target,
  })), { title: t('configuration.sync.pickTarget'), matchOnDescription: true, ignoreFocusLost: true }, token);
  if (!target) return false;
  check();
  const originLife = createManagementTargetLifecycle(t('configuration.sync.changed'), lifetime.entryGatewayId, target.target, signal);
  const checkOrigin = () => { originLife.signal.throwIfAborted(); originLife.check(); check(); };
  try {
    checkOrigin();
    const workspaces = directory.items.filter(item => item.gateway_id === target.target.gateway_id);
    if (!workspaces.length) throw new Error(t('plugins.noWorkspaces'));
    const labelWorkspace = workspaceLabels(workspaces);
    const workspace = await quick.pick(workspaces.map(workspace => ({
      label: labelWorkspace(workspace), description: workspace.status, detail: workspace.workspace_id, workspace,
    })), { title: t('configuration.sync.pickWorkspace'), matchOnDescription: true, ignoreFocusLost: true }, originLife.token);
    if (!workspace) return false;
    checkOrigin();
    const owner = new ConfigurationSourceOwner({ ...target.target, workspace_id: workspace.workspace.workspace_id });
    const { sources } = await owner.list(originLife.signal);
    checkOrigin();
    const targetUri = document.source_baseline[document.source_key]?.uri;
    const available = sources.filter(item => item.source_key && item.presence === 'present' && item.layer !== 'runtime_override'
      && (owner.target.gateway_id !== document.gateway_id || item.uri !== targetUri));
    if (!available.length) throw new Error(t('configuration.sync.noSource'));
    const origin = await quick.pick(available.map(item => ({
      label: t(item.layer === 'inline' ? 'workbench.settings.builtInSource'
        : settingsSourceScope(owner.target, item) === 'workspace' ? 'workbench.settings.workspaceSettings' : 'settings.category.backend'),
      description: item.source_key!,
      detail: item.uri ?? undefined,
    })), { title: t('configuration.sync.pickSource'), matchOnDescription: true, ignoreFocusLost: true }, originLife.token);
    if (!origin) return false;
    checkOrigin();
    const catalog = await owner.readDefinitionSync(origin.description, kind, [], originLife.signal);
    checkOrigin();
    const items = Object.entries(catalog.labels).map(([id, label]) => ({
      id, label, description: id,
      detail: kind === 'providers' && !id.includes('/') ? t('configuration.sync.allProviderModels') : undefined,
    }));
    if (!items.length) throw new Error(t('configuration.sync.empty'));
    const chosen = await quick.pick(items, {
      title: t('configuration.sync.pickDefinitions'), placeHolder: t('configuration.sync.configOnly'),
      canPickMany: true, matchOnDescription: true, ignoreFocusLost: true,
    }, originLife.token);
    if (!chosen?.length) return false;
    checkOrigin();
    const exported = await owner.readDefinitionSync(origin.description, kind, chosen.map(item => item.id), originLife.signal);
    checkOrigin();
    if (!exported.definitions || !Object.keys(exported.definitions).length) throw new Error(t('configuration.sync.empty'));
    const preview = await source.previewDefinitionSync(kind, exported.definitions, originLife.signal);
    checkOrigin();
    const targetName = targets.find(item => item.gateway_id === document.gateway_id
      && item.gateway_connection_id === source.location.gateway_connection_id);
    const targetScope = settingsSourceScope(source.location, { layer: document.layer, uri: targetUri });
    const captions = (ids: string[]) => ids.map(id => catalog.labels[id] && catalog.labels[id] !== id
      ? `${catalog.labels[id]} (${id})` : id).join(', ');
    const confirmed = await dialogs.confirm({
      message: t('configuration.sync.confirm'),
      detail: [
        t('configuration.sync.from', `${target.label} · ${workspace.label} · ${origin.description}`),
        t('configuration.sync.to', `${targetName ? managementTargetDisplayName(targetName) : document.gateway_id} · ${source.location.name} · ${document.source_key}`),
        t(targetScope === 'backend' ? 'configuration.sync.shared' : 'configuration.sync.workspace'),
        preview.additions.length ? t('configuration.sync.additions', captions(preview.additions)) : '',
        preview.updates.length ? t('configuration.sync.updates', captions(preview.updates)) : '',
        t('configuration.sync.configOnly'),
        preview.credentials_missing.length ? t('configuration.sync.missingCredentials', captions(preview.credentials_missing)) : '',
        t('configuration.sync.saveHint'),
      ].filter(Boolean).join('\n\n'),
      primaryButton: t('configuration.sync.apply'),
      token: originLife.token,
    });
    if (!confirmed.confirmed) return false;
    checkOrigin();
    source.applyDocumentDraft(preview.jsonc);
    return true;
  } finally { originLife.dispose(); }
}
