import { expect, test, mock } from 'bun:test';
import { PortModel, newDraft, type PortApi } from '../../src/ports/model.js';
import type { GatewayPortForward } from '../../../web/src/types/backend.js';

const forward: GatewayPortForward = { gateway_id: 'gateway', forward_id: 'rule', label: 'SSH',
  listener: { host_id: 'local', address: '127.0.0.1', port: 18080 },
  destination: { host_id: 'remote', address: '127.0.0.1', port: 8080 }, protocol: 'tcp', enabled: true, status: 'active', error: null };
function fixture(initial: GatewayPortForward = forward) {
  let items = [structuredClone(initial)];
  let revision = 0;
  const snapshot = () => ({ gateway_id: 'gateway', revision, items: structuredClone(items) });
  const api: PortApi = {
    list: mock(async () => snapshot()),
    watch: mock(async () => {}),
    hosts: mock(async () => ({ gateway_id: 'gateway', items: [
      { host_id: 'local', label: 'Gateway Host', description: '', kind: 'local' as const },
      { host_id: 'remote', label: 'SSH Host', description: '', kind: 'ssh' as const },
    ] })),
    save: mock(async (_port, payload, id) => {
      const updated = { ...payload, label: payload.label ?? null, forward_id: id ?? 'new', gateway_id: 'gateway',
        status: payload.enabled ? 'active' as const : 'stopped' as const, error: null };
      items = id ? items.map(item => item.forward_id === id ? updated : item) : [...items, updated];
      revision++;
      return snapshot();
    }),
    setRunning: mock(async (_port, id, running) => {
      items = items.map(item => item.forward_id === id ? { ...item, enabled: running, status: running ? 'active' : 'stopped' } : item);
      revision++;
      return snapshot();
    }),
    remove: mock(async (_port, id) => { items = items.filter(item => item.forward_id !== id); revision++; return snapshot(); }),
  };
  return { api, model: new PortModel(api) };
}

test('重连中仍可停止并保留同一规则，再启动，删除才移除；成功不附加读取', async () => {
  const { model, api } = fixture({ ...forward, status: 'error', retrying: true, error: '远端拒绝建立端口转发' });
  await model.refresh();
  await model.toggle('rule'); expect(model.items).toMatchObject([{ forward_id: 'rule', status: 'stopped', enabled: false }]);
  expect(api.setRunning).toHaveBeenNthCalledWith(1, 0, 'rule', false);
  await model.toggle('rule'); expect(model.items).toMatchObject([{ forward_id: 'rule', status: 'active' }]);
  await model.remove('rule'); expect(model.items).toEqual([]);
  expect(api.list).toHaveBeenCalledTimes(1);
  model.dispose();
});

test('完整规则一次保存，默认不启动', async () => {
  const { model, api } = fixture(); await model.refresh();
  await model.save({ ...newDraft(), listenerPort: '18081', destinationHost: 'remote', destinationPort: '8081' });
  expect(model.items[1]).toMatchObject({ enabled: false, status: 'stopped', listener: { port: 18081 }, destination: { host_id: 'remote', port: 8081 } });
  expect(api.save).toHaveBeenCalledTimes(1); model.dispose();
});

test('无效端口不写入；修正后可直接保存并启动', async () => {
  const { model, api } = fixture(); await model.refresh();
  const draft = { ...newDraft(), listenerPort: '1e3', destinationPort: '8080' };
  await expect(model.save(draft, undefined, true)).rejects.toThrow();
  expect(api.save).not.toHaveBeenCalled();
  await model.save({ ...draft, listenerPort: '18082' }, undefined, true);
  expect(model.items[1].status).toBe('active'); model.dispose();
});

test('提交已有规则时保留启用状态；失败重读真实状态并保存原错误', async () => {
  const { model, api } = fixture(); await model.refresh();
  await model.save(model.values('rule'), 'rule');
  expect(api.save).not.toHaveBeenCalled();
  await model.save({ ...model.values('rule'), label: 'updated', destinationPort: '8090' }, 'rule');
  expect(model.items[0]).toMatchObject({ label: 'updated', enabled: true, status: 'active', destination: { port: 8090 } });
  expect(api.save).toHaveBeenCalledTimes(1);
  expect(api.list).toHaveBeenCalledTimes(1);
  api.setRunning = mock(async () => { throw new Error('SSH authentication failed'); });
  await model.toggle('rule'); expect(api.list).toHaveBeenCalledTimes(2); expect(model.items[0].status).toBe('active'); expect(model.error('rule')).toBe('SSH authentication failed');
  model.dispose();
});

test('两行并发提交按顺序消费回执，不用反复补读解决乱序', async () => {
  const { model, api } = fixture(); await model.refresh();
  await model.save({ ...newDraft(), listenerPort: '18083', destinationPort: '8080' });
  await Promise.all([
    model.save({ ...model.values('rule'), label: 'first' }, 'rule'),
    model.save({ ...model.values('new'), label: 'second' }, 'new'),
  ]);
  expect(model.items.map(item => item.label)).toEqual(['first', 'second']); expect(api.list).toHaveBeenCalledTimes(1); model.dispose();
});
