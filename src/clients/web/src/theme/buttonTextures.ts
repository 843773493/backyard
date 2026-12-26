import buttonThemeSlots from '../../../../../app/schemas/gateway/button_theme_slots.json';
import type { PluginThemeButton, PluginThemeButtonTexture } from '@backyard/protocol/json/gateway/v2/service_plugin';

export { buttonThemeSlots };
export const buttonSlots = Object.values(buttonThemeSlots);
export const voiceSlots = [buttonThemeSlots.composerDictation, buttonThemeSlots.composerCall];
export const assetIdPattern = '^[a-f0-9]{64}$';
const assetId = new RegExp(assetIdPattern);
type UserTexture = { mode: 'none' } | { mode: 'image'; gateway_id: string; asset_id: string; slice: number };
interface UserStyle { border_texture?: UserTexture; icon_image?: { gateway_id: string; asset_id: string } }
export interface UserButtonControls { button?: { default?: UserStyle; slots?: Record<string, UserStyle> } }
export interface EffectiveTexture {
  asset: { kind: 'package'; path: string } | { kind: 'user'; gatewayId: string; assetId: string };
  slice?: number;
  field: string;
}

/** 省略及显式关闭保留到逐字段合并，完整图片值整体替换。 */
export function readButtonControls(
  raw: unknown, object: (value: unknown, path: string, allowed: readonly string[]) => Record<string, unknown>,
): UserButtonControls {
  const { button } = object(raw, 'overrides.controls', ['button']);
  if (button === undefined) return {};
  const { default: inherited, slots } = object(button, 'overrides.controls.button', ['default', 'slots']);
  const readStyle = (value: unknown, field: string, voice = false) => {
    const { border_texture: rawTexture, icon_image } = object(value, field, voice ? ['border_texture', 'icon_image'] : ['border_texture']);
    if (icon_image !== undefined) {
      const image = object(icon_image, field + '.icon_image', ['gateway_id', 'asset_id']);
      if (typeof image.gateway_id !== 'string' || !image.gateway_id.trim()
        || typeof image.asset_id !== 'string' || !assetId.test(image.asset_id)) {
        throw new Error(`${field}.icon_image: 需要有效的 gateway_id 和 asset_id`);
      }
    }
    if (rawTexture === undefined) return;
    field += '.border_texture';
    const texture = object(rawTexture, field, ['mode', 'gateway_id', 'asset_id', 'slice']);
    if (texture.mode === 'none' && Object.keys(texture).length === 1) return;
    if (texture.mode !== 'image' || typeof texture.gateway_id !== 'string' || !texture.gateway_id
      || typeof texture.asset_id !== 'string' || !assetId.test(texture.asset_id)
      || typeof texture.slice !== 'number' || !Number.isSafeInteger(texture.slice) || texture.slice <= 0) {
      throw new Error(`${field}: 需要 mode=none，或 mode=image 及有效的 gateway_id、asset_id 和正整数 slice`);
    }
  };
  if (inherited !== undefined) readStyle(inherited, 'overrides.controls.button.default');
  if (slots !== undefined) {
    for (const [slot, value] of Object.entries(object(slots, 'overrides.controls.button.slots', buttonSlots))) {
      readStyle(value, `overrides.controls.button.slots.${slot}`, voiceSlots.includes(slot));
    }
  }
  return raw as UserButtonControls;
}

export function mergeButtonTextures(theme?: PluginThemeButton, user?: UserButtonControls['button']): Map<string, EffectiveTexture | null> {
  const packageTexture = (texture: PluginThemeButtonTexture | undefined, field: string): EffectiveTexture | null | undefined => {
    if (!texture) return undefined;
    if (texture.mode === 'none') return null;
    if (texture.mode !== 'image' || !texture.path || !texture.slice) throw new Error(`主题 ${field} 无效`);
    return { asset: { kind: 'package', path: texture.path }, slice: texture.slice, field };
  };
  const userTexture = (texture: UserTexture | undefined, field: string): EffectiveTexture | null | undefined => {
    if (!texture) return undefined;
    if (texture.mode === 'none') return null;
    return { asset: { kind: 'user', gatewayId: texture.gateway_id, assetId: texture.asset_id }, slice: texture.slice, field: `overrides.controls.button.${field}` };
  };
  let defaultTexture = packageTexture(theme?.default?.border_texture, 'default.border_texture');
  const userDefault = userTexture(user?.default?.border_texture, 'default.border_texture');
  if (userDefault !== undefined) defaultTexture = userDefault;
  const result = new Map<string, EffectiveTexture | null>([['default', defaultTexture ?? null]]);
  for (const slot of buttonSlots) {
    const icon = user?.slots?.[slot]?.icon_image;
    if (icon) result.set(slot + '.icon', {
      asset: { kind: 'user', gatewayId: icon.gateway_id, assetId: icon.asset_id },
      field: `overrides.controls.button.slots.${slot}.icon_image`,
    });
    const candidates = [
      userTexture(user?.slots?.[slot]?.border_texture, `slots.${slot}.border_texture`),
      userDefault,
      packageTexture(theme?.slots?.[slot]?.border_texture, `slots.${slot}.border_texture`),
    ];
    const override = candidates.find(texture => texture !== undefined);
    if (override !== undefined) result.set(slot, override);
  }
  return result;
}

const assets = new EventTarget();
type AssetChange = { gatewayId: string; assetId: string; available: boolean };
export function notifyAppearanceAssetChanged(change: AssetChange): void {
  assets.dispatchEvent(new CustomEvent('change', { detail: change }));
}
export function onAppearanceAssetChanged(listener: (change: AssetChange) => void): () => void {
  const receive = (event: Event) => listener((event as CustomEvent<AssetChange>).detail);
  assets.addEventListener('change', receive);
  return () => assets.removeEventListener('change', receive);
}
