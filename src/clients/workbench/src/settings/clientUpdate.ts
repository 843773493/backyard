import { t } from '../../../shared/core/i18n/index.js';
import type { updateBridge } from '../host/code-oss/installedUpdateBridge.js';
import type { InstallationUpdateHost } from '../shell/installationUpdateView.js';

/** 独立视图沿原更新页办理检查和准备。重启、切换来源等本人操作均不开放。 */
export function updateViewHost(bridge: Pick<NonNullable<ReturnType<typeof updateBridge>>, 'installation' | 'check' | 'download'>, valid: () => boolean,
  record: (receipt: Record<string, unknown>) => void): InstallationUpdateHost {
  let currentCheck: string | null = null;
  const read = async () => {
    const snapshot = await bridge.installation().catch(error => {
      if (valid()) record({ state: 'unknown' });
      throw error;
    });
    const current = snapshot.status === 'idle' && currentCheck && snapshot.operation === currentCheck;
    if (valid()) record({ state: snapshot.error && snapshot.status === 'idle' ? 'failed' : current ? 'current' : snapshot.status,
      version: snapshot.version, operation: snapshot.operation });
    return snapshot;
  };
  return {
    read,
    async act(command, before) {
      if (!valid() || command !== 'start') throw new Error(t('gateway.connections.accessChanged'));
      record({ state: 'unknown' });
      const now = await bridge.installation();
      if (!valid() || now.source_url !== before.source_url || now.operation !== before.operation ||
          now.status !== before.status || now.version !== before.version) {
        record({ state: 'conflict' });
        throw new Error(t('installationUpdate.view.operationChanged'));
      }
      currentCheck = null;
      if (now.status === 'available') await bridge.download();
      else if (now.status === 'idle' || now.status === 'failed') {
        if (await bridge.check()) currentCheck = (await bridge.installation()).operation;
      }
      return read();
    },
  };
}
