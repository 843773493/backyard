import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type FormEvent } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import GatewayBackgroundAssets from '../../../../web/src/components/workspace/gateway/GatewayBackgroundAssets.js';
import { localWallpaperKeys, themeSelectionKeys, type AppearanceSettings, type BackgroundOverride, type SceneFit, type SceneSelection } from '../../../../web/src/theme/appearance.js';
import { watchPluginInventory } from '../../../../web/src/api/pluginInventory.js';
import type { PluginInventoryResultDTO } from '../../../../web/src/types/protocol_generated/boxteam/gateway/v2/service_plugin.js';
import { installedThemes } from '../../extensions/packages/pluginInventory.js';
import { pluginThemeAssetUrl } from '../../extensions/packages/pluginThemes.js';
import { sceneWallpaperStatus, type SceneWallpaperStatus } from '../../theme/sceneWallpaper.js';
import { browseWallpaperLibrary, configureWallpaperDirectory, wallpaperAssetUrl, type WallpaperCatalog } from '../../theme/wallpaperLibrary.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';

const repeatOptions = {
  'no-repeat': 'gateway.theme.noRepeat', repeat: 'gateway.theme.repeatAll',
  'repeat-x': 'gateway.theme.repeatHorizontal', 'repeat-y': 'gateway.theme.repeatVertical',
  space: 'gateway.theme.spaceEvenly', round: 'gateway.theme.scaleToFit',
} as const;

const sceneStatusLabels: Partial<Record<SceneWallpaperStatus, Parameters<typeof t>[0]>> = {
  loading: 'appearance.sceneLoading', reduced: 'appearance.sceneReduced', unavailable: 'appearance.sceneUnavailable',
  failed: 'appearance.scenePreviewRetained',
};

const sourceLabels = {
  steam: 'appearance.steamWallpapers', manual: 'appearance.manualWallpapers', installed: 'appearance.installedScene',
} as const;
type LibrarySource = keyof typeof sourceLabels;

function sceneMatches(current: SceneSelection | undefined, candidate: SceneSelection): boolean {
  if (!current) return false;
  if ('source' in candidate) return 'source' in current && localWallpaperKeys.every(key => current[key] === candidate[key]);
  return !('source' in current) && themeSelectionKeys.every(key => current[key] === candidate[key]);
}

export function BackgroundSettings({ gatewayId, settings, update }: {
  gatewayId: string;
  settings: AppearanceSettings;
  update: (patch: BackgroundOverride) => Promise<void>;
}) {
  const [libraryOpen, setLibraryOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const [inventory, setInventory] = useState<PluginInventoryResultDTO>();
  const [inventoryError, setInventoryError] = useState<unknown>();
  const { image, position, size, repeat, overlay, scene, playback } = settings.overrides.background ?? {};
  const [scenesOpen, setScenesOpen] = useState(false);
  const [source, setSource] = useState<LibrarySource>(scene ? ('source' in scene ? scene.source : 'installed') : 'steam');
  const [catalog, setCatalog] = useState<{ gatewayId: string; source: LibrarySource; result: WallpaperCatalog }>();
  const [libraryError, setLibraryError] = useState<unknown>();
  const [loading, setLoading] = useState(false);
  const request = useRef<AbortController | undefined>(undefined);
  const library = catalog?.gatewayId === gatewayId && catalog.source === source ? catalog.result : undefined;
  const status = useSyncExternalStore(sceneWallpaperStatus.subscribe, sceneWallpaperStatus.get);
  const mode = scene ? t(sourceLabels['source' in scene ? scene.source : 'installed']) : t(image === undefined
    ? 'appearance.followTheme' : image ? 'appearance.customBackground' : 'appearance.noBackground');
  const loadLibrary = useCallback((directory?: string) => {
    if (source === 'installed') return;
    request.current?.abort();
    const controller = request.current = new AbortController();
    setLoading(true);
    setLibraryError(undefined);
    const read = source === 'manual' && directory
      ? configureWallpaperDirectory(gatewayId, directory, controller.signal)
      : browseWallpaperLibrary(gatewayId, source, controller.signal);
    void read.then(result => {
      if (!controller.signal.aborted) setCatalog({ gatewayId, source, result });
    }).catch(cause => {
      if (!controller.signal.aborted) setLibraryError(cause);
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
  }, [gatewayId, source]);
  useEffect(() => {
    if (!scenesOpen) return;
    loadLibrary();
    return () => request.current?.abort();
  }, [scenesOpen, loadLibrary]);
  useEffect(() => {
    const controller = new AbortController();
    setInventory(undefined);
    setInventoryError(undefined);
    void watchPluginInventory({ gateway_id: gatewayId }, controller.signal, setInventory)
      .catch(cause => { if (!controller.signal.aborted) setInventoryError(cause); });
    return () => controller.abort();
  }, [gatewayId]);
  const scenes = inventory ? installedThemes(inventory, gatewayId).filter(item => item.theme.background?.scene) : [];
  const isScene = scene
    ? 'source' in scene ? scene.gateway_id === gatewayId && status !== 'unavailable' : scenes.some(item => sceneMatches(scene, item.selection))
    : image === undefined && scenes.some(item => sceneMatches(settings.theme ?? undefined, item.selection));
  const statusLabel = sceneStatusLabels[status];
  const candidates = source === 'installed' ? scenes.map(item => ({
    selection: item.selection, title: item.theme.name, label: item.packageName,
    thumbnail: pluginThemeAssetUrl(item.selection, item.version, 'background'),
  })) : library?.items.map(item => {
    const selection = { gateway_id: gatewayId, source, library_id: item.library_id, project_id: item.project_id };
    return { selection, title: item.title, label: t(sourceLabels[source]), thumbnail: wallpaperAssetUrl(selection, 'thumbnail') };
  });

  async function save(patch: BackgroundOverride) {
    setBusy(true);
    setError(undefined);
    try { await update(patch); }
    catch (cause) { setError(cause); }
    finally { setBusy(false); }
  }

  function saveDisplay(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const display = {
      position: String(fields.get('position')).trim() || undefined,
      size: String(fields.get('size')).trim() || undefined,
      repeat: (fields.get('repeat') as keyof typeof repeatOptions) || undefined,
    };
    void save({ ...(isScene ? {} : display), overlay: String(fields.get('overlay')).trim() || undefined });
  }

  return <>
    <section className="appearance-section" aria-label={t('appearance.backgroundSource')}>
      <div className="appearance-background-heading">
        <div>
          <h3>{t('appearance.backgroundSource')}</h3>
          <p aria-live="polite">{mode}</p>
        </div>
        <div className="appearance-actions">
          <button type="button" className="button-with-icon" disabled={busy || (!scene && image === undefined)}
            onClick={() => void save({ image: undefined, scene: undefined })}>{t('appearance.followTheme')}</button>
          <button type="button" className="button-with-icon" disabled={busy || (!scene && image === '')}
            onClick={() => void save({ image: '', scene: undefined })}>{t('appearance.noBackground')}</button>
        </div>
      </div>
      <div className="appearance-background-preview" aria-hidden="true" />
      {statusLabel && <p role={status === 'failed' || status === 'unavailable' ? 'alert' : 'status'}>{t(statusLabel)}</p>}
      {isScene && <div className="appearance-display-fields">
        <label className="appearance-field">
          <span>{t('appearance.scenePlayback')}</span>
          <select disabled={busy} value={playback?.mode ?? 'motion'} onChange={event =>
            void save({ playback: { mode: event.currentTarget.value === 'still' ? 'still' : 'motion' } })}>
            <option value="motion">{t('appearance.sceneMotion')}</option>
            <option value="still">{t('appearance.sceneStill')}</option>
          </select>
        </label>
        <label className="appearance-field">
          <span>{t('appearance.sceneFit')}</span>
          <select disabled={busy} value={playback?.fit ?? ''} onChange={event =>
            void save({ playback: { fit: (event.currentTarget.value || undefined) as SceneFit | undefined } })}>
            <option value="">{t('appearance.sceneDefaultFit')}</option>
            <option value="cover">{t('appearance.sceneCover')}</option>
            <option value="contain">{t('appearance.sceneContain')}</option>
          </select>
        </label>
      </div>}
      <form className="appearance-background-url" key={image} onSubmit={event => {
        event.preventDefault();
        const url = String(new FormData(event.currentTarget).get('image')).trim();
        if (url) void save({ image: url, scene: undefined });
      }}>
        <label className="appearance-field">
          <span>{t('appearance.imageUrl')}</span>
          <input name="image" type="url" required defaultValue={image} placeholder="https://" />
        </label>
        <button type="submit" className="button-with-icon" disabled={busy}>{t('appearance.applyImage')}</button>
      </form>
      {error ? <p role="alert">{errorSummary(error)}</p> : null}
    </section>
    <details className="appearance-section" open={scenesOpen} onToggle={event => setScenesOpen(event.currentTarget.open)}>
      <summary>{t('appearance.wallpaperLibrary')}</summary>
      {scenesOpen && <>
        <label className="appearance-field">
          <span>{t('appearance.wallpaperLibrarySource')}</span>
          <select value={source} onChange={event => setSource(event.currentTarget.value as LibrarySource)}>
            {Object.entries(sourceLabels).map(([value, label]) => <option key={value} value={value}>{t(label)}</option>)}
          </select>
        </label>
        {source !== 'installed' && <p>{t('appearance.wallpaperGatewayHost')}</p>}
        {source === 'manual' && <form className="appearance-background-url" onSubmit={event => {
          event.preventDefault();
          const value = String(new FormData(event.currentTarget).get('directory')).trim();
          if (value) loadLibrary(value);
        }}>
          <label className="appearance-field"><span>{t('appearance.wallpaperDirectory')}</span>
            <input name="directory" type="text" required autoComplete="off" />
          </label>
          <button type="submit" className="button-with-icon" disabled={loading}>{t('appearance.configureWallpaperDirectory')}</button>
        </form>}
        {source !== 'installed' && <button className="button-with-icon" type="button" disabled={loading}
          onClick={() => loadLibrary()}>{t('appearance.refreshWallpaperLibrary')}</button>}
        {source === 'installed' && inventoryError ? <p role="alert">{errorSummary(inventoryError)}</p> : null}
        {source !== 'installed' && libraryError ? <p role="alert">{errorSummary(libraryError)}</p> : null}
        {(source === 'installed' ? !inventory && !inventoryError : loading) && <p role="status">{t('gateway.control.loadingPage')}</p>}
        {candidates?.length ? <ul className="appearance-scenes">{candidates.map(item =>
          <li key={item.thumbnail}>
            <button type="button" className="button-with-icon" disabled={busy || (source !== 'installed' && loading)} aria-pressed={sceneMatches(scene, item.selection)}
              onClick={() => { if (!sceneMatches(scene, item.selection)) void save({ image: undefined, scene: item.selection }); }}>
              <img loading="lazy" alt="" src={item.thumbnail} />
              <span><strong>{item.title}</strong><small>{item.label}</small></span>
            </button>
          </li>)}</ul> : candidates && !loading && <p>{t(source === 'installed' ? 'appearance.noInstalledScenes'
          : library?.has_directory ? 'appearance.noWallpapers' : source === 'steam' ? 'appearance.noSteamWallpapers' : 'appearance.noManualWallpapers')}</p>}
        {source !== 'installed' && !!library?.skipped && <p role="status">{t('appearance.wallpapersSkipped', library.skipped)}</p>}
      </>}
    </details>
    <details className="appearance-section" open={libraryOpen} onToggle={event => setLibraryOpen(event.currentTarget.open)}>
      <summary>{t('appearance.imageLibrary')}</summary>
      {libraryOpen && <GatewayBackgroundAssets apiPort={0} gatewayId={gatewayId} image={image} onUseImage={url => update({ image: url, scene: undefined })} />}
    </details>
    <details className="appearance-section">
      <summary>{t('appearance.display')}</summary>
      <p>{t('appearance.displayInherit')}</p>
      <form key={JSON.stringify([position, size, repeat, overlay])} onSubmit={saveDisplay}>
        <div className="appearance-display-fields">
          <label className="appearance-field"><span>{t('gateway.theme.position')}</span>
            <input name="position" defaultValue={position} placeholder="center" disabled={isScene} /></label>
          <label className="appearance-field"><span>{t('gateway.theme.size')}</span>
            <input name="size" defaultValue={size} placeholder="cover" disabled={isScene} /></label>
          <label className="appearance-field"><span>{t('gateway.theme.repeat')}</span>
            <select name="repeat" defaultValue={repeat ?? ''} disabled={isScene}>
              <option value="">{t('appearance.followTheme')}</option>
              {Object.entries(repeatOptions).map(([value, label]) => <option value={value} key={value}>{t(label)}</option>)}
            </select></label>
          <label className="appearance-field"><span>{t('gateway.theme.overlay')}</span>
            <input name="overlay" defaultValue={overlay} placeholder="#00000040" /></label>
        </div>
        <button type="submit" className="button-with-icon" disabled={busy}>{t('appearance.applyDisplay')}</button>
      </form>
    </details>
  </>;
}
