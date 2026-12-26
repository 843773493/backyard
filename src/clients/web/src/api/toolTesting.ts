import type { ToolTestHistoryDTO } from "@backyard/protocol/json/workspace/v2/public";
import type { APIResponse, ModelReference } from "../types/backend";
import type {
  ToolCatalogItem,
  ToolSelectionChange,
  ToolTestRun,
  ToolTestRunList,
} from "../types/toolTesting";
import {
  gatewayWorkspaceRequestHeaders, HttpRequestError, isTransientNetworkError, normalizePageResult,
  requestGatewayResponse, requestJson, unwrapApiData,
} from "./http";
import { consumeSseResponse, decodeJsonSseData, defineSseEvent, SseProtocolError } from "../sse/sseClient";
import { isTemporaryRealtimeStatus, REALTIME_IDLE_TIMEOUT_MS, RealtimeDisconnectedError, runWithRealtimeReconnect } from "../../../../shared/realtime.js";
import type { GatewayWorkspaceRequestTarget } from "./workspaceIdentity";

export async function getToolCatalog(
  port: number,
  agentId: string,
  target?: GatewayWorkspaceRequestTarget,
): Promise<ToolCatalogItem[]> {
  const query = new URLSearchParams({ agent_id: agentId });
  return unwrapApiData(await requestJson<APIResponse<ToolCatalogItem[]>>(
    port,
    `/api/v1/tools?${query.toString()}`,
    { headers: target && gatewayWorkspaceRequestHeaders(target) },
  ));
}

export async function updateToolSelection(
  port: number,
  agentId: string,
  changes: ToolSelectionChange[],
  target?: GatewayWorkspaceRequestTarget,
): Promise<ToolCatalogItem[]> {
  return unwrapApiData(await requestJson<APIResponse<ToolCatalogItem[]>>(
    port,
    "/api/v1/tools/selection",
    {
      method: "PATCH",
      headers: target && gatewayWorkspaceRequestHeaders(target),
      body: JSON.stringify({ agent_id: agentId, changes }),
    },
  ));
}

export async function startToolTest(
  port: number,
  toolId: string,
  agentId: string,
  target?: GatewayWorkspaceRequestTarget,
  modelRefs: ModelReference[] = [],
  repetitions = 1,
): Promise<ToolTestRun> {
  return unwrapApiData(await requestJson<APIResponse<ToolTestRun>>(
    port,
    `/api/v1/tools/${encodeURIComponent(toolId)}/tests`,
    {
      method: "POST",
      headers: target && gatewayWorkspaceRequestHeaders(target),
      body: JSON.stringify({ agent_id: agentId, model_refs: modelRefs, repetitions }),
    },
  ));
}

export async function getToolTestRun(
  port: number,
  runId: string,
  target?: GatewayWorkspaceRequestTarget,
): Promise<ToolTestRun> {
  return unwrapApiData(await requestJson<APIResponse<ToolTestRun>>(
    port,
    `/api/v1/tools/tests/${encodeURIComponent(runId)}`,
    { headers: target && gatewayWorkspaceRequestHeaders(target) },
  ));
}

export async function observeToolTestRun(
  port: number,
  runId: string,
  target: GatewayWorkspaceRequestTarget,
  signal: AbortSignal,
  onProgress: (run: ToolTestRun) => void,
): Promise<void> {
  const path = `/api/v1/tools/tests/${encodeURIComponent(runId)}/events`;
  const deadline = AbortSignal.timeout(600_000);
  const lifetime = AbortSignal.any([signal, deadline]);
  await runWithRealtimeReconnect(async (established) => {
    let response: Response;
    try {
      response = await requestGatewayResponse(port, path, {
        headers: gatewayWorkspaceRequestHeaders(target), signal: lifetime,
      });
    } catch (error) {
      if (isTransientNetworkError(error) || error instanceof HttpRequestError && isTemporaryRealtimeStatus(error.status)) {
        throw new RealtimeDisconnectedError("工具测试观察连接中断", { path, cause: error });
      }
      throw error;
    }
    let ready = false;
    let terminal = false;
    const progress = (first: boolean) => defineSseEvent((data, frame) => {
      const run = decodeJsonSseData(data, frame) as ToolTestRun;
      if (ready === first || terminal || run?.run_id !== runId
        || !["queued", "running", "completed", "failed"].includes(run.status) || !Array.isArray(run.models)) {
        throw new SseProtocolError("工具测试进度的身份、状态或顺序不一致");
      }
      return run;
    }, run => {
      if (!ready) established();
      ready = true;
      terminal = run.status === "completed" || run.status === "failed";
      onProgress(run);
    });
    await consumeSseResponse(response, {
      signal: lifetime, idleTimeoutMs: REALTIME_IDLE_TIMEOUT_MS,
      readError: cause => new RealtimeDisconnectedError("工具测试观察连接中断", { path, cause }),
      events: {
        ready: progress(true), progress: progress(false),
        unconfirmed: defineSseEvent(decodeJsonSseData, () => { throw new ToolTestUnconfirmedError(); }),
      },
    });
    if (!lifetime.aborted && !terminal) throw new RealtimeDisconnectedError("工具测试观察提前结束", { path });
  }, lifetime).catch(error => {
    if (signal.aborted) return;
    if (error instanceof SseProtocolError || error instanceof HttpRequestError || error instanceof ToolTestUnconfirmedError) throw error;
    throw new ToolTestUnconfirmedError(error);
  });
  if (!signal.aborted && deadline.aborted) throw new ToolTestUnconfirmedError();
}

export class ToolTestUnconfirmedError extends Error {
  constructor(cause?: unknown) {
    super("工具测试状态未确认", { cause });
  }
}

export async function listToolTestRuns(
  port: number,
  target?: GatewayWorkspaceRequestTarget,
): Promise<ToolTestRun[]> {
  return normalizePageResult<ToolTestRun>(
    unwrapApiData(await requestJson<APIResponse<ToolTestRunList>>(
      port,
      "/api/v1/tools/tests?limit=50",
      { headers: target && gatewayWorkspaceRequestHeaders(target) },
    )),
    "工具测试记录列表",
  ).items;
}

export async function toolTestHistory(port: number, target: GatewayWorkspaceRequestTarget, toolName: string,
  signal: AbortSignal): Promise<ToolTestHistoryDTO> {
  const query = new URLSearchParams({ tool_name: toolName });
  return unwrapApiData(await requestJson<APIResponse<ToolTestHistoryDTO>>(port, `/api/v1/tools/tests/history?${query}`, {
    headers: gatewayWorkspaceRequestHeaders(target), cache: "no-store", signal,
  }));
}
