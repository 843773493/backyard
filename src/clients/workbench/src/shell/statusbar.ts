import { Disposable, MutableDisposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { truncate } from '../../upstream/src/vs/base/common/strings.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IStatusbarService, StatusbarAlignment, type IStatusbarEntryAccessor } from '../../upstream/src/vs/workbench/services/statusbar/browser/statusbar.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { t } from '../../../shared/core/i18n/index.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { captureSearchOwner } from '../search/target.js';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';
import { breakpointSelectionLabel, onBreakpointSelectionChanged } from '../debug/breakpoints.js';
import { ThreadInput } from '../sessions/threadInput.js';
import { AutomationInput } from '../automation/input.js';
import { EditorResourceAccessor, SideBySideEditor } from '../../upstream/src/vs/workbench/common/editor.js';

/** 状态栏只投影已有上下文，不发请求或维护另一份连接状态。 */
class HarnessStatusbar extends Disposable {
  private readonly target = this._register(new MutableDisposable<IStatusbarEntryAccessor>());
  private readonly workspace = this._register(new MutableDisposable<IStatusbarEntryAccessor>());
  private readonly thread = this._register(new MutableDisposable<IStatusbarEntryAccessor>());
  private readonly debugBreakpoints = this._register(new MutableDisposable<IStatusbarEntryAccessor>());
  private readonly editorLabel = this._register(new MutableDisposable());

  constructor(
    @IStatusbarService private readonly statusbar: IStatusbarService,
    @IEditorService private readonly editors: IEditorService,
  ) {
    super();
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
    const scope = t(selection.scope === 'thread' ? 'workbench.debug.threadConfigurations' : 'workbench.debug.workspace');
    const label = t('workbench.debug.breakpointScopeLabel', selection.name);
    const detail = t(selection.ready ? 'workbench.debug.breakpointScopeHint' : 'workbench.debug.breakpointScopeUnavailable',
      scope, selection.owner);
    const entry = {
      name: t('workbench.debug.breakpointScope'), text: `$(debug-breakpoint) ${truncate(label, 30)}`,
      ariaLabel: `${label} · ${detail}`, tooltip: `${label}
${detail}`, command: 'boxteam.debug.manage',
    };
    if (this.debugBreakpoints.value) this.debugBreakpoints.value.update(entry);
    else this.debugBreakpoints.value = this.statusbar.addEntry(entry, 'boxteam.status.debugBreakpoints', StatusbarAlignment.RIGHT, 20);
  }

  private update(): void {
    const snapshot = workspaceContext.getSnapshot();
    let workspace = snapshot.workspaces.find(item => gatewayWorkspaceKey(item) === snapshot.activeId);
    // 业务编辑器优先于导航的活动工作区；设置等全局编辑器沿用导航上下文。
    const resource = EditorResourceAccessor.getCanonicalUri(this.editors.activeEditor, { supportSideBySide: SideBySideEditor.PRIMARY });
    const hasOwner = this.editors.activeEditor instanceof ThreadInput || this.editors.activeEditor instanceof AutomationInput
      || ['boxteam-file', 'boxteam-git-comparison', 'boxteam-source'].includes(resource?.scheme ?? '');
    if (!snapshot.loading && !snapshot.error && snapshot.gatewayId && (workspace || hasOwner)) {
      const owner = captureSearchOwner(this.editors, this.editors.activeEditor);
      workspace = snapshot.workspaces.find(item => item.gateway_id === owner.gatewayId && item.workspace_id === owner.workspaceId);
    }
    const remoteWorkspace = workspace?.connection_kind === 'remote_gateway' ? workspace : undefined;
    const connections = remoteWorkspace?.remote_gateways.filter(item => item.gateway_id === remoteWorkspace.gateway_id) ?? [];
    const remote = !!remoteWorkspace;
    const label = connections.length === 1 ? connections[0].name : t('statusbar.connection');
    const description = t('statusbar.connectionLabel', remote ? connections.map(item => item.name).join(' / ') || remoteWorkspace.gateway_id : t('workbench.managementTarget.local'));
    const error = snapshot.error ?? workspace?.connection_error;
    const targetEntry = {
      name: t('statusbar.connection'), text: `${error ? '$(warning)' : snapshot.loading ? '$(loading~spin)' : remote ? '$(remote)' : '$(plug)'} ${truncate(label, 24)}`,
      ariaLabel: description,
      tooltip: [description, t(remote ? 'statusbar.connectionRemoteHint' : 'statusbar.connectionLocalHint'), error].filter(Boolean).join('\n'),
      command: remoteWorkspace
        ? { id: 'boxteam.gateway.menu', title: t('statusbar.connection'), arguments: [connections.map(item => item.gateway_connection_id)] }
        : 'boxteam.gateway.menu',
      kind: error ? 'warning' as const : remote ? 'remote' as const : 'standard' as const,
    };
    if (this.target.value) this.target.value.update(targetEntry);
    else this.target.value = this.statusbar.addEntry(targetEntry, 'boxteam.status.target', StatusbarAlignment.LEFT, 1000);

    if (workspace) {
      const owner = { gatewayId: workspace.gateway_id, workspaceId: workspace.workspace_id };
      const entry = {
        name: t('statusbar.workspace'), text: `$(folder) ${truncate(workspace.name, 28)}`,
        ariaLabel: t('statusbar.workspaceLabel', workspace.name, workspace.status),
        tooltip: t('statusbar.workspaceHint', workspace.name, workspace.status, workspace.workspace_id),
        command: { id: 'boxteam.workspace.details', title: t('statusbar.workspace'), arguments: [owner] },
        kind: workspace.status === 'ready' ? 'standard' as const : 'warning' as const,
      };
      if (this.workspace.value) this.workspace.value.update(entry);
      else this.workspace.value = this.statusbar.addEntry(entry, 'boxteam.status.workspace', StatusbarAlignment.LEFT, 100);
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
      else this.thread.value = this.statusbar.addEntry(entry, 'boxteam.status.thread', StatusbarAlignment.RIGHT, 10);
    } else this.thread.clear();
  }
}

registerWorkbenchContribution2('boxteam.statusbar', HarnessStatusbar, WorkbenchPhase.AfterRestored);
