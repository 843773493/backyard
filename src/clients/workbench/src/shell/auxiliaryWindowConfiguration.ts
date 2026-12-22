import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { watchConfigChanges } from '../../../web/src/api/configSources.js';
import { gateway } from '../workspace/agentApi.js';
import type { SceneSelection } from '../../../web/src/theme/appearance.js';
import { t } from '../../../shared/core/i18n/index.js';
import type { AuxiliaryWindowIdentity } from './auxiliaryWindowState.js';

export const auxiliaryWindowsKey = 'auxiliary_windows';

export interface AuxiliaryWindowConfiguration {
  name: string;
  background_asset_id?: string | null;
  background_scene?: SceneSelection | null;
}

interface PublishedAuxiliaryWindows {
  gateway_id: string;
  windows: Record<string, AuxiliaryWindowConfiguration>;
}

const changed = new Emitter<void>();
let published: PublishedAuxiliaryWindows | undefined;
let failure: unknown;
export const onDidChangeAuxiliaryWindowConfiguration = changed.event;
export const auxiliaryWindowConfigurationSnapshot = () => ({ published, failure });

export function auxiliaryWindowConfiguration(identity: AuxiliaryWindowIdentity | undefined): AuxiliaryWindowConfiguration | undefined {
  return identity && published?.gateway_id === identity.gatewayId && Object.hasOwn(published.windows, identity.id)
    ? published.windows[identity.id] : undefined;
}

/** 只持有已发布快照；通过原配置实时域失效，不缓存草稿或直接应用来源投影。 */
export function observeAuxiliaryWindowConfiguration(gatewayId: string, signal: AbortSignal): void {
  published = undefined;
  failure = undefined;
  changed.fire();
  let reading = false;
  let invalidated = false;
  const report = (error: unknown) => {
    if (signal.aborted) return;
    failure = error;
    changed.fire();
  };
  const read = async () => {
    invalidated = true;
    if (reading) return;
    reading = true;
    while (invalidated && !signal.aborted) {
      invalidated = false;
      try {
        const projection = await gateway.request<PublishedAuxiliaryWindows>('/api/gateway/config/auxiliary-windows', {
          headers: { 'X-Backyard-Target-Gateway-Id': gatewayId }, cache: 'no-store', signal,
        });
        if (projection.gateway_id !== gatewayId) throw new Error(t('settings.source.schemaOwnerMismatch'));
        if (invalidated || signal.aborted) continue;
        published = projection;
        failure = undefined;
        changed.fire();
      } catch (error) {
        if (!invalidated) report(error);
      }
    }
    reading = false;
  };
  void watchConfigChanges({ gateway_id: gatewayId }, signal, event => {
    if (!event || event.applied_paths.some(path => path === '/' || path === '/' + auxiliaryWindowsKey
      || path.startsWith('/' + auxiliaryWindowsKey + '/'))) void read();
  }).catch(report);
}
