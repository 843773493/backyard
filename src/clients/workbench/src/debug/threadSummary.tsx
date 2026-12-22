import PathLabel from '../../../web/src/components/feedback/PathLabel.js';
import ListFeedback from '../../../web/src/components/feedback/ListFeedback.js';
import PanelFeedback from '../../../web/src/components/feedback/PanelFeedback.js';
import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
import { useEffect, useState } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import { observeNodeDebugSummary } from '../../../web/src/api/nodeDebug.js';
import type { NodeDebugThreadSummaryDTO } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import type { NodeDebugState } from '../../../web/src/types/backend.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { ThreadOwner } from '../workspace/agentApi.js';

export function ThreadDebugSummary({ owner, commands }: { owner: ThreadOwner; commands: ICommandService }) {
  const { sessionId, threadId } = owner;
  const workspaceKey = workspaceRequestKey(owner);
  const [state, setState] = useState<NodeDebugThreadSummaryDTO>();
  const [error, setError] = useState<string>();
  useEffect(() => {
    setState(undefined);
    setError(undefined);
    const controller = new AbortController();
    void observeNodeDebugSummary(0, workspaceKey, sessionId, threadId, controller.signal, setState,
      () => setState(undefined)).catch((cause: unknown) => {
      if (!controller.signal.aborted) setError(errorMessage(cause));
    });
    return () => controller.abort();
  }, [workspaceKey, sessionId, threadId]);

  const status = state?.status;
  const canAttach = (status === 'paused' || status === 'running') ? state?.run_id : undefined;
  const problem = error || state?.error_message;
  const location = state?.paused_path ?? state?.script_path;
  const label = status === 'execution_lost' || status === 'reconcile_required' ? t('debug.status.reconcile')
    : status ? t(`debug.status.${status as Exclude<NodeDebugState['status'], 'execution_lost' | 'reconcile_required'>}`) : error ? '' : t('debug.panel.loading');
  const open = async () => {
    setError(undefined);
    try {
      if (canAttach) {
        await commands.executeCommand('workbench.view.debug');
        await commands.executeCommand('backyard.debug.attach', owner, canAttach, state?.configuration_id);
      } else {
        await commands.executeCommand('backyard.debug.workspace', owner, state?.configuration_id);
      }
    } catch (cause) { setError(errorMessage(cause)); }
  };

  return <section className="panel-view" aria-label={t('debug.panel.aria')}>
    <div role="status" aria-busy={!status && !error}>
      {state?.configuration_name ? <strong>{state.configuration_name}</strong> : null}
      <div>{label} {status && problem && <PanelFeedback message={problem} />}</div>
      {location ? <code><PathLabel path={state?.paused_line ? `${location}:${state.paused_line}` : location} /></code> : null}
    </div>
    {!status && error && <ListFeedback kind="error" message={error} />}
    <button type="button" className="button-with-icon panel-action" onClick={() => void open()}>
      <span className="codicon codicon-run-view-icon" aria-hidden="true" />
      {t('workbench.debug.openNative')}
    </button>
  </section>;
}
