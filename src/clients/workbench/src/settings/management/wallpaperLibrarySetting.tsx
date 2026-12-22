import { SearchDropdownField } from '../../../../web/src/components/overlays/SearchDropdownField.js';
import PanelFeedback from '../../../../web/src/components/feedback/PanelFeedback.js';
import { BusyLabel, useDelayedBusy } from '../../../../web/src/components/feedback/ActionButton.js';
import { useCallback, useEffect, useRef, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import { localWallpaperKeys, themeSelectionKeys, type SceneSelection } from '../../../../web/src/theme/appearance.js';
import type { PluginInventoryResultDTO } from '../../../../web/src/types/protocol_generated/backyard/gateway/v2/service_plugin.js';
import { installedThemes } from '../../extensions/packages/pluginInventory.js';
import { pluginThemeAssetUrl } from '../../extensions/packages/pluginThemes.js';
import { browseWallpaperLibrary, configureWallpaperDirectory, wallpaperAssetUrl, type WallpaperCatalog } from '../../theme/wallpaperLibrary.js';
import { watchPluginInventory } from '../../../../web/src/api/pluginInventory.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';

export const sourceLabels = {
  steam: 'appearance.steamWallpapers', manual: 'appearance.manualWallpapers', installed: 'appearance.installedScene',
} as const;
type LibrarySource = keyof typeof sourceLabels;

export function sceneMatches(current: SceneSelection | undefined, candidate: SceneSelection): boolean {
  if (!current) return false;
  if ('source' in candidate) return 'source' in current && localWallpaperKeys.every(key => current[key] === candidate[key]);
  return !('source' in current) && themeSelectionKeys.every(key => current[key] === candidate[key]);
}

export function WallpaperLibrarySetting({ gatewayId, scene, inventory: sharedInventory, inventoryError: sharedError, observeInstalled, open = true, busy, select }: {
  gatewayId: string;
  scene?: SceneSelection;
  inventory?: PluginInventoryResultDTO;
  inventoryError?: unknown;
  observeInstalled?: boolean;
  open?: boolean;
  busy: boolean;
  select(scene: SceneSelection): void;
}) {
  const [source, setSource] = useState<LibrarySource>(scene ? ('source' in scene ? scene.source : 'installed') : 'steam');
  const [localInventory, setLocalInventory] = useState<{ inventory?: PluginInventoryResultDTO; error?: unknown }>();
  const inventory = observeInstalled ? localInventory?.inventory : sharedInventory;
  const inventoryError = observeInstalled ? localInventory?.error : sharedError;
  useEffect(() => {
    if (!open || !observeInstalled || source !== 'installed') return;
    const controller = new AbortController();
    void watchPluginInventory({ gateway_id: gatewayId }, controller.signal, inventory => setLocalInventory({ inventory }))
      .catch(error => { if (!controller.signal.aborted) setLocalInventory({ error }); });
    return () => controller.abort();
  }, [gatewayId, observeInstalled, open, source]);
  const [catalog, setCatalog] = useState<{ gatewayId: string; source: LibrarySource; result: WallpaperCatalog }>();
  const [failure, setFailure] = useState<{ gatewayId: string; source: LibrarySource; directory?: string; cause: unknown }>();
  const libraryError = failure?.gatewayId === gatewayId && failure.source === source ? failure : undefined;
  const [loading, setLoading] = useState(false);
  const request = useRef<AbortController | undefined>(undefined);
  const library = catalog?.gatewayId === gatewayId && catalog.source === source ? catalog.result : undefined;
  const loadLibrary = useCallback((directory?: string) => {
    if (source === 'installed') { setLoading(false); return; }
    request.current?.abort();
    const controller = request.current = new AbortController();
    setLoading(true);
    setFailure(undefined);
    const read = source === 'manual' && directory
      ? configureWallpaperDirectory(gatewayId, directory, controller.signal)
      : browseWallpaperLibrary(gatewayId, source, controller.signal);
    void read.then(result => {
      if (!controller.signal.aborted) setCatalog({ gatewayId, source, result });
    }).catch(cause => {
      if (!controller.signal.aborted) setFailure({ gatewayId, source, directory, cause });
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
  }, [gatewayId, source]);
  useEffect(() => {
    if (!open) return;
    loadLibrary();
    return () => request.current?.abort();
  }, [loadLibrary, open]);
  const waitingForInventory = useDelayedBusy(open && source === 'installed' && !inventory && !inventoryError);
  if (!open) return null;
  const scenes = inventory ? installedThemes(inventory, gatewayId).filter(item => item.theme.background?.scene) : [];
  const candidates = source === 'installed' ? inventory && scenes.map(item => ({
    selection: item.selection, title: item.theme.name, label: item.packageName,
    thumbnail: pluginThemeAssetUrl(item.selection, item.version, 'background'),
  })) : library?.items.map(item => {
    const selection = { gateway_id: gatewayId, source, library_id: item.library_id, project_id: item.project_id };
    return { selection, title: item.title, label: t(sourceLabels[source]), thumbnail: wallpaperAssetUrl(selection, 'thumbnail') };
  });

  return <>
    <div className="wallpaper-source"><div className="appearance-field">
      <span>{t('appearance.wallpaperLibrarySource')}</span>
      <SearchDropdownField label={t('appearance.wallpaperLibrarySource')} selected={source}
        items={(Object.keys(sourceLabels) as LibrarySource[]).map(id => ({ id, label: t(sourceLabels[id]) }))}
        onSelect={item => setSource(item.id)} />
    </div>
    {source === 'installed' && (inventoryError ? <PanelFeedback message={errorSummary(inventoryError)} />
      : waitingForInventory && <span role="status" className="codicon codicon-loading codicon-modifier-spin" aria-label={t('appearance.loadingLibrary')} />)}
    </div>
    {source !== 'installed' && <p>{t('appearance.wallpaperGatewayHost')}</p>}
    {source === 'manual' && <form key={gatewayId} className="appearance-background-url" onSubmit={event => {
      event.preventDefault();
      const value = String(new FormData(event.currentTarget).get('directory')).trim();
      if (value) loadLibrary(value);
    }}>
      <label className="appearance-field"><span>{t('appearance.wallpaperDirectory')}</span>
        <input name="directory" type="text" required autoComplete="off" />
      </label>
      <button type="submit" className="button-with-icon appearance-wallpaper-action" disabled={loading}>{t('appearance.configureWallpaperDirectory')}</button>
    </form>}
    {source !== 'installed' && <div className="wallpaper-refresh"><button className="button-with-icon appearance-wallpaper-action" type="button" disabled={loading}
      onClick={() => loadLibrary()}><BusyLabel busy={loading} label={t('appearance.refreshWallpaperLibrary')} progress={t('appearance.loadingLibrary')} /></button>
      {libraryError ? <PanelFeedback message={errorSummary(libraryError.cause)} retry={() => loadLibrary(libraryError.directory)} retrying={loading} /> : null}
      {!!library?.skipped && <PanelFeedback kind="warning" message={t('appearance.wallpapersSkipped', library.skipped)} />}
    </div>}
    {candidates?.length ? <ul className="appearance-scenes">{candidates.map(item =>
      <li key={item.thumbnail}>
        <button type="button" className="button-with-icon" disabled={busy || (source !== 'installed' && loading)} aria-pressed={sceneMatches(scene, item.selection)}
          onClick={() => { if (!sceneMatches(scene, item.selection)) select(item.selection); }}>
          <img loading="lazy" alt="" src={item.thumbnail} />
          <span><strong>{item.title}</strong><small>{item.label}</small></span>
        </button>
      </li>)}</ul> : candidates && <p>{t(source === 'installed' ? 'appearance.noInstalledScenes'
      : library?.has_directory ? 'appearance.noWallpapers' : source === 'steam' ? 'appearance.noSteamWallpapers' : 'appearance.noManualWallpapers')}</p>}
  </>;
}
