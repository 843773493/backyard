import { expect, test } from 'bun:test';
import { readFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { pinnedUpstreamCommit, sourceTransform } from '../sourceTransform.mjs';
import { harnessWelcomeSourcePaths } from './harnessWelcomeTransform.mjs';

const root = resolve('src/clients/workbench');
const upstream = join(root, 'upstream');
const transform = sourceTransform(root, { commit: pinnedUpstreamCommit }, []);

test('固定上游的欢迎编辑器能挂载产品首页，同时保留指南详情', async () => {
  const path = join(upstream, harnessWelcomeSourcePaths[0]);
  const original = await readFile(path, 'utf8');
  const transformed = await transform(path, original);

  expect(transformed).toContain('mountWelcomePage(');
  expect(transformed).not.toContain('private buildStartList(');
  expect(transformed).toContain('private buildCategorySlide(');
  expect(await readFile(path, 'utf8')).toBe(original);
});
