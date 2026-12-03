import { existsSync, mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { archivePluginDirectory } from './artifact-directory.mjs';

import { buildAlpineLakeDirectory } from '../../plugins/alpine-lake/assemble.mjs';

export async function packAlpineLake({ projectRoot, output, packageVersion }) {
  if (!path.isAbsolute(output) || !output.endsWith('.zip') || existsSync(output)) throw new Error(`主题包输出必须是未使用的 ZIP 绝对路径: ${output}`);
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), '.alpine-lake-zip-'));
  try {
    const directory = buildAlpineLakeDirectory({ packageRoot: path.join(projectRoot, 'plugins/alpine-lake'), output: path.join(stage, 'package'), packageVersion });
    await archivePluginDirectory(directory, output);
  } finally { rmSync(stage, { recursive: true, force: true }); }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const { values } = parseArgs({ options: { output: { type: 'string' } } });
  await packAlpineLake({ projectRoot: process.cwd(), output: values.output });
  console.log(`主题 ZIP 已生成: ${values.output}`);
}
