import PanelFeedback from '../feedback/PanelFeedback.js';
import { listModelPlans } from "../../api/workspace";
import { failureSummary } from "../../../../shared/core/failurePresentation";
import { t } from "../../../../shared/core/i18n/index.js";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  getToolCatalog,
  listToolTestRuns,
  startToolTest,
  updateToolSelection,
} from "../../api";
import { observeToolTestRun } from "../../api/toolTesting";
import type {
  ToolCatalogItem,
  ToolKind,
  ToolSelectionChange,
  ToolTestRun,
} from "../../types/toolTesting";
import type { ConfiguredModel, ModelReference } from "../../types/backend";
import { sameModel } from "../../utils/modelReference";
import ModelReferencePicker from "./ModelReferencePicker";
import TestHistory from "./TestHistory";
import AgentToolTree, { type ToolGroup } from "./AgentToolTree";
import { workspaceRequestKey, type GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";
import {
  applyToolSelectionChanges,
  groupModelVisibilityTarget,
  restoreToolSelectionAfterSaveFailure,
} from "./toolSelectionState";
import { errorMessage } from "../../utils/errorMessage";
import ModalDialog from "../overlays/ModalDialog";

const TOOL_GROUP_KIND_ORDER: Record<ToolKind, number> = {
  default: 0,
  collaboration: 1,
  extension: 2,
  debugging: 3,
};

function latestRunsByTool(runs: ToolTestRun[]): Map<string, ToolTestRun> {
  const result = new Map<string, ToolTestRun>();
  for (const run of runs) {
    if (!result.has(run.tool_name)) {
      result.set(run.tool_name, run);
    }
  }
  return result;
}

export default function AgentToolSettings({
  apiPort,
  agentId,
  target,
  reveal = false,
}: {
  apiPort: number;
  agentId: string;
  target: GatewayWorkspaceRequestTarget;
  reveal?: boolean;
}): React.ReactNode {
  const [observationActive, setOpen] = useState(reveal);
  const [tools, setTools] = useState<ToolCatalogItem[]>([]);
  const [runs, setRuns] = useState<Map<string, ToolTestRun>>(new Map());
  const [collapsedGroups, setCollapsedGroups] = useState<Set<string>>(new Set());
  const [hasCatalog, setHasCatalog] = useState(false);
  const [status, setStatus] = useState("");
  const [loading, setLoading] = useState(false);
  const [savingToolIds, setSavingToolIds] = useState<Set<string>>(new Set());
  const [testingTools, setTestingTools] = useState<Set<string>>(new Set());
  const [error, setError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<{ toolId?: string; message: string }>();
  const [testDialog, setTestDialog] = useState<ToolCatalogItem | null>(null);
  const [availableModels, setAvailableModels] = useState<ConfiguredModel[]>();
  const summaryElement = useRef<HTMLElement>(null);
  const [selectedModels, setSelectedModels] = useState<ModelReference[]>([]);
  const [repetitions, setRepetitions] = useState(0);
  const [testCostAcknowledged, setTestCostAcknowledged] = useState(false);
  const mountedRef = useRef(false);
  const runsRef = useRef(runs);
  runsRef.current = runs;
  // 加载归属代次：agentId/target 变化会重新加载，旧请求晚到时必须被丢弃，
  // 否则界面会稳定显示上一个 Agent 的工具开关。
  const loadGenerationRef = useRef(0);
  const observationScopeKey = JSON.stringify([apiPort, agentId, workspaceRequestKey(target)]);
  const observationScopeKeyRef = useRef(observationScopeKey);
  observationScopeKeyRef.current = observationScopeKey;
  const observers = useRef(new Map<string, AbortController>());
  const observeRunsRef = useRef(observationActive);
  observeRunsRef.current = observationActive;
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);
  useEffect(() => {
    if (!observationActive) setTestingTools((current) => current.size ? new Set() : current);
  }, [observationActive]);

  const load = useCallback(async () => {
    const requestScopeKey = observationScopeKey;
    const generation = ++loadGenerationRef.current;
    setLoading(true);
    setError(null);
    setSaveError(undefined);
    setStatus("");
    try {
      const [catalog, history] = await Promise.all([
        getToolCatalog(apiPort, agentId, target),
        listToolTestRuns(apiPort, target),
      ]);
      if (loadGenerationRef.current !== generation || observationScopeKeyRef.current !== requestScopeKey
        || !observeRunsRef.current || !mountedRef.current) return;
      setTools(catalog);
      setHasCatalog(true);
      const latestRuns = latestRunsByTool(history);
      runsRef.current = latestRuns;
      setRuns(latestRuns);
      setTestingTools(new Set([...latestRuns.values()]
        .filter((run) => run.status === "queued" || run.status === "running")
        .map((run) => run.tool_name)));
    } catch (loadError) {
      if (loadGenerationRef.current === generation && observationScopeKeyRef.current === requestScopeKey
        && observeRunsRef.current && mountedRef.current) {
        setError(errorMessage(loadError));
      }
    } finally {
      if (loadGenerationRef.current === generation && observationScopeKeyRef.current === requestScopeKey
        && mountedRef.current) setLoading(false);
    }
  }, [agentId, apiPort, observationScopeKey, target]);

  useEffect(() => {
    if (observationActive) void load();
  }, [load, observationActive]);
  useEffect(() => {
    if (!reveal) return;
    summaryElement.current?.focus({ preventScroll: true });
    summaryElement.current?.scrollIntoView({ block: "start" });
  }, [reveal]);

  useEffect(() => {
    // owner 变化后旧的进行中测试不再属于当前上下文：清空以免用新 owner 复查旧 run。
    setTestingTools((current) => (current.size === 0 ? current : new Set()));
    setTools([]);
    setHasCatalog(false);
    setStatus("");
    const nextRuns = new Map<string, ToolTestRun>();
    runsRef.current = nextRuns;
    setRuns(nextRuns);
    setTestDialog(null);
    setSavingToolIds((current) => current.size === 0 ? current : new Set());
    setError(null);
    setSaveError(undefined);
    if (!observationActive) setLoading(false);
  }, [observationScopeKey]);

  useEffect(() => {
    const active = observers.current;
    return () => {
      for (const controller of active.values()) controller.abort();
      active.clear();
    };
  }, [observationScopeKey, observationActive]);

  useEffect(() => {
    if (!observationActive) return;
    const active = observers.current;
    for (const toolName of testingTools) {
      const run = runsRef.current.get(toolName);
      if (!run || run.status === "completed" || run.status === "failed" || active.has(run.run_id)) continue;
      const controller = new AbortController();
      active.set(run.run_id, controller);
      const isCurrent = () => !controller.signal.aborted && mountedRef.current && observeRunsRef.current
        && observationScopeKeyRef.current === observationScopeKey && runsRef.current.get(toolName)?.run_id === run.run_id;
      void observeToolTestRun(apiPort, run.run_id, target, controller.signal, nextRun => {
        if (!isCurrent()) return;
        const nextRuns = new Map(runsRef.current).set(toolName, nextRun);
        runsRef.current = nextRuns;
        setRuns(nextRuns);
      }).catch((failure: unknown) => {
        if (isCurrent()) setError(t("composer.tools.progressFailed", errorMessage(failure)));
      }).finally(() => {
        if (isCurrent()) {
          setTestingTools(current => {
            const next = new Set(current);
            next.delete(toolName);
            return next;
          });
        }
        if (active.get(run.run_id) === controller) active.delete(run.run_id);
      });
    }
  }, [apiPort, runs, testingTools, target, observationScopeKey, observationActive]);

  const groups = useMemo<ToolGroup[]>(() => {
    const byId = new Map<string, ToolGroup>();
    for (const tool of tools) {
      const current = byId.get(tool.group_id);
      if (current) {
        current.items.push(tool);
      } else {
        byId.set(tool.group_id, {
          id: tool.group_id,
          name: tool.group_name,
          kind: tool.kind,
          items: [tool],
        });
      }
    }
    return [...byId.values()].sort((left, right) => {
      if (left.id === "default") return -1;
      if (right.id === "default") return 1;
      const kindOrder = TOOL_GROUP_KIND_ORDER[left.kind]
        - TOOL_GROUP_KIND_ORDER[right.kind];
      if (kindOrder !== 0) return kindOrder;
      return left.name.localeCompare(right.name);
    });
  }, [tools]);

  const saveChanges = async (
    changes: ToolSelectionChange[],
    successMessage: string,
  ) => {
    const requestScopeKey = observationScopeKey;
    const isCurrentOwner = () => mountedRef.current && observationScopeKeyRef.current === requestScopeKey;
    const previousTools = tools;
    const changedIds = new Set(changes.map((change) => change.tool_id));
    setSavingToolIds((current) => new Set([...current, ...changedIds]));
    setTools((current) => applyToolSelectionChanges(current, changes));
    setError(null);
    setSaveError(undefined);
    setStatus("");
    try {
      const updatedTools = await updateToolSelection(
        apiPort,
        agentId,
        changes,
        target,
      );
      if (!isCurrentOwner()) return;
      const updatedById = new Map(
        updatedTools.map((tool) => [tool.tool_id, tool]),
      );
      setTools((current) => isCurrentOwner() ? current.map((tool) => updatedById.get(tool.tool_id) ?? tool) : current);
      setStatus(successMessage);
    } catch (saveError) {
      if (!isCurrentOwner()) return;
      const message = errorMessage(saveError);
      const toolId = changes.length === 1 ? changes[0].tool_id : undefined;
      setSaveError({ toolId, message: t("composer.tools.saveFailedDetail", message) });
      try {
        const refreshedTools = await getToolCatalog(apiPort, agentId, target);
        if (isCurrentOwner()) setTools(restoreToolSelectionAfterSaveFailure(previousTools, refreshedTools));
      } catch (refreshError) {
        if (isCurrentOwner()) {
          setTools(restoreToolSelectionAfterSaveFailure(previousTools, null));
          const refreshMessage = errorMessage(refreshError);
          setSaveError({ toolId, message: t("composer.tools.saveAndRefreshFailed", message, refreshMessage) });
        }
      }
    } finally {
      if (isCurrentOwner()) {
        setSavingToolIds((current) => {
          const next = new Set(current);
          for (const toolId of changedIds) {
            next.delete(toolId);
          }
          return next;
        });
      }
    }
  };

  const toggleToolExecution = (toolId: string) => {
    const tool = tools.find((item) => item.tool_id === toolId);
    if (!tool || savingToolIds.has(toolId) || tool.execution_locked) {
      return;
    }
    void saveChanges(
      [{
        tool_id: toolId,
        execution_enabled: !tool.execution_enabled,
        model_visible: tool.execution_enabled ? false : tool.model_visible,
      }],
      t("composer.tools.saved", tool.name),
    );
  };

  const toggleToolModelVisibility = (toolId: string) => {
    const tool = tools.find((item) => item.tool_id === toolId);
    if (!tool || savingToolIds.has(toolId) || tool.model_visibility_locked || !tool.execution_enabled) {
      return;
    }
    void saveChanges(
      [{
        tool_id: toolId,
        execution_enabled: true,
        model_visible: !tool.model_visible,
      }],
      t("composer.tools.visibilitySaved", tool.name),
    );
  };

  const toggleGroupCapability = (
    group: ToolGroup,
    capability: "execution" | "model",
  ) => {
    const editableItems = group.items.filter((tool) => capability === "execution"
      ? !tool.execution_locked : !tool.model_visibility_locked);
    if (editableItems.length === 0 || editableItems.some((tool) => savingToolIds.has(tool.tool_id))) {
      return;
    }
    const enableGroup = capability === "execution"
      ? editableItems.some((tool) => !tool.execution_enabled)
      : groupModelVisibilityTarget(editableItems);
    const changes = editableItems.map((tool) => ({
      tool_id: tool.tool_id,
      execution_enabled: capability === "execution"
        ? enableGroup
        : tool.execution_enabled,
      model_visible: capability === "execution"
        ? (enableGroup ? tool.model_visible : false)
        : (tool.execution_enabled && enableGroup),
    }));
    void saveChanges(changes, t("composer.tools.groupSaved", group.name));
  };

  useEffect(() => {
    if (!testDialog) return;
    const controller = new AbortController();
    void listModelPlans(apiPort, target, true, controller.signal).then(result => {
      if (!controller.signal.aborted) setAvailableModels(result.configured_models ?? []);
    }).catch(error => {
      if (!controller.signal.aborted) setError(errorMessage(error));
    });
    return () => controller.abort();
  }, [apiPort, target, testDialog]);

  const runTest = (tool: ToolCatalogItem) => {
    setError(null);
    setAvailableModels(undefined);
    setSelectedModels([]);
    setRepetitions(0);
    setTestCostAcknowledged(false);
    setTestDialog(tool);
  };

  const confirmTest = () => {
    const tool = testDialog;
    if (!tool || selectedModels.length === 0 || repetitions < 1 || !testCostAcknowledged) return;
    const requestScopeKey = observationScopeKey;
    setError(null);
    setStatus("");
    setTestingTools((current) => new Set(current).add(tool.tool_id));
    setTestDialog(null);
    void startToolTest(apiPort, tool.tool_id, agentId, target, selectedModels, repetitions)
      .then((run) => {
        if (!mountedRef.current || !observeRunsRef.current || observationScopeKeyRef.current !== requestScopeKey) return;
        const nextRuns = new Map(runsRef.current).set(tool.tool_id, run);
        runsRef.current = nextRuns;
        setRuns(nextRuns);
        if (run.status === "completed" || run.status === "failed") {
          setTestingTools((current) => {
            const next = new Set(current);
            next.delete(tool.tool_id);
            return next;
          });
        }
        setStatus(t("composer.tools.testStarted", tool.name));
      })
      .catch((testError: unknown) => {
        if (!mountedRef.current || !observeRunsRef.current || observationScopeKeyRef.current !== requestScopeKey) return;
        const message = errorMessage(testError);
        setError(t("composer.tools.testStartFailed", message));
        setTestingTools((current) => {
          const next = new Set(current);
          next.delete(tool.tool_id);
          return next;
        });
      });
  };

  const failedGroup = saveError?.toolId && groups.find(group => group.items.some(item => item.tool_id === saveError.toolId));
  const rowError = failedGroup && !collapsedGroups.has(failedGroup.id) ? saveError : undefined;
  const menuError = error || (!rowError && saveError?.message);
  const executionCount = tools.filter((tool) => tool.execution_enabled).length;
  const modelVisibleCount = tools.filter((tool) => tool.model_visible).length;

  return (
    <details className="configuration-definition-details configuration-agent-tools" data-agent-id={agentId}
      open={observationActive} onToggle={event => {
        setOpen(event.currentTarget.open);
        if (!event.currentTarget.open) setTestDialog(null);
      }}>
      <summary ref={summaryElement}>
        {t("configuration.agent.tools")}
        {hasCatalog && <span className="composer-tool-count">{t("composer.tools.count", executionCount, tools.length, modelVisibleCount)}</span>}
      </summary>
      {observationActive && <section className="composer-tool-menu" aria-label={t("composer.tools.menu")}>
          <div className="composer-tool-menu-header">
            <small>{t("composer.tools.workspaceAgentImpact")}</small>
            {!testDialog && menuError && <PanelFeedback message={failureSummary(menuError)} />}
            <button type="button" className="composer-tool-refresh"
              title={t("composer.tools.refresh")} aria-label={t("composer.tools.refresh")} disabled={loading}
              onClick={() => void load()}>
              <span className="codicon codicon-refresh" aria-hidden="true" />
            </button>
          </div>
          {status && <span className="feedback-announcement" role="status">{status}</span>}
          <AgentToolTree
            groups={groups}
            loading={loading}
            savingToolIds={savingToolIds}
            saveError={rowError}
            runs={runs}
            testingTools={testingTools}
            collapsedGroups={collapsedGroups}
            onToggleCollapsed={(groupId) => setCollapsedGroups((current) => {
              const next = new Set(current);
              if (next.has(groupId)) next.delete(groupId);
              else next.add(groupId);
              return next;
            })}
            onToggleGroupCapability={toggleGroupCapability}
            onToggleToolExecution={toggleToolExecution}
            onToggleToolModelVisibility={toggleToolModelVisibility}
            onRunTest={runTest}
          />
          {testDialog ? <ModalDialog className="composer-tool-test-confirm" aria-label={t("composer.tools.test")}
            onClose={() => setTestDialog(null)}>
              <strong>{t("composer.tools.testNamed", testDialog.name)}</strong>
              <TestHistory key={JSON.stringify([observationScopeKey, testDialog.tool_id])}
                target={target} source={{ port: apiPort, toolName: testDialog.tool_id }} />
              <p>{t("composer.tools.testCostNotice")}</p>
              {error ? <div className="composer-tool-error failure-summary bkyd-error-notice" role="alert">{failureSummary(error)}</div>
                : !availableModels ? <small role="status">{t("composer.tools.loading")}</small>
                : availableModels.length === 0 ? <small role="status">{t("configuration.plan.noModels")}</small> : null}
              {availableModels?.length ? <ModelReferencePicker multiple label={t("configuration.modelPicker.choose")}
                caption={selectedModels.length ? t("configuration.modelPicker.selected", selectedModels.length) : t("configuration.modelPicker.choose")}
                choices={availableModels.map(model => ({
                  reference: model.model_ref, name: model.name, model: model.model, providerName: model.provider_name,
                }))} selected={selectedModels} onChoose={reference => setSelectedModels(current =>
                  current.some(ref => sameModel(ref, reference)) ? current.filter(ref => !sameModel(ref, reference)) : [...current, reference])} /> : null}
              <label>{t("composer.tools.testRepetitions")}
                <input type="number" min={1} max={20} value={repetitions || ""} onChange={(event) => setRepetitions(Math.min(20, Number(event.target.value) || 0))} />
              </label>
              <label><input type="checkbox" checked={testCostAcknowledged} onChange={(event) => setTestCostAcknowledged(event.target.checked)} />{t("composer.tools.testCostAcknowledge")}</label>
              <div className="composer-tool-test-actions">
                <button type="button" onClick={() => setTestDialog(null)}>{t("dialogs.cancel")}</button>
                <button type="button" disabled={selectedModels.length === 0 || repetitions < 1 || !testCostAcknowledged} onClick={confirmTest}>{t("composer.tools.testConfirm")}</button>
              </div>
          </ModalDialog> : null}
      </section>}
    </details>
  );
}
