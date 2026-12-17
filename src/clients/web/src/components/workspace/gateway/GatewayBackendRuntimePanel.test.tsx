import { expect, test } from 'bun:test';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import type { GatewayWorkspace } from '../../../types/backend';
import GatewayBackendRuntimePanel from './GatewayBackendRuntimePanel';

test('后端操作位于标题区，工作区操作位于所选工作区行', async () => {
  const workspace = (id: string, generation: string, members: string[]): GatewayWorkspace => ({
    gateway_id: 'gateway_local', workspace_id: id, name: `工作区-${id}`, backend_url: 'http://127.0.0.1:8010',
    connection_kind: 'local', status: 'ready', managed: true, removable: true, runtime_action: 'start_managed_backend',
    services: {}, active: false, system_default: false,
    checked_at: '', backend_generation: generation, affected_workspace_ids: members, parent_workspace: undefined, remote_gateways: [],
  });
  const calls: string[] = [];
  const workspaces = [
    { ...workspace('a', 'shared', ['a', 'b']), system_default: true }, workspace('b', 'shared', ['a', 'b']), workspace('c', 'other', ['c']),
    { ...workspace('external', '', []), managed: false, backend_generation: undefined },
  ];
  let forceRestart: (() => Promise<void>) | undefined;
  const props = { workspaces, workspaceKey: JSON.stringify(['gateway_local', 'b']),
    onLoadWorkspace: async (key: string) => { calls.push('load:' + key); },
    onUnloadWorkspace: async (key: string) => { calls.push('unload:' + key); },
    onSafeRestartBackend: async (key: string) => { calls.push(key); },
    onForceRestartBackend: async (key: string) => { calls.push('force:' + key); },
    onShowForceRestart: (_anchor: HTMLElement, run: () => Promise<void>) => { forceRestart = run; } };
  let renderer!: ReactTestRenderer;
  await act(async () => { renderer = create(<GatewayBackendRuntimePanel {...props} />); });
  try {
    const backends = renderer.root.findAllByType('article');
    expect(backends).toHaveLength(1);
    expect(backends[0].findByType('h2').children).toEqual(['工作区后端']);
    const rows = backends[0].findAllByType('li');
    expect(rows.map(item => item.findAllByType('span')[0].children.join(''))).toEqual(['工作区-a', '工作区-b']);
    expect(rows[0].findAllByType('button')).toHaveLength(0);
    const selectedRow = rows[1];
    expect(selectedRow.props['aria-current']).toBe(true);
    expect(JSON.stringify(renderer.toJSON())).not.toContain('工作区-c');
    const backendHeader = backends[0].findByType('header');
    const restart = backendHeader.findAllByType('button').find(button => button.findAllByType('span').some(span => span.children.join('') === '安全重启后端'))!;
    await act(async () => { await restart.props.onClick(); });
    expect(calls).toEqual([JSON.stringify(['gateway_local', 'b'])]);
    expect(renderer.root.findAllByType('button').some(button => button.findAllByType('span').some(span => span.children.join('') === '强制重启后端'))).toBe(false);
    const menu = backendHeader.findAllByType('button').find(button => button.props['aria-haspopup'] === 'menu')!;
    await act(async () => { menu.props.onClick({ currentTarget: {} }); });
    expect(calls).toHaveLength(1);
    await act(async () => { await forceRestart!(); });
    expect(calls[1]).toBe('force:' + JSON.stringify(['gateway_local', 'b']));
    const unload = selectedRow.findByType('button');
    expect(unload.findAllByType('span').at(-1)?.children).toEqual(['卸载工作区']);
    await act(async () => { await unload.props.onClick(); });
    expect(calls[2]).toBe('unload:' + JSON.stringify(['gateway_local', 'b']));
    const offlineWorkspaces = workspaces.map(workspace => ({ ...workspace, status: 'offline' as const }));
    await act(async () => { renderer.update(<GatewayBackendRuntimePanel {...props} workspaces={offlineWorkspaces} />); });
    const startBackend = renderer.root.findByType('header').findAllByType('button').find(button => button.findAllByType('span').some(span => span.children.join('') === '启动后端'))!;
    await act(async () => { await startBackend.props.onClick(); });
    expect(calls[3]).toBe('load:' + JSON.stringify(['gateway_local', 'a']));
    await act(async () => { renderer.update(<GatewayBackendRuntimePanel {...props} workspaceKey={JSON.stringify(['gateway_local', 'c'])} />); });
    expect(renderer.root.findByType('li').findAllByType('span')[0].children).toEqual(['工作区-c']);
    expect(JSON.stringify(renderer.toJSON())).toContain('已加载 1 个工作区');
    await act(async () => { renderer.update(<GatewayBackendRuntimePanel {...props} workspaceKey={JSON.stringify(['gateway_local', 'external'])} />); });
    expect(renderer.root.findAllByType('button')).toHaveLength(0);
    expect(renderer.root.findByType('p').children.join('')).toBe('所选工作区不由此 Gateway 托管。');
  } finally { await act(async () => renderer.unmount()); }
});
