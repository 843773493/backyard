import assert from 'node:assert/strict';
import { copyFile, readFile, readdir } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { downloadArtifact } from '@electron/get';

const [source, destination] = process.argv.slice(2);
assert.ok(source && destination, '必须显式指定官方 ZIP 缓存来源和本次测试缓存目录');
const root = process.cwd();
const host = JSON.parse(await readFile(join(root, 'src/clients/electron/package.json'), 'utf8'));
const version = host.devDependencies.electron;
const checksums = JSON.parse(await readFile(join(root, 'src/clients/electron/node_modules/electron/checksums.json'), 'utf8'));
const filename = `electron-v${version}-${process.platform}-${process.arch}.zip`;
const entries = await readdir(source, { recursive: true, withFileTypes: true });
const [archive] = entries.filter(entry => entry.isFile() && entry.name === filename)
  .map(entry => join(entry.parentPath, filename)).sort();
if (!archive) {
  console.log(JSON.stringify({ seeded: false, filename }));
} else {
  // 同一官方 ZIP 可由不同镜像缓存。固定候选顺序，由当前下载库核验锁定版本的官方摘要。
  const cached = await downloadArtifact({
    version, platform: process.platform, arch: process.arch, artifactName: 'electron',
    checksums, cacheRoot: resolve(destination),
    downloader: { async download(_url, target) { await copyFile(archive, target); } },
  });
  console.log(JSON.stringify({ seeded: true, source: archive, cached, sha256: checksums[filename] }));
}
