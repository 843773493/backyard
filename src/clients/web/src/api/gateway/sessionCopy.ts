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

export interface SessionBatchCopyPreview extends CopyConfirmation {
  source_workspace_id: string;
  target_workspace_id: string;
  session_count: number;
  archived_session_count: number;
  unavailable_session_count: number;
  folder_count: number;
}

export interface SessionBatchCopyReceipt {
  source_node_id: string | null;
  target_node_id: string;
  kind: 'folder' | 'session';
  name: string;
  catalog_revision: number | null;
  captured_at: string | null;
  status: 'pending' | 'published' | 'deleted' | 'failed' | 'retryable' | 'cancelled';
  message: string | null;
}

export interface SessionBatchCopyStatus {
  operation_id: string;
  source_workspace_id: string;
  target_workspace_id: string;
  unavailable_session_ids: string[];
  cancelled: boolean;
  root: SessionBatchCopyReceipt;
  entries: SessionBatchCopyReceipt[];
}

export interface SessionBatchCopyProgress {
  operation_id: string;
  total_sessions: number;
  published_sessions: number;
  cancelled: boolean;
}

export function observeSessionBatchCopyProgress(apiPort: number, targetKey: string, operationId: string, signal: AbortSignal,
  onProgress: (progress: SessionBatchCopyProgress) => void): Promise<void> {
  const query = new URLSearchParams({ copy_operation_id: operationId });
  return consumeRealtimeSubscription(apiPort, () => ({
    path: `/api/v1/session-catalog/snapshot/events?${query}`, headers: workspaceHeader(targetKey),
  }), {
    signal,
    events: {
      session_navigation: defineRealtimeEvent(() => undefined, () => {}),
      workspace_copy_progress: defineRealtimeEvent(value => {
        if (!validateWorkspaceCopyProgress(value) || (value as SessionBatchCopyProgress).operation_id !== operationId) {
          throw new Error(t('navigation.sessionCopy.invalidReply'));
        }
        return value as SessionBatchCopyProgress;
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
    throw new Error(t('navigation.sessionCopy.invalidReply'));
  }
}

export async function previewSessionBatchCopy(apiPort: number, sourceKey: string, targetKey: string, signal?: AbortSignal) {
  const data = unwrapApiData(await requestJson<APIResponse<SessionBatchCopyPreview>>(apiPort,
    migrationRoute(sourceKey, targetKey, 'migration-preview'), { headers: workspaceHeader(sourceKey), signal }));
  checkWorkspacePair(sourceKey, targetKey, data);
  return data;
}

export async function requestSessionBatchCopy(apiPort: number, sourceKey: string, targetKey: string, operationId: string,
  method: 'GET' | 'PUT' | 'DELETE', preview?: SessionBatchCopyPreview, signal?: AbortSignal): Promise<SessionBatchCopyStatus> {
  const confirmation: CopyConfirmation | undefined = preview && {
    source_catalog_revision: preview.source_catalog_revision,
    source_backend_generation: preview.source_backend_generation,
    target_backend_generation: preview.target_backend_generation,
  };
  const data = unwrapApiData(await requestJson<APIResponse<SessionBatchCopyStatus>>(apiPort,
    migrationRoute(sourceKey, targetKey, `migrations/${encodeURIComponent(operationId)}`), {
      headers: workspaceHeader(sourceKey), method, signal,
      body: method === 'PUT' && confirmation ? JSON.stringify(confirmation) : undefined,
      ...(method === 'GET' ? {} : { timeoutMs: 15 * 60_000 }),
    }));
  checkWorkspacePair(sourceKey, targetKey, data);
  if (data.operation_id !== operationId) throw new Error(t('navigation.sessionCopy.invalidReply'));
  return data;
}
