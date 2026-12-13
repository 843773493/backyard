import { Color } from '../../upstream/src/vs/base/common/color.js';
import type { IColorTheme } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import type { ITheme } from '@xterm/xterm';
import type { ISearchDecorationOptions } from '@xterm/addon-search';
import {
  ansiColorIdentifiers, TERMINAL_BACKGROUND_COLOR, TERMINAL_FIND_MATCH_BACKGROUND_COLOR,
  TERMINAL_FIND_MATCH_BORDER_COLOR, TERMINAL_FIND_MATCH_HIGHLIGHT_BACKGROUND_COLOR,
  TERMINAL_FIND_MATCH_HIGHLIGHT_BORDER_COLOR, TERMINAL_OVERVIEW_RULER_CURSOR_FOREGROUND_COLOR,
  TERMINAL_OVERVIEW_RULER_FIND_MATCH_FOREGROUND_COLOR,
} from '../../upstream/src/vs/workbench/contrib/terminal/common/terminalColorRegistry.js';
import { translucentPanelContrast } from './colors.js';

/** 与原 XtermTerminal 一样消费当前主题及 ANSI 色，不维护另一份配色。 */
export function getTerminalTheme(theme: IColorTheme): ITheme {
  const color = (id: string) => theme.getColor(id)?.toString();
  const panelBackground = theme.getColor('panel.background');
  const terminalBackground = theme.getColor('terminal.background');
  const contrast = terminalBackground ? undefined : translucentPanelContrast(theme);
  const background = contrast?.background ?? panelBackground;
  const foreground = theme.getColor('terminal.foreground');
  const readableForeground = (foreground && contrast ? contrast.readable(foreground) : foreground)?.toString();
  const result: ITheme = {
    // 默认底色由面板绘制；xterm 用底色的 RGB 计算文字与选区的对比度。
    background: (terminalBackground ?? background?.transparent(0) ?? Color.transparent).toString(),
    foreground: readableForeground,
    cursor: color('terminalCursor.foreground') ?? readableForeground,
    cursorAccent: color('terminalCursor.background') ?? (terminalBackground ?? background)?.toString(),
    selectionBackground: color('terminal.selectionBackground'),
    selectionInactiveBackground: color('terminal.inactiveSelectionBackground'),
    selectionForeground: color('terminal.selectionForeground'),
    scrollbarSliderBackground: color('scrollbarSlider.background'),
    scrollbarSliderHoverBackground: color('scrollbarSlider.hoverBackground'),
    scrollbarSliderActiveBackground: color('scrollbarSlider.activeBackground'),
  };
  const ansi = ['black', 'red', 'green', 'yellow', 'blue', 'magenta', 'cyan', 'white',
    'brightBlack', 'brightRed', 'brightGreen', 'brightYellow', 'brightBlue', 'brightMagenta', 'brightCyan', 'brightWhite'] as const;
  ansi.forEach((key, index) => { result[key] = color(ansiColorIdentifiers[index]); });
  return result;
}

export function getTerminalResourceAppearance(theme: IColorTheme): { terminal: ITheme; terminalSearch: ISearchDecorationOptions } {
  const background = theme.getColor(TERMINAL_BACKGROUND_COLOR) ?? theme.getColor('panel.background');
  const match = theme.getColor(TERMINAL_FIND_MATCH_HIGHLIGHT_BACKGROUND_COLOR);
  // xterm 的普通匹配背景需要不透明色，沿用原生终端与底色混合的规则。
  return {
    terminal: getTerminalTheme(theme),
    terminalSearch: {
      activeMatchBackground: theme.getColor(TERMINAL_FIND_MATCH_BACKGROUND_COLOR)?.toString(),
      activeMatchBorder: theme.getColor(TERMINAL_FIND_MATCH_BORDER_COLOR)?.toString(),
      activeMatchColorOverviewRuler: theme.getColor(TERMINAL_OVERVIEW_RULER_CURSOR_FOREGROUND_COLOR)?.toString() ?? 'transparent',
      matchBackground: background && match?.blend(background).toString(),
      matchBorder: theme.getColor(TERMINAL_FIND_MATCH_HIGHLIGHT_BORDER_COLOR)?.toString(),
      matchOverviewRuler: theme.getColor(TERMINAL_OVERVIEW_RULER_FIND_MATCH_FOREGROUND_COLOR)?.toString() ?? 'transparent',
    },
  };
}
