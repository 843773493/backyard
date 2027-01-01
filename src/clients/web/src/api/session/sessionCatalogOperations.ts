import { consumeRealtimeSubscription } from "../stream/realtime";
import { defineRealtimeEvent, RealtimeProtocolError } from "../../../../../shared/realtime.js";
import { validateNavigationSnapshotDTO } from "../../../../../shared/sseRuntimeValidators.js";
import type { APIResponse, SessionCatalogNode } from "../../types/backend";
import {
  gatewayWorkspaceRequestHeaders,
  requestJson,
  unwrapApiData,
} from "../http";
import type { NavigationNodeUpdateDTO, NavigationSessionInsertionDTO, NavigationSnapshotDTO, SessionCatalogPageDTO } from "@backyard/protocol/json/workspace/v2/public";
import type { GatewayWorkspaceRequestTarget } from "../workspaceIdentity";
import { workspaceRequestKey } from "../workspaceIdentity";

/**
 * 会话目录异步 mutation 协议客户端（OpenSpec 8.1-H）。
 *
 * 同步 PATCH/PUT/DELETE 目录端点不得成为第二业务 writer：本模块是目录写协议的
 * **唯一** HTTP 入口，所有导航写操作都先经本地 outbox 持久化，再走这里的批量入队。
 *
 * 工作区后端通过 operations:enqueue 持久入队；状态与事件接口返回权威终态。
 */

export type NavigationMutationKind =
  | "create_folder"
  | "rename_node"
  | "move_node"
  | "delete_folder"
  | "delete_session"
  | "archive_session"
  | "restore_session";

/** operation 状态闭集；`dependency_failed` 只能由 `queued` 直接进入。 */
export type NavigationMutationState =
  | "queued"
  | "running"
  | "committed"
  | "rejected"
  | "cancelled"
  | "dependency_failed";

/** 终态闭集：进入后只保留 compact tombstone，迟到重放返回原 terminal。 */
export const NAVIGATION_MUTATION_TERMINAL_STATES: readonly NavigationMutationState[] = [
  "committed",
  "rejected",
  "cancelled",
  "dependency_failed",
];

/**
 * 后端明确背压、可安全重试的 HTTP 状态闭集。这是唯一的权威定义：目录写协议
 * （outbox 驱动判定「结果未知」）与目录读协议（分支读取判定「可重试」）都必须
 * 引用这里，不得各自维护一份同值集合。
 *
 * 只放明确表示「服务端未受理、稍后重试即可」的状态：请求超时/过早、限流，以及
 * Gateway 代理上游不可用。5xx 中其余状态（如 500）语义是服务端内部故障，不属于
 * 背压，重试不会改变结果。
 */
export const NAVIGATION_BACKPRESSURE_STATUSES: readonly number[] = [
  408, 425, 429, 502, 503, 504,
];

export function isNavigationBackpressureStatus(status: number): boolean {
  return NAVIGATION_BACKPRESSURE_STATUSES.includes(status);
}

export function isNavigationMutationTerminalState(
  state: NavigationMutationState,
): boolean {
  return NAVIGATION_MUTATION_TERMINAL_STATES.includes(state);
}

/** 批量入队信封中的一个 typed intent（字段名与后端 DTO 逐字一致）。 */
export interface CatalogPlacement {
  sources: readonly { node_id: string; parent_node_id: string | null; expected_revision: number }[];
  position: "inside" | "before" | "after" | "automatic" | "undo";
  anchor_node_id?: string;
  undo_operation_id?: string;
}

export interface SessionCatalogOperationIntent {
  placement?: CatalogPlacement;
  client_operation_id: string;
  client_sequence: number;
  kind: NavigationMutationKind;
  base_catalog_revision: number;
  expected_revision?: number | null;
  target_node_id?: string | null;
  created_by_operation_id?: string | null;
  name?: string | null;
  parent_node_id?: string | null;
  recursive?: boolean;
  depends_on?: readonly string[];
}

export type NavigationDeleteSettlement = "pending" | "repair_required" | "settled";

export interface SessionCatalogOperationReceipt {
  operation_id: string;
  client_sequence: number;
  queue_seq: number;
  kind: NavigationMutationKind;
  state: NavigationMutationState;
  created_node_id: string | null;
  committed_catalog_revision: number | null;
  error_code: string | null;
  error_detail: string | null;
  settlement: NavigationDeleteSettlement | null;
  receipt_revision: number;
  updated_at: string;
}

export interface SessionCatalogEnqueueResult {
  workspace_id: string;
  accepted_count: number;
  receipts: SessionCatalogOperationReceipt[];
  created_node_ids: Record<string, string>;
}

export interface SessionCatalogOperationStatusPage {
  workspace_id: string;
  catalog_revision: number;
  items: SessionCatalogOperationReceipt[];
  /** 缺失的 operation_id：客户端据此保留 pending 并按同一 ID 重试，不直接回退。 */
  unknown_operation_ids: string[];
}

export interface SessionCatalogNavigationEvent {
  event_seq: number;
  workspace_id: string;
  operation_id: string;
  queue_seq: number;
  kind: NavigationMutationKind;
  result_state: NavigationMutationState;
  committed_catalog_revision: number | null;
  affected_node_ids: string[];
  error_code: string | null;
  error_detail: string | null;
  created_at: string;
}

export interface SessionCatalogNavigationEventsPage {
  workspace_id: string;
  event_seq_watermark: number;
  items: SessionCatalogNavigationEvent[];
  next_cursor: string | null;
  has_more: boolean;
  cursor_gone: boolean;
}

export type SessionCatalogSnapshot = Omit<NavigationSnapshotDTO, "projection_revision" | "session_insertion" | "node_update"> & {
  projection_revision?: string | null;
  session_insertion?: (Omit<NavigationSessionInsertionDTO, "node"> & { node: SessionCatalogNode }) | null;
  node_update?: (Omit<NavigationNodeUpdateDTO, "node" | "parents"> & { node: SessionCatalogNode; parents: SessionCatalogNode[] }) | null;
};

const ENQUEUE_PATH = "/api/v1/session-catalog/operations:enqueue";
const OPERATION_STATUS_PATH = "/api/v1/session-catalog/operations";
const SNAPSHOT_PATH = "/api/v1/session-catalog/snapshot";
// navigation 事件 channel 必须与既有的 session_activity 频道
//（`/session-catalog/events`，见 api/session/sessionActivity.ts）区分开，因此不复用该前缀。
const NAVIGATION_EVENTS_PATH = "/api/v1/session-catalog/navigation-events";

/**
 * 目录写协议的唯一 HTTP 出口：一次批量入队。
 *
 * 202 只表示 durable acceptance，绝不表示目录已改变；调用方必须按返回的 receipt
 * 继续对账，不得把它当作成功。
 */
export async function enqueueSessionCatalogOperations(
  port: number,
  workspaceTarget: GatewayWorkspaceRequestTarget,
  intents: readonly SessionCatalogOperationIntent[],
  options: { signal?: AbortSignal } = {},
): Promise<SessionCatalogEnqueueResult> {
  if (intents.length === 0) {
    throw new Error("会话目录批量入队至少需要一个 intent");
  }
  return unwrapApiData(await requestJson<APIResponse<SessionCatalogEnqueueResult>>(
    port,
    ENQUEUE_PATH,
    {
      method: "POST",
      headers: gatewayWorkspaceRequestHeaders(workspaceTarget),
      body: JSON.stringify({ intents }),
      signal: options.signal,
    },
  ));
}

/** 按精确 operation ID 查询 durable 状态；未知 ID 由调用方显式保留为 unknown。 */
export async function querySessionCatalogOperationStatus(
  port: number,
  workspaceTarget: GatewayWorkspaceRequestTarget,
  operationIds: readonly string[],
  options: { signal?: AbortSignal } = {},
): Promise<SessionCatalogOperationStatusPage> {
  if (operationIds.length === 0) {
    throw new Error("会话目录状态查询至少需要一个 operation_id");
  }
  const query = new URLSearchParams();
  for (const operationId of operationIds) {
    query.append("operation_id", operationId);
  }
  return unwrapApiData(await requestJson<APIResponse<SessionCatalogOperationStatusPage>>(
    port,
    `${OPERATION_STATUS_PATH}?${query.toString()}`,
    { headers: gatewayWorkspaceRequestHeaders(workspaceTarget), signal: options.signal },
  ));
}

/** revision-pinned catalog snapshot：取同一已提交 revision 与事件水位。 */
export async function fetchSessionCatalogSnapshot(
  port: number,
  workspaceTarget: GatewayWorkspaceRequestTarget,
  options: { signal?: AbortSignal; minimumCatalogRevision?: number } = {},
): Promise<SessionCatalogSnapshot> {
  const query = new URLSearchParams();
  if (options.minimumCatalogRevision !== undefined) query.set("minimum_catalog_revision", String(options.minimumCatalogRevision));
  const snapshot = unwrapApiData(await requestJson<APIResponse<SessionCatalogSnapshot>>(
    port,
    `${SNAPSHOT_PATH}${query.size ? `?${query}` : ""}`,
    { headers: gatewayWorkspaceRequestHeaders(workspaceTarget), signal: options.signal },
  ));
  if (snapshot.workspace_id !== workspaceTarget.workspace_id
    || !Number.isSafeInteger(snapshot.catalog_revision)
    || snapshot.catalog_revision < (options.minimumCatalogRevision ?? 0)) {
    throw new Error("会话目录权威 snapshot 归属或最低版本不一致");
  }
  return snapshot;
}

/** 拉取 `event_seq > after` 的 navigation 终态事件页。 */
export async function listSessionCatalogNavigationEvents(
  port: number,
  workspaceTarget: GatewayWorkspaceRequestTarget,
  options: { after: number; cursor?: string | null; signal?: AbortSignal },
): Promise<SessionCatalogNavigationEventsPage> {
  if (!Number.isInteger(options.after) || options.after < 0) {
    throw new Error(`navigation 事件 cursor 必须是非负整数: ${options.after}`);
  }
  const query = new URLSearchParams({ after: String(options.after) });
  if (options.cursor) query.set("cursor", options.cursor);
  return unwrapApiData(await requestJson<APIResponse<SessionCatalogNavigationEventsPage>>(
    port,
    `${NAVIGATION_EVENTS_PATH}?${query.toString()}`,
    { headers: gatewayWorkspaceRequestHeaders(workspaceTarget), signal: options.signal },
  ));
}

interface CatalogSnapshotListener {
  onSnapshot: (snapshot: SessionCatalogSnapshot) => void;
  onConnected?: () => void;
  finish: (error?: unknown) => void;
}
interface CatalogSnapshotObservation {
  controller: AbortController;
  listeners: Set<CatalogSnapshotListener>;
  connected?: boolean;
  latest?: SessionCatalogSnapshot;
}
const catalogObservations = new Map<string, CatalogSnapshotObservation>();

/** 目录、归档和后台标签按请求目标共用原快照订阅，各自释放。 */
export function streamSessionCatalogSnapshots(
  port: number,
  workspaceTarget: GatewayWorkspaceRequestTarget,
  options: { signal: AbortSignal; onSnapshot: (snapshot: SessionCatalogSnapshot) => void; onConnected?: () => void },
): Promise<void> {
  if (options.signal.aborted) return Promise.resolve();
  const key = JSON.stringify([port, workspaceRequestKey(workspaceTarget)]);
  const existing = catalogObservations.get(key);
  const observation: CatalogSnapshotObservation = existing ?? { controller: new AbortController(), listeners: new Set() };
  if (!existing) catalogObservations.set(key, observation);
  return new Promise((resolve, reject) => {
    const listener: CatalogSnapshotListener = { ...options, finish(error) {
      if (!observation.listeners.delete(listener)) return;
      options.signal.removeEventListener("abort", abort);
      if (observation.listeners.size === 0) {
        catalogObservations.delete(key);
        observation.controller.abort();
      }
      if (error === undefined) resolve();
      else reject(error);
    } };
    const abort = () => listener.finish();
    observation.listeners.add(listener);
    options.signal.addEventListener("abort", abort, { once: true });
    if (existing) {
      try {
        if (observation.connected) listener.onConnected?.();
        if (observation.latest && !options.signal.aborted) listener.onSnapshot(observation.latest);
      } catch (error) { listener.finish(error); }
      return;
    }
    const publish = (notify: (listener: CatalogSnapshotListener) => void) => {
      for (const consumer of [...observation.listeners]) {
        if (!observation.listeners.has(consumer)) continue;
        try { notify(consumer); }
        catch (error) { consumer.finish(error); }
      }
    };
    void consumeRealtimeSubscription(port, () => ({ path: SNAPSHOT_PATH + '/events', headers: gatewayWorkspaceRequestHeaders(workspaceTarget) }), {
      signal: observation.controller.signal,
      onConnected: () => {
        observation.connected = true;
        publish(consumer => consumer.onConnected?.());
      },
      onDisconnected: () => {
        observation.connected = false;
        observation.latest = undefined;
      },
      events: {
        session_navigation: defineRealtimeEvent(data => {
          if (!validateNavigationSnapshotDTO(data)) throw new RealtimeProtocolError("会话目录推送格式无效");
          const snapshot = data as SessionCatalogSnapshot;
          if (snapshot.workspace_id !== workspaceTarget.workspace_id) throw new RealtimeProtocolError("会话目录推送工作区归属无效");
          return snapshot;
        }, snapshot => {
          observation.latest = snapshot;
          publish(consumer => consumer.onSnapshot(snapshot));
        }),
      },
    }).then(() => publish(consumer => consumer.finish()), error => publish(consumer => consumer.finish(error)));
  });
}

export async function listArchivedSessions(
  port: number, workspace: GatewayWorkspaceRequestTarget,
  { query: filter, cursor, signal }: { query: string; cursor?: string; signal?: AbortSignal },
): Promise<SessionCatalogPageDTO> {
  const query = new URLSearchParams({ limit: "24" });
  if (filter) query.set("query", filter);
  if (cursor) query.set("cursor", cursor);
  return unwrapApiData(await requestJson<APIResponse<SessionCatalogPageDTO>>(port,
    `/api/v1/session-catalog/archived?${query}`,
    { headers: gatewayWorkspaceRequestHeaders(workspace), signal }));
}
