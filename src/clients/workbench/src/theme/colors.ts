import { t } from '../../../shared/core/i18n/index.js';
import { isHighContrast } from '../../upstream/src/vs/platform/theme/common/theme.js';
import { registerColor, transparent } from '../../upstream/src/vs/platform/theme/common/colorRegistry.js';
import { Color } from '../../upstream/src/vs/base/common/color.js';
import type { IColorTheme } from '../../upstream/src/vs/platform/theme/common/themeService.js';

// 产品表面从宿主角色继承，也可独立于 Monaco 和原生 Webview 覆盖。
registerColor('backyard.surface.background', 'editor.background', t('appearance.surfaceBackground'));
registerColor('backyard.surface.foreground', 'editor.foreground', t('appearance.surfaceForeground'));
registerColor('backyard.readingPage.background', 'editorWidget.background', t('appearance.readingPageBackground'));
export const errorBackground = registerColor('backyard.error.background', null, t('appearance.errorBackground'));
export const errorForeground = registerColor('backyard.error.foreground', null, t('appearance.errorForeground'));
registerColor('backyard.codeBackground', 'textCodeBlock.background', t('appearance.codeBackground'));
registerColor('backyard.codeForeground', 'editor.foreground', t('appearance.codeForeground'));
registerColor('backyard.linkForeground', 'textLink.foreground', t('appearance.linkForeground'));
registerColor('backyard.chat.background', 'editor.background', t('appearance.chatBackground'));
registerColor('backyard.chat.inputBackground', 'input.background', t('appearance.inputBackground'));
registerColor('backyard.chat.inputForeground', 'input.foreground', t('appearance.inputForeground'));
registerColor('backyard.chat.inputPlaceholderForeground', 'input.placeholderForeground', t('appearance.inputPlaceholderForeground'));
export const formPlaceholderForeground = registerColor('backyard.input.placeholderForeground', transparent('input.foreground', 0.82), t('appearance.formPlaceholderForeground'));
registerColor('backyard.chat.requestBackground', 'chat.requestBackground', t('appearance.requestBackground'));
registerColor('backyard.chat.requestForeground', 'editor.foreground', t('appearance.requestForeground'));
registerColor('backyard.chat.textShadow', Color.transparent, t('appearance.textShadow'));

// 为 CSS 和 Color 在混合 8 位颜色时的取整差留出余量。
export const panelTextContrast = 4.6;

export function translucentPanelContrast(theme: IColorTheme) {
  const panel = theme.getColor('panel.background');
  if (!panel || panel.isOpaque() || isHighContrast(theme.type)) return;
  // 壁纸从纯黑到纯白时，面板合成色的两端决定最低对比度。
  const darkest = panel.makeOpaque(Color.black);
  const lightest = panel.makeOpaque(Color.white);
  const lightText = lightest.getContrastRatio(Color.white) >= darkest.getContrastRatio(Color.black);
  const text = lightText ? Color.white : Color.black;
  let background = lightText ? lightest : darkest;
  const tint = background.getContrastRatio(text) < panelTextContrast
    ? (lightText ? Color.black : Color.white).transparent(0.56) : undefined;
  if (tint) background = tint.makeOpaque(background);
  const readable = (color: Color) => {
    const opaque = color.makeOpaque(background);
    const candidate = lightText ? background.increaseRelativeLuminace(opaque, panelTextContrast)
      : background.reduceRelativeLuminace(opaque, panelTextContrast);
    if (candidate.isLighterThan(background) !== lightText) return text;
    return candidate.equals(opaque) ? color : candidate;
  };
  return { background, lightText, text, tint, readable };
}
