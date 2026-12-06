import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { parseArgs } from 'node:util';

const valleyBackground = 'snowy-valley.webp';
export const ALPINE_LAKE_FILES = [
  'LICENSE', 'plugin.jsonc', 'alpine-lake.webp', valleyBackground, 'clear-base.webp',
  'foliage-center.png', 'foliage-vine-cap.png', 'foliage-vine-body.png', 'foliage-corner.png', 'foliage-edging.png',
];

/** 纯声明主题不准备依赖，开发与发行共用同一文件清单。 */
export function buildAlpineLakeDirectory({ packageRoot = import.meta.dirname, output, packageVersion }) {
  if (!path.isAbsolute(output) || existsSync(output)) throw new Error(`主题目录必须是未使用的绝对路径: ${output}`);
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), '.alpine-lake-'));
  try {
    for (const file of ALPINE_LAKE_FILES) cpSync(path.join(packageRoot, file), path.join(stage, file));
    const manifestPath = path.join(stage, 'plugin.jsonc');
    const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'));
    manifest.version = packageVersion ?? manifest.version;
    const themes = manifest.plugins[0].contributes.themes;
    const lake = themes[0];
    themes.splice(1, 0, {
      ...lake, id: 'snowy-valley', name: '雪峰溪谷 · Snowy Valley',
      background: { ...lake.background, image: valleyBackground, position: 'center' },
    });
    writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + '\n');
    renameSync(stage, output);
    return output;
  } finally { rmSync(stage, { recursive: true, force: true }); }
}

if (import.meta.main) {
  const { values } = parseArgs({ options: { out: { type: 'string' } } });
  buildAlpineLakeDirectory({ output: values.out });
}
