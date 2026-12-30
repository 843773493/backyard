import { afterAll, expect, test } from 'bun:test';
import { getLocale, setLocaleResources } from '../../../shared/core/i18n/index.js';
import messages from '../../../shared/core/i18n/messages/zh-cn.json';
import english from '../../../shared/core/i18n/messages/en.json';
import { updateViewHost } from '../../src/settings/clientUpdate.js';
import type { InstallationUpdateSnapshot } from '../../src/shell/installationUpdateView.js';

const original = getLocale();
setLocaleResources('zh-cn', messages);
afterAll(() => setLocaleResources(original, original === 'zh-cn' ? messages : english));

test('更新面只操作所见候选，切换、失联和本人动作均不重试', async () => {
  let snapshot: InstallationUpdateSnapshot = { status: 'idle', version: '1', operation: null };
  let active = true;
  const calls: string[] = [];
  const receipts: Record<string, unknown>[] = [];
  const host = updateViewHost({
    installation: async () => ({ ...snapshot }),
    check: async () => {
      calls.push('check');
      snapshot = { status: 'available', version: '2', operation: 'a' };
      return false;
    },
    download: async () => {
      calls.push('download');
      snapshot = { ...snapshot, status: 'ready' };
    },
  }, () => active, receipt => receipts.push(receipt));
  const first = await host.read();
  const offered = await host.act('start', first);
  expect(offered.status).toBe('available');
  snapshot.operation = 'b';
  await expect(host.act('start', offered)).rejects.toThrow();
  expect(receipts.at(-1)).toEqual({ state: 'conflict' });
  const prepared = await host.act('start', await host.read());
  expect(receipts.at(-1)).toEqual({ state: 'ready', operation: 'b', version: '2' });
  for (const action of ['restart', 'source', 'rollback', 'retry', 'cancel'] as const) {
    await expect(host.act(action, prepared)).rejects.toThrow();
  }
  snapshot = { status: 'idle', operation: 'b', version: '2', error: '私有路径' };
  await host.read();
  expect(receipts.at(-1)).toEqual({ state: 'failed', operation: 'b', version: '2' });
  active = false;
  await expect(host.act('start', first)).rejects.toThrow();
  expect(calls).toEqual(['check', 'download']);
});
