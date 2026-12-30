import type { ConfigFieldPageDTO } from "@backyard/protocol/json/common/v1/config";
import { sharedObservation } from "./stream/sharedObservation";
import { defineRealtimeEvent, RealtimeProtocolError } from "../../../../shared/realtime.js";
import { HttpRequestError } from "./http";
import { gatewayRequestKey, gatewayWorkspaceKey, workspaceRequestKey, type GatewayRequestTarget } from "./workspaceIdentity";
import { consumeRealtimeSubscription } from "./stream/realtime";
import { validateConfigEventDTO, validateGatewayConfigEventDTO } from "../../../../shared/sseRuntimeValidators.js";
import type { APIResponse, ConfigSourcesDTO } from "../types/backend";
import type { ConfigDefinitionCopyDTO, ConfigDefinitionSourcesDTO, ConfigDefinitionSyncExportDTO, ConfigDefinitionSyncPreviewDTO, ConfigDefinitionSyncRequest } from "@backyard/protocol/json/workspace/v2/public";
import type { ConfigReloadStatusDTO, ConfigSourceDocumentDTO, ConfigSourceEditRequest, ConfigSourcePreflightDTO, LlmDiscoverRequest, LlmTestRequest, LlmTestStartDTO, LlmTestDeltaDTO, LlmTestResultDTO } from "@backyard/protocol/json/workspace/v2/public";
import { LlmProbeObservationDTO, LlmDiscoverResultDTO, LlmModelCatalogDTO } from "@backyard/protocol/json/workspace/v2/public";
import type { LlmProvidersDTO, ModelTestHistoryDTO } from "@backyard/protocol/json/workspace/v2/public";
import type { GatewayWorkspaceRequestTarget } from "./workspaceIdentity";
import type { ConfigActiveOptionsInspectionDTO, ConfigPlanModelOptionsDTO } from "@backyard/protocol/json/workspace/v2/public";
import { gatewayWorkspaceRequestHeaders, requestGatewayResponse, requestJson, unwrapApiData } from "./http";
import { consumeSseResponse, decodeJsonSseData, defineSseEvent, SseProtocolError } from "../sse/sseClient";
import { validateLlmTestStartDTO, validateLlmTestDeltaDTO, validateLlmTestResultDTO } from "../../../../shared/sseRuntimeValidators.js";
import { readWorkspaceObservationState, subscribeWorkspaceObservation } from "../hooks/workspace/workspaceObservationLifecycle";

function assertProbeTarget(observation: LlmProbeObservationDTO | undefined, input: LlmDiscoverRequest): void {
  if (observation?.gateway_id !== input.gateway_id || observation.workspace_id !== input.workspace_id
    || observation.provider_id !== input.provider_id || observation.mode !== input.mode
    || observation.edit_version !== input.edit_version || (observation.source_key ?? undefined) !== input.source_key) {
    throw new SseProtocolError("模型探测回执不属于原目标、连接或编辑版本");
  }
}

function assertDocumentTarget(document: Pick<ConfigSourceDocumentDTO, 'gateway_id' | 'workspace_id' | 'source_key' | 'edit'>,
  target: GatewayWorkspaceRequestTarget, sourceKey: string,
  idempotencyKey?: string): void {
  if (document.gateway_id !== target.gateway_id || document.workspace_id !== target.workspace_id || document.source_key !== sourceKey
      || (idempotencyKey !== undefined && document.edit && document.edit.idempotency_key !== idempotencyKey)) {
    throw new Error("配置来源回执不属于原 Gateway／工作区、来源或提交");
  }
}

export async function searchConfigFields(target: GatewayWorkspaceRequestTarget, key: string, params: URLSearchParams, signal: AbortSignal) {
  return unwrapApiData(await requestJson<APIResponse<ConfigFieldPageDTO>>(0, `/api/v1/config/sources/${encodeURIComponent(key)}/fields?${params}`, {
    headers: gatewayWorkspaceRequestHeaders(target), cache: "no-store", signal,
  }));
}

export async function listConfigSources(port: number, target: GatewayWorkspaceRequestTarget, signal?: AbortSignal): Promise<ConfigSourcesDTO> {
  return unwrapApiData(await requestJson<APIResponse<ConfigSourcesDTO>>(port, "/api/v1/config/sources", {
    headers: gatewayWorkspaceRequestHeaders(target), cache: "no-store", signal,
  }));
}

/** 无草稿时只读原 active 快照；不预检草稿、不读取当前父文件。 */
export async function inspectActiveConfigOptions(target: GatewayWorkspaceRequestTarget,
  selector: { provider_id: string; model_id?: string }, signal?: AbortSignal): Promise<ConfigActiveOptionsInspectionDTO> {
  const route = { ...target };
  const query = new URLSearchParams({ provider_id: selector.provider_id,
    ...(selector.model_id === undefined ? {} : { model_id: selector.model_id }) });
  const result = unwrapApiData(await requestJson<APIResponse<ConfigActiveOptionsInspectionDTO>>(0,
    `/api/v1/config/llm/inspection?${query}`, {
      headers: gatewayWorkspaceRequestHeaders(route), cache: "no-store", signal,
    }));
  if (result.gateway_id !== route.gateway_id || result.workspace_id !== route.workspace_id) {
    throw new Error("已发布选项回执不属于原 Gateway／工作区");
  }
  if (result.provider_options?.provider_id !== selector.provider_id) throw new Error("服务选项回执不属于原服务");
  if (selector.model_id !== undefined && (result.model_options?.model_ref?.provider_id !== selector.provider_id
      || result.model_options.model_ref.model_id !== selector.model_id)) throw new Error("模型选项回执不属于原模型");
  return result;
}

export async function listLlmCatalog(target: GatewayWorkspaceRequestTarget, provider: string, signal?: AbortSignal): Promise<LlmModelCatalogDTO> {
  return LlmModelCatalogDTO.fromJSON(unwrapApiData(await requestJson<APIResponse<LlmModelCatalogDTO>>(0,
    `/api/v1/config/llm/catalog?provider=${encodeURIComponent(provider)}`, {
      headers: gatewayWorkspaceRequestHeaders(target), cache: "no-store", signal,
    })));
}

export async function listLlmProviders(target: GatewayWorkspaceRequestTarget, signal?: AbortSignal): Promise<LlmProvidersDTO> {
  return unwrapApiData(await requestJson<APIResponse<LlmProvidersDTO>>(0, '/api/v1/config/llm/providers', {
    headers: gatewayWorkspaceRequestHeaders(target), cache: 'no-store', signal,
  }));
}

/** 一次性目录请求使用独立的完整期限；不保存来源、不重放上游操作。 */
export async function discoverLlmModels(port: number, target: GatewayWorkspaceRequestTarget, input: LlmDiscoverRequest,
  signal?: AbortSignal): Promise<LlmDiscoverResultDTO> {
  const route = { ...target };
  if (input.gateway_id !== route.gateway_id || input.workspace_id !== route.workspace_id) throw new Error("模型发现请求不属于原 Gateway／工作区");
  const result = LlmDiscoverResultDTO.fromJSON(unwrapApiData(await requestJson<APIResponse<LlmDiscoverResultDTO>>(port, "/api/v1/config/llm/discover", {
    method: "POST", headers: gatewayWorkspaceRequestHeaders(route), body: JSON.stringify(input),
    cache: "no-store", timeoutMs: 20_000, signal,
  })));
  assertProbeTarget(result.observation, input);
  return result;
}

/** 单次 POST 从取头到终态共用总期限；任何失败均不重放推理请求。 */
export async function testLlmModel(port: number, target: GatewayWorkspaceRequestTarget, input: LlmTestRequest,
  options: { signal: AbortSignal; onStart: (event: LlmTestStartDTO) => void; onDelta: (event: LlmTestDeltaDTO) => void },
): Promise<LlmTestResultDTO> {
  const route = { ...target };
  if (input.gateway_id !== route.gateway_id || input.workspace_id !== route.workspace_id) throw new Error("模型测试请求不属于原 Gateway／工作区");
  const abort = new AbortController();
  const cancel = () => abort.abort(options.signal.reason);
  options.signal.addEventListener("abort", cancel, { once: true });
  if (options.signal.aborted) cancel();
  const timer = setTimeout(() => abort.abort(new DOMException("模型测试总期限已到", "TimeoutError")), (input.timeout_seconds + 5) * 1000);
  let response: Response | undefined;
  try {
    response = await requestGatewayResponse(port, "/api/v1/config/llm/test", {
      method: "POST", headers: { ...gatewayWorkspaceRequestHeaders(route), "Content-Type": "application/json" }, body: JSON.stringify(input),
      cache: "no-store", timeoutMs: 0, signal: abort.signal,
    });
    const requestId = response.headers.get("X-Request-ID");
    if (!requestId) throw new SseProtocolError("模型测试响应缺少 request_id");
    let start: LlmTestStartDTO | undefined;
    let result: LlmTestResultDTO | undefined;
    const assertIdentity = (event: LlmTestStartDTO) => {
      assertProbeTarget(event.observation, input);
      if (event.request_id !== requestId || event.model_ref?.provider_id !== input.provider_id
        || event.model_ref.model_id !== input.model_id || input.streaming !== undefined && event.streaming !== input.streaming) {
        throw new SseProtocolError("模型测试事件的请求、模型或模式不一致");
      }
    };
    await consumeSseResponse(response, { signal: abort.signal, events: {
      start: defineSseEvent((data, frame) => {
        const event: unknown = decodeJsonSseData(data, frame);
        if (!validateLlmTestStartDTO(event)) throw new SseProtocolError("模型测试 start 结构无效");
        return event as LlmTestStartDTO;
      }, event => {
        if (start || result) throw new SseProtocolError("模型测试重复 start");
        assertIdentity(event);
        start = event;
        options.onStart(event);
      }),
      delta: defineSseEvent((data, frame) => {
        const event: unknown = decodeJsonSseData(data, frame);
        if (!validateLlmTestDeltaDTO(event)) throw new SseProtocolError("模型测试 delta 结构无效");
        return event as LlmTestDeltaDTO;
      }, event => {
        if (!start || result || event.request_id !== requestId) throw new SseProtocolError("模型测试 delta 顺序或请求不一致");
        options.onDelta(event);
      }),
      result: defineSseEvent((data, frame) => {
        const event: unknown = decodeJsonSseData(data, frame);
        if (!validateLlmTestResultDTO(event)) throw new SseProtocolError("模型测试 result 结构无效");
        return event as LlmTestResultDTO;
      }, event => {
        if (!start || result) throw new SseProtocolError("模型测试终态顺序无效");
        assertIdentity(event);
        // 生成映射按协议字段排序，JSON 对象的键顺序不参与观察版本身份。
        const observationJson = (value: LlmProbeObservationDTO | undefined) => {
          const normalized = LlmProbeObservationDTO.fromJSON(value);
          normalized.source_baseline = Object.fromEntries(Object.entries(normalized.source_baseline).sort(([left], [right]) => left.localeCompare(right)));
          return JSON.stringify(LlmProbeObservationDTO.toJSON(normalized));
        };
        if (event.streaming !== start.streaming || observationJson(event.observation) !== observationJson(start.observation)) {
          throw new SseProtocolError("模型测试终态改变了本次冻结观察版本");
        }
        result = event;
      }),
    } });
    abort.signal.throwIfAborted();
    if (!result) throw new SseProtocolError(`模型测试连接结束但没有终态: request_id=${requestId}`);
    return result;
  } catch (error) {
    if (abort.signal.aborted) throw abort.signal.reason;
    throw error;
  } finally {
    clearTimeout(timer);
    options.signal.removeEventListener("abort", cancel);
    if (response?.body && !response.bodyUsed && !response.body.locked) await response.body.cancel();
  }
}

/** 正文与 CAS 只消费原来源 owner；查询提交沿用原幂等键。 */
export async function getConfigSourceDocument(port: number, target: GatewayWorkspaceRequestTarget, sourceKey: string,
  { idempotencyKey, signal, operation }: { idempotencyKey?: string; signal?: AbortSignal; operation?: "refresh" } = {}): Promise<ConfigSourceDocumentDTO> {
  const route = { ...target };
  const query = idempotencyKey === undefined ? "" : `?${new URLSearchParams({ idempotency_key: idempotencyKey })}`;
  const document = unwrapApiData(await requestJson<APIResponse<ConfigSourceDocumentDTO>>(port,
    `/api/v1/config/sources/${encodeURIComponent(sourceKey)}${query}`, {
      headers: gatewayWorkspaceRequestHeaders(route), cache: "no-store", signal, operation,
    }));
  assertDocumentTarget(document, route, sourceKey, idempotencyKey);
  return document;
}

export async function inspectSourcePlanModels(target: GatewayWorkspaceRequestTarget, sourceKey: string,
  planId: string, intent: ConfigSourceEditRequest | undefined, signal?: AbortSignal): Promise<ConfigPlanModelOptionsDTO[]> {
  const query = new URLSearchParams({ plan_id: planId });
  return unwrapApiData(await requestJson<APIResponse<ConfigPlanModelOptionsDTO[]>>(0,
    `/api/v1/config/sources/${encodeURIComponent(sourceKey)}/model-options?${query}`, {
      ...(intent ? { method: "POST", body: JSON.stringify(intent) } : {}),
      headers: gatewayWorkspaceRequestHeaders(target), cache: "no-store", signal,
    }));
}

/** 同一意图原样预检和保存；不在客户端合并来源或更新 active。 */
export async function preflightConfigSource(port: number, target: GatewayWorkspaceRequestTarget, intent: ConfigSourceEditRequest,
  signal?: AbortSignal, selector?: { provider_id: string; model_id?: string }): Promise<ConfigSourcePreflightDTO> {
  const route = { ...target };
  if (intent.gateway_id !== route.gateway_id || intent.workspace_id !== route.workspace_id) throw new Error("配置编辑意图不属于原 Gateway／工作区");
  const { source_key: sourceKey } = intent;
  const query = selector ? `?${new URLSearchParams({ provider_id: selector.provider_id,
    ...(selector.model_id === undefined ? {} : { model_id: selector.model_id }) })}` : '';
  const result = unwrapApiData(await requestJson<APIResponse<ConfigSourcePreflightDTO>>(port,
    `/api/v1/config/sources/${encodeURIComponent(sourceKey)}/preflight${query}`, {
      method: "POST", headers: gatewayWorkspaceRequestHeaders(route), body: JSON.stringify(intent), cache: "no-store", signal,
    }));
  if (!result.document) throw new Error("配置预检没有返回原来源完整文档");
  assertDocumentTarget(result.document, route, sourceKey);
  if (selector && result.provider_options?.provider_id !== selector.provider_id) throw new Error("服务选项回执不属于原服务");
  if (selector?.model_id !== undefined && (result.model_options?.model_ref?.provider_id !== selector.provider_id
      || result.model_options.model_ref.model_id !== selector.model_id)) throw new Error("模型选项回执不属于原模型");
  return result;
}

export async function prepareConfigDefinitionCopy(target: GatewayWorkspaceRequestTarget, intent: ConfigSourceEditRequest,
  providerId: string, modelId: string | undefined, name: string, signal: AbortSignal): Promise<ConfigDefinitionCopyDTO> {
  if (intent.gateway_id !== target.gateway_id || intent.workspace_id !== target.workspace_id) throw new Error("配置编辑意图不属于原 Gateway／工作区");
  const query = new URLSearchParams({ provider_id: providerId, name });
  if (modelId !== undefined) query.set("model_id", modelId);
  return unwrapApiData(await requestJson<APIResponse<ConfigDefinitionCopyDTO>>(0,
    `/api/v1/config/sources/${encodeURIComponent(intent.source_key)}/definition-copy?${query}`, {
      method: "POST", headers: gatewayWorkspaceRequestHeaders(target), body: JSON.stringify(intent), cache: "no-store", signal,
    }));
}

export async function listDefinitionSources(target: GatewayWorkspaceRequestTarget, signal: AbortSignal) {
  const result = unwrapApiData(await requestJson<APIResponse<ConfigDefinitionSourcesDTO>>(0,
    '/api/v1/config/definition-sync/sources', { headers: gatewayWorkspaceRequestHeaders(target), cache: 'no-store', signal }));
  if (result.gateway_id !== target.gateway_id || result.workspace_id !== target.workspace_id) {
    throw new Error('导入目录不属于原 Gateway／工作区');
  }
  return result;
}

export async function readConfigDefinitionSync(target: GatewayWorkspaceRequestTarget, sourceKey: string,
  selection: readonly string[], signal: AbortSignal, sourceRevision?: string): Promise<ConfigDefinitionSyncExportDTO> {
  const query = new URLSearchParams();
  if (sourceRevision !== undefined) query.set('source_revision', sourceRevision);
  for (const id of selection) query.append('item', id);
  const result = unwrapApiData(await requestJson<APIResponse<ConfigDefinitionSyncExportDTO>>(0,
    `/api/v1/config/sources/${encodeURIComponent(sourceKey)}/definition-sync?${query}`, {
      headers: gatewayWorkspaceRequestHeaders(target), cache: 'no-store', signal,
    }));
  assertDocumentTarget(result, target, sourceKey);
  return result;
}

export async function previewConfigDefinitionSync(target: GatewayWorkspaceRequestTarget, intent: ConfigSourceEditRequest,
  batch: ConfigDefinitionSyncRequest['definitions'], signal: AbortSignal): Promise<ConfigDefinitionSyncPreviewDTO> {
  if (intent.gateway_id !== target.gateway_id || intent.workspace_id !== target.workspace_id) throw new Error('配置编辑意图不属于原 Gateway／工作区');
  const [kind] = Object.keys(batch);
  if (!kind) throw new Error('请选择要导入的配置');
  const { [kind]: definitions, ...related_definitions } = batch;
  if (!definitions) throw new Error('请选择要导入的配置');
  const request: ConfigDefinitionSyncRequest = { intent, kind, definitions, related_definitions };
  return unwrapApiData(await requestJson<APIResponse<ConfigDefinitionSyncPreviewDTO>>(0,
    `/api/v1/config/sources/${encodeURIComponent(intent.source_key)}/definition-sync`, {
      method: 'POST', headers: gatewayWorkspaceRequestHeaders(target), body: JSON.stringify(request), cache: 'no-store', signal,
    }));
}

export async function saveConfigSource(port: number, target: GatewayWorkspaceRequestTarget, intent: ConfigSourceEditRequest,
  signal?: AbortSignal): Promise<ConfigSourceDocumentDTO> {
  const route = { ...target };
  if (intent.gateway_id !== route.gateway_id || intent.workspace_id !== route.workspace_id) throw new Error("配置编辑意图不属于原 Gateway／工作区");
  const { source_key: sourceKey, idempotency_key: key } = intent;
  const document = unwrapApiData(await requestJson<APIResponse<ConfigSourceDocumentDTO>>(port,
    `/api/v1/config/sources/${encodeURIComponent(sourceKey)}`, {
      method: "PUT", headers: gatewayWorkspaceRequestHeaders(route), body: JSON.stringify(intent), cache: "no-store", signal,
    }));
  assertDocumentTarget(document, route, sourceKey, key);
  if (!document.edit) throw new Error("配置保存回执没有原提交记录，请用原幂等键查询");
  return document;
}

/** retry 只修改原 pending 状态；它不执行 Backend 重启或生成健康证明。 */
export async function retryConfigPending(port: number, target: GatewayWorkspaceRequestTarget, candidateRef: string,
  signal?: AbortSignal): Promise<ConfigReloadStatusDTO> {
  return unwrapApiData(await requestJson<APIResponse<ConfigReloadStatusDTO>>(port,
    `/api/v1/config/pending/retry?${new URLSearchParams({ candidate_ref: candidateRef })}`, {
      method: "POST", headers: gatewayWorkspaceRequestHeaders(target), cache: "no-store", signal,
    }));
}

export async function discardConfigPending(port: number, target: GatewayWorkspaceRequestTarget, candidateRef: string,
  active: { active_revision: number; active_digest: string }, signal?: AbortSignal): Promise<ConfigReloadStatusDTO> {
  return unwrapApiData(await requestJson<APIResponse<ConfigReloadStatusDTO>>(port,
    `/api/v1/config/pending/discard?${new URLSearchParams({ candidate_ref: candidateRef })}`, {
      method: "POST", headers: gatewayWorkspaceRequestHeaders(target), cache: "no-store", signal,
      body: JSON.stringify({ expected_active_revision: active.active_revision, expected_active_digest: active.active_digest }),
    }));
}

/** 配置正文仍由原来源读取；提交事件只使订阅范围失效。 */
export type ConfigChange = { active_revision?: number | null; source: string; result: string; changed_paths: string[]; applied_paths: string[] };
type ConfigChangeListener = (event?: ConfigChange) => void;
const observeConfig = sharedObservation<{ changed: ConfigChangeListener; disconnected?: () => void }, { connected: boolean }>(
  () => ({ connected: false }), (state, listener) => { if (state.connected) listener.changed(); },
);

export function watchConfigChanges(target: GatewayRequestTarget, signal: AbortSignal, changed: ConfigChangeListener, disconnected?: () => void): Promise<void> {
  const key = target.workspace_id ? workspaceRequestKey({ ...target, workspace_id: target.workspace_id })
    : "gateway:" + gatewayRequestKey(target);
  return observeConfig(key, { changed, disconnected }, signal, (sourceSignal, state, notify) =>
    streamConfigChanges({ ...target }, sourceSignal, event => {
      state.connected = true;
      notify(listener => listener.changed(event));
    }, () => { state.connected = false; notify(listener => listener.disconnected?.()); }));
}

async function streamConfigChanges(target: GatewayRequestTarget, signal: AbortSignal, changed: ConfigChangeListener, disconnected: () => void): Promise<void> {
  let cursor = 0;
  const observe = (signal: AbortSignal) => consumeRealtimeSubscription(0, () => {
    const query = new URLSearchParams({ after: String(cursor) });
    if (target.workspace_id) {
      return { path: `/api/v1/config/events/stream?${query}`,
        headers: gatewayWorkspaceRequestHeaders({ ...target, workspace_id: target.workspace_id }) };
    }
    if (target.gateway_connection_id) query.set('gateway_connection_id', target.gateway_connection_id);
    return { path: `/api/gateway/config/events/stream?${query}`, headers: { 'X-Backyard-Target-Gateway-Id': target.gateway_id } };
  }, { signal, target, onConnected: () => changed(), onDisconnected: disconnected, events: { config: defineRealtimeEvent((data, frame) => {
    const value = data;
    const validate = target.workspace_id ? validateConfigEventDTO : validateGatewayConfigEventDTO;
    if (!validate(value) || !frame.id || !Number.isSafeInteger(Number(frame.id))) throw new RealtimeProtocolError('配置事件格式无效');
    return { next: Number(frame.id), event: value as ConfigChange };
  }, ({ next, event }) => { cursor = next; changed(event); }) } });
  const connect = async (signal: AbortSignal) => {
    try { await observe(signal); }
    catch (error) {
      // 已保留的提交窗口之外只重置一次游标；最新正文由原 owner 补读。
      if (!(error instanceof HttpRequestError) || error.status !== 410 || signal.aborted) throw error;
      cursor = 0;
      await observe(signal);
    }
  };
  const scope = target.workspace_id ? gatewayWorkspaceKey({ ...target, workspace_id: target.workspace_id }) : null;
  let current: AbortController | undefined;
  let unsubscribe = () => {};
  let stop = () => {};
  try {
    await new Promise<void>((resolve, reject) => {
      const update = () => {
        if (signal.aborted) { resolve(); return; }
        if (readWorkspaceObservationState(scope).paused) { disconnected(); current?.abort(); return; }
        if (current) return;
        const connection = current = new AbortController();
        const settled = (result: () => void) => {
          current = undefined;
          // 本页安全重启结束后，原观察者继续使用同一游标。
          if (connection.signal.aborted) update();
          else result();
        };
        void connect(connection.signal).then(() => settled(resolve), error => settled(() => reject(error)));
      };
      unsubscribe = subscribeWorkspaceObservation(scope, update);
      stop = () => { current?.abort(); resolve(); };
      signal.addEventListener("abort", stop, { once: true });
      update();
    });
  } finally {
    unsubscribe();
    signal.removeEventListener("abort", stop);
    current?.abort();
  }
}

export async function modelTestHistory(target: GatewayWorkspaceRequestTarget, providerId: string, modelId: string,
  signal: AbortSignal): Promise<ModelTestHistoryDTO> {
  const query = new URLSearchParams({ provider_id: providerId, model_id: modelId });
  return unwrapApiData(await requestJson<APIResponse<ModelTestHistoryDTO>>(0, `/api/v1/config/llm/test/history?${query}`, {
    headers: gatewayWorkspaceRequestHeaders(target), cache: 'no-store', signal,
  }));
}
