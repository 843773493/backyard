import PanelFeedback from '../../../../web/src/components/feedback/PanelFeedback.js';
import { useEffect, useId, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import { definitionValue } from '../../../../web/src/components/settings/configurationDefinition.js';
import TooltipButton from '../../../../web/src/components/overlays/TooltipButton.js';
import { SearchDropdownField } from '../../../../web/src/components/overlays/SearchDropdownField.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { wallpaperAssetUrl } from '../../theme/wallpaperLibrary.js';
import { WallpaperLibrarySetting } from './wallpaperLibrarySetting.js';
import { listGatewayUiAssets } from '../../../../web/src/gatewayApi.js';
import type { GatewayUiAsset } from '../../../../web/src/types/backend.js';
import { generateUuid } from '../../../upstream/src/vs/base/common/uuid.js';
import type { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import { auxiliaryWindowsKey, type AuxiliaryWindowConfiguration } from '../../shell/auxiliaryWindowConfiguration.js';
import { sourceDocumentPath } from '../sources/sourceOwner.js';
import type { SourceSettings } from '../sources/editor.js';

type WindowCatalog = Record<string, AuxiliaryWindowConfiguration>;
interface WindowSettingsActions {
  gatewayId: string;
  selected?: string;
  select(id: string): void;
  openImageLibrary(): void;
}

function readWindows(source: SourceSettings) {
  const raw = definitionValue(source.readDraft(), sourceDocumentPath(source.location, [auxiliaryWindowsKey]));
  // JSONC 与表单共用草稿；只检查渲染所需形状，完整约束仍由 Gateway schema 校验。
  if (raw !== undefined && (!raw || typeof raw !== 'object' || Array.isArray(raw) ||
    Object.values(raw).some(entry => !entry || typeof entry.name !== 'string' || (entry.background_scene != null &&
      (typeof entry.background_scene !== 'object' || Array.isArray(entry.background_scene)))))) {
    throw new Error(t('workbench.auxiliaryWindows.invalidDraft'));
  }
  const local = raw as WindowCatalog | undefined;
  const inherited = definitionValue(source.document.source_inherited, [auxiliaryWindowsKey]) as WindowCatalog | undefined;
  return { local, inherited, windows: local ?? inherited ?? {} };
}

export function auxiliaryWindowSettings(source: SourceSettings, check: () => void, notifications: INotificationService, actions: WindowSettingsActions) {
  try {
    const { windows, local, inherited } = readWindows(source);
    return <AuxiliaryWindowSettings key={source.resource.toString()} source={source} windows={windows} inherited={!local && Boolean(inherited)}
      check={check} notifications={notifications} actions={actions} />;
  } catch (error) {
    return <div className="settings-auxiliary-window-content"><p className="bkyd-error-notice" role="alert">{errorSummary(error)}</p></div>;
  }
}

function AuxiliaryWindowSettings({ source, windows, inherited, check, notifications, actions }: {
  source: SourceSettings;
  windows: WindowCatalog;
  inherited: boolean;
  check: () => void;
  notifications: INotificationService;
  actions: WindowSettingsActions;
}) {
  const { gatewayId, selected, select, openImageLibrary } = actions;
  const [assetCatalog, setAssetCatalog] = useState<{ items: GatewayUiAsset[]; error?: string }>();
  const [sceneChooser, setSceneChooser] = useState<string>();
  const backgroundId = useId();
  const id = selected && Object.hasOwn(windows, selected) ? selected : Object.keys(windows)[0];
  const entry = id ? windows[id] : undefined;
  const writable = source.document.writable;
  const background = t('workbench.auxiliaryWindows.background');
  const backgroundFixed = [
    { id: '', label: t('workbench.auxiliaryWindows.inherit') },
    { id: 'scene', label: t('workbench.auxiliaryWindows.dynamicWallpaper') },
  ];
  const backgroundItems = (assetCatalog?.items ?? []).map(asset => ({ id: asset.asset_id, label: asset.original_filename }));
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
    select(created);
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
            <TooltipButton type="button" tooltip={window.name} aria-pressed={id === windowId} onClick={() => { setSceneChooser(undefined); select(windowId); }}>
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
        <div className="appearance-field">
          <div className="settings-auxiliary-window-background-heading">
            <label htmlFor={backgroundId}>{background}</label>
            {assetCatalog?.error && <PanelFeedback message={assetCatalog.error} />}
            <button type="button" className="settings-auxiliary-window-image-library" onClick={openImageLibrary}>
              {t('workbench.auxiliaryWindows.manageImages')}
              <span className="codicon codicon-chevron-right" aria-hidden="true" />
            </button>
          </div>
          <SearchDropdownField key={id} id={backgroundId} label={background} disabled={!writable}
            fixed={backgroundFixed} items={backgroundItems} selected={entry.background_scene || sceneChooser === id ? 'scene' : entry.background_asset_id ?? ''}
            caption={!entry.background_scene && sceneChooser !== id && entry.background_asset_id &&
              !backgroundItems.some(asset => asset.id === entry.background_asset_id)
              ? t(assetCatalog ? 'workbench.auxiliaryWindows.assetMissing' : 'workbench.auxiliaryWindows.loadingAssets') : undefined}
            onSelect={({ id: value }) => {
              if (value === 'scene') { setSceneChooser(id); return; }
              setSceneChooser(undefined);
              changeWindow(id, current => ({ name: current.name, ...(value ? { background_asset_id: value } : {}) }));
            }} />
        </div>
        {entry.background_scene && sceneChooser !== id &&
          <button type="button" className="settings-auxiliary-window-button" disabled={!writable} onClick={() => setSceneChooser(id)}>
            {t('workbench.auxiliaryWindows.changeWallpaper')}
          </button>}
        {sceneChooser === id && <section className="appearance-section" aria-label={t('appearance.wallpaperLibrary')}>
          <p>{t('workbench.auxiliaryWindows.pickWallpaperHint')}</p>
          <WallpaperLibrarySetting gatewayId={gatewayId} scene={entry.background_scene ?? undefined}
            observeInstalled busy={!writable} select={scene => {
              changeWindow(id, current => ({ name: current.name, background_scene: scene }));
              setSceneChooser(undefined);
            }} />
          <button type="button" className="button-with-icon appearance-wallpaper-action" onClick={() => setSceneChooser(undefined)}>
            {t('workbench.auxiliaryWindows.cancelWallpaper')}
          </button>
        </section>}
        {entry.background_scene && 'source' in entry.background_scene && entry.background_scene.gateway_id === gatewayId
          ? <img className="settings-auxiliary-window-preview" alt="" loading="lazy" src={wallpaperAssetUrl(entry.background_scene, 'thumbnail')} />
          : entry.background_asset_id && sceneChooser !== id && assetCatalog?.items.some(asset => asset.asset_id === entry.background_asset_id) &&
            <img className="settings-auxiliary-window-preview" alt="" loading="lazy"
              src={'/api/gateway/ui-assets/' + encodeURIComponent(entry.background_asset_id)} />}
      </section>}
    </div>
  </div>;
}
