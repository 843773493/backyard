import { afterEach, expect, spyOn, test } from 'bun:test';
import { t } from '../../../../../shared/core/i18n/index.js';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import WarmConfirmProvider from '../../shell/WarmConfirmProvider';
import { apiSuccessResponse, installGatewayFetch, restoreGatewayTestEnvironment } from '../../../tests/fixtures/session/gatewayEnvironment';
import GatewaySettingsContent, { type GatewaySettingsContentProps } from './GatewaySettingsContent';
import * as gatewayApi from '../../../gatewayApi';

const restores: Array<() => void> = [];
afterEach(() => { restores.splice(0).forEach(restore => restore()); restoreGatewayTestEnvironment(); });
const noop = async () => {};
const props: GatewaySettingsContentProps = { page: 'connections', entryGatewayId: 'gateway_local', target: { gateway_id: 'gateway_local' }, workspaces: [], revision: 0,
  onCloseDialog: noop, onChanged: noop, onShowConnectionActions: noop, mutateWorkspaceDirectory: noop, refreshWorkspaceDirectory: noop, onRemoteGatewayReconnected: noop,
  onOpenConfiguration: noop, onOpenLogs: noop, onOpenChannelThread: noop };
async function mount(overrides: Partial<GatewaySettingsContentProps> = {}) {
  let renderer!: ReactTestRenderer;
  await act(async () => {
    renderer = create(<WarmConfirmProvider><GatewaySettingsContent {...props} {...overrides} /></WarmConfirmProvider>);
  });
  // 首次编译 lazy 模块不受固定 30ms 控制；等待真实内容替换占位后再核 owner 请求。
  const deadline = Date.now() + 3000;
  while (renderer.root.findAllByProps({ role: 'status' }).some(node => node.children.join('') === t('gateway.control.loadingPage'))) {
    if (Date.now() >= deadline) throw new Error('管理内容未在期限内完成加载');
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)); });
  }
  return renderer;
}

test('健康读取失败仍订阅冻结入口的连接目录，默认仅显示原因', async () => {
  const watcher = spyOn(gatewayApi, 'watchGatewayManagementTargets').mockImplementation(async (_port, accept) => {
    accept({ local_gateway_id: 'gateway_local', revision: 1, items: [] });
  });
  restores.push(() => watcher.mockRestore());
  const paths: string[] = [];
  installGatewayFetch(({ path }) => {
    paths.push(path);
    if (path === '/api/gateway/health') return Response.json({ detail: '健康读取被拒绝', request_id: 'req_denied' },
      { status: 503, headers: { 'X-Request-ID': 'req_denied' } });
    return undefined;
  });
  const renderer = await mount();
  try {
    expect(renderer.root.findByProps({ role: 'alert' }).children.join('')).toContain('健康读取被拒绝');
    expect(JSON.stringify(renderer.toJSON())).not.toContain('req_denied');
    expect(watcher).toHaveBeenCalledTimes(1);
    expect(watcher.mock.calls[0][0]).toBe(0);
    expect(paths).not.toContain('/api/gateway/management/gateways');
    expect(paths).not.toContain('/api/gateway/device-connections');
    expect(renderer.root.findAllByType('nav')).toHaveLength(0);
  } finally { await act(async () => renderer.unmount()); }
});

test('设备访问按需读取；未打开连接页时不追加健康检查', async () => {
  const paths: string[] = [];
  installGatewayFetch(({ path }) => {
    paths.push(path);
    if (path === '/api/gateway/inbound-access') return apiSuccessResponse({ gateway_id: 'gateway_local', peers: [], items: [] });
    if (path === '/api/gateway/device-connections') return apiSuccessResponse({ items: [] });
    return undefined;
  });
  const renderer = await mount({ page: 'credentials' });
  try {
    expect(JSON.stringify(renderer.toJSON())).toContain('暂无已授权的外部设备');
    expect(paths).toContain('/api/gateway/inbound-access');
    expect(paths).not.toContain('/api/gateway/health');
  } finally { await act(async () => renderer.unmount()); }
});
