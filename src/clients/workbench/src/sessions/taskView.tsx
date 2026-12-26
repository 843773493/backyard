import { errorSummary } from '../../../web/src/utils/errorMessage.js';
import ListFeedback from '../../../web/src/components/feedback/ListFeedback.js';
import { useSyncExternalStore } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import PersistentTaskPanel, { type TaskViewIntent } from '../../../web/src/components/workspace/persistentTasks/PersistentTaskPanel.js';
import WarmConfirmProvider from '../../../web/src/components/shell/WarmConfirmProvider.js';
import { workspaceRequestKey, gatewayWorkspaceOwner, requireGatewayWorkspaceRequestTarget, type GatewayWorkspaceRequestTarget } from '../../../web/src/api/workspaceIdentity.js';
import type { TaskThreadTargetDTO } from '../../../web/src/api/persistentTasks.js';
import { gateway, type ThreadOwner } from '../workspace/agentApi.js';
import { ThreadInput, threadOpenOptions } from './threadInput.js';
import type { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { commands } from '../../upstream/src/vs/workbench/browser/web.factory.js';
import { taskActionCommand } from '../persistentTasks/actions.js';
import { workspaceContext } from '../workspace/workspaceContext.js';

export function TaskView({ owner, sessionId, goalSessionId = sessionId ?? null, editors, active, intent, reading, route: panelRoute }: {
  owner: Pick<ThreadOwner, 'workspaceKey' | 'workspaceId' | 'gatewayConnectionId'>; sessionId?: string; goalSessionId?: string | null;
  editors: IEditorService; active: boolean;
  intent?: TaskViewIntent; reading?: ThreadInput['taskReading']; route?: GatewayWorkspaceRequestTarget;
}) {
  const snapshot = useSyncExternalStore(workspaceContext.subscribe, workspaceContext.getSnapshot);
  let target: { route: GatewayWorkspaceRequestTarget; gatewayId: string } | null = null;
  let error = snapshot.error;
  if (snapshot.gatewayId) {
    try {
      const route = panelRoute ?? { ...requireGatewayWorkspaceRequestTarget(snapshot.workspaces, owner.workspaceKey), gateway_connection_id: owner.gatewayConnectionId };
      const identity = gatewayWorkspaceOwner(route);
      if (identity.workspaceId !== owner.workspaceId) throw new Error(t('workbench.persistentTasks.routeOwnerChanged'));
      target = { route, gatewayId: identity.gatewayId };
    } catch (cause) { error = errorSummary(cause); }
  }

  const openThread = async ({ session_id, thread_id, uri }: TaskThreadTargetDTO) => {
    const path = `workspace/${encodeURIComponent(owner.workspaceId)}/resources/session/${encodeURIComponent(session_id)}/threads/${encodeURIComponent(thread_id)}`;
    if (!target || (uri !== `backyard://${path}` && uri !== `backyard://${encodeURIComponent(target.gatewayId)}/${path}`)) throw new Error(t('workbench.persistentTasks.threadUriMismatch'));
    await gateway.assertWorkspace(owner, target.route);
    await editors.openEditor(new ThreadInput({ ...owner, gatewayId: target.gatewayId, sessionId: session_id, threadId: thread_id, title: thread_id, gatewayConnectionId: target.route.gateway_connection_id }), threadOpenOptions(target.route.gateway_connection_id, { pinned: true }));
  };
  const openSession = async (sessionId: string) => {
    if (!target) throw new Error(t('workbench.persistentTasks.gatewayMissing'));
    const main = await gateway.mainThread(target.route, sessionId);
    await editors.openEditor(new ThreadInput({ ...owner, gatewayId: target.gatewayId, sessionId, threadId: main.thread_id, title: sessionId, gatewayConnectionId: target.route.gateway_connection_id }), threadOpenOptions(target.route.gateway_connection_id, { pinned: true }));
  };

  return <WarmConfirmProvider><div className="task-view" aria-busy={snapshot.loading}>
    {!target && error && <ListFeedback kind="error" message={t('workbench.persistentTasks.loadFailed', error)} />}
    {target ? <PersistentTaskPanel key={JSON.stringify([workspaceRequestKey(target.route), sessionId])}
      apiPort={0} target={target.route} sessionId={sessionId} goalSessionId={goalSessionId} active={active}
      intent={intent} reading={reading} onAction={async (action, source, configuration) => (await commands.executeCommand(taskActionCommand(action),
        { owner: gatewayWorkspaceOwner(source.target), task: source.task, source, configuration })) === true}
      hostError={error ? t('workbench.persistentTasks.loadFailed', error) : undefined} onOpenSession={openSession} onOpenThread={openThread} /> : null}
  </div></WarmConfirmProvider>;
}
