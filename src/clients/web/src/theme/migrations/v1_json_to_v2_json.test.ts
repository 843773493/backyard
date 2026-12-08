import { expect, test } from 'bun:test';
import { upgradeAppearanceSelection } from './v1_json_to_v2_json.js';
import { readAppearanceSettings } from '../appearance.js';

test('一次转换保留稳定身份和全部用户覆盖，不修改原件', () => {
  const source = { theme: { gateway_id: 'gateway', package_id: 'lake', package_version: '1.0.9', plugin_id: 'lake', theme_id: 'lake' },
    overrides: { surfaces: { composer: { blur: 0 } }, background: { position: 'left' } } };
  const converted = upgradeAppearanceSelection(source)!;
  expect(converted).toEqual({ ...source, theme: { gateway_id: 'gateway', package_id: 'lake', plugin_id: 'lake', theme_id: 'lake' } });
  expect(source.theme.package_version).toBe('1.0.9');
  expect(upgradeAppearanceSelection(converted)).toBeUndefined();
  expect(() => readAppearanceSettings(source)).toThrow();
  expect(readAppearanceSettings(converted).overrides).toEqual(source.overrides);
});

test('未知旧结构拒绝转换', () => {
  expect(() => upgradeAppearanceSelection({ theme: { package_version: '1.0.9', unknown: true } })).toThrow();
});
