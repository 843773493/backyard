import { HttpRequestError, onGatewayTokenInvalidated, requestJson, unwrapApiData } from './http';
import { onConnectionInvalidated } from './gateway/connectionDirectory';
import type { APIResponse } from '../types/backend';
import type { CreateSecretRequest, GatewaySecretDTO, GatewaySecretsDTO, SecretMetadataDTO, UpdateSecretRequest } from '@backyard/protocol/json/gateway/v2/secrets';
import type { GatewayRequestTarget } from './workspaceIdentity';

type MetadataReceipt = GatewaySecretsDTO | GatewaySecretDTO;
type MetadataObserver = { target: GatewayRequestTarget; receive: (snapshot: MetadataReceipt | undefined) => void; sequence: number };
const metadataObservers = new Set<MetadataObserver>();
let nextSequence = 0;

function publishMetadata(snapshot: MetadataReceipt | undefined, target: GatewayRequestTarget, sequence: number): void {
  for (const observer of metadataObservers) {
    if (observer.target.gateway_id !== target.gateway_id || observer.target.gateway_connection_id !== target.gateway_connection_id
      || sequence <= observer.sequence) continue;
    observer.sequence = sequence;
    observer.receive(snapshot);
  }
}

/** 只转发同一路由的公开回执；撤权后清除展示，拒收旧请求的迟到正文。 */
export function observeSecretMetadata(target: GatewayRequestTarget, receive: MetadataObserver['receive']): () => void {
  const observer = { target, receive, sequence: nextSequence };
  metadataObservers.add(observer);
  const invalidate = () => { if (metadataObservers.delete(observer)) receive(undefined); };
  const releaseRoute = onConnectionInvalidated(0, target, invalidate);
  const releaseToken = onGatewayTokenInvalidated(0, reason => { if (reason !== 'refresh') invalidate(); });
  return () => { releaseRoute(); releaseToken(); metadataObservers.delete(observer); };
}

/** 密钥值只作为瞬时写入参数；此客户端没有读取明文的接口。 */
export class SecretsClient {
  private readonly target: GatewayRequestTarget;
  constructor(target: GatewayRequestTarget, private readonly signal?: AbortSignal) {
    this.target = { gateway_id: target.gateway_id, gateway_connection_id: target.gateway_connection_id };
  }
  private async request<T extends GatewaySecretsDTO | GatewaySecretDTO>(method: string, suffix = '', body?: CreateSecretRequest | UpdateSecretRequest): Promise<T> {
    const query = new URLSearchParams(this.target.gateway_connection_id ? { gateway_connection_id: this.target.gateway_connection_id } : {});
    const [path, revision] = suffix.split('?');
    if (revision) for (const [key, value] of new URLSearchParams(revision)) query.set(key, value);
    const sequence = ++nextSequence;
    const result = unwrapApiData(await requestJson<APIResponse<T>>(0,
      '/api/gateway/secrets' + path + (query.size ? '?' + query : ''), {
        method, target: this.target, headers: { 'X-Backyard-Target-Gateway-Id': this.target.gateway_id },
        body: body === undefined ? undefined : JSON.stringify(body), cache: 'no-store', signal: this.signal,
      }).catch(error => {
        if (error instanceof HttpRequestError && (error.status === 401 || error.status === 403)) publishMetadata(undefined, this.target, sequence);
        throw error;
      }));
    if (result.gateway_id !== this.target.gateway_id) throw new Error('密钥管理回执不属于原目标');
    if (method === 'POST' && (!('item' in result) || !result.item || !body || !('id' in body) || result.item.id !== body.id)) {
      throw new Error('命名密钥创建回执与提交前确定的 ID 不匹配');
    }
    publishMetadata(result, this.target, sequence);
    return result;
  }
  list(): Promise<GatewaySecretsDTO> { return this.request('GET'); }
  async create(payload: CreateSecretRequest): Promise<SecretMetadataDTO> {
    const result = await this.request<GatewaySecretDTO>('POST', '', payload);
    return result.item!;
  }
  update(id: string, payload: UpdateSecretRequest): Promise<GatewaySecretsDTO> { return this.request('PUT', '/' + encodeURIComponent(id), payload); }
  delete(id: string, revision: number): Promise<GatewaySecretsDTO> {
    return this.request('DELETE', '/' + encodeURIComponent(id) + '?expected_revision=' + revision);
  }
}
