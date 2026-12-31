import { Color } from '../../../upstream/src/vs/base/common/color.js';
import type { IColorTheme } from '../../../upstream/src/vs/platform/theme/common/themeService.js';
import type { IColorMap, IWorkbenchThemeService } from '../../../upstream/src/vs/workbench/services/themes/common/workbenchThemeService.js';
import { TITLE_BAR_ACTIVE_FOREGROUND, TITLE_BAR_INACTIVE_FOREGROUND } from '../../../upstream/src/vs/workbench/common/theme.js';
import { applyBackground } from '../../../../web/src/theme/backgroundImage.js';
import { resolveColorOverlay } from './colors.js';
import './appearance.css';
import '../../theme/pluginTheme.css';
import './paneAppearance.css';

type BackgroundImageSettings = Parameters<typeof applyBackground>[0];

export function projectCodeOssColors(themes: IWorkbenchThemeService, colors: IColorMap) {
  return themes.registerColorThemeOverlay(base => resolveColorOverlay(base, colors));
}

export function publishCodeOssWindowControls(container: HTMLElement, theme: IColorTheme, forcedColors: boolean): void {
  const document = container.ownerDocument;
  const window = document.defaultView;
  if (!window?.backyardWindowControls) return;
  let active = theme.getColor(TITLE_BAR_ACTIVE_FOREGROUND) ?? Color.white;
  let inactive = theme.getColor(TITLE_BAR_INACTIVE_FOREGROUND) ?? active;
  if (forcedColors) {
    // 解析当前系统的正文色，保留 Windows 自定义的高对比配色。
    const probe = document.createElement('span');
    probe.style.cssText = 'display:none; color:CanvasText; forced-color-adjust:none';
    container.append(probe);
    active = inactive = Color.Format.CSS.parse(window.getComputedStyle(probe).color) ?? active;
    probe.remove();
  }
  void window.backyardWindowControls.setSymbolColors(Color.Format.CSS.formatHexA(active), Color.Format.CSS.formatHexA(inactive))
    .catch(error => console.error('同步窗口控件颜色失败', error));
}

export function paintCodeOssAppearance(container: HTMLElement, accessible: boolean, background: BackgroundImageSettings,
  appearance: { active: boolean; styles: ReadonlyMap<string, string>; classes: ReadonlySet<string> } | undefined): void {
  for (const name of [...container.classList]) {
    if (name.startsWith('backyard-theme-')) container.classList.remove(name);
  }
  for (const key of Array.from(container.style)) {
    if (key.startsWith('--backyard-theme-')) container.style.removeProperty(key);
  }
  for (const material of container.querySelectorAll(':scope > .backyard-theme-corner-material')) material.remove();
  const active = appearance?.active;
  container.classList.toggle('backyard-plugin-theme', Boolean(active));
  container.classList.toggle('backyard-accessible-colors', accessible);
  applyBackground(background, container);
  if (background.image) container.classList.add('backyard-theme-background');
  for (const [role, radius] of [['background', background.blur], ['reading', background.readingBlur]] as const) {
    if (!background.image || !radius) continue;
    container.classList.add(`backyard-theme-${role}-blur`);
    container.style.setProperty(`--backyard-theme-${role}-blur`, `blur(${radius}px)`);
  }
  if (!active) {
    container.style.removeProperty('--bkyd-surface-background-images');
    return;
  }
  container.style.setProperty('--bkyd-surface-background-images', 'none');
  for (const name of appearance.classes) container.classList.add(name);
  for (const [key, value] of appearance.styles) container.style.setProperty(key, value);
  if (appearance.classes.has('backyard-theme-sidebar-mask')) {
    for (const region of ['primary', 'auxiliary']) {
      const layer = container.ownerDocument.createElement('div');
      layer.className = `backyard-theme-corner-material ${region}`;
      layer.setAttribute('aria-hidden', 'true');
      container.append(layer);
    }
  }
}
