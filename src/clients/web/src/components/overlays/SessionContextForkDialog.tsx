import { statusLabel } from "../../state/display/resourceDisplay";
import ListFeedback from '../feedback/ListFeedback.js';
import { ActionButton } from '../feedback/ActionButton.js';
import PanelFeedback from '../feedback/PanelFeedback.js';
import { failureSummary } from "../../../../shared/core/failurePresentation";
import { t } from '../../../../shared/core/i18n/index.js';
import React, { useEffect, useId, useMemo, useState } from "react";
import ModalDialog from "./ModalDialog";
import type { Agent, GatewayWorkspace, SessionForkCreationKind, SessionForkMode, SessionForkRequest, SessionForkResourceChoice } from "../../types/backend";
import { forkAnchorLabel, type SessionForkDialogSelection, type SessionForkDialogState } from "../../hooks/shell/useSessionForkDialog";
import { gatewayWorkspaceKey, workspaceRequestKey, workspaceRequestTargetFromKey } from "../../api/workspaceIdentity";
import { listAgents } from "../../api/workspace";
import { useForkPersistentTasks } from "../../hooks/shell/forkPersistentTasks";
import { errorMessage } from "../../utils/errorMessage";
import { SessionForkDestination, type ShowForkWorkspaceMenu } from "./SessionForkDestination";
import { copyTextToClipboard } from "../../utils/clipboard";
import { SearchDropdownField } from "./SearchDropdownField";

export default function SessionContextForkDialog({
  state, workspaces, showWorkspaceMenu, onCancel, onSubmit, onSelectionChange,
}: {
  state: SessionForkDialogState | null;
  workspaces: readonly GatewayWorkspace[];
  showWorkspaceMenu: ShowForkWorkspaceMenu;
  onCancel: () => void;
  onSubmit: (request: SessionForkRequest) => Promise<void>;
  onSelectionChange: (change: Partial<SessionForkDialogSelection>) => Promise<void>;
}): React.ReactNode {
  const labelId = useId();
  const [creationKind, setCreationKind] = useState<SessionForkCreationKind>("new_child_thread");
  const [title, setTitle] = useState<string>();
  const [resetForkNumber, setResetForkNumber] = useState(false);
  const [independentCopy, setIndependentCopy] = useState(false);
  const [useTargetIdleTiming, setUseTargetIdleTiming] = useState(false);
  const [branchInstructions, setBranchInstructions] = useState("");
  const [resourceChoices, setResourceChoices] = useState<Record<string, "copy_snapshot" | "omit">>({});
  const [liveChoices, setLiveChoices] = useState<Set<string>>(() => new Set());
  const [includeGoal, setIncludeGoal] = useState(false);
  const [tokenBudget, setTokenBudget] = useState("");
  const [taskPreviewKey, setTaskPreviewKey] = useState<string>();
  const [taskChoices, setTaskChoices] = useState<Set<string>>(() => new Set());
  const [destination, setDestination] = useState<{ workspace: GatewayWorkspace; label: string }>();
  const [destinationPickerKey, setDestinationPickerKey] = useState<string>();
  const [locationFeedback, setLocationFeedback] = useState<{ error: string } | { copied: true }>();
  const [targetAgent, setTargetAgent] = useState<{ workspace: string; id: string }>();
  const [targetCatalog, setTargetCatalog] = useState<{ workspace: string; agents?: Agent[]; error?: string }>();
  const sourceSelection = state?.sourceWorkspaceId;
  const sourceRequest = useMemo(() => sourceSelection ? workspaceRequestTargetFromKey(sourceSelection) : undefined, [sourceSelection]);
  const destinationWorkspaces = useMemo(() => sourceRequest?.gateway_connection_id
    ? workspaces.map(workspace => workspace.gateway_id === sourceRequest.gateway_id
      ? { ...workspace, gateway_connection_id: sourceRequest.gateway_connection_id } : workspace)
    : workspaces, [sourceRequest, workspaces]);
  const sourceWorkspace = sourceRequest ? destinationWorkspaces.find(workspace => workspace.gateway_id === sourceRequest.gateway_id
    && workspace.workspace_id === sourceRequest.workspace_id) : undefined;
  const selectedWorkspace = destination?.workspace ?? sourceWorkspace;
  const targetWorkspace = creationKind === "new_session_main" ? selectedWorkspace : undefined;
  const targetKey = targetWorkspace ? workspaceRequestKey(targetWorkspace) : undefined;
  const targetAgents = targetKey && targetCatalog?.workspace === targetKey ? targetCatalog.agents : undefined;
  const explicitAgent = targetKey && targetAgent?.workspace === targetKey ? targetAgent.id : "";
  const effectiveAgent = explicitAgent || state?.sourcePoint?.source_agent_id;
  const readyAgent = creationKind !== "new_session_main" || Boolean(targetAgents?.some(agent => agent.agent_id === effectiveAgent));
  const tasksSameWorkspace = !destination || Boolean(sourceRequest && gatewayWorkspaceKey(destination.workspace) === gatewayWorkspaceKey(sourceRequest));
  const sourceTasks = useForkPersistentTasks(state?.sourcePoint && taskPreviewKey === state.idempotencyKey
    && tasksSameWorkspace && !state.frozenRequest ? {
    workspaceKey: state.sourceWorkspaceId, sessionId: state.sourceSessionId, uri: state.sourcePoint.source_uri,
    dialogKey: state.idempotencyKey,
  } : undefined);
  useEffect(() => {
    if (!targetWorkspace || !targetKey || state?.frozenRequest) return;
    const abort = new AbortController();
    void listAgents(0, targetWorkspace, abort.signal).then(agents => {
      if (!abort.signal.aborted) setTargetCatalog({ workspace: targetKey, agents });
    }).catch(error => {
      if (!abort.signal.aborted) setTargetCatalog({ workspace: targetKey, error: errorMessage(error) });
    });
    return () => abort.abort();
  }, [targetKey, state?.idempotencyKey, state?.frozenRequest, state?.targetAgentError]);
  useEffect(() => {
    setCreationKind("new_child_thread");
    setTitle(undefined);
    setResetForkNumber(false);
    setIndependentCopy(false);
    setBranchInstructions("");
    setDestination(undefined);
    setLocationFeedback(undefined);
    setResourceChoices({});
    setLiveChoices(new Set());
    setIncludeGoal(false);
    setTokenBudget("");
    setTaskChoices(new Set());
    setTargetAgent(undefined);
    setTargetCatalog(undefined);
  }, [state?.idempotencyKey]);
  useEffect(() => {
    if (!state?.sourcePoint || state.loading) return;
    const resources = state.sourcePoint.resources;
    setLiveChoices((prior) => new Set(state.sourcePoint!.live_resources
      .filter((resource) => prior.has(`${resource.kind}:${resource.resource_id}`)
        && resource.retention_scope === "workspace" && resource.reconciliation_status === "verified"
        && resource.available_actions.includes("attach"))
      .map((resource) => `${resource.kind}:${resource.resource_id}`)));
    setResourceChoices((prior) => {
      const current: Record<string, "copy_snapshot" | "omit"> = {};
      for (const resource of resources) {
        const choice = prior[resource.resource_uri];
        if ((choice === "omit" && !resource.required_for_context)
          || (choice === "copy_snapshot" && resource.availability === "available")) {
          current[resource.resource_uri] = choice;
        }
      }
      return current;
    });
  }, [state?.sourcePoint, state?.loading]);
  if (!state) return null;
  const sourcePoint = state.sourcePoint;
  const { mode, anchorMode, targetContainerUri } = state;
  const canChooseIndependentCopy = creationKind === "new_child_thread" && (mode === "view_prefix_fork"
    || (mode === "last_completed_turn_fork" && sourcePoint?.resource_mode === mode && Boolean(sourcePoint.anchor_item_id)));
  const copyRange = mode === "view_prefix_fork" && anchorMode === "before" ? "before_selected_message" : mode;
  const copyRangeDescription = {
    view_prefix_fork: t('navigation.fork.selectedMessageDescription'),
    before_selected_message: t('navigation.fork.beforeAnchorDescription'),
    last_completed_turn_fork: t('navigation.fork.lastCompletedDescription'),
    full_rollout_copy: t('navigation.fork.fullHistoryDescription'),
  }[copyRange];
  const anchorLabel = forkAnchorLabel(sourcePoint);
  const locked = state.submitting || state.frozenRequest !== null;
  const defaultTitle = resetForkNumber && sourcePoint ? `${sourcePoint.source_title}-1` : sourcePoint?.title;
  const selection = sourceTasks.tasks?.filter(task => taskChoices.has(task.taskId)) ?? [];
  const selectedTaskCount = selection.length + Number(creationKind === "new_session_main" && includeGoal);
  const resourcesReady = !state.loading && !state.error && sourcePoint?.resource_mode === mode
    && sourcePoint.resource_anchor_mode === anchorMode
    && (mode !== "view_prefix_fork" || Boolean(sourcePoint.anchor_item_id));
  const submit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!sourcePoint || state.submitting || (!state.frozenRequest && (!resourcesReady || !readyAgent || !targetContainerUri.trim()))) return;
    void onSubmit(state.frozenRequest ?? {
      idempotency_key: state.idempotencyKey,
      source_uri: sourcePoint.source_uri,
      source_view_id: sourcePoint.source_view_id,
      source_view_revision: sourcePoint.source_view_revision,
      anchor_item_id: mode === "full_rollout_copy" ? null : mode === "last_completed_turn_fork" ? null : sourcePoint.anchor_item_id,
      mode,
      anchor_mode: mode === "view_prefix_fork" ? anchorMode : "inclusive",
      target_container_uri: targetContainerUri.trim(),
      creation_kind: creationKind,
      branch_context: { instructions: branchInstructions.trim() || undefined },
      ...(canChooseIndependentCopy && independentCopy ? { relationship: "detached" } : {}),
      ...(resetForkNumber ? { reset_fork_number: true } : {}),
      ...(tasksSameWorkspace && useTargetIdleTiming ? { use_target_idle_timing: true } : {}),
      ...(creationKind === "new_session_main" && explicitAgent ? { target_agent_id: explicitAgent } : {}),
      title: title?.trim() || null,
      resources: [
        ...sourcePoint.resources.flatMap((resource) => resourceChoices[resource.resource_uri]
          ? [{ resource_uri: resource.resource_uri, action: resourceChoices[resource.resource_uri] }] : []),
        ...sourcePoint.live_resources.flatMap((resource): SessionForkResourceChoice[] =>
          tasksSameWorkspace && liveChoices.has(`${resource.kind}:${resource.resource_id}`) && (resource.kind === "terminal" || resource.kind === "browser")
            ? [{ owner_reference: { kind: resource.kind, resource_id: resource.resource_id,
              workspace_id: resource.workspace_id, expected_revision: resource.owner_revision }, action: "reuse_reference" }]
            : []),
      ],
      goal: creationKind === "new_session_main" && includeGoal
        ? { token_budget: tokenBudget ? Number(tokenBudget) : undefined } : null,
      persistent_task_ids: selection.map(task => task.taskId),
    });
  };
  const agentProblem = creationKind === "new_session_main" && (
    (targetCatalog?.workspace === targetKey && targetCatalog?.error) || state.targetAgentError
    || (targetAgents && !readyAgent && t('navigation.fork.chooseAvailableAgent', effectiveAgent ?? '')));
  const problem = [!state.safeAnchor && state.error, agentProblem,
    locationFeedback && "error" in locationFeedback && locationFeedback.error].filter(Boolean).join("\n");
  return (
    <ModalDialog className="compact-dialog session-context-fork-dialog" labelledBy={labelId} busy={state.submitting} onClose={onCancel}>
      <form aria-busy={state.loading || state.submitting} onSubmit={submit}>
        <div className="session-name-header dialog-heading">
          <h2 id={labelId}>{t('navigation.fork.title')}</h2>
          {problem && <PanelFeedback message={problem} />}
          <button type="button" className="session-name-close" aria-label={t('navigation.close')} disabled={state.submitting} onClick={onCancel}>×</button>
        </div>
        <div className="session-context-fork-body dialog-scroll-body">

        {sourcePoint && !state.publishedTitle ? <>
          <div className="fork-source-summary">
            <span className="codicon codicon-git-branch" aria-hidden="true" />
            <div><span className="fork-secondary">{t('navigation.fork.sourceThreadLabel')}</span>
              <strong title={sourcePoint.source_title}>{sourcePoint.source_title}</strong></div>
            {sourceWorkspace ? <span className="fork-secondary" title={sourceWorkspace.name}>{sourceWorkspace.name}</span> : null}
          </div>
          <label className="session-name-field"><span>{t('navigation.fork.targetName')}</span>
            <input value={title ?? defaultTitle ?? ""} placeholder={defaultTitle} disabled={locked}
              onChange={event => setTitle(event.target.value === defaultTitle ? undefined : event.target.value)} autoFocus />
          </label>
          <div className="fork-field-grid">
          <label className="session-name-field"><span>{t('navigation.fork.creationLocation')}</span>
            <select aria-label={t('navigation.fork.creationLocation')} value={creationKind} disabled={locked} onChange={(event) => {
              const kind = event.target.value as SessionForkCreationKind;
              setCreationKind(kind);
              setDestination(undefined);
              void onSelectionChange({ targetContainerUri: kind === "new_child_thread" ? sourcePoint.child_container_uri : sourcePoint.main_container_uri });
              if (kind === "new_child_thread") setIncludeGoal(false);
            }}>
              <option value="new_child_thread">{t('navigation.fork.newThread')}</option><option value="new_session_main">{t('navigation.sessions.newDefaultTitle')}</option>
            </select>
          </label>
          {mode === "view_prefix_fork" && !sourcePoint.anchor_item_id ? <p role="status">{t('navigation.fork.noDefaultAnchor')}</p> : null}
          <label className="session-name-field"><span>{t('navigation.fork.copyRange')}</span>
            <select aria-label={t('navigation.fork.copyRange')} title={copyRangeDescription}
              aria-describedby={`${labelId}-fork-boundary ${labelId}-fork-history`}
              value={copyRange} disabled={locked} onChange={(event) => {
              const value = event.target.value;
              void onSelectionChange(value === "before_selected_message"
                ? { mode: "view_prefix_fork", anchorMode: "before" }
                : { mode: value as SessionForkMode, anchorMode: "inclusive" });
            }}>
              <option value="view_prefix_fork" disabled={!state.sourceAnchorItemId}>{t('navigation.fork.selectedMessage')}</option>
              <option value="before_selected_message" disabled={!state.sourceAnchorItemId}>{t('navigation.fork.beforeAnchor')}</option>
              <option value="last_completed_turn_fork">{t('navigation.fork.lastCompleted')}</option>
              <option value="full_rollout_copy">{t('navigation.fork.fullHistory')}</option>
            </select>
          </label>
          {creationKind === "new_session_main" && <label className="session-name-field" aria-invalid={!!agentProblem}>
            <span>{t('navigation.fork.targetAgent')}</span>
            <SearchDropdownField key={targetKey} label={t('navigation.fork.targetAgent')}
              disabled={locked || !targetAgents} selected={explicitAgent}
              fixed={[{ id: '', label: t('navigation.fork.useSourceAgent'), description: sourcePoint.source_agent_id }]}
              items={(targetAgents ?? []).map(agent => ({ id: agent.agent_id, label: agent.name, description: agent.agent_id }))}
              onSelect={({ id }) => { if (targetKey) setTargetAgent({ workspace: targetKey, id }); }} />
          </label>}
          </div>
          <p id={`${labelId}-fork-boundary`} className="fork-secondary fork-boundary" title={copyRangeDescription}>
            {state.loading ? t('navigation.fork.loadingHistory')
              : state.error ? copyRangeDescription
              : sourcePoint.anchor_item_id ? t(anchorMode === "inclusive"
                ? 'navigation.fork.boundaryIncludes' : 'navigation.fork.boundaryExcludes',
                anchorLabel)
              : copyRangeDescription}
          </p>
          <p id={`${labelId}-fork-history`} className="fork-secondary">{t('navigation.fork.historyDisclosure')}</p>
          <div className="fork-options">
          <details key={`advanced-${state.idempotencyKey}`}>
            <summary>{t('navigation.fork.advanced')}</summary>
            <div className="fork-option-content">
              {canChooseIndependentCopy && <label className="fork-task-choice">
                <input type="checkbox" checked={independentCopy} disabled={locked}
                  onChange={event => setIndependentCopy(event.target.checked)} />{t('navigation.fork.independentCopy')}
              </label>}
              <label className="fork-task-choice"><input type="checkbox" checked={resetForkNumber} disabled={locked}
                onChange={event => setResetForkNumber(event.target.checked)} />{t('navigation.fork.resetNumber')}</label>
              <p className="fork-secondary">{t('navigation.fork.resetNumberHint')}</p>
              {tasksSameWorkspace && <label className="fork-task-choice">
                <input type="checkbox" checked={useTargetIdleTiming} disabled={locked}
                  onChange={event => setUseTargetIdleTiming(event.target.checked)} />{t('navigation.fork.useTargetIdleTiming')}
              </label>}
              <label className="session-name-field">
                <span>{t('navigation.fork.branchInstructions')}</span>
                <textarea rows={2} maxLength={4000} placeholder={t('navigation.fork.branchInstructionsPlaceholder')}
                  value={branchInstructions} disabled={locked} onChange={event => setBranchInstructions(event.target.value)} />
                <span className="fork-secondary">{t('navigation.fork.branchInstructionsHint')}</span>
              </label>
            </div>
          </details>
          {sourceWorkspace && <details key={`destination-${state.idempotencyKey}`} onToggle={event => {
            if (event.currentTarget.open) setDestinationPickerKey(state.idempotencyKey);
          }}>
            <summary>{t('navigation.fork.chooseDestination')} <span className="fork-secondary" title={destination?.label}>
              {destination?.label ?? (creationKind === "new_child_thread" ? t('navigation.fork.currentSession') : sourceWorkspace.name)}
            </span></summary>
            {destinationPickerKey === state.idempotencyKey && <SessionForkDestination key={workspaceRequestKey(destination?.workspace ?? sourceWorkspace)}
              workspace={destination?.workspace ?? sourceWorkspace} workspaces={destinationWorkspaces}
              creationKind={creationKind} disabled={locked} showWorkspaceMenu={showWorkspaceMenu} onWorkspace={(workspace, uri) => {
                setDestination({ workspace, label: uri ? workspace.name : t('navigation.fork.chooseSession') });
                void onSelectionChange({ targetContainerUri: uri });
              }} onChange={(uri, label) => {
                setDestination({ workspace: destination?.workspace ?? sourceWorkspace, label });
                void onSelectionChange({ targetContainerUri: uri });
              }} />}
          </details>}
          <details key={state.idempotencyKey} onToggle={event => {
            if (event.currentTarget.open) setTaskPreviewKey(state.idempotencyKey);
          }}>
            <summary>{t('navigation.fork.persistentTasks')}
              <span className="fork-secondary">{selectedTaskCount > 0
                ? t('navigation.fork.tasksSelected', selectedTaskCount) : t('navigation.fork.tasksNotCopied')}</span>
            </summary>
            <div className="fork-option-content">
              {creationKind === "new_session_main" && sourcePoint.goal_available ? <>
                <label className="fork-task-choice"><input type="checkbox" checked={includeGoal} disabled={locked}
                  onChange={event => setIncludeGoal(event.target.checked)} />{t('navigation.fork.inheritGoal')}</label>
                {includeGoal ? <label className="session-name-field"><span>{t('navigation.fork.tokenBudget')}</span>
                  <input type="number" min="1" step="1" value={tokenBudget} disabled={locked} onChange={event => setTokenBudget(event.target.value)} />
                </label> : null}
              </> : sourcePoint.goal_available ? <p>{t('navigation.fork.goalNewSessionOnly')}</p> : null}
              {!tasksSameWorkspace ? <p>{t('navigation.fork.tasksSameWorkspace')}</p>
                : state.frozenRequest ? null
                : sourceTasks.error ? <ListFeedback kind="error" message={sourceTasks.error} retry={sourceTasks.retry} />
                : !sourceTasks.tasks ? <p role="status">{t('navigation.fork.loadingTasks')}</p>
                : sourceTasks.tasks.length === 0 ? <p>{t('navigation.fork.noTasks')}</p>
                : <><p>{t('navigation.fork.copyTasksHint')}</p>{sourceTasks.tasks.map(task => <label className="fork-task-choice" key={task.taskId}>
                  <input type="checkbox" checked={taskChoices.has(task.taskId)} disabled={locked} onChange={event => {
                    const checked = event.target.checked;
                    setTaskChoices(previous => {
                      const next = new Set(previous);
                      if (checked) next.add(task.taskId); else next.delete(task.taskId);
                      return next;
                    });
                  }} />{task.name}
                </label>)}</>}
            </div>
          </details>
          {sourcePoint.resources.length ? <details>
            <summary>{t('navigation.fork.attachments')} <span className="fork-secondary">{sourcePoint.resources.length}</span></summary>
            <fieldset className="fork-option-content" disabled={locked || !resourcesReady}>
            <p>{t('navigation.fork.attachmentStorageDescription')}</p>
            {sourcePoint.resources.map((resource) => (
              <label className="session-name-field" key={resource.resource_uri}>
                <span>{resource.name ?? resource.resource_uri} · {resource.required_for_context ? t('navigation.fork.requiredAttachment') : t('navigation.fork.optionalAttachment')}
                  {resource.availability === "unavailable" ? t('navigation.fork.sourceUnavailable') : t('navigation.fork.sourceAvailable')}
                  {resource.content_type ? ` · ${resource.content_type}` : null}</span>
                <select value={resourceChoices[resource.resource_uri] ?? "default"} onChange={(event) => {
                  const choice = event.target.value;
                  setResourceChoices((prior) => {
                    const next = { ...prior };
                    if (choice === "default") delete next[resource.resource_uri];
                    else next[resource.resource_uri] = choice as "copy_snapshot" | "omit";
                    return next;
                  });
                }}>
                  <option value="default">{t('navigation.fork.defaultAction')}</option>
                  <option value="copy_snapshot" disabled={resource.availability === "unavailable"}>{t('navigation.fork.copySnapshot')}</option>
                  <option value="omit" disabled={resource.required_for_context}>{t('navigation.fork.omit')}</option>
                </select>
              </label>
            ))}
            </fieldset>
          </details> : null}
          {tasksSameWorkspace && sourcePoint.live_resources.length ? <details>
            <summary>{t('navigation.fork.runtimeResources')} <span className="fork-secondary">{liveChoices.size} / {sourcePoint.live_resources.length}</span></summary>
            <fieldset className="fork-option-content" disabled={locked || !resourcesReady}>
            <p>{t('navigation.fork.runtimeResourcesDescription')}</p>
            {sourcePoint.live_resources.map((resource) => {
              const key = `${resource.kind}:${resource.resource_id}`;
              const eligible = resource.retention_scope === "workspace" && resource.reconciliation_status === "verified"
                && resource.available_actions.includes("attach");
              return <label className="session-name-field" key={key}>
                <span className="fork-task-choice"><input type="checkbox" aria-label={t('navigation.fork.attachResource', resource.kind === "terminal" ? t('navigation.fork.terminal') : t('navigation.fork.browser'), resource.resource_id)}
                  checked={liveChoices.has(key)} disabled={!eligible}
                  onChange={(event) => setLiveChoices((prior) => {
                    const next = new Set(prior);
                    if (event.target.checked) next.add(key); else next.delete(key);
                    return next;
                  })} />{resource.kind === "terminal" ? t('navigation.fork.terminal') : t('navigation.fork.browser')} · {resource.resource_id}</span>
                <span>{resource.retention_scope === "workspace" ? t('resources.retainedInWorkspace') : t('navigation.fork.sourceThreadOnly')} · {statusLabel(resource.status)} · {resource.reconciliation_status === "verified" ? t("resources.verified") : t("resources.notVerified", resource.reconciliation_status)}</span>
                {resource.error ? <span className="failure-summary" role="status">{failureSummary(resource.error)}</span> : null}
              </label>;
            })}
            </fieldset>
          </details> : null}
          </div>
          <div className="fork-footer-details">
            {tasksSameWorkspace && <span className="fork-secondary">{t('navigation.fork.keepFilesNotice')}</span>}
            {locationFeedback && "copied" in locationFeedback && <span role="status" className="feedback-announcement">{t('navigation.fork.locationCopied')}</span>}
            <button type="button" className="button-with-icon" onClick={() => {
              void copyTextToClipboard([
                sourcePoint.source_uri, `${sourcePoint.source_view_id} @ ${sourcePoint.source_view_revision}`,
                sourcePoint.anchor_item_id, targetContainerUri,
              ].filter(Boolean).join("\n")).then(() => setLocationFeedback({ copied: true }))
                .catch(error => setLocationFeedback({ error: errorMessage(error) }));
            }}><span className={locationFeedback && "copied" in locationFeedback ? "codicon codicon-check" : "codicon codicon-copy"} aria-hidden="true" />{t('navigation.fork.copyLocation')}</button>
          </div>
        </> : state.publishedTitle ? <p>{t('navigation.fork.createdWithFollowup', state.publishedTitle)}</p>
          : !state.error ? <p role="status">{t('navigation.fork.loadingHistory')}</p> : null}
        </div>
        {state.safeAnchor && <div className="fork-recovery">
          <span role="alert">{state.error}</span>
          <button type="button" className="fork-safe-anchor" disabled={state.submitting} onClick={() => void onSelectionChange({ useSafeAnchor: true })}>
            {t('navigation.fork.useSafeAnchor', forkAnchorLabel(state.safeAnchor))}
          </button>
        </div>}
        <div className="compact-dialog-actions">
          <button type="button" disabled={state.submitting} onClick={onCancel}>{t(state.publishedTitle ? 'navigation.close' : 'navigation.cancel')}</button>
          <ActionButton type="submit" className="session-name-confirm" busy={state.submitting}
            disabled={!sourcePoint || (!state.frozenRequest && (!resourcesReady || !readyAgent)) || !targetContainerUri.trim()}
            label={t(state.publishedTitle || state.frozenRequest ? 'navigation.fork.retry' : 'navigation.fork.create')}
            progress={t('navigation.fork.creating')} />
        </div>
      </form>
    </ModalDialog>
  );
}
