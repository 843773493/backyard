import { useState, useSyncExternalStore } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import { workspaceRequestKey, workspaceRequestTargetFromKey } from '../../../web/src/api/workspaceIdentity.js';
import type { McpToolReference } from '../../../web/src/state/display/toolDisplay.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { openWorkspaceMcpServerCommand, type WorkspaceMcpService } from './service.js';

/** 只读 Thread 已在观察的工作区目录；历史消息不能创建连接或重新注册。 */
export function McpReference({ reference, service, requestKey, commands, active }: {
  reference: McpToolReference; service: WorkspaceMcpService; requestKey: string; commands: ICommandService; active: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const route = workspaceRequestTargetFromKey(requestKey);
  const servers = useSyncExternalStore(notify => {
    const subscription = service.onChange(notify);
    return () => subscription.dispose();
  }, () => service.servers.get());
  const server = active && reference.gatewayId === route.gateway_id && reference.workspaceId === route.workspace_id
    ? servers.find(item => item.registrationId === reference.registrationId && item.name === reference.serverId
      && workspaceRequestKey(item.catalog.target) === requestKey) : undefined;
  if (!server?.data) return <span>{reference.displayName} · {t(reference.persistent ? 'workbench.mcp.persistent' : 'workbench.mcp.temporary')}
    {' · '}{t('workbench.mcp.missingService')}</span>;
  const run = async (referenceAction: 'view' | 'retain') => {
    setBusy(true);
    setError('');
    try {
      await commands.executeCommand(openWorkspaceMcpServerCommand, { target: server.catalog.target,
        serverId: reference.serverId, registrationId: reference.registrationId, referenceAction });
    } catch (cause) { setError(errorMessage(cause)); }
    finally { setBusy(false); }
  };
  return <div className="chat-mcp-reference">
    <span>{server.label} · {server.description}</span>
    <button className="chat-file-reference" type="button" disabled={busy}
      onClick={() => void run('view')}>{t('workbench.mcp.viewService')}</button>
    {!server.catalog.snapshot.error && server.data.available_actions.includes('retain') &&
      <button className="chat-file-reference" type="button" disabled={busy}
        onClick={() => void run('retain')}>{t('workbench.mcp.retain')}</button>}
    {error && <span role="alert" className="bkyd-error-notice">{error}</span>}
  </div>;
}
