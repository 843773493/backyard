import { useRealtimeSocket } from "../../../../../../tests/harness/js/realtime-socket";
import * as catalogStreams from "../../api/session/sessionCatalogOperations";
import { ObservationInvalidatedError } from "../../api/stream/sharedObservation";
import { RealtimeConnectionExhaustedError } from "../../api/stream/realtime";
import { observeSessionCatalogChanges } from "../sessionEventStream/sessionCatalogObservation";
useRealtimeSocket();
import { gatewayWorkspaceKey } from "../../api/workspaceIdentity";
import { afterEach, describe, expect, spyOn, test } from "bun:test";
import { act } from "react-test-renderer";
import type {
  SessionCatalogNavigationEvent,
  SessionCatalogNavigationEventsPage,
  SessionCatalogSnapshot,
  SessionCatalogOperationReceipt,
  SessionCatalogOperationStatusPage,
} from "../../api/session/sessionCatalogOperations";
import {
  addCatalogOutboxIntent,
  applyCatalogOutboxOperationReceipt,
  assignCatalogOutboxOperationSequence,
  catalogOutboxPartitionKey,
  createCatalogOutbox,
  markCatalogOutboxOperationPersisted,
  type CatalogOutboxOperation,
  type CatalogOutboxPartition,
} from "../../state/session/sessionCatalogOutbox";
import type {
  CatalogOutboxPersistencePort,
  CatalogOutboxStoredOperation,
} from "../../state/session/sessionCatalogOutboxStore";
import type { Session, SessionCatalogNode } from "../../types/backend";
import type { GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";
import {
  apiSuccessResponse,
  catalogChildrenResponse,
  apiErrorResponse,
  installGatewayFetch,
  restoreGatewayTestEnvironment,

  withDefaultGatewayApiResponses,
} from "../../tests/fixtures/session/gatewayEnvironment";
import {
  createSessionHookState,
  createAppStateMirror,
} from "../../tests/fixtures/session/appState";
import { createDeferredResult, flushReactEffects } from "../../tests/fixtures/session/asyncControl";
import {
  mountSessionResourceExplorerHarness,
} from "../../tests/fixtures/session/sessionResourceExplorer";
import {
  catalogOutboxWorkspaceScopeKey,
  createSessionCatalogOutboxRuntime,
} from "./sessionCatalogOutboxRuntime";
import type { SessionCatalogOperationsAdapter } from "./sessionCatalogOutboxDriver";
import { refreshCurrentSessionCatalogOwner } from "./useSessionLifecycleActions";
import { CATALOG_OUTBOX_BROADCAST_CHANNEL } from "./sessionCatalogOutboxDriver";
import { sessionScopeKey } from "../../state/session/sessionScope";
import { CatalogReadSupersededError } from "../sessionResourceExplorer/resourceTreeSync";
import { HttpRequestError } from "../../api/http";
import { pauseWorkspaceObservations } from "../workspace/workspaceObservationLifecycle";

const API_PORT = 49_441;
const GATEWAY_ID = "gateway-test";
const WORKSPACE_ID = "c6dd923e-4a7c-4db3-8c63-110ea072d3a4";
const WORKSPACE_TARGET: GatewayWorkspaceRequestTarget = { gateway_id: "gateway-test", workspace_id: WORKSPACE_ID };
const GATEWAY_WORKSPACE_ID = gatewayWorkspaceKey(WORKSPACE_TARGET);
const OPERATION_ID = "op_00000000000000000000000000000001";

/** 显式投递目录通知；本文件验证 runtime 对账，真实 SSE 接线另有传输验收。 */
function navigationNotifications(snapshot: () => SessionCatalogSnapshot) {
  let deliver: (() => Promise<void>) | undefined;
  let inFlight: Promise<void> | null = null;
  return {
    observeChanges: async (_port: number, _target: GatewayWorkspaceRequestTarget,
      options: Parameters<NonNullable<Parameters<typeof createSessionCatalogOutboxRuntime>[0]["observeChanges"]>>[2]) => {
      deliver = () => {
        if (inFlight) return inFlight;
        if (options.signal.aborted) return Promise.resolve();
        inFlight = options.onSnapshot(snapshot()).catch(options.onError).finally(() => { inFlight = null; });
        return inFlight;
      };
      await new Promise<void>(resolve => options.signal.addEventListener("abort", () => resolve(), { once: true }));
    },
    send() {
      if (!deliver) throw new Error("目录观察者尚未订阅");
      return deliver();
    },
  };
}

function navigationEvent(sequence: number): SessionCatalogNavigationEvent {
  return { event_seq: sequence, workspace_id: WORKSPACE_ID,
    operation_id: `op_${sequence.toString(16).padStart(32, "0")}`, queue_seq: sequence,
    kind: "rename_node", result_state: "committed", committed_catalog_revision: 7 + sequence,
    affected_node_ids: ["cnode_1"], error_code: null, error_detail: null,
    created_at: "2026-10-11T00:00:00Z" };
}

afterEach(restoreGatewayTestEnvironment);

function rejectedReceipt(): SessionCatalogOperationReceipt {
  return {
    operation_id: OPERATION_ID,
    client_sequence: 1,
    queue_seq: 1,
    kind: "rename_node",
    state: "rejected",
    created_node_id: null,
    committed_catalog_revision: null,
    error_code: "session_busy",
    error_detail: "会话正在运行",
    settlement: null,
    receipt_revision: 1,
    updated_at: "2026-10-04T00:00:00Z",
  };
}

function persistedOperation(partition: CatalogOutboxPartition = {
  gatewayId: GATEWAY_ID,
  workspaceId: WORKSPACE_ID,
  principal: "local",
}, name = "新名字"): {
  record: CatalogOutboxStoredOperation;
} {
  const outbox = createCatalogOutbox(partition);
  const pending = addCatalogOutboxIntent(
    outbox,
    OPERATION_ID,
    { kind: "rename_node", targetNodeId: "cnode_1", name },
    { baseCatalogRevision: 7, expectedRevision: 3 },
  );
  const sequenced = assignCatalogOutboxOperationSequence(pending, OPERATION_ID, 1);
  const persisted = markCatalogOutboxOperationPersisted(sequenced, OPERATION_ID);
  const operation = persisted.operations[0];
  if (!operation) throw new Error("测试 outbox 没有生成持久化命令");
  const partitionKey = catalogOutboxPartitionKey(partition);
  return {
    record: {
      partition_key: partitionKey,
      client_sequence: 1,
      operation: { ...operation, client_sequence: 1 },
    },
  };
}

function repairDeleteFixture(refreshFails: boolean) {
  const detail = "日期目录隔离失败：Permission denied";
  const refreshFailure = new Error("父分支刷新失败");
  const folder: SessionCatalogNode = {
    node_id: "fld_repair", folder_id: "fld_repair", kind: "folder", name: "待删除目录",
    parent_node_id: null, has_children: false, node_revision: 2, state: "active",
  };
  const records = new Map<string, CatalogOutboxStoredOperation>();
  const receipts = new Map<string, SessionCatalogOperationReceipt>();
  const deleted: string[] = [];
  const enqueued: string[] = [];
  const errors: string[] = [];
  const phases: string[] = [];
  const accepted = createDeferredResult<void>();
  let sequence = 0;
  let catalogRevision = 3;
  let releaseRepair!: () => void;
  const repairGate = new Promise<void>((resolve) => { releaseRepair = resolve; });
  let queryStarted!: () => void;
  const queried = new Promise<void>((resolve) => { queryStarted = resolve; });
  const persistence: CatalogOutboxPersistencePort = {
    load: async (key) => [...records.values()].filter((record) => record.partition_key === key),
    insert: async (key, operation) => {
      const clientSequence = ++sequence;
      const record: CatalogOutboxStoredOperation = {
        partition_key: key, client_sequence: clientSequence,
        operation: { ...operation, client_sequence: clientSequence },
      };
      records.set(operation.client_operation_id, record);
      return record;
    },
    applyReceipts: async (key, updates) => {
      const changed: CatalogOutboxStoredOperation[] = [];
      for (const receipt of updates) {
        const previous = records.get(receipt.operation_id);
        if (!previous || previous.partition_key !== key) continue;
        const record = { ...previous, operation: {
          ...applyCatalogOutboxOperationReceipt(previous.operation, receipt),
          client_sequence: previous.client_sequence,
        } };
        records.set(receipt.operation_id, record);
        changed.push(record);
      }
      return changed;
    },
    delete: async (_key, ids) => {
      deleted.push(...ids);
      for (const id of ids) records.delete(id);
    },
  };
  installGatewayFetch(withDefaultGatewayApiResponses(({ path, url }) => {
    if (path === "/api/gateway/health") return apiSuccessResponse({ gateway_id: GATEWAY_ID });
    if (path === "/api/v1/session-catalog/snapshot") return apiSuccessResponse({
      workspace_id: WORKSPACE_ID, catalog_revision: catalogRevision,
      event_seq_watermark: 0, generation: 1,
    });
    if (path === "/api/v1/session-catalog/children") {
      if (catalogRevision === 4 && refreshFails) throw refreshFailure;
      const parent = new URL(url).searchParams.get("parent_node_id");
      return catalogChildrenResponse(`catalog-${catalogRevision}`,
        catalogRevision === 3 && parent === null ? [folder] : [], parent, catalogRevision, WORKSPACE_TARGET);
    }
    return undefined;
  }));
  const notifications = navigationNotifications(() => ({
    workspace_id: WORKSPACE_ID, catalog_revision: catalogRevision, event_seq_watermark: 0, generation: 1,
  }));
  const runtimeOptions: Parameters<typeof createSessionCatalogOutboxRuntime>[0] = {
    apiPort: API_PORT, observeChanges: notifications.observeChanges,
    openPersistence: async () => persistence,
    onError: (message) => errors.push(message),
    adapter: {
      enqueue: async (_port, target, intents) => {
        expect(target).toEqual(WORKSPACE_TARGET);
        const accepted = intents.map((intent): SessionCatalogOperationReceipt => ({
          operation_id: intent.client_operation_id, client_sequence: intent.client_sequence,
          queue_seq: intent.client_sequence, kind: intent.kind, state: "queued",
          created_node_id: null, committed_catalog_revision: null, error_code: null,
          error_detail: null, settlement: null, receipt_revision: 1,
          updated_at: "2026-10-14T00:00:00Z",
        }));
        for (const receipt of accepted) {
          enqueued.push(receipt.operation_id);
          receipts.set(receipt.operation_id, receipt);
        }
        return { workspace_id: WORKSPACE_ID, accepted_count: accepted.length,
          receipts: accepted, created_node_ids: {} };
      },
      queryStatus: async (_port, target, ids) => {
        expect(target).toEqual(WORKSPACE_TARGET);
        queryStarted();
        await repairGate;
        catalogRevision = 4;
        return { workspace_id: WORKSPACE_ID, catalog_revision: catalogRevision,
          items: ids.map((id): SessionCatalogOperationReceipt => {
            const receipt = receipts.get(id);
            if (!receipt) throw new Error(`测试未受理待核对的删除: ${id}`);
            return { ...receipt, state: "committed", committed_catalog_revision: 4,
              settlement: "repair_required", receipt_revision: 2,
              error_code: "delete_settlement_repair_required", error_detail: detail };
          }), unknown_operation_ids: [] };
      },
    },
  };
  const runtime = createSessionCatalogOutboxRuntime(runtimeOptions);
  runtime.subscribe(() => {
    for (const entry of runtime.getSnapshot().values()) {
      phases.push(...entry.outbox.operations.map((operation) =>
        `${operation.state}:${operation.server_state ?? "none"}:${operation.settlement ?? "none"}`));
      if (entry.outbox.operations.some((operation) => operation.state === "accepted")) accepted.release();
    }
  });
  return { runtime, records, deleted, enqueued, errors, phases, folder, detail,
    queried, releaseRepair, refreshFailure, runtimeOptions, accepted: accepted.promise, notify: notifications.send };
}

describe("真实 runtime 在目录提交后结束界面删除", () => {
  test("首次公开 submit 与空回执启动对账并发时保留精确持久操作", async () => {
    const fixture = repairDeleteFixture(false);
    try {
      // 首次业务入口直接 submit；不预开 workspace，也不等待启动对账。
      const submitted = await fixture.runtime.submit(WORKSPACE_TARGET, {
        kind: "rename_node", targetNodeId: fixture.folder.node_id, name: "首次提交",
      }, { baseCatalogRevision: 3, expectedRevision: 2 });

      await fixture.accepted;
      expect(fixture.enqueued).toEqual([submitted.operationId]);
      expect(fixture.records.get(submitted.operationId)).toMatchObject({
        operation: {
          client_operation_id: submitted.operationId,
          state: "accepted",
          server_state: "queued",
          receipt_revision: 1,
        },
      });
      expect(submitted.handle.driver.current().operations).toMatchObject([{
        client_operation_id: submitted.operationId,
        state: "accepted",
        receipt_revision: 1,
      }]);
    } finally {
      fixture.runtime.dispose();
      fixture.releaseRepair();
    }
  });

  for (const refreshFails of [false, true]) {
    test(`Folder repair 回执只在${refreshFails ? "分支刷新失败时报告刷新错误" : "目录确认后清除本地意图"}`, async () => {
      const fixture = repairDeleteFixture(refreshFails);
      let mounted: Awaited<ReturnType<typeof mountSessionResourceExplorerHarness>> | undefined;
      try {
        mounted = await mountSessionResourceExplorerHarness({ props: {
          apiPort: API_PORT, activeWorkspaceId: GATEWAY_WORKSPACE_ID, workspaces: [WORKSPACE_TARGET], sessionCatalogOutboxRuntime: fixture.runtime,
        } });
        let result!: Awaited<ReturnType<ReturnType<typeof mounted.explorer>["deleteSessionFolder"]>>;
        await act(async () => {
          result = await mounted!.explorer().deleteSessionFolder(GATEWAY_WORKSPACE_ID, fixture.folder.node_id);
        });
        await fixture.accepted;
        void fixture.notify();
        await fixture.queried;
        await act(async () => {
          fixture.releaseRepair();
          if (refreshFails) await expect(result.completion).rejects.toThrow(fixture.refreshFailure.message);
          else await expect(result.completion).resolves.toBe(false);
          await flushReactEffects();
        });
        expect(fixture.enqueued).toEqual([result.operationId]);
        expect(fixture.phases).toContain("accepted:queued:none");
        expect(fixture.phases).toContain("committed:committed:repair_required");
        expect(fixture.errors.join("\n")).not.toContain(fixture.detail);
        if (refreshFails) {
          expect(fixture.errors.join("\n")).toContain(fixture.refreshFailure.message);
          expect(fixture.records.get(result.operationId)?.operation).toMatchObject({
            client_operation_id: result.operationId, state: "committed", settlement: "repair_required",
            error_detail: fixture.detail, receipt_revision: 2,
          });
        } else {
          expect(fixture.errors).toEqual([]);
          expect(fixture.records.has(result.operationId)).toBe(false);
        }
      } finally {
        mounted?.unmount();
        fixture.releaseRepair();
        fixture.runtime.dispose();
      }
    });
  }

  test("重开已提交删除时只报告本次对账错误", async () => {
    const fixture = repairDeleteFixture(true);
    let mounted: Awaited<ReturnType<typeof mountSessionResourceExplorerHarness>> | undefined;
    let recovered: ReturnType<typeof createSessionCatalogOutboxRuntime> | undefined;
    try {
      const initial = await fixture.runtime.openWorkspace(WORKSPACE_TARGET, );
      await initial.driver.reconcile();
      const submitted = await fixture.runtime.submit(WORKSPACE_TARGET, {
        kind: "delete_folder", targetNodeId: fixture.folder.node_id, recursive: true,
      }, { baseCatalogRevision: 3, expectedRevision: 2 });
      const terminal = fixture.runtime.waitForTerminal(submitted.handle, submitted.operationId);
      await fixture.accepted;
      void fixture.notify();
      await fixture.queried;
      fixture.releaseRepair();
      await expect(terminal).resolves.toMatchObject({ state: "committed", settlement: "repair_required" });
      expect(fixture.errors).toEqual([]);
      fixture.runtime.dispose();
      recovered = createSessionCatalogOutboxRuntime(fixture.runtimeOptions);
      const restored = await recovered.openWorkspace(WORKSPACE_TARGET, );
      expect(restored.driver.current().operations).toMatchObject([{
        client_operation_id: submitted.operationId, state: "committed", settlement: "repair_required",
        error_detail: fixture.detail, receipt_revision: 2,
      }]);
      const previousErrors = fixture.errors.length;
      mounted = await mountSessionResourceExplorerHarness({ props: {
        apiPort: API_PORT, activeWorkspaceId: GATEWAY_WORKSPACE_ID, workspaces: [WORKSPACE_TARGET], sessionCatalogOutboxRuntime: recovered,
      } });
      const restoredErrors = fixture.errors.slice(previousErrors).join("\n");
      expect(restoredErrors).toContain(fixture.refreshFailure.message);
      expect(restoredErrors).not.toContain(fixture.detail);
      expect(fixture.deleted).toEqual([]);
      expect(fixture.records.get(submitted.operationId)?.operation.settlement).toBe("repair_required");
      expect(fixture.enqueued).toEqual([submitted.operationId]);
    } finally {
      mounted?.unmount();
      fixture.releaseRepair();
      recovered?.dispose();
      fixture.runtime.dispose();
    }
  });
});

describe("会话目录 outbox runtime", () => {
  test("存储首次打开失败后，同一 runtime 重新打开可恢复既有操作", async () => {
    let attempts = 0;
    const { record } = persistedOperation();
    const runtime = createSessionCatalogOutboxRuntime({
      apiPort: API_PORT, observeChanges: async () => {},
      openPersistence: async () => {
        if (++attempts === 1) throw new Error("注入临时存储故障");
        return {
          load: async () => [record],
          insert: async () => { throw new Error("恢复不应插入命令"); },
          applyReceipts: async () => [record], delete: async () => {},
        };
      },
      adapter: {
        enqueue: async () => { throw new Error("恢复不得提交新命令"); },
        queryStatus: async () => ({ workspace_id: WORKSPACE_ID, catalog_revision: 7, items: [], unknown_operation_ids: [] }),
      },
    });
    try {
      await expect(runtime.openWorkspace(WORKSPACE_TARGET)).rejects.toThrow("注入临时存储故障");
      const handle = await runtime.openWorkspace(WORKSPACE_TARGET);
      expect(attempts).toBe(2);
      expect(handle.driver.current().operations.map(operation => operation.client_operation_id)).toEqual([OPERATION_ID]);
    } finally { runtime.dispose(); }
  });

  test("本机分区不接管或重放旧账户和游客待办", async () => {
    const records = ["guest", "user:retired"].map(principal => persistedOperation({
      gatewayId: GATEWAY_ID, workspaceId: WORKSPACE_ID, principal,
    }).record);
    const before = structuredClone(records);
    const loaded: string[] = [];
    const runtime = createSessionCatalogOutboxRuntime({
      apiPort: API_PORT, observeChanges: async () => {},
      openPersistence: async () => ({
        async load(key) { loaded.push(key); return records.filter(record => record.partition_key === key); },
        insert: async () => { throw new Error("打开本机分区不能迁入旧命令"); },
        applyReceipts: async () => { throw new Error("空分区不能改写旧回执"); },
        delete: async () => { throw new Error("旧账户原件不得删除"); },
      }),
      adapter: {
        enqueue: async () => { throw new Error("不得重放旧命令"); },
        queryStatus: async () => { throw new Error("本机空分区不得查询旧命令"); },
      },
    });
    try {
      const handle = await runtime.openWorkspace(WORKSPACE_TARGET);
      expect(handle.partition.principal).toBe("local");
      expect(handle.driver.current().operations).toEqual([]);
      expect(loaded).toEqual([handle.partitionKey]);
      expect(records).toEqual(before);
    } finally { runtime.dispose(); }
  });

  test("直接使用已选 owner，零工作区身份 GET 且同 UUID 的不同 Gateway 分区可分别恢复", async () => {
    const partitions: CatalogOutboxPartition[] = [
      { gatewayId: GATEWAY_ID, workspaceId: WORKSPACE_ID, principal: "local" },
      { gatewayId: "gateway-other", workspaceId: WORKSPACE_ID, principal: "local" },
    ];
    const targets = partitions.map((partition) => ({
      gateway_id: partition.gatewayId, workspace_id: partition.workspaceId,
    }));
    const queued: SessionCatalogOperationReceipt = {
      ...rejectedReceipt(), state: "queued", error_code: null, error_detail: null,
    };
    const records = partitions.map((partition, index) => {
      const { record } = persistedOperation(partition, `既有命令 ${index}`);
      return { ...record, operation: { ...applyCatalogOutboxOperationReceipt(record.operation, queued), client_sequence: record.client_sequence } };
    });
    const loads: string[] = [];
    let identityRequests = 0;
    installGatewayFetch(({ path, method }) => {
      if (method === "GET" && (path === "/api/v1/workspace" || /^\/api\/v1\/workspaces\/[^/]+\/workspace$/.test(path))) {
        identityRequests += 1;
        return apiSuccessResponse({ workspace_id: WORKSPACE_ID });
      }
      return undefined;
    });
    const options: Parameters<typeof createSessionCatalogOutboxRuntime>[0] = {
      apiPort: API_PORT, observeChanges: async () => {},
      openPersistence: async () => ({
        async load(key) { loads.push(key); return records.filter((record) => record.partition_key === key); },
        insert: async () => { throw new Error("打开既有分区不得新增命令"); },
        applyReceipts: async (_key, receipts) => { expect(receipts).toEqual([]); return []; },
        delete: async () => { throw new Error("打开既有分区不得删除命令"); },
      }),
      adapter: {
        enqueue: async () => { throw new Error("打开既有分区不得重新入队"); },
        queryStatus: async (_port, target, ids) => {
          expect(targets).toContainEqual(target);
          expect(ids).toEqual([OPERATION_ID]);
          return { workspace_id: WORKSPACE_ID, catalog_revision: 7, items: [], unknown_operation_ids: [] };
        },
      },
    };
    const runtimes: ReturnType<typeof createSessionCatalogOutboxRuntime>[] = [];
    try {
      // 同一持久端口先打开、再重建 runtime，原三元组键和命令均保持不变。
      for (let restore = 0; restore < 2; restore += 1) {
        const runtime = createSessionCatalogOutboxRuntime(options);
        runtimes.push(runtime);

        const handles = await Promise.all(targets.map((target) => runtime.openWorkspace(target)));
        await Promise.all(handles.map((handle) => handle.driver.reconcile()));
        for (const [index, handle] of handles.entries()) {
          expect(handle.workspaceTarget).toEqual(targets[index]);
          expect(handle.partition).toEqual(partitions[index]);
          expect(handle.partitionKey).toBe(records[index]!.partition_key);
          expect(handle.driver.current().operations).toEqual([records[index]!.operation]);
        }
        expect(handles[0]!.driver).not.toBe(handles[1]!.driver);
        expect(runtime.getSnapshot().size).toBe(2);
        runtime.dispose();
      }
      expect(loads).toEqual(records.map((record) => record.partition_key).concat(records.map((record) => record.partition_key)));
      expect(identityRequests).toBe(0);
    } finally { for (const runtime of runtimes) runtime.dispose(); }
  });

  for (const reloadFails of [false, true]) {
    test(`恢复期间收到跨窗口广播，恢复后重读${reloadFails ? "失败仍报告真实错误" : "取得最新磁盘命令"}`, async () => {
      installGatewayFetch(({ path }) => {
        if (path === "/api/gateway/health") return apiSuccessResponse({ gateway_id: GATEWAY_ID });
        return undefined;
      });
      let started!: () => void;
      const loading = new Promise<void>(resolve => { started = resolve; });
      let release!: () => void;
      const restoreGate = new Promise<void>(resolve => { release = resolve; });
      let observed!: (value: string) => void;
      const outcome = new Promise<string>(resolve => { observed = resolve; });
      const { record } = persistedOperation();
      const errors: string[] = [];
      let loads = 0;
      const runtime = createSessionCatalogOutboxRuntime({
        apiPort: API_PORT, observeChanges: async () => {},
        onError(message) { errors.push(message); observed("error"); },
        openPersistence: async () => ({
          async load() {
            loads += 1;
            if (loads === 1) { started(); await restoreGate; return []; }
            if (reloadFails) throw new Error("IndexedDB 重读失败");
            return [record];
          },
          insert: async () => { throw new Error("广播不得新增命令"); },
          applyReceipts: async () => [],
          delete: async () => { throw new Error("广播不得删除命令"); },
        }),
        adapter: {
          enqueue: async () => { throw new Error("广播不得提交命令"); },
          queryStatus: async () => { throw new Error("本地 pending 不应查询回执"); },
        },
      });
      const sender = new BroadcastChannel(CATALOG_OUTBOX_BROADCAST_CHANNEL);
      let delivered!: () => void;
      const received = new Promise<void>(resolve => { delivered = resolve; });
      const addListener = BroadcastChannel.prototype.addEventListener;
      // 在真实接收者执行监听后确认投递，不以另一个通道收到消息推断它已处理。
      const listenerSpy = spyOn(BroadcastChannel.prototype, "addEventListener").mockImplementation(function (
        this: BroadcastChannel, type: string, listener: EventListenerOrEventListenerObject | null,
        options?: boolean | AddEventListenerOptions,
      ) {
        addListener.call(this, type, (event: Event) => {
          if (typeof listener === "function") listener.call(this, event);
          else listener?.handleEvent(event);
          delivered();
        }, options);
      });
      const unsubscribe = runtime.subscribe(() => {
        const entry = [...runtime.getSnapshot().values()][0];
        if (entry?.outbox.operations.length) observed("reloaded");
      });
      let opening: ReturnType<typeof runtime.openWorkspace> | undefined;
      try {

        opening = runtime.openWorkspace(WORKSPACE_TARGET);
        await loading;
        sender.postMessage({ partitionKey: record.partition_key });
        await received;
        expect(loads).toBe(1);
        expect(errors).toEqual([]);
        release();
        const handle = await opening;
        expect(await outcome).toBe(reloadFails ? "error" : "reloaded");
        expect(loads).toBe(2);
        if (reloadFails) {
          expect(errors).toEqual([`重新读取会话目录本地 outbox 失败 (${GATEWAY_WORKSPACE_ID}): IndexedDB 重读失败`]);
          expect(handle.driver.current().operations).toEqual([]);
        } else {
          expect(errors).toEqual([]);
          expect(handle.driver.current().operations).toEqual([record.operation]);
        }
      } finally {
        release();
        try { await opening; }
        finally {
          unsubscribe();
          sender.close();
          runtime.dispose();
          listenerSpy.mockRestore();
        }
      }
    });
  }

  test("恢复的拒绝回执先经过稳定错误通道，再快速清理 outbox", async () => {

    const { record } = persistedOperation();
    const errors: string[] = [];
    let errorsAtDelete: string[] = [];
    let statusRequested!: () => void;
    const statusRequest = new Promise<void>((resolve) => { statusRequested = resolve; });
    const queryTargets: GatewayWorkspaceRequestTarget[] = [];
    let allowStatus!: (page: SessionCatalogOperationStatusPage) => void;
    const statusResponse = new Promise<SessionCatalogOperationStatusPage>((resolve) => {
      allowStatus = resolve;
    });
    const persistence: CatalogOutboxPersistencePort = {
      async load(partitionKey) {
        return partitionKey === record.partition_key ? [record] : [];
      },
      async insert() {
        throw new Error("恢复对账用例不应新增 outbox 命令");
      },
      async applyReceipts(partitionKey, receipts) {
        if (partitionKey !== record.partition_key) return [];
        for (const receipt of receipts) {
          if (receipt.operation_id !== record.operation.client_operation_id) continue;
          record.operation = { ...applyCatalogOutboxOperationReceipt(record.operation, receipt),
            client_sequence: record.client_sequence };
        }
        return [record];
      },
      async delete() {
        errorsAtDelete = [...errors];
      },
    };
    const adapter: SessionCatalogOperationsAdapter = {
      async enqueue() {
        throw new Error("恢复对账用例不应重新入队");
      },
      async queryStatus(_port, workspaceTarget, operationIds, signal) {
        queryTargets.push(workspaceTarget);
        expect(operationIds).toEqual([OPERATION_ID]);
        expect(signal?.aborted).toBe(false);
        statusRequested();
        return await statusResponse;
      },
    };
    installGatewayFetch(({ path }) => {
      if (path === "/api/gateway/health") {
        return apiSuccessResponse({ gateway_id: GATEWAY_ID });
      }
      if (path === "/api/v1/session-catalog/snapshot") {
        return apiSuccessResponse({ workspace_id: WORKSPACE_ID,
          catalog_revision: 7, event_seq_watermark: 0, generation: 1 });
      }
      if (path === "/api/v1/session-catalog/navigation-events") {
        return apiSuccessResponse({ workspace_id: WORKSPACE_ID, event_seq_watermark: 0,
          items: [], next_cursor: null, has_more: false, cursor_gone: false });
      }
      return undefined;
    });
    const runtime = createSessionCatalogOutboxRuntime({
      apiPort: API_PORT,
      openPersistence: async () => persistence,
      adapter,
      observeChanges: async () => {},
      onError: (message) => errors.push(message),
    });

    try {
      const phases: string[] = [];
      runtime.registerFailureOwner( {
        async refresh(target, reported, revision, signal) {
          expect(target).toEqual(WORKSPACE_TARGET);
          expect(revision).toBe(7);
          expect(reported.operations[0].state).toBe("rejected");
          expect(signal.aborted).toBe(false);
          phases.push("confirmed");
        },
        async waitForProjection() { phases.push("projection"); },
      });
      const handle = await runtime.openWorkspace(WORKSPACE_TARGET);
      await statusRequest;
      const reconciling = handle.driver.reconcile();
      allowStatus({
        workspace_id: WORKSPACE_ID,
        catalog_revision: 7,
        items: [rejectedReceipt()],
        unknown_operation_ids: [],
      });
      // 等待 driver 完成持久清理；删除回调记录当时已交付的错误。
      await reconciling;

      expect(phases).toEqual(["confirmed", "projection", "projection"]);
      expect(queryTargets).toEqual([WORKSPACE_TARGET]);
      expect(handle.workspaceTarget).toEqual(WORKSPACE_TARGET);
      expect(errorsAtDelete).toEqual(errors);
      expect(errors.join("\n")).toContain(OPERATION_ID);
      expect(errors.join("\n")).toContain("会话正在运行");
      expect(handle.driver.current().operations).toEqual([]);
      expect(runtime.getSnapshot().get(
        catalogOutboxWorkspaceScopeKey(GATEWAY_WORKSPACE_ID, "local"),
      )?.outbox.operations).toEqual([]);
    } finally {
      runtime.dispose();
    }
  });
});

describe("失败 confirmed owner 的恢复边界", () => {
  for (const failure of ["owner 缺席", "刷新失败", "owner 在刷新中撤销"] as const) {
    test(`${failure}保留持久失败回执与真实错误，后注册 owner 可恢复`, async () => {

      const { record } = persistedOperation();
      let records = [record];
      const errors: string[] = [];
      const phases: string[] = [];
      let completeDelete!: () => void;
      const deleted = new Promise<void>((resolve) => { completeDelete = resolve; });
      let refreshStarted!: () => void;
      const refreshing = new Promise<void>((resolve) => { refreshStarted = resolve; });
      let finishRefresh!: () => void;
      const refreshGate = new Promise<void>((resolve) => { finishRefresh = resolve; });
      let queryCount = 0;
      installGatewayFetch(({ path }) => {
        if (path === "/api/gateway/health") return apiSuccessResponse({ gateway_id: GATEWAY_ID });
        if (path === "/api/v1/session-catalog/snapshot") return apiSuccessResponse({
          workspace_id: WORKSPACE_ID, catalog_revision: 12, event_seq_watermark: 0, generation: 1,
        });
        if (path === "/api/v1/session-catalog/navigation-events") return apiSuccessResponse({
          workspace_id: WORKSPACE_ID, event_seq_watermark: 0, items: [],
          next_cursor: null, has_more: false, cursor_gone: false,
        });
        return undefined;
      });
      const runtime = createSessionCatalogOutboxRuntime({ apiPort: API_PORT, observeChanges: async () => {},
        onError: (message) => errors.push(message),
        openPersistence: async () => ({
          load: async () => records,
          insert: async () => { throw new Error("恢复用例不应新增命令"); },
          applyReceipts: async (_key, receipts) => {
            for (const receipt of receipts) {
              records = records.map((record) => record.operation.client_operation_id === receipt.operation_id
                ? { ...record, operation: {
                  ...applyCatalogOutboxOperationReceipt(record.operation, receipt),
                  client_sequence: record.client_sequence,
                } } : record);
            }
            return records.filter((record) => receipts.some((receipt) =>
              receipt.operation_id === record.operation.client_operation_id));
          },
          delete: async () => { phases.push("delete"); records = []; completeDelete(); },
        }),
        adapter: {
          enqueue: async () => { throw new Error("拒绝命令不得重复入队"); },
          queryStatus: async (_port, _target, ids) => {
            queryCount += 1;
            expect(ids).toEqual([OPERATION_ID]);
            return { workspace_id: WORKSPACE_ID, catalog_revision: 12,
              items: [rejectedReceipt()], unknown_operation_ids: [] };
          },
        },
      });
      try {
        let unregister: () => void = () => undefined;
        if (failure !== "owner 缺席") {
          unregister = runtime.registerFailureOwner( {
            async refresh() {
              if (failure === "刷新失败") throw new Error("权威 snapshot 请求失败");
              refreshStarted();
              await refreshGate;
            },
            async waitForProjection() {},
          });
        }
        const handle = await runtime.openWorkspace(WORKSPACE_TARGET);
        const attempt = handle.driver.reconcile();
        if (failure === "owner 在刷新中撤销") {
          await refreshing;
          unregister();
          finishRefresh();
        }
        await expect(attempt).rejects.toThrow(failure === "刷新失败" ? "权威 snapshot 请求失败" : "owner");
        if (failure === "刷新失败") unregister();
        expect(handle.driver.current().operations.map((operation) => operation.client_operation_id)).toEqual([OPERATION_ID]);
        expect(records).toEqual([{ ...record, operation: {
          ...record.operation, state: "rejected", server_state: "rejected", queue_seq: 1,
          receipt_revision: 1, error_code: "session_busy", error_detail: "会话正在运行",
        } }]);
        expect(errors.join("；")).toContain("会话正在运行");
        expect(errors.join("；")).toContain(OPERATION_ID);
        runtime.registerFailureOwner( {
          async refresh(target, reported, revision, signal) {
            expect(target).toEqual(WORKSPACE_TARGET);
            expect(revision).toBe(12);
            expect(reported.operations[0].state).toBe("rejected");
            expect(signal.aborted).toBe(false);
            phases.push("refresh");
          },
          async waitForProjection() { phases.push("projection"); },
        });
        await deleted;
        await handle.driver.reconcile();
        expect(phases).toEqual(["refresh", "projection", "delete", "projection"]);
        expect(queryCount).toBe(1);
        expect(handle.driver.current().operations).toEqual([]);
      } finally { finishRefresh(); runtime.dispose(); }
    });
  }
});

describe("navigation 事件的真实 runtime 消费", () => {
  test.each(["暂停工作区", "卸载目录"])("%s时已提交的改名只补读一次快照", async (reason) => {
    let snapshotReads = 0;
    const errors: string[] = [];
    installGatewayFetch(withDefaultGatewayApiResponses(({ path }) => {
      if (path !== "/api/v1/session-catalog/snapshot") return undefined;
      snapshotReads += 1;
      return apiSuccessResponse({ workspace_id: WORKSPACE_ID,
        catalog_revision: 8, event_seq_watermark: 1, generation: 1 });
    }));
    const notifications = navigationNotifications(() => ({ workspace_id: WORKSPACE_ID,
      catalog_revision: 7, event_seq_watermark: 0, generation: 1 }));
    const committed = createDeferredResult<void>();
    let stored: CatalogOutboxStoredOperation | undefined;
    const runtime = createSessionCatalogOutboxRuntime({
      apiPort: API_PORT, observeChanges: notifications.observeChanges, onError: message => errors.push(message),
      openPersistence: async () => ({
        load: async () => [],
        async insert(key, operation) {
          stored = { partition_key: key, client_sequence: 1, operation: { ...operation, client_sequence: 1 } };
          return stored;
        },
        async applyReceipts(_key, receipts) {
          if (receipts.length === 0) return [];
          if (!stored) throw new Error("回执到达前应已保存改名命令");
          const operation = receipts.reduce<CatalogOutboxOperation>(applyCatalogOutboxOperationReceipt, stored.operation);
          stored.operation = { ...operation, client_sequence: stored.client_sequence };
          return [stored];
        },
        delete: async () => {},
      }),
      adapter: {
        async enqueue(_port, _target, intents) {
          const receipts = intents.map((intent): SessionCatalogOperationReceipt => ({
            ...rejectedReceipt(), operation_id: intent.client_operation_id, state: "committed",
            committed_catalog_revision: 8, error_code: null, error_detail: null,
          }));
          return { workspace_id: WORKSPACE_ID, accepted_count: receipts.length, receipts, created_node_ids: {} };
        },
        async queryStatus() { throw new Error("已提交的改名无需查询操作状态"); },
      },
    });
    const unregister = runtime.registerFailureOwner({ async refresh() {}, async waitForProjection() {} });
    const unsubscribe = runtime.subscribe(() => {
      for (const { outbox } of runtime.getSnapshot().values()) {
        if (outbox.operations.some(operation => operation.state === "committed")) committed.release();
      }
    });
    let resume = () => {};
    try {
      await runtime.openWorkspace(WORKSPACE_TARGET);
      await notifications.send();
      expect(errors).toEqual([]);
      expect(runtime.confirmedRevision?.(WORKSPACE_TARGET)).toBe(7);
      expect(snapshotReads).toBe(0);
      const { handle, operationId } = await runtime.submit(WORKSPACE_TARGET,
        { kind: "rename_node", targetNodeId: "cnode_1", name: "新名字" }, { baseCatalogRevision: 7, expectedRevision: 3 });
      await committed.promise;
      expect(snapshotReads).toBe(0);
      const completion = runtime.waitForTerminal(handle, operationId);
      void completion.catch(() => {});
      await flushReactEffects();
      expect(snapshotReads).toBe(0);
      if (reason === "暂停工作区") resume = pauseWorkspaceObservations([GATEWAY_WORKSPACE_ID]);
      else unregister();
      await expect(completion).resolves.toMatchObject({ state: "committed", committed_catalog_revision: 8 });
      expect(snapshotReads).toBe(1);
      expect(errors).toEqual([]);
    } finally {
      unsubscribe();
      runtime.dispose();
      resume();
    }
  });

  test("连续创建只应用增量；漏收创建时重新确认目录", async () => {
    const reads: string[] = [];
    const errors: string[] = [];
    installGatewayFetch(withDefaultGatewayApiResponses(({ path }) => {
      if (path !== "/api/v1/session-catalog/navigation-events") return undefined;
      reads.push(path);
      return apiSuccessResponse({ workspace_id: WORKSPACE_ID, event_seq_watermark: 0,
        items: [], next_cursor: null, has_more: false, cursor_gone: false });
    }));
    let notified: SessionCatalogSnapshot = { workspace_id: WORKSPACE_ID, catalog_revision: 7,
      event_seq_watermark: 0, generation: 7, projection_revision: "view-7" };
    const notifications = navigationNotifications(() => notified);
    const refreshed: number[] = [];
    const applied: number[] = [];
    const runtime = createSessionCatalogOutboxRuntime({
      apiPort: API_PORT, onError: error => errors.push(error), observeChanges: notifications.observeChanges,
      openPersistence: async () => ({
        load: async () => [], insert: async () => { throw new Error("通知不得写入 outbox"); },
        applyReceipts: async () => [], delete: async () => {},
      }),
    });
    runtime.registerFailureOwner({
      async refresh(_target, _outbox, revision) { refreshed.push(revision); },
      async applySessionInsertion(_target, snapshot) {
        applied.push(snapshot.catalog_revision);
        return true;
      },
      async waitForProjection() {},
    });
    try {
      await runtime.openWorkspace(WORKSPACE_TARGET);
      await notifications.send();
      for (const revision of [8, 10, 11]) {
        notified = {
          ...notified, catalog_revision: revision, generation: revision, projection_revision: `view-${revision}`,
          session_insertion: { index: 0, node: { node_id: `ses_${revision}`, name: "新会话",
            kind: "session", has_children: false, node_revision: 1, state: "active" } },
        };
        await notifications.send();
      }
      expect(applied).toEqual([8, 11]);
      expect(refreshed).toEqual([7, 10]);
      expect(reads).toHaveLength(1);
      expect(errors).toEqual([]);
    } finally { runtime.dispose(); }
  });

  test("服务端未受理且没有推送时，未知操作仍查询原ID再重试；受理后停止定时查询", async () => {
    const { record } = persistedOperation();
    let stored = record;
    let enqueueCount = 0;
    let queryCount = 0;
    const errors: string[] = [];
    const runtime = createSessionCatalogOutboxRuntime({ apiPort: API_PORT,
      observeChanges: async () => {}, onError: error => errors.push(error),
      openPersistence: async () => ({ load: async () => [],
        insert: async (_key, operation) => {
          stored = { ...record, operation: { ...operation, client_sequence: 1 } };
          return stored;
        },
        applyReceipts: async (_key, receipts) => {
          for (const receipt of receipts) stored = { ...stored, operation: {
            ...applyCatalogOutboxOperationReceipt(stored.operation, receipt), client_sequence: 1,
          } };
          return receipts.length ? [stored] : [];
        }, delete: async () => {},
      }),
      adapter: {
        async enqueue(_port, _target, intents) {
          enqueueCount += 1;
          expect(intents.map(intent => intent.client_operation_id)).toEqual([stored.operation.client_operation_id]);
          if (enqueueCount === 1) throw new HttpRequestError(503, "尚未受理", null, "/operations:enqueue", "req-backpressure");
          return { workspace_id: WORKSPACE_ID, accepted_count: 1, created_node_ids: {}, receipts: [{
            ...rejectedReceipt(), operation_id: stored.operation.client_operation_id,
            state: "queued", error_code: null, error_detail: null,
          }] };
        },
        async queryStatus(_port, _target, ids) {
          queryCount += 1;
          expect(ids).toEqual([stored.operation.client_operation_id]);
          return { workspace_id: WORKSPACE_ID, catalog_revision: 7, items: [], unknown_operation_ids: ids.slice() };
        },
      },
    });
    try {

      const { handle, operationId } = await runtime.submit(WORKSPACE_TARGET,
        { kind: "rename_node", targetNodeId: "cnode_1", name: "重试" },
        { baseCatalogRevision: 7, expectedRevision: 3 });
      for (let attempt = 0; attempt < 200 && enqueueCount < 2; attempt += 1) {
        await new Promise(resolve => setTimeout(resolve, 10));
      }
      expect(enqueueCount).toBe(2);
      expect(queryCount).toBe(1);
      expect(handle.driver.current().operations[0].state).toBe("accepted");
      const completion = runtime.waitForTerminal(handle, operationId).catch(error => error);
      await new Promise(resolve => setTimeout(resolve, 1_100));
      expect(queryCount).toBe(1);
      expect(enqueueCount).toBe(2);
      expect(errors).toEqual([]);
      runtime.dispose();
      expect(await completion).toBeInstanceOf(Error);
    } finally { runtime.dispose(); }
  });

  test("关闭只取消目标工作区的观察和在途刷新，重新可用后继续原 outbox", async () => {
    const sibling = { ...WORKSPACE_TARGET, workspace_id: "c6dd923e-4a7c-4db3-8c63-110ea072d3a5" };
    const siblingKey = gatewayWorkspaceKey(sibling);
    const observations: {
      key: string;
      options: Parameters<typeof observeSessionCatalogChanges>[2];
    }[] = [];
    const errors: string[] = [];
    const refreshing = createDeferredResult<AbortSignal>();
    const runtime = createSessionCatalogOutboxRuntime({
      apiPort: API_PORT, onError: error => errors.push(error),
      async observeChanges(_port, target, options) {
        observations.push({ key: gatewayWorkspaceKey(target), options });
      },
      openPersistence: async () => ({
        load: async () => [],
        insert: async () => { throw new Error("观察不得写入 outbox"); },
        applyReceipts: async () => [], delete: async () => {},
      }),
      async refreshSessionOwner(_target, signal) {
        refreshing.release(signal);
        await new Promise<void>((_resolve, reject) => {
          signal.addEventListener("abort", () => reject(signal.reason), { once: true });
        });
      },
    });
    const ready = new Set([GATEWAY_WORKSPACE_ID, siblingKey]);
    let resume = () => {};
    try {
      runtime.setObservableWorkspaces(ready);
      await runtime.openWorkspace(WORKSPACE_TARGET);
      const siblingHandle = await runtime.openWorkspace(sibling);
      expect(observations.map(({ key }) => key)).toEqual([GATEWAY_WORKSPACE_ID, siblingKey]);
      const first = observations[1].options;
      const refresh = first.onSnapshot({
        workspace_id: sibling.workspace_id, event_seq_watermark: 0, catalog_revision: 7, generation: 1,
      });
      const refreshSignal = await refreshing.promise;
      resume = pauseWorkspaceObservations([siblingKey]);
      expect(first.signal.aborted).toBe(true);
      expect(refreshSignal.aborted).toBe(true);
      await refresh;
      runtime.setObservableWorkspaces(new Set([GATEWAY_WORKSPACE_ID]));
      resume();
      expect(observations).toHaveLength(2);
      expect(observations[0].options.signal.aborted).toBe(false);

      runtime.setObservableWorkspaces(ready);
      expect(observations.map(({ key }) => key)).toEqual([GATEWAY_WORKSPACE_ID, siblingKey, siblingKey]);
      expect(observations[2].options.signal.aborted).toBe(false);
      first.onError(new Error("旧观察的迟到错误"));
      expect(errors).toEqual([]);
      expect(await runtime.openWorkspace(sibling)).toBe(siblingHandle);
      expect(observations).toHaveLength(3);
      observations[2].options.onError(new ObservationInvalidatedError());
      expect(observations[2].options.signal.aborted).toBe(true);
      expect(errors).toEqual([]);
      observations[0].options.onError(new Error("读取异常"));
      expect(errors).toHaveLength(1);
      expect(errors[0]).toContain("读取异常");
    } finally {
      resume();
      runtime.dispose();
    }
    expect(observations.every(({ options }) => options.signal.aborted)).toBe(true);
  });

  test("真实观察连接闲置不轮询；推送和断线首帧补齐目录，dispose释放reader", async () => {
    Object.defineProperty(globalThis, "window", { configurable: true, value: { setTimeout, clearTimeout, location: { origin: "http://127.0.0.1:49827" } } });
    const connections: { controller: ReadableStreamDefaultController<Uint8Array>; id: string; cancelled: boolean }[] = [];
    const refreshed: number[] = [];
    const errors: string[] = [];
    const requestedAfter: number[] = [];
    let watermark = 0;
    let snapshotRequests = 0;
    const encoder = new TextEncoder();
    installGatewayFetch(({ path, url, init }) => {
      if (path === "/api/gateway/health") return apiSuccessResponse({ gateway_id: GATEWAY_ID });
      if (path === "/api/v1/session-catalog/snapshot/events") {
        const id = "navigation";
        let connection!: (typeof connections)[number];
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) {
            connection = { controller, id, cancelled: false };
            connections.push(connection);
          },
          cancel() { connection.cancelled = true; },
        }), { headers: { "Content-Type": "application/x-ndjson" } });
      }
      if (path === "/api/v1/session-catalog/snapshot") {
        snapshotRequests += 1;
        return apiSuccessResponse({ workspace_id: WORKSPACE_ID,
          catalog_revision: 7 + watermark, event_seq_watermark: watermark, generation: 1 });
      }
      if (path === "/api/v1/session-catalog/navigation-events") {
        const after = Number(new URL(url, "http://localhost").searchParams.get("after"));
        requestedAfter.push(after);
        return apiSuccessResponse({ workspace_id: WORKSPACE_ID, event_seq_watermark: watermark,
          items: Array.from({ length: watermark - after }, (_, index) => navigationEvent(after + index + 1)),
          next_cursor: null, has_more: false, cursor_gone: false });
      }
      return undefined;
    });
    async function waitUntil(check: () => boolean): Promise<void> {
      for (let attempt = 0; attempt < 400; attempt += 1) {
        if (check()) return;
        await new Promise(resolve => setTimeout(resolve, 5));
      }
      throw new Error("目录推送未收敛");
    }
    function sendSnapshot(): void {
      const connection = connections[connections.length - 1];
      const frame = JSON.stringify({ type: "event", event: "session_navigation", id: null, data: { workspace_id: WORKSPACE_ID,
        catalog_revision: 7 + watermark, event_seq_watermark: watermark, generation: 1 } }) + "\n";
      connection.controller.enqueue(encoder.encode(frame));
    }
    const runtime = createSessionCatalogOutboxRuntime({ apiPort: API_PORT,
      onError: message => errors.push(message),
      openPersistence: async () => ({ load: async () => [],
        insert: async () => { throw new Error("通知不得生成操作"); },
        applyReceipts: async () => [], delete: async () => {} }),
      adapter: { enqueue: async () => { throw new Error("通知不得入队"); },
        queryStatus: async () => { throw new Error("空outbox不得查询操作"); } },
    });
    try {

      runtime.registerFailureOwner( {
        async refresh(_target, _outbox, revision) { refreshed.push(revision); },
        async waitForProjection() {},
      });
      await runtime.openWorkspace(WORKSPACE_TARGET);
      await waitUntil(() => connections.length === 1);
      sendSnapshot();
      await waitUntil(() => refreshed.length === 1);
      await new Promise(resolve => setTimeout(resolve, 1_100));
      expect(snapshotRequests).toBe(0);
      expect(requestedAfter).toEqual([]);
      expect(connections).toHaveLength(1);
      watermark = 1;
      sendSnapshot();
      await waitUntil(() => refreshed.length === 2);
      connections[0].controller.close();
      watermark = 2;
      await waitUntil(() => connections.length === 2);
      sendSnapshot();
      await waitUntil(() => refreshed.length === 3);
      expect(refreshed).toEqual([7, 8, 9]);
      expect(requestedAfter).toEqual([0, 1]);
      expect(snapshotRequests).toBe(0);
      expect(errors).toEqual([]);
    } finally {
      runtime.dispose();
      await waitUntil(() => connections[connections.length - 1]?.cancelled === true);
    }
  });

  for (const mode of ["乱序重复", "事件缺口", "cursor gone", "分页", "刷新取代", "真实同文案错误"] as const) {
    test(`${mode}只使 confirmed 失效并读取最新 snapshot，不制造目录命令`, async () => {
      const errors: string[] = [];
      const refreshed: number[] = [];
      const requestedAfter: number[] = [];
      let interruptedAt: number | null = null;
      let watermark = 0;
      let ready!: () => void;
      const initialized = new Promise<void>((resolve) => { ready = resolve; });
      let completed!: () => void;
      const reconciled = new Promise<void>((resolve) => { completed = resolve; });
      installGatewayFetch(({ path, url, init }) => {
        if (path === "/api/gateway/health") return apiSuccessResponse({ gateway_id: GATEWAY_ID });
        if (path === "/api/v1/session-catalog/snapshot") return apiSuccessResponse({
          workspace_id: WORKSPACE_ID, catalog_revision: 7 + watermark,
          event_seq_watermark: watermark, generation: 1,
        });
        if (path === "/api/v1/session-catalog/navigation-events") {
          expect(init?.signal?.aborted).toBe(false);
          const query = new URL(url, 'http://localhost').searchParams;
          const after = Number(query.get("after"));
          requestedAfter.push(after);
          const page: SessionCatalogNavigationEventsPage = {
            workspace_id: WORKSPACE_ID, event_seq_watermark: watermark,
            items: [], next_cursor: null, has_more: false, cursor_gone: false,
          };
          if (watermark === 2 && after < 2) {
            if (["乱序重复", "刷新取代", "真实同文案错误"].includes(mode)) page.items = [navigationEvent(2), navigationEvent(1), navigationEvent(1)];
            else if (mode === "事件缺口") page.items = [navigationEvent(2)];
            else if (mode === "cursor gone") page.cursor_gone = true;
            else if (query.get("cursor") === "page-two") page.items = [navigationEvent(2)];
            else { page.items = [navigationEvent(1)]; page.has_more = true; page.next_cursor = "page-two"; }
          }
          return apiSuccessResponse(page);
        }
        return undefined;
      });
      const notifications = navigationNotifications(() => ({ workspace_id: WORKSPACE_ID,
        catalog_revision: 7 + watermark, event_seq_watermark: watermark, generation: 1 }));
      const runtime = createSessionCatalogOutboxRuntime({ apiPort: API_PORT, observeChanges: notifications.observeChanges,
        onError: (message) => errors.push(message),
        openPersistence: async () => ({ load: async () => [],
          insert: async () => { throw new Error("事件消费不得写入 outbox"); },
          applyReceipts: async (key, receipts) => {
            if (receipts.length > 0) throw new Error(`没有 mutation 不得持久合并回执: ${key}`);
            return [];
          },
          delete: async () => { throw new Error("没有 mutation 不得清理 outbox"); } }),
        adapter: {
          enqueue: async () => { throw new Error("事件消费不得重新入队"); },
          queryStatus: async () => { throw new Error("没有本地 operation 不得生成状态查询"); },
        },
      });
      try {

        runtime.registerFailureOwner( {
          async refresh(target, outbox, revision) {
            expect(target).toEqual(WORKSPACE_TARGET);
            expect(outbox.operations).toEqual([]);
            refreshed.push(revision);
            if (revision === 9 && interruptedAt === null && ["刷新取代", "真实同文案错误"].includes(mode)) {
              interruptedAt = requestedAfter.length;
              const message = "会话目录分支刷新已被更新请求取代";
              throw mode === "刷新取代" ? new CatalogReadSupersededError(message) : new Error(message);
            }
            if (revision === 7) ready();
            else if (revision === 9) completed();
          },
          async waitForProjection() {},
        });
        const handle = await runtime.openWorkspace(WORKSPACE_TARGET);
        await notifications.send();
        await initialized;
        watermark = 2;
        await notifications.send();
        if (mode === "真实同文案错误") {
          // 消费失败确实终止旧订阅；显式重开后从未提交的 cursor 恢复。
          await notifications.send();
          expect(refreshed).toEqual([7, 9]);
          pauseWorkspaceObservations([GATEWAY_WORKSPACE_ID])();
        }
        if (interruptedAt !== null) await notifications.send();
        await reconciled;
        const readsAtConfirmation = requestedAfter.length;
        await notifications.send();
        expect(refreshed).toEqual(interruptedAt === null ? [7, 9] : [7, 9, 9]);
        if (interruptedAt !== null) expect(requestedAfter[interruptedAt]).toBe(0);
        expect(requestedAfter).toHaveLength(readsAtConfirmation);
        expect(handle.driver.current().operations).toEqual([]);
        if (mode === "真实同文案错误") {
          expect(errors).toHaveLength(1);
          expect(errors[0]).toContain("会话目录分支刷新已被更新请求取代");
        } else expect(errors).toEqual([]);
      } finally { runtime.dispose(); }
    });
  }
});

describe("navigation 对账中的已打开会话 owner", () => {
  const owner: Session = {
    session_id: "ses_catalog_owner", workspace_id: WORKSPACE_ID,
    resource_identity: "catalog-owner", uri: "backyard://catalog-owner", scope: "workspace",
    title: "已打开 owner", title_source: "user", parent_session_id: null,
    archived_at: undefined,
    created_at: "2026-10-13T00:00:00Z", updated_at: "2026-10-13T00:00:00Z",
  };
  // 已移出子树的会话可能仍保留旧 parent 镜像；owner 404 不能证明它已删除。
  const survivor: Session = {
    ...owner, session_id: "ses_survivor", title: "剩余会话", parent_session_id: owner.session_id,
  };
  const emptyAdapter: SessionCatalogOperationsAdapter = {
    enqueue: async () => { throw new Error("目录对账不得生成 mutation"); },
    queryStatus: async () => { throw new Error("没有本地 operation 不得查询回执"); },
  };
  const emptyPersistence: CatalogOutboxPersistencePort = {
    load: async () => [],
    insert: async () => { throw new Error("目录对账不得持久化 mutation"); },
    applyReceipts: async () => [],
    delete: async () => { throw new Error("目录对账不得删除 outbox"); },
  };

  for (const removedStatus of [404, 409]) test(`同 event watermark 经 owner GET，普通409保留；${removedStatus}删除确认关闭owner`, async () => {
    const key = sessionScopeKey(GATEWAY_WORKSPACE_ID, owner.session_id);
    const mirror = createAppStateMirror({
      ...createSessionHookState({
        workspaceId: GATEWAY_WORKSPACE_ID, currentSession: owner, sessions: [owner, survivor],
      }),
      apiPort: API_PORT,
    });
    let revision = 7;
    let status = 200;
    let deleting = false;
    let listCalls = 0;
    let initialized!: () => void;
    const ready = new Promise<void>((resolve) => { initialized = resolve; });
    let failed!: () => void;
    const pendingError = new Promise<void>((resolve) => { failed = resolve; });
    let completed!: () => void;
    const removed = new Promise<void>((resolve) => { completed = resolve; });
    const errors: string[] = [];
    const fresh = { ...owner, title: "active owner 的完整 DTO", updated_at: "2026-10-13T01:00:00Z" };
    installGatewayFetch(({ path, init }) => {
      if (path === "/api/gateway/health") return apiSuccessResponse({ gateway_id: GATEWAY_ID });
      if (path === "/api/v1/session-catalog/snapshot") return apiSuccessResponse({
        workspace_id: WORKSPACE_ID, catalog_revision: revision, event_seq_watermark: 0, generation: 1,
      });
      if (path === "/api/v1/session-catalog/navigation-events") return apiSuccessResponse({
        workspace_id: WORKSPACE_ID, event_seq_watermark: 0, items: [], next_cursor: null, has_more: false, cursor_gone: false,
      });
      if (path === "/api/v1/sessions") { listCalls += 1; throw new Error("owner失效不能重拉全量列表"); }
      if (path === `/api/v1/sessions/${owner.session_id}`) {
        expect(init?.signal?.aborted).toBe(false);
        if (status === 200) return apiSuccessResponse(fresh);
        const response = deleting && status === 409
          ? new Response(JSON.stringify({ detail: { code: "session_deletion_pending", message: "会话正在删除" } }), { status: 409 })
          : apiErrorResponse(status, status === 409 ? "会话日期目录正在隔离" : "Session not found");
        response.headers.set("X-Request-ID", `request-catalog-owner-${status}`);
        return response;
      }
      return undefined;
    });
    const notifications = navigationNotifications(() => ({ workspace_id: WORKSPACE_ID,
      catalog_revision: revision, event_seq_watermark: 0, generation: 1 }));
    const runtime = createSessionCatalogOutboxRuntime({
      apiPort: API_PORT, observeChanges: notifications.observeChanges,
      openPersistence: async () => emptyPersistence, adapter: emptyAdapter,
      onError(message) { errors.push(message); failed(); },
      async refreshSessionOwner(target, signal) {
        await refreshCurrentSessionCatalogOwner(API_PORT, target, mirror.current, mirror.setState, signal);
        if (revision === 7) initialized();
        if (revision === 9) completed();
      },
    });
    try {

      await runtime.openWorkspace(WORKSPACE_TARGET);
      await notifications.send();
      await ready;
      expect(mirror.current().currentSession).toEqual(fresh);
      expect(mirror.current().sessionsByWorkspace.get(GATEWAY_WORKSPACE_ID)?.[0]).toEqual(fresh);
      status = 409; revision = 8;
      await notifications.send();
      await pendingError;
      expect(mirror.current().currentSession).toEqual(fresh);
      expect(errors.some((message) => message.includes("会话日期目录正在隔离"))).toBe(true);
      expect(errors).toContain(`对账会话目录操作失败 (${GATEWAY_WORKSPACE_ID}): 会话日期目录正在隔离 [request_id=request-catalog-owner-409]`);
      status = removedStatus; deleting = true; revision = 9;
      pauseWorkspaceObservations([GATEWAY_WORKSPACE_ID])();
      await notifications.send();
      await removed;
      expect(mirror.current().currentSession).toBeNull();
      expect(mirror.current().currentSessionWorkspaceId).toBeNull();
      expect(mirror.current().sessions).toEqual([survivor]);
      expect(mirror.current().sessionsByWorkspace.get(GATEWAY_WORKSPACE_ID)).toEqual([survivor]);
      expect(listCalls).toBe(0);
    } finally { runtime.dispose(); }
  });

  test("推送对账在途时不重复订阅失败，后续独立请求仍报告并可恢复", async () => {
    const mirror = createAppStateMirror({
      ...createSessionHookState({ workspaceId: GATEWAY_WORKSPACE_ID, currentSession: owner, sessions: [owner] }),
      apiPort: API_PORT,
    });
    const responses: ReturnType<typeof createDeferredResult<Response>>[] = [];
    const errors: string[] = [];
    const notifications = navigationNotifications(() => ({ workspace_id: WORKSPACE_ID,
      catalog_revision: 7, event_seq_watermark: 0, generation: 1 }));
    installGatewayFetch(({ path }) => {
      if (path === "/api/gateway/health") return apiSuccessResponse({ gateway_id: GATEWAY_ID });
      if (path === "/api/v1/session-catalog/snapshot") return apiSuccessResponse({
        workspace_id: WORKSPACE_ID, catalog_revision: 7, event_seq_watermark: 0, generation: 1,
      });
      if (path === "/api/v1/session-catalog/navigation-events") return apiSuccessResponse({
        workspace_id: WORKSPACE_ID, event_seq_watermark: 0, items: [], next_cursor: null, has_more: false, cursor_gone: false,
      });
      if (path === `/api/v1/sessions/${owner.session_id}`) {
        const response = createDeferredResult<Response>();
        responses.push(response);
        return response.promise;
      }
      return undefined;
    });
    const runtime = createSessionCatalogOutboxRuntime({
      apiPort: API_PORT, observeChanges: notifications.observeChanges,
      openPersistence: async () => emptyPersistence, adapter: emptyAdapter,
      onError: (message) => errors.push(message),
      refreshSessionOwner: (target, signal) => refreshCurrentSessionCatalogOwner(
        API_PORT, target, mirror.current, mirror.setState, signal,
      ),
    });
    try {

      await runtime.openWorkspace(WORKSPACE_TARGET);
      const tick = () => { void notifications.send(); };
      for (const attempt of [1, 2]) {
        tick();
        await flushReactEffects();
        expect(responses).toHaveLength(attempt);
        // 用同一在途 HTTP 跨越多个实际调度回调，不能把一次失败显示为多次。
        for (let index = 0; index < 3; index += 1) tick();
        expect(responses).toHaveLength(attempt);
        const response = apiErrorResponse(409, "session_deletion_pending");
        response.headers.set("X-Request-ID", `request-owner-pending-${attempt}`);
        responses[attempt - 1]!.release(response);
        await flushReactEffects();
        expect(errors).toEqual(Array.from({ length: attempt }, (_, index) =>
          `对账会话目录操作失败 (${GATEWAY_WORKSPACE_ID}): session_deletion_pending [request_id=request-owner-pending-${index + 1}]`));
        expect(mirror.current().currentSession).toEqual(owner);
        pauseWorkspaceObservations([GATEWAY_WORKSPACE_ID])();
      }
      tick();
      await flushReactEffects();
      expect(responses).toHaveLength(3);
      const fresh = { ...owner, title: "新请求已恢复的完整 owner" };
      responses[2]!.release(apiSuccessResponse(fresh));
      await flushReactEffects();
      expect(mirror.current().currentSession).toEqual(fresh);
      expect(errors).toHaveLength(2);
    } finally {
      runtime.dispose();
    }
  });

  for (const changedScope of ["会话", "工作区", "endpoint"] as const) {
    test(`owner GET 迟到404不能重置新${changedScope}scope`, async () => {
      const mirror = createAppStateMirror({
        ...createSessionHookState({ workspaceId: GATEWAY_WORKSPACE_ID, currentSession: owner, sessions: [owner, survivor] }),
        apiPort: API_PORT,
      });
      let started!: () => void;
      const requested = new Promise<void>((resolve) => { started = resolve; });
      let reply!: (response: Response) => void;
      const delayed = new Promise<Response>((resolve) => { reply = resolve; });
      let finished!: () => void;
      const refreshed = new Promise<void>((resolve) => { finished = resolve; });
      installGatewayFetch(({ path }) => {
        if (path === "/api/gateway/health") return apiSuccessResponse({ gateway_id: GATEWAY_ID });
        if (path === "/api/v1/session-catalog/snapshot") return apiSuccessResponse({
          workspace_id: WORKSPACE_ID, catalog_revision: 7, event_seq_watermark: 0, generation: 1,
        });
        if (path === `/api/v1/sessions/${owner.session_id}`) { started(); return delayed; }
        return undefined;
      });
      const errors: string[] = [];
      const notifications = navigationNotifications(() => ({ workspace_id: WORKSPACE_ID,
        catalog_revision: 7, event_seq_watermark: 0, generation: 1 }));
      const runtime = createSessionCatalogOutboxRuntime({
        apiPort: API_PORT, observeChanges: notifications.observeChanges,
        openPersistence: async () => emptyPersistence, adapter: emptyAdapter,
        onError: (message) => errors.push(message),
        async refreshSessionOwner(target, signal) {
          await refreshCurrentSessionCatalogOwner(API_PORT, target, mirror.current, mirror.setState, signal);
          finished();
        },
      });
      try {

        await runtime.openWorkspace(WORKSPACE_TARGET);
        const notification = notifications.send();
        await requested;
        mirror.setState((state) => changedScope === "会话" ? { ...state, currentSession: survivor }
          : changedScope === "工作区" ? { ...state, currentSessionWorkspaceId: "another-workspace" }
          : { ...state, apiPort: API_PORT + 1 });
        const switched = mirror.current();
        reply(apiErrorResponse(404, "Session not found"));
        await refreshed;
        await notification;
        expect(mirror.current()).toBe(switched);
        expect(errors).toEqual([]);
      } finally { runtime.dispose(); }
    });
  }
});

test("共享连接重试耗尽后，会话目录只报告一次且不叠加业务重连", async () => {
  const failure = new RealtimeConnectionExhaustedError("共享连接重试耗尽");
  const stream = spyOn(catalogStreams, "streamSessionCatalogSnapshots").mockRejectedValue(failure);
  const errors: unknown[] = [];
  try {
    await expect(observeSessionCatalogChanges(0, { gateway_id: "gateway-one", workspace_id: "workspace-one" }, {
      signal: new AbortController().signal, onSnapshot: async () => {}, onError: error => { errors.push(error); },
    })).resolves.toBeUndefined();
    expect(stream).toHaveBeenCalledTimes(1);
    expect(errors).toEqual([failure]);
  } finally { stream.mockRestore(); }
});

test("会话目录消费失败保留原错误且不作为断线重试", async () => {
  const failure = new Error("目录快照消费失败");
  const stream = spyOn(catalogStreams, "streamSessionCatalogSnapshots")
    .mockImplementation(async (_port, _target, options) => {
      options.onSnapshot({
        workspace_id: "workspace-one",
        catalog_revision: 1,
        event_seq_watermark: 1,
        generation: 1,
      });
    });
  const errors: unknown[] = [];
  try {
    await expect(observeSessionCatalogChanges(0, { gateway_id: "gateway-one", workspace_id: "workspace-one" }, {
      signal: new AbortController().signal,
      onSnapshot: async () => { throw failure; },
      onError: error => { errors.push(error); },
    })).resolves.toBeUndefined();
    expect(stream).toHaveBeenCalledTimes(1);
    expect(errors).toEqual([failure]);
  } finally { stream.mockRestore(); }
});
