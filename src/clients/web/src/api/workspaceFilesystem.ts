import type { WorkspaceFilePlacement, WorkspaceFilePlacementPreview, WorkspaceFileReferencesDTO, WorkspaceFileReferenceTargetDTO, WorkspaceFileRelocationRequest, WorkspaceFileRootsDTO } from "@backyard/protocol/json/workspace/v2/public";
import type {
  APIResponse,
  FileTreeShortcut,
  FileTreeShortcutRequest,
  SessionFileTreeSettings,
  WorkspaceFileContent,
  WorkspaceFileCopyRequest,
  WorkspaceFileCreateRequest,
  WorkspaceFileList,
  WorkspaceFileMutationIntent,
  WorkspaceFileOperationReceipt,
  WorkspaceFileOperationStatus,
  WorkspaceFilePasteRequest,
  WorkspaceFileReveal,
  WorkspaceFileUpdateRequest,
} from "../types/backend";
import {
  BULK_FILE_OPERATION_TIMEOUT_MS,
  DEFAULT_API_REQUEST_TIMEOUT_MS,
  onGatewayTokenInvalidated,
  requestGatewayResponse,
  requestJson,
  unwrapApiData,
  workspaceHeader,
} from "./http";
import { sendWorkspaceUpload } from "./workspaceFileTransfers";
import { gatewayWorkspaceKey, type GatewayWorkspaceRequestTarget, type WorkspaceRequestSelection } from "./workspaceIdentity";
import { awaitWithAbort } from "../utils/abortable";


/**
 * 工作区文件传输和文件粘贴入口的批量上限。
 * 超出时 FastAPI 返回 422 且 detail 是英文 Pydantic 校验原文，用户无法据此判断
 * 是文件数量问题，因此必须在发请求前拦住并给出可执行的中文提示。
 */
const FILE_BATCH_LIMIT = 100;

function assertBatchWithinLimit(count: number, action: string): void {
  if (count > FILE_BATCH_LIMIT) {
    throw new Error(`${action}一次最多 ${FILE_BATCH_LIMIT} 项，当前 ${count} 项，请分批操作`);
  }
}

export interface WorkspaceFileLocation {
  path: string;
  scope: "workspace" | "filesystem";
}

// 原生路径只作为输入原样交给固定目标；URI 的完整解析归后端唯一 grammar。
export function decodeFileTreePath(path: string): WorkspaceFileLocation {
  const scope = path.startsWith("backyard://workspace/") ? "workspace"
    : path.startsWith("backyard://gateway/") || path.startsWith("/") || /^[A-Za-z]:[\\/]/.test(path) ? "filesystem" : "workspace";
  return { path, scope };
}

/**
 * decodeFileTreePath 与 path/scope 查询参数的唯一组合实现。
 * 多个文件接口此前各写一遍同样的两行，收敛后调用点只保留一行。
 */
function fileTreeLocationQuery(path: string): {
  location: WorkspaceFileLocation;
  query: URLSearchParams;
} {
  const location = decodeFileTreePath(path);
  return {
    location,
    query: new URLSearchParams({ path: location.path, scope: location.scope }),
  };
}

function validateWorkspaceFileList(
  workspaceFileList: WorkspaceFileList,
): WorkspaceFileList {
  // 后端 WorkspaceFileListDTO.items 是 default_factory=list，序列化必为数组；
  // 非数组即契约被破坏，不得静默收敛成空列表把损坏伪装成合法结果。
  if (!Array.isArray(workspaceFileList.items)) {
    throw new Error("工作区文件列表响应 items 必须是数组");
  }
  const directoryKey = workspaceFileList.directory_key;
  if (!directoryKey || typeof directoryKey.workspace_id !== "string" || !directoryKey.workspace_id
    || typeof directoryKey.root !== "string" || !directoryKey.root
    || typeof directoryKey.path !== "string" || directoryKey.path !== workspaceFileList.path
    || !Number.isSafeInteger(workspaceFileList.directory_revision)
    || workspaceFileList.directory_revision < 1) {
    throw new Error("工作区文件列表响应缺少配对的目录键和 revision");
  }
  if (!workspaceFileList.path.startsWith("backyard://")
    || !directoryKey.root.startsWith("backyard://")
    || workspaceFileList.items.some((node) => !node.path.startsWith("backyard://"))) {
    throw new Error("文件列表响应必须使用资源 URI");
  }
  return workspaceFileList;
}

export async function getWorkspaceFiles(
  port: number,
  path = "",
  workspaceId?: string | null,
  signal?: AbortSignal,
  options: { cursor?: string | null; complete?: boolean } = {},
): Promise<WorkspaceFileList> {
  const location = decodeFileTreePath(path);
  const query = new URLSearchParams();
  if (location.path) query.set("path", location.path);
  query.set("scope", location.scope);
  if (options.cursor) query.set("cursor", options.cursor);
  if (options.complete) query.set("complete", "true");
  const suffix = query.toString();
  const workspaceFileList = unwrapApiData(await requestJson<APIResponse<WorkspaceFileList>>(
    port,
    `/api/v1/workspace/files${suffix ? `?${suffix}` : ""}`,
    {
      headers: workspaceHeader(workspaceId),
      signal,
      timeoutMs: DEFAULT_API_REQUEST_TIMEOUT_MS,
    },
  ));
  return validateWorkspaceFileList(workspaceFileList);
}

export async function createWorkspaceFileEntry(
  port: number,
  directoryPath: string,
  payload: WorkspaceFileCreateRequest,
  workspaceId?: string | null,
): Promise<WorkspaceFileOperationReceipt> {
  const { query } = fileTreeLocationQuery(directoryPath);
  return unwrapApiData(await requestJson<APIResponse<WorkspaceFileOperationReceipt>>(
    port,
    `/api/v1/workspace/files/entries?${query.toString()}`,
    {
      method: "POST",
      headers: workspaceHeader(workspaceId),
      body: JSON.stringify(payload),
    },
  ));
}

export async function pasteWorkspaceFileEntries(
  port: number,
  directoryPath: string,
  payload: WorkspaceFilePasteRequest,
  workspaceId?: string | null,
): Promise<WorkspaceFileOperationReceipt> {
  assertBatchWithinLimit(payload.source_paths.length, "粘贴");
  const { query } = fileTreeLocationQuery(directoryPath);
  return unwrapApiData(await requestJson<APIResponse<WorkspaceFileOperationReceipt>>(
    port,
    `/api/v1/workspace/files/paste?${query.toString()}`,
    {
      method: "POST",
      headers: workspaceHeader(workspaceId),
      timeoutMs: BULK_FILE_OPERATION_TIMEOUT_MS,
      body: JSON.stringify(payload),
    },
  ));
}

export async function previewWorkspaceFilePlacements(
  port: number, workspaceId: string, items: WorkspaceFilePlacement[], signal?: AbortSignal,
): Promise<WorkspaceFilePlacementPreview["items"]> {
  assertBatchWithinLimit(items.length, "整理文件");
  const result = unwrapApiData(await requestJson<APIResponse<WorkspaceFilePlacementPreview>>(
    port, "/api/v1/workspace/files/placements/preview", {
      method: "POST", headers: workspaceHeader(workspaceId), body: JSON.stringify({ items }),
      timeoutMs: BULK_FILE_OPERATION_TIMEOUT_MS, signal,
    },
  ));
  if (items.length !== result.items.length || items.some((item, index) =>
    result.items[index].source_path !== item.source_path || !result.items[index].source_version)) {
    throw new Error("文件预检与原始来源不一致");
  }
  return result.items;
}

export async function copyWorkspaceFileEntry(
  port: number,
  directoryPath: string,
  payload: WorkspaceFileCopyRequest,
  workspaceId?: string | null,
): Promise<WorkspaceFileOperationReceipt> {
  const { query } = fileTreeLocationQuery(directoryPath);
  return unwrapApiData(await requestJson<APIResponse<WorkspaceFileOperationReceipt>>(
    port,
    `/api/v1/workspace/files/copy?${query.toString()}`,
    {
      method: "POST",
      headers: workspaceHeader(workspaceId),
      timeoutMs: BULK_FILE_OPERATION_TIMEOUT_MS,
      body: JSON.stringify(payload),
    },
  ));
}

export async function relocateWorkspaceFileEntry(
  port: number,
  directoryPath: string,
  payload: Omit<WorkspaceFileRelocationRequest, "intent"> & { intent: WorkspaceFileMutationIntent },
  workspaceId?: string | null,
  signal?: AbortSignal,
): Promise<WorkspaceFileOperationReceipt> {
  const { query } = fileTreeLocationQuery(directoryPath);
  return unwrapApiData(await requestJson<APIResponse<WorkspaceFileOperationReceipt>>(
    port,
    `/api/v1/workspace/files/relocations?${query.toString()}`,
    { method: "POST", headers: workspaceHeader(workspaceId), body: JSON.stringify(payload),
      timeoutMs: BULK_FILE_OPERATION_TIMEOUT_MS, signal },
  ));
}

export interface WorkspaceUploadEntry {
  file: Blob;
  name: string;
  relativePath: string;
}

export async function uploadWorkspaceFileEntries(
  port: number,
  directoryPath: string,
  files: readonly WorkspaceUploadEntry[],
  intent: WorkspaceFileMutationIntent,
  workspaceId?: string | null,
): Promise<WorkspaceFileOperationReceipt> {
  if (files.length === 0) {
    throw new Error("没有需要上传的本地文件");
  }
  assertBatchWithinLimit(files.length, "上传");
  const { query } = fileTreeLocationQuery(directoryPath);
  if (!workspaceId) throw new Error("上传需要明确的 Gateway 和工作区");
  return sendWorkspaceUpload(port, workspaceId, files, intent, query);
}

export async function getWorkspaceFileOperations(port: number, operationIds: readonly string[], workspaceId: string,
  backendWorkspaceId: string, signal?: AbortSignal): Promise<WorkspaceFileOperationStatus> {
  const query = new URLSearchParams({ expected_workspace_id: backendWorkspaceId });
  for (const operationId of operationIds) query.append("operation_id", operationId);
  return unwrapApiData(await requestJson<APIResponse<WorkspaceFileOperationStatus>>(port,
    `/api/v1/workspace/files/operations?${query}`, { headers: workspaceHeader(workspaceId), signal }));
}

export interface WorkspaceFileDownloadRequest {
  port: number;
  path: string;
  headers: Record<string, string>;
  suggestedName: string;
  workspace: string | null;
}

export type WorkspaceFileDownloadTarget = GatewayWorkspaceRequestTarget & { path: string; name: string };

export function createWorkspaceFileDownloadRequest(
  port: number,
  path: string,
  suggestedName: string,
  workspaceId?: WorkspaceRequestSelection | null,
  attachmentOwner?: { sessionId: string; threadId?: string },
): WorkspaceFileDownloadRequest {
  const query = attachmentOwner
    ? new URLSearchParams({ path, session_id: attachmentOwner.sessionId })
    : fileTreeLocationQuery(path).query;
  if (attachmentOwner?.threadId) query.set("thread_id", attachmentOwner.threadId);
  return {
    port,
    path: `/api/v1/workspace/files/download?${query.toString()}`,
    headers: workspaceHeader(workspaceId),
    suggestedName,
    workspace: typeof workspaceId === "object" && workspaceId ? gatewayWorkspaceKey(workspaceId) : workspaceId ?? null,
  };
}

export async function revealWorkspaceFileEntry(
  port: number,
  path: string,
  workspaceId?: string | null,
): Promise<WorkspaceFileReveal> {
  const { query } = fileTreeLocationQuery(path);
  return unwrapApiData(await requestJson<APIResponse<WorkspaceFileReveal>>(
    port,
    `/api/v1/workspace/files/reveal?${query.toString()}`,
    { method: "POST", headers: workspaceHeader(workspaceId) },
  ));
}

/**
 * 文件内容响应契约验证的唯一实现。
 *
 * 后端 WorkspaceFileContentDTO 的 content / path 均为必填字符串；非字符串即契约
 * 被破坏。此前只做信封校验（unwrapApiData），畸形 content（数字 / null / 缺失）
 * 会一路透传到预览组件，在 `content.replace` 处抛英文引擎错误并让整页被错误边界
 * 接管（真实浏览器审查实测白屏）；path 为数字时同理会落到 decodeFileTreePath 的
 * `path.startsWith` 抛 TypeError。这里与同文件 validateWorkspaceFileList 的数组校验
 * 保持同一标准：不符就带上下文响亮失败，由上层既有错误展示链路接管。
 */
function validateWorkspaceFileContent(
  workspaceFileContent: WorkspaceFileContent,
): WorkspaceFileContent {
  if (!workspaceFileContent || typeof workspaceFileContent !== "object"
    || Array.isArray(workspaceFileContent)) {
    throw new Error("工作区文件内容响应必须是对象");
  }
  if (typeof workspaceFileContent.content !== "string") {
    throw new Error("工作区文件内容响应 content 必须是字符串");
  }
  if (typeof workspaceFileContent.path !== "string") {
    throw new Error("工作区文件内容响应 path 必须是字符串");
  }
  if (!workspaceFileContent.path.startsWith("backyard://")
    || !workspaceFileContent.root_path.startsWith("backyard://")) {
    throw new Error("文件内容响应必须使用资源 URI");
  }
  return workspaceFileContent;
}

export async function getWorkspaceFileContent(
  port: number,
  path: string,
  workspaceId?: string | null,
): Promise<WorkspaceFileContent> {
  const { query } = fileTreeLocationQuery(path);
  const workspaceFileContent = unwrapApiData(await requestJson<APIResponse<WorkspaceFileContent>>(
    port,
    `/api/v1/workspace/files/content?${query.toString()}`,
    workspaceId ? { headers: workspaceHeader(workspaceId) } : undefined,
  ));
  return validateWorkspaceFileContent(workspaceFileContent);
}

export async function getWorkspaceRawFileBlob(
  port: number,
  path: string,
  workspaceId?: string | null,
  signal?: AbortSignal,
  range?: { start: number; end?: number },
): Promise<Blob> {
  const chunks: Uint8Array<ArrayBuffer>[] = [];
  const mime = await readWorkspaceRawFile(port, path, workspaceId, chunk => {
    chunks.push(new Uint8Array(chunk));
  }, signal, range);
  return new Blob(chunks, { type: mime });
}

/** Blob 和原生文件 Provider 共用正文读取；订阅凭据失效直到最后一块消费结束。 */
export async function readWorkspaceRawFile(
  port: number,
  path: string,
  workspaceId: string | null | undefined,
  onChunk: (chunk: Uint8Array) => void | Promise<void>,
  signal?: AbortSignal,
  range?: { start: number; end?: number },
): Promise<string> {
  const { query } = fileTreeLocationQuery(path);
  const controller = new AbortController();
  const reading = signal ? AbortSignal.any([signal, controller.signal]) : controller.signal;
  // 外部撤销覆盖响应头等待期；本请求的 401 刷新仍由 HTTP 屏障完成一次。
  const release = onGatewayTokenInvalidated(port, reason => {
    if (reason !== "refresh") controller.abort(
      new DOMException("Gateway 或访问凭据已改变，请重新读取文件", "AbortError"),
    );
  });
  try {
    // 复用本机凭据刷新链；凭据撤销时取消整个正文读取。
    const response = await requestGatewayResponse(
      port,
      `/api/v1/workspace/files/raw?${query.toString()}`,
      {
        headers: { ...workspaceHeader(workspaceId), ...(range ? { Range: `bytes=${range.start}-${range.end ?? ""}` } : {}) },
        signal: reading,
      },
    );
    if (range && response.status !== 206) {
      const error = new Error("目标文件服务没有按请求返回字节范围");
      controller.abort(error);
      throw error;
    }
    const reader = response.body?.getReader();
    if (reader) {
      let complete = false;
      try {
        while (true) {
          const { done, value } = await awaitWithAbort(reader.read(), reading);
          reading.throwIfAborted();
          if (done) { complete = true; break; }
          await awaitWithAbort(Promise.resolve(onChunk(value)), reading);
        }
      } finally {
        try { if (!complete) await reader.cancel(reading.reason); }
        finally { reader.releaseLock(); }
      }
    }
    reading.throwIfAborted();
    return response.headers.get("Content-Type") ?? "";
  } finally { release(); }
}

/** 与原件 GET 共用 owner 和权限，仅取得 MIME，不下载正文。 */
export async function getWorkspaceRawFileMimeType(
  port: number, path: string, workspaceId?: string | null, signal?: AbortSignal,
): Promise<string> {
  const { query } = fileTreeLocationQuery(path);
  const response = await requestGatewayResponse(port, `/api/v1/workspace/files/raw?${query}`, {
    method: "HEAD", headers: workspaceHeader(workspaceId), signal,
  });
  const contentType = response.headers.get("Content-Type")?.split(";", 1)[0].trim().toLowerCase();
  if (!contentType) throw new Error("原文件响应缺少 MIME 类型");
  return contentType;
}

export async function updateWorkspaceFileContent(
  port: number,
  path: string,
  payload: WorkspaceFileUpdateRequest,
  workspaceId?: string | null,
): Promise<WorkspaceFileContent> {
  const { query } = fileTreeLocationQuery(path);
  const workspaceFileContent = unwrapApiData(await requestJson<APIResponse<WorkspaceFileContent>>(
    port,
    `/api/v1/workspace/files/content?${query.toString()}`,
    {
      method: "PUT",
      headers: workspaceHeader(workspaceId),
      body: JSON.stringify(payload),
    },
  ));
  return validateWorkspaceFileContent(workspaceFileContent);
}

export async function getSessionFileTreeSettings(
  port: number,
  sessionId: string,
  workspaceId?: string | null,
  signal?: AbortSignal,
): Promise<SessionFileTreeSettings> {
  return unwrapApiData(await requestJson<APIResponse<SessionFileTreeSettings>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/file-tree-settings`,
    { headers: workspaceHeader(workspaceId), signal },
  ));
}

export async function addSessionFileTreeShortcut(
  port: number,
  sessionId: string,
  payload: FileTreeShortcutRequest,
  workspaceId?: string | null,
): Promise<SessionFileTreeSettings> {
  return unwrapApiData(await requestJson<APIResponse<SessionFileTreeSettings>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/file-tree-shortcuts`,
    { method: "POST", headers: workspaceHeader(workspaceId), body: JSON.stringify(payload) },
  ));
}

export async function removeSessionFileTreeShortcut(
  port: number,
  sessionId: string,
  path: string,
  workspaceId?: string | null,
): Promise<SessionFileTreeSettings> {
  const query = new URLSearchParams({ path });
  return unwrapApiData(await requestJson<APIResponse<SessionFileTreeSettings>>(
    port,
    `/api/v1/sessions/${encodeURIComponent(sessionId)}/file-tree-shortcuts?${query.toString()}`,
    { method: "DELETE", headers: workspaceHeader(workspaceId) },
  ));
}

const WORKSPACE_FILE_SHORTCUTS = "/api/v1/workspace/files/shortcuts";

export async function getWorkspaceFileShortcuts(
  port: number, workspaceId?: string | null, signal?: AbortSignal,
): Promise<FileTreeShortcut[]> {
  return unwrapApiData(await requestJson<APIResponse<FileTreeShortcut[]>>(
    port, WORKSPACE_FILE_SHORTCUTS, { headers: workspaceHeader(workspaceId), signal },
  ));
}

export async function addWorkspaceFileShortcut(
  port: number, payload: FileTreeShortcutRequest, workspaceId?: string | null,
): Promise<FileTreeShortcut[]> {
  return unwrapApiData(await requestJson<APIResponse<FileTreeShortcut[]>>(
    port, WORKSPACE_FILE_SHORTCUTS,
    { method: "POST", headers: workspaceHeader(workspaceId), body: JSON.stringify(payload) },
  ));
}

export async function removeWorkspaceFileShortcut(
  port: number, path: string, workspaceId?: string | null,
): Promise<FileTreeShortcut[]> {
  return unwrapApiData(await requestJson<APIResponse<FileTreeShortcut[]>>(
    port, `${WORKSPACE_FILE_SHORTCUTS}?${new URLSearchParams({ path })}`,
    { method: "DELETE", headers: workspaceHeader(workspaceId) },
  ));
}

export async function getWorkspaceFileRoots(port: number, workspaceId: string | null, signal?: AbortSignal): Promise<WorkspaceFileRootsDTO> {
  return unwrapApiData(await requestJson<APIResponse<WorkspaceFileRootsDTO>>(
    port, "/api/v1/workspace/files/roots", { headers: workspaceHeader(workspaceId), signal },
  ));
}

export async function getWorkspaceFileDisplayPath(port: number, workspaceId: string | null, uri: string, relative: boolean): Promise<string> {
  const query = new URLSearchParams({ uri, relative: String(relative) });
  return unwrapApiData(await requestJson<APIResponse<string>>(
    port, "/api/v1/workspace/files/display-path?" + query, { headers: workspaceHeader(workspaceId) },
  ));
}

export async function resolveWorkspaceFileReferences(port: number, paths: string[], workspaceId: string, signal?: AbortSignal): Promise<string[]> {
  assertBatchWithinLimit(paths.length, "解析文件引用");
  const result = unwrapApiData(await requestJson<APIResponse<WorkspaceFileReferencesDTO>>(
    port, "/api/v1/workspace/files/references", {
      method: "POST", headers: workspaceHeader(workspaceId), body: JSON.stringify({ paths }), signal,
    },
  ));
  if (result.uris.length !== paths.length || result.uris.some((uri) => !uri.startsWith("backyard://"))) {
    throw new Error("目标文件 owner 未返回配对的资源 URI");
  }
  return result.uris;
}

export async function getWorkspaceFileReferenceTarget(port: number, path: string, workspaceId: string, previewText: boolean): Promise<WorkspaceFileReferenceTargetDTO> {
  const query = new URLSearchParams({ path, preview_text: String(previewText) });
  return unwrapApiData(await requestJson<APIResponse<WorkspaceFileReferenceTargetDTO>>(
    port, "/api/v1/workspace/files/reference-target?" + query, { headers: workspaceHeader(workspaceId) },
  ));
}
