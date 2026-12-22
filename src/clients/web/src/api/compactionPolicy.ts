import type { APIResponse } from "../types/backend";
import {
  CompactionCatalogAdoptRequest,
  CompactionCatalogFetchDTO,
  CompactionCatalogFetchRequest,
  CompactionCatalogMutationDTO,
  CompactionCatalogPreviewDTO,
  CompactionCatalogPreviewRequest,
  CompactionCatalogStatusDTO,
  type CompactionCatalogAdoptRequest as CompactionCatalogAdoptRequestDTO,
  type CompactionCatalogFetchDTO as CompactionCatalogFetch,
  type CompactionCatalogMutationDTO as GeneratedCompactionCatalogMutation,
  type CompactionCatalogPreviewDTO as CompactionCatalogPreview,
  type CompactionCatalogStatusDTO as GeneratedCompactionCatalogStatus,
} from "../types/protocol_generated/backyard/workspace/v2/public";
import {
  gatewayWorkspaceRequestHeaders,
  requestJson,
  unwrapApiData,
} from "./http";
import type { GatewayWorkspaceRequestTarget } from "./workspaceIdentity";

const root = "/api/v1/config/compaction/catalog";

async function request<T>(
  port: number,
  target: GatewayWorkspaceRequestTarget,
  path: string,
  decode: { fromJSON(value: unknown): T },
  signal?: AbortSignal,
  init: RequestInit = {},
): Promise<T> {
  const payload = unwrapApiData(await requestJson<APIResponse<unknown>>(
    port,
    root + path,
    {
      ...init,
      headers: gatewayWorkspaceRequestHeaders(target),
      cache: "no-store",
      signal,
    },
  ));
  return decode.fromJSON(payload);
}

export type {
  CompactionCatalogFetch,
  CompactionCatalogPreview,
};
export type CompactionCatalogStatus = Omit<GeneratedCompactionCatalogStatus, "state"> & {
  state: NonNullable<GeneratedCompactionCatalogStatus["state"]>;
};
export type CompactionCatalogMutation = Omit<GeneratedCompactionCatalogMutation, "status"> & {
  status: CompactionCatalogStatus;
};

const completeStatus = {
  fromJSON(value: unknown): CompactionCatalogStatus {
    const status = CompactionCatalogStatusDTO.fromJSON(value);
    if (!status.state) throw new Error("压缩策略目录响应缺少完整状态");
    return status as CompactionCatalogStatus;
  },
};

const completeMutation = {
  fromJSON(value: unknown): CompactionCatalogMutation {
    const mutation = CompactionCatalogMutationDTO.fromJSON(value);
    if (!mutation.status) throw new Error("压缩策略目录变更响应缺少完整状态");
    return { ...mutation, status: completeStatus.fromJSON(mutation.status) };
  },
};

export function getCompactionCatalogStatus(
  port: number,
  target: GatewayWorkspaceRequestTarget,
  signal?: AbortSignal,
): Promise<CompactionCatalogStatus> {
  return request(port, target, "", completeStatus, signal);
}

export function fetchCompactionCatalog(
  port: number,
  target: GatewayWorkspaceRequestTarget,
  sourceId: string,
  signal?: AbortSignal,
): Promise<CompactionCatalogFetch> {
  const body = CompactionCatalogFetchRequest.toJSON(
    CompactionCatalogFetchRequest.create({ source_id: sourceId }),
  );
  return request(port, target, "/fetch", CompactionCatalogFetchDTO, signal, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function previewCompactionCatalog(
  port: number,
  target: GatewayWorkspaceRequestTarget,
  previewId: string,
  signal?: AbortSignal,
): Promise<CompactionCatalogPreview> {
  const body = CompactionCatalogPreviewRequest.toJSON(
    CompactionCatalogPreviewRequest.create({ preview_id: previewId }),
  );
  return request(port, target, "/preview", CompactionCatalogPreviewDTO, signal, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function adoptCompactionCatalog(
  port: number,
  target: GatewayWorkspaceRequestTarget,
  preview: CompactionCatalogPreview,
  signal?: AbortSignal,
): Promise<CompactionCatalogMutation> {
  const value: CompactionCatalogAdoptRequestDTO = CompactionCatalogAdoptRequest.create({
    preview_id: preview.preview_id,
    expected_revision: preview.revision,
    expected_content_hash: preview.content_hash,
    expected_match_hash: preview.match_hash,
  });
  return request(port, target, "/adopt", completeMutation, signal, {
    method: "POST",
    body: JSON.stringify(CompactionCatalogAdoptRequest.toJSON(value)),
  });
}

export function restoreBuiltinCompactionCatalog(
  port: number,
  target: GatewayWorkspaceRequestTarget,
  signal?: AbortSignal,
): Promise<CompactionCatalogMutation> {
  return request(port, target, "/restore", completeMutation, signal, {
    method: "POST",
  });
}
