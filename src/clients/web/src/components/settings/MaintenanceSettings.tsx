import PanelFeedback from '../feedback/PanelFeedback.js';
import { BusyLabel } from '../feedback/ActionButton.js';
import { useEffect, useRef, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import type { GatewayMaintenancePauseResult, GatewayMaintenanceStatus, GatewayMaintenanceUnit } from '../../types/maintenance.js';
import './maintenanceSettings.css';

export type MaintenanceStatusLoader = (signal: AbortSignal) => Promise<GatewayMaintenanceStatus>;

/** 维护动作：由宿主注入，便于按目标 Gateway 组合请求与测试替换。 */
export interface MaintenanceActions {
  load: MaintenanceStatusLoader;
  pause?: (paused: boolean) => Promise<GatewayMaintenancePauseResult>;
  retry?: (ownerId: string) => Promise<GatewayMaintenanceUnit>;
}

const stateClass = (state: GatewayMaintenanceUnit['state']) => `maintenance-state maintenance-state-${state}`;
const unitKey = (unit: GatewayMaintenanceUnit) => JSON.stringify([unit.workspace_id, unit.owner_id]);

function applyUnits(current: GatewayMaintenanceStatus, changed: GatewayMaintenanceUnit[]) {
  return [...new Map([...current.units, ...changed].map(unit => [unitKey(unit), unit])).values()];
}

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
    setError(undefined);
    try {
      await action();
    } catch (actionError) {
      setError(actionError instanceof Error ? actionError.message : String(actionError));
    } finally {
      setActionBusy(false);
    }
  };
  const units = status?.units ?? [];
  const pauseAction = status?.pause_action;
  const disabled = loading || actionBusy;
  const failures = status?.source_failures ?? [];
  const problems = [error, ...failures.map(item => t('settings.maintenance.sourceReadFailed', item.workspace_name) + ' · ' + item.error)].filter(Boolean);
  return <section className="maintenance-settings" aria-busy={disabled}>
    <header>
      <h2>{t('settings.maintenance.title')}</h2>
      <div className="maintenance-actions">
        {status && problems.length > 0 && <PanelFeedback message={problems.join('\n\n')} count={problems.length}
          summary={error || t('panelFeedback.unavailableWorkspaces', failures.length)} />}
        {pause && pauseAction ? <button type="button" disabled={disabled}
          onClick={() => void runAction(async () => {
            const result = await pause(pauseAction === 'pause');
            setStatus(current => current && { ...current, ...result, units: applyUnits(current, result.units) });
          })}>
          {t(`settings.maintenance.${pauseAction}`)}
        </button> : null}
        <button type="button" disabled={disabled} onClick={() => setRevision(value => value + 1)}>
          <BusyLabel busy={loading} label={t('settings.maintenance.refresh')} progress={t('settings.maintenance.loading')} />
        </button>
      </div>
    </header>
    {!status && error ? <p className="bkyd-error-notice" role="alert">{error}</p> : null}
    {!error && status && units.length === 0 && status.source_failures.length === 0
      ? <p>{t('settings.maintenance.empty')}</p> : null}
    {units.length > 0 ? <table>
      <thead><tr>
        <th>{t('settings.maintenance.column.owner')}</th>
        <th>{t('settings.maintenance.column.tier')}</th>
        <th>{t('settings.maintenance.column.target')}</th>
        <th>{t('settings.maintenance.column.version')}</th>
        <th>{t('settings.maintenance.column.state')}</th>
      </tr></thead>
      <tbody>{units.map(unit => <tr key={unitKey(unit)}>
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
          {retry && unit.can_retry
            ? <button type="button" disabled={disabled}
              onClick={() => void runAction(async () => {
                const result = await retry(unit.owner_id);
                setStatus(current => current && { ...current, units: applyUnits(current, [result]) });
              })}>
              {t('settings.maintenance.retry')}
            </button>
            : null}
        </td>
      </tr>)}</tbody>
    </table> : null}
  </section>;
}
