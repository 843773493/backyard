import { readAppearanceSettings } from '../appearance.js';

/** 已核实开发 profile 的无损转换；普通解析器不接受旧版本字段。 */
export function upgradeAppearanceSelection(value: unknown) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return;
  const appearance = value as Record<string, unknown>;
  const theme = appearance.theme;
  if (!theme || typeof theme !== 'object' || Array.isArray(theme) || !Object.hasOwn(theme, 'package_version')) return;
  const { package_version, ...identity } = theme as Record<string, unknown>;
  if (typeof package_version !== 'string' || !package_version) throw new Error('旧主题选择的 package_version 无效');
  const upgraded = { ...appearance, theme: identity };
  readAppearanceSettings(upgraded);
  return upgraded;
}
