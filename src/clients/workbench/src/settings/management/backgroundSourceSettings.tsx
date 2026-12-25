import PanelFeedback from '../../../../web/src/components/feedback/PanelFeedback.js';
import { useState, useSyncExternalStore } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import GatewayBackgroundAssets from '../../../../web/src/components/workspace/gateway/GatewayBackgroundAssets.js';
import { type AppearanceSettings, type BackgroundOverride, type SceneFit } from '../../../../web/src/theme/appearance.js';
import type { PluginInventoryResultDTO } from '../../../../web/src/types/protocol_generated/backyard/gateway/v2/service_plugin.js';
import { installedThemes } from '../../extensions/packages/pluginInventory.js';
import { sceneWallpaperStatus, type SceneWallpaperStatus } from '../../theme/sceneWallpaper.js';
import { WallpaperLibrarySetting, sceneMatches, sourceLabels } from './wallpaperLibrarySetting.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { resolveWorkbenchBackground } from '../../theme/workbenchBackground.js';
import { BackgroundDisplaySettings } from './backgroundDisplaySettings.js';

const sceneStatusLabels: Partial<Record<SceneWallpaperStatus, Parameters<typeof t>[0]>> = {
  loading: 'appearance.sceneLoading', reduced: 'appearance.sceneReduced', unavailable: 'appearance.sceneUnavailable',
  failed: 'appearance.scenePreviewRetained',
};

export function BackgroundSourceSettings({ gatewayId, settings, inventory, inventoryError, initialExpanded, update, openJson }: {
  gatewayId: string;
  settings: AppearanceSettings;
  inventory?: PluginInventoryResultDTO;
  inventoryError?: unknown;
  initialExpanded?: readonly string[];
  update: (patch: BackgroundOverride) => Promise<void>;
  openJson: () => void;
}) {
  const [libraryOpen, setLibraryOpen] = useState(() => initialExpanded?.includes('images') ?? false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const { image, position, size, repeat, overlay, blur, readingBlur, scene, playback } = settings.overrides.background ?? {};
  const [scenesOpen, setScenesOpen] = useState(() => initialExpanded?.includes('wallpapers') ?? false);
  const [displayOpen, setDisplayOpen] = useState(() => initialExpanded?.includes('display') ?? false);
  const status = useSyncExternalStore(sceneWallpaperStatus.subscribe, sceneWallpaperStatus.get);
  const mode = scene ? t(sourceLabels['source' in scene ? scene.source : 'installed']) : t(image === undefined
    ? 'appearance.followTheme' : image ? 'appearance.customBackground' : 'appearance.noBackground');
  const themes = inventory ? installedThemes(inventory, gatewayId) : [];
  const theme = themes.find(item => sceneMatches(settings.theme ?? undefined, item.selection)) ?? null;
  const independent = themes.find(item => item.theme.background?.scene && sceneMatches(scene, item.selection)) ?? null;
  const resolved = resolveWorkbenchBackground(gatewayId, settings.overrides.background, theme, independent);
  const isScene = !!resolved.scene && status !== 'unavailable';
  const statusLabel = sceneStatusLabels[status];
  async function save(patch: BackgroundOverride) {
    setBusy(true);
    setError(undefined);
    try { await update(patch); }
    catch (cause) { setError(cause); }
    finally { setBusy(false); }
  }

  return <>
    <section className="appearance-section" aria-label={t('appearance.backgroundSource')}>
      <div className="appearance-background-heading">
        <div>
          <h3>{t('appearance.backgroundSource')}</h3>
          <div className="appearance-background-mode">
            <span aria-live="polite">{mode}</span>
            {statusLabel && <PanelFeedback kind={status === 'failed' || status === 'unavailable' ? 'error' : 'info'} message={t(statusLabel)} />}
            {error ? <PanelFeedback message={errorSummary(error)} /> : null}
          </div>
        </div>
        <div className="appearance-actions">
          <button type="button" className="button-with-icon" disabled={busy || (!scene && image === undefined)}
            onClick={() => void save({ image: undefined, scene: undefined })}>{t('appearance.followTheme')}</button>
          <button type="button" className="button-with-icon" disabled={busy || (!scene && image === '')}
            onClick={() => void save({ image: '', scene: undefined })}>{t('appearance.noBackground')}</button>
        </div>
      </div>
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
            <option value="">{t('appearance.sceneDefaultFit')} · {t(resolved.declared?.size === 'contain' ? 'appearance.sceneContain' : 'appearance.sceneCover')}</option>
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
    </section>
    <details className="appearance-section" data-appearance-anchor="display" open={displayOpen} onToggle={event => setDisplayOpen(event.currentTarget.open)}>
      <summary>{t('appearance.display')}</summary>
      {scene && !isScene
        ? <p>{t(sceneStatusLabels[status] ?? 'appearance.sceneLoading')}</p>
        : <BackgroundDisplaySettings key={JSON.stringify([image, scene, position, size, repeat, overlay, blur, readingBlur])} resolved={resolved}
          override={settings.overrides.background} busy={busy} previewVisible={displayOpen} update={update} openJson={openJson} />}
    </details>
    <details className="appearance-section" data-appearance-anchor="wallpapers" open={scenesOpen} onToggle={event => setScenesOpen(event.currentTarget.open)}>
      <summary>{t('appearance.wallpaperLibrary')}</summary>
      <WallpaperLibrarySetting gatewayId={gatewayId} scene={scene} inventory={inventory} open={scenesOpen}
        inventoryError={inventoryError} busy={busy} select={selected => { void save({ image: undefined, scene: selected }); }} />
    </details>
    <details className="appearance-section" data-appearance-anchor="images" open={libraryOpen} onToggle={event => setLibraryOpen(event.currentTarget.open)}>
      <summary>{t('appearance.imageLibrary')}</summary>
      {libraryOpen && <GatewayBackgroundAssets apiPort={0} gatewayId={gatewayId} image={image} onUseImage={url => update({ image: url, scene: undefined })} />}
    </details>
  </>;
}
