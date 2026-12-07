import { t } from '../../../../shared/core/i18n/index.js';
import { defineRealtimeEvent } from '../../../../../shared/realtime.js';
import { validateWorkspaceCopyProgress } from '../../../../../shared/sseRuntimeValidators.js';
import { requestJson, unwrapApiData, workspaceHeader } from '../http';
import { consumeRealtimeSubscription } from '../stream/realtime';
import { workspaceOwnerFromKey } from '../workspaceIdentity';
import type { APIResponse } from '../../types/backend';

interface CopyConfirmation {
  source_catalog_revision: number;
  source_backend_generation: string;
  target_backend_generation: string;
}

export interface WorkspaceCopyPreview extends CopyConfirmation {
  source_workspace_id: string;
  target_workspace_id: string;
  session_count: number;
  archived_session_count: number;
  unavailable_session_count: number;
  folder_count: number;
}

export interface WorkspaceCopyReceipt {
  source_node_id: string | null;
  target_node_id: string;
  kind: 'folder' | 'session';
  name: string;
  catalog_revision: number | null;
  captured_at: string | null;
  status: 'pending' | 'published' | 'deleted' | 'failed' | 'retryable' | 'cancelled';
  message: string | null;
}

export interface WorkspaceCopyStatus {
  operation_id: string;
  source_workspace_id: string;
  target_workspace_id: string;
  unavailable_session_ids: string[];
  cancelled: boolean;
  root: WorkspaceCopyReceipt;
  entries: WorkspaceCopyReceipt[];
}

export interface WorkspaceCopyProgress {
  operation_id: string;
  total_sessions: number;
  published_sessions: number;
  cancelled: boolean;
}

export function observeWorkspaceCopyProgress(apiPort: number, targetKey: string, operationId: string, signal: AbortSignal,
  onProgress: (progress: WorkspaceCopyProgress) => void): Promise<void> {
  const query = new URLSearchParams({ copy_operation_id: operationId });
  return consumeRealtimeSubscription(apiPort, () => ({
    path: `/api/v1/session-catalog/snapshot/events?${query}`, headers: workspaceHeader(targetKey),
  }), {
    signal,
    events: {
      session_navigation: defineRealtimeEvent(() => undefined, () => {}),
      workspace_copy_progress: defineRealtimeEvent(value => {
        if (!validateWorkspaceCopyProgress(value) || (value as WorkspaceCopyProgress).operation_id !== operationId) {
          throw new Error(t('navigation.migration.invalidReply'));
        }
        return value as WorkspaceCopyProgress;
      }, onProgress),
    },
  });
}

function migrationRoute(sourceKey: string, targetKey: string, action: string) {
  const source = workspaceOwnerFromKey(sourceKey);
  const target = workspaceOwnerFromKey(targetKey);
  const query = new URLSearchParams({ target_workspace_id: target.workspaceId });
  return `/api/gateway/workspaces/${encodeURIComponent(source.workspaceId)}/${action}?${query}`;
}

function checkWorkspacePair(sourceKey: string, targetKey: string, data: {
  source_workspace_id: string; target_workspace_id: string;
}) {
  if (data.source_workspace_id !== workspaceOwnerFromKey(sourceKey).workspaceId
      || data.target_workspace_id !== workspaceOwnerFromKey(targetKey).workspaceId) {
    throw new Error(t('navigation.migration.invalidReply'));
  }
}

export async function previewWorkspaceCopy(apiPort: number, sourceKey: string, targetKey: string, signal?: AbortSignal) {
  const data = unwrapApiData(await requestJson<APIResponse<WorkspaceCopyPreview>>(apiPort,
    migrationRoute(sourceKey, targetKey, 'migration-preview'), { headers: workspaceHeader(sourceKey), signal }));
  checkWorkspacePair(sourceKey, targetKey, data);
  return data;
}

export async function requestWorkspaceCopy(apiPort: number, sourceKey: string, targetKey: string, operationId: string,
  method: 'GET' | 'PUT' | 'DELETE', preview?: WorkspaceCopyPreview, signal?: AbortSignal): Promise<WorkspaceCopyStatus> {
  const confirmation: CopyConfirmation | undefined = preview && {
    source_catalog_revision: preview.source_catalog_revision,
    source_backend_generation: preview.source_backend_generation,
    target_backend_generation: preview.target_backend_generation,
  };
  const data = unwrapApiData(await requestJson<APIResponse<WorkspaceCopyStatus>>(apiPort,
    migrationRoute(sourceKey, targetKey, `migrations/${encodeURIComponent(operationId)}`), {
      headers: workspaceHeader(sourceKey), method, signal,
      body: method === 'PUT' && confirmation ? JSON.stringify(confirmation) : undefined,
      ...(method === 'GET' ? {} : { timeoutMs: 15 * 60_000 }),
    }));
  checkWorkspacePair(sourceKey, targetKey, data);
  if (data.operation_id !== operationId) throw new Error(t('navigation.migration.invalidReply'));
  return data;
}
