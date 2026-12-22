import { t } from '../../../shared/core/i18n/index.js';
import { getConfigSourceDocument, preflightConfigSource, saveConfigSource } from '../../../web/src/api/configSources.js';
import { workspaceRequestKey } from '../../../web/src/api/workspaceIdentity.js';
import type { ConfigSourceEditRequest } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { parse } from '../../upstream/src/vs/base/common/json.js';
import { applyEdits, setProperty } from '../../upstream/src/vs/base/common/jsonEdit.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { gateway } from './agentApi.js';
import { IWorkspaceBrowser } from './browseWorkspace.js';
import type { WorkspaceGitProvider } from './sourceControl.js';

const sourceKey = 'workspace_root_mutable_override';
const settingPath = ['settings', 'workspace', 'runtime', 'workspace', 'git', 'realtime_worktrees'];

export async function configureGitRealtime(accessor: ServicesAccessor, provider: WorkspaceGitProvider): Promise<void> {
  const browser = accessor.get(IWorkspaceBrowser);
  const quick = accessor.get(IQuickInputService);
  const notifications = accessor.get(INotificationService);
  const key = workspaceRequestKey(provider.owner);
  const target = browser.state.target;
  const repository = () => {
    const state = browser.state;
    const repo = state.requestKey === key && state.target?.backend_generation === target?.backend_generation
      ? state.status?.repositories.find(repo => repo.repository_id === provider.repositoryId) : undefined;
    if (!repo?.watch_native_root) throw new Error(t('workbench.git.ownerMismatch'));
    return repo;
  };
  const current = repository();
  const root = current.watch_native_root!;
  const configured = current.watch_configuration_entries ?? [];
  const intended = configured.length === 0;
  const stateKey = current.watch_state === 'ready' ? 'workbench.git.realtimeReady'
    : current.watch_state === 'failed' ? 'workbench.git.realtimeFailed'
      : current.watch_state === 'starting' ? 'workbench.git.realtimeStarting'
        : current.watch_state === 'stopping' ? 'workbench.git.realtimeStopping' : 'workbench.git.realtimeDisabled';
  if (!await quick.pick([{
    label: t(intended ? 'workbench.git.realtimeEnable' : 'workbench.git.realtimeDisable'),
    description: root,
    detail: current.watch_error ?? t(stateKey),
  }], { title: t('workbench.git.realtimeSettings'), placeHolder: root })) return;
  if ((repository().watch_configuration_entries ?? []).join('\0') !== configured.join('\0')) {
    throw new Error(t('workbench.git.realtimeChanged'));
  }

  const route = { gateway_id: provider.owner.gatewayId, workspace_id: provider.owner.workspaceId, gateway_connection_id: provider.owner.gatewayConnectionId };
  const document = await getConfigSourceDocument(0, route, sourceKey);
  const jsonc = document.jsonc || '{}';
  const ownSettings = parse(jsonc)?.settings?.workspace?.runtime?.workspace?.git?.realtime_worktrees;
  const entries: string[] = Array.isArray(ownSettings) ? ownSettings.filter(entry => typeof entry === 'string') : [];
  const fileRoot = resourceFileRootUri(current.root_uri);
  const value = fileRoot?.endsWith('/resources/files/root')
    ? decodeURIComponent(current.root_uri.slice(fileRoot.length + 1)) || '.'
    : root;
  const next = intended ? [...new Set([...entries, value])] : entries.filter(entry => !configured.includes(entry));
  const intent: ConfigSourceEditRequest = {
    gateway_id: route.gateway_id, workspace_id: route.workspace_id,
    source_key: sourceKey, idempotency_key: crypto.randomUUID(),
    jsonc: applyEdits(jsonc, setProperty(jsonc, settingPath, next, {
      insertSpaces: true, tabSize: 2, eol: jsonc.includes('\r\n') ? '\r\n' : '\n',
    })),
    base_file_digest: document.file_digest, base_layer_revision: document.layer_revision,
    base_layer_digest: document.layer_digest, expected_active_revision: document.active_revision,
    expected_active_digest: document.active_digest,
  };
  await preflightConfigSource(0, route, intent);
  repository();
  // 原 Git owner 按当前工作树身份重新打开目标，避免删除、换代后对同名路径提交操作。
  await gateway.request('/api/v1/workspace/git/head?repository_id=' + encodeURIComponent(provider.repositoryId), {}, key);
  repository();
  const saved = await saveConfigSource(0, route, intent);
  if (!saved.edit?.source_saved) throw new Error(t('workbench.git.realtimeSaveFailed', saved.edit?.state ?? ''));
  notifications.info(t('workbench.git.realtimeSaved', root));
}
