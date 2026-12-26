import { parseArgs } from 'node:util';
import AxeBuilder from '@axe-core/playwright';
import { chromium } from 'playwright';

const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: { 'same-origin': { type: 'boolean' }, selector: { type: 'string' }, cdp: { type: 'string' }, help: { type: 'boolean' } },
});
const usage = '用法: bun run check:theme-contrast -- <页面 URL> [--selector <CSS 或 "宿主 >> Shadow DOM 内 CSS">] [--cdp <Chromium 调试地址>] [--same-origin]';
if (values.help) {
  console.log(usage);
} else {
  if (positionals.length !== 1) throw new Error(usage);
  const url = new URL(positionals[0]);
  if (url.protocol !== 'http:' && url.protocol !== 'https:') throw new Error('仅支持 HTTP(S) 页面。');
  const browser = values.cdp
    ? await chromium.connectOverCDP(values.cdp, { timeout: 10_000 })
    : await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, timeout: 10_000 });
  try {
    const page = values.cdp
      ? browser.contexts().flatMap(context => context.pages()).find(candidate => candidate.url() === url.href)
      : await (await browser.newContext()).newPage();
    if (!page) throw new Error(`调试浏览器中没有打开 ${url.href}。`);
    if (!values.cdp) {
      const response = await page.goto(url.href, { waitUntil: 'domcontentloaded', timeout: 20_000 });
      if (!response?.ok()) throw new Error(`页面打开失败：HTTP ${response?.status() ?? '无响应'}。`);
    }
    await page.locator(values.selector ?? '.monaco-workbench').first().waitFor({ state: 'visible', timeout: 15_000 });
    if (!values.selector) {
      await page.waitForFunction(() => performance.getEntriesByName('code/didRestoreEditors', 'mark').length > 0,
        undefined, { timeout: 20_000 });
    }
    const builder = new AxeBuilder({ page }).withRules(['color-contrast']);
    // Electron 的调试端点不支持 Target.createTarget，显式限定同源后由 axe 在原文档完成分析。
    if (values['same-origin']) {
      builder.setLegacyMode();
      console.log('仅检查当前文档和同源 frame。');
    }
    if (values.selector) {
      const scopes = values.selector.split(/\s+>>\s+/);
      builder.include(scopes.length === 1 ? scopes[0] : { fromShadowDom: scopes });
    }
    const { violations, incomplete, passes } = await builder.analyze();

    const warnings = violations.flatMap(result => result.nodes);
    const manual = incomplete.flatMap(result => result.nodes);
    for (const node of warnings) {
      const { contrastRatio, expectedContrastRatio, fgColor, bgColor } = node.any[0]?.data ?? {};
      console.warn(`[低对比度] ${node.target.join(' → ')}：${contrastRatio}:1，要求 ${expectedContrastRatio}（${fgColor} / ${bgColor}）`);
    }
    for (const node of manual) {
      console.warn(`[需目检] ${node.target.join(' → ')}：无法可靠判断当前渲染对比度`);
    }
    const checked = passes.reduce((count, result) => count + result.nodes.length, 0) + warnings.length;
    if (checked === 0) console.warn('[未覆盖] 没有可自动判断的文字；确认已打开目标界面和状态。');
    console.log(`文字对比度：已判定 ${checked} 项，警告 ${warnings.length} 项，需目检 ${manual.length} 项。`);
  } finally {
    await browser.close();
  }
}
