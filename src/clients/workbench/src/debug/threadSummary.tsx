import PathLabel from '../../../web/src/components/feedback/PathLabel.js';
import ListFeedback from '../../../web/src/components/feedback/ListFeedback.js';
import PanelFeedback from '../../../web/src/components/feedback/PanelFeedback.js';
import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
import { useEffect, useState } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import { observeNodeDebugSummary } from '../../../web/src/api/nodeDebug.js';
import type { NodeDebugThreadSummaryDTO } from '@backyard/protocol/json/workspace/v2/public';
import type { NodeDebugState } from '../../../web/src/types/backend.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { ThreadOwner } from '../workspace/agentApi.js';

export function ThreadDebugSummary({ owner, commands, active }: { owner: ThreadOwner; commands: ICommandService; active: boolean }) {
  const { sessionId, threadId } = owner;
  const workspaceKey = workspaceRequestKey(owner);
  const [state, setState] = useState<NodeDebugThreadSummaryDTO>();
  const [error, setError] = useState<string>();

  useEffect(() => {
    if (!active) return;
    setError(undefined);
    const controller = new AbortController();
    void observeNodeDebugSummary(0, workspaceKey, sessionId, threadId, controller.signal, next => {
      setState(next);
      setError(undefined);
    }).catch((cause: unknown) => {
      if (!controller.signal.aborted) {
        setError(errorMessage(cause));
        setState(undefined);
      }
    });
    return () => { controller.abort(); setState(undefined); };
  }, [workspaceKey, sessionId, threadId, active]);

  const reconnecting = !state && !error;
  const status = state?.status;
  const canAttach = active && (status === 'paused' || status === 'running') ? state?.run_id : undefined;
  const problem = error || state?.error_message;
  const location = state?.paused_path ?? state?.script_path;
  const label = status === 'execution_lost' || status === 'reconcile_required' ? t('debug.status.reconcile')
    : status ? t(`debug.status.${status as Exclude<NodeDebugState['status'], 'execution_lost' | 'reconcile_required'>}`) : error ? '' : t('debug.panel.loading');
  const open = async () => {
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
    <div role="status" aria-busy={reconnecting}>
      {state?.configuration_name ? <strong>{state.configuration_name}</strong> : null}
      <div>{label} {status && problem && <PanelFeedback message={problem} />}</div>
      {location ? <code><PathLabel path={state?.paused_line ? `${location}:${state.paused_line}` : location} /></code> : null}
    </div>
    {!status && error && <ListFeedback kind="error" message={error} />}
    <button type="button" className="button-with-icon panel-action" disabled={!active || reconnecting} onClick={() => void open()}>
      <span className="codicon codicon-run-view-icon" aria-hidden="true" />
      {t('workbench.debug.openNative')}
    </button>
  </section>;
}
