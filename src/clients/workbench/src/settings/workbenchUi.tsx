import { raceTimeout } from '../../upstream/src/vs/base/common/async.js';
import { flushSync } from 'react-dom';
import { registerClientAction } from '../../../web/src/api/clientActions.js';
import { addManagedGatewayWorkspace } from '../../../web/src/gatewayApi.js';
import WorkspaceAddDialog from '../../../web/src/components/workspace/WorkspaceAddDialog.js';
import GatewayConnectionsPanel from '../../../web/src/components/workspace/gateway/GatewayConnectionsPanel.js';
import WarmConfirmProvider from '../../../web/src/components/shell/WarmConfirmProvider.js';
import type { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { Severity, type INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import type { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { t } from '../../../shared/core/i18n/index.js';
import { ReplyNotificationSettings } from '../notifications/replyNotificationSettings.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { ReactSurface } from '../react/surface.js';
import { productStyles } from '../react/productStyles.js';
import { updateBridge } from '../host/code-oss/installedUpdateBridge.js';
import { mountInstallationUpdate } from '../shell/installationUpdateView.js';
import styles from './management/management.css?text';
import { newRef, UiControls } from './uiControls.js';

type Receipt = Record<string, unknown>;
type View = { release(): void; renew(): void; controls?: UiControls; receipt?: Receipt; pending?: Promise<void>; busy?: boolean };

function Connections({ gateway, valid, manual }: { gateway: string; valid: () => boolean; manual: () => void }) {
  return <WarmConfirmProvider>
    <button type="button" onClick={manual}>{t('gateway.connection.addSsh')}</button>
    <GatewayConnectionsPanel apiPort={0} gatewayId={gateway} workspaces={workspaceContext.getSnapshot().workspaces}
      revision={0} adding={false} onCloseAdd={() => {}}
      onOpenConfiguration={async () => manual()} onOpenLogs={manual} onShowActions={manual}
      refreshWorkspaceDirectory={() => workspaceContext.refreshDirectory()}
      mutateWorkspaceDirectory={(operation, signal) => workspaceContext.runDirectoryTask(async () => {
        signal.throwIfAborted();
        if (!valid()) throw new Error(t('gateway.connections.accessChanged'));
        const result = await operation();
        if (valid()) workspaceContext.applyDirectory(result, undefined);
      })} />
  </WarmConfirmProvider>;
}

/** 独立文档隔离模态框、焦点与快捷键。只挂载产品自己的页面，沿当前窗口的服务保存。 */
export function registerWorkbenchUi(configuration: IConfigurationService, notifications: INotificationService, commands: ICommandService) {
  const views = new Map<string, View>();
  const unregister = registerClientAction('ui', async (args, context): Promise<Receipt> => {
    const { action, page, mode = 'isolated' } = args;
    const { signal } = context;
    if (action !== 'open') {
      const ref = String(args.view_ref), view = views.get(ref);
      if (!view) return { state: 'expired' };
      if (action === 'close') { view.release(); return { state: 'closed' }; }
      if (view.busy) return { state: 'busy' };
      view.renew();
      if (action === 'screenshot' || !view.controls) return { state: 'unsupported', reason: 'semantic_only' };
      view.busy = true;
      try {
        if (action === 'snapshot') {
          // 只等已提交操作的回执，不轮询目录，也不因观察超时重新提交。
          if (view.pending) await raceTimeout(view.pending, 4000);
          if (views.get(ref) !== view || signal.aborted) return { state: 'expired' };
          return { ...view.controls.snapshot(), receipt: view.receipt };
        }
        return await view.controls.act(args, context.begin, () => views.get(ref) === view && !signal.aborted);
      } finally { view.busy = false; }
    }
    const { gatewayId, workspaces } = workspaceContext.getSnapshot();
    if (!gatewayId) return { state: 'unavailable' };
    if (views.size >= 4) return { state: 'busy' };
    const bridge = updateBridge();
    if (page === 'updates' && !bridge) return { state: 'unsupported', reason: 'desktop_required' };
    if (mode === 'existing' ? page !== 'plugins' : !['notifications', 'add_workspace', 'connections', 'updates'].includes(String(page))) {
      return { state: 'unsupported', mode, page };
    }
    await context.begin();
    if (workspaceContext.getSnapshot().gatewayId !== gatewayId || signal.aborted) return { state: 'expired' };
    const ref = newRef();
    let timeout: ReturnType<typeof setTimeout>;
    const valid = () => views.has(ref) && !signal.aborted && workspaceContext.getSnapshot().gatewayId === gatewayId;
    const release = () => {
      if (!views.delete(ref)) return;
      clearTimeout(timeout);
      signal.removeEventListener('abort', release);
      stop();
      view.controls?.dispose();
      for (const close of disposers.reverse()) close();
    };
    const disposers: (() => void)[] = [];
    const stop = workspaceContext.subscribe(() => { if (!valid()) release(); });
    const view: View = { release, renew: () => { clearTimeout(timeout); timeout = setTimeout(release, 120000); } };
    views.set(ref, view);
    view.renew();
    signal.addEventListener('abort', release, { once: true });
    const manual = () => { view.receipt = { state: 'user_action_required', page }; };
    try {
      if (mode === 'existing') {
        const handle = notifications.prompt(Severity.Info, t('workbench.agentControl.active'), [
          { label: t('workbench.agentControl.stop'), run: release },
        ], { sticky: true, onCancel: release });
        const takeover = (event: Event) => { if (event.isTrusted) release(); };
        window.addEventListener('pointerdown', takeover, true);
        window.addEventListener('keydown', takeover, true);
        disposers.push(() => {
          window.removeEventListener('pointerdown', takeover, true);
          window.removeEventListener('keydown', takeover, true);
          handle.close();
        });
        await commands.executeCommand('backyard.plugins.openGateway', { gateway_id: gatewayId });
      } else {
        const frame = document.createElement('iframe');
        frame.inert = true;
        frame.title = t('workbench.agentControl.active');
        frame.style.cssText = 'position:fixed;left:-2048px;top:0;width:1024px;height:768px;border:none;pointer-events:none';
        document.body.append(frame);
        disposers.push(() => frame.remove());
        const root = frame.contentDocument!.body;
        root.style.cssText = 'height:100vh;margin:0';
        const theme = getComputedStyle(document.querySelector('.monaco-workbench')!);
        for (const key of theme) if (key.startsWith('--vscode-') || key.startsWith('--bkyd-')) root.style.setProperty(key, theme.getPropertyValue(key));
        if (page === 'updates' && bridge) {
          const update = mountInstallationUpdate(root, {
            read: () => bridge.installation(),
            async act(command) {
              if (!valid() || command !== 'start') throw new Error(t('gateway.connections.accessChanged'));
              const state = await bridge.state();
              if (!valid()) throw new Error(t('gateway.connections.accessChanged'));
              if (state.phase === 'available') await bridge.download();
              else if (state.phase === 'idle') await bridge.check();
              return bridge.installation();
            },
          }, { desktop: true, stream: true });
          disposers.push(() => update.dispose(), bridge.observe(() => { void update.refresh(); }));
          view.controls = new UiControls(root);
          await update.ready;
        } else {
          const surface = new ReactSurface(root, [...productStyles, styles]);
          disposers.push(() => surface.dispose());
          view.controls = new UiControls(surface.content.getRootNode() as ShadowRoot);
          const done = () => surface.render(null);
          flushSync(() => surface.render(page === 'notifications'
            ? <ReplyNotificationSettings configuration={configuration} notifications={notifications} />
            : page === 'connections' ? <Connections gateway={gatewayId} valid={valid} manual={manual} />
            : <WorkspaceAddDialog open apiPort={0} workspaces={workspaces} onClose={done}
              onOpenConnectionManager={manual} onAdd={async payload => {
                if (!valid() || view.receipt) throw new Error(t('gateway.connections.accessChanged'));
                view.receipt = { state: 'pending' };
                const completion = Promise.withResolvers<void>();
                view.pending = completion.promise;
                try {
                  const result = await addManagedGatewayWorkspace(0, payload);
                  const id = result.created_workspace_id;
                  view.receipt = id && result.gateway_id === (payload.target?.gateway_id ?? gatewayId)
                    && result.items.some(item => item.workspace_id === id && item.gateway_id === result.gateway_id)
                    ? { state: 'created', gateway_id: result.gateway_id, workspace_id: id } : { state: 'unknown' };
                } catch (error) {
                  view.receipt = { state: 'unknown' };
                  throw error;
                } finally {
                  view.pending = undefined;
                  completion.resolve();
                }
              }} />));
        }
      }
      return valid() ? { state: 'opened', mode, page, view_ref: ref, snapshot: !!view.controls, screenshot: false } : { state: 'expired' };
    } catch (error) { release(); throw error; }
  });
  return () => { unregister(); for (const view of views.values()) view.release(); };
}
