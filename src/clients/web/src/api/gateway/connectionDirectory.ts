import type { GatewayManagementDirectoryDTO, GatewayManagementTargetDTO } from "@backyard/protocol/json/gateway/v2/public";
import { t } from "../../../../shared/core/i18n/index.js";

export type ConnectionTarget = { gateway_id: string; gateway_connection_id?: string | null };
type Directory = GatewayManagementDirectoryDTO;
interface Mirror {
  snapshot?: Directory;
  interrupted?: boolean;
  port: number;
  notify: (value: Directory) => void;
  waiting: Set<() => void>;
}

const mirrors = new Map<number, Mirror>();

/** 生命周期随原管理目录观察；不在业务请求中自行探测或选择连接。 */
export function observeConnectionDirectory(port: number, notify: Mirror["notify"], signal: AbortSignal) {
  const mirror: Mirror = { port, notify, waiting: new Set() };
  mirrors.set(port, mirror);
  const invalidate = () => {
    mirror.snapshot = undefined;
    for (const check of [...(routeObservers.get(port) ?? [])]) check(undefined);
    for (const wake of [...mirror.waiting]) wake();
  };
  signal.addEventListener("abort", () => {
    if (mirrors.get(port) === mirror) mirrors.delete(port);
    invalidate();
  }, { once: true });
  return { invalidate, interrupt: () => { mirror.interrupted = true; }, publish: (next: Directory) => {
    if (signal.aborted) return;
    const resumed = mirror.interrupted;
    mirror.interrupted = false;
    const accepted = publishDirectory(mirror, next);
    if (resumed && accepted !== next) notify(accepted);
  } };
}

function publishDirectory(mirror: Mirror, next: Directory): Directory {
  const previous = mirror.snapshot;
  if (previous?.instance_id === next.instance_id && previous && previous.sequence >= next.sequence) return previous;
  mirror.snapshot = next;
  for (const check of [...(routeObservers.get(mirror.port) ?? [])]) check(next);
  if (!mirror.interrupted) mirror.notify(next);
  for (const wake of [...mirror.waiting]) wake();
  return next;
}

/** HTTP 发出后若事件已切到新实例，迟到回执无权切回旧实例。 */
export async function readConnectionDirectory(port: number, load: () => Promise<Directory>): Promise<Directory> {
  const mirror = mirrors.get(port);
  const start = mirror?.snapshot;
  const result = await load();
  if (!mirror) return result;
  const current = mirror.snapshot;
  if (mirrors.get(port) !== mirror || (start && !current)) throw new Error(t("gateway.connections.accessChanged"));
  if (current && current !== start && current.instance_id !== result.instance_id) return current;
  return publishDirectory(mirror, result);
}

const routeObservers = new Map<number, Set<(next?: Directory) => void>>();

/** 正常刷新凭据与短暂断线不撤销已有内容。只在确切目标退役、撤权或换代时结束观察。 */
export function onConnectionInvalidated(port: number, target: ConnectionTarget, invalidate: () => void): () => void {
  const observers = routeObservers.get(port) ?? new Set<(next?: Directory) => void>();
  routeObservers.set(port, observers);
  let generation: number | undefined;
  let instance: string | undefined;
  const release = () => {
    observers.delete(check);
    if (!observers.size && routeObservers.get(port) === observers) routeObservers.delete(port);
  };
  const check = (next?: Directory) => {
    if (!observers.has(check)) return;
    const matches = next?.items.filter(item => item.gateway_id === target.gateway_id &&
      (!target.gateway_connection_id || item.gateway_connection_id === target.gateway_connection_id));
    const item = matches?.length === 1 ? matches[0] : undefined;
    if (!next || (!item && next.local_gateway_id !== target.gateway_id) ||
        item?.status === "blocked" || item?.status === "disabled" ||
        (instance !== undefined && (instance !== next.instance_id || generation !== item?.generation))) {
      release();
      invalidate();
      return;
    }
    instance = next.instance_id;
    generation = item?.generation;
  };
  observers.add(check);
  const snapshot = mirrors.get(port)?.snapshot;
  if (snapshot) check(snapshot);
  return release;
}

/** 无法证实授权连续时，新的预览必须经请求重新核实。 */
export function canReusePreview(port: number, target: ConnectionTarget): boolean {
  const mirror = mirrors.get(port);
  if (!mirror || mirror.interrupted || !mirror.snapshot) return false;
  if (mirror.snapshot.local_gateway_id === target.gateway_id) return true;
  const candidates = mirror.snapshot.items.filter(item => item.gateway_id === target.gateway_id &&
    (!target.gateway_connection_id || item.gateway_connection_id === target.gateway_connection_id));
  return candidates.length === 1 && candidates[0].status === "connected";
}

function route(mirror: Mirror, gateway: string, connection: string): GatewayManagementTargetDTO | undefined {
  return mirror.snapshot?.items.find(item => item.gateway_id === gateway && item.gateway_connection_id === connection);
}

export function requestConnection(headers: Headers, target?: ConnectionTarget): ConnectionTarget | undefined {
  const gatewayId = headers.get("X-Backyard-Target-Gateway-Id");
  const connectionId = headers.get("X-Backyard-Gateway-Connection-Id");
  if (target && ((gatewayId && gatewayId !== target.gateway_id) ||
      (connectionId && connectionId !== target.gateway_connection_id))) throw new Error("请求目标和连接路由不一致");
  return target ?? (gatewayId ? { gateway_id: gatewayId, gateway_connection_id: connectionId } : undefined);
}

/** 只对明确指定的选路等待。未选路的歧义由 Gateway 裁决。 */
export function admitConnection(port: number, target: ConnectionTarget | undefined, read: boolean, signal?: AbortSignal): Promise<void> | undefined {
  const gateway = target?.gateway_id;
  const connection = target?.gateway_connection_id;
  const mirror = mirrors.get(port);
  if (!gateway || !connection || !mirror?.snapshot) return;
  const check = () => {
    const item = route(mirror, gateway, connection);
    if (!item) throw new Error(t("gateway.connections.accessChanged"));
    if (item.status === "connected" || item.failure_scope === "rpc") return true;
    if (read && (item.status === "connecting" || item.status === "reconnecting")) return false;
    throw new Error(item.connection_error || t(`gateway.connections.status.${item.status}`));
  };
  if (check()) return;
  return new Promise<void>((resolve, reject) => {
    const cleanup = () => {
      mirror.waiting.delete(wake);
      signal?.removeEventListener("abort", wake);
    };
    const wake = () => {
      try {
        signal?.throwIfAborted();
        if (!check()) return;
        cleanup();
        resolve();
      } catch (error) { cleanup(); reject(error); }
    };
    mirror.waiting.add(wake);
    signal?.addEventListener("abort", wake, { once: true });
    if (signal?.aborted) wake();
  });
}
