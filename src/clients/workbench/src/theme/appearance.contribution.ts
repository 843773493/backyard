import { t } from '../../../shared/core/i18n/index.js';
import { Disposable, MutableDisposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { Color } from '../../upstream/src/vs/base/common/color.js';
import { IWorkbenchThemeService, type IColorMap } from '../../upstream/src/vs/workbench/services/themes/common/workbenchThemeService.js';
import { IWorkbenchLayoutService } from '../../upstream/src/vs/workbench/services/layout/browser/layoutService.js';
import { IEditorGroupsService, type IAuxiliaryEditorPart } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { getWindow, onWillUnregisterWindow } from '../../upstream/src/vs/base/browser/dom.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { TITLE_BAR_ACTIVE_FOREGROUND, TITLE_BAR_INACTIVE_FOREGROUND } from '../../upstream/src/vs/workbench/common/theme.js';
import { installedThemes } from '../extensions/packages/pluginInventory.js';
import { getPluginThemePreview, onDidChangePluginThemePreview, resolvePluginTheme, pluginThemeAssetUrl } from '../extensions/packages/pluginThemes.js';
import { watchPluginInventory } from '../../../web/src/api/pluginInventory.js';
import type { PluginInventoryResultDTO } from '../../../web/src/types/protocol_generated/boxteam/gateway/v2/service_plugin.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { createAppearanceAssetReader, prepareAppearanceAssets, type AppearanceAssetInputs, type PreparedAppearanceAssets, type PreparedAppearanceImages } from '../../../web/src/theme/appearanceAssets.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { failureSummary } from '../../../shared/core/failurePresentation.js';
import { publishResourceAppearance } from '../../../web/src/hooks/workspace/useResourceAppearance.js';
import { isHighContrast } from '../../upstream/src/vs/platform/theme/common/theme.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { readAppearanceSettings, mergeAppearanceSurfaces, resolveSurfaceMaterial, type AppearanceSettings } from '../../../web/src/theme/appearance.js';
import { mergeButtonTextures, onAppearanceAssetChanged } from '../../../web/src/theme/buttonTextures.js';
import { APPEARANCE_SETTING, DEFAULT_BACKGROUND, applyBackground } from '../../../web/src/theme/backgroundImage.js';
import './pluginTheme.css';
import './productTheme.css';
import { resolveColorOverlay } from './colors.js';
import { readWorkbenchBackground } from './appearanceConfiguration.js';
import { getTerminalTheme } from './terminalColors.js';
import { SceneWallpaper, publishMainSceneStatus, type SceneBackground, type SceneWallpaperStatus } from './sceneWallpaper.js';
import { wallpaperAssetUrl } from './wallpaperLibrary.js';
import { auxiliaryWindowConfiguration, onDidChangeAuxiliaryWindowConfiguration } from '../shell/auxiliaryWindowConfiguration.js';

declare global {
  interface Window {
    boxteamWindowControls?: { setSymbolColors(active: string, inactive: string): void };
  }
}

type ResolvedTheme = ReturnType<typeof resolvePluginTheme>;
interface AppearanceProjection {
  active: boolean;
  background: ReturnType<typeof readWorkbenchBackground>;
  colors: IColorMap;
  styles: Map<string, string>;
  classes: Set<string>;
  scene?: SceneBackground;
  sceneStatus: SceneWallpaperStatus;
  still: boolean;
}

/** 联合准备图片和控件材质，向本工作台的所有渲染根发布同一次外观。 */
class AppearanceContribution extends Disposable {
  private load?: AbortController;
  private readonly inventoryWatch = this._register(new MutableDisposable());
  private readonly overlay = this._register(new MutableDisposable());
  private readonly forcedColors = matchMedia('(forced-colors: active)');
  private readonly reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  private readonly wallpaper: SceneWallpaper;
  private readonly auxiliaryPlayers = new Map<HTMLElement, SceneWallpaper>();
  private inventory?: PluginInventoryResultDTO | null;
  private images: PreparedAppearanceImages = new Map();
  private readonly unavailableImages = new Set<string>();
  private readonly windowImages = new Map<string, 'loading' | 'ready' | 'unavailable'>();
  private windowImagesLoad = new AbortController();
  private projection?: AppearanceProjection;
  private colorKey = '';
  private accessible = false;
  private gatewayId: string | null = null;
  constructor(
    @IConfigurationService private readonly configuration: IConfigurationService,
    @IWorkbenchLayoutService private readonly layout: IWorkbenchLayoutService,
    @IEditorGroupsService private readonly editorGroups: IEditorGroupsService,
    @INotificationService private readonly notifications: INotificationService,
    @ILogService private readonly log: ILogService,
    @IWorkbenchThemeService private readonly themes: IWorkbenchThemeService,
  ) {
    super();
    this.wallpaper = this._register(new SceneWallpaper(this.layout.mainContainer, error => {
      this.log.warn(errorMessage(error));
      this.notifications.warn(t('appearance.sceneFailed', failureSummary(errorMessage(error))));
    }, publishMainSceneStatus));
    this._register(onWillUnregisterWindow(window => {
      for (const container of this.auxiliaryPlayers.keys()) {
        if (container.ownerDocument.defaultView === window) this.disposeAuxiliaryPlayer(container);
      }
    }));
    const motionChanged = () => {
      this.syncScene();
      for (const container of this.auxiliaryPlayers.keys()) this.paint(container);
    };
    this.reducedMotion.addEventListener('change', motionChanged);
    this._register(toDisposable(() => this.reducedMotion.removeEventListener('change', motionChanged)));
    this._register(this.configuration.onDidChangeConfiguration(event => {
      if (event.affectsConfiguration(APPEARANCE_SETTING)) this.apply();
    }));
    this._register(onDidChangePluginThemePreview(() => this.apply()));
    this._register(onDidChangeAuxiliaryWindowConfiguration(() => {
      for (const container of this.layout.containers) if (container !== this.layout.mainContainer) this.paint(container);
      this.apply();
    }));
    this._register(this.editorGroups.onDidCreateAuxiliaryEditorPart(part => {
      const container = [...this.layout.containers].find(candidate => getWindow(candidate).vscodeWindowId === part.windowId);
      if (container) {
        this.paint(container);
        const scene = auxiliaryWindowConfiguration(part.boxteamIdentity)?.background_scene;
        if (scene && !('source' in scene) && !this.inventoryWatch.value) this.apply();
      }
    }));
    this._register(this.layout.onDidAddContainer(({ container }) => {
      this.paint(container);
      publishResourceAppearance(container.ownerDocument, getTerminalTheme(this.themes.getColorTheme()));
      this.publishWindowControls(container);
    }));
    this._register(this.themes.onDidColorThemeChange(() => {
      const theme = this.themes.getColorTheme();
      const accessible = this.forcedColors.matches || isHighContrast(theme.type);
      const changed = this.accessible !== accessible;
      this.accessible = accessible;
      if (changed) this.syncScene();
      for (const container of this.layout.containers) {
        if (changed) this.paint(container);
        this.publishWindowControls(container);
      }
      // 扩展窗口在 MutationObserver 中同步宿主样式，随后从所属文档读取有效外观。
      queueMicrotask(() => {
        const terminal = getTerminalTheme(this.themes.getColorTheme());
        for (const container of this.layout.containers) publishResourceAppearance(container.ownerDocument, terminal);
      });
    }));
    const forcedColorsChanged = () => {
      this.applyColors();
      for (const container of this.layout.containers) this.publishWindowControls(container);
    };
    this.forcedColors.addEventListener('change', forcedColorsChanged);
    this._register(toDisposable(() => this.forcedColors.removeEventListener('change', forcedColorsChanged)));
    this.accessible = this.forcedColors.matches || isHighContrast(this.themes.getColorTheme().type);
    publishResourceAppearance(this.layout.mainContainer.ownerDocument, getTerminalTheme(this.themes.getColorTheme()));
    this.publishWindowControls(this.layout.mainContainer);
    this._register(toDisposable(workspaceContext.subscribe(() => {
      const gatewayId = workspaceContext.getSnapshot().gatewayId;
      if (this.gatewayId !== gatewayId) {
        this.gatewayId = gatewayId;
        this.clearGatewayAssets();
        this.unavailableImages.clear();
        this.apply();
      }
    })));
    this.gatewayId = workspaceContext.getSnapshot().gatewayId;
    this._register(toDisposable(onGatewayTokenInvalidated(0, () => {
      this.clearGatewayAssets(); this.apply();
    })));
    this._register(toDisposable(onAppearanceAssetChanged(({ gatewayId, assetId, available }) => {
      if (gatewayId !== this.gatewayId) return;
      const url = this.userAssetUrl(assetId);
      const windowAsset = this.windowImages.delete(url);
      if (available) {
        if (!this.unavailableImages.delete(url) && !windowAsset) return;
      } else {
        this.unavailableImages.add(url);
      }
      this.apply();
    })));
    this.apply();
  }
  private userAssetUrl(assetId: string): string {
    return new URL('/api/gateway/ui-assets/' + encodeURIComponent(assetId), this.layout.mainContainer.ownerDocument.baseURI).href;
  }
  private clearGatewayAssets(): void {
    this.windowImagesLoad.abort();
    this.windowImagesLoad = new AbortController();
    this.windowImages.clear();
    this.wallpaper.set();
    for (const container of this.auxiliaryPlayers.keys()) this.disposeAuxiliaryPlayer(container);
    this.inventoryWatch.clear();
    this.inventory = undefined;
    const origin = this.layout.mainContainer.ownerDocument.location.origin;
    this.images = new Map([...this.images].filter(([key]) => {
      const url = new URL(key.startsWith('texture:') ? key.slice('texture:'.length) : key);
      return url.origin !== origin || !/^\/api\/gateway\/(?:ui-assets|theme-packages|wallpaper-library)\//.test(url.pathname);
    }));
  }
  private apply(): void {
    this.load?.abort();
    const load = this.load = new AbortController();
    void this.applyCurrent(load.signal).catch(cause => {
      if (load.signal.aborted) return;
      this.projection = undefined;
      this.wallpaper.set();
      this.images = new Map();
      for (const container of this.layout.containers) this.paint(container);
      this.applyColors();
      this.notifications.error(cause instanceof Error ? cause : errorMessage(cause));
    });
  }
  private observeInventory(gatewayId: string): void {
    if (this.inventoryWatch.value) return;
    const controller = new AbortController();
    this.inventoryWatch.value = toDisposable(() => controller.abort());
    void watchPluginInventory({ gateway_id: gatewayId }, controller.signal, inventory => {
      if (controller.signal.aborted) return;
      const previous = this.inventory?.packages;
      this.inventory = inventory;
      if (previous?.length === inventory.packages.length
        && previous.every((entry, index) => entry.digest === inventory.packages[index].digest)) return;
      this.apply();
    }).catch(error => {
      if (controller.signal.aborted) return;
      this.inventory = null;
      this.notifications.error(error instanceof Error ? error : errorMessage(error));
      this.apply();
    });
  }
  private inputs(settings: AppearanceSettings, resolved: ResolvedTheme | null, independent: ResolvedTheme | null) {
    const theme = resolved?.theme;
    const assetUrl = (kind: 'background' | 'ornament' | 'texture', path?: string) => {
      if (!resolved) throw new Error('主题图片缺少已安装主题身份');
      return pluginThemeAssetUrl(resolved.selection, resolved.version, kind, path);
    };
    const { scene: sceneSelection, playback, ...image } = settings.overrides.background ?? {};
    const source = sceneSelection ? independent : resolved;
    const declared = source?.theme.background;
    const local = sceneSelection && 'source' in sceneSelection && sceneSelection.gateway_id === this.gatewayId ? sceneSelection : undefined;
    const sceneUrl = local ? wallpaperAssetUrl(local)
      : source && declared?.scene && image.image === undefined ? pluginThemeAssetUrl(source.selection, source.version, 'scene') : undefined;
    const scene: SceneBackground | undefined = sceneUrl ? {
      url: sceneUrl, fit: playback?.fit ?? (declared?.size === 'contain' ? 'contain' : 'cover'),
    } : undefined;
    const background = readWorkbenchBackground({
      ...DEFAULT_BACKGROUND,
      ...(source && declared ? { image: pluginThemeAssetUrl(source.selection, source.version, 'background'),
        position: declared.position ?? DEFAULT_BACKGROUND.position,
        size: declared.size ?? DEFAULT_BACKGROUND.size,
        overlay: declared.overlay ?? DEFAULT_BACKGROUND.overlay } : {}),
      ...(local ? { image: wallpaperAssetUrl(local, 'preview') } : {}),
      ...image,
      ...(scene ? { size: scene.fit, position: 'center', repeat: 'no-repeat' } : {}),
    });
    const packageOrnament = theme?.surfaces.composer?.ornament;
    const userOrnament = settings.overrides.surfaces?.composer?.ornament;
    const ornaments = userOrnament ?? (packageOrnament && Object.fromEntries(Object.keys(packageOrnament).map(role => [role, assetUrl('ornament', role)])));
    const textures = new Map([...mergeButtonTextures(theme?.controls?.button, settings.overrides.controls?.button)]
      .map(([key, texture]) => {
        if (!texture) return [key, null] as const;
        const asset = texture.asset;
        return [key, { slice: texture.slice, field: texture.field, packageAsset: asset.kind === 'package',
          url: asset.kind === 'package' ? assetUrl('texture', asset.path) : this.userAssetUrl(asset.assetId),
          error: asset.kind === 'user' && asset.gatewayId !== this.gatewayId ? t('appearance.themeGatewayChanged') : undefined,
        }] as const;
      }));
    const input: AppearanceAssetInputs = { background, independentBackground: Boolean(sceneSelection),
      ornaments, packageOrnaments: userOrnament === undefined && Boolean(packageOrnament), textures };
    return { input, scene, still: playback?.mode === 'still' };
  }
  private async applyCurrent(signal: AbortSignal): Promise<void> {
    const settings = readAppearanceSettings(this.configuration.getValue(APPEARANCE_SETTING));
    const preview = getPluginThemePreview();
    const selection = preview === undefined ? settings.theme : preview;
    const sceneSelection = settings.overrides.background?.scene;
    const pluginScene = sceneSelection && !('source' in sceneSelection) ? sceneSelection : undefined;
    let resolved: ResolvedTheme | null = null;
    let independent: ResolvedTheme | null = null;
    const warnings = new Set<string>();
    const gatewayId = this.gatewayId;
    const auxiliaryTheme = this.editorGroups.parts.some(part => {
      const scene = auxiliaryWindowConfiguration((part as IAuxiliaryEditorPart).boxteamIdentity)?.background_scene;
      return scene && scene.gateway_id === gatewayId && !('source' in scene);
    });
    if (gatewayId && (auxiliaryTheme || [selection, settings.theme, pluginScene].some(theme => theme?.gateway_id === gatewayId))) {
      this.observeInventory(gatewayId);
    } else {
      this.inventoryWatch.clear(); this.inventory = undefined;
    }
    if (selection && gatewayId && selection.gateway_id !== gatewayId) warnings.add(t('appearance.themeGatewayChanged'));
    if (gatewayId && this.inventory) {
      if (selection?.gateway_id === gatewayId) {
        try { resolved = resolvePluginTheme(selection, this.inventory); }
        catch (error) { warnings.add(errorMessage(error)); }
      }
      if (pluginScene?.gateway_id === gatewayId) {
        try {
          const candidate = resolvePluginTheme(pluginScene, this.inventory);
          if (candidate.theme.background?.scene) independent = candidate;
        } catch (error) { this.log.warn(errorMessage(error)); }
      }
    }
    const missing: SceneWallpaperStatus = !sceneSelection ? 'none'
      : pluginScene?.gateway_id === gatewayId && this.inventory === undefined ? 'loading' : 'unavailable';
    const readImage = createAppearanceAssetReader(this.images, this.unavailableImages, signal);
    let { input, scene, still } = this.inputs(settings, resolved, independent);
    // 先撤除旧场景。素材异步准备只控制新预览和画布何时发布。
    if (this.projection?.scene?.url !== scene?.url && this.projection?.scene) {
      this.projection = { ...this.projection, background: DEFAULT_BACKGROUND, scene: undefined, sceneStatus: 'none' };
      for (const container of this.layout.containers) this.paint(container);
    }
    if (this.projection) this.projection.still = still;
    this.syncScene(scene ? 'loading' : missing);
    // 只有仍要读取用户素材时，才先撤掉旧主题并保留已准备的用户外观。
    if (!resolved && this.projection?.active && (
      (input.background.image && !this.images.has(input.background.image))
      || Object.values(input.ornaments ?? {}).some(url => !this.images.has(url))
      || [...input.textures.values()].some(asset => asset && !asset.error && !this.images.has(`texture:${asset.url}`)))) {
      const cached = await prepareAppearanceAssets(input, readImage, true);
      signal.throwIfAborted();
      this.publish(settings, null, cached, cached.background.image ? scene : undefined, scene ? 'loading' : missing, still);
    }
    let assets = await prepareAppearanceAssets(input, readImage);
    signal.throwIfAborted();
    for (const warning of assets.warnings) warnings.add(warning);
    if (resolved && assets.withdrawTheme) {
      resolved = null;
      ({ input, scene, still } = this.inputs(settings, null, independent));
      assets = await prepareAppearanceAssets(input, readImage);
      signal.throwIfAborted();
      for (const warning of assets.warnings) warnings.add(warning);
    }
    this.images = assets.images;
    this.publish(settings, resolved, assets, assets.background.image ? scene : undefined, scene ? 'unavailable' : missing, still);
    for (const warning of warnings) {
      this.log.warn(warning);
      this.notifications.warn(failureSummary(warning));
    }
  }
  private publish(settings: AppearanceSettings, resolved: ResolvedTheme | null, assets: PreparedAppearanceAssets,
    scene: SceneBackground | undefined, sceneStatus: SceneWallpaperStatus, still: boolean): void {
    const theme = resolved?.theme;
    const colors: IColorMap = {};
    for (const [id, value] of Object.entries({ ...theme?.colors, ...settings.overrides.colors })) colors[id] = Color.fromHex(value);
    const styles = new Map<string, string>();
    const classes = new Set<string>();
    for (const [role, surface] of Object.entries(mergeAppearanceSurfaces(theme?.surfaces, settings.overrides.surfaces))) {
      for (const [key, css] of Object.entries(resolveSurfaceMaterial(surface ?? {}))) {
        styles.set(`--boxteam-theme-${role}-${key.replaceAll('_', '-')}`, css);
        classes.add(`boxteam-theme-${role}-${key}`);
      }
    }
    if (Object.keys(assets.ornament).length) classes.add('boxteam-theme-composer-ornament');
    for (const [key, value] of Object.entries(assets.ornament)) styles.set(`--boxteam-theme-composer-ornament-${key}`, value);
    for (const [slot, value] of assets.textures) styles.set(`--boxteam-theme-button-texture-${slot.replaceAll(/[._]/g, '-')}`, value);
    this.projection = { active: Boolean(theme || Object.keys(settings.overrides).length), background: assets.background,
      colors, styles, classes, scene, sceneStatus, still };
    for (const container of this.layout.containers) this.paint(container);
    this.applyColors();
    this.syncScene();
  }
  private syncScene(fallback?: SceneWallpaperStatus): void {
    const { scene, still, sceneStatus } = this.projection ?? {};
    if (!scene) this.wallpaper.set(undefined, fallback ?? sceneStatus);
    else if (this.accessible || this.reducedMotion.matches) this.wallpaper.set(undefined, 'reduced');
    else if (still) this.wallpaper.set(undefined, 'still');
    else this.wallpaper.set(scene);
  }
  private applyColors(): void {
    const colors = this.projection?.colors ?? {};
    const key = JSON.stringify([this.forcedColors.matches, colors]);
    if (key !== this.colorKey) {
      this.colorKey = key;
      this.overlay.clear();
      if (!this.forcedColors.matches) {
        this.overlay.value = this.themes.registerColorThemeOverlay(base => resolveColorOverlay(base, colors));
      }
    }
    const accessible = this.forcedColors.matches || isHighContrast(this.themes.getColorTheme().type);
    if (this.accessible !== accessible) {
      this.accessible = accessible;
      this.syncScene();
      for (const container of this.layout.containers) this.paint(container);
    }
  }
  private publishWindowControls(container: HTMLElement): void {
    const document = container.ownerDocument;
    const window = document.defaultView;
    if (!window?.boxteamWindowControls) return;
    const theme = this.themes.getColorTheme();
    let active = theme.getColor(TITLE_BAR_ACTIVE_FOREGROUND) ?? Color.white;
    let inactive = theme.getColor(TITLE_BAR_INACTIVE_FOREGROUND) ?? active;
    if (this.forcedColors.matches) {
      // 解析当前系统的正文色，保留 Windows 自定义的高对比配色。
      const probe = document.createElement('span');
      probe.style.cssText = 'display:none; color:CanvasText; forced-color-adjust:none';
      container.append(probe);
      active = inactive = Color.Format.CSS.parse(window.getComputedStyle(probe).color) ?? active;
      probe.remove();
    }
    window.boxteamWindowControls.setSymbolColors(Color.Format.CSS.formatHexA(active), Color.Format.CSS.formatHexA(inactive));
  }
  private paint(container: HTMLElement): void {
    for (const name of [...container.classList]) {
      if (name.startsWith('boxteam-theme-')) container.classList.remove(name);
    }
    for (const key of Array.from(container.style)) {
      if (key.startsWith('--boxteam-theme-')) container.style.removeProperty(key);
    }
    for (const material of container.querySelectorAll(':scope > .boxteam-theme-corner-material')) material.remove();
    const appearance = this.accessible ? undefined : this.projection;
    const active = appearance?.active;
    container.classList.toggle('boxteam-plugin-theme', Boolean(active));
    container.classList.toggle('boxteam-accessible-colors', this.accessible);
    const auxiliary = container === this.layout.mainContainer ? undefined : this.auxiliaryBackground(container);
    const background = this.accessible ? DEFAULT_BACKGROUND : auxiliary ?? appearance?.background ?? DEFAULT_BACKGROUND;
    applyBackground(background, container);
    if (background.image) container.classList.add('boxteam-theme-background');
    if (!active) {
      container.style.removeProperty('--bt-surface-background-images');
      return;
    }
    container.style.setProperty('--bt-surface-background-images', 'none');
    for (const name of appearance.classes) container.classList.add(name);
    for (const [key, value] of appearance.styles) container.style.setProperty(key, value);
    if (appearance.classes.has('boxteam-theme-sidebar-mask')) {
      for (const region of ['primary', 'auxiliary']) {
        const layer = container.ownerDocument.createElement('div');
        layer.className = `boxteam-theme-corner-material ${region}`;
        layer.setAttribute('aria-hidden', 'true');
        container.append(layer);
      }
    }
  }
  private disposeAuxiliaryPlayer(container: HTMLElement): void {
    const player = this.auxiliaryPlayers.get(container);
    this.auxiliaryPlayers.delete(container);
    player?.dispose();
  }
  private auxiliaryBackground(container: HTMLElement): typeof DEFAULT_BACKGROUND | undefined {
    const windowId = getWindow(container).vscodeWindowId;
    const part = this.editorGroups.parts.find(candidate => candidate.windowId === windowId) as IAuxiliaryEditorPart | undefined;
    const entry = auxiliaryWindowConfiguration(part?.boxteamIdentity);
    const selection = entry?.background_scene;
    if (!entry || !selection) {
      this.disposeAuxiliaryPlayer(container);
      const asset = entry?.background_asset_id;
      return asset && !this.accessible && this.windowPreviewReady(this.userAssetUrl(asset))
        ? { ...DEFAULT_BACKGROUND, image: this.userAssetUrl(asset) } : undefined;
    }

    let scene: SceneBackground | undefined;
    let preview: string | undefined;
    let pending = false;
    if (selection.gateway_id === this.gatewayId) {
      if ('source' in selection) {
        scene = { url: wallpaperAssetUrl(selection), fit: 'cover' };
        preview = wallpaperAssetUrl(selection, 'preview');
      } else if (this.inventory) {
        const candidate = installedThemes(this.inventory, selection.gateway_id).find(({ selection: item, theme }) =>
          theme.background?.scene && item.package_id === selection.package_id && item.plugin_id === selection.plugin_id && item.theme_id === selection.theme_id);
        if (candidate) {
          scene = { url: pluginThemeAssetUrl(selection, candidate.version, 'scene'),
            fit: candidate.theme.background?.size === 'contain' ? 'contain' : 'cover' };
          preview = pluginThemeAssetUrl(selection, candidate.version, 'background');
        }
      } else pending = this.inventory === undefined;
    }

    let player = this.auxiliaryPlayers.get(container);
    if (!player && !this.accessible) {
      player = new SceneWallpaper(container, error => {
        this.log.warn(errorMessage(error));
        this.notifications.warn(t('workbench.auxiliaryWindows.sceneStatus', container.ownerDocument.title,
          t('appearance.sceneFailed', failureSummary(errorMessage(error)))));
      }, status => {
        if (status === 'unavailable') this.notifications.warn(t('workbench.auxiliaryWindows.sceneStatus',
          container.ownerDocument.title, t('appearance.sceneUnavailable')));
      });
      this.auxiliaryPlayers.set(container, player);
    }
    if (this.accessible || this.reducedMotion.matches) player?.set(undefined, 'reduced');
    else if (scene) player?.set(scene);
    else player?.set(undefined, pending ? 'loading' : 'unavailable');
    return this.accessible || !preview || !this.windowPreviewReady(preview)
      ? DEFAULT_BACKGROUND : { ...DEFAULT_BACKGROUND, size: scene?.fit ?? DEFAULT_BACKGROUND.size, image: preview };
  }
  private windowPreviewReady(url: string): boolean {
    if (this.unavailableImages.has(url)) return false;
    const status = this.windowImages.get(url);
    if (status) return status === 'ready';
    this.windowImages.set(url, 'loading');
    const signal = this.windowImagesLoad.signal;
    const read = createAppearanceAssetReader(this.images, this.unavailableImages, signal);
    void read(url, false, false).then(() => {
      if (signal.aborted || this.windowImages.get(url) !== 'loading') return;
      this.windowImages.set(url, 'ready');
      for (const root of this.layout.containers) if (root !== this.layout.mainContainer) this.paint(root);
    }, error => {
      if (signal.aborted || this.windowImages.get(url) !== 'loading') return;
      this.windowImages.set(url, 'unavailable');
      this.log.warn(errorMessage(error));
      this.notifications.warn(t('appearance.imageWarning', errorMessage(error)));
    });
    return false;
  }
  override dispose(): void {
    this.load?.abort();
    this.windowImagesLoad.abort();
    for (const container of this.auxiliaryPlayers.keys()) this.disposeAuxiliaryPlayer(container);
    super.dispose();
  }
}
registerWorkbenchContribution2('boxteam.appearance', AppearanceContribution, WorkbenchPhase.BlockRestore);
