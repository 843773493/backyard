import { t } from '../../../shared/core/i18n/index.js';
import type { ClientActionContext } from '../../../web/src/api/clientActions.js';
import { updateBridge } from '../host/code-oss/installedUpdateBridge.js';

export async function requestClientUpdate(action: string, context: Pick<ClientActionContext, 'begin' | 'signal'>, confirm: (message: string) => Promise<boolean>): Promise<Record<string, unknown>> {
  const bridge = updateBridge();
  if (!bridge) return { state: 'unsupported' };
  const installation = await bridge.installation();
  if (installation.status === 'unsupported') return { state: 'unsupported' };
  const before = await bridge.state();
  const check = action === 'check_update' && before.phase === 'idle';
  const prepare = action === 'prepare_update' && before.phase === 'available';
  let current = false;
  if (check || prepare) {
    const origin = installation.source_url ? new URL(installation.source_url).origin : '—';
    const prompt = before.phase === 'idle' ? t('settings.assisted.check', origin)
      : t('settings.assisted.prepare', origin, before.release.version, before.release.bytes);
    if (!await confirm(prompt)) return { state: 'cancelled' };
    await context.begin();
    const latest = await bridge.installation();
    if (latest.source_url !== installation.source_url || latest.operation !== installation.operation
        || JSON.stringify(await bridge.state()) !== JSON.stringify(before)) return { state: 'conflict' };
    context.signal.throwIfAborted();
    if (check) current = await bridge.check();
    else await bridge.download();
  }
  const result = await bridge.state();
  return {
    state: 'error' in result && result.error ? 'failed' : current ? 'current' : result.phase,
    ...('release' in result && { version: result.release.version, bytes: result.release.bytes }),
    ...(result.phase === 'downloading' && { progress: result.progress }),
  };
}
