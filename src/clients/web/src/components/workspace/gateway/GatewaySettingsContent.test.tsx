import { afterEach, expect, spyOn, test } from 'bun:test';
import { t } from '../../../../../shared/core/i18n/index.js';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import WarmConfirmProvider from '../../shell/WarmConfirmProvider';
import { apiSuccessResponse, installGatewayFetch, restoreGatewayTestEnvironment } from '../../../tests/fixtures/session/gatewayEnvironment';
import GatewaySettingsContent, { type GatewaySettingsContentProps } from './GatewaySettingsContent';
import { PluginInventoryResultDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { ChannelSnapshotDTO } from '@backyard/protocol/json/gateway/v2/channels';
import * as inventory from '../../../api/pluginInventory';
import ChannelMonitorPanel, { type ChannelMonitorProps } from './channels/ChannelMonitorPanel';
import type { ChannelSettingsProps } from './channels/ChannelSettingsPage';
import * as gatewayApi from '../../../gatewayApi';

const restores: Array<() => void> = [];
afterEach(() => { restores.splice(0).forEach(restore => restore()); restoreGatewayTestEnvironment(); });
const noop = async () => {};
const props: GatewaySettingsContentProps = { page: 'connections', entryGatewayId: 'gateway_local', target: { gateway_id: 'gateway_local' }, workspaces: [], revision: 0,
  onCloseDialog: noop, onChanged: noop, onShowConnectionActions: noop, mutateWorkspaceDirectory: noop, refreshWorkspaceDirectory: noop,
  onOpenConfiguration: noop, onOpenLogs: noop };
async function mount(options: GatewaySettingsContentProps = props) {
  let renderer!: ReactTestRenderer;
  await act(async () => {
    renderer = create(<WarmConfirmProvider><GatewaySettingsContent {...options} /></WarmConfirmProvider>);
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
    accept({ local_gateway_id: 'gateway_local', instance_id: 'entry', sequence: 1, revision: 1, items: [] });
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
  const renderer = await mount({ ...props, page: 'credentials' });
  try {
    expect(JSON.stringify(renderer.toJSON())).toContain('暂无已授权的外部设备');
    expect(paths).toContain('/api/gateway/inbound-access');
    expect(paths).not.toContain('/api/gateway/health');
  } finally { await act(async () => renderer.unmount()); }
});

test('空通道可进入原插件管理，权限拒绝后显示原因且不展示旧连接的入口', async () => {
  const channels = await import('../../../api/gateway/channels');
  const watch = spyOn(channels, 'watchChannelSnapshot').mockImplementation(async (target, _signal, accept) => {
    if (target.gateway_connection_id) throw new Error('拒绝通道管理权限');
    accept({ gateway_id: target.gateway_id, revision: '1', configuration_revision: 'first', writable_source_keys: [],
      providers: [], accounts: [], chats: [], bindings: [], deliveries: [], flows: [] });
  });
  restores.push(() => watch.mockRestore());
  let installs = 0;
  const inventoryWatch = spyOn(inventory, 'watchPluginInventory').mockImplementation(async (target, _signal, accept) => {
    accept(PluginInventoryResultDTO.fromJSON({ gateway_id: target.gateway_id }));
  });
  restores.push(() => inventoryWatch.mockRestore());
  const settings = { ...props, page: 'channels' as const, channelPlugins, onInstallPlugins: () => { installs++; } };
  const renderer = await mount(settings);
  try {
    expect(JSON.stringify(renderer.toJSON())).toContain(t('channels.emptyTitle'));
    renderer.root.findByProps({ className: 'gateway-channel-link' }).props.onClick();
    expect(installs).toBe(1);
    await act(async () => { renderer.update(<WarmConfirmProvider><GatewaySettingsContent {...settings}
      target={{ ...props.target, gateway_connection_id: 'other' }} /></WarmConfirmProvider>); });
    expect(JSON.stringify(renderer.toJSON())).toContain('拒绝通道管理权限');
    expect(renderer.root.findAllByProps({ className: 'gateway-channel-link' })).toHaveLength(0);
    expect(watch.mock.calls[0][1].aborted).toBe(true);
  } finally { await act(async () => renderer.unmount()); }
});

const channelPlugins = { installed: () => [], enable: async () => undefined };

test('监看和设置分别拥有快照订阅，只有设置观察库存，关闭任一页面不影响另一个', async () => {
  const channels = await import('../../../api/gateway/channels');
  const watch = spyOn(channels, 'watchChannelSnapshot').mockImplementation(async (target, _signal, accept) => {
    accept({ gateway_id: target.gateway_id, revision: '1', configuration_revision: 'first', writable_source_keys: [],
      providers: [], accounts: [], chats: [], bindings: [], deliveries: [], flows: [] });
  });
  const plugins = spyOn(inventory, 'watchPluginInventory').mockImplementation(noop);
  restores.push(() => watch.mockRestore(), () => plugins.mockRestore());
  const monitor: ChannelMonitorProps = { target: props.target, revision: 0, workspaces: [], onOpenThread: noop,
    onShowActions: noop, onOpenAccount: noop };
  // @ts-expect-error 监看入口不能接入库存管理
  const invalidPanel: ChannelMonitorProps = { ...monitor, channelPlugins };
  // @ts-expect-error 设置页必须提供库存与激活动作
  const incomplete: ChannelSettingsProps = { target: props.target, revision: 0, onShowActions: noop, onInstallPlugins: noop };
  void invalidPanel; void incomplete;
  let panel!: ReactTestRenderer;
  await act(async () => { panel = create(<WarmConfirmProvider><ChannelMonitorPanel {...monitor} /></WarmConfirmProvider>); });
  expect(watch).toHaveBeenCalledTimes(1);
  expect(plugins).not.toHaveBeenCalled();
  const settings = await mount({ ...props, page: 'channels', channelPlugins, onInstallPlugins: noop });
  expect(watch).toHaveBeenCalledTimes(2);
  expect(plugins).toHaveBeenCalledTimes(1);
  await act(async () => panel.unmount());
  expect(watch.mock.calls.map(call => call[1].aborted)).toEqual([true, false]);
  expect(plugins.mock.calls[0][1].aborted).toBe(false);
  await act(async () => settings.unmount());
  expect(watch.mock.calls.map(call => call[1].aborted)).toEqual([true, true]);
  expect(plugins.mock.calls[0][1].aborted).toBe(true);
});

test('监看 A 保留卸载账号，设置 B 断线后清除库存，切到 C 遇到拒绝不接受 B 的迟到结果', async () => {
  const channels = await import('../../../api/gateway/channels');
  const watch = spyOn(channels, 'watchChannelSnapshot').mockImplementation(async (target, _signal, accept) => {
    accept(ChannelSnapshotDTO.fromJSON({ gateway_id: target.gateway_id, revision: '1', configuration_revision: 'initial',
      accounts: target.gateway_id === 'A' ? [{ account_id: 'kept', display_name: '保留账号', connection_state: 'unavailable',
        provider: { package_id: 'removed', plugin_id: 'gone', provider_id: 'retired' } }] : [] }));
  });
  const plugins = spyOn(inventory, 'watchPluginInventory').mockImplementation(async (target, _signal, accept) => {
    if (target.gateway_id === 'C') throw new Error('库存读取被拒绝');
    accept(PluginInventoryResultDTO.fromJSON({ gateway_id: target.gateway_id }));
  });
  restores.push(() => watch.mockRestore(), () => plugins.mockRestore());
  let panel!: ReactTestRenderer;
  await act(async () => {
    panel = create(<WarmConfirmProvider><ChannelMonitorPanel target={{ gateway_id: 'A' }} revision={0}
      workspaces={[]} onOpenThread={noop} onShowActions={noop} onOpenAccount={noop} /></WarmConfirmProvider>);
  });
  const options = (id: string) => ({ ...props, page: 'channels' as const, target: { gateway_id: id },
    channelPlugins, onInstallPlugins: noop });
  const settings = await mount(options('B'));
  try {
    const content = () => JSON.stringify(settings.toJSON());
    expect(content()).toContain(t('channels.emptyTitle'));
    const [, signal, receive, disconnected] = plugins.mock.calls[0];
    await act(async () => disconnected!());
    expect(content()).not.toContain(t('channels.emptyTitle'));
    const late = () => receive(PluginInventoryResultDTO.fromJSON({ gateway_id: 'B' }));
    await act(async () => late());
    expect(content()).toContain(t('channels.emptyTitle'));
    const change = (id: string) => act(async () => {
      settings.update(<WarmConfirmProvider><GatewaySettingsContent {...options(id)} /></WarmConfirmProvider>);
    });
    await change('C');
    expect(signal.aborted).toBe(true);
    await act(async () => late());
    expect(content()).toContain('库存读取被拒绝');
    expect(content()).not.toContain(t('channels.emptyTitle'));
    expect(JSON.stringify(panel.toJSON())).toContain('保留账号');
    await change('A');
    expect(content()).toContain('保留账号');
    expect(content()).not.toContain(t('channels.emptyTitle'));
    expect(plugins.mock.calls.map(([target]) => target.gateway_id)).toEqual(['B', 'C', 'A']);
  } finally {
    await act(async () => settings.unmount());
    expect(watch.mock.calls.map(call => call[1].aborted)).toEqual([false, true, true, true]);
    expect(plugins.mock.calls.every(call => call[1].aborted)).toBe(true);
    await act(async () => panel.unmount());
  }
});
