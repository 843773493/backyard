import { useCallback, useEffect, useRef, useState } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import {
  getWorkspace,
  getWorkspaceFileRoots,
  getWorkspaceFileOperations,
  getWorkspaceFiles,
  resolveWorkspaceFileReferences,
  uploadWorkspaceFileEntries,
} from "../../../api";
import { workspaceRequestTargetFromKey, workspaceOwnerFromKey } from "../../../api/workspaceIdentity";
import { fileTransferClientId, newFileOperationId, startServerFileTransfer } from "../../../api/workspaceFileTransfers";
import type { WorkspaceUploadEntry } from "../../../api/workspaceFilesystem";
import { isWorkspaceFileOperationTerminal, waitForWorkspaceFileOperation, WorkspaceFileIntentRejectedError } from "../../../state/workspaceFiles/dispatcher";
import type { WorkspaceDirectoryKey, WorkspaceDirectoryRevision, WorkspaceFileList, WorkspaceFileOperationReceipt } from "../../../types/backend";
import {
  observeWorkspaceFileIntents,
  openWorkspaceFileIntentStore,
  type FileIntentCommand,
  type StoredFileIntent,
  type FileIntentScope,
  type WorkspaceFileIntentStore,
} from "../../../state/workspaceFiles/intentStore";
import { errorMessage, isErrorReported } from "../../../utils/errorMessage";

interface FileOperationOptions {
  port: number;
  workspaceId: string | null;
  reconcileDirectories: (directories: readonly WorkspaceDirectoryRevision[], forcePath?: string) => Promise<void>;
  acceptSnapshots: (snapshots: readonly WorkspaceFileList[], forcePath?: string) => void;
  directoryVersion: (path: string) => { key: WorkspaceDirectoryKey; revision: number } | null;
  onStatusChange: (message: string) => void;
  onError: (message: string) => void;
  onCommitted: (directoryPath: string) => void;
}

interface Driver {
  scope: FileIntentScope;
  store: WorkspaceFileIntentStore;
}

export interface PendingFileCreation {
  operationId: string;
  clientRef: string;
  directoryPath: string;
  name: string;
  state: string;
}

/** 四入口共享一个恢复循环；只派发 IndexedDB 已冻结的原请求。 */
export function useWorkspaceFileOperations(options: FileOperationOptions) {
  const { port, workspaceId } = options;
  const callbacks = useRef(options);
  callbacks.current = options;
  const [pendingCreations, setPendingCreations] = useState<PendingFileCreation[]>([]);
  const driver = useRef<Promise<Driver> | null>(null);
  const generation = useRef(0);
  const scanAgain = useRef(false);
  const waiting = useRef(new Map<string, PromiseWithResolvers<WorkspaceFileOperationReceipt> & { record: StoredFileIntent; accepted?: () => void }>());
  const pumpController = useRef<AbortController | null>(null);

  const open = useCallback(async (): Promise<Driver> => {
    if (!workspaceId) throw new Error(t("fileTree.operation.requiresWorkspace"));
    if (!driver.current) {
      driver.current = (async () => {
        const [backendWorkspace, fileRoots, store] = await Promise.all([
          getWorkspace(port, workspaceId), getWorkspaceFileRoots(port, workspaceId),
          openWorkspaceFileIntentStore(),
        ]);
        const owner = workspaceOwnerFromKey(workspaceId);
        if (backendWorkspace.workspace_id !== owner.workspaceId || !fileRoots.workspace_uri) {
          throw new Error(t("fileTree.operation.missingOwner"));
        }
        return { store, scope: { ...owner, workspaceRoot: fileRoots.workspace_uri, actor: "local" } };
      })();
      const opening = driver.current;
      void opening.catch(() => { if (driver.current === opening) driver.current = null; });
    }
    return await driver.current;
  }, [port, workspaceId]);

  const run = useCallback(async () => {
    if (!workspaceId) return;
    scanAgain.current = true;
    if (pumpController.current) return;
    const epoch = generation.current;
    const controller = new AbortController();
    pumpController.current = controller;
    const current = () => epoch === generation.current;
    try {
      while (current() && scanAgain.current) {
        scanAgain.current = false;
        const owner = workspaceOwnerFromKey(workspaceId);
        const store = await openWorkspaceFileIntentStore();
        const observers = new Map(waiting.current);
        const pending = await store.loadForWorkspace(owner);
        if (!current()) return;
        if (pending.length === 0 && !observers.size) { setPendingCreations([]); continue; }
        const target = await open();
        if (!current()) return;
        const records = await target.store.load(target.scope);
        if (!current()) return;
        if (pending.some(record => record.scope.workspaceRoot !== target.scope.workspaceRoot)) {
          callbacks.current.onError(t("fileTree.operation.pendingOldOwner"));
        }
        // 另一窗口可能已经结清并移除意图。本窗口只补查原 ID，不重新发起。
        const observedOnly = new Set<string>();
        for (const [id, { record }] of observers) {
          if (records.some(item => item.intent.client_operation_id === id)) continue;
          observedOnly.add(id);
          records.push(record);
        }
        const updatePending = () => {
          if (!current()) return;
          setPendingCreations(records.flatMap(record => record.command.kind === "create"
            && record.command.entryKind === "directory" ? [{
                operationId: record.intent.client_operation_id, clientRef: record.intent.client_ref ?? "",
                directoryPath: record.directoryPath, name: record.command.name,
                state: record.receipt?.state ?? "pending_local",
              }] : []));
        };
        updatePending();
        const blocked = new Set<string>();
        for (const record of records) {
          if (!current()) return;
          const id = record.intent.client_operation_id;
          const waiter = waiting.current.get(id);
          if (record.intent.depends_on.some(id => blocked.has(id))) {
            blocked.add(id);
            waiter?.reject(new Error(t("tree.dependency")));
            continue;
          }
          try {
            const receipt = await waitForWorkspaceFileOperation(port, record, target.store, value => {
              record.receipt = value;
              updatePending();
              if (current() && !isWorkspaceFileOperationTerminal(value)) {
                waiter?.accepted?.();
                callbacks.current.onStatusChange(t("fileTree.operation.accepted", value.state === "queued"
                  ? t("fileTree.operation.queued") : t("fileTree.operation.running")));
              }
            }, controller.signal, workspaceId, observedOnly.has(id));
            if (!current()) return;
            callbacks.current.acceptSnapshots(receipt.snapshots, record.directoryPath);
            if (receipt.state === "committed") {
              await callbacks.current.reconcileDirectories(receipt.directories, record.directoryPath);
            } else {
              blocked.add(record.intent.client_operation_id);
              await callbacks.current.reconcileDirectories(receipt.directories);
              await callbacks.current.reconcileDirectories([], record.directoryPath);
            }
            if (!current()) return;
            if (!observedOnly.has(id)) await target.store.remove(record);
            waiter?.resolve(receipt);
            if (receipt.state === "committed") {
              callbacks.current.onCommitted(record.directoryPath);
              callbacks.current.onStatusChange(t("fileTree.operation.completed"));
            } else if (!waiter) {
              callbacks.current.onError(t("fileTree.operation.failed", receipt.effect, receipt.error_detail ?? receipt.state));
            }
          } catch (error) {
            waiter?.reject(error);
            blocked.add(id);
            if (error instanceof WorkspaceFileIntentRejectedError && current()) {
              await callbacks.current.reconcileDirectories([], record.directoryPath);
              if (current()) await target.store.remove(record);
            }
            if (current() && !waiter) callbacks.current.onError(errorMessage(error));
          }
        }
      }
    } catch (error) {
      if (current()) for (const waiter of waiting.current.values()) waiter.reject(error);
      throw error;
    } finally {
      // 同步释放读循环的所有权，保证结清之后到达的通知能登记下一轮。
      if (pumpController.current === controller) pumpController.current = null;
    }
  }, [open, port, workspaceId]);

  useEffect(() => {
    pumpController.current?.abort();
    generation.current += 1;
    driver.current = null;
    pumpController.current = null;
    setPendingCreations([]);
    if (!workspaceId || typeof indexedDB === "undefined") return;
    const wake = () => {
      const epoch = generation.current;
      void run().catch(error => {
        if (epoch === generation.current && !isErrorReported(error)) callbacks.current.onError(errorMessage(error));
      });
    };
    const release = observeWorkspaceFileIntents(workspaceOwnerFromKey(workspaceId), wake);
    wake();
    return () => {
      release();
      generation.current += 1;
      pumpController.current?.abort();
      for (const waiter of waiting.current.values()) waiter.reject(new Error(t("tree.changed")));
      waiting.current.clear();
    };
  }, [run, workspaceId]);

  const submit = useCallback(async (directoryPath: string, command: FileIntentCommand
    | { kind: "upload"; entries: WorkspaceUploadEntry[] } | { kind: "serverTransfer"; source: string },
    createdByOperationId?: string, accepted?: () => void, saved?: (id: string) => void): Promise<WorkspaceFileOperationReceipt | undefined> => {
    if (!workspaceId) throw new Error(t("fileTree.operation.requiresWorkspace"));
    const epoch = generation.current;
    const target = await open();
    if (epoch !== generation.current) return;
    let directoryKey;
    let revision: number | null = null;
    if (createdByOperationId) {
      const original = (await target.store.load(target.scope))
        .find((value) => value.intent.client_operation_id === createdByOperationId);
      if (!original || original.command.kind !== "create" || original.command.entryKind !== "directory") {
        throw new Error(t("fileTree.operation.pendingParentMissing"));
      }
      const accepted = original.receipt ?? (await getWorkspaceFileOperations(port, [createdByOperationId], workspaceId, target.scope.workspaceId)).operations[0];
      if (!accepted || accepted.operation_id !== createdByOperationId || !accepted.created_path) {
        throw new Error(t("fileTree.operation.pendingParentNotAccepted"));
      }
      directoryKey = { ...original.intent.directory_key, path: accepted.created_path };
    } else {
      const cached = callbacks.current.directoryVersion(directoryPath);
      if (cached) { directoryKey = cached.key; revision = cached.revision; }
      else {
        const snapshot = await getWorkspaceFiles(port, directoryPath, workspaceId);
        directoryKey = snapshot.directory_key;
        revision = snapshot.directory_revision;
      }
    }
    if (epoch !== generation.current) return;
    if (command.kind === "copy" && !command.sourceVersion) {
      const [sourcePath] = await resolveWorkspaceFileReferences(port, [command.sourcePath], workspaceId);
      command = { ...command, sourcePath };
    } else if (command.kind === "paste") {
      command = { ...command, sourcePaths: await resolveWorkspaceFileReferences(port, command.sourcePaths, workspaceId) };
    }
    if (epoch !== generation.current) return;
    if (command.kind === "upload" || command.kind === "serverTransfer") {
      const intent = {
        client_operation_id: newFileOperationId(),
        client_sequence: 1,
        directory_key: directoryKey,
        expected_directory_revision: revision,
        created_by_operation_id: createdByOperationId ?? null,
        directory_revision_from_operation_id: createdByOperationId ?? null,
        depends_on: createdByOperationId ? [createdByOperationId] : [],
        relative_child_path: "",
      };
      const workspace = workspaceId;
      const receipt = command.kind === "upload"
        ? await uploadWorkspaceFileEntries(port, directoryKey.path, command.entries, intent, workspace)
        : await startServerFileTransfer(port, workspace, command.source, fileTransferClientId(), intent);
      if (epoch === generation.current) {
        if (receipt.state === "queued" && command.kind === "upload") callbacks.current.onStatusChange(t("fileTree.transfer.received"));
        if (command.kind === "serverTransfer") callbacks.current.onStatusChange(t("fileTree.transfer.accepted"));
      }
      return;
    }
    const stored = await target.store.insert({ scope: target.scope, directoryPath: directoryKey.path, directoryKey,
      directoryRevision: revision, command, createdByOperationId, gatewayConnectionId: workspaceRequestTargetFromKey(workspaceId).gateway_connection_id });
    if (epoch !== generation.current) return;
    callbacks.current.onStatusChange(t("fileTree.operation.savedWaitingAcceptance"));
    if ("sourceVersion" in command && command.sourceVersion) {
      // insert 的通知只唤醒原派发循环，在它异步加载 IndexedDB 前登记本窗口的观察。
      const id = stored.intent.client_operation_id;
      const waiter = Promise.withResolvers<WorkspaceFileOperationReceipt>();
      waiting.current.set(id, { ...waiter, record: stored, accepted });
      saved?.(id);
      try { return await waiter.promise; }
      finally { waiting.current.delete(id); }
    }
  }, [open, port, workspaceId]);

  return { submit, pendingCreations };
}
