import { createSnapshotReadCoordinator, assertMinimumVersion } from "../../../../shared/core/syncState";
import { observeSessionCatalogChanges } from "../sessionEventStream/sessionCatalogObservation";
import { readWorkspaceObservationState, subscribeWorkspaceObservation } from "../workspace/workspaceObservationLifecycle";
import { gatewayWorkspaceKey, gatewayWorkspaceOwner } from "../../api/workspaceIdentity";
import { ObservationInvalidatedError } from "../../api/stream/sharedObservation";
import { HttpRequestError } from "../../api/http";
import {
  fetchSessionCatalogSnapshot,
  listSessionCatalogNavigationEvents,
  type SessionCatalogSnapshot,
} from "../../api/session/sessionCatalogOperations";
import type { GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";
import { errorMessage, ReportedError } from "../../utils/errorMessage";
import { CatalogReadSupersededError } from "../sessionResourceExplorer/resourceTreeSync";
import {
  catalogOutboxPartitionKey,
  catalogOutboxOperationIsTerminal,
  orderedCatalogOutboxOperations,
  type CatalogOutbox,
  type CatalogOutboxIntent,
  type CatalogOutboxOperation,
  type CatalogOutboxOptions,
  type CatalogOutboxPartition,
} from "../../state/session/sessionCatalogOutbox";
import {
  createIndexedDbCatalogOutboxPort,
  openCatalogOutboxDatabase,
  type CatalogOutboxPersistencePort,
} from "../../state/session/sessionCatalogOutboxStore";
import {
  createCatalogOutboxBroadcaster,
  createSessionCatalogOutboxDriver,
  type CatalogOutboxDriver,
  type SessionCatalogOperationsAdapter,
} from "./sessionCatalogOutboxDriver";
import { createSessionCatalogOperationId } from "./sessionCatalogOperationId";

export interface SessionCatalogOutboxEntry {
  gatewayWorkspaceId: string;
  principal: string;
  partitionKey: string;
  outbox: CatalogOutbox;
}

export type SessionCatalogOutboxSnapshot = ReadonlyMap<string, SessionCatalogOutboxEntry>;

export interface SessionCatalogOutboxHandle {
  gatewayWorkspaceId: string;
  workspaceTarget: GatewayWorkspaceRequestTarget;
  partition: CatalogOutboxPartition;
  partitionKey: string;
  driver: CatalogOutboxDriver;
}

/** navigation confirmed 刷新与失败回退共用此目录 owner。事件水位、catalog_revision 和逐操作 receipt_revision 各表示不同事实，不可互相推断。 */
export interface SessionCatalogFailureOwner {
  applySessionInsertion?: (
    workspaceTarget: GatewayWorkspaceRequestTarget,
    snapshot: SessionCatalogSnapshot,
    signal: AbortSignal,
  ) => Promise<boolean>;
  refresh: (
    workspaceTarget: GatewayWorkspaceRequestTarget,
    outbox: CatalogOutbox,
    minimumCatalogRevision: number,
    signal: AbortSignal,
  ) => Promise<void>;
  /** 等待 useSessionResourceExplorer 已提交的 branches 引用与 outbox snapshot 均等于当前值。 */
  waitForProjection: (signal: AbortSignal) => Promise<void>;
}

export interface SessionCatalogOutboxRuntime {
  /** 接入 confirmed 目录刷新，供失败回退和 navigation 事件失效共同使用。 */
  registerFailureOwner: (owner: SessionCatalogFailureOwner) => () => void;
  getSnapshot: () => SessionCatalogOutboxSnapshot;
  confirmedRevision?: (target: GatewayWorkspaceRequestTarget) => number | null;
  confirmedNodeUpdate?: (target: GatewayWorkspaceRequestTarget, operationId: string) => SessionCatalogSnapshot['node_update'];
  subscribe: (listener: () => void) => () => void;
  openWorkspace: (
    workspaceTarget: GatewayWorkspaceRequestTarget,
  ) => Promise<SessionCatalogOutboxHandle>;
  waitForTerminal: (
    handle: SessionCatalogOutboxHandle,
    operationId: string,
  ) => Promise<CatalogOutboxOperation>;
  submit: (
    workspaceTarget: GatewayWorkspaceRequestTarget,
    intent: CatalogOutboxIntent,
    intentOptions: CatalogOutboxOptions,
  ) => Promise<{
    handle: SessionCatalogOutboxHandle;
    operationId: string;
  }>;
  applyAndWait: (
    workspaceTarget: GatewayWorkspaceRequestTarget,
    intent: CatalogOutboxIntent,
    intentOptions: CatalogOutboxOptions,
  ) => Promise<{
    handle: SessionCatalogOutboxHandle;
    operationId: string;
    operation: CatalogOutboxOperation;
  }>;
  reportError: (message: string) => void;
  dispose: () => void;
}

interface SessionCatalogOutboxRuntimeOptions {
  apiPort: number;
  onError?: (message: string) => void;
  /** 独立刷新当前聊天的 session owner mirror，不代替目录 owner 的刷新与投影等待。 */
  refreshSessionOwner?: (workspaceTarget: GatewayWorkspaceRequestTarget, signal: AbortSignal,
    update?: NonNullable<SessionCatalogSnapshot['node_update']>) => Promise<void>;
  openPersistence?: () => Promise<CatalogOutboxPersistencePort>;
  adapter?: SessionCatalogOperationsAdapter;
  observeChanges?: typeof observeSessionCatalogChanges;
}

const DISPATCH_RETRY_INTERVAL_MS = 750;

interface RuntimeDriver extends SessionCatalogOutboxHandle {
  principal: string;
  opening: Promise<void>;
  lifetime: AbortController;
  observation: AbortController | null;
  unsubscribeObservation: (() => void) | null;
  navigationEventSequence: number | null;
  reads: ReturnType<typeof createSnapshotReadCoordinator>;
  confirmedCatalogRevision: number | null;
  confirmedProjectionRevision: string | null;
  confirmedNodeUpdate?: SessionCatalogSnapshot['node_update'];
  dispatchRetryTimer: ReturnType<typeof setTimeout> | null;
}

export function catalogOutboxWorkspaceScopeKey(
  gatewayWorkspaceId: string,
  principal: string,
): string {
  return `${gatewayWorkspaceId}\u0000${principal}`;
}

export function sessionCatalogOutboxScopeKey(gatewayWorkspaceId: string): string {
  return catalogOutboxWorkspaceScopeKey(gatewayWorkspaceId, "local");
}

export function createSessionCatalogOutboxRuntime(
  options: SessionCatalogOutboxRuntimeOptions,
): SessionCatalogOutboxRuntime & {
  /** 宿主镜像中的可用目标；只约束目录观察，不改变操作队列或其归属。 */
  setObservableWorkspaces: (workspaceIds: ReadonlySet<string>) => void;
} {
  const driversByScope = new Map<string, RuntimeDriver>();
  const openingsByScope = new Map<string, Promise<RuntimeDriver>>();
  const driversByPartition = new Map<string, RuntimeDriver>();
  const listeners = new Set<() => void>();
  const failureOwners = new Set<SessionCatalogFailureOwner>();
  const terminalOperations = new Map<string, CatalogOutboxOperation>();
  const reportedFailures = new Set<string>();
  let snapshot: SessionCatalogOutboxSnapshot = new Map();
  let persistencePromise: Promise<CatalogOutboxPersistencePort> | null = null;
  let broadcast: ReturnType<typeof createCatalogOutboxBroadcaster> | null = null;
  let unsubscribeBroadcast: (() => void) | null = null;
  let disposed = false;
  let observableWorkspaces: ReadonlySet<string> | null = null;

  const reportError = (message: string): void => {
    if (disposed) return;
    options.onError?.(message);
  };

  const isCurrentDriver = (runtimeDriver: RuntimeDriver): boolean =>
    !disposed
    && driversByScope.get(catalogOutboxWorkspaceScopeKey(
      runtimeDriver.gatewayWorkspaceId,
      runtimeDriver.principal,
    )) === runtimeDriver;

  const assertCurrentDriver = (runtimeDriver: RuntimeDriver): void => {
    if (!isCurrentDriver(runtimeDriver)) {
      throw new Error(
        `会话目录 outbox driver 已停止或替换: ${runtimeDriver.gatewayWorkspaceId}`,
      );
    }
  };

  const deactivateDriver = (runtimeDriver: RuntimeDriver): void => {
    if (runtimeDriver.dispatchRetryTimer !== null) clearTimeout(runtimeDriver.dispatchRetryTimer);
    runtimeDriver.unsubscribeObservation?.();
    runtimeDriver.observation?.abort();
    runtimeDriver.lifetime.abort();
    runtimeDriver.driver.deactivate();
    runtimeDriver.reads.dispose();
  };

  const publish = (entry: SessionCatalogOutboxEntry): void => {
    const next = new Map(snapshot);
    next.set(
      catalogOutboxWorkspaceScopeKey(entry.gatewayWorkspaceId, entry.principal),
      entry,
    );
    snapshot = next;
    for (const listener of listeners) listener();
  };

  const startBroadcast = (): void => {
    if (broadcast) return;
    broadcast = createCatalogOutboxBroadcaster();
    unsubscribeBroadcast = broadcast.subscribe((partitionKey) => {
      const runtimeDriver = driversByPartition.get(partitionKey);
      if (!runtimeDriver || !isCurrentDriver(runtimeDriver)) return;
      // 跨窗口广播可能早于首次 IndexedDB 恢复；恢复完成后再消费最新磁盘事实。
      void runtimeDriver.opening.then(() => {
        assertCurrentDriver(runtimeDriver);
        return runtimeDriver.driver.reload();
      }).catch((error: unknown) => {
        if (isCurrentDriver(runtimeDriver)) {
          reportError(
            `重新读取会话目录本地 outbox 失败 (${runtimeDriver.gatewayWorkspaceId}): ${errorMessage(error)}`,
          );
        }
      });
    });
  };

  const reconcileWorkspace = async (
    runtimeDriver: RuntimeDriver, notified: SessionCatalogSnapshot, signal: AbortSignal,
  ): Promise<void> => {
    await runtimeDriver.opening;
    signal.throwIfAborted();
    assertCurrentDriver(runtimeDriver);
    const owners = [...failureOwners];
    if (owners.length === 0 && !options.refreshSessionOwner) {
      await runtimeDriver.driver.reconcile({ afterInFlight: true });
      return;
    }
    const initial = runtimeDriver.navigationEventSequence === null;
    if (notified.workspace_id !== runtimeDriver.partition.workspaceId) {
      throw new Error("navigation snapshot workspace 与当前 outbox 分区不一致");
    }
    if (!initial && notified.event_seq_watermark === runtimeDriver.navigationEventSequence
      && runtimeDriver.driver.current().operations.length === 0) {
      if (notified.catalog_revision === runtimeDriver.confirmedCatalogRevision
        && (notified.projection_revision ?? null) === runtimeDriver.confirmedProjectionRevision) return;
    }
    const previousSequence = runtimeDriver.navigationEventSequence;
    const pending = runtimeDriver.driver.current().operations;
    const update = notified.node_update;
    const continuousDelta = previousSequence !== null && (update
      ? notified.event_seq_watermark === previousSequence + 1
      : notified.session_insertion && notified.event_seq_watermark === previousSequence && pending.length === 0);
    if (continuousDelta && notified.projection_revision
      && runtimeDriver.confirmedCatalogRevision !== null
      && notified.catalog_revision === runtimeDriver.confirmedCatalogRevision + 1
      && owners.length > 0 && owners.every(owner => owner.applySessionInsertion)) {
      const applied = await Promise.all(
        owners.map(owner => owner.applySessionInsertion!(runtimeDriver.workspaceTarget, notified, signal)),
      );
      if (applied.every(Boolean)) {
        if (update) await options.refreshSessionOwner?.(runtimeDriver.workspaceTarget, signal, update);
        await Promise.all(owners.map(owner => owner.waitForProjection(signal)));
        signal.throwIfAborted();
        assertCurrentDriver(runtimeDriver);
        if (owners.every(owner => failureOwners.has(owner))) {
          runtimeDriver.confirmedCatalogRevision = notified.catalog_revision;
          runtimeDriver.confirmedProjectionRevision = notified.projection_revision;
          runtimeDriver.navigationEventSequence = notified.event_seq_watermark;
          runtimeDriver.confirmedNodeUpdate = update;
          if (update && runtimeDriver.driver.current().operations.some(op => op.client_operation_id === update.operation_id)) {
            await runtimeDriver.driver.reconcile({ afterInFlight: true });
            await runtimeDriver.driver.prune(notified.catalog_revision, [update.operation_id]);
          }
          for (const listener of listeners) listener();
          return;
        }
      }
    }
    let sequence = runtimeDriver.navigationEventSequence ?? 0;
    let changed = initial;
    let cursor: string | null = null;
    if (!initial) {
      for (;;) {
        const page = await listSessionCatalogNavigationEvents(
          options.apiPort, runtimeDriver.workspaceTarget, { after: sequence, cursor, signal },
        );
        signal.throwIfAborted();
        assertCurrentDriver(runtimeDriver);
        if (page.workspace_id !== runtimeDriver.partition.workspaceId) {
          throw new Error("navigation 事件 workspace 与当前 outbox 分区不一致");
        }
        if (page.cursor_gone) {
          changed = true;
          break;
        }
        const identities = new Map<number, string>();
        for (const event of page.items) {
          const previousId = identities.get(event.event_seq);
          if (previousId && previousId !== event.operation_id) {
            throw new Error("navigation 同 event_seq 的 operation identity 冲突");
          }
          identities.set(event.event_seq, event.operation_id);
        }
        const events = [...page.items].sort((left, right) => left.event_seq - right.event_seq);
        let gap = false;
        for (const event of events) {
          if (event.workspace_id !== page.workspace_id) throw new Error("navigation 事件页含其它工作区");
          if (event.event_seq <= sequence) continue;
          if (event.event_seq !== sequence + 1) {
            gap = true;
            break;
          }
          sequence = event.event_seq;
          changed = true;
        }
        if (gap || (!page.has_more && page.event_seq_watermark > sequence)) {
          changed = true;
          break;
        }
        if (!page.has_more) break;
        if (!page.next_cursor || page.next_cursor === cursor || events.length === 0) {
          throw new Error("navigation 事件分页没有推进 cursor");
        }
        cursor = page.next_cursor;
      }
    }
    await runtimeDriver.driver.reconcile({ afterInFlight: true });
    signal.throwIfAborted();
    assertCurrentDriver(runtimeDriver);
    // physical settlement 不新增 navigation 事件；原对账也核对标量 catalog 版本。
    // 仅当分页已读到通知之后的新事件时补读，在线空闲不再定时查询 snapshot。
    const catalog = notified.event_seq_watermark < sequence
      || notified.catalog_revision < (runtimeDriver.confirmedCatalogRevision ?? 0)
      ? await fetchSessionCatalogSnapshot(options.apiPort, runtimeDriver.workspaceTarget, { signal, minimumCatalogRevision: runtimeDriver.confirmedCatalogRevision ?? 0 }) : notified;
    signal.throwIfAborted();
    assertCurrentDriver(runtimeDriver);
    if (catalog.workspace_id !== runtimeDriver.partition.workspaceId
      || catalog.event_seq_watermark < sequence
      || catalog.catalog_revision < (runtimeDriver.confirmedCatalogRevision ?? 0)) {
      throw new Error("navigation 权威 snapshot 落后于已消费目录或事件");
    }
    changed ||= catalog.catalog_revision !== runtimeDriver.confirmedCatalogRevision
      || (catalog.projection_revision ?? null) !== runtimeDriver.confirmedProjectionRevision
      || runtimeDriver.driver.current().operations.some((operation) =>
        operation.state === "committed");
    if (changed) {
      // 事件只使既有镜像失效；状态与目录仍从同 ID 回执和最新 snapshot 取得。
      await Promise.all([
        ...owners.map((owner) => owner.refresh(
          runtimeDriver.workspaceTarget, runtimeDriver.driver.current(), catalog.catalog_revision, signal,
        )),
        options.refreshSessionOwner?.(runtimeDriver.workspaceTarget, signal),
      ]);
      await Promise.all(owners.map((owner) => owner.waitForProjection(signal)));
      signal.throwIfAborted();
      assertCurrentDriver(runtimeDriver);
      if (owners.some((owner) => !failureOwners.has(owner))) {
        throw new Error("navigation confirmed owner 已离开，保留原 cursor 等待恢复");
      }
      sequence = catalog.event_seq_watermark;
      runtimeDriver.confirmedCatalogRevision = catalog.catalog_revision;
      runtimeDriver.confirmedProjectionRevision = catalog.projection_revision ?? null;
      runtimeDriver.confirmedNodeUpdate = undefined;
    }
    runtimeDriver.navigationEventSequence = sequence;
    for (const listener of listeners) listener();
  };

  const reportReconciliationError = (runtimeDriver: RuntimeDriver, error: unknown): void => {
    if (!isCurrentDriver(runtimeDriver) || error instanceof CatalogReadSupersededError) return;
    const requestIdentity = error instanceof HttpRequestError && error.requestId
      ? ` [request_id=${error.requestId}]` : "";
    reportError(`对账会话目录操作失败 (${runtimeDriver.gatewayWorkspaceId}): ${errorMessage(error)}${requestIdentity}`);
  };

  const scheduleDispatchRetry = (runtimeDriver: RuntimeDriver, outbox: CatalogOutbox): void => {
    if (!isCurrentDriver(runtimeDriver)) return;
    // 尚未确认受理的请求可能尚未出站，需要用同一 ID 继续派发。
    const needsRetry = outbox.operations.some(operation => operation.state === "persisted" || operation.state === "unknown");
    if (!needsRetry) {
      if (runtimeDriver.dispatchRetryTimer !== null) clearTimeout(runtimeDriver.dispatchRetryTimer);
      runtimeDriver.dispatchRetryTimer = null;
      return;
    }
    if (runtimeDriver.dispatchRetryTimer !== null) return;
    const timer = setTimeout(() => {
      void runtimeDriver.driver.reconcile().catch(error => reportReconciliationError(runtimeDriver, error)).finally(() => {
        if (runtimeDriver.dispatchRetryTimer === timer) runtimeDriver.dispatchRetryTimer = null;
        scheduleDispatchRetry(runtimeDriver, runtimeDriver.driver.current());
      });
    }, DISPATCH_RETRY_INTERVAL_MS);
    runtimeDriver.dispatchRetryTimer = timer;
  };

  const syncObservation = (runtimeDriver: RuntimeDriver): void => {
    const { gatewayWorkspaceId } = runtimeDriver;
    if (readWorkspaceObservationState(gatewayWorkspaceId).paused
      || (observableWorkspaces !== null && !observableWorkspaces.has(gatewayWorkspaceId))) {
      const previous = runtimeDriver.observation;
      if (!previous) return;
      runtimeDriver.observation = null;
      previous.abort();
      for (const listener of listeners) listener();
      return;
    }
    if (runtimeDriver.observation) return;
    const controller = new AbortController();
    runtimeDriver.observation = controller;
    const { signal } = controller;
    const onError = (error: unknown) => {
      if (signal.aborted) return;
      controller.abort(error);
      // 连接撤下会结束目录观察，没有待结算操作时不产生另一条对账失败。
      if (!(error instanceof ObservationInvalidatedError)
        || runtimeDriver.driver.current().operations.some(operation => !catalogOutboxOperationIsTerminal(operation))) {
        reportReconciliationError(runtimeDriver, error);
      }
      for (const listener of listeners) listener();
    };
    void (options.observeChanges ?? observeSessionCatalogChanges)(options.apiPort, runtimeDriver.workspaceTarget, {
      signal,
      async onSnapshot(snapshot) {
        try {
          await reconcileWorkspace(runtimeDriver, snapshot, signal);
        } catch (error: unknown) {
          if (!signal.aborted && !(error instanceof CatalogReadSupersededError)) throw error;
        }
      },
      onError,
    }).catch(onError);
  };

  const setObservableWorkspaces = (workspaceIds: ReadonlySet<string>): void => {
    observableWorkspaces = workspaceIds;
    for (const runtimeDriver of driversByScope.values()) {
      if (runtimeDriver.unsubscribeObservation) syncObservation(runtimeDriver);
    }
  };

  const getPersistence = (): Promise<CatalogOutboxPersistencePort> => {
    if (!persistencePromise) {
      const opening = options.openPersistence ? options.openPersistence()
        : openCatalogOutboxDatabase().then(createIndexedDbCatalogOutboxPort);
      persistencePromise = opening;
      void opening.catch(() => { if (persistencePromise === opening) persistencePromise = null; });
    }
    return persistencePromise;
  };

  const openWorkspace: SessionCatalogOutboxRuntime["openWorkspace"] = async (
    workspaceTarget,
  ) => {
    if (disposed) throw new Error("会话目录 outbox runtime 已停止");
    const owner = gatewayWorkspaceOwner(workspaceTarget);
    const gatewayWorkspaceId = gatewayWorkspaceKey(owner);
    const principal = "local";
    const scopeKey = catalogOutboxWorkspaceScopeKey(gatewayWorkspaceId, principal);
    const useRequestedObservation = (driver: RuntimeDriver) => {
      assertCurrentDriver(driver);
      if (workspaceTarget.gateway_connection_id
        && workspaceTarget.gateway_connection_id !== driver.workspaceTarget.gateway_connection_id) {
        driver.workspaceTarget = workspaceTarget;
        driver.observation?.abort();
        driver.observation = null;
        syncObservation(driver);
      }
      return driver;
    };
    const existing = driversByScope.get(scopeKey);
    if (existing && isCurrentDriver(existing)) {
      await existing.opening;
      return useRequestedObservation(existing);
    }
    const opening = openingsByScope.get(scopeKey);
    if (opening) return useRequestedObservation(await opening);

    const pending = (async (): Promise<RuntimeDriver> => {
      const partition: CatalogOutboxPartition = { ...owner, principal };
      const partitionKey = catalogOutboxPartitionKey(partition);
      startBroadcast();
      const persistence = await getPersistence();
      if (disposed) throw new Error("会话目录 outbox runtime 已停止");
      let runtimeDriver!: RuntimeDriver;
      const driver = createSessionCatalogOutboxDriver({
        port: options.apiPort,
        workspaceTarget,
        partition,
        persistence,
        adapter: options.adapter,
        broadcast: broadcast?.broadcaster,
        async reconcileFailure(outbox, catalogRevision, finalize, signal) {
          assertCurrentDriver(runtimeDriver);
          // 拒绝已由后端确认。刷新失败时仍保留待对账记录，但不能延后告知用户。
          for (const operation of outbox.operations) {
            if (!catalogOutboxOperationIsTerminal(operation) || operation.state === "committed") continue;
            const key = `${partitionKey}\u0000${operation.client_operation_id}`;
            if (!options.onError || reportedFailures.has(key)) continue;
            reportedFailures.add(key);
            reportError(`会话目录操作 ${operation.client_operation_id}未提交 (${operation.state})`
              + `: ${operation.error_detail ?? operation.error_code ?? "后端未提供错误详情"}`);
          }
          const owners = [...failureOwners];
          if (owners.length === 0) {
            throw new Error("会话目录失败对账缺少 confirmed 分支刷新 owner，保留 pending 等待恢复");
          }
          await Promise.all(owners.map((owner) => owner.refresh(
            runtimeDriver.workspaceTarget, outbox, catalogRevision, signal,
          )));
          assertCurrentDriver(runtimeDriver);
          // 新 confirmed 必须先经过现有纯投影，才允许撤销失败闭包。
          await Promise.all(owners.map((owner) => owner.waitForProjection(signal)));
          assertCurrentDriver(runtimeDriver);
          if (owners.some((owner) => !failureOwners.has(owner))) {
            throw new Error("会话目录 confirmed owner 已离开，保留 pending 等待恢复");
          }
          await finalize();
          // 清理后仍独立的 pending 必须已经由最新 confirmed 进入现有纯投影。
          await Promise.all(owners.map((owner) => owner.waitForProjection(signal)));
          assertCurrentDriver(runtimeDriver);
        },
        onStatusReadError(error) { reportReconciliationError(runtimeDriver, error); },
        onChange(outbox) {
          for (const operation of outbox.operations) {
            if (catalogOutboxOperationIsTerminal(operation)) {
              const operationKey = `${partitionKey}\u0000${operation.client_operation_id}`;
              terminalOperations.set(
                operationKey,
                operation,
              );
            }
          }
          publish({ gatewayWorkspaceId, principal, partitionKey, outbox });
          scheduleDispatchRetry(runtimeDriver, outbox);
        },
      });
      runtimeDriver = {
        gatewayWorkspaceId,
        workspaceTarget,
        partition,
        partitionKey,
        driver,
        principal,
        opening: Promise.resolve(),
        lifetime: new AbortController(),
        observation: null,
        unsubscribeObservation: null,
        navigationEventSequence: null,
        reads: createSnapshotReadCoordinator(),
        confirmedCatalogRevision: null,
        confirmedProjectionRevision: null,
        dispatchRetryTimer: null,
      };
      driversByScope.set(scopeKey, runtimeDriver);
      driversByPartition.set(partitionKey, runtimeDriver);
      runtimeDriver.opening = driver.restore().then(() => undefined);
      try {
        await runtimeDriver.opening;
        assertCurrentDriver(runtimeDriver);
      } catch (error: unknown) {
        deactivateDriver(runtimeDriver);
        if (driversByScope.get(scopeKey) === runtimeDriver) driversByScope.delete(scopeKey);
        if (driversByPartition.get(partitionKey) === runtimeDriver) {
          driversByPartition.delete(partitionKey);
        }
        throw error;
      }
      runtimeDriver.unsubscribeObservation = subscribeWorkspaceObservation(gatewayWorkspaceId, () => syncObservation(runtimeDriver));
      syncObservation(runtimeDriver);
      // 恢复只取回本地 pending；对账错误保持可见，不丢命令，也不阻止目录显示。
      void driver.reconcile().catch((error: unknown) => {
        if (isCurrentDriver(runtimeDriver)) {
          reportError(
            `恢复会话目录 outbox 对账失败 (${gatewayWorkspaceId}): ${errorMessage(error)}`,
          );
        }
      });
      return runtimeDriver;
    })();
    openingsByScope.set(scopeKey, pending);
    try {
      return await pending;
    } finally {
      if (openingsByScope.get(scopeKey) === pending) {
        openingsByScope.delete(scopeKey);
      }
    }
  };

  const waitForTerminal: SessionCatalogOutboxRuntime["waitForTerminal"] = async (
    handle,
    operationId,
  ) => {
    const runtimeDriver = driversByScope.get(catalogOutboxWorkspaceScopeKey(
      handle.gatewayWorkspaceId,
      handle.partition.principal,
    ));
    if (!runtimeDriver || runtimeDriver.driver !== handle.driver) {
      throw new Error(
        `会话目录 outbox handle 已停止: ${handle.gatewayWorkspaceId}`,
      );
    }
    const terminalKey = `${handle.partitionKey}\u0000${operationId}`;
    const signal = runtimeDriver.lifetime.signal;
    for (;;) {
      assertCurrentDriver(runtimeDriver);
      const terminal = terminalOperations.get(terminalKey)
        ?? handle.driver.current().operations.find(
          (operation) => operation.client_operation_id === operationId
            && catalogOutboxOperationIsTerminal(operation),
        );
      if (terminal) {
        const TerminalError = reportedFailures.has(terminalKey) ? ReportedError : Error;
        if (terminal.state !== "committed") {
          throw new TerminalError(
            `会话目录操作 ${operationId} 被 ${terminal.state}：`
            + `${terminal.error_code ?? "unknown"} ${terminal.error_detail ?? ""}`.trim(),
          );
        }
        if (terminal.committed_catalog_revision === null) {
          throw new Error(`已提交的会话目录操作缺少 committed_catalog_revision: ${operationId}`);
        }
        const minimum = terminal.committed_catalog_revision;
        const connection = terminal.gateway_connection_id;
        const sameRoute = runtimeDriver.workspaceTarget.gateway_connection_id === connection;
        if (sameRoute && (runtimeDriver.confirmedCatalogRevision ?? -1) >= minimum) return terminal;
        if (!sameRoute || runtimeDriver.confirmedCatalogRevision === null || !runtimeDriver.observation
          || runtimeDriver.observation.signal.aborted || !failureOwners.size
          || !['create_folder', 'rename_node', 'move_node'].includes(terminal.kind)) {
          const catalog = await runtimeDriver.reads.read(`snapshot:${minimum}:${connection ?? ""}`, (signal) =>
            fetchSessionCatalogSnapshot(options.apiPort, { ...handle.workspaceTarget, gateway_connection_id: connection },
              { signal, minimumCatalogRevision: minimum }));
          assertCurrentDriver(runtimeDriver);
          assertMinimumVersion(catalog.catalog_revision, minimum);
          return terminal;
        }
      }

      const current = handle.driver.current().operations.find(
        (operation) => operation.client_operation_id === operationId,
      );
      if (!current && !terminalOperations.has(terminalKey)) {
        throw new Error(`会话目录操作已从 outbox 消失，缺少 terminal receipt: ${operationId}`);
      }
      signal.throwIfAborted();
      if (!terminal) runtimeDriver.observation?.signal.throwIfAborted();
      // 受理后的回执跟随原目录推送；本地 outbox 更新也唤醒等待者。
      await new Promise<void>(resolve => {
        const wake = () => {
          listeners.delete(wake);
          signal.removeEventListener("abort", wake);
          resolve();
        };
        listeners.add(wake);
        signal.addEventListener("abort", wake, { once: true });
      });
    }
  };

  const submit: SessionCatalogOutboxRuntime["submit"] = async (
    workspaceTarget,
    intent,
    intentOptions,
  ) => {
    const handle = await openWorkspace(workspaceTarget);
    const operationId = createSessionCatalogOperationId();
    const targets = new Set(intent.placement?.sources.map(item => item.node_id));
    if (intent.targetNodeId) targets.add(intent.targetNodeId);
    const dependsOn = new Set(intentOptions.dependsOn ?? []);
    for (const operation of orderedCatalogOutboxOperations(handle.driver.current()).reverse()) {
      if (!targets.size) break;
      if (catalogOutboxOperationIsTerminal(operation)) continue;
      const keys = operation.placement?.sources.map(source => source.node_id)
        ?? (operation.target_node_id ? [operation.target_node_id] : []);
      for (const key of keys) {
        if (targets.delete(key)) dependsOn.add(operation.client_operation_id);
      }
    }
    if (intent.parentCreatedByOperationId) {
      dependsOn.add(intent.parentCreatedByOperationId);
    }
    const optionsWithDependencies = {
      ...intentOptions,
      dependsOn: [...dependsOn],
      gatewayConnectionId: workspaceTarget.gateway_connection_id,
    };
    try {
      const { dispatch } = await handle.driver.applyIntent(
        operationId,
        intent,
        optionsWithDependencies,
      );
      // runtime 是后台派发的唯一错误消费者；本地持久化成功即交还 UI。
      void dispatch.catch((error: unknown) => {
        const currentDriver = driversByScope.get(catalogOutboxWorkspaceScopeKey(
          handle.gatewayWorkspaceId, handle.partition.principal,
        ));
        if (currentDriver?.driver === handle.driver && isCurrentDriver(currentDriver)) {
          reportError(`会话目录操作 ${operationId} 后台派发失败: ${errorMessage(error)}`);
        }
      });
    } catch (error: unknown) {
      const currentDriver = driversByScope.get(catalogOutboxWorkspaceScopeKey(
        handle.gatewayWorkspaceId,
        handle.partition.principal,
      ));
      if (currentDriver?.driver === handle.driver && isCurrentDriver(currentDriver)) {
        reportError(
          `会话目录操作 ${operationId} 本地持久化失败: ${errorMessage(error)}`,
        );
        if (options.onError) throw new ReportedError(errorMessage(error), error);
      }
      throw error;
    }
    return { handle, operationId };
  };

  const applyAndWait: SessionCatalogOutboxRuntime["applyAndWait"] = async (
    workspaceTarget,
    intent,
    intentOptions,
  ) => {
    const submitted = await submit(
      workspaceTarget,
      intent,
      intentOptions,
    );
    const operation = await waitForTerminal(submitted.handle, submitted.operationId);
    return { ...submitted, operation };
  };

  const registerFailureOwner: SessionCatalogOutboxRuntime["registerFailureOwner"] = (owner) => {
    if (disposed) throw new Error("会话目录 outbox runtime 已停止");
    failureOwners.add(owner);
    // owner 晚于首帧或恢复就绪时，沿同一 snapshot/范围对账接缝恢复，不另监听 outbox 摘要。
    for (const runtimeDriver of driversByScope.values()) {
      const signal = runtimeDriver.observation?.signal;
      if (!isCurrentDriver(runtimeDriver) || !signal || signal.aborted) continue;
      void runtimeDriver.driver.reconcile().then(async () => {
        signal.throwIfAborted();
        assertCurrentDriver(runtimeDriver);
        const minimum = Math.max(runtimeDriver.confirmedCatalogRevision ?? 0,
          ...runtimeDriver.driver.current().operations.map((operation) => operation.committed_catalog_revision ?? 0));
        const catalog = await fetchSessionCatalogSnapshot(options.apiPort, runtimeDriver.workspaceTarget,
          { signal, minimumCatalogRevision: minimum });
        await reconcileWorkspace(runtimeDriver, catalog, signal);
      }).catch((error: unknown) => {
        if (!signal.aborted) reportReconciliationError(runtimeDriver, error);
      });
    }
    return () => {
      if (failureOwners.delete(owner) && failureOwners.size === 0) {
        for (const listener of listeners) listener();
      }
    };
  };

  const dispose: SessionCatalogOutboxRuntime["dispose"] = () => {
    if (disposed) return;
    disposed = true;
    for (const runtimeDriver of driversByScope.values()) deactivateDriver(runtimeDriver);
    driversByScope.clear();
    driversByPartition.clear();
    openingsByScope.clear();
    failureOwners.clear();
    unsubscribeBroadcast?.();
    unsubscribeBroadcast = null;
    broadcast?.close();
    broadcast = null;
  };

  return {
    registerFailureOwner,
    setObservableWorkspaces,
    getSnapshot: () => snapshot,
    confirmedRevision(target) {
      const driver = driversByScope.get(sessionCatalogOutboxScopeKey(gatewayWorkspaceKey(target)));
      return driver?.workspaceTarget.gateway_connection_id === target.gateway_connection_id
        ? driver?.confirmedCatalogRevision ?? null : null;
    },
    confirmedNodeUpdate(target, operationId) {
      const driver = driversByScope.get(sessionCatalogOutboxScopeKey(gatewayWorkspaceKey(target)));
      return driver?.workspaceTarget.gateway_connection_id === target.gateway_connection_id
        && driver?.confirmedNodeUpdate?.operation_id === operationId ? driver.confirmedNodeUpdate : undefined;
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    openWorkspace,
    waitForTerminal,
    submit,
    applyAndWait,
    reportError,
    dispose,
  };
}
