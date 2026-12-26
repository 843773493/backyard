import type { PluginInventoryResultDTO, PluginTemplateContribution as Template } from '@backyard/protocol/json/gateway/v2/service_plugin';
import type { GatewayWorkspaceRequestTarget as Target } from '../../../../web/src/api/workspaceIdentity.js';
import { getChannelSnapshot } from '../../../../web/src/api/gateway/channels.js';
import { createPersistentTask, listPersistentTasks, type PersistentTaskConfigurationDTO } from '../../../../web/src/api/persistentTasks.js';
import { definitionValue } from '../../../../web/src/components/settings/configurationDefinition.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';
import { t } from '../../../../shared/core/i18n/index.js';
import { Button } from '../../../upstream/src/vs/base/browser/ui/button/button.js';
import { defaultButtonStyles } from '../../../upstream/src/vs/platform/theme/browser/defaultStyles.js';
import type { DisposableStore } from '../../../upstream/src/vs/base/common/lifecycle.js';
import { parse } from '../../../upstream/src/vs/base/common/json.js';
import type { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import type { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import type { IQuickInputService } from '../../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { gateway } from '../../workspace/agentApi.js';
import { createManagementTargetLifecycle } from '../../workspace/managementTarget.js';
import { sourceAgentEntries } from '../../settings/models/agents.js';
import { sourceModelChoices, sourcePlanChoices, sourcePlanOptions, modelPlansPath } from '../../settings/models/modelPlans.js';
import { ConfigurationSourceOwner, sourceBaseline, sourceDocumentPath, sourceStatus } from '../../settings/sources/sourceOwner.js';
import { choosePluginWorkspace, saveSourceEdit, updateJsonc } from '../../settings/sources/pluginConfiguration.js';
import type { PluginEditorInput } from './pluginEditor.js';
import type { PackagePlugin, PluginScope } from './pluginScope.js';

type Services = { quickInput: IQuickInputService; commands: ICommandService; notifications: INotificationService };
type Preview = { detail: string; apply(): Promise<string> };
type Context = Services & { target: Target; signal: AbortSignal };

export function renderPluginTemplates(overview: HTMLElement, input: PluginEditorInput, plugin: PackagePlugin, state: PluginScope,
  lifetime: DisposableStore, notifications: INotificationService, commands: ICommandService, quickInput: IQuickInputService) {
  const templates = plugin.contributes?.templates;
  if (!templates?.length) return;
  const button = lifetime.add(new Button(overview, { ...defaultButtonStyles, secondary: true }));
  button.label = t('plugins.templates.preview', templates.length);
  const findSource = (inventory?: PluginInventoryResultDTO) => inventory?.packages.find(item =>
    item.manifest?.package_id === input.packageId && item.manifest.version === input.version);
  const digest = findSource(state.inventory)?.digest;
  const binding = state.binding(input.packageId, input.pluginId);
  lifetime.add(button.onDidClick(async () => {
    button.enabled = false;
    try {
      const target = input.workspace ?? await choosePluginWorkspace(input.target, quickInput, state.lifecycle.token);
      if (!target) return;
      await previewPluginTemplates({ notifications, commands, quickInput }, target, templates, async () => {
        const inventory = await gateway.request<PluginInventoryResultDTO>('/api/gateway/service-plugins/inventory', {
          method: 'POST', target: input.target, body: JSON.stringify(input.target), signal: state.lifecycle.signal,
        });
        state.lifecycle.check();
        if (!digest || digest !== findSource(inventory)?.digest ||
          JSON.stringify(binding) !== JSON.stringify(state.binding(input.packageId, input.pluginId))) {
          throw new Error(t('plugins.templates.changed'));
        }
      });
    } catch (error) { notifications.error(errorMessage(error)); }
    finally { if (!state.lifecycle.signal.aborted) button.enabled = true; }
  }));
}

/** 仅按明确选取的子集排序。依赖未选中时不能偷偷创建或绑定同名对象。 */
function orderedSelection(selected: Template[]) {
  const pending = new Map(selected.map(item => [item.id, item]));
  const result: Template[] = [];
  for (const item of selected) {
    const missing = item.depends_on.filter(id => !pending.has(id));
    if (missing.length) throw new Error(t('plugins.templates.missing', item.id, missing.join(', ')));
  }
  while (pending.size) {
    const next = [...pending.values()].find(item => !item.depends_on.some(id => pending.has(id)));
    if (!next) throw new Error(t('plugins.templates.cycle', [...pending.keys()].join(', ')));
    result.push(next);
    pending.delete(next.id);
  }
  return result;
}

export async function previewPluginTemplates(services: Services, target: Target, templates: readonly Template[], verifySource: () => Promise<void>) {
  const { quickInput, notifications } = services;
  const lifecycle = createManagementTargetLifecycle(t('plugins.operationTargetChanged'));
  const context = { ...services, target, signal: lifecycle.signal };
  const owner = target.gateway_id + ' · ' + target.workspace_id;
  const completed = new Set<string>();
  try {
    const selected = await quickInput.pick(templates.map(item => ({ label: item.name, description: item.kind + ' · ' + item.id,
      detail: item.depends_on.length ? t('plugins.templates.requires', item.depends_on.join(', ')) : undefined, item })),
    { canPickMany: true, title: t('plugins.templates.preview', templates.length), placeHolder: owner }, lifecycle.token);
    if (!selected?.length) return;
    const items = orderedSelection(selected.map(row => row.item));
    for (const item of items) {
      try {
        lifecycle.check();
        if (item.format_version !== 1 || !item.values) throw new Error(t('plugins.templates.changed'));
        const missing = item.depends_on.filter(id => !completed.has(id));
        if (missing.length) throw new Error(t('plugins.templates.missing', item.id, missing.join(', ')));
        const connection = item.kind === 'mcp' || item.kind === 'channel';
        const preview = connection ? await connectionPreview(context, item)
          : item.kind === 'persistent_task' ? await taskPreview(context, item) : await configurationPreview(context, item);
        if (!preview) break;
        const choice = await quickInput.pick([{ label: t('plugins.cancel') },
          { label: t(connection ? 'plugins.templates.open' : 'plugins.templates.confirm', item.name), detail: preview.detail, apply: true }],
        { title: owner + ' · ' + item.name, placeHolder: t('plugins.templates.warning') }, lifecycle.token);
        if (!choice?.apply) break;
        await verifySource();
        lifecycle.check();
        const result = await preview.apply();
        if (!connection) completed.add(item.id);
        notifications.info(item.name + ' · ' + result);
      } catch (error) {
        notifications.error(item.name + ' · ' + errorMessage(error));
      }
    }
  } finally { lifecycle.dispose(); }
}

async function configurationPreview({ target, quickInput, signal }: Context, item: Template): Promise<Preview | undefined> {
  const owner = new ConfigurationSourceOwner(target);
  const sources = (await owner.list(signal)).sources.filter(source => source.layer === 'workspace' && source.source_key);
  if (sources.length !== 1) throw new Error(t('plugins.noWritableScopeSource'));
  const document = await owner.read(sources[0].source_key!, undefined, signal);
  if (!('workspace_id' in document) || !document.writable) throw new Error(t('plugins.sourceReadOnly', document.source_key));
  const draft = parse(document.jsonc);
  const values: Record<string, unknown> = item.values!;
  let path: string[], value: unknown;
  if (item.kind === 'agent' || item.kind === 'model_plan') {
    const agent = item.kind === 'agent';
    const entries = agent ? sourceAgentEntries(draft, document) : sourcePlanChoices(draft, document);
    const name = (await quickInput.input({ title: item.name, prompt: t('configuration.entities.name'), value: item.name,
      validateInput: async name => !name.trim() ? t('configuration.entities.required')
        : entries.some(existing => existing.name === name.trim()) ? t('plugins.templates.duplicate', name.trim()) : undefined }))?.trim();
    if (!name) return;
    if (agent) {
      const options = sourcePlanOptions(draft, document);
      if (!options.length) throw new Error(t('plugins.templates.missing', item.id, 'model_plan'));
      const plan = await quickInput.pick(options.map(plan => ({ ...plan, detail: plan.id })), { title: t('configuration.plan.agentDefault') });
      if (!plan) return;
      path = ['agents', 'agent-' + crypto.randomUUID()];
      value = { name, description: values.description, model_plan_id: plan.id, instructions: { system_prompt: values.system_prompt },
        tools: { denylist: ['all'], allowlist: [] } };
    } else {
      const options = sourceModelChoices(draft, document);
      const models = [];
      const count = 1 + Number(values.fallback_count ?? 0);
      for (let index = 0; index < count; index++) {
        if (!options.length) throw new Error(t('plugins.templates.missing', item.id, 'Provider / Model'));
        const choice = await quickInput.pick(options.map(model => ({ label: model.name || model.model || model.reference.model_id,
          description: model.providerName, detail: model.reference.provider_id + ' / ' + model.reference.model_id, model })),
        { title: t('plugins.templates.model', index + 1, count) });
        if (!choice) return;
        models.push(choice.model.reference);
        options.splice(options.indexOf(choice.model), 1);
      }
      path = [...modelPlansPath, 'plan-' + crypto.randomUUID()];
      value = { name, primary: models[0], fallbacks: models.slice(1) };
    }
  } else if (item.kind === 'skill_set') {
    path = ['resources', 'skill_sources', 'bundled_groups'];
    const current = definitionValue(document.source_effective, path);
    if (!Array.isArray(current) || !Array.isArray(values.bundled_groups)) throw new Error(t('plugins.templates.changed'));
    value = [...new Set([...current, ...values.bundled_groups])];
  } else if (item.kind === 'configuration') {
    path = ['ui', 'auto_summarize'];
    value = values.auto_summarize;
  } else throw new Error(t('plugins.templates.changed'));
  const before = definitionValue(document.source_effective, path);
  const text = updateJsonc(document.jsonc, sourceDocumentPath(target, path), value);
  const intent = owner.intent(document.source_key, text, sourceBaseline(document));
  const preview = await owner.preflight(intent, signal);
  return { detail: document.source_key + ' · ' + path.join('.') + ' · ' + JSON.stringify(before ?? null) + ' → ' + JSON.stringify(value),
    async apply() {
      const latest = await owner.preflight(intent, signal);
      if (latest.candidate_digest !== preview.candidate_digest) throw new Error(t('plugins.templates.changed'));
      const saved = await saveSourceEdit(owner, intent);
      if ('error' in saved) throw saved.error;
      const edit = saved.document.edit;
      if (!edit?.source_saved || !edit.layer_imported) throw new Error(sourceStatus(saved.document));
      return sourceStatus(saved.document);
    } };
}

async function connectionPreview({ target, commands, signal }: Context, item: Template): Promise<Preview> {
  const route = { gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id };
  const values = item.values!;
  const provider = async () => {
    const snapshot = await getChannelSnapshot(route, signal);
    const matches = snapshot.providers.filter(row => row.identity?.provider_id === values.platform);
    if (matches.length !== 1 || !matches[0].registration_methods.length || !snapshot.writable_source_keys.length) {
      throw new Error(t('plugins.templates.missing', item.id, String(values.platform)));
    }
    return JSON.stringify([matches[0].identity, matches[0].registration_methods, snapshot.configuration_revision]);
  };
  const identity = item.kind === 'channel' ? await provider() : undefined;
  return { detail: String(values.authorization) + ' · ' + (identity ?? values.transport), async apply() {
    if (identity) {
      if (identity !== await provider()) throw new Error(t('plugins.templates.changed'));
      await commands.executeCommand('backyard.settings.channels', { ...route, name: route.gateway_id,
        connection_kind: route.gateway_connection_id ? 'remote_gateway' : 'local' });
    } else await commands.executeCommand('backyard.mcp.fromTemplate', target, item.name);
    return t('plugins.templates.unconnected');
  } };
}

async function taskPreview({ target, quickInput, signal }: Context, item: Template): Promise<Preview | undefined> {
  const values = item.values!;
  const uri = (await quickInput.input({ title: item.name, prompt: t('tasks.editor.workThread') }))?.trim();
  if (!uri) return;
  const timezone = (await quickInput.input({ title: item.name, value: values.timezone, prompt: t('plugins.templates.timezone'),
    validateInput: async zone => {
      try { new Intl.DateTimeFormat(undefined, { timeZone: zone }); }
      catch { return t('plugins.templates.timezone'); }
      return undefined;
    } }))?.trim();
  if (!timezone) return;
  const [hour, minute] = String(values.daily_at).split(':').map(Number);
  const configuration: PersistentTaskConfigurationDTO = {
    name: item.name, trigger: { type_id: 'builtin.cron', version: '1', expression: [minute, hour, '* * *'].join(' '), timezone },
    condition: { type_id: 'builtin.always', version: '1' },
    context: { type_id: 'builtin.literal', version: '1', content: values.content, mode: 'event' },
    action: { type_id: 'builtin.runtime_source', version: '1', target_uri: uri, delivery_mode: values.delivery_mode },
    policies: { completion: 'continuous', misfire: 'skip', match_mode: 'each_match' },
  };
  const checkName = async () => {
    if ((await listPersistentTasks(0, target, signal)).items.some(task => task.configuration?.name === item.name)) {
      throw new Error(t('plugins.templates.duplicate', item.name));
    }
  };
  await checkName();
  return { detail: t('plugins.templates.schedule', values.daily_at, timezone, uri, values.delivery_mode, values.content), async apply() {
    await checkName();
    const key = crypto.randomUUID();
    try {
      const task = await createPersistentTask(0, target, configuration, key, signal, false);
      return task.task_id + ' · ' + task.lifecycle;
    } catch (error) {
      throw new Error(t('plugins.templates.taskUnconfirmed', key, errorMessage(error)), { cause: error });
    }
  } };
}
