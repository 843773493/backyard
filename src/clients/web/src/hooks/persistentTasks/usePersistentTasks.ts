import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import * as api from "../../api/persistentTasks";
import type { GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";
import { errorMessage } from "../../utils/errorMessage";
import { requestTaskMutation, settleTaskOperation, type TaskMutation } from "./taskActions";

type CatalogPage = api.TaskCatalogPage;
export function usePersistentTasks(port: number, target: GatewayWorkspaceRequestTarget, sessionId?: string, active = true,
  observe?: (event: api.TaskObservation) => void, page?: CatalogPage) {
  const owner = useMemo(() => ({ ...target }), [target.gateway_id, target.workspace_id, target.gateway_connection_id]);
  const scope = useMemo(() => ({ controller: new AbortController(), reader: new AbortController(), busy: false, observation: 0 }), [port, owner, sessionId]);
  const current = useRef(scope);
  current.current = scope;
  const [version, setVersion] = useState(0);
  const observer = useRef(observe); observer.current = observe;
  const [historySnapshot, setHistorySnapshot] = useState<{ reader: AbortController }>();
  const [view, setView] = useState({ scope, items: [] as api.PersistentTaskDTO[], runtime: null as api.TaskRuntimeStatusDTO | null,
    session_goal: null as api.PersistentTaskSnapshot["session_goal"], loaded: false,
    actionError: null as string | null, refreshError: null as string | null, streamError: null as string | null, busy: false });
  const [selection, setSelection] = useState<{ scope: typeof scope; id: string; task?: api.PersistentTaskDTO }>({ scope, id: "" });
  const [catalogEpoch, invalidateCatalog] = useState(0);
  const [catalog, setCatalog] = useState<{ scope: typeof scope; page: CatalogPage; items: api.PersistentTaskDTO[]; next?: string; error?: string }>();
  const [visibility, setVisibility] = useState<{ scope: typeof scope; task: api.PersistentTaskDTO }>();
  const projected = visibility?.scope === scope ? visibility.task : undefined;
  const items = view.scope !== scope ? [] : projected ? [
    ...(projected.keep_visible ? [projected] : []), ...view.items.filter(item => item.task_id !== projected.task_id),
  ] : view.items;
  const selected = selection.scope === scope ? items.find(item => item.task_id === selection.id) ?? selection.task ?? null : null;
  const [history, setHistory] = useState({ scope, taskId: "", runs: [] as api.PersistentTaskRunSummaryDTO[], nextBefore: undefined as string | undefined, loading: false, error: null as string | null });
  const historyRequest = useRef<{ controller: AbortController; taskId: string; changes: Map<string, api.PersistentTaskRunSummaryDTO> }>();
  const latestHistory = useRef(history); latestHistory.current = history;
  const taskId = selected?.task_id ?? "";

  useEffect(() => {
    const controller = new AbortController();
    scope.controller = controller;
    setView({ scope, items: [], runtime: null, session_goal: null, loaded: false, actionError: null, refreshError: null, streamError: null, busy: false });
    setSelection({ scope, id: "" });
    return () => { controller.abort(); scope.reader.abort(); };
  }, [scope]);

  useEffect(() => {
    if (!active) return;
    const reader = new AbortController();
    scope.reader = reader;
    let receivedSnapshot = false;
    const valid = () => current.current === scope && !reader.signal.aborted;
    const publish = (next: api.PersistentTaskSnapshot) => {
      if (!valid()) return;
      scope.observation += 1;
      setView((previous) => ({ ...previous, scope, ...next, loaded: true, refreshError: null, streamError: null }));
      setSelection(previous => {
        const task = next.items.find(item => item.task_id === previous.id);
        return previous.scope === scope && task ? { ...previous, task } : previous;
      });
      if (!receivedSnapshot || next.history_invalidated !== false) setHistorySnapshot({ reader });
      receivedSnapshot = true;
      observer.current?.({ snapshot: next });
    };
    const changed = (next: api.PersistentTaskChangedDTO) => {
      if (!valid()) return;
      scope.observation += 1;
      setView(previous => ({ ...previous, items: api.currentTaskItems(previous.items, next) }));
      setSelection(previous => previous.scope === scope && previous.id === next.task_id
        ? next.task ? { ...previous, task: next.task } : { scope, id: "" } : previous);
      if (!next.task || api.isSettledTask(next.task)) invalidateCatalog(epoch => epoch + 1);
      const run = next.run;
      const request = historyRequest.current;
      if (run && request?.taskId === run.task_id) request.changes.set(run.run_id, run);
      if (run) setHistory((previous) => {
        if (previous.scope !== scope || previous.taskId !== run.task_id) return previous;
        const existing = previous.runs.some((item) => item.run_id === run.run_id);
        if (!existing && previous.runs.length && run.run_sequence < previous.runs[0].run_sequence) return previous;
        return { ...previous, runs: [...previous.runs.filter((item) => item.run_id !== run.run_id), run].sort((a, b) => a.run_sequence - b.run_sequence) };
      });
      observer.current?.({ changed: next });
    };
    void (async () => {
      try {
        if (valid()) await api.watchPersistentTasks(port, owner, reader.signal, publish, changed, sessionId);
      } catch (cause) {
        if (valid()) {
          reader.abort();
          setView((previous) => ({ ...previous, scope, streamError: errorMessage(cause) }));
        }
      }
    })();
    return () => reader.abort();
  }, [port, owner, scope, version, sessionId, active]);

  useEffect(() => {
    if (!active || !page || historySnapshot?.reader !== scope.reader) return;
    const controller = new AbortController();
    void api.listPersistentTasks(port, owner, controller.signal, sessionId, page).then(next => {
      if (!controller.signal.aborted && current.current === scope) {
        setCatalog({ scope, page, items: next.items, next: next.next_before ?? undefined });
        setSelection(previous => {
          const task = next.items.find(item => item.task_id === previous.id);
          return previous.scope === scope && task && (task.sync_version ?? task.revision) >=
            (previous.task?.sync_version ?? previous.task?.revision ?? 0) ? { ...previous, task } : previous;
        });
      }
    }, cause => {
      if (!controller.signal.aborted && current.current === scope) {
        setCatalog(previous => ({ scope, page, items: previous?.scope === scope && previous.page === page ? previous.items : [],
          next: previous?.scope === scope && previous.page === page ? previous.next : undefined, error: errorMessage(cause) }));
      }
    });
    return () => controller.abort();
  }, [active, port, owner, scope, sessionId, page, catalogEpoch, historySnapshot]);

  const readHistory = useCallback((before?: string) => {
    if (!active || !taskId || current.current !== scope || historySnapshot?.reader !== scope.reader) return;
    historyRequest.current?.controller.abort();
    const controller = new AbortController();
    const changes = new Map<string, api.PersistentTaskRunSummaryDTO>();
    historyRequest.current = { controller, taskId, changes };
    const baseline = latestHistory.current;
    setHistory((previous) => ({ ...previous, scope, taskId,
      runs: previous.scope === scope && previous.taskId === taskId ? previous.runs : [],
      nextBefore: previous.scope === scope && previous.taskId === taskId ? previous.nextBefore : undefined,
      loading: true, error: null }));
    void api.listPersistentTaskRuns(port, owner, taskId, controller.signal, before).then(({ items, next_before: nextBefore }) => {
      if (controller.signal.aborted || current.current !== scope) return;
      setHistory((previous) => {
        if (previous.scope !== scope || previous.taskId !== taskId) return previous;
        const oldest = items[0]?.run_sequence;
        // 新旧窗口有重叠时保留已读的旧页。脱节时从新页游标继续，避免跳过中间记录。
        const older = !before && nextBefore && oldest !== undefined && baseline.scope === scope && baseline.taskId === taskId
          && baseline.runs.some(run => run.run_sequence === oldest)
          ? previous.runs.filter((run) => run.run_sequence < oldest) : [];
        const runs = new Map((before ? previous.runs : older).map((run) => [run.run_id, run]));
        for (const run of items) runs.set(run.run_id, run);
        // 请求期间到达的实时更新优先，避免较早开始的分页响应覆盖新状态。
        for (const run of changes.values()) {
          if (oldest === undefined || run.run_sequence >= oldest) runs.set(run.run_id, run);
        }
        return { scope, taskId, runs: [...runs.values()].sort((a, b) => a.run_sequence - b.run_sequence),
          nextBefore: older.length ? previous.nextBefore : nextBefore, loading: false, error: null };
      });
    }, (cause: unknown) => {
      if (!controller.signal.aborted && current.current === scope) setHistory((previous) => ({ ...previous, loading: false, error: errorMessage(cause) }));
    }).finally(() => {
      if (historyRequest.current?.controller === controller) historyRequest.current = undefined;
    });
  }, [port, owner, scope, taskId, active, historySnapshot]);

  useEffect(() => {
    readHistory();
    return () => { historyRequest.current?.controller.abort(); historyRequest.current = undefined; };
  }, [readHistory, version]);

  const act = useCallback(async (operation: () => Promise<api.PersistentTaskDTO | null>, reconnect = false, selectReceipt = true) => {
    if (current.current !== scope || scope.controller.signal.aborted || scope.busy) return false;
    scope.busy = true;
    // 操作等待期间继续接收运行更新；较早的回执和回读不能覆盖这些新观察。
    const observation = scope.observation;
    setView((previous) => ({ ...previous, scope, busy: true, ...(reconnect ? {} : { actionError: null }) }));
    const valid = () => current.current === scope && !scope.controller.signal.aborted;
    const result = await settleTaskOperation(port, owner, scope.controller.signal, operation, (result) => {
      if (valid()) {
        if (scope.observation === observation) {
          setView((previous) => ({ ...previous, items: [
            ...(api.inCurrentTaskList(result) ? [result] : []), ...previous.items.filter(item => item.task_id !== result.task_id),
          ] }));
          setSelection(previous => selectReceipt || previous.id === result.task_id ? { scope, id: result.task_id, task: result } : previous);
          if (api.isSettledTask(result)) invalidateCatalog(epoch => epoch + 1);
        } else if (selectReceipt) {
          setSelection(previous => previous.id === result.task_id ? previous : { scope, id: result.task_id, task: result });
        }
      }
    }, sessionId);
    if (valid()) {
      scope.busy = false;
      setView((previous) => ({ ...previous, ...(scope.observation === observation ? result.snapshot ?? {} : {}), loaded: Boolean(result.snapshot) || previous.loaded,
        refreshError: reconnect && scope.observation === observation ? result.error : result.snapshot ? null : previous.refreshError,
        actionError: reconnect ? previous.actionError : result.error, busy: false }));
      if (reconnect ? result.snapshot : scope.reader.signal.aborted) setVersion((value) => value + 1);
    }
    return valid() && result.succeeded;
  }, [port, owner, scope, sessionId]);

  const select = useCallback((id: string, task?: api.PersistentTaskDTO) => setSelection({ scope, id, task }), [scope]);

  return {
    items, selected, loaded: view.scope === scope && view.loaded, busy: view.scope === scope && view.busy,
    actionError: view.scope === scope ? view.actionError : null,
    listError: view.scope === scope ? view.refreshError ?? view.streamError : null,
    runtime: view.scope === scope ? view.runtime : null,
    catalog: catalog?.scope === scope && catalog.page === page ? {
      ...catalog, items: projected ? catalog.items.map(item => item.task_id === projected.task_id ? projected : item) : catalog.items,
    } : undefined,
    refreshCatalog: () => invalidateCatalog(epoch => epoch + 1),
    sessionGoal: view.scope === scope ? view.session_goal : null,
    history: history.scope === scope && history.taskId === selected?.task_id ? history : null,
    select,
    loadOlder: () => { if (history.nextBefore && !history.loading) readHistory(history.nextBefore); },
    isCurrent: () => current.current === scope && !scope.controller.signal.aborted,
    refresh: () => act(async () => null, true),
    create: (configuration: api.PersistentTaskConfigurationDTO, key: string) => act(() => api.createPersistentTask(port, owner, configuration, key, scope.controller.signal)),
    run: async (task: api.PersistentTaskDTO, action: TaskMutation, configuration?: api.PersistentTaskConfigurationDTO, selectReceipt = true) => {
      const result = act(() => {
        if (action === "archive" || action === "keep_visible") {
          setVisibility({ scope, task: { ...task, keep_visible: action === "keep_visible" } });
        }
        return requestTaskMutation(port, owner, task, action, scope.controller.signal, configuration);
      }, false, selectReceipt);
      try { return await result; }
      finally {
        setVisibility(previous => previous?.scope === scope && previous.task.task_id === task.task_id ? undefined : previous);
      }
    },
  };
}
