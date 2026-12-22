import { defineRealtimeEvent } from '../../../../../shared/realtime.js';
import { validateChannelSnapshotDTO } from '../../../../../shared/sseRuntimeValidators.js';
import { requestJson, unwrapApiData } from '../http.js';
import { consumeRealtimeSubscription } from '../stream/realtime.js';
import {
  ChannelSnapshotDTO,
  type ChannelGatewayTarget,
  type ChannelRegistrationFlowRequest,
  type ChannelRegistrationReceiptDTO,
  type ChannelAccountMutationRequest,
  type ChannelBindingMutationRequest,
} from '../../types/protocol_generated/backyard/gateway/v2/channels.js';
import type { APIResponse } from '../../types/backend.js';

const base = '/api/gateway/channels';

function snapshot(value: unknown, target: ChannelGatewayTarget): ChannelSnapshotDTO {
  if (!validateChannelSnapshotDTO(value)) {
    throw new Error('通道快照不符合公开合同：' + JSON.stringify(validateChannelSnapshotDTO.errors));
  }
  const result = ChannelSnapshotDTO.fromJSON(value);
  if (result.gateway_id !== target.gateway_id) throw new Error('通道快照不属于原 Gateway');
  return result;
}

async function post(path: string, body: { target?: ChannelGatewayTarget }, signal?: AbortSignal): Promise<ChannelSnapshotDTO> {
  if (!body.target) throw new Error('通道操作缺少目标 Gateway');
  const response = await requestJson<APIResponse<unknown>>(0, base + path, {
    method: 'POST', body: JSON.stringify(body), signal,
  });
  return snapshot(unwrapApiData(response), body.target);
}

export const getChannelSnapshot = (target: ChannelGatewayTarget, signal?: AbortSignal) => post('/snapshot', { target }, signal);
export async function changeChannelRegistration(body: ChannelRegistrationFlowRequest, signal?: AbortSignal): Promise<ChannelRegistrationReceiptDTO & { snapshot: ChannelSnapshotDTO }> {
  if (!body.target) throw new Error('通道注册缺少目标 Gateway');
  const response = await requestJson<APIResponse<unknown>>(0, base + '/registration-flows', {
    method: 'POST', body: JSON.stringify(body), signal,
  });
  const receipt = unwrapApiData(response);
  if (!receipt || typeof receipt !== 'object' || !('flow_id' in receipt) || !('snapshot' in receipt)
      || typeof receipt.flow_id !== 'string' || !receipt.flow_id
      || body.flow_id !== undefined && body.flow_id !== receipt.flow_id) {
    throw new Error('通道注册回执与本次操作或当前协议版本不匹配');
  }
  return { flow_id: receipt.flow_id, snapshot: snapshot(receipt.snapshot, body.target) };
}
export const changeChannelAccount = (body: ChannelAccountMutationRequest, signal?: AbortSignal) => post('/accounts', body, signal);
export const changeChannelBinding = (body: ChannelBindingMutationRequest, signal?: AbortSignal) => post('/bindings', body, signal);

/** 初始与后续状态共用同一完整快照；页面只创建原实时连接上的逻辑订阅。 */
export async function watchChannelSnapshot(target: ChannelGatewayTarget, signal: AbortSignal,
  accept: (value: ChannelSnapshotDTO) => void): Promise<void> {
  await consumeRealtimeSubscription(0, () => ({ path: base + '/events', method: 'POST', body: JSON.stringify({ target }) }), {
    signal, events: { snapshot: defineRealtimeEvent(data => snapshot(data, target), accept) },
  });
}
