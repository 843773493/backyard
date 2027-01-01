import {
  copyWorkspaceFileEntry,
  createWorkspaceFileEntry,
  getWorkspaceFileOperations,
  pasteWorkspaceFileEntries,
  relocateWorkspaceFileEntry,
  uploadWorkspaceFileEntries,
} from "../../api/workspaceFilesystem";
import { HttpRequestError } from "../../api/http";
import { streamWorkspaceFileEvents } from "../../api/stream/workspaceFileEvents";
import { gatewayWorkspaceKey, workspaceRequestKey } from "../../api/workspaceIdentity";
import type { WorkspaceFileOperationReceipt } from "../../types/backend";
import type { StoredFileIntent, WorkspaceFileIntentStore } from "./intentStore";
import { NAVIGATION_MUTATION_TERMINAL_STATES } from "../../api/session/sessionCatalogOperations";

/** 服务明确拒绝且原 ID 查无记录；调用方可以安全释放本地意图。 */
export class WorkspaceFileIntentRejectedError extends AggregateError {
  constructor(sendError: unknown, queryError: unknown) {
    super([sendError, queryError], "文件操作未受理，原 operation ID 查无记录");
    this.name = "WorkspaceFileIntentRejectedError";
  }
}

async function queryWorkspaceFileReceipt(port: number, record: StoredFileIntent, operationId: string,
  workspaceId: string, signal?: AbortSignal): Promise<WorkspaceFileOperationReceipt> {
  signal?.throwIfAborted();
  const status = await getWorkspaceFileOperations(port, [operationId],
    workspaceId, record.scope.workspaceId, signal);
  signal?.throwIfAborted();
  if (status.worker_state === "failed") throw new Error(`文件 worker 已停止: ${status.worker_error}`);
  const receipt = status.operations.find(value => value.operation_id === operationId);
  if (!receipt) throw new Error("原文件操作查询缺少对应回执，保留本地 intent");
  return receipt;
}

async function findWorkspaceFileReceipt(port: number, record: StoredFileIntent,
  workspaceId: string, signal?: AbortSignal): Promise<WorkspaceFileOperationReceipt | undefined> {
  try {
    return await queryWorkspaceFileReceipt(port, record, record.intent.client_operation_id, workspaceId, signal);
  } catch (error) {
    signal?.throwIfAborted();
    if (!(error instanceof HttpRequestError) || error.status !== 404) throw error;
  }
}

async function sendWorkspaceFileIntent(port: number, record: StoredFileIntent,
  workspaceId: string, signal?: AbortSignal): Promise<WorkspaceFileOperationReceipt> {
  signal?.throwIfAborted();
  try {
    const command = record.command;
    switch (command.kind) {
      case "create":
        return await createWorkspaceFileEntry(port, record.directoryPath,
          { name: command.name, kind: command.entryKind, intent: record.intent }, workspaceId);
      case "copy":
        return await copyWorkspaceFileEntry(port, record.directoryPath,
          { source_path: command.sourcePath, source_scope: command.sourceScope, name: command.name,
            expected_source_version: command.sourceVersion, intent: record.intent }, workspaceId);
      case "paste":
        return await pasteWorkspaceFileEntries(port, record.directoryPath,
          { source_paths: command.sourcePaths, intent: record.intent }, workspaceId);
      case "delete":
      case "move":
        return await relocateWorkspaceFileEntry(port, record.directoryPath, {
          kind: command.kind, source_path: command.sourcePath, expected_source_version: command.sourceVersion,
          ...(command.kind === "move" ? { name: command.name } : {}), intent: record.intent,
        }, workspaceId, signal);
      case "upload":
        return await uploadWorkspaceFileEntries(port, record.directoryPath,
          command.entries, record.intent, workspaceId);
    }
  } catch (sendError) {
    signal?.throwIfAborted();
    try {
      return await queryWorkspaceFileReceipt(port, record, record.intent.client_operation_id, workspaceId, signal);
    } catch (queryError) {
      signal?.throwIfAborted();
      if (sendError instanceof HttpRequestError && sendError.status >= 400 && sendError.status < 500
        && queryError instanceof HttpRequestError && queryError.status === 404) {
        throw new WorkspaceFileIntentRejectedError(sendError, queryError);
      }
      throw new AggregateError([sendError, queryError], "文件操作受理结果未知，保留原意图等待核实");
    }
  }
}

export function isWorkspaceFileOperationTerminal(receipt: WorkspaceFileOperationReceipt): boolean {
  return receipt.state !== "receiving" && receipt.state !== "paused"
    && NAVIGATION_MUTATION_TERMINAL_STATES.includes(receipt.state);
}

async function observeReceipt(
  port: number, record: StoredFileIntent, operationId: string, workspaceId: string,
  readInitial: (signal: AbortSignal) => Promise<WorkspaceFileOperationReceipt>,
  onReceipt?: (receipt: WorkspaceFileOperationReceipt) => Promise<void>,
  signal?: AbortSignal,
): Promise<WorkspaceFileOperationReceipt> {
  const lifetime = new AbortController();
  const active = signal ? AbortSignal.any([signal, lifetime.signal]) : lifetime.signal;
  active.throwIfAborted();
  const result = Promise.withResolvers<WorkspaceFileOperationReceipt>();
  const abort = () => result.reject(active.reason);
  active.addEventListener("abort", abort, { once: true });
  let source: AbortController | undefined;
  let running = false;
  let dirty = false;
  let initial = true;
  let revision = 0;

  async function refresh() {
    dirty = true;
    if (running || !source) return;
    running = true;
    try {
      while (dirty && source && !active.aborted) {
        dirty = false;
        const binding: AbortController = source;
        const first: boolean = initial;
        initial = false;
        // 首读可能受理原意图。旧连接失效后忽略它的结果，新连接只按原 ID 补查。
        const receipt = await (first
          ? readInitial(active)
          : queryWorkspaceFileReceipt(port, record, operationId, workspaceId, binding.signal)
        ).catch(error => {
          if (!binding.signal.aborted) throw error;
        });
        if (!receipt || binding !== source || active.aborted || receipt.receipt_revision <= revision) continue;
        revision = receipt.receipt_revision;
        await onReceipt?.(receipt);
        if (isWorkspaceFileOperationTerminal(receipt)) {
          result.resolve(receipt);
          return;
        }
      }
    } catch (error) {
      result.reject(error);
    } finally {
      running = false;
    }
  }

  const stream = streamWorkspaceFileEvents(port, [], {
    workspaceId,
    operations: { ids: [operationId], workspaceId: record.scope.workspaceId },
    signal: active,
    onReady: () => {
      source?.abort();
      source = new AbortController();
      void refresh();
    },
    onDisconnected: () => { source?.abort(); source = undefined; },
    onBatch: batch => {
      if (batch.overflow || batch.operation_ids.includes(operationId)) void refresh();
    },
  });
  void stream.then(() => result.reject(new Error("文件操作观察在原回执结算前结束")), result.reject);
  try {
    return await result.promise;
  } finally {
    active.removeEventListener("abort", abort);
    source?.abort();
    lifetime.abort();
  }
}

export async function waitForWorkspaceFileOperation(port: number, record: StoredFileIntent,
  store: WorkspaceFileIntentStore, onReceipt?: (receipt: WorkspaceFileOperationReceipt) => void,
  signal?: AbortSignal, workspaceId = gatewayWorkspaceKey(record.scope), observeOnly = false): Promise<WorkspaceFileOperationReceipt> {
  if (record.gatewayConnectionId) workspaceId = workspaceRequestKey({ ...record.scope, gatewayConnectionId: record.gatewayConnectionId });
  const operationId = record.intent.client_operation_id;
  const recoverOrSend = async (active: AbortSignal) => {
    // 后台已受理的操作由自己的回执结算，无需重新执行前序。
    if (observeOnly) return queryWorkspaceFileReceipt(port, record, operationId, workspaceId, active);
    const receipt = await findWorkspaceFileReceipt(port, record, workspaceId, active);
    if (receipt) return receipt;
    if (record.intent.depends_on.length) {
      const pending = await store.load(record.scope);
      for (const dependency of record.intent.depends_on) {
        active.throwIfAborted();
        const previous = pending.find(value => value.intent.client_operation_id === dependency);
        const related = previous
          ? await waitForWorkspaceFileOperation(port, previous, store, undefined, active, workspaceId)
          : await observeReceipt(port, record, dependency, workspaceId,
            signal => queryWorkspaceFileReceipt(port, record, dependency, workspaceId, signal), undefined, active);
        if (related.state !== "committed") throw new Error(`前序文件操作未提交，后继保持等待: ${related.error_detail ?? related.state}`);
      }
    }
    return sendWorkspaceFileIntent(port, record, workspaceId, active);
  };
  return observeReceipt(port, record, operationId, workspaceId, active => {
    // 两棵树或两个同源窗口会被同一条 IndexedDB 通知唤醒。只串行首查与受理，
    // 后到者在锁内按原 ID 查到回执后，各自继续观察，不占用锁等待文件完成。
    const locks = globalThis.navigator?.locks;
    if (!locks || observeOnly) return recoverOrSend(active);
    return locks.request("backyard.files." + operationId, { signal: active }, () => recoverOrSend(active));
  }, async receipt => {
    await store.accept(record, receipt);
    onReceipt?.(receipt);
  }, signal);
}
