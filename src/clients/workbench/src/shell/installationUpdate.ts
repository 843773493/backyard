import { getWindow } from '../../upstream/src/vs/base/browser/dom.js';
import { Action2, MenuId, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { IContextKeyService, RawContextKey } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { IWorkbenchLayoutService } from '../../upstream/src/vs/workbench/services/layout/browser/layoutService.js';
import { t } from '../../../shared/core/i18n/index.js';
import { requestJson, unwrapApiData } from '../../../web/src/api/http.js';
import { consumeRealtimeSubscription } from '../../../web/src/api/stream/realtime.js';
import { defineRealtimeEvent } from '../../../../shared/realtime.js';
import type { APIResponse } from '../../../web/src/types/backend.js';
import { updateBridge } from '../host/code-oss/installedUpdateBridge.js';
import { mountInstallationUpdate, type InstallationUpdateHost, type InstallationUpdateSnapshot } from './installationUpdateView.js';

const available = new RawContextKey<boolean>('backyardInstallationUpdateAvailable', false);
const endpoint = '/api/gateway/maintenance/installation-update';

async function read(): Promise<InstallationUpdateSnapshot> {
  return unwrapApiData(await requestJson<APIResponse<InstallationUpdateSnapshot>>(0, endpoint, { method: 'GET' }));
}

const webHost: InstallationUpdateHost = {
  read,
  async act(action, snapshot) {
    if (action !== 'start' && action !== 'retry' && action !== 'rollback') throw new Error('当前 Web 安装不支持此操作');
    return unwrapApiData(await requestJson<APIResponse<InstallationUpdateSnapshot>>(0, endpoint, {
      method: 'POST', body: JSON.stringify({ action, operation: snapshot.operation,
        ...(action === 'rollback' ? { version: snapshot.previous_version } : {}) }),
    }));
  },
};

function desktopHost(): InstallationUpdateHost {
  const bridge = updateBridge()!;
  return {
    read: () => bridge.installation(),
    async act(action, snapshot, value) {
      if (action === 'start') {
        const before = await bridge.state();
        if (before.phase === 'available') await bridge.download();
        else {
          await bridge.check();
          if ((await bridge.state()).phase === 'available') await bridge.download();
        }
      }
      else if (action === 'retry') await bridge.retry();
      else if (action === 'cancel') await bridge.cancel();
      else if (action === 'restart') await bridge.restart();
      else if (action === 'source') await bridge.setSource(value?.trim() || null);
      else if (action === 'rollback') {
        if (!snapshot.previous_version) throw new Error('上一版已不可用');
        await bridge.rollback(snapshot.previous_version);
      }
      return this.read();
    },
  };
}

class InstallationUpdateContribution {
  constructor(@IContextKeyService context: IContextKeyService, @INotificationService notifications: INotificationService) {
    if (updateBridge()) { available.bindTo(context).set(true); return; }
    const enabled = available.bindTo(context);
    void read().then(result => enabled.set(result.status !== 'unsupported'), error => notifications.error(error));
  }
}
registerWorkbenchContribution2('backyard.installationUpdate', InstallationUpdateContribution, WorkbenchPhase.AfterRestored);

registerAction2(class extends Action2 {
  constructor() {
    super({ id: 'backyard.installationUpdate.run',
      title: { value: t('installationUpdate.title'), original: 'Software Update' },
      f1: true, menu: { id: MenuId.MenubarHelpMenu, group: '5_update', when: available },
    });
  }
  async run(accessor: ServicesAccessor): Promise<void> {
    const container = accessor.get(IWorkbenchLayoutService).activeContainer;
    const window = getWindow(container);
    const dialog = container.ownerDocument.createElement('dialog');
    dialog.setAttribute('aria-label', t('installationUpdate.title'));
    dialog.style.cssText = 'max-width:none;max-height:none;padding:0;border:0;background:transparent;color:inherit;overflow:visible';
    container.append(dialog);
    const bridge = updateBridge();
    const view = mountInstallationUpdate(dialog, bridge ? desktopHost() : webHost,
      { close: () => dialog.close(), stream: true, desktop: Boolean(bridge) });
    const controller = new AbortController();
    const onFocus = () => { void view.refresh(); };
    window.addEventListener('focus', onFocus);
    const release = bridge?.observe(() => { void view.refresh(); });
    if (!bridge) {
      void consumeRealtimeSubscription(0,
        () => ({ path: `${endpoint}/events` }), {
          signal: controller.signal,
          onConnected: () => { view.setStreamConnected(true); void view.refresh(); },
          onDisconnected: () => { view.setStreamConnected(false); void view.refresh(); },
          events: { installation_update: defineRealtimeEvent(data => {
            if (!data || typeof data !== 'object' || typeof (data as InstallationUpdateSnapshot).status !== 'string') {
              throw new Error('安装更新事件缺少状态');
            }
            return data as InstallationUpdateSnapshot;
          }, snapshot => view.update(snapshot)) },
        }).catch(error => { if (!controller.signal.aborted) { view.setStreamConnected(false); view.showError(error); } });
    }
    dialog.addEventListener('close', () => { window.removeEventListener('focus', onFocus); controller.abort(); release?.(); view.dispose(); dialog.remove(); }, { once: true });
    dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
    dialog.showModal();
  }
});
