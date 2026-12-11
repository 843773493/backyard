import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { t } from "../../../../shared/core/i18n/index.js";
import { DEFAULT_BACKEND_PORT } from "../../api";
import { useComposerState } from "../../hooks/app/appContext";
import { ModelPlanDirectory, observePlanSelection, planSelectionStatus, withPlanSelection } from "../../state/modelPicker";
import { errorMessage } from "../../utils/errorMessage";
import ComposerAgentControl from "./ComposerAgentControl";
import ComposerModelControl from "./ComposerModelControl";
import ComposerReasoningControl from "./ComposerReasoningControl";

export function useComposerSelection({
  sessionId, threadId, workspaceId, setError, backendBlocked = false,
}: {
  sessionId: string | null;
  threadId?: string | null;
  workspaceId?: string | null;
  setError: (message: string) => void;
  backendBlocked?: boolean;
}) {
  const { state, switchAgent, switchModelPlan, switchReasoningEffort, onPickModel, onManageConfiguration } = useComposerState();
  const [agentMenuOpen, setAgentMenuOpen] = useState(false);
  const agentMenuRef = useRef<HTMLDivElement>(null);
  const [reasoningMenuOpen, setReasoningMenuOpen] = useState(false);
  const reasoningMenuRef = useRef<HTMLDivElement>(null);
  const selectionKey = sessionId ? JSON.stringify([workspaceId, sessionId, threadId]) : null;
  const currentScope = useRef(selectionKey);
  currentScope.current = selectionKey;
  const backendBlockedRef = useRef(backendBlocked);
  backendBlockedRef.current = backendBlocked;
  useEffect(() => {
    setAgentMenuOpen(false);
    setReasoningMenuOpen(false);
  }, [selectionKey]);

  const selection = (state.currentSessionWorkspaceId ?? state.activeGatewayWorkspaceId) === workspaceId
    && state.threadSelection?.session_id === sessionId && state.threadSelection?.thread_id === threadId
    ? state.threadSelection : null;
  const agentId = selection?.agent_id;
  const reasoningEffort = selection?.reasoning_effort ?? undefined;
  const agent = state.agents.find(item => item.agent_id === agentId);
  const planId = selection?.model_plan_id ?? null;
  const port = state.apiPort ?? DEFAULT_BACKEND_PORT;
  const directory = useMemo(() => workspaceId ? ModelPlanDirectory.forWorkspace(port, workspaceId) : undefined, [port, workspaceId]);
  const catalog = useSyncExternalStore(directory?.subscribe ?? (() => () => {}), directory?.getSnapshot ?? (() => undefined));
  const plan = catalog?.value?.plans.find(item => item.model_plan_id === planId);
  const pending = useSyncExternalStore(observePlanSelection, () => planSelectionStatus(selectionKey));
  const planInvalid = Boolean(planId && catalog?.value && !plan);
  const blocked = Boolean(sessionId && (pending || planInvalid || !agent || !selection));

  function selectAgent(nextAgentId: string) {
    setAgentMenuOpen(false);
    setError("");
    if (!selectionKey || !selection || backendBlockedRef.current) return;
    void withPlanSelection(selectionKey, () => switchAgent(nextAgentId)).catch(error => {
      if (currentScope.current === selectionKey) setError(t("composer.agentFailed", errorMessage(error)));
    });
  }

  async function openModelPicker(anchor?: HTMLButtonElement) {
    if (backendBlockedRef.current) return;
    setError("");
    try {
      if (!onPickModel) throw new Error(t("composer.model.pickerMissing"));
      if (!directory || !selectionKey || !selection) throw new Error(t("composer.model.sourceGone"));
      const status = planSelectionStatus(selectionKey);
      if (status === "pending") return;
      if (status === "unconfirmed") {
        await withPlanSelection(selectionKey, () => switchModelPlan());
        return;
      }
      await onPickModel({
        anchor, directory, currentPlanId: planId, agentId: selection.agent_id,
        onSelect: nextPlanId => withPlanSelection(selectionKey, async () => {
          if (currentScope.current !== selectionKey || backendBlockedRef.current) throw new Error(t("composer.model.sourceGone"));
          await switchModelPlan(nextPlanId);
        }).catch(error => { throw new Error(t("composer.plan.switchFailed", errorMessage(error)), { cause: error }); }),
        onManage: onManageConfiguration ? id => onManageConfiguration("modelPlans", id ?? planId ?? "") : undefined,
      });
    } catch (error) {
      if (currentScope.current === selectionKey) setError(errorMessage(error));
    }
  }

  return {
    setAgentMenuOpen, blocked,
    blocksSubmit: () => blocked || Boolean(planSelectionStatus(selectionKey)),
    pickModelForNotice: onPickModel && directory && selection && !blocked ? openModelPicker : undefined,
    agent: {
      controlRef: agentMenuRef, agents: state.agents, currentAgent: agentId,
      invalid: Boolean(state.agents.length && agentId && !agent), pending: pending === "pending", open: agentMenuOpen,
      onToggle: () => setAgentMenuOpen(open => !open), onClose: () => setAgentMenuOpen(false), onSelect: selectAgent,
      onManage: onManageConfiguration ? () => { setAgentMenuOpen(false); onManageConfiguration("agents", agentId ?? ""); } : undefined,
      onManageTools: onManageConfiguration && agentId ? () => {
        setAgentMenuOpen(false);
        onManageConfiguration("agents", agentId, undefined, true);
      } : undefined,
    },
    model: {
      name: plan?.name ?? planId ?? undefined, isAgentDefault: planId === agent?.default_model_plan_id,
      invalid: planInvalid, pending: !selection || pending === "pending", unconfirmed: pending === "unconfirmed",
      onOpen: openModelPicker,
    },
    reasoning: {
      controlRef: reasoningMenuRef,
      value: reasoningEffort,
      disabled: backendBlocked || !selection,
      open: reasoningMenuOpen,
      onToggle: () => setReasoningMenuOpen(open => !open),
      onClose: () => setReasoningMenuOpen(false),
      onSelect: (level?: string) => {
        setReasoningMenuOpen(false);
        if (!selectionKey || !selection || backendBlockedRef.current) return;
        setError("");
        void withPlanSelection(selectionKey, () => switchReasoningEffort(level ?? null)).catch(error => {
          if (currentScope.current === selectionKey) setError(t("composer.reasoning.failed", errorMessage(error)));
        });
      },
    },
  };
}

export default function ComposerSelectionControls({ selection, disabled, agentButtonId }: {
  selection: ReturnType<typeof useComposerSelection>;
  disabled?: boolean;
  agentButtonId?: string;
}) {
  return <>
    <ComposerAgentControl {...selection.agent} buttonId={agentButtonId} disabled={disabled}
      open={!disabled && selection.agent.open} onKeyDown={event => {
        if (event.key !== "Escape") return;
        event.preventDefault();
        selection.agent.onClose();
      }} />
    <ComposerModelControl {...selection.model} disabled={disabled} />
    <ComposerReasoningControl {...selection.reasoning} disabled={disabled || selection.reasoning.disabled} />
  </>;
}
