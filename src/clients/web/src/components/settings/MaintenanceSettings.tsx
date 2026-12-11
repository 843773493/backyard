import { useEffect, useRef, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import type { GatewayMaintenanceStatus, GatewayMaintenanceUnit } from '../../types/maintenance.js';
import './maintenanceSettings.css';

export type MaintenanceStatusLoader = (signal: AbortSignal) => Promise<GatewayMaintenanceStatus>;

/** 维护动作：由宿主注入，便于按目标 Gateway 组合请求与测试替换。 */
export interface MaintenanceActions {
  load: MaintenanceStatusLoader;
  pause?: (paused: boolean) => Promise<void>;
  retry?: (ownerId: string) => Promise<void>;
}

const stateClass = (state: GatewayMaintenanceUnit['state']) => `maintenance-state maintenance-state-${state}`;

/**
 * 升级/维护面板：只展示 Gateway 聚合的只读状态，不推断版本或完成情况。
 * 暂停只影响新的后台维护回合；失败任务必须显式重试，不自动重新排队。
 */
export function MaintenanceSettings({ load, pause, retry }: MaintenanceActions) {
  const [status, setStatus] = useState<GatewayMaintenanceStatus>();
  const [error, setError] = useState<string>();
  const [loading, setLoading] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  // 宿主每次渲染都会给出新的闭包；只按刷新代数触发，避免自激请求。
  const loadRef = useRef(load);
  loadRef.current = load;
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(undefined);
    loadRef.current(controller.signal).then(value => {
      if (!controller.signal.aborted) setStatus(value);
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : String(reason));
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [revision]);
  const runAction = async (action: () => Promise<void>) => {
    setActionBusy(true);
    try {
      await action();
      setRevision(value => value + 1);
    } catch (actionError) {
      setError(actionError instanceof Error ? actionError.message : String(actionError));
    } finally {
      setActionBusy(false);
    }
  };
  const units = status?.units ?? [];
  const paused = status?.paused === true;
  const disabled = loading || actionBusy;
  return <section className="maintenance-settings" aria-busy={disabled}>
    <header>
      <h2>{t('settings.maintenance.title')}</h2>
      <div className="maintenance-actions">
        {pause ? <button type="button" disabled={disabled}
          onClick={() => void runAction(async () => { await pause(!paused); })}>
          {paused ? t('settings.maintenance.resume') : t('settings.maintenance.pause')}
        </button> : null}
        <button type="button" disabled={disabled} onClick={() => setRevision(value => value + 1)}>
          {loading ? t('settings.maintenance.loading') : t('settings.maintenance.refresh')}
        </button>
      </div>
    </header>
    {error ? <p className="bt-error-notice" role="alert">{error}</p> : null}
    {!error && status && units.length === 0 ? <p>{t('settings.maintenance.empty')}</p> : null}
    {units.length > 0 ? <table>
      <thead><tr>
        <th>{t('settings.maintenance.column.owner')}</th>
        <th>{t('settings.maintenance.column.tier')}</th>
        <th>{t('settings.maintenance.column.target')}</th>
        <th>{t('settings.maintenance.column.version')}</th>
        <th>{t('settings.maintenance.column.state')}</th>
      </tr></thead>
      <tbody>{units.map(unit => <tr key={`${unit.workspace_id ?? 'gateway'}:${unit.owner_id}`}>
        <td>{unit.owner_id}</td>
        <td>{t(`settings.maintenance.tier.${unit.tier}`)}</td>
        <td title={unit.workspace_id ?? undefined}>
          {unit.workspace_id
            ? unit.workspace_name ?? unit.workspace_id.slice(0, 8)
            : t(`settings.maintenance.resource.${unit.resource}`)}
        </td>
        <td>{unit.current ?? '-'} → {unit.target ?? '-'}</td>
        <td className={stateClass(unit.state)} title={unit.error ?? undefined}>
          {t(`settings.maintenance.state.${unit.state}`)}
          {unit.blocked_by.length > 0
            ? <div className="maintenance-blocked">{t('settings.maintenance.blockedBy')}: {unit.blocked_by.join(', ')}</div>
            : null}
          {unit.error ? <div className="maintenance-error">{unit.error}</div> : null}
          {retry && unit.state === 'error' && !unit.workspace_id
            ? <button type="button" disabled={disabled}
              onClick={() => void runAction(async () => { await retry(unit.owner_id); })}>
              {t('settings.maintenance.retry')}
            </button>
            : null}
        </td>
      </tr>)}</tbody>
    </table> : null}
  </section>;
}
