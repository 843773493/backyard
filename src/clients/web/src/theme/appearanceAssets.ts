import { DEFAULT_API_REQUEST_TIMEOUT_MS } from '../api/http.js';
import { errorMessage } from '../utils/errorMessage.js';
import { ornamentRoles, resolveComposerOrnament } from './appearance.js';
import { preloadThemeImage, type AppearanceBackground, type ImageDimensions } from './backgroundImage.js';
import { t } from '../../../shared/core/i18n/index.js';

type ImageAsset = { url: string; packageAsset: boolean };
interface TextureAsset extends ImageAsset { slice?: number; field: string; error?: string }
export interface AppearanceAssetInputs {
  background: AppearanceBackground;
  independentBackground?: boolean;
  ornaments?: Record<string, string>;
  packageOrnaments: boolean;
  textures: ReadonlyMap<string, TextureAsset | null>;
}

/** 只缓存本次外观实际使用的已解码尺寸，不缓存原图正文。 */
export type PreparedAppearanceImages = ReadonlyMap<string, ImageDimensions>;
export interface PreparedAppearanceAssets {
  background: AppearanceBackground;
  ornament: Record<string, string>;
  textures: Map<string, string>;
  images: Map<string, ImageDimensions>;
  warnings: Set<string>;
  withdrawTheme: boolean;
}

async function readTexture(url: string, signal: AbortSignal): Promise<ImageDimensions> {
  const response = await fetch(url, { signal, credentials: 'same-origin' });
  if (!response.ok) throw new Error(`HTTP ${response.status} ${url} (${response.headers.get('X-Request-ID') ?? '无 request_id'})`);
  const blob = await response.blob();
  const bytes = new Uint8Array(await blob.slice(0, 12).arrayBuffer());
  const header = String.fromCharCode(...bytes);
  if ((blob.type !== 'image/png' || !header.startsWith('\x89PNG\r\n\x1a\n'))
    && (blob.type !== 'image/webp' || !header.startsWith('RIFF') || header.slice(8) !== 'WEBP')) {
    throw new Error(`按钮图片须为 PNG 或 WebP: ${url}`);
  }
  signal.throwIfAborted();
  const objectUrl = URL.createObjectURL(blob);
  try { return await preloadThemeImage(objectUrl, signal); }
  finally { URL.revokeObjectURL(objectUrl); }
}

export function createAppearanceAssetReader(
  previous: PreparedAppearanceImages,
  unavailable: ReadonlySet<string>,
  signal: AbortSignal,
) {
  // 主题及用户覆盖的回退投影共用读取结果，每张图只可因超时重试一次。
  const reads = new Map<string, Promise<ImageDimensions>>();
  return (url: string, texture: boolean, cachedOnly: boolean): Promise<ImageDimensions> => {
    const key = texture ? `texture:${url}` : url;
    if (unavailable.has(url)) return Promise.reject(new Error(`图片已删除或不属于当前 Gateway: ${url}`));
    const cached = previous.get(key);
    if (cached) return Promise.resolve(cached);
    if (cachedOnly) return Promise.reject(new Error('图片尚未准备'));

    let pending = reads.get(key);
    if (!pending) {
      const load = texture ? readTexture : preloadThemeImage;
      const attempt = async () => {
        const deadline = AbortSignal.any([signal, AbortSignal.timeout(DEFAULT_API_REQUEST_TIMEOUT_MS)]);
        try { return await load(url, deadline); }
        catch (error) {
          deadline.throwIfAborted();
          throw error;
        }
      };
      pending = attempt().catch(async error => {
        signal.throwIfAborted();
        if (!(error instanceof DOMException) || error.name !== 'TimeoutError') throw error;
        // 先让浏览器释放旧的 Image 请求，避免同 URL 的重试再次挂在原请求上。
        await new Promise<void>(resolve => setTimeout(resolve, 0));
        signal.throwIfAborted();
        return attempt();
      });
      reads.set(key, pending);
    }
    return pending;
  };
}

export async function prepareAppearanceAssets(
  input: AppearanceAssetInputs,
  readImage: ReturnType<typeof createAppearanceAssetReader>,
  cachedOnly = false,
): Promise<PreparedAppearanceAssets> {
  const result: PreparedAppearanceAssets = { background: input.background, ornament: {}, textures: new Map(),
    images: new Map(), warnings: new Set(), withdrawTheme: false };
  const read = (url: string, texture = false) => {
    return readImage(url, texture, cachedOnly).then(dimensions => {
      const key = texture ? `texture:${url}` : url;
      result.images.set(key, dimensions);
      return dimensions;
    });
  };
  const fail = (owner: ImageAsset, field: string, error: unknown) => {
    if (cachedOnly) return;
    result.withdrawTheme ||= owner.packageAsset;
    result.warnings.add(`${field} · ${errorMessage(error)}`);
  };
  const prepareBackground = async () => {
    if (!input.background.image) return;
    try { await read(input.background.image); }
    catch (error) {
      result.background = { ...input.background, image: '' };
      if (!cachedOnly) {
        result.withdrawTheme ||= !input.independentBackground;
        result.warnings.add(t('appearance.imageWarning', errorMessage(error)));
      }
    }
  };
  const prepareOrnament = async () => {
    const images = input.ornaments;
    if (!images || !Object.keys(images).length) return;
    const entries = await Promise.all(ornamentRoles.map(async role => {
      const asset = { url: images[role], packageAsset: input.packageOrnaments };
      try { return [role, await read(asset.url)] as const; }
      catch (error) { fail(asset, `composer.ornament.${role}`, error); return null; }
    }));
    if (entries.every(entry => entry !== null)) result.ornament = resolveComposerOrnament(images, Object.fromEntries(entries));
  };
  const prepareTextures = [...input.textures].map(async ([slot, asset]) => {
    if (!asset) {
      result.textures.set(slot, 'none');
      return;
    }
    try {
      if (asset.error) throw new Error(asset.error);
      const { width, height } = await read(asset.url, true);
      if (asset.slice === undefined) {
        result.textures.set(slot, `url(${JSON.stringify(asset.url)})`);
        return;
      }
      if (2 * asset.slice >= Math.min(width, height)) throw new Error(`图片宽高必须大于两倍 slice，实际为 ${width} × ${height}`);
      result.textures.set(slot, `url(${JSON.stringify(asset.url)}) ${asset.slice}`);
    } catch (error) {
      result.textures.set(slot, 'none');
      fail(asset, asset.field, error);
    }
  });
  await Promise.all([prepareBackground(), prepareOrnament(), ...prepareTextures]);
  return result;
}
