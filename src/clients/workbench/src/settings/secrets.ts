import { t } from '../../../shared/core/i18n/index.js';
import { SecretsClient } from '../../../web/src/api/secrets.js';
import { HttpRequestError } from '../../../web/src/api/http.js';
import type { GatewayRequestTarget } from '../../../web/src/api/workspaceIdentity.js';
import type { SecretBinding, SecretMetadataDTO, GatewaySecretsDTO, UpdateSecretRequest } from '@backyard/protocol/json/gateway/v2/secrets';
import type { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import type { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { IStorageService, StorageScope, StorageTarget } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { generateUuid } from '../../upstream/src/vs/base/common/uuid.js';
import { createManagementTargetLifecycle, listManagementTargets, managementTargetDisplayName } from '../workspace/managementTarget.js';

type Lifetime = ReturnType<typeof createManagementTargetLifecycle>;
const reference = (item: SecretMetadataDTO) => 'secret:' + item.id;
type SecretCreation = { kind: 'create'; id: string };

function creationKey(target: GatewayRequestTarget): string {
  return 'backyard.secrets.creations.' + JSON.stringify([target.gateway_id, target.gateway_connection_id ?? null]);
}
function pendingCreations(storage: IStorageService, target: GatewayRequestTarget): SecretCreation[] {
  return storage.getObject<SecretCreation[]>(creationKey(target), StorageScope.WORKSPACE, []);
}
function writeCreations(storage: IStorageService, target: GatewayRequestTarget, items: SecretCreation[]): void {
  if (items.length) storage.store(creationKey(target), items, StorageScope.WORKSPACE, StorageTarget.MACHINE);
  else storage.remove(creationKey(target), StorageScope.WORKSPACE);
}
function forgetCreation(storage: IStorageService, target: GatewayRequestTarget, id: string): void {
  writeCreations(storage, target, pendingCreations(storage, target).filter(item => item.id !== id));
}
function isWriteRejected(error: unknown): boolean {
  return error instanceof HttpRequestError && [400, 401, 403, 404, 409, 422].includes(error.status);
}

async function recoverCreation(client: SecretsClient, target: GatewayRequestTarget, id: string,
  quick: IQuickInputService, lifetime: Lifetime, storage: IStorageService): Promise<SecretMetadataDTO | undefined> {
  // 只查询原目标元数据；同 ID 存在证明资源已创建，不重发原写入。
  const { items } = await client.list(); lifetime.check();
  const item = items.find(item => item.id === id);
  if (!item) throw new Error(t('settings.secrets.creationNotFound', id));
  const accepted = await quick.pick([{ label: item.name, description: reference(item),
    detail: t('settings.secrets.revision', item.revision, item.updated_at) }],
  { title: t('settings.secrets.creationRecovered'), placeHolder: t('settings.secrets.confirmRecovered') }, lifetime.token);
  lifetime.check(); if (!accepted) return;
  forgetCreation(storage, target, id);
  return item;
}

async function targetName(target: GatewayRequestTarget, lifetime: Lifetime): Promise<string> {
  const targets = await listManagementTargets(lifetime.signal);
  lifetime.check();
  const matches = targets.filter(item => item.gateway_id === target.gateway_id
    && (!target.gateway_connection_id || item.gateway_connection_id === target.gateway_connection_id));
  if (matches.length !== 1) throw new Error(t('workbench.settings.targetOffline'));
  return [managementTargetDisplayName(matches[0]), target.gateway_id].join(' · ');
}

export function bindingLabel(binding: SecretBinding): string {
  return [binding.workspace_id, binding.provider_id, binding.username, binding.server_id, binding.header_name,
    binding.package_id, binding.package_version, binding.plugin_id, binding.layer, binding.parameter,
    binding.version, binding.target].filter(Boolean).join(' · ');
}

export function credentialDetails(item: SecretMetadataDTO): string {
  return [t(`settings.secrets.${item.purpose}`), t('settings.secrets.revision', item.revision, item.updated_at),
    ...item.bindings.map(bindingLabel), t('settings.secrets.unknownScope')].join(' · ');
}

async function inputSecret(purpose: string, title: string, prompt: string, quick: IQuickInputService, lifetime: Lifetime) {
  const input = (label: string) => quick.input({ title, password: true, prompt: label,
    validateInput: async value => value.length ? undefined : t('configuration.entities.required') }, lifetime.token);
  let username: string | undefined;
  if (purpose === 'website') {
    username = await input(t('settings.secrets.account', prompt));
    lifetime.check(); if (username === undefined) return;
  }
  const password = await input(prompt);
  lifetime.check();
  if (password !== undefined) return username === undefined ? password : JSON.stringify({ username, password });
}

async function createSecret(client: SecretsClient, target: GatewayRequestTarget, nameOfTarget: string,
  quick: IQuickInputService, lifetime: Lifetime, storage: IStorageService, purpose: string, bindings: SecretBinding[],
  beforeWrite?: () => Promise<void>): Promise<string | undefined> {
  const title = [t('settings.secrets.create'), t(`settings.secrets.${purpose}`), ...bindings.map(bindingLabel)].join(' · ');
  const name = await quick.input({ title, prompt: t('settings.secrets.name'),
    validateInput: async value => value.trim() && value.length <= 128 ? undefined : t('configuration.entities.required') }, lifetime.token);
  lifetime.check(); if (name === undefined) return;
  let password = await inputSecret(purpose, title, t('settings.secrets.target', nameOfTarget), quick, lifetime);
  try {
    lifetime.check(); if (password === undefined) return;
    await beforeWrite?.();
    lifetime.check();
    const id = 'sec_' + generateUuid().replaceAll('-', '');
    // 展示存储只留原路由和 ID；密码、摘要及请求正文不进入恢复记录。
    writeCreations(storage, target, [...pendingCreations(storage, target), { kind: 'create', id }]);
    await storage.flush();
    lifetime.check();
    let item: SecretMetadataDTO;
    try { item = await client.create({ id, name: name.trim(), value: password, purpose, bindings }); }
    catch (error) {
      if (isWriteRejected(error)) {
        forgetCreation(storage, target, id);
        throw error;
      }
      throw new Error(`${t('settings.secrets.creationUnknown', id)}\n${error instanceof Error ? error.message : String(error)}`, { cause: error });
    }
    forgetCreation(storage, target, id);
    lifetime.check(); return reference(item);
  } finally { password = undefined; }
}

async function writeSecret(client: SecretsClient, item: SecretMetadataDTO, write: () => Promise<GatewaySecretsDTO>) {
  try { return await write(); }
  catch (error) {
    // 当前状态不证明原更新／删除已成功；禁止自动重放。
    const current = await client.list().catch(readError => { throw new AggregateError([error, readError],
      [error, readError].map(cause => cause instanceof Error ? cause.message : String(cause)).join('\n')); });
    if (isWriteRejected(error)) throw error;
    const latest = current.items.find(entry => entry.id === item.id);
    throw new Error(`${t('settings.secrets.writeUnknown', item.id, latest
      ? t('settings.secrets.revision', latest.revision, latest.updated_at) : t('settings.secrets.currentMissing'))}\n${error instanceof Error ? error.message : String(error)}`, { cause: error });
  }
}

export type CredentialUse = { purpose: 'model'; target: string; provider_id: string } | { purpose: 'proxy'; target: string; username: string };

/** 选择前展示精确目的地；复用到新目的地时须单独确认，不能凭现有引用扩权。 */
export async function chooseCredential(target: GatewayRequestTarget, quick: IQuickInputService, parent: Lifetime,
  storage: IStorageService, binding: CredentialUse, options: { beforeWrite?: () => Promise<void>; vaultOnly?: boolean } = {}): Promise<string | undefined> {
  const lifetime = createManagementTargetLifecycle(t('workbench.settings.reopenSource'), parent.entryGatewayId, target, parent.signal);
  try {
    const client = new SecretsClient(target, lifetime.signal);
    const name = await targetName(target, lifetime);
    const { items } = await client.list(); lifetime.check();
    const candidates = items.filter(item => item.purpose === binding.purpose);
    const destination = bindingLabel(binding);
    const selected = await quick.pick([
      ...pendingCreations(storage, target).filter(operation => !items.some(item => item.id === operation.id && item.purpose !== binding.purpose))
        .map(item => ({ label: t('settings.secrets.queryCreation'), description: item.id, action: 'recover:' + item.id })),
      ...candidates.map(item => ({ label: `$(key) ${item.name}`, description: reference(item), detail: credentialDetails(item), action: reference(item) })),
      { label: t('settings.secrets.create'), detail: destination, action: 'create' },
      ...(binding.purpose === 'model' && !options.vaultOnly ? [
        { label: t('settings.secrets.environment'), action: 'environment' },
        { label: t('configuration.entities.noAuthentication'), action: 'none' },
      ] : []),
    ], { title: `${t(`settings.secrets.${binding.purpose}`)} · ${name}`, placeHolder: destination,
      matchOnDescription: true, matchOnDetail: true }, lifetime.token);
    lifetime.check(); if (!selected) return;
    if (selected.action === 'none') return '';
    if (selected.action === 'environment') {
      const value = await quick.input({ title: t('settings.secrets.environment'), prompt: t('configuration.entities.environmentReference'),
        validateInput: async value => /^(?:[A-Za-z_][A-Za-z0-9_]*|env:[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\})$/.test(value.trim()) ? undefined : t('configuration.entities.environmentRequired') }, lifetime.token);
      lifetime.check(); if (value === undefined) return;
      return '${' + value.trim().replace(/^env:/, '').replace(/^\$\{(.+)\}$/, '$1') + '}';
    }
    if (!binding.target.trim() || (binding.purpose === 'proxy' && !binding.username.trim())) throw new Error(t('settings.secrets.destinationRequired'));
    if (selected.action === 'create') return await createSecret(client, target, name, quick, lifetime, storage, binding.purpose, [binding], options.beforeWrite);
    const item = selected.action.startsWith('recover:')
      ? await recoverCreation(client, target, selected.action.slice(8), quick, lifetime, storage)
      : candidates.find(entry => reference(entry) === selected.action);
    if (!item) return;
    if (item.purpose !== binding.purpose) throw new Error(t('settings.secrets.invalidReference'));
    if (!item.bindings.some(entry => entry.target === binding.target &&
      (binding.purpose === 'model' ? entry.provider_id === binding.provider_id : entry.username === binding.username))) {
      const accepted = await quick.pick([{ label: t('settings.secrets.bind', item.name), detail: destination }],
        { title: name, placeHolder: t('settings.secrets.confirmBinding') }, lifetime.token);
      lifetime.check(); if (!accepted) return;
      await options.beforeWrite?.();
      lifetime.check();
      await writeSecret(client, item, () => client.update(item.id, { expected_revision: item.revision, name: item.name,
        replace_bindings: { items: [...item.bindings, binding] } }));
      lifetime.check();
    }
    forgetCreation(storage, target, item.id);
    return reference(item);
  } finally { lifetime.dispose(); }
}

export async function manageSecrets(target: GatewayRequestTarget, quick: IQuickInputService, dialogs: IDialogService,
  storage: IStorageService, selectedId?: string): Promise<void> {
  const lifetime = createManagementTargetLifecycle(t('workbench.settings.reopenSource'), undefined, target);
  const client = new SecretsClient(target, lifetime.signal);
  try {
    const nameOfTarget = await targetName(target, lifetime);
    let snapshot = await client.list();
    do {
      lifetime.check();
      const options = [
        ...['model', 'proxy', ...(target.workspace_id ? ['website'] : [])].map(purpose => ({
          label: t('settings.secrets.create') + ' · ' + t(`settings.secrets.${purpose}`), purpose, item: undefined })),
        ...pendingCreations(storage, target).map(operation => ({ label: t('settings.secrets.queryCreation'),
          description: operation.id, item: undefined, recoveryId: operation.id })),
        ...snapshot.items.map(item => ({ label: `$(key) ${item.name}`, description: reference(item), detail: credentialDetails(item), item })),
      ];
      const selected = selectedId ? options.find(option => option.item?.id === selectedId) : await quick.pick(options,
        { title: t('settings.secrets.manage'), placeHolder: t('settings.secrets.target', nameOfTarget),
          matchOnDescription: true, matchOnDetail: true }, lifetime.token);
      lifetime.check();
      if (!selected && selectedId) throw new Error(t('settings.secrets.currentMissing'));
      if (!selected) return;
      if ('recoveryId' in selected) {
        await recoverCreation(client, target, selected.recoveryId, quick, lifetime, storage);
        snapshot = await client.list();
        continue;
      }
      if ('purpose' in selected) {
        const bindings: SecretBinding[] = [];
        if (selected.purpose === 'website') {
          const origin = await quick.input({ title: t('settings.secrets.website'), prompt: t('settings.secrets.origin', target.workspace_id!),
            validateInput: async input => URL.canParse(input) && new URL(input).protocol === 'https:' && new URL(input).origin === input
              ? undefined : t('settings.secrets.httpsOrigin') }, lifetime.token);
          lifetime.check(); if (!origin) continue;
          bindings.push({ purpose: 'website', target: origin, workspace_id: target.workspace_id });
        }
        if (await createSecret(client, target, nameOfTarget, quick, lifetime, storage, selected.purpose, bindings)) snapshot = await client.list();
        continue;
      }
      const item = selected.item;
      const fixed = item.purpose === 'mcp_header' || item.purpose === 'plugin';
      const action = await quick.pick([
        { label: t('settings.secrets.rename'), action: 'rename', detail: credentialDetails(item) },
        ...fixed ? [] : [
          { label: t('settings.secrets.replace'), action: 'replace', detail: credentialDetails(item) },
          { label: t('settings.secrets.delete'), action: 'delete' },
        ],
        ...item.bindings.map(binding => ({ label: t(fixed || item.purpose === 'website' ? 'settings.secrets.binding' : 'settings.secrets.unbind'),
          detail: bindingLabel(binding), action: 'binding', binding })),
      ], { title: item.name, placeHolder: nameOfTarget }, lifetime.token);
      lifetime.check(); if (!action) continue;
      const update = (change: Partial<Omit<UpdateSecretRequest, 'expected_revision'>>) =>
        writeSecret(client, item, () => client.update(item.id, { expected_revision: item.revision, name: item.name, ...change }));
      if ('binding' in action) {
        const canRemove = !fixed && item.purpose !== 'website';
        const detail = bindingLabel(action.binding);
        if (!canRemove) { await dialogs.info(item.name, detail); continue; }
        const accepted = await dialogs.confirm({ type: 'warning', message: t('settings.secrets.unbind'), detail,
          primaryButton: t('settings.secrets.unbind') });
        lifetime.check(); if (!accepted.confirmed) continue;
        snapshot = await update({ replace_bindings: { items: item.bindings.filter(entry => entry !== action.binding) } });
      } else if (action.action === 'delete') {
        const accepted = await dialogs.confirm({ type: 'warning', message: t('settings.secrets.confirmDelete', item.name),
          detail: t('settings.secrets.deleteDetail') + '\n' + credentialDetails(item), primaryButton: t('settings.secrets.delete') });
        lifetime.check(); if (!accepted.confirmed) continue;
        snapshot = await writeSecret(client, item, () => client.delete(item.id, item.revision));
      } else if (action.action === 'rename') {
        const name = await quick.input({ title: t('settings.secrets.rename'), value: item.name,
          validateInput: async value => value.trim() && value.length <= 128 ? undefined : t('configuration.entities.required') }, lifetime.token);
        lifetime.check(); if (name === undefined) continue;
        snapshot = await update({ name: name.trim() });
      } else {
        const value = await inputSecret(item.purpose, t('settings.secrets.replace'), t('settings.secrets.target', nameOfTarget), quick, lifetime);
        if (value !== undefined) snapshot = await update({ value });
      }
    } while (!selectedId);
  } finally { lifetime.dispose(); }
}
