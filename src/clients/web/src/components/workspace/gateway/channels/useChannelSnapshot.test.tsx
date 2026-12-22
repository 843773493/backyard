import { afterEach, expect, spyOn, test } from 'bun:test';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import * as api from '../../../../api/gateway/channels.js';
import { restoreGatewayTestEnvironment } from '../../../../tests/fixtures/session/gatewayEnvironment.js';
import type { ChannelGatewayTarget, ChannelSnapshotDTO } from '../../../../types/protocol_generated/backyard/gateway/v2/channels.js';
import { useChannelSnapshot } from './useChannelSnapshot.js';

const restores: Array<() => void> = [];
afterEach(() => { restores.splice(0).forEach(restore => restore()); restoreGatewayTestEnvironment(); });
const target = { gateway_id: 'gateway_local' };
const snapshot = (revision: string): ChannelSnapshotDTO => ({ gateway_id: target.gateway_id, revision,
  configuration_revision: 'config-1', writable_source_keys: [], providers: [], accounts: [], chats: [], bindings: [], deliveries: [], flows: [] });
let state!: ReturnType<typeof useChannelSnapshot>;
function View({ owner = target, revision = 0 }: { owner?: ChannelGatewayTarget; revision?: number }) {
  state = useChannelSnapshot(owner, revision);
  return <span>{state.snapshot?.revision}</span>;
}
async function flush() { for (let index = 0; index < 8; index++) await Promise.resolve(); }
function observe(initialError?: string) {
  const subscriptions: Array<{ signal: AbortSignal; publish: (value: ChannelSnapshotDTO) => void }> = [];
  const spy = spyOn(api, 'watchChannelSnapshot').mockImplementation(async (_target, signal, publish) => { subscriptions.push({ signal, publish }); });
  if (initialError) spy.mockRejectedValueOnce(new Error(initialError));
  restores.push(() => spy.mockRestore());
  return subscriptions;
}
async function mount() {
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<View />); await flush(); });
  return renderer;
}

test('实时更新后拒绝迟到写入回执，超出安全整数的修订仍按顺序比较', async () => {
  const subscriptions = observe();
  const renderer = await mount();
  try {
    let resolve!: (value: ChannelSnapshotDTO) => void;
    let pending!: Promise<ChannelSnapshotDTO>;
    await act(async () => { pending = state.mutate(() => new Promise(done => { resolve = done; })); });
    await act(async () => { subscriptions[0].publish(snapshot('9007199254740993')); resolve(snapshot('9007199254740992')); await pending; });
    expect(state.snapshot?.revision).toBe('9007199254740993');
  } finally { await act(async () => renderer.unmount()); }
});

test('失败只补读同一owner，不重投；显式刷新保留订阅并且离开时取消观察', async () => {
  const subscriptions = observe();
  const get = spyOn(api, 'getChannelSnapshot').mockResolvedValue(snapshot('4'));
  restores.push(() => get.mockRestore());
  const renderer = await mount();
  try {
    let calls = 0;
    await act(async () => {
      await expect(state.mutate(async () => { calls++; throw new Error('revision conflict'); })).rejects.toThrow('revision conflict');
    });
    expect(calls).toBe(1); expect(get).toHaveBeenCalledTimes(1); expect(state.snapshot?.revision).toBe('4');
    await act(async () => { renderer.update(<View revision={1} />); await flush(); });
    expect(get).toHaveBeenCalledTimes(2); expect(subscriptions).toHaveLength(1);
    await act(async () => { renderer.update(<View owner={{ gateway_id: 'gateway_other' }} revision={1} />); await flush(); });
    expect(subscriptions[0].signal.aborted).toBe(true); expect(subscriptions).toHaveLength(2);
    await act(async () => { subscriptions[0].publish(snapshot('5')); });
    expect(state.snapshot).toBeUndefined();
  } finally { await act(async () => renderer.unmount()); }
});

test('首次观察失败后，重试读回快照并恢复观察；再次读失败时保留上一份快照', async () => {
  const subscriptions = observe('观察失败');
  const get = spyOn(api, 'getChannelSnapshot').mockResolvedValueOnce(snapshot('4')).mockRejectedValueOnce(new Error('读取失败'));
  restores.push(() => get.mockRestore());
  const renderer = await mount();
  try {
    expect(state.error).toBe('观察失败');
    await act(async () => { await state.retry?.(); });
    expect(state.error).toBeUndefined();
    expect(state.snapshot?.revision).toBe('4');
    expect(subscriptions).toHaveLength(1);
    await act(async () => { await state.retry?.(); });
    expect(state.error).toBe('读取失败');
    expect(state.snapshot?.revision).toBe('4');
    expect(subscriptions).toHaveLength(1);
  } finally { await act(async () => renderer.unmount()); }
});
