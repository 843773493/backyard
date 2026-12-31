import type { IInstantiationService } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { t } from '../../../../shared/core/i18n/index.js';
import { HttpRequestError } from '../../../../web/src/api/http.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { workspaceLabels } from '../../../../web/src/components/workspace/workspaceOptions.js';
import type { IDialogService } from '../../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import type { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { listManagementTargets, managementTargetDisplayName, createManagementTargetLifecycle } from '../../workspace/managementTarget.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import type { SourceSettings } from '../sources/editor.js';
import { pickSyncSource, sourceCaption } from '../sources/sourceTree.js';
import { ConfigurationSourceOwner, settingsSourceScope } from '../sources/sourceOwner.js';

export async function syncDefinitions(instantiation: IInstantiationService, source: SourceSettings, kind: 'providers' | 'model_plans' | 'agents' | undefined,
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
    const graph = await owner.listDefinitionSources(originLife.signal);
    checkOrigin();
    const targetUri = document.source_baseline[document.source_key]?.uri;
    const keys = new Set(graph.nodes.filter(node => graph.layer_by_key[node.source_key]
      && (owner.target.gateway_id !== document.gateway_id || node.source_uri !== targetUri)).map(node => node.source_key));
    if (!keys.size) throw new Error(t('configuration.sync.noSource'));
    const targetName = targets.find(item => item.gateway_id === document.gateway_id
      && item.gateway_connection_id === source.location.gateway_connection_id);
    const targetScope = settingsSourceScope(source.location, { layer: document.layer, uri: targetUri });
    const targetWorkspaces = directory.items.filter(item => item.gateway_id === document.gateway_id);
    const targetWorkspace = targetWorkspaces.find(item => item.workspace_id === document.workspace_id);
    const targetLabel = targetName ? managementTargetDisplayName(targetName) : document.gateway_id;
    const workspaceLabel = targetWorkspace ? workspaceLabels(targetWorkspaces)(targetWorkspace) : document.workspace_id;
    const destinationLabel = sourceCaption(document);
    const destination = [targetLabel, workspaceLabel, destinationLabel].join(' · ');
    const origin = await pickSyncSource(instantiation, quick, originLife.token, graph, keys,
      [target.label, workspace.label].join(' · '), destination);
    if (!origin) return false;
    checkOrigin();
    const catalog = await owner.readDefinitionSync(origin.node.source_key, [], originLife.signal);
    checkOrigin();
    const categories: Record<string, string> = {
      providers: t('workbench.settings.modelsProviders'), model_plans: t('workbench.settings.modelPlans'),
      agents: t('configuration.entities.agentsTitle'),
    };
    const items = Object.entries(catalog.labels).map(([id, label]) => {
      const [category, ...parts] = id.split('/');
      return { id, label, category, description: [categories[category], parts.join('/')].join(' · '),
        detail: category === 'providers' && parts.length === 1 ? t('configuration.sync.allProviderModels') : undefined };
    });
    if (!items.length) throw new Error(t('configuration.sync.empty'));
    const selectBatch = async () => {
      let selected = new Set<string>();
      while (true) {
        const choices = items.map(item => ({ ...item, picked: selected.has(item.id) }));
        const chosen = await quick.pick(choices, {
          title: t('configuration.sync.pickDefinitions'), placeHolder: t('configuration.sync.configOnly'),
          // 分类入口定位到本类第一项，只有用户实际勾选的条目才会发给目标。
          activeItem: choices.find(item => item.picked) ?? choices.find(item => item.category === kind),
          canPickMany: true, matchOnDescription: true, ignoreFocusLost: true,
        }, originLife.token);
        if (!chosen?.length) return;
        checkOrigin();
        selected = new Set(chosen.map(item => item.id));
        try {
          const exported = await owner.readDefinitionSync(origin.node.source_key, [...selected], originLife.signal, catalog.source_revision);
          checkOrigin();
          if (!exported.definitions || !Object.keys(exported.definitions).length) throw new Error(t('configuration.sync.empty'));
          const preview = await source.previewDefinitionSync(exported.definitions, originLife.signal);
          checkOrigin();
          return { exported, preview };
        } catch (error) {
          checkOrigin();
          if (!(error instanceof HttpRequestError) || error.status !== 422) throw error;
          const retry = await dialogs.confirm({
            message: t('configuration.sync.invalidSelection'), detail: errorSummary(error),
            primaryButton: t('configuration.sync.reselect'), token: originLife.token,
          });
          if (!retry.confirmed) return;
          checkOrigin();
        }
      }
    };
    const batch = await selectBatch();
    if (!batch) return false;
    const { exported, preview } = batch;
    const captions = (ids: string[]) => ids.map(id => catalog.labels[id] && catalog.labels[id] !== id
      ? `${catalog.labels[id]} (${id.slice(id.indexOf('/') + 1)})` : id).join(', ');
    const details = [
      preview.unchanged.length ? t('configuration.sync.unchanged', captions(preview.unchanged)) : '',
      exported.omitted_paths.length ? t('configuration.sync.omitted', exported.omitted_paths.join(', ')) : '',
      preview.credentials_missing.length ? t('configuration.sync.missingCredentials', captions(preview.credentials_missing)) : '',
    ];
    if (!preview.changed_paths.length) {
      await dialogs.info(t('configuration.sync.noChanges'), details.filter(Boolean).join('\n\n'));
      return false;
    }
    const confirmed = await dialogs.confirm({
      message: t('configuration.sync.confirm'),
      detail: [
        t('configuration.sync.from', `${target.label} · ${workspace.label} · ${origin.label} · ${origin.description}`),
        t('configuration.sync.to', destination),
        t(targetScope === 'backend' ? 'configuration.sync.shared' : 'configuration.sync.workspace'),
        preview.additions.length ? t('configuration.sync.additions', captions(preview.additions)) : '',
        preview.updates.length ? t('configuration.sync.updates', captions(preview.updates)) : '',
        ...details,
        t('configuration.sync.fields', preview.changed_paths.join('\n')),
        preview.shadowed_paths.length ? t('configuration.sync.shadowed', preview.shadowed_paths.join('\n')) : '',
        preview.restart_paths.length ? t('configuration.sync.restart', preview.restart_paths.join('\n'))
          : t(preview.effective_paths.length ? 'configuration.sync.live' : 'configuration.sync.noEffect'),
        t('configuration.sync.configOnly'),
        t('configuration.sync.saveHint'),
      ].filter(Boolean).join('\n\n'),
      primaryButton: t('configuration.sync.apply'),
      token: originLife.token,
    });
    if (!confirmed.confirmed) return false;
    checkOrigin();
    // 对话框打开期间两端都可能变化。来源只核对修订，目标按原 CAS 重验即将接纳的草稿。
    const [, verified] = await Promise.all([
      owner.readDefinitionSync(origin.node.source_key, [], originLife.signal, catalog.source_revision),
      source.preflightDraft(originLife.signal, { jsonc: preview.jsonc }),
    ]);
    checkOrigin();
    if (verified.candidate_digest !== preview.candidate_digest) throw new Error(t('configuration.sync.changed'));
    source.applyDocumentDraft(preview.jsonc);
    return true;
  } finally { originLife.dispose(); }
}
