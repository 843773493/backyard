import { useEffect, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import { definitionValue } from '../../../../web/src/components/settings/ConfigurationEntities.js';
import TooltipButton from '../../../../web/src/components/overlays/TooltipButton.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { listGatewayUiAssets } from '../../../../web/src/gatewayApi.js';
import type { GatewayUiAsset } from '../../../../web/src/types/backend.js';
import { generateUuid } from '../../../upstream/src/vs/base/common/uuid.js';
import type { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { auxiliaryWindowsKey, type AuxiliaryWindowConfiguration } from '../../shell/auxiliaryWindowConfiguration.js';
import { sourceDocumentPath } from '../sources/sourceOwner.js';
import type { SourceSettings } from '../sources/editor.js';

type WindowCatalog = Record<string, AuxiliaryWindowConfiguration>;

function readWindows(source: SourceSettings) {
  const raw = definitionValue(source.readDraft(), sourceDocumentPath(source.location, [auxiliaryWindowsKey]));
  // JSONC 与表单共用草稿；只检查渲染所需形状，完整约束仍由 Gateway schema 校验。
  if (raw !== undefined && (!raw || typeof raw !== 'object' || Array.isArray(raw) ||
    Object.values(raw).some(entry => !entry || typeof entry.name !== 'string'))) {
    throw new Error(t('workbench.auxiliaryWindows.invalidDraft'));
  }
  const local = raw as WindowCatalog | undefined;
  const inherited = definitionValue(source.document.source_inherited, [auxiliaryWindowsKey]) as WindowCatalog | undefined;
  return { local, inherited, windows: local ?? inherited ?? {} };
}

export function auxiliaryWindowSettings(source: SourceSettings, check: () => void, notifications: INotificationService) {
  try {
    const { windows, local, inherited } = readWindows(source);
    return <AuxiliaryWindowSettings key={source.resource.toString()} source={source} windows={windows} inherited={!local && Boolean(inherited)}
      check={check} notifications={notifications} />;
  } catch (error) {
    return <div className="settings-auxiliary-window-content"><p role="alert">{errorSummary(error)}</p></div>;
  }
}

function AuxiliaryWindowSettings({ source, windows, inherited, check, notifications }: {
  source: SourceSettings;
  windows: WindowCatalog;
  inherited: boolean;
  check: () => void;
  notifications: INotificationService;
}) {
  const [selected, setSelected] = useState<string>();
  const [assetCatalog, setAssetCatalog] = useState<{ items: GatewayUiAsset[]; error?: string }>();
  const id = selected && Object.hasOwn(windows, selected) ? selected : Object.keys(windows)[0];
  const entry = id ? windows[id] : undefined;
  const writable = source.document.writable;
  const dirty = source.model.isDirty();
  const hasEntry = Boolean(entry);
  const cannotAdd = !writable || Object.keys(windows).length >= 64;
  useEffect(() => {
    if (!hasEntry || assetCatalog) return;
    const controller = new AbortController();
    void listGatewayUiAssets(0, controller.signal).then(items => {
      if (!controller.signal.aborted) setAssetCatalog({ items });
    }, error => {
      if (!controller.signal.aborted) setAssetCatalog({ items: [], error: errorSummary(error) });
    });
    return () => controller.abort();
  }, [hasEntry, assetCatalog]);

  const edit = (change: (draft: ReturnType<typeof readWindows>) => void) => {
    try { check(); change(readWindows(source)); }
    catch (error) { notifications.error(errorSummary(error)); }
  };
  const changeWindow = (windowId: string, change: (current: AuxiliaryWindowConfiguration) => AuxiliaryWindowConfiguration | undefined) => {
    edit(({ local, windows: current }) => {
      const value = change(Object.hasOwn(current, windowId) ? current[windowId] : { name: '' });
      if (local) {
        source.editPath([auxiliaryWindowsKey, windowId], value);
      } else {
        const next = { ...current };
        if (value) next[windowId] = value;
        else delete next[windowId];
        source.editPath([auxiliaryWindowsKey], next);
      }
    });
  };
  const add = () => {
    const created = generateUuid();
    changeWindow(created, () => ({ name: t('workbench.auxiliaryWindows.newName') }));
    setSelected(created);
  };
  return <div className="settings-auxiliary-window-content">
    <p className="settings-auxiliary-window-hint">{t('workbench.auxiliaryWindows.scopeHint')}</p>
    <div className="settings-auxiliary-window-layout">
      <section aria-label={t('workbench.auxiliaryWindows.title')}>
        <header className="settings-auxiliary-window-list-header">
          <strong>{t('workbench.auxiliaryWindows.title')}</strong>
          <TooltipButton type="button" className="settings-auxiliary-window-icon" disabled={cannotAdd}
            tooltip={t('workbench.auxiliaryWindows.add')} aria-label={t('workbench.auxiliaryWindows.add')} onClick={add}>
            <span className="codicon codicon-add" aria-hidden="true" />
          </TooltipButton>
        </header>
        <ul className="settings-auxiliary-window-list">
          {Object.entries(windows).map(([windowId, window]) => <li key={windowId}>
            <TooltipButton type="button" tooltip={window.name} aria-pressed={id === windowId} onClick={() => setSelected(windowId)}>
              <span className="codicon codicon-multiple-windows" aria-hidden="true" />
              <span>{window.name || t('workbench.auxiliaryWindows.newName')}</span>
            </TooltipButton>
          </li>)}
        </ul>
        {!entry && <p>{t('workbench.auxiliaryWindows.empty')}</p>}
        {inherited && <p>{t('workbench.auxiliaryWindows.inheritedList')}</p>}
      </section>
      {entry && id && <section className="settings-auxiliary-window-fields">
        <div className="settings-auxiliary-window-name">
          <label className="appearance-field">
            <span>{t('workbench.auxiliaryWindows.name')}</span>
            <input aria-invalid={!entry.name.trim()} disabled={!writable} maxLength={80} value={entry.name}
              onChange={event => { const name = event.currentTarget.value; changeWindow(id, current => ({ ...current, name })); }} />
          </label>
          <TooltipButton type="button" className="settings-auxiliary-window-icon" disabled={!writable}
            tooltip={t('workbench.auxiliaryWindows.removeHint')} aria-label={t('workbench.auxiliaryWindows.remove')}
            onClick={() => changeWindow(id, () => undefined)}>
            <span className="codicon codicon-trash" aria-hidden="true" />
          </TooltipButton>
        </div>
        <label className="appearance-field">
          <span>{t('workbench.auxiliaryWindows.background')}</span>
          <select disabled={!writable} value={entry.background_asset_id ?? ''} onChange={event => {
            const assetId = event.currentTarget.value;
            changeWindow(id, current => ({ name: current.name, ...(assetId ? { background_asset_id: assetId } : {}) }));
          }}>
            <option value="">{t('workbench.auxiliaryWindows.inherit')}</option>
            {entry.background_asset_id && !assetCatalog?.items.some(asset => asset.asset_id === entry.background_asset_id) &&
              <option value={entry.background_asset_id}>{t(assetCatalog ? 'workbench.auxiliaryWindows.assetMissing' : 'workbench.auxiliaryWindows.loadingAssets')}</option>}
            {assetCatalog?.items.map(asset => <option key={asset.asset_id} value={asset.asset_id}>{asset.original_filename}</option>)}
          </select>
        </label>
        {entry.background_asset_id && assetCatalog?.items.some(asset => asset.asset_id === entry.background_asset_id) &&
          <img className="settings-auxiliary-window-preview" alt="" loading="lazy"
            src={'/api/gateway/ui-assets/' + encodeURIComponent(entry.background_asset_id)} />}
        {assetCatalog?.error && <p role="alert">{assetCatalog.error}</p>}
      </section>}
    </div>
    {dirty && <p role="status" className="settings-auxiliary-window-draft">{t('workbench.auxiliaryWindows.draft')}</p>}
  </div>;
}
