import type { BackgroundOverride } from '../../../web/src/theme/appearance.js';
import { DEFAULT_BACKGROUND } from '../../../web/src/theme/backgroundImage.js';
import { pluginThemeAssetUrl, type resolvePluginTheme } from '../extensions/packages/pluginThemes.js';
import type { SceneBackground } from './sceneWallpaper.js';
import { wallpaperAssetUrl } from './wallpaperLibrary.js';

/** 主窗口与设置预览共用背景合成顺序；素材加载及播放仍由工作台负责。 */
export function resolveWorkbenchBackground(gatewayId: string | null, override: BackgroundOverride | undefined,
  theme: ReturnType<typeof resolvePluginTheme> | null, independent: ReturnType<typeof resolvePluginTheme> | null) {
  const { scene: selection, playback, ...image } = override ?? {};
  const source = selection ? independent : theme;
  const declared = source?.theme.background;
  const local = selection && 'source' in selection && selection.gateway_id === gatewayId ? selection : undefined;
  const sceneUrl = local ? wallpaperAssetUrl(local)
    : source && declared?.scene && image.image === undefined ? pluginThemeAssetUrl(source.selection, source.version, 'scene') : undefined;
  const inherited = {
    ...DEFAULT_BACKGROUND,
    ...(source && declared ? {
      image: pluginThemeAssetUrl(source.selection, source.version, 'background'),
      position: declared.position ?? DEFAULT_BACKGROUND.position,
      size: declared.size ?? DEFAULT_BACKGROUND.size,
      overlay: declared.overlay ?? DEFAULT_BACKGROUND.overlay,
    } : {}),
    ...(local ? { image: wallpaperAssetUrl(local, 'preview') } : {}),
  };
  const scene: SceneBackground | undefined = sceneUrl ? {
    url: sceneUrl, fit: playback?.fit ?? (declared?.size === 'contain' ? 'contain' : 'cover'),
  } : undefined;
  const background = { ...inherited, ...image, ...(scene ? { size: scene.fit, position: 'center', repeat: 'no-repeat' as const } : {}) };
  return { background, inherited, declared, scene, still: playback?.mode === 'still' };
}
