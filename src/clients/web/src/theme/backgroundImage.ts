import { t } from '../../../shared/core/i18n/index.js';

export const APPEARANCE_SETTING = "backyard.appearance";
export const DEFAULT_THEME_BACKGROUND_OVERLAY = "linear-gradient(180deg, rgb(17 19 24 / 0.08) 0%, rgb(17 19 24 / 0.16) 54%, rgb(17 19 24 / 0.44) 100%)";

/** 当前 Workbench profile 的展示配置，不属于 Gateway 业务协议。 */
export interface AppearanceBackground {
  image: string;
  position: string;
  size: string;
  repeat: "no-repeat" | "repeat" | "repeat-x" | "repeat-y" | "space" | "round";
  overlay: string;
}
export const DEFAULT_BACKGROUND: AppearanceBackground = {
  image: "", position: "center", size: "cover", repeat: "no-repeat", overlay: DEFAULT_THEME_BACKGROUND_OVERLAY,
};

export function readAppearanceBackground(value: unknown): AppearanceBackground {
  if (typeof value !== "object" || value === null || Array.isArray(value)) throw new Error(t('appearance.objectRequired', `${APPEARANCE_SETTING}.overrides.background`));
  const background = { ...DEFAULT_BACKGROUND, ...value };
  for (const key of Object.keys(background)) {
    if (!Object.hasOwn(DEFAULT_BACKGROUND, key) || typeof background[key as keyof AppearanceBackground] !== "string") {
      throw new Error(t('appearance.propertyInvalid', `${APPEARANCE_SETTING}.overrides.background`, key));
    }
  }
  if (background.image) {
    const url = new URL(background.image);
    if (!["http:", "https:"].includes(url.protocol)) throw new Error(t('appearance.httpImageRequired'));
  }
  return background;
}

export interface ImageDimensions { width: number; height: number }

/** 预载原 URL，保留浏览器原生跨域显示能力。取消同时停止等待读取和解码。 */
export async function preloadThemeImage(
  url: string,
  signal: AbortSignal,
  createImage: () => HTMLImageElement = () => new Image(),
): Promise<ImageDimensions> {
  signal.throwIfAborted();
  const image = createImage();
  return new Promise((resolve, reject) => {
    const dispose = () => {
      signal.removeEventListener('abort', abort);
      image.onload = image.onerror = null;
    };
    const abort = () => {
      dispose();
      image.removeAttribute('src');
      reject(signal.reason);
    };
    const fail = () => {
      dispose();
      reject(new Error(t('appearance.imageLoadFailed', url)));
    };
    signal.addEventListener('abort', abort, { once: true });
    image.onload = () => {
      void image.decode().then(() => {
        dispose();
        if (image.naturalWidth && image.naturalHeight) resolve({ width: image.naturalWidth, height: image.naturalHeight });
        else fail();
      }, fail);
    };
    image.onerror = fail;
    image.src = url;
  });
}

export function applyBackground(background: AppearanceBackground, root: HTMLElement): void {
  root.style.setProperty("--bkyd-background-image", background.image ? `url(${JSON.stringify(background.image)})` : "none");
  for (const key of ["position", "size", "repeat", "overlay"] as const) {
    if (background.image) root.style.setProperty(`--bkyd-background-${key}`, background[key]);
    else root.style.removeProperty(`--bkyd-background-${key}`);
  }
}
