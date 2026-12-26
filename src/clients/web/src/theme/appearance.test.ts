import { describe, expect, test } from 'bun:test';
import { mergeButtonTextures, voiceSlots } from "./buttonTextures";
import { mergeAppearanceSurfaces, readAppearanceSettings, resolveSurfaceMaterial, resolveComposerOrnament, ornamentRoles } from './appearance';

const selection = { gateway_id: 'gateway', package_id: 'theme', plugin_id: 'lake', theme_id: 'lake' };
describe('单一外观设置', () => {
  test('局部用户覆盖保留主题其它属性，零值可明确关闭效果', () => {
    const appearance = readAppearanceSettings({ theme: selection, overrides: { surfaces: { composer: { radius: 0, blur: 0 } } } });
    expect(mergeAppearanceSurfaces({ composer: { radius: 16, blur: 12, border_width: 1 } }, appearance.overrides.surfaces).composer)
      .toEqual({ radius: 0, blur: 0, border_width: 1 });
    expect(appearance.theme).toEqual(selection);
  });
  test('用户背景只保存填写字段，不将产品默认值变成覆盖', () => {
    const appearance = readAppearanceSettings({ overrides: { background: { image: 'https://example.com/lake.webp' } } });
    expect(appearance.overrides.background).toEqual({ image: 'https://example.com/lake.webp' });
  });
  test('独立场景与配色分别保存；拒绝双来源与无效播放偏好', () => {
    const scene = { ...selection, theme_id: 'scene' };
    const background = { scene, playback: { mode: 'still', fit: 'contain' } as const };
    expect(readAppearanceSettings({ theme: selection, overrides: { background } }))
      .toEqual({ theme: selection, overrides: { background } });
    for (const invalid of [
      { ...background, image: '' }, { scene: { ...scene, version: '1.0.0' } }, { playback: { fit: 'stretch' } },
    ]) {
      expect(() => readAppearanceSettings({ overrides: { background: invalid } })).toThrow();
    }
  });
  test('角落遮罩只作用于材质，用户可明确关闭', () => {
    const masked = resolveSurfaceMaterial({ fade: 'outer-corners' });
    expect(masked.mask).toContain('luminance');
    expect(masked.mask).toContain(encodeURIComponent('x1="0" y1="0" x2="1" y2="1"'));
    expect(masked.mask_right).toContain(encodeURIComponent('x1="1" y1="0" x2="0" y2="1"'));
    const merged = mergeAppearanceSurfaces({ sidebar: { blur: 3, fade: 'outer-corners' } }, { sidebar: { fade: 'none' } });
    expect(resolveSurfaceMaterial(merged.sidebar!)).toEqual({ filter: 'blur(3px)' });
  });
  test('用户按色点覆盖渐变，合成同时保留主题模糊与饱和度', () => {
    const settings = readAppearanceSettings({ overrides: { surfaces: { sidebar: { tint: { middle: '#00000000' }, saturation: 0 } } } });
    const surface = mergeAppearanceSurfaces({ sidebar: { blur: 3, saturation: 110, tint: { top: '#08252d66', middle: '#08252d20', bottom: '#08252d80' } } }, settings.overrides.surfaces).sidebar!;
    expect(resolveSurfaceMaterial(surface)).toEqual({
      filter: 'blur(3px) saturate(0%)',
      tint: 'linear-gradient(180deg, #08252d66 0%, #00000000 50%, #08252d80 100%)',
    });
    expect(resolveSurfaceMaterial({})).toEqual({});
    expect(resolveSurfaceMaterial({ tint: { top: '#08252d66' } }).tint)
      .toBe('linear-gradient(180deg, #08252d66 0%, #00000000 50%, #00000000 100%)');
  });
  test.each([
    { css: 'body { display: none }' },
    { surfaces: { unknown: { radius: 8 } } },
    { surfaces: { composer: { blur: 25 } } },
    { surfaces: { composer: { radius: -1 } } },
    { surfaces: { dialog: { shadow: 'url(https://example.com)' } } },
    { surfaces: { sidebar: { tint: { top: 'url(https://example.com)' } } } },
    { surfaces: { sidebar: { tint: { angle: 45 } } } },
    { surfaces: { sidebar: { saturation: 201 } } },
    { surfaces: { sidebar: { fade: 'diagonal' } } },
    { surfaces: { sidebar: { fade: ['none'] } } },
    { surfaces: { composer: { fade: 'outer-corners' } } },
    { colors: { 'editor.background': 'url(https://example.com)' } },
  ])('拒绝未开放字段和可执行样式 %j', overrides => {
    expect(() => readAppearanceSettings({ overrides })).toThrow();
  });
});


describe('Composer 五组装饰', () => {
  const images = Object.fromEntries(ornamentRoles.map(role => [role, `https://example.com/${role}.png`]));
  test('空对象撤销整组图片，保留同角色的其它表面设置', () => {
    const overrides = readAppearanceSettings({ overrides: { surfaces: { composer: { ornament: {} } } } });
    const surface = mergeAppearanceSurfaces({ composer: { radius: 25, ornament: images } }, overrides.overrides.surfaces).composer;
    expect(surface).toEqual({ radius: 25, ornament: {} });
  });
  test('装饰尺寸来自各图片的实际尺寸', () => {
    const dimensions = Object.fromEntries(ornamentRoles.map(role => [role, { width: 180, height: 81 }]));
    const material = resolveComposerOrnament(images, dimensions);
    expect(Number(material['band-ratio'])).toBeCloseTo(540 / 81);
    expect(parseFloat(material['cap-width'])).toBeCloseTo(100 / 3);
    expect(material.center).toBe('url("https://example.com/center.png")');
  });
  test.each([
    { composer: { ornament: { center: 'https://example.com/image.png' } } },
    { sidebar: { ornament: images } },
    { composer: { ornament: { ...images, center: 'file:///tmp/leaf.png' } } },
    { composer: { ornament: { ...images, css: 'body{display:none}' } } },
  ])('拒绝不完整、错角色或非 HTTP 装饰 %j', surfaces => {
    expect(() => readAppearanceSettings({ overrides: { surfaces } })).toThrow();
  });
});

test("听写与通话图标分别覆盖和清除，保留边框纹理", () => {
  const icon = { gateway_id: "gw", asset_id: "b".repeat(64) };
  for (const slot of voiceSlots) {
    const read = (enabled: boolean) => {
      const style = { border_texture: { mode: "none" }, ...(enabled ? { icon_image: icon } : {}) };
      const appearance = readAppearanceSettings({ overrides: { controls: { button: { slots: { [slot]: style } } } } });
      return mergeButtonTextures(undefined, appearance.overrides.controls?.button);
    };
    expect(read(true).get(slot + ".icon")?.asset).toEqual({ kind: "user", gatewayId: "gw", assetId: icon.asset_id });
    expect(read(false).has(slot + ".icon")).toBeFalse();
    expect(read(false).get(slot)).toBeNull();
  }
});
