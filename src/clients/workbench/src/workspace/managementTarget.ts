import { CancellationTokenSource } from '../../upstream/src/vs/base/common/cancellation.js';
import type { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { t } from '../../../shared/core/i18n/index.js';
import actionTitles from '../../../shared/core/i18n/actionTitles.en.json';
import { onConnectionInvalidated, type ConnectionTarget } from '../../../web/src/api/gateway/connectionDirectory.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import type { GatewayManagementDirectoryDTO, GatewayManagementTargetDTO } from '@backyard/protocol/json/gateway/v2/public';
import { listGatewayManagementTargets } from '../../../web/src/gatewayApi.js';
import { workspaceContext } from './workspaceContext.js';
import type { GatewayWorkspace } from '../../../web/src/types/backend.js';

type ManagementScope = 'extensions' | 'settings' | 'panel';
export type ManagementTarget = Pick<GatewayManagementTargetDTO, 'gateway_id' | 'gateway_connection_id' | 'name' | 'connection_kind' | 'connection_error' | 'ssh_config_host' | 'host'> & Partial<Pick<GatewayManagementTargetDTO, 'status' | 'failure_scope'>>;
const selections = new Map<ManagementScope, { entryGatewayId: string; target: ManagementTarget }>();
const selecting = new Map<ManagementScope, AbortController>();
const workspaceSelections = new Map<string, string>();
export const selectExtensionManagementTargetCommand = 'backyard.extensions.selectTarget';
export const selectSettingsManagementTargetCommand = 'backyard.settings.selectTarget';
const extensionManagementChanged = new Emitter<void>();
export const onDidChangeExtensionManagementTarget = extensionManagementChanged.event;

const panelManagementChanged = new Emitter<void>();
export const onDidChangePanelManagementTarget = panelManagementChanged.event;

/** 管理操作绑定页面 Gateway 和凭据；管理选择改变不会改变操作 owner。 */
export function createManagementTargetLifecycle(message: string, expectedEntryGatewayId?: string, route?: ConnectionTarget, parent?: AbortSignal) {
  const entryGatewayId = workspaceContext.getSnapshot().gatewayId;
  if (!entryGatewayId) throw new Error(t('workbench.managementTarget.gatewayNotReady'));
  if (expectedEntryGatewayId && entryGatewayId !== expectedEntryGatewayId) throw new Error(message);
  const cancellation = new CancellationTokenSource();
  const controller = new AbortController();
  const invalidate = () => { cancellation.cancel(); controller.abort(new Error(message)); };
  const releaseRoute = route && onConnectionInvalidated(0, route, invalidate);
  if (parent?.aborted) invalidate();
  else parent?.addEventListener('abort', invalidate, { once: true });
  const releaseAuth = onGatewayTokenInvalidated(0, reason => { if (reason !== 'refresh') invalidate(); });
  const releaseContext = workspaceContext.subscribe(() => {
    if (workspaceContext.getSnapshot().gatewayId !== entryGatewayId) invalidate();
  });
  const check = () => {
    if (cancellation.token.isCancellationRequested || workspaceContext.getSnapshot().gatewayId !== entryGatewayId) {
      invalidate();
      throw new Error(message);
    }
  };
  return {
    entryGatewayId,
    token: cancellation.token,
    signal: controller.signal,
    check,
    dispose() {
      parent?.removeEventListener('abort', invalidate);
      releaseRoute?.(); releaseAuth(); releaseContext(); cancellation.dispose(); controller.abort();
    },
  };
}

workspaceContext.subscribe(() => {
  let extensionChanged = false, panelChanged = false;
  for (const [scope, selection] of selections) {
    if (selection.entryGatewayId !== workspaceContext.getSnapshot().gatewayId) {
      selections.delete(scope);
      if (scope === 'extensions') extensionChanged = true;
      if (scope === 'panel') panelChanged = true;
    }
  }
  if (extensionChanged) { extensionManagementChanged.fire(); }
  if (panelChanged) panelManagementChanged.fire();
});

/** 各管理视图只保存自己的展示选择；原 Gateway 仍持有路由和安装事实。 */
export function managementGateway(scope: ManagementScope, explicitGatewayId?: string,
  remembered?: Pick<ManagementTarget, 'gateway_id' | 'gateway_connection_id'>): ManagementTarget {
  const entry = workspaceContext.getSnapshot().gatewayId;
  if (!entry) throw new Error(t('workbench.managementTarget.gatewayNotReady'));
  const selection = selections.get(scope);
  if (selection && selection.entryGatewayId === entry && (!explicitGatewayId || selection.target.gateway_id === explicitGatewayId)) return { ...selection.target };
  const id = explicitGatewayId ?? remembered?.gateway_id ?? entry;
  return { ...(!explicitGatewayId && remembered), gateway_id: id, name: id === entry ? t('workbench.managementTarget.local') : id, connection_kind: id === entry ? 'local' : 'remote_gateway' };
}

function workspaceSelectionKey(entry: string, scope: ManagementScope, target: Pick<ManagementTarget, 'gateway_id' | 'gateway_connection_id'>): string {
  return JSON.stringify([entry, scope, target.gateway_id, target.gateway_connection_id]);
}

export function panelManagementSelection(): { target: ManagementTarget; workspaceId?: string } {
  const target = managementGateway('panel');
  const entry = workspaceContext.getSnapshot().gatewayId!;
  return { target, workspaceId: workspaceSelections.get(workspaceSelectionKey(entry, 'panel', target)) };
}

/** 只记住管理入口的展示选择，不读取导航 activeId，也不激活工作区。 */
export function managementWorkspace(scope: ManagementScope, target: Pick<ManagementTarget, 'gateway_id' | 'gateway_connection_id'>, workspaceId?: string): GatewayWorkspace {
  const entry = workspaceContext.getSnapshot().gatewayId;
  if (!entry) throw new Error(t('workbench.managementTarget.gatewayNotReady'));
  const key = workspaceSelectionKey(entry, scope, target);
  const items = workspaceContext.getSnapshot().workspaces.filter(item => item.gateway_id === target.gateway_id);
  const id = workspaceId ?? workspaceSelections.get(key);
  const selected = id === undefined ? (scope === 'panel' ? items.find(item => item.system_default) : undefined) ?? items[0] : items.find(item => item.workspace_id === id);
  if (!selected) throw new Error(t('plugins.noWorkspaces'));
  if (workspaceId !== undefined) {
    workspaceSelections.set(key, workspaceId);
    if (scope === 'panel') panelManagementChanged.fire();
  } else if (scope === 'panel' && id === undefined) {
    // 默认只用于首次选择，登记默认角色变化不重定向正在使用的面板。
    workspaceSelections.set(key, selected.workspace_id);
  }
  return selected;
}

/** 下拉与命令共用同一展示选择，不激活工作区。 */
export function selectManagementTarget(scope: ManagementScope, target: ManagementTarget, workspaceId?: string): void {
  const entryGatewayId = workspaceContext.getSnapshot().gatewayId;
  if (!entryGatewayId) throw new Error(t('workbench.managementTarget.gatewayNotReady'));
  if (workspaceId !== undefined) {
    workspaceSelections.set(workspaceSelectionKey(entryGatewayId, scope, target), workspaceId);
  }
  selections.set(scope, { entryGatewayId, target: { ...target } });
  if (scope === 'extensions') { extensionManagementChanged.fire(); }
  if (scope === 'panel') panelManagementChanged.fire();
}
export async function listManagementTargets(signal?: AbortSignal): Promise<ManagementTarget[]> {
  const entry = workspaceContext.getSnapshot().gatewayId;
  const directory = await listGatewayManagementTargets(0, signal);
  if (workspaceContext.getSnapshot().gatewayId !== entry) {
    throw new Error(t('workbench.managementTarget.directoryOwnerMismatch'));
  }
  return managementDirectoryTargets(directory);
}

export function managementDirectoryTargets(directory: GatewayManagementDirectoryDTO): ManagementTarget[] {
  if (directory.local_gateway_id !== workspaceContext.getSnapshot().gatewayId) {
    throw new Error(t('workbench.managementTarget.directoryOwnerMismatch'));
  }
  // HTTP 的空路由只在目录入口归一，避免本地目标与冻结输入出现两项身份。
  return directory.items.map(target => ({ ...target, gateway_connection_id: target.gateway_connection_id ?? undefined }));
}

export function managementTargetDisplayName(target: ManagementTarget | undefined): string {
  if (!target || target.connection_kind === 'local') return t('workbench.managementTarget.local');
  return target.name;
}

async function pickManagementTarget(quickInput: IQuickInputService, scope: Exclude<ManagementScope, 'panel'>,
  targets: readonly ManagementTarget[], current: ConnectionTarget, token: CancellationToken): Promise<ManagementTarget | undefined> {
  const picked = await quickInput.pick(targets.map(target => ({
    label: managementTargetDisplayName(target), tooltip: managementTargetDisplayName(target),
    description: target.gateway_id, detail: target.connection_error ?? target.gateway_connection_id,
    picked: target.gateway_id === current.gateway_id && target.gateway_connection_id === current.gateway_connection_id, target,
  })), { title: t(managementTargetActionKey(scope)), placeHolder: t('workbench.managementTarget.pickHint') }, token);
  return picked?.target;
}

// 历史只保存 Gateway 身份，显式连接则始终是约束。离线登记同样参与歧义判定。
export async function resolveManagementTarget(quick: IQuickInputService, scope: 'extensions' | 'settings',
  target: ConnectionTarget, lifetime: ReturnType<typeof createManagementTargetLifecycle>): Promise<ManagementTarget | undefined> {
  lifetime.check();
  if (target.gateway_id === lifetime.entryGatewayId && target.gateway_connection_id == null) {
    return { gateway_id: target.gateway_id, connection_kind: 'local', name: t('workbench.managementTarget.local') };
  }
  const candidates = (await listManagementTargets(lifetime.signal)).filter(item => item.gateway_id === target.gateway_id);
  lifetime.check();
  if (target.gateway_connection_id != null) return registeredManagementTarget(candidates, target);
  if (!candidates.length) throw new Error(t('workbench.managementTarget.unregistered'));
  if (candidates.length === 1) return candidates[0];
  const picked = await pickManagementTarget(quick, scope, candidates, target, lifetime.token);
  lifetime.check();
  if (!picked) return;
  const updated = await listManagementTargets(lifetime.signal);
  lifetime.check();
  return registeredManagementTarget(updated, picked);
}

function registeredManagementTarget(targets: ManagementTarget[], target: ConnectionTarget): ManagementTarget {
  const match = targets.find(item => item.gateway_id === target.gateway_id && item.gateway_connection_id === target.gateway_connection_id);
  if (!match) throw new Error(t('workbench.managementTarget.connectionMissing'));
  return match;
}

for (const scope of ['extensions', 'settings'] as const) registerAction2(class extends Action2 {
  constructor() {
    super({ id: scope === 'extensions' ? selectExtensionManagementTargetCommand : selectSettingsManagementTargetCommand,
      title: managementTargetActionTitle(scope), f1: true });
  }
  async run(accessor: ServicesAccessor): Promise<ManagementTarget | undefined> {
    const quickInput = accessor.get(IQuickInputService);
    const current = managementGateway(scope), entry = workspaceContext.getSnapshot().gatewayId!;
    const controller = new AbortController(), cancellation = new CancellationTokenSource();
    selecting.get(scope)?.abort(new Error(t('workbench.managementTarget.selectionSuperseded')));
    selecting.set(scope, controller);
    controller.signal.addEventListener('abort', () => cancellation.cancel(), { once: true });
    const invalidate = () => { controller.abort(new Error(t('workbench.managementTarget.accessChanged'))); cancellation.cancel(); };
    const releaseUser = onGatewayTokenInvalidated(0, reason => { if (reason !== 'refresh') invalidate(); });
    const releaseContext = workspaceContext.subscribe(() => { if (workspaceContext.getSnapshot().gatewayId !== entry) invalidate(); });
    try {
      const targets = await listManagementTargets(controller.signal);
      controller.signal.throwIfAborted();
      const target = await pickManagementTarget(quickInput, scope, targets, current, cancellation.token);
      controller.signal.throwIfAborted();
      if (!target) return;
      selectManagementTarget(scope, target);
      return target;
    } finally {
      if (selecting.get(scope) === controller) selecting.delete(scope);
      releaseUser(); releaseContext(); cancellation.dispose(); controller.abort();
    }
  }
});

function managementTargetActionKey(scope: Exclude<ManagementScope, 'panel'>): 'workbench.managementTarget.selectExtensions' | 'workbench.managementTarget.selectSettings' {
  return scope === 'extensions' ? 'workbench.managementTarget.selectExtensions' : 'workbench.managementTarget.selectSettings';
}

function managementTargetActionTitle(scope: Exclude<ManagementScope, 'panel'>): { value: string; original: string } {
  const key = managementTargetActionKey(scope);
  return { value: t(key), original: actionTitles[key] };
}
