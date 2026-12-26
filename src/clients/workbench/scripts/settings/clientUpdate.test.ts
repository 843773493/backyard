import { afterAll, expect, spyOn, test } from 'bun:test';
import resources from '../../../shared/core/i18n/messages/zh-cn.json';
import { setLocaleResources } from '../../../shared/core/i18n/index.js';
import * as installed from '../../src/host/code-oss/installedUpdateBridge.js';
import { requestClientUpdate } from '../../src/settings/clientUpdate.js';
import type { InstalledUpdateState } from '../../../electron/main/installed-updates.mjs';

setLocaleResources('zh-cn', resources);
const release = { version: '1.2.3', commit: 'build', bytes: 123 };
const context = { signal: new AbortController().signal, begin: async () => {} };
const bridge = spyOn(installed, 'updateBridge');
afterAll(() => { bridge.mockRestore(); });

test('不支持更新的宿主不请求确认', async () => {
  bridge.mockReturnValue(undefined);
  expect(await requestClientUpdate('check_update', context, async () => { throw Error('不应弹窗'); })).toEqual({ state: 'unsupported' });
});

test('更新按原候选确认，复用已有下载，校验失败不报就绪，就绪不重启', async () => {
  const calls: string[] = [];
  let state: InstalledUpdateState = { phase: 'idle' };
  let generation = '1';
  bridge.mockReturnValue({
    state: async () => state,
    installation: async () => ({ status: state.phase, operation: generation, version: release.version, source_url: 'https://example.org/path' }),
    check: async () => { calls.push('check'); state = { phase: 'available', release }; return false; },
    download: async () => {
      calls.push('download');
      state = generation === '2' ? { phase: 'idle', error: '校验失败，包含私有路径' } : { phase: 'ready', release };
    },
    restart: async () => { calls.push('restart'); },
    observe: () => () => {}, retry: async () => false, rollback: async () => {}, cancel: async () => {},
    source: async () => ({ sourceUrl: null, defaultUrl: null }), setSource: async () => {},
  });
  const confirm = async () => true;
  expect(await requestClientUpdate('check_update', context, async () => false)).toEqual({ state: 'cancelled' });
  expect(await requestClientUpdate('check_update', context, confirm)).toMatchObject({ state: 'available' });
  expect(await requestClientUpdate('prepare_update', context, async () => { generation = '2'; return true; })).toEqual({ state: 'conflict' });
  expect(await requestClientUpdate('prepare_update', context, confirm)).toEqual({ state: 'failed' });
  generation = '3';
  state = { phase: 'downloading', release, started: 1, progress: { planned: 123, received: 41, reused: 0 } };
  expect(await requestClientUpdate('prepare_update', context, confirm)).toMatchObject({ state: 'downloading', progress: { received: 41 } });
  state = { phase: 'available', release };
  expect(await requestClientUpdate('prepare_update', context, confirm)).toMatchObject({ state: 'ready' });
  expect(await requestClientUpdate('prepare_update', context, confirm)).toMatchObject({ state: 'ready' });
  expect(calls).toEqual(['check', 'download', 'download']);
});
