import { t } from '../../../shared/core/i18n/index.js';
import { isDark, isHighContrast } from '../../upstream/src/vs/platform/theme/common/theme.js';
import { chartsGreen, registerColor, transparent } from '../../upstream/src/vs/platform/theme/common/colorRegistry.js';
import { asCssVariableName } from '../../upstream/src/vs/platform/theme/common/colorUtils.js';
import { registerThemingParticipant } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { Color } from '../../upstream/src/vs/base/common/color.js';
import { ColorThemeData } from '../../upstream/src/vs/workbench/services/themes/common/colorThemeData.js';
import type { IColorTheme } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import type { IColorMap } from '../../upstream/src/vs/workbench/services/themes/common/workbenchThemeService.js';

// 产品表面从宿主角色继承，也可独立于 Monaco 和原生 Webview 覆盖。
registerColor('boxteam.surface.background', 'editor.background', t('appearance.surfaceBackground'));
registerColor('boxteam.surface.foreground', 'editor.foreground', t('appearance.surfaceForeground'));
registerColor('boxteam.readingPage.background', 'editorWidget.background', t('appearance.readingPageBackground'));
const errorBackground = registerColor('boxteam.error.background', null, t('appearance.errorBackground'));
const errorForeground = registerColor('boxteam.error.foreground', null, t('appearance.errorForeground'));
registerColor('boxteam.codeBackground', 'textCodeBlock.background', t('appearance.codeBackground'));
registerColor('boxteam.linkForeground', 'textLink.foreground', t('appearance.linkForeground'));
registerColor('boxteam.chat.background', 'editor.background', t('appearance.chatBackground'));
registerColor('boxteam.chat.inputBackground', 'input.background', t('appearance.inputBackground'));
registerColor('boxteam.chat.inputForeground', 'input.foreground', t('appearance.inputForeground'));
registerColor('boxteam.chat.inputPlaceholderForeground', 'input.placeholderForeground', t('appearance.inputPlaceholderForeground'));
const formPlaceholderForeground = registerColor('boxteam.input.placeholderForeground', transparent('input.foreground', 0.82), t('appearance.formPlaceholderForeground'));
registerColor('boxteam.chat.requestBackground', 'chat.requestBackground', t('appearance.requestBackground'));
registerColor('boxteam.chat.requestForeground', 'editor.foreground', t('appearance.requestForeground'));
registerColor('boxteam.chat.textShadow', Color.transparent, t('appearance.textShadow'));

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

const panelTextColors = [
  ['foreground', 'text-body'],
  ['descriptionForeground', 'text-muted'],
  ['boxteam.surface.foreground', 'text-primary'],
  ['boxteam.linkForeground', 'link-foreground'],
  ['errorForeground', 'status-danger'],
  ['editorWarning.foreground', 'status-warning'],
  ['editorInfo.foreground', 'status-info'],
  ['testing.iconPassed', 'status-success'],
  ['progressBar.background', 'progress-background'],
  ['list.errorForeground'], ['list.warningForeground'],
  ['problemsErrorIcon.foreground'], ['problemsWarningIcon.foreground'], ['problemsInfoIcon.foreground'],
] as const;

registerThemingParticipant((theme, collector) => {
  collector.addRule(`.monaco-workbench { --bt-color-scheme: ${isDark(theme.type) ? 'dark' : 'light'}; }`);
  const errorFill = theme.getColor(errorBackground, false);
  const errorText = theme.getColor(errorForeground, false);
  if (!isHighContrast(theme.type) && errorFill?.isOpaque() && errorText?.isOpaque() && errorFill.getContrastRatio(errorText) >= 4.5) {
    collector.addRule(`.monaco-workbench { --bt-error-palette-background: ${errorFill}; --bt-error-palette-foreground: ${errorText}; }`);
  }
  const contrast = translucentPanelContrast(theme);
  if (!contrast) return;
  const { background, lightText, text, tint, readable } = contrast;
  const panel = '.monaco-workbench.boxteam-theme-background .part.panel';
  if (tint) collector.addRule(`${panel} { background-image: linear-gradient(${tint}, ${tint}); }`);

  const declarations = panelTextColors.flatMap(([id, role]) => {
    const source = theme.getColor(id);
    if (!source) return [];
    const color = readable(source);
    return [`${asCssVariableName(id)}: ${color}`, ...(role ? [`--bt-${role}: ${color}`] : [])];
  });
  // 状态图标按图形对比度校正，避免采用正文的黑白回退。
  const green = theme.getColor(chartsGreen);
  if (green) declarations.push(`--bt-chart-success: ${background.ensureConstrast(green.makeOpaque(background), 3.1)}`);
  // 原生列表和产品视图共享同一个链接色；局部变量不会改动面板外的菜单和编辑器。
  declarations.push('--vscode-textLink-foreground: var(--bt-link-foreground)', 'color: var(--vscode-foreground)');
  for (const state of ['activeSelection', 'inactiveSelection', 'focus'] as const) {
    const id = `list.${state}Background`;
    const fill = theme.getColor(id);
    const main = theme.getColor(`list.${state}Foreground`) ?? theme.getColor('foreground');
    if (!fill || !main) continue;
    const foreground = readable(main);
    const blended = fill.makeOpaque(background);
    const ratio = foreground.makeOpaque(background).getContrastRatio(blended);
    const adjusted = lightText ? foreground.reduceRelativeLuminace(fill, panelTextContrast)
      : foreground.increaseRelativeLuminace(fill, panelTextContrast);
    declarations.push(`${asCssVariableName(id)}: ${ratio < panelTextContrast ? adjusted.transparent(fill.rgba.a) : fill}`,
      `${asCssVariableName(`list.${state}Foreground`)}: ${foreground}`);
    if (state !== 'focus') {
      const prefix = state === 'activeSelection' ? '--bt-active-selection' : '--bt-inactive-selection';
      declarations.push(`${prefix}-background: var(${asCssVariableName(id)})`,
        `${prefix}-foreground: var(${asCssVariableName(`list.${state}Foreground`)})`);
    }
  }
  collector.addRule(`${panel} > .content { ${declarations.join('; ')}; }`);

  if (theme.defines('outputView.background')) return;
  const output = `${panel} .output-view .monaco-editor`;
  // 选中文本仍使用这些前景色，避免原编辑器的选区底色降低其对比度。
  for (const id of ['selectionBackground', 'inactiveSelectionBackground']) {
    const selection = theme.getColor(`editor.${id}`);
    if (!selection || selection.isTransparent() || selection.makeOpaque(background).isLighterThan(background) !== lightText) continue;
    const ratio = text.getContrastRatio(background) * 1.15;
    const adjusted = lightText ? text.reduceRelativeLuminace(selection, ratio) : text.increaseRelativeLuminace(selection, ratio);
    collector.addRule(`${output} { --vscode-editor-${id}: ${adjusted.transparent(selection.rgba.a)}; }`);
  }
  theme.tokenColorMap.forEach((hex, index) => {
    const color = Color.fromHex(hex);
    const adjusted = readable(color);
    if (!adjusted.equals(color)) collector.addRule(`${output} .view-lines .mtk${index} { color: ${adjusted}; }`);
  });
});

export function resolveColorOverlay(base: IColorTheme, colors: IColorMap): IColorMap {
  if (isHighContrast(base.type)) return {};
  const customColor = (id: string) => base instanceof ColorThemeData ? base.getColorCustomization(id) : undefined;
  const effective = { ...colors };
  if (!effective[formPlaceholderForeground] && !customColor(formPlaceholderForeground)) {
    const placeholder = colors['input.placeholderForeground'] ?? customColor('input.placeholderForeground');
    if (placeholder) effective[formPlaceholderForeground] = placeholder;
  }
  // 沿宿主的默认色关系补齐覆盖，保留用户为局部角色明确指定的颜色。
  for (const [key, source] of [
    ['editorHoverWidget.background', 'editorWidget.background'],
    ['editorHoverWidget.foreground', 'editorWidget.foreground'],
    ['quickInputTitle.background', 'quickInput.background'],
    ['textLink.foreground', 'boxteam.linkForeground'],
    ['textLink.activeForeground', 'textLink.foreground'],
    ['textPreformat.background', 'boxteam.codeBackground'],
    ['textPreformat.foreground', 'editorWidget.foreground'],
    ['checkbox.background', 'dropdown.background'],
    ['settings.dropdownBackground', 'dropdown.background'],
    ['settings.dropdownForeground', 'dropdown.foreground'],
    ['settings.dropdownBorder', 'dropdown.border'],
    ['list.hoverForeground', 'foreground'],
    ['menu.selectionForeground', 'list.activeSelectionForeground'],
    ['actionBar.toggledBackground', 'list.inactiveSelectionBackground'],
    ['settings.headerForeground', 'editorWidget.foreground'],
    ['settings.settingsHeaderHoverForeground', 'settings.headerForeground'],
  ]) {
    if (effective[source] && !customColor(key)) effective[key] ??= effective[source];
  }
  return effective;
}
