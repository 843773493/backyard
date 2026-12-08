import { useEffect, useState } from "react";
import { listPersistentTasks } from "../../api/persistentTasks";
import type { PersistentTaskDTO } from "../../api/persistentTasks";
import { workspaceOwnerFromKey } from "../../api/workspaceIdentity";
import { errorMessage } from "../../utils/errorMessage";

interface ForkTaskChoice {
  taskId: string;
  name: string;
}

const localUri = (uri: string | undefined, gatewayId: string) =>
  uri?.replace(`boxteam://${gatewayId}/workspace/`, "boxteam://workspace/");

function taskForSource(task: PersistentTaskDTO, sourceUri: string, gatewayId: string, workspaceId: string): ForkTaskChoice[] {
  if (task.workspace_id !== workspaceId || task.application_type !== "automation"
    || task.lifecycle === "complete" || task.lifecycle === "terminated") return [];
  const configuration = task.configuration;
  if (!configuration?.action) return [];
  const { action } = configuration;
  const target = action.generation?.session_strategy?.target;
  const targetUri = action.type_id === "builtin.runtime_source" ? action.target_uri
    : target && target.workspace_id === workspaceId
      ? `boxteam://workspace/${workspaceId}/resources/session/${target.session_id}/threads/${target.thread_id}` : undefined;
  return localUri(targetUri, gatewayId) === localUri(sourceUri, gatewayId)
    ? [{ taskId: task.task_id, name: configuration.name }] : [];
}

/** 只在用户展开任务选项时读取该会话的任务快照，按写入目标筛选精确 Thread。 */
export function useForkPersistentTasks(source: { workspaceKey: string; sessionId: string; uri: string; dialogKey: string } | undefined) {
  const { workspaceKey, sessionId, uri, dialogKey } = source ?? {};
  const [result, setResult] = useState<{ key: string; tasks?: ForkTaskChoice[]; error?: string }>();
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!dialogKey || !workspaceKey || !sessionId || !uri) return;
    const abort = new AbortController();
    const { gatewayId, workspaceId } = workspaceOwnerFromKey(workspaceKey);
    void listPersistentTasks(0, { gateway_id: gatewayId, workspace_id: workspaceId }, abort.signal, sessionId)
      .then(({ items }) => {
        if (!abort.signal.aborted) setResult({ key: dialogKey, tasks: items.flatMap(task => taskForSource(task, uri, gatewayId, workspaceId)) });
      }).catch(error => {
        if (!abort.signal.aborted) setResult({ key: dialogKey, error: errorMessage(error) });
      });
    return () => abort.abort();
  }, [dialogKey, workspaceKey, sessionId, uri, attempt]);
  const current = result?.key === dialogKey ? result : undefined;
  return { tasks: current?.tasks, error: current?.error, retry: () => { setResult(undefined); setAttempt(value => value + 1); } };
}
