import type {
  GatewayUserDataFileSaveRequest, GatewayUserDataFilesDTO, GatewayUserDataImportConfirmRequest,
  GatewayUserDataImportPreviewDTO, GatewayUserDataImportResultDTO,
} from '@backyard/protocol/json/gateway/v2/public';
import { t } from '../../../../shared/core/i18n/index.js';
import type { APIResponse } from '../../types/backend.js';
import { requestJson, unwrapApiData } from '../http.js';
import type { GatewayRequestTarget } from '../workspaceIdentity.js';

export function userDataRequests(target: GatewayRequestTarget, owner: string, connection?: string) {
  const mismatch = () => new Error(t('settings.userData.ownerMismatch', target.gateway_id));
  async function request<T>(path: string, signal: AbortSignal,
    payload?: GatewayUserDataFileSaveRequest | GatewayUserDataImportConfirmRequest, query = new URLSearchParams()) {
    if (target.gateway_connection_id) query.set('gateway_connection_id', target.gateway_connection_id);
    return unwrapApiData(await requestJson<APIResponse<T>>(0,
      '/api/gateway/config/user-data/' + path + (query.size ? '?' + query : ''), {
        target, signal, cache: 'no-store', headers: { 'X-Backyard-Target-Gateway-Id': target.gateway_id },
        ...(payload && { method: 'POST', body: JSON.stringify(payload) }),
      }));
  }
  return {
    async files(kind: string, signal: AbortSignal) {
      const data = await request<GatewayUserDataFilesDTO>('files', signal, undefined, new URLSearchParams({ kind }));
      if (data.gateway_id !== target.gateway_id || data.target_gateway_id !== owner || data.kind !== kind) throw mismatch();
      return data.files;
    },
    async preview(signal: AbortSignal) {
      const data = await request<GatewayUserDataImportPreviewDTO>('import/preview', signal);
      if (data.gateway_id !== target.gateway_id || data.target_gateway_id !== owner
        || data.connection_id !== connection) throw mismatch();
      return data.items;
    },
    async operation(input: GatewayUserDataFileSaveRequest | GatewayUserDataImportConfirmRequest | string, signal: AbortSignal) {
      const id = typeof input === 'string' ? input : input.operation_id;
      const data = typeof input === 'string'
        ? await request<GatewayUserDataImportResultDTO>('import/receipts/' + encodeURIComponent(id), signal)
        : await request<GatewayUserDataImportResultDTO>('revision' in input ? 'files' : 'import/confirm', signal, input);
      if (data.operation_id !== id) throw mismatch();
      return data;
    },
  };
}
