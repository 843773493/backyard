import { ViewPane } from '../../../upstream/src/vs/workbench/browser/parts/views/viewPane.js';
import { IInstantiationService } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IEditorService } from '../../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IEditorGroupsService } from '../../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { IStorageService } from '../../../upstream/src/vs/platform/storage/common/storage.js';
import { ICommandService } from '../../../upstream/src/vs/platform/commands/common/commands.js';
import { NavigationSurface } from './navigationView.js';
import type { GatewayWorkspaceRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import type { WorkspaceActionHandlers } from '../../search/workspaceActions.js';
import type { SessionAction } from '../../search/sessionActions.js';
import type { SessionForkSourceSelection } from '../../../../web/src/hooks/shell/useSessionForkDialog.js';
import { t } from '../../../../shared/core/i18n/index.js';
import type { AddRemoteGatewayConnectionRequest, GatewayRuntimeGroupRequest } from '../../../../web/src/types/backend.js';
import type { SessionNavigationActions } from '../../../../web/src/components/panels/sessionPanels/AgentSessionsPanel.js';
import { Action2, MenuId, registerAction2 } from '../../../upstream/src/vs/platform/actions/common/actions.js';
import { ContextKeyExpr } from '../../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { Codicon } from '../../../upstream/src/vs/base/common/codicons.js';
import type { ServicesAccessor } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IViewsService } from '../../../upstream/src/vs/workbench/services/views/common/viewsService.js';
import { ILogService } from '../../../upstream/src/vs/platform/log/common/log.js';
import { toDisposable } from '../../../upstream/src/vs/base/common/lifecycle.js';

let navigationSurface: NavigationSurface | undefined;
let navigationPanes = 0;

function acquireNavigationSurface(instantiation: IInstantiationService) {
  // 两个原生栏共用目录和 outbox；单独隐藏任一栏时，另一栏继续使用同一个 owner。
  const surface = navigationSurface ??= instantiation.invokeFunction(accessor => {
    const log = accessor.get(ILogService);
    return new NavigationSurface(document.createElement('div'), accessor.get(IEditorService), accessor.get(IEditorGroupsService),
      accessor.get(INotificationService), accessor.get(IStorageService), accessor.get(ICommandService), message => log.error(message));
  });
  navigationPanes++;
  return { surface, lease: toDisposable(() => {
    if (--navigationPanes === 0) {
      navigationSurface = undefined;
      surface.dispose();
    }
  }) };
}

/** 原版视图只管理布局；完整导航及菜单复用既有 React 产品。 */
export class SessionNavigation extends ViewPane {
  private surface?: NavigationSurface;
  protected override renderBody(container: HTMLElement): void {
    super.renderBody(container);
    const { surface, lease } = acquireNavigationSurface(this.instantiationService);
    this.surface = surface;
    this._register(lease);
    surface.attach(container);
  }
  override focus(): void { super.focus(); this.surface?.focus(); }
  runNavigationAction(action: keyof SessionNavigationActions): Promise<void> {
    if (!this.surface) throw new Error(t('workbench.workspaceAction.navigationUnavailable'));
    return this.surface.runNavigationAction(action);
  }
  runWorkspaceAction(action: keyof WorkspaceActionHandlers, workspaceKey: string, assertAccess: () => void, request?: GatewayRuntimeGroupRequest): Promise<void> {
    if (!this.surface) throw new Error(t('workbench.workspaceAction.navigationUnavailable'));
    return this.surface.runWorkspaceAction(action, workspaceKey, assertAccess, request);
  }
  runGatewayAction(action: 'refresh' | AddRemoteGatewayConnectionRequest, assertAccess: () => void): Promise<void> {
    if (!this.surface) throw new Error(t('workbench.workspaceAction.navigationUnavailable'));
    return this.surface.runGatewayAction(action, assertAccess);
  }
  runSessionAction(action: SessionAction, sessionId: string, title: string, workspaceKey: string, assertAccess: () => void, source?: SessionForkSourceSelection): Promise<void> {
    if (!this.surface) throw new Error(t('workbench.sessionAction.navigationUnavailable'));
    return this.surface.runSessionAction(action, sessionId, title, workspaceKey, assertAccess, source);
  }
  revealFolder(target: GatewayWorkspaceRequestTarget, nodeId: string, focus: boolean): Promise<void> {
    if (!this.surface) throw new Error(t('quickAccess.sessionNavigationUnavailable'));
    return this.surface.revealFolder(target, nodeId, focus);
  }
}

export class ArchivedSessionsPane extends ViewPane {
  private mount?: HTMLElement;
  protected override renderBody(container: HTMLElement): void {
    super.renderBody(container);
    const { surface, lease } = acquireNavigationSurface(this.instantiationService);
    const mount = this.mount = surface.mountArchive(container);
    const update = () => surface.showArchive(this.isBodyVisible() ? mount : undefined);
    update();
    this._register(this.onDidChangeBodyVisibility(update));
    this._register(toDisposable(() => { surface.showArchive(); lease.dispose(); }));
  }
  override focus(): void {
    super.focus();
    this.mount?.querySelector<HTMLElement>('select, input, button')?.focus();
  }
}

const navigationActions = [
  ['createSession', 'navigation.sessions.new', Codicon.newFile, null],
  ['addWorkspace', 'navigation.workspace.add', Codicon.newFolder, 'navigation'],
  ['search', 'navigation.search.sessions', Codicon.search, 'navigation'],
  ['refresh', 'navigation.catalog.refresh', Codicon.refresh, '1_sessions'],
  ['collapseAll', 'navigation.filter.collapseAll', Codicon.collapseAll, '1_sessions'],
] as const;

for (const [order, [action, titleKey, icon, group]] of navigationActions.entries()) {
  registerAction2(class extends Action2 {
    constructor() {
      super({ id: `boxteam.sessions.${action}`, title: t(titleKey), icon,
        menu: group ? [MenuId.ViewTitle, MenuId.ViewTitleContext].map(id => ({ id,
          when: ContextKeyExpr.equals('view', 'boxteam.sessions'),
          group: id === MenuId.ViewTitle ? group : '1_sessions',
          order,
        })) : undefined,
      });
    }
    async run(accessor: ServicesAccessor): Promise<void> {
      const view = await accessor.get(IViewsService).openView<SessionNavigation>('boxteam.sessions', false);
      if (!view) throw new Error(t('workbench.workspaceAction.navigationUnavailable'));
      await view.runNavigationAction(action);
    }
  });
}
