import type { GatewayManagementDirectoryDTO, GatewayManagementTargetDTO } from "@backyard/protocol/json/gateway/v2/public";
import { t } from "../../../../shared/core/i18n/index.js";

export type ConnectionTarget = { gateway_id: string; gateway_connection_id?: string | null };
type Directory = GatewayManagementDirectoryDTO;
interface Mirror {
  snapshot?: Directory;
  interrupted?: boolean;
  refreshing?: boolean;
  port: number;
  notify: (value: Directory) => void;
  waiting: Set<() => void>;
}

const mirrors = new Map<number, Mirror>();

/** 生命周期随原管理目录观察；不在业务请求中自行探测或选择连接。 */
export function observeConnectionDirectory(port: number, notify: Mirror["notify"], signal: AbortSignal) {
  const mirror: Mirror = { port, notify, waiting: new Set() };
  mirrors.set(port, mirror);
  const invalidate = (detachedLocalGatewayId?: string) => {
    mirror.snapshot = undefined;
    for (const check of [...(routeObservers.get(port) ?? [])]) check(undefined, detachedLocalGatewayId);
    for (const wake of [...mirror.waiting]) wake();
  };
  signal.addEventListener("abort", () => {
    if (mirrors.get(port) === mirror) mirrors.delete(port);
    // 管理目录观察结束不代表同一入口的本机只读订阅失去授权。
    invalidate(mirror.snapshot?.local_gateway_id);
  }, { once: true });
  return { invalidate: () => invalidate(), refresh: () => { mirror.refreshing = true; }, interrupt: () => { mirror.interrupted = true; }, publish: (next: Directory) => {
    if (signal.aborted) return;
    const resumed = mirror.interrupted;
    const refreshing = mirror.refreshing;
    mirror.interrupted = false;
    mirror.refreshing = false;
    const accepted = publishDirectory(mirror, next);
    if (accepted !== next) {
      if (resumed) notify(accepted);
      if (refreshing) for (const wake of [...mirror.waiting]) wake();
    }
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

type RouteObserver = (next?: Directory, detachedLocalGatewayId?: string) => void;
const routeObservers = new Map<number, Set<RouteObserver>>();

/** 正常刷新凭据与短暂断线不撤销已有内容。只在确切目标退役、撤权或换代时结束观察。 */
export function onConnectionInvalidated(port: number, target: ConnectionTarget, invalidate: () => void,
  options?: { read: true; onRecovering?: () => void }): () => void {
  const observers = routeObservers.get(port) ?? new Set<RouteObserver>();
  routeObservers.set(port, observers);
  let generation: number | undefined;
  let registration: string | undefined;
  let instance: string | undefined;
  const release = () => {
    observers.delete(check);
    if (!observers.size && routeObservers.get(port) === observers) routeObservers.delete(port);
  };
  const check: RouteObserver = (next, detachedLocalGatewayId) => {
    if (!observers.has(check)) return;
    if (detachedLocalGatewayId && options?.read && !target.gateway_connection_id && detachedLocalGatewayId === target.gateway_id) return;
    const matches = next?.items.filter(item => item.gateway_id === target.gateway_id &&
      (!target.gateway_connection_id || item.gateway_connection_id === target.gateway_connection_id));
    const item = matches?.length === 1 ? matches[0] : undefined;
    // 本机只读观察由原实时连接重新鉴权和订阅。进程重启不改变本机 Gateway 身份。
    const localRead = options?.read && !target.gateway_connection_id
      && item?.connection_kind === "local" && next?.local_gateway_id === target.gateway_id;
    // 同一登记的隧道重拨会换运行时代次。只有登记连续的读取能等待新隧道。
    const replaced = registration !== item?.registration_id
      || (generation !== item?.generation && !(options?.read && registration));
    if (!next || (!item && next.local_gateway_id !== target.gateway_id) ||
        item?.status === "blocked" || item?.status === "disabled" ||
        (instance !== undefined && (replaced || (instance !== next.instance_id && !localRead)))) {
      release();
      invalidate();
      return;
    }
    instance = next.instance_id;
    generation = item?.generation;
    registration = item?.registration_id;
    if (item && recovering(item)) options?.onRecovering?.();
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

function recovering(item: GatewayManagementTargetDTO): boolean {
  return item.failure_scope !== "rpc" && (item.status === "connecting" || item.status === "reconnecting");
}

export function requestConnection(headers: Headers, target?: ConnectionTarget): ConnectionTarget | undefined {
  const gatewayId = headers.get("X-Backyard-Target-Gateway-Id");
  const connectionId = headers.get("X-Backyard-Gateway-Connection-Id");
  if (target && ((gatewayId && gatewayId !== target.gateway_id) ||
      (connectionId && connectionId !== target.gateway_connection_id))) throw new Error("请求目标和连接路由不一致");
  return target ? { gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id }
    : gatewayId ? { gateway_id: gatewayId, gateway_connection_id: connectionId } : undefined;
}

/** 只对明确指定的选路等待。未选路的歧义由 Gateway 裁决。 */
export function admitConnection(port: number, target: ConnectionTarget | undefined, read: boolean,
  signal?: AbortSignal, headers?: Headers): Promise<void> | undefined {
  const gateway = target?.gateway_id;
  const connection = target?.gateway_connection_id;
  const mirror = mirrors.get(port);
  if (!gateway || !connection || !mirror) return;
  const check = () => {
    const snapshot = mirror.snapshot;
    // 本机凭据刷新会重建目录连接。保留原登记用于换代核验，读取等重新认证后的基线。
    if (read && (!snapshot || mirror.refreshing) && mirrors.get(port) === mirror) return false;
    const item = snapshot?.items.find(item => item.gateway_id === gateway && item.gateway_connection_id === connection);
    if (!snapshot || !item) throw new Error(t("gateway.connections.accessChanged"));
    if (item.status === "connected" || item.failure_scope === "rpc") {
      if (headers && item.registration_id) {
        headers.set("X-Backyard-Entry-Gateway-Id", snapshot.local_gateway_id);
        headers.set("X-Backyard-Gateway-Registration-Id", item.registration_id);
      }
      return true;
    }
    if (read && recovering(item)) return false;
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
