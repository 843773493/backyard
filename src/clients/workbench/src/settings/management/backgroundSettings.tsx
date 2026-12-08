import { useState, useSyncExternalStore, type FormEvent } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import GatewayBackgroundAssets from '../../../../web/src/components/workspace/gateway/GatewayBackgroundAssets.js';
import { type AppearanceSettings, type BackgroundOverride, type SceneFit } from '../../../../web/src/theme/appearance.js';
import type { PluginInventoryResultDTO } from '../../../../web/src/types/protocol_generated/boxteam/gateway/v2/service_plugin.js';
import { installedThemes } from '../../extensions/packages/pluginInventory.js';
import { sceneWallpaperStatus, type SceneWallpaperStatus } from '../../theme/sceneWallpaper.js';
import { WallpaperLibrarySetting, sceneMatches, sourceLabels } from './wallpaperLibrarySetting.js';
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

export function BackgroundSettings({ gatewayId, settings, inventory, inventoryError, initialExpanded, update }: {
  gatewayId: string;
  settings: AppearanceSettings;
  inventory?: PluginInventoryResultDTO;
  inventoryError?: unknown;
  initialExpanded?: readonly string[];
  update: (patch: BackgroundOverride) => Promise<void>;
}) {
  const [libraryOpen, setLibraryOpen] = useState(() => initialExpanded?.includes('images') ?? false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const { image, position, size, repeat, overlay, scene, playback } = settings.overrides.background ?? {};
  const [scenesOpen, setScenesOpen] = useState(() => initialExpanded?.includes('wallpapers') ?? false);
  const [displayOpen, setDisplayOpen] = useState(() => initialExpanded?.includes('display') ?? false);
  const status = useSyncExternalStore(sceneWallpaperStatus.subscribe, sceneWallpaperStatus.get);
  const mode = scene ? t(sourceLabels['source' in scene ? scene.source : 'installed']) : t(image === undefined
    ? 'appearance.followTheme' : image ? 'appearance.customBackground' : 'appearance.noBackground');
  const scenes = inventory ? installedThemes(inventory, gatewayId).filter(item => item.theme.background?.scene) : [];
  const isScene = scene
    ? 'source' in scene ? scene.gateway_id === gatewayId && status !== 'unavailable' : scenes.some(item => sceneMatches(scene, item.selection))
    : image === undefined && scenes.some(item => sceneMatches(settings.theme ?? undefined, item.selection));
  const statusLabel = sceneStatusLabels[status];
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
      {error ? <p className="bt-error-notice" role="alert">{errorSummary(error)}</p> : null}
    </section>
    <details className="appearance-section" data-appearance-anchor="wallpapers" open={scenesOpen} onToggle={event => setScenesOpen(event.currentTarget.open)}>
      <summary>{t('appearance.wallpaperLibrary')}</summary>
      <WallpaperLibrarySetting gatewayId={gatewayId} scene={scene} inventory={inventory} open={scenesOpen}
        inventoryError={inventoryError} busy={busy} select={selected => { void save({ image: undefined, scene: selected }); }} />
    </details>
    <details className="appearance-section" data-appearance-anchor="images" open={libraryOpen} onToggle={event => setLibraryOpen(event.currentTarget.open)}>
      <summary>{t('appearance.imageLibrary')}</summary>
      {libraryOpen && <GatewayBackgroundAssets apiPort={0} gatewayId={gatewayId} image={image} onUseImage={url => update({ image: url, scene: undefined })} />}
    </details>
    <details className="appearance-section" data-appearance-anchor="display" open={displayOpen} onToggle={event => setDisplayOpen(event.currentTarget.open)}>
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
