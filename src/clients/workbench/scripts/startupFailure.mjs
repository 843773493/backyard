import { build } from 'esbuild';
import { join } from 'node:path';

export function injectReleaseIdentity(html, { version, commit, date }) {
  const marker = '<!-- backyard-release-identity -->';
  if (html.split(marker).length !== 2) throw new Error('Workbench 首页缺少发行身份入口');
  const release = JSON.stringify({ version, commit, date }).replaceAll('<', '\\u003c');
  return html.replace(marker, () => `<script>const __BACKYARD_RELEASE__ = Object.freeze(${release});</script>`);
}

/** 发布与 Vite 共用同一内联入口，不依赖可能下载失败的主程序。 */
export async function injectStartupFailure(root, html) {
  const marker = '<!-- backyard-startup-failure -->';
  if (html.split(marker).length !== 2) throw new Error('启动故障呈现入口与 index.html 不匹配');
  const result = await build({
    stdin: { contents: "import { installStartupFailureListeners } from './src/startupFailure.ts'; installStartupFailureListeners();",
      resolveDir: root, sourcefile: 'startup-failure-prelude.ts', loader: 'ts' },
    bundle: true, format: 'iife', platform: 'browser', target: 'es2024', minify: true, write: false,
    tsconfig: join(root, 'tsconfig.jsonc'), nodePaths: [join(root, 'node_modules')],
  });
  return html.replace(marker, () => `<script>${result.outputFiles[0].text.replace(/<\/script/gi, '<\\/script')}</script>`);
}
