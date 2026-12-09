import { expect, test } from 'bun:test';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import type { GatewayWorkspace } from '../../../types/backend';
import GatewayBackendRuntimePanel from './GatewayBackendRuntimePanel';

const noop = async () => {};
test('工作区运行管理只展示所属完整 Backend 组，操作仍使用原组目标', async () => {
  const workspace = (id: string, generation: string, members: string[]): GatewayWorkspace => ({
    gateway_id: 'gateway_local', workspace_id: id, name: `工作区-${id}`, backend_url: 'http://127.0.0.1:8010',
    connection_kind: 'local', status: 'ready', managed: true, removable: true, runtime_action: 'start_managed_backend',
    services: {}, active: false, system_default: false,
    checked_at: '', backend_generation: generation, affected_workspace_ids: members, parent_workspace: undefined, remote_gateways: [],
  });
  const calls: string[] = [];
  const workspaces = [
    workspace('a', 'shared', ['a', 'b']), workspace('b', 'shared', ['a', 'b']), workspace('c', 'other', ['c']),
    { ...workspace('external', '', []), managed: false, backend_generation: undefined },
  ];
  let forceRestart: (() => Promise<void>) | undefined;
  const props = { workspaces, workspaceKey: JSON.stringify(['gateway_local', 'b']),
    onStart: noop, onStop: noop, onSafeRestart: async (id: string) => { calls.push(id); },
    onForceRestart: async (id: string) => { calls.push('force:' + id); },
    onShowForceRestart: (_anchor: HTMLElement, run: () => Promise<void>) => { forceRestart = run; } };
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<GatewayBackendRuntimePanel {...props} />); });
  try {
    const groups = renderer.root.findAllByType('article');
    expect(groups).toHaveLength(1);
    expect(JSON.stringify(groups[0].findByType('h2').children)).toContain('工作区-a');
    expect(JSON.stringify(groups[0].findAllByType('li').map(item => item.children))).toContain('工作区-b');
    expect(JSON.stringify(renderer.toJSON())).not.toContain('工作区-c');
    const restart = renderer.root.findAllByType('button').find(button => button.children.join('') === '安全重启')!;
    await act(async () => { await restart.props.onClick(); });
    expect(calls).toEqual([JSON.stringify(['gateway_local', 'a'])]);
    expect(renderer.root.findAllByType('button').some(button => button.children.join('') === '强制重启')).toBe(false);
    const menu = renderer.root.findAllByType('button').find(button => button.props['aria-haspopup'] === 'menu')!;
    await act(async () => { menu.props.onClick({ currentTarget: {} }); });
    expect(calls).toHaveLength(1);
    await act(async () => { await forceRestart!(); });
    expect(calls[1]).toBe('force:' + JSON.stringify(['gateway_local', 'a']));
    await act(async () => { renderer.update(<GatewayBackendRuntimePanel {...props} workspaceKey={JSON.stringify(['gateway_local', 'c'])} />); });
    expect(renderer.root.findByType('h2').children.join('')).toBe('工作区-c');
    await act(async () => { renderer.update(<GatewayBackendRuntimePanel {...props} workspaceKey={JSON.stringify(['gateway_local', 'external'])} />); });
    expect(renderer.root.findAllByType('button')).toHaveLength(0);
    expect(renderer.root.findByType('p').children.join('')).toBe('所选工作区不由此 Gateway 托管。');
  } finally { await act(async () => renderer.unmount()); }
});
