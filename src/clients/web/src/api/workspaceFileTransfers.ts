import { sharedObservation } from "./stream/sharedObservation";
import { sha512 } from "@noble/hashes/sha2.js";
import { defineRealtimeEvent } from "../../../../shared/realtime.js";
import { BULK_FILE_OPERATION_TIMEOUT_MS, requestGatewayContent, requestJson, unwrapApiData, workspaceHeader } from "./http";
import { consumeRealtimeSubscription } from "./stream/realtime";
import { validateSseError } from "../sse/sseRuntimeSchemas";
import type { WorkspaceUploadEntry } from "./workspaceFilesystem";
import { gatewayWorkspaceKey, workspaceOwnerFromKey, workspaceRequestTargetFromKey } from "./workspaceIdentity";
import type { APIResponse, AttachmentRef, WorkspaceFileMutationIntent, WorkspaceFileOperationReceipt } from "../types/backend";
import { browserUuid } from "../utils/browserUuid";

const ROOT = "/api/v1/workspace/files/transfers";
const CLIENT_KEY = "backyard.file-transfer-client";
// 分片与完整性验证沿 Gateway 的 300 秒等待期限，留出前端建连余量。
const LONG_UPLOAD_REQUEST_MS = 330_000;

export function newFileOperationId(): string {
  return `op_${browserUuid().replaceAll("-", "")}`;
}

export function fileTransferClientId(): string {
  const existing = sessionStorage.getItem(CLIENT_KEY);
  if (existing) return existing;
  const id = newFileOperationId();
  sessionStorage.setItem(CLIENT_KEY, id);
  return id;
}

// 与固定 copyparty up2k_chunksize 一致，分片 SHA-512 在普通 HTTP 上也能计算。
function chunkSize(size: number): number {
  let chunk = 1024 * 1024;
  let step = 512 * 1024;
  for (;;) {
    for (const multiplier of [1, 2]) {
      const count = Math.ceil(size / chunk);
      if (count <= 256 || (chunk >= 32 * 1024 * 1024 && count <= 4096)) return chunk;
      chunk += step;
      step *= multiplier;
    }
  }
}

async function uploadManifest(entry: WorkspaceUploadEntry, signal?: AbortSignal) {
  const size = entry.file.size;
  const width = chunkSize(size);
  const hashes: string[] = [];
  for (let offset = 0; offset < size; offset += width) {
    signal?.throwIfAborted();
    const slice = await entry.file.slice(offset, offset + width).arrayBuffer();
    const digest = sha512(new Uint8Array(slice)).subarray(0, 33);
    hashes.push(btoa(String.fromCharCode(...digest)).replaceAll("+", "-").replaceAll("/", "_"));
  }
  return { path: entry.relativePath, size, hashes };
}

function request<T>(port: number, workspace: string, path: string,
  init: RequestInit & { timeoutMs?: number } = {}): Promise<T> {
  return requestJson<APIResponse<T>>(port, ROOT + path, {
    ...init, headers: { ...workspaceHeader(workspace), ...init.headers },
  }).then(unwrapApiData);
}

export interface AttachmentTransferReceipt {
  operation_id: string;
  kind: "attachment";
  state: "receiving" | "paused" | "processing" | "committed" | "rejected" | "cancelled";
  receipt_revision: number;
  queue_seq: number;
  result?: AttachmentRef | null;
  error_code?: string | null;
  error_detail?: string | null;
}

export function isAttachmentTransfer(receipt: { kind: string }): receipt is AttachmentTransferReceipt {
  return receipt.kind === "attachment";
}

type TransferReceipt = WorkspaceFileOperationReceipt | AttachmentTransferReceipt;

export interface FileTransferView {
  receipt: Omit<WorkspaceFileOperationReceipt, "directories" | "snapshots"> | AttachmentTransferReceipt;
  client_id: string;
  directory?: string;
  session_id?: string;
  thread_id?: string;
  files: { path: string; size: number; confirmed: number }[];
  empty_directories: string[];
  pause_requested: boolean;
  resume_after: number | null;
  retry_path: string | null;
  original_paths: string[];
  server_source: string | null;
  summary?: { title: string; entry_count: number; total: number; confirmed: number; confirmed_by_file: number[] };
}

export function getWorkspaceFileTransferDetails(port: number, workspace: string, operationId: string, signal?: AbortSignal) {
  return request<FileTransferView & { intent?: WorkspaceFileMutationIntent }>(port, workspace, `/${operationId}/details`, { signal });
}

export function serverFileSourceOwner(uri: string): string | null {
  const owner = /^backyard:\/\/(gateway_[0-9a-f]{32})\/workspace\/([^/]+)\/resources\/files\/root\/.+$/u.exec(uri);
  return owner ? gatewayWorkspaceKey({ gatewayId: owner[1], workspaceId: owner[2] }) : null;
}

export function startServerFileTransfer(port: number, target: string, source: string,
  clientId: string, intent: WorkspaceFileMutationIntent, resume = false, retryPath?: string | null) {
  const owner = serverFileSourceOwner(source);
  if (!owner) throw new Error("服务器源需要明确的普通工作区文件地址");
  return request<WorkspaceFileOperationReceipt>(port, owner, "/server", {
    method: "POST", timeoutMs: BULK_FILE_OPERATION_TIMEOUT_MS,
    body: JSON.stringify({ intent, source_uri: source, client_id: clientId, target_gateway: workspaceOwnerFromKey(target).gatewayId,
      resume, retry_path: retryPath }),
  });
}

export async function resumeServerFileTransfer(port: number, target: string, id: string, retryPath?: string) {
  const details = await getWorkspaceFileTransferDetails(port, target, id);
  if (!details.server_source || !details.intent) throw new Error("原传输没有服务器源");
  return startServerFileTransfer(port, target, details.server_source, details.client_id, details.intent,
    true, retryPath ?? details.retry_path);
}

function transferView(value: unknown): FileTransferView {
  const event = value as FileTransferView;
  if (!event?.receipt || !Array.isArray(event.files) || !Number.isSafeInteger(event.receipt.receipt_revision)) {
    throw new Error("文件传输事件格式无效");
  }
  return event;
}

type TransferObserver = {
  update: (items: readonly FileTransferView[], snapshot: boolean) => void;
  disconnected?: (error: unknown) => void;
  outsidePage?: (item: FileTransferView) => void;
  error: (error: unknown) => void;
};

const observeTransferPage = sharedObservation<TransferObserver, { items?: readonly FileTransferView[] }>(
  () => ({}), (state, listener) => { if (state.items) listener.update(state.items, true); },
);

export function observeWorkspaceFileTransfers(port: number, workspace: string, observer: TransferObserver): () => void {
  const controller = new AbortController();
  const key = JSON.stringify([port, workspace]);
  void observeTransferPage(key, observer, controller.signal, (signal, current, notify) => {
    const publish = (items: readonly FileTransferView[], snapshot = false) => {
      current.items = items;
      notify(listener => listener.update(items, snapshot));
    };
    let page: FileTransferView[] | undefined;
    let before: number | null = null;
    const changes = new Map<string, FileTransferView>();
    const apply = (event: FileTransferView) => {
      const items = current.items ?? [];
      const prior = items.find(item => item.receipt.operation_id === event.receipt.operation_id);
      if (prior && prior.receipt.receipt_revision >= event.receipt.receipt_revision) return;
      if (before !== null && event.receipt.queue_seq < before) {
        notify(listener => listener.outsidePage?.(event));
        return;
      }
      const next = items.filter(item => item !== prior);
      next.push(event);
      next.sort((left, right) => right.receipt.queue_seq - left.receipt.queue_seq);
      if (next.indexOf(event) < 100) publish(next.slice(0, 100));
      else notify(listener => listener.outsidePage?.(event));
    };
    return consumeRealtimeSubscription(port, () => {
      page = undefined;
      changes.clear();
      return { path: ROOT + "/events", headers: workspaceHeader(workspace) };
    }, {
      signal,
      onDisconnected: error => {
        current.items = undefined;
        notify(listener => listener.disconnected?.(error));
      },
      events: {
        error: defineRealtimeEvent(validateSseError, error => { throw new Error(error.message); }),
        snapshot_begin: defineRealtimeEvent(() => null, () => { page = []; current.items = undefined; changes.clear(); }),
        snapshot_item: defineRealtimeEvent(transferView, item => {
          if (!page || page.length >= 100) throw new Error("文件传输现态超出声明范围");
          page.push(item);
        }),
        snapshot_end: defineRealtimeEvent(value => {
          const boundary = (value as { before?: unknown } | null)?.before;
          if (boundary === null || typeof boundary === "number" && Number.isSafeInteger(boundary) && boundary > 0) return boundary;
          throw new Error("文件传输现态页边界无效");
        }, boundary => {
          if (!page) throw new Error("文件传输现态未建立");
          before = boundary;
          // 页内的更新先合到基线。先发布旧页再补事件会让并发加入的视图看到倒退的回执。
          const latest = new Map(page.map(item => [item.receipt.operation_id, item]));
          page = undefined;
          for (const [id, change] of changes) {
            const prior = latest.get(id);
            if (prior && prior.receipt.receipt_revision >= change.receipt.receipt_revision) continue;
            if (before === null || change.receipt.queue_seq >= before) latest.set(id, change);
          }
          const items = [...latest.values()].sort((a, b) => b.receipt.queue_seq - a.receipt.queue_seq).slice(0, 100);
          publish(items, true);
          const visible = new Set(items.map(item => item.receipt.operation_id));
          for (const [id, change] of changes) {
            if (!visible.has(id)) notify(listener => listener.outsidePage?.(change));
          }
          changes.clear();
        }),
        transfer: defineRealtimeEvent(transferView, event => {
          if (page) {
            const id = event.receipt.operation_id;
            if ((changes.get(id)?.receipt.receipt_revision ?? -1) < event.receipt.receipt_revision) changes.set(id, event);
          } else if (current.items) apply(event);
          else throw new Error("文件传输变化早于现态页");
        }),
      },
    });
  }, { port, target: workspaceRequestTargetFromKey(workspace) }).catch(error => { if (!controller.signal.aborted) observer.error(error); });
  return () => controller.abort();
}

export function controlFileTransfer(port: number, workspace: string, operationId: string, action: "pause" | "cancel") {
  return request<TransferReceipt>(port, workspace, `/${operationId}/${action}`, { method: "POST" });
}

export async function sendWorkspaceUpload(port: number, workspace: string, entries: readonly WorkspaceUploadEntry[],
  intent: WorkspaceFileMutationIntent | { client_operation_id: string }, directoryQuery?: URLSearchParams,
  retryPath?: string): Promise<WorkspaceFileOperationReceipt> {
  const files = [];
  for (const entry of entries) files.push(await uploadManifest(entry));
  const clientId = fileTransferClientId();
  if (directoryQuery) {
    const receipt = await request<WorkspaceFileOperationReceipt>(port, workspace, `?${directoryQuery}`, {
      method: "POST", body: JSON.stringify({ client_id: clientId, files, intent }),
    });
    if (receipt.state !== "receiving" && receipt.state !== "paused") return receipt;
  }
  return sendRecordedUpload<WorkspaceFileOperationReceipt>(port, workspace, intent.client_operation_id, entries, files, clientId,
    { resume: !directoryQuery, retryPath });
}

type UploadManifest = Awaited<ReturnType<typeof uploadManifest>>;

async function sendRecordedUpload<T extends TransferReceipt>(port: number, workspace: string, operationId: string,
  entries: readonly WorkspaceUploadEntry[], files: UploadManifest[], clientId: string,
  { resume, retryPath, signal }: { resume: boolean; retryPath?: string; signal?: AbortSignal }): Promise<T> {
  signal?.throwIfAborted();
  const base = "/" + operationId;
  const { sender: senderToken } = await request<{ sender: string }>(port, workspace, base + "/claim", {
    method: "POST", body: JSON.stringify({ client_id: clientId, files, resume, retry_path: retryPath }),
  });
  const headers = { "X-Backyard-Upload-Sender": senderToken };
  try {
    signal?.throwIfAborted();
    for (const [index, entry] of entries.entries()) {
      const file = files[index];
      const part = base + `/parts/${index}/`;
      const { missing } = await request<{ missing: string[] }>(port, workspace, part + "handshake", {
        method: "POST", headers, signal, timeoutMs: BULK_FILE_OPERATION_TIMEOUT_MS,
      });
      const width = chunkSize(file.size);
      for (const hash of missing) {
        const offset = file.hashes.indexOf(hash) * width;
        if (offset < 0) throw new Error("目标返回了未登记的文件分片");
        const { confirmed: confirmedChunkHash } = await requestGatewayContent(port, ROOT + part + "chunk", {
          method: "POST", headers: { ...workspaceHeader(workspace), ...headers,
            "Content-Type": "application/octet-stream", "X-Backyard-Upload-Hash": hash },
          body: entry.file.slice(offset, offset + width), signal, timeoutMs: LONG_UPLOAD_REQUEST_MS,
        }, async response => unwrapApiData(await response.json() as APIResponse<{ confirmed: string }>));
        if (confirmedChunkHash !== hash) throw new Error("目标没有确认本次发送的分片");
      }
    }
    return await request<T>(port, workspace, base + "/complete", {
      method: "POST", headers, signal, timeoutMs: LONG_UPLOAD_REQUEST_MS,
    });
  } catch (error) {
    // 退出发送循环后才确认停止。若完成回执在途中丢失，沿用 owner 已记录的发布状态。
    const stopped = await request<T>(port, workspace, base + "/source-stopped", {
      method: "POST", headers,
    }).catch(() => null);
    if (stopped && stopped.state !== "receiving" && (stopped.state !== "paused" || stopped.error_detail == null)) return stopped;
    throw error;
  }
}

export async function getAttachmentTransfer(port: number, workspace: string, operationId: string, resultKey: string, signal?: AbortSignal) {
  const receipt = await request<AttachmentTransferReceipt>(port, workspace, `/${operationId}`, {
    signal, headers: { "X-Backyard-Attachment-Result-Key": resultKey },
  });
  if (!receipt.result) return receipt;
  const { data_url: _wireInlineBytes, ...result } = receipt.result;
  return { ...receipt, result };
}

export async function sendAttachmentTransfer(port: number, workspace: string, operationId: string, file: File,
  target: { sessionId: string; threadId: string; resultKey: string } | undefined, signal?: AbortSignal, beforeWrite?: () => void) {
  const entry = { file, name: file.name, relativePath: file.name };
  const manifest = await uploadManifest(entry, signal);
  beforeWrite?.();
  const clientId = fileTransferClientId();
  if (target) {
    const receipt = await request<AttachmentTransferReceipt>(port, workspace, "/attachments", {
      method: "POST", body: JSON.stringify({ operation_id: operationId, client_id: clientId, file: manifest,
        content_type: file.type || "application/octet-stream", result_key: target.resultKey, session_id: target.sessionId, thread_id: target.threadId }),
    });
    if (receipt.state !== "receiving" && receipt.state !== "paused") return receipt;
  }
  return sendRecordedUpload<AttachmentTransferReceipt>(port, workspace, operationId, [entry],
    [manifest], clientId, { resume: !target, signal });
}

export function transferWorkspaceFileToDraft(port: number, workspace: string, operationId: string,
  target: { sessionId: string; threadId: string; resultKey: string; source: string; name: string; contentType?: string | null }) {
  return request<AttachmentTransferReceipt>(port, workspace, "/attachments/from-file", {
    method: "POST", timeoutMs: BULK_FILE_OPERATION_TIMEOUT_MS,
    body: JSON.stringify({ operation_id: operationId, client_id: fileTransferClientId(), result_key: target.resultKey,
      session_id: target.sessionId, thread_id: target.threadId, source: target.source,
      name: target.name, content_type: target.contentType }),
  });
}
