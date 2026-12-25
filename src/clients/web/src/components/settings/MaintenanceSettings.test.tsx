import { afterEach, expect, mock, test } from 'bun:test';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import type { GatewayMaintenanceStatus, GatewayMaintenanceUnit } from '../../types/maintenance.js';
import { MaintenanceSettings } from './MaintenanceSettings.js';

let view: ReactTestRenderer;
afterEach(() => act(() => view?.unmount()));

const status = (
  units: GatewayMaintenanceUnit[], extra: Partial<GatewayMaintenanceStatus> = {},
): GatewayMaintenanceStatus => ({ units, paused: false, pause_action: null, source_failures: [], ...extra });

const unit = (overrides: Partial<GatewayMaintenanceUnit>): GatewayMaintenanceUnit => ({
  owner_id: 'gateway_state', tier: 'schema', resource: 'gateway', workspace_id: null, workspace_name: null,
  current: '20', target: '21', state: 'pending', error: null, blocked_by: [], can_retry: false, ...overrides,
});

async function settle() {
  await act(async () => { await Promise.resolve(); });
}

test('展示 Gateway 与工作区单元，并按状态给出类名', async () => {
  const load = mock(async () => status([
    unit({ current: '21', target: '21', state: 'current' }),
    unit({ owner_id: 'workspace_state', resource: 'workspace', workspace_id: 'ws-1',
      workspace_name: '演示工作区', current: null, target: '29' }),
  ], { source_failures: [{ workspace_id: 'ws-2', workspace_name: '离线工作区', error: '管理路由已失效' }] }));
  act(() => { view = create(<MaintenanceSettings load={load} />); });
  await settle();
  const rows = view.root.findAllByType('tr').slice(1);
  expect(rows).toHaveLength(2);
  const text = rows.map(row => row.findAllByType('td')[0].props.children);
  expect(text).toEqual(['gateway_state', 'workspace_state']);
  const states = rows.map(row => row.findAllByType('td')[4].props.className);
  expect(states).toEqual([
    'maintenance-state maintenance-state-current',
    'maintenance-state maintenance-state-pending',
  ]);
  expect(rows[1].findAllByType('td')[2].props.children).toBe('演示工作区');
  const trigger = view.root.findAllByType('button').find(item => item.props['aria-haspopup'] === 'dialog')!;
  expect(trigger.props['aria-label']).toContain('1 个工作区不可用');
  act(() => trigger.props.onClick());
  expect(view.root.findByProps({ className: 'panel-feedback-message' }).children.join('')).toContain('离线工作区');
  expect(view.root.findByProps({ className: 'panel-feedback-message' }).children.join('')).toContain('管理路由已失效');
});

test('加载失败显示错误，点击刷新重新读取', async () => {
  const load = mock(async (signal: AbortSignal) => {
    void signal;
    if (load.mock.calls.length === 1) throw new Error('gateway 不可达');
    return status([unit({ current: '21', target: '21', state: 'current' })]);
  });
  act(() => { view = create(<MaintenanceSettings load={load} />); });
  await settle();
  expect(view.root.findAllByType('p').some(node => node.props.role === 'alert')).toBe(true);
  act(() => { view.root.findByType('button').props.onClick(); });
  await settle();
  expect(load.mock.calls.length).toBe(2);
  expect(view.root.findAllByType('tr')).toHaveLength(2);
  expect(view.root.findAllByType('p').some(node => node.props.role === 'alert')).toBe(false);
});

test('没有单元时显示空状态而不是空表格', async () => {
  const load = mock(async () => status([]));
  act(() => { view = create(<MaintenanceSettings load={load} />); });
  await settle();
  expect(view.root.findAllByType('table')).toHaveLength(0);
  expect(view.root.findAllByType('p').some(node => typeof node.props.children === 'string')).toBe(true);
});

test('未结清依赖在状态列明确标出，且不改变本单位状态类名', async () => {
  const load = mock(async () => status([
    unit({ owner_id: 'workspace_config', current: 'unsettled', target: 'settled', state: 'pending' }),
    unit({ owner_id: 'workspace_state', current: '29', target: '29', state: 'current',
      blocked_by: ['workspace_config'] }),
  ]));
  act(() => { view = create(<MaintenanceSettings load={load} />); });
  await settle();
  const rows = view.root.findAllByType('tr').slice(1);
  expect(rows).toHaveLength(2);
  const dependent = rows[1].findAllByType('td')[4];
  expect(dependent.props.className).toBe('maintenance-state maintenance-state-current');
  expect(dependent.findAllByType('div')[0].props.children.join('')).toContain('workspace_config');
});

test('只执行原 owner 提供的动作，在同一个面板消费回执', async () => {
  const retention = unit({ owner_id: 'bundled_plugin_retention', tier: 'content', current: null, target: null,
    state: 'error', error: '清理失败', can_retry: true });
  const preview = unit({ state: 'error', error: '只读预检失败' });
  const load = mock(async () => status([preview, retention], { pause_action: 'pause' }));
  const pending: GatewayMaintenanceUnit = { ...retention, can_retry: false, error: null, state: 'pending' };
  const retry = mock(async (_ownerId: string) => pending);
  const pause = mock(async (_paused: boolean) => ({
    units: [{ ...pending, state: 'paused' as const }], paused: true, pause_action: 'resume' as const,
  }));
  act(() => { view = create(<MaintenanceSettings load={load} pause={pause} retry={retry} />); });
  await settle();
  const buttons = () => view.root.findAllByType('button');
  expect(buttons().map(button => button.props.children)).toContain('暂停自动维护');
  expect(buttons().filter(button => button.props.children === '重试')).toHaveLength(1);
  const retryButton = buttons().find(button => button.props.children === '重试');
  expect(retryButton).toBeDefined();
  await act(async () => { await retryButton!.props.onClick(); });
  expect(retry.mock.calls).toEqual([['bundled_plugin_retention']]);
  const pauseButton = buttons().find(button => button.props.children === '暂停自动维护');
  await act(async () => { await pauseButton!.props.onClick(); });
  expect(pause.mock.calls).toEqual([[true]]);
  expect(buttons().map(button => button.props.children)).toContain('继续自动维护');
  expect(buttons().some(button => button.props.children === '重试')).toBe(false);
  expect(view.root.findAllByType('tr')).toHaveLength(3);
  expect(view.root.findAllByType('td')[9].props.className).toBe('maintenance-state maintenance-state-paused');
  expect(load.mock.calls).toHaveLength(1);
});
