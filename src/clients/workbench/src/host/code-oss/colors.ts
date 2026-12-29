import { isDark, isHighContrast } from '../../../upstream/src/vs/platform/theme/common/theme.js';
import { chartsGreen } from '../../../upstream/src/vs/platform/theme/common/colorRegistry.js';
import { asCssVariableName } from '../../../upstream/src/vs/platform/theme/common/colorUtils.js';
import { registerThemingParticipant } from '../../../upstream/src/vs/platform/theme/common/themeService.js';
import { Color } from '../../../upstream/src/vs/base/common/color.js';
import { ColorThemeData } from '../../../upstream/src/vs/workbench/services/themes/common/colorThemeData.js';
import type { IColorTheme } from '../../../upstream/src/vs/platform/theme/common/themeService.js';
import type { IColorMap } from '../../../upstream/src/vs/workbench/services/themes/common/workbenchThemeService.js';
import { errorBackground, errorForeground, formPlaceholderForeground, panelTextContrast, translucentPanelContrast } from '../../theme/colors.js';

const panelTextColors = [
  ['foreground', 'text-body'],
  ['descriptionForeground', 'text-muted'],
  ['backyard.surface.foreground', 'text-primary'],
  ['backyard.linkForeground', 'link-foreground'],
  ['errorForeground', 'status-danger'],
  ['editorWarning.foreground', 'status-warning'],
  ['editorInfo.foreground', 'status-info'],
  ['testing.iconPassed', 'status-success'],
  ['progressBar.background', 'progress-background'],
  ['list.errorForeground'], ['list.warningForeground'],
  ['problemsErrorIcon.foreground'], ['problemsWarningIcon.foreground'], ['problemsInfoIcon.foreground'],
] as const;

registerThemingParticipant((theme, collector) => {
  collector.addRule(`.monaco-workbench { --bkyd-color-scheme: ${isDark(theme.type) ? 'dark' : 'light'}; }`);
  // 壁纸主题可单独改变表单配色，原生日历图标要与输入文字保持相同明暗。
  const inputText = theme.getColor('settings.textInputForeground') ?? theme.getColor('input.foreground');
  if (inputText) collector.addRule(`.monaco-workbench { --bkyd-settings-input-color-scheme: ${inputText.isLighter() ? 'dark' : 'light'}; }`);
  const errorFill = theme.getColor(errorBackground, false);
  const errorText = theme.getColor(errorForeground, false);
  if (!isHighContrast(theme.type) && errorFill?.isOpaque() && errorText?.isOpaque() && errorFill.getContrastRatio(errorText) >= 4.5) {
    collector.addRule(`.monaco-workbench { --bkyd-error-palette-background: ${errorFill}; --bkyd-error-palette-foreground: ${errorText}; }`);
  }
  const contrast = translucentPanelContrast(theme);
  if (!contrast) return;
  const { background, lightText, text, tint, readable } = contrast;
  const panel = '.monaco-workbench.backyard-theme-background .part.panel';
  if (tint) collector.addRule(`${panel} { background-image: linear-gradient(${tint}, ${tint}); }`);

  const declarations = panelTextColors.flatMap(([id, role]) => {
    const source = theme.getColor(id);
    if (!source) return [];
    const color = readable(source);
    return [`${asCssVariableName(id)}: ${color}`, ...(role ? [`--bkyd-${role}: ${color}`] : [])];
  });
  // 状态图标按图形对比度校正，避免采用正文的黑白回退。
  const green = theme.getColor(chartsGreen);
  if (green) declarations.push(`--bkyd-chart-success: ${background.ensureConstrast(green.makeOpaque(background), 3.1)}`);
  // 原生列表和产品视图共享同一个链接色；局部变量不会改动面板外的菜单和编辑器。
  declarations.push('--vscode-textLink-foreground: var(--bkyd-link-foreground)', 'color: var(--vscode-foreground)');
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
      const prefix = state === 'activeSelection' ? '--bkyd-active-selection' : '--bkyd-inactive-selection';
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
    ['textLink.foreground', 'backyard.linkForeground'],
    ['textLink.activeForeground', 'textLink.foreground'],
    ['textPreformat.background', 'backyard.codeBackground'],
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
