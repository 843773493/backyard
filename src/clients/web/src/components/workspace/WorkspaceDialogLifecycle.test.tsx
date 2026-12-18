import { expect, test } from 'bun:test';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { t } from '../../../../shared/core/i18n/index.js';
import { gatewayWorkspaceKey } from '../../api/workspaceIdentity';
import type { GatewayWorkspace } from '../../types/backend';
import WorkspaceDetailsDialog from './WorkspaceDetailsDialog';
import WorkspaceRenameDialog from './WorkspaceRenameDialog';

for (const name of ['WorkspaceRenameDialog', 'WorkspaceDetailsDialog']) {
  for (const result of ['success', 'failure']) test(`${name} 的 A→B→A 不接受旧 A 的${result}回执`, async () => {
    const pending = Promise.withResolvers<string>();
    const workspaces = ['A', 'B'].map<GatewayWorkspace>(id => ({ gateway_id: 'gateway-original', workspace_id: id, name: id,
      status: 'offline', connection_kind: 'local', backend_url: '', active: false, managed: true, removable: false,
      system_default: false, checked_at: '2026-12-06T00:00:00Z', services: {}, affected_workspace_ids: [], remote_gateways: [] }));
    let closes = 0, calls = 0, renderer!: ReactTestRenderer;
    const operation = () => { calls++; return calls === 1 ? pending.promise : Promise.resolve('saved'); };
    const onClose = () => { closes++; };
    const element = (index: number) => name === 'WorkspaceRenameDialog'
      ? <WorkspaceRenameDialog workspace={workspaces[index]} onClose={onClose} onSubmit={operation} />
      : <WorkspaceDetailsDialog target={{ workspaceKey: gatewayWorkspaceKey(workspaces[index]), entryGatewayId: 'entry' }}
        workspaces={workspaces} onClose={onClose} onOpen={async () => {}} onRename={() => {}} onRemove={() => {}}
        onOpenSettings={async () => {}} onOpenLogs={async () => { await operation(); }} />;
    const submit = () => name === 'WorkspaceRenameDialog'
      ? renderer.root.findByType('form').props.onSubmit({ preventDefault() {} })
      : renderer.root.findAllByType('button').find(button => button.props['aria-label'] === t('gateway.workspaceDetails.logs'))!.props.onClick();
    await act(async () => { renderer = create(element(0)); });
    try {
      await act(async () => { submit(); });
      await act(async () => { renderer.update(element(1)); });
      await act(async () => { renderer.update(element(0)); });
      await act(async () => {
        if (result === 'success') pending.resolve('old'); else pending.reject(new Error('旧 A 的完整失败原因'));
      });
      expect(closes).toBe(0);
      expect(renderer.root.findAllByProps({ role: 'alert' })).toHaveLength(0);
      await act(async () => { submit(); });
      expect(calls).toBe(2);
      expect(closes).toBe(1);
    } finally { act(() => renderer.unmount()); }
  });
}
