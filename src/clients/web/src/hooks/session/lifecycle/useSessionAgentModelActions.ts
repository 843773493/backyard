import { useCallback } from "react";
import { getThreadSelection, updateThreadSelection } from "../../../api";
import { mergeThreadSelection } from "../../../state/session/sessions";
import { UnconfirmedPlanSelectionError } from "../../../state/modelPicker";
import type { ThreadSelectionDTO, ThreadSelectionUpdateRequest } from "../../../types/backend";
import { errorMessage } from "../../../utils/errorMessage";
import type { SessionLifecycleContext } from "./sessionLifecycleContext";

export function useSessionAgentModelActions(context: SessionLifecycleContext) {
  const { apiPort, threadSelection, currentSessionGatewayWorkspaceId: workspace, setState } = context;

  const change = useCallback(async (patch?: Omit<ThreadSelectionUpdateRequest, "expected_revision">) => {
    if (!threadSelection || !workspace) throw new Error("当前 Thread 选择尚未确认");
    const { session_id: session, thread_id: thread, revision } = threadSelection;
    const apply = (selection: ThreadSelectionDTO) => {
      setState(previous => {
        const current = previous.threadSelection;
        if (previous.currentSessionWorkspaceId !== workspace || current?.thread_id !== thread
          || current.session_id !== session) return previous;
        const next = mergeThreadSelection(current, selection);
        return next === current ? previous : { ...previous, threadSelection: next };
      });
    };
    const refresh = async () => apply(await getThreadSelection(apiPort, workspace, session, thread));
    if (!patch) {
      try { await refresh(); }
      catch (error) { throw new UnconfirmedPlanSelectionError(errorMessage(error), { cause: error }); }
      return;
    }
    try {
      apply(await updateThreadSelection(apiPort, workspace, session, thread, { expected_revision: revision, ...patch }));
    } catch (error) {
      try { await refresh(); }
      catch (refreshError) {
        throw new UnconfirmedPlanSelectionError(`${errorMessage(error)}；${errorMessage(refreshError)}`, { cause: error });
      }
      throw error;
    }
  }, [apiPort, threadSelection, workspace, setState]);

  const switchAgent = useCallback((agentId: string) => change({ agent_id: agentId }), [change]);
  const switchModelPlan = useCallback((planId?: string | null) => change(
    planId === null ? { use_agent_default: true } : planId === undefined ? undefined : { model_plan_id: planId },
  ), [change]);
  const switchReasoningEffort = useCallback(
    (reasoningEffort: string | null) => change(
      reasoningEffort === null ? { clear_reasoning_effort: true } : { reasoning_effort: reasoningEffort },
    ),
    [change],
  );
  return { switchAgent, switchModelPlan, switchReasoningEffort };
}
