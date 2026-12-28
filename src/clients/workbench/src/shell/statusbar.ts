import { Disposable, MutableDisposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { truncate } from '../../upstream/src/vs/base/common/strings.js';
import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IStatusbarService, StatusbarAlignment, type IStatusbarEntryAccessor } from '../../upstream/src/vs/workbench/services/statusbar/browser/statusbar.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { t } from '../../../shared/core/i18n/index.js';
import { createManagementTargetLifecycle, managementGateway, listManagementTargets, type ManagementTarget } from '../workspace/managementTarget.js';
import { INotificationService, Severity, type INotificationHandle } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { watchGatewayManagementTargets } from '../../../web/src/gatewayApi.js';
import type { GatewayManagementDirectoryDTO } from '@backyard/protocol/json/gateway/v2/public';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { failureSummary } from '../../../shared/core/failurePresentation.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { captureSearchOwner } from '../search/target.js';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';
import { breakpointSelectionLabel, onBreakpointSelectionChanged } from '../debug/breakpoints.js';
import { ThreadInput } from '../sessions/threadInput.js';
import { PersistentTasksInput } from '../persistentTasks/input.js';
import { EditorResourceAccessor, SideBySideEditor } from '../../upstream/src/vs/workbench/common/editor.js';

const gatewayMenuCommand = 'backyard.gateway.menu';

/** 状态栏只投影已有上下文，不发请求或维护另一份连接状态。 */
class HarnessStatusbar extends Disposable {
  private connections?: GatewayManagementDirectoryDTO;
  private interrupted = false;
  private readonly target = this._register(new MutableDisposable<IStatusbarEntryAccessor>());
  private readonly workspace = this._register(new MutableDisposable<IStatusbarEntryAccessor>());
  private readonly thread = this._register(new MutableDisposable<IStatusbarEntryAccessor>());
  private readonly debugBreakpoints = this._register(new MutableDisposable<IStatusbarEntryAccessor>());
  private readonly editorLabel = this._register(new MutableDisposable());

  constructor(
    @IStatusbarService private readonly statusbar: IStatusbarService,
    @IEditorService private readonly editors: IEditorService,
    @INotificationService notifications: INotificationService,
  ) {
    super();
    const observer = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let entryNotice: INotificationHandle | undefined;
    // 手动关闭后保留本次故障身份，入口恢复时也不重复打扰。
    const notices = new Map<string, INotificationHandle | undefined>();
    const clearTargets = () => {
      for (const [id, handle] of notices) {
        if (!handle) continue;
        notices.delete(id);
        handle.close();
      }
    };
    this._register(toDisposable(() => {
      observer.abort();
      clearTimeout(timer);
      entryNotice?.close();
      clearTargets();
      notices.clear();
    }));
    // 远端由 Gateway 对连续中断计时。入口由本窗口在首次中断时计时，等目录恢复再解除。
    void watchGatewayManagementTargets(0, directory => {
      clearTimeout(timer);
      entryNotice?.close();
      entryNotice = undefined;
      this.interrupted = false;
      this.connections = directory;
      const visible = new Set<string>();
      for (const item of directory.items) {
        if (item.status !== 'offline' && item.status !== 'blocked') continue;
        const id = JSON.stringify([directory.instance_id, item.gateway_connection_id, item.status]);
        visible.add(id);
        if (notices.has(id)) continue;
        const handle = notifications.notify({ severity: Severity.Warning,
          message: failureSummary(item.connection_error || t(`gateway.connections.status.${item.status}`), item.name) });
        notices.set(id, handle);
        handle.onDidClose(() => { if (notices.get(id) === handle) notices.set(id, undefined); });
      }
      for (const [id, handle] of notices) if (!visible.has(id)) { notices.delete(id); handle?.close(); }
      this.update();
    }, observer.signal, () => {
      if (this.interrupted) return;
      this.interrupted = true;
      clearTargets();
      this.update();
      timer = setTimeout(() => {
        entryNotice = notifications.notify({ severity: Severity.Warning,
          message: t('statusbar.connectionLabel', 'Gateway · ' + t('gateway.connections.status.offline')) });
      }, 40_000);
    }).catch(error => {
      if (!observer.signal.aborted) notifications.error(failureSummary(errorMessage(error), t('statusbar.connection')));
    });
    this._register(onBreakpointSelectionChanged(() => this.updateDebugBreakpoints()));
    this.updateDebugBreakpoints();
    this._register(toDisposable(workspaceContext.subscribe(() => this.update())));
    this._register(editors.onDidActiveEditorChange(() => {
      this.editorLabel.value = editors.activeEditor?.onDidChangeLabel(() => this.update());
      this.update();
    }));
    this.editorLabel.value = editors.activeEditor?.onDidChangeLabel(() => this.update());
    this.update();
  }

  private updateDebugBreakpoints(): void {
    const selection = breakpointSelectionLabel();
    if (!selection) { this.debugBreakpoints.clear(); return; }
    const scope = t('workbench.debug.workspace');
    const label = t('workbench.debug.breakpointScopeLabel', selection.name);
    const detail = t(selection.ready ? 'workbench.debug.breakpointScopeHint' : 'workbench.debug.breakpointScopeUnavailable',
      scope, selection.owner);
    const entry = {
      name: t('workbench.debug.breakpointScope'), text: `$(debug-breakpoint) ${truncate(label, 30)}`,
      ariaLabel: `${label} · ${detail}`, tooltip: `${label}
${detail}`, command: 'backyard.debug.manage',
    };
    if (this.debugBreakpoints.value) this.debugBreakpoints.value.update(entry);
    else this.debugBreakpoints.value = this.statusbar.addEntry(entry, 'backyard.status.debugBreakpoints', StatusbarAlignment.RIGHT, 20);
  }

  private update(): void {
    const snapshot = workspaceContext.getSnapshot();
    let workspace = snapshot.workspaces.find(item => gatewayWorkspaceKey(item) === snapshot.activeId);
    // 业务编辑器优先于导航的活动工作区；设置等全局编辑器沿用导航上下文。
    const resource = EditorResourceAccessor.getCanonicalUri(this.editors.activeEditor, { supportSideBySide: SideBySideEditor.PRIMARY });
    const hasOwner = this.editors.activeEditor instanceof ThreadInput || this.editors.activeEditor instanceof PersistentTasksInput
      || ['backyard-file', 'backyard-git-comparison', 'backyard-source'].includes(resource?.scheme ?? '');
    if (!snapshot.loading && !snapshot.error && snapshot.gatewayId && (workspace || hasOwner)) {
      const owner = captureSearchOwner(this.editors, this.editors.activeEditor);
      workspace = snapshot.workspaces.find(item => item.gateway_id === owner.gatewayId && item.workspace_id === owner.workspaceId);
    }
    const remoteWorkspace = workspace?.connection_kind === 'remote_gateway' ? workspace : undefined;
    const connections = remoteWorkspace?.remote_gateways.filter(item => item.gateway_id === remoteWorkspace.gateway_id) ?? [];
    const remote = !!remoteWorkspace;
    const label = connections.length === 1 ? connections[0].name : t('statusbar.connection');
    const description = t('statusbar.connectionLabel', remote ? connections.map(item => item.name).join(' / ') || remoteWorkspace.gateway_id : t('workbench.managementTarget.local'));
    const active = this.connections?.items.filter(item => connections.some(c => c.gateway_connection_id === item.gateway_connection_id));
    const unavailable = active?.length && !active.some(item => item.status === 'connected') ? active[0] : undefined;
    const phase = this.interrupted ? 'reconnecting' : unavailable?.status;
    const error = snapshot.error ?? unavailable?.connection_error ?? workspace?.connection_error;
    const targetEntry = {
      name: t('statusbar.connection'), text: `${phase === 'reconnecting' || phase === 'connecting' ? '$(loading~spin)' : error ? '$(warning)' : snapshot.loading ? '$(loading~spin)' : remote ? '$(remote)' : '$(plug)'} ${truncate(label, 24)}${phase ? ` · ${t(`gateway.connections.status.${phase}`)}` : ''}`,
      ariaLabel: description,
      tooltip: [description, t(remote ? 'statusbar.connectionRemoteHint' : 'statusbar.connectionLocalHint'), error].filter(Boolean).join('\n'),
      command: remoteWorkspace
        ? { id: gatewayMenuCommand, title: t('statusbar.connection'), arguments: [connections.map(item => item.gateway_connection_id)] }
        : gatewayMenuCommand,
      kind: error ? 'warning' as const : remote ? 'remote' as const : 'standard' as const,
    };
    if (this.target.value) this.target.value.update(targetEntry);
    else this.target.value = this.statusbar.addEntry(targetEntry, 'backyard.status.target', StatusbarAlignment.LEFT, 1000);

    if (workspace) {
      const owner = { gatewayId: workspace.gateway_id, workspaceId: workspace.workspace_id };
      const status = workspace.starting ? t('gateway.workspace.startingWorkspace') : workspace.status;
      const entry = {
        name: t('statusbar.workspace'), text: `${workspace.starting ? '$(loading~spin)' : '$(folder)'} ${truncate(workspace.name, 28)}`,
        ariaLabel: t('statusbar.workspaceLabel', workspace.name, status),
        tooltip: t('statusbar.workspaceHint', workspace.name, status, workspace.workspace_id),
        command: { id: 'backyard.workspace.details', title: t('statusbar.workspace'), arguments: [owner] },
        kind: workspace.starting || workspace.status === 'ready' ? 'standard' as const : 'warning' as const,
      };
      if (this.workspace.value) this.workspace.value.update(entry);
      else this.workspace.value = this.statusbar.addEntry(entry, 'backyard.status.workspace', StatusbarAlignment.LEFT, 100);
    } else this.workspace.clear();

    const input = this.editors.activeEditor;
    if (input instanceof ThreadInput) {
      const entry = {
        name: t('statusbar.thread'), text: `$(comment-discussion) ${truncate(input.getName(), 24)}`,
        ariaLabel: t('statusbar.threadLabel', input.getName()),
        tooltip: t('statusbar.threadHint', input.getName(), input.owner.sessionId, input.owner.threadId),
        role: 'status',
      };
      if (this.thread.value) this.thread.value.update(entry);
      else this.thread.value = this.statusbar.addEntry(entry, 'backyard.status.thread', StatusbarAlignment.RIGHT, 10);
    } else this.thread.clear();
  }
}

// 先登记窗口共用的管理目录观察，恢复中的编辑器才能在首个远端请求前等待目录首帧。
registerWorkbenchContribution2('backyard.statusbar', HarnessStatusbar, WorkbenchPhase.BlockRestore);

registerAction2(class extends Action2 {
  constructor() { super({ id: gatewayMenuCommand, title: { value: t('gateway.control.connections'), original: 'Remote Connections' }, f1: false }); }
  async run(accessor: ServicesAccessor, connectionIds?: readonly string[]): Promise<void> {
    const quick = accessor.get(IQuickInputService), commands = accessor.get(ICommandService);
    await workspaceContext.ensureGatewayReady();
    const lifetime = createManagementTargetLifecycle(t('workbench.managementTarget.accessChanged'));
    try {
      const targets = await listManagementTargets(lifetime.signal); lifetime.check();
      if (connectionIds) {
        const connections = targets.filter(target => target.gateway_connection_id && connectionIds.includes(target.gateway_connection_id));
        if (!connections.length) throw new Error(t('gateway.connections.ownerUnavailable'));
        const target = connections.length === 1 ? connections[0] : (await quick.pick(connections.map(connection => ({
          label: connection.name, description: connection.ssh_config_host ?? connection.host,
          detail: connection.connection_error, connection,
        })), { title: t('statusbar.connectionRemoteHint') }, lifetime.token))?.connection;
        lifetime.check();
        if (target?.gateway_connection_id) {
          await commands.executeCommand('backyard.settings.openTarget', managementGateway('settings', lifetime.entryGatewayId),
            { source_scope: 'gateway' }, { settingsCategory: 'connections', managementPage: 'connections',
              revealConnection: { id: target.gateway_connection_id } });
        }
        return;
      }
      const choices = [
        { label: '$(plug) ' + t('gateway.control.connections'), command: 'backyard.gateway.connections', target: undefined as ManagementTarget | undefined },
        { label: '$(shield) ' + t('gateway.control.connectionsAndCredentials'), command: 'backyard.gateway.credentials', target: undefined },
        { label: '$(pulse) ' + t('gateway.control.runtime'), command: 'backyard.gateway.runtime', target: undefined },
        { label: '$(output) ' + t('gateway.control.diagnostics'), command: 'backyard.gateway.diagnostics', target: undefined },
        ...targets.filter(item => item.connection_kind === 'remote_gateway').map(target => ({ label: '$(remote) ' + target.name,
          description: target.connection_error ?? '', command: 'backyard.gateway.diagnostics', target })),
      ];
      const selected = await quick.pick(choices, { title: t('gateway.control.connections'), placeHolder: t('gateway.control.connectionsDescription') }, lifetime.token);
      lifetime.check();
      if (selected) await commands.executeCommand(selected.command, selected.target);
    } finally { lifetime.dispose(); }
  }
});
