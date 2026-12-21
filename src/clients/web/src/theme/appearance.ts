import type { PluginThemeSurface } from '../types/protocol_generated/backyard/gateway/v2/service_plugin';
import { t } from '../../../shared/core/i18n/index.js';
import { APPEARANCE_SETTING, readAppearanceBackground, type AppearanceBackground, type ImageDimensions } from './backgroundImage';
import { readButtonControls, type UserButtonControls } from './buttonTextures';

export interface PluginThemeSelection {
  gateway_id: string;
  package_id: string;
  plugin_id: string;
  theme_id: string;
}
export const themeSelectionKeys = ['gateway_id', 'package_id', 'plugin_id', 'theme_id'] as const;
export const localWallpaperSources = ['steam', 'manual'] as const;
export type LocalWallpaperSource = typeof localWallpaperSources[number];
export const localWallpaperKeys = ['gateway_id', 'source', 'library_id', 'project_id'] as const;
export interface LocalWallpaperSelection {
  gateway_id: string;
  source: LocalWallpaperSource;
  library_id: string;
  project_id: string;
}
export type SceneSelection = PluginThemeSelection | LocalWallpaperSelection;
export const surfaceRoles = ['dialog', 'chatBubble', 'composer', 'sidebar', 'chrome'] as const;
export type SurfaceRole = typeof surfaceRoles[number];
export type AppearanceSurfaces = Partial<Record<SurfaceRole, Partial<PluginThemeSurface>>>;
export type SceneFit = 'cover' | 'contain';
export interface ScenePlayback { mode?: 'motion' | 'still'; fit?: SceneFit }
export interface BackgroundOverride extends Partial<AppearanceBackground> {
  scene?: SceneSelection;
  playback?: ScenePlayback;
}
export interface AppearanceOverrides {
  colors?: Record<string, string>;
  background?: BackgroundOverride;
  surfaces?: AppearanceSurfaces;
  controls?: UserButtonControls;
}
export interface AppearanceSettings { theme: PluginThemeSelection | null; overrides: AppearanceOverrides }
export const DEFAULT_APPEARANCE: AppearanceSettings = { theme: null, overrides: {} };

/** 配置边界检查；宿主只接收具名角色和参数，不将用户对象当成 CSS 执行。 */
function object(value: unknown, path: string, allowed?: readonly string[]): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error(`${path}: 需要对象`);
  const fields = value as Record<string, unknown>;
  const unknown = allowed && Object.keys(fields).find(key => !allowed.includes(key));
  if (unknown) throw new Error(`${path}.${unknown}: 未知字段`);
  return fields;
}
const hexColor = /^#(?:[a-fA-F0-9]{6}|[a-fA-F0-9]{8})$/;
export const ornamentRoles = ['center', 'cap', 'body', 'corner', 'edging'] as const;
const numericLimits: Record<string, number | undefined> = { radius: 32, blur: 24, border_width: 4, saturation: 200 };
function readThemeSelection(value: unknown, path: string): PluginThemeSelection {
  const selection = object(value, path, themeSelectionKeys);
  if (themeSelectionKeys.some(key => typeof selection[key] !== 'string' || !selection[key])) throw new Error(t('appearance.invalidPluginTheme'));
  return selection as unknown as PluginThemeSelection;
}
export function readAppearanceSettings(value: unknown): AppearanceSettings {
  const fields = object(value ?? DEFAULT_APPEARANCE, APPEARANCE_SETTING, ['theme', 'overrides']);
  let theme: PluginThemeSelection | null = null;
  if (fields.theme !== null && fields.theme !== undefined) {
    theme = readThemeSelection(fields.theme, `${APPEARANCE_SETTING}.theme`);
  }
  const overrides = object(fields.overrides ?? {}, `${APPEARANCE_SETTING}.overrides`, ['colors', 'background', 'surfaces', 'controls']);
  if (overrides.controls !== undefined) readButtonControls(overrides.controls, object);
  if (overrides.colors !== undefined) {
    for (const [id, color] of Object.entries(object(overrides.colors, 'overrides.colors'))) {
      if (!/^[A-Za-z][A-Za-z0-9.]*$/.test(id) || typeof color !== 'string' || !hexColor.test(color)) throw new Error(`颜色 ${id} 必须为十六进制色值`);
    }
  }
  if (overrides.background !== undefined) {
    const path = `${APPEARANCE_SETTING}.overrides.background`;
    const { scene, playback, ...image } = object(overrides.background, path);
    readAppearanceBackground(image);
    if (scene !== undefined) {
      if (image.image !== undefined) throw new Error(t('appearance.sceneImageConflict'));
      const selection = object(scene, `${path}.scene`);
      if ('source' in selection) {
        object(scene, `${path}.scene`, localWallpaperKeys);
        if (localWallpaperKeys.some(key => typeof selection[key] !== 'string' || !selection[key])
          || (selection.source !== 'steam' && selection.source !== 'manual')
          || !/^[a-f0-9]{64}$/.test(String(selection.library_id))
          || !/^(?:-|d-[^/\\:\x00]+)$/.test(String(selection.project_id))
          || (selection.source === 'steam' && selection.project_id === '-')) {
          throw new Error(t('appearance.invalidWallpaperSelection'));
        }
      } else {
        readThemeSelection(scene, `${path}.scene`);
      }
    }
    if (playback !== undefined) {
      const { mode, fit } = object(playback, `${path}.playback`, ['mode', 'fit']);
      if ((mode !== undefined && mode !== 'motion' && mode !== 'still')
        || (fit !== undefined && fit !== 'cover' && fit !== 'contain')) throw new Error(t('appearance.invalidScenePlayback'));
    }
  }
  if (overrides.surfaces !== undefined) {
    for (const [role, raw] of Object.entries(object(overrides.surfaces, 'overrides.surfaces', surfaceRoles))) {
      for (const [key, field] of Object.entries(object(raw, `surfaces.${role}`, ['radius', 'blur', 'border_width', 'border_color', 'shadow', 'tint', 'saturation', 'fade', 'ornament']))) {
        if (key === 'ornament') {
          const images = object(field, 'composer.ornament', ornamentRoles);
          if (role !== 'composer' || (Object.keys(images).length && Object.keys(images).length !== ornamentRoles.length)) throw new Error('composer.ornament: 需要完整的五组图片，空对象关闭装饰');
          for (const image of Object.values(images)) {
            if (typeof image !== 'string' || !['https:', 'http:'].includes(new URL(image).protocol)) throw new Error('composer.ornament: 图片必须为 HTTP URL');
          }
          continue;
        }
        if (key === 'fade') {
          if (role !== 'sidebar' || typeof field !== 'string' || !['none', 'outer-corners'].includes(field)) throw new Error(`surfaces.${role}.fade: 只支持 sidebar 的 none 或 outer-corners`);
          continue;
        }
        if (key === 'tint') {
          for (const color of Object.values(object(field, `surfaces.${role}.tint`, ['top', 'middle', 'bottom']))) {
            if (typeof color !== 'string' || !hexColor.test(color)) throw new Error(`surfaces.${role}.tint: 色点必须为十六进制色值`);
          }
          continue;
        }
        const limit = numericLimits[key];
        const valid = limit !== undefined ? typeof field === 'number' && Number.isInteger(field) && field >= 0 && field <= limit
          : key === 'border_color' ? typeof field === 'string' && hexColor.test(field)
            : typeof field === 'string' && ['none', 'subtle', 'elevated'].includes(field);
        if (!valid) throw new Error(`surfaces.${role}.${key}: 无效的表面参数`);
      }
    }
  }
  return { theme, overrides: overrides as AppearanceOverrides };
}

/** 三层逐字段合并；空角色不抹掉主题其它参数，用户可用 0 或 none 明确撤销。 */
export function mergeAppearanceSurfaces(theme: AppearanceSurfaces = {}, overrides: AppearanceSurfaces = {}): AppearanceSurfaces {
  return Object.fromEntries(surfaceRoles.map(role => [role, {
    ...theme[role], ...overrides[role],
    ...(theme[role]?.tint || overrides[role]?.tint ? { tint: { ...theme[role]?.tint, ...overrides[role]?.tint } } : {}),
  }]));
}

/** 唯一材质配方：宿主生成有限 CSS 参数，浏览器按各处真实背景合成。 */
export function resolveSurfaceMaterial(surface: Partial<PluginThemeSurface>): Record<string, string> {
  const material: Record<string, string> = {};
  for (const key of ['radius', 'border_width'] as const) {
    if (surface[key] != null) material[key] = `${surface[key]}px`;
  }
  if (surface.border_color != null) material.border_color = surface.border_color;
  if (surface.shadow != null) material.shadow = ({ none: 'none', subtle: '0 2px 8px #00000024', elevated: '0 12px 36px #00000040' })[surface.shadow as 'none' | 'subtle' | 'elevated'];
  const filter = [surface.blur != null ? `blur(${surface.blur}px)` : '', surface.saturation != null ? `saturate(${surface.saturation}%)` : ''].filter(Boolean);
  if (filter.length) material.filter = filter.join(' ');
  if (surface.tint) material.tint = `linear-gradient(180deg, ${surface.tint.top ?? '#00000000'} 0%, ${surface.tint.middle ?? '#00000000'} 50%, ${surface.tint.bottom ?? '#00000000'} 100%)`;
  if (surface.fade === 'outer-corners') {
    for (const [key, edge] of [['mask', 'left'], ['mask_right', 'right']] as const) {
      // m=(1-x+|2y-1|)/2：外角为 1，外侧中点为 0.5，内侧中点为 0。
      // 单张矢量蒙版保持上下半区连续，避免分块 CSS 图像在半像素边界留缝。
      const start = edge === 'left' ? 0 : 1;
      const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 2" preserveAspectRatio="none" shape-rendering="crispEdges">`
        + `<defs><linearGradient id="g" x1="${start}" y1="0" x2="${1 - start}" y2="1"><stop stop-color="white"/><stop offset="1" stop-color="black"/></linearGradient></defs>`
        + `<g fill="url(#g)"><rect width="1" height="1"/><rect width="1" height="1" transform="translate(0 2) scale(1 -1)"/></g></svg>`;
      material[key] = `url("data:image/svg+xml,${encodeURIComponent(svg)}") luminance no-repeat 0 0 / 100% 100%`;
    }
  }
  return material;
}


/** 装饰跟随同一次外观发布；图片尺寸来自真实资源，不维护另一份布局元数据。 */
export function resolveComposerOrnament(
  images: Readonly<Record<string, string>>, sizes: Readonly<Record<string, ImageDimensions>>,
): Record<string, string> {
  const ratio = (role: typeof ornamentRoles[number]) => sizes[role].width / sizes[role].height;
  const capRatio = ratio('cap');
  const bandRatio = 2 * capRatio + ratio('body');
  return {
    ...Object.fromEntries(ornamentRoles.map(role => [role, `url(${JSON.stringify(images[role])})`])),
    display: 'block', clearance: '44px', 'input-padding': '24px 18px 0', 'toolbar-padding': '8px 15px 14px',
    'band-ratio': String(bandRatio), 'cap-width': `${100 * capRatio / bandRatio}%`,
    'center-ratio': String(ratio('center')),
    'corner-ratio': String(ratio('corner')),
  };
}
