import { expect, test } from 'bun:test';
import { parseLock } from './dependencies.mjs';

const data = `---
importers:
  .: {packageManagerDependencies: {pnpm: {specifier: 12.26.0, version: 12.26.0}}}
---
importers:
  .:
    dependencies:
      shared: {specifier: ^1, version: 1.1.0}
  extensions/example/client:
    dependencies:
      shared: {specifier: ^2, version: 2.0.0(peer@3.0.0)}
    devDependencies:
      alias: {specifier: 'npm:@org/pkg@~1.0.0', version: '@org/pkg@1.0.4'}
packages:
  shared@1.1.0: {}
  shared@2.0.0: {}
  '@org/pkg@1.0.4': {}
snapshots:
  shared@1.1.0: {}
  shared@2.0.0(peer@3.0.0): {}
  '@org/pkg@1.0.4': {}
`;
const client = 'extensions/example/client';

test('按唯一业务 importer 与依赖组锁定同名多版本、peer 和别名', () => {
  const lock = parseLock('pnpm-lock.yaml', data);
  expect(lock('.', 'shared', '^1')).toEqual({ name: 'shared', version: '1.1.0' });
  expect(lock(client, 'shared', '^2')).toEqual({ name: 'shared', version: '2.0.0' });
  expect(lock(client, 'alias', 'npm:@org/pkg@~1.0.0', 'devDependencies')).toEqual({ name: '@org/pkg', version: '1.0.4' });
});

test('缺失、歧义、错误 specifier、越界版本与不完整 snapshot 均不能回退', () => {
  for (const source of [data + data, data.replace(client, 'web'), data.replace('shared@2.0.0: {}', ''),
    data.replace('shared@2.0.0(peer@3.0.0): {}', ''), data.replace('specifier: ^2', 'specifier: ^1'),
    data.replace('version: 2.0.0(peer@3.0.0)', 'version: 1.1.0')]) {
    expect(() => parseLock('remote/pnpm-lock.yaml', source)(client, 'shared', '^2'))
      .toThrow('remote/pnpm-lock.yaml [extensions/example/client] dependencies.shared');
  }
});
