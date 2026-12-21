import { constants } from 'node:fs';
import { cp, copyFile, mkdir, readdir, rename, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { Lock, openLock } from '@lickle/lock';

const copyOptions = { recursive: true, verbatimSymlinks: true, mode: constants.COPYFILE_FICLONE };
const copyConcurrency = 16;

export async function copyWorkbenchAssets(source, destination, excluded = []) {
  const files = [];
  async function collect(from, to, exclude) {
    await mkdir(to, { recursive: true });
    for (const entry of await readdir(from, { withFileTypes: true })) {
      if (exclude.includes(entry.name)) continue;
      const input = join(from, entry.name);
      const output = join(to, entry.name);
      if (entry.isDirectory()) await collect(input, output, []);
      else files.push({ input, output, regular: entry.isFile() });
    }
  }

  await collect(source, destination, excluded);
  for (let index = 0; index < files.length; index += copyConcurrency) {
    // 批次内全部结算后才能清理失败的暂存目录。
    const results = await Promise.allSettled(files.slice(index, index + copyConcurrency).map(({ input, output, regular }) =>
      regular ? copyFile(input, output, constants.COPYFILE_FICLONE) : cp(input, output, copyOptions)));
    const failure = results.find(result => result.status === 'rejected');
    if (failure) throw failure.reason;
  }
}

export async function materializeWorkbenchAssets(directory, key, dist, assemble, verify) {
  if (!key) {
    await assemble();
    verify(true);
    return;
  }
  await mkdir(directory, { recursive: true });
  const guard = await openLock(join(directory, '.lock'), Lock.Exclusive, { timeout: 120_000 });
  try {
    const started = performance.now();
    const pending = join(directory, 'pending');
    const cached = join(directory, key);
    await rm(pending, { recursive: true, force: true });
    const entries = await readdir(directory);
    const hit = entries.includes(key);
    if (hit) await copyWorkbenchAssets(cached, dist);
    else await assemble();
    verify(!hit);
    if (!hit) {
      try {
        // 内置扩展及清单由自己的缓存交付，避免再保留一份。
        await copyWorkbenchAssets(dist, pending, ['extensions', 'builtin-extensions.json']);
        await rename(pending, cached);
      } finally {
        await rm(pending, { recursive: true, force: true });
      }
    }
    for (const entry of entries) {
      if (entry !== key && /^[0-9a-f]{64}$/.test(entry)) await rm(join(directory, entry), { recursive: true });
    }
    console.log(`[package:workbench-assets] cache=${hit ? 'hit' : 'build'} ms=${Math.round(performance.now() - started)}`);
  } finally {
    await guard.drop();
  }
}
