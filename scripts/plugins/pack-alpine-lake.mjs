import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { parse } from 'jsonc-parser';
import { archivePluginDirectory, pluginDirectoryDigest } from './artifact-directory.mjs';

const valleyBackground = 'snowy-valley.webp';
export const ALPINE_LAKE_FILES = [
  'plugin.jsonc', 'ASSET-NOTICE.md', 'alpine-lake.webp', valleyBackground,
  'foliage-center.png', 'foliage-vine-cap.png', 'foliage-vine-body.png', 'foliage-corner.png', 'foliage-edging.png',
];

/** 纯声明主题不准备依赖，开发与发行共用同一文件清单。 */
export function buildAlpineLakeDirectory({ projectRoot, output, development = false, packageVersion }) {
  if (!path.isAbsolute(output) || existsSync(output)) throw new Error(`主题目录必须是未使用的绝对路径: ${output}`);
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), '.alpine-lake-'));
  try {
    for (const file of ALPINE_LAKE_FILES) cpSync(path.join(projectRoot, 'resources/plugins/alpine-lake', file), path.join(stage, file));
    const manifestPath = path.join(stage, 'plugin.jsonc');
    const manifest = parse(readFileSync(manifestPath, 'utf8'));
    manifest.version = packageVersion ?? manifest.version;
    const themes = manifest.plugins[0].contributes.themes;
    const lake = themes[0];
    themes.push({
      ...lake, id: 'snowy-valley', name: '雪峰溪谷 · Snowy Valley',
      background: { ...lake.background, image: valleyBackground, position: 'center' },
    });
    writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + '\n');
    if (development) {
      manifest.version = `${manifest.version}-dev.${pluginDirectoryDigest(stage)}`;
      writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + '\n');
    }
    renameSync(stage, output);
    return output;
  } finally { rmSync(stage, { recursive: true, force: true }); }
}

export async function packAlpineLake({ projectRoot, output, packageVersion }) {
  if (!path.isAbsolute(output) || !output.endsWith('.zip') || existsSync(output)) throw new Error(`主题包输出必须是未使用的 ZIP 绝对路径: ${output}`);
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), '.alpine-lake-zip-'));
  try {
    const directory = buildAlpineLakeDirectory({ projectRoot, output: path.join(stage, 'package'), packageVersion });
    await archivePluginDirectory(projectRoot, directory, output);
  } finally { rmSync(stage, { recursive: true, force: true }); }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const { values } = parseArgs({ options: { output: { type: 'string' } } });
  await packAlpineLake({ projectRoot: process.cwd(), output: values.output });
  console.log(`主题 ZIP 已生成: ${values.output}`);
}
