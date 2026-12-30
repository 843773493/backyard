import { isDeepStrictEqual } from 'node:util';
import { execFileSync } from 'node:child_process';
import { readFile, readdir, writeFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { parseAllDocuments } from 'yaml';
import { valid, satisfies } from 'semver';

const json = async path => JSON.parse(await readFile(path, 'utf8'));

export function parseLock(path, contents) {
  const documents = parseAllDocuments(contents).map(document => {
    if (document.errors.length) throw new Error(`${path}: ${document.errors.join('\n')}`);
    return document.toJS();
  });
  return (importer, dependency, specifier, group = 'dependencies') => {
    const where = `${path} [${importer}] ${group}.${dependency}`;
    const matches = documents.filter(({ importers }) => {
      const entry = importers?.[importer];
      return entry && (entry.dependencies || entry.devDependencies || entry.optionalDependencies);
    });
    if (matches.length !== 1) throw new Error(`${where}: 需要唯一业务 importer，实际 ${matches.length}`);
    const { importers, packages, snapshots } = matches[0];
    const record = importers[importer][group]?.[dependency];
    if (!specifier || record?.specifier !== specifier || typeof record.version !== 'string') {
      throw new Error(`${where}: 清单与锁不匹配，要求 ${specifier}，锁定 ${record?.specifier}`);
    }
    const alias = /^npm:((?:@[^/]+\/)?[^@]+)@(.+)$/.exec(specifier);
    const name = alias?.[1] ?? dependency;
    const snapshot = alias ? record.version : `${name}@${record.version}`;
    const version = snapshot.slice(name.length + 1).split('(')[0];
    if (!snapshot.startsWith(name + '@') || !valid(version) || !satisfies(version, alias?.[2] ?? specifier)
        || !packages?.[`${name}@${version}`] || !snapshots?.[snapshot]) {
      throw new Error(`${where}: 非法或未锁定的包 ${snapshot}，要求 ${specifier}`);
    }
    return { name, version };
  };
}

async function readLock(root, directory = '') {
  const path = join(root, 'upstream', directory, 'pnpm-lock.yaml');
  return parseLock(path, await readFile(path, 'utf8'));
}

export function isBuiltinExtensionFolder(name) {
  return name !== 'simple-browser' && name !== 'node_modules' && !name.includes('test');
}

export async function extensionDependencies(root, lock) {
  lock ??= await readLock(root);
  const entries = [];
  for (const name of await readdir(join(root, 'upstream/extensions'))) {
    if (!isBuiltinExtensionFolder(name)) continue;
    for (const scope of ['', 'client', 'server']) {
      const importer = ['extensions', name, scope].filter(Boolean).join('/');
      const pkg = await json(join(root, 'upstream', importer, 'package.json')).catch(error => {
        if (!['ENOENT', 'ENOTDIR'].includes(error.code)) throw error;
      });
      if (!scope && (!pkg || (pkg.main && !pkg.browser))) break;
      if (!pkg) continue;
      for (const group of ['dependencies', 'devDependencies']) {
        for (const [dependency, specifier] of Object.entries(pkg[group] ?? {})) {
          if (group === 'devDependencies' && !['lodash.throttle', '@vscode/hubrpc'].includes(dependency)) continue;
          const { name: packageName, version } = lock(importer, dependency, specifier, group);
          const alias = `oss-${packageName.replaceAll(/[@/]/g, '-')}-${version}`;
          entries.push({ name, scope, dependency, alias, packageName, version });
        }
      }
    }
  }
  return entries;
}

export async function workbenchDependencies(root, pkg) {
  const [lock, remote] = await Promise.all([readLock(root), readLock(root, 'remote')]);
  const dependencies = {};
  const add = (key, value) => {
    if (!value || (dependencies[key] && dependencies[key] !== value)) throw new Error(`Workbench 依赖缺失或冲突：${key}`);
    dependencies[key] = value;
  };
  const web = await json(join(root, 'upstream/remote/web/package.json'));
  for (const [name, range] of Object.entries(web.dependencies)) {
    const resolved = remote('web', name, range);
    add(name, resolved.name === name ? resolved.version : `npm:${resolved.name}@${resolved.version}`);
  }
  for (const [importer, names] of [
    ['.', ['@hpke/core', '@vscode/codicons', '@xterm/headless', 'libsodium-wrappers']],
    ['extensions/git', ['@joaomoreno/unique-names-generator']],
  ]) {
    const manifest = await json(join(root, 'upstream', importer, 'package.json'));
    for (const name of names) add(name, lock(importer, name, manifest.dependencies[name]).version);
  }
  for (const name of ['@microsoft/applicationinsights-common', '@noble/hashes', 'buffer', 'http-proxy-3',
    'path-browserify', 'picomatch', 'react', 'react-dom', 'webwallgl']) add(name, pkg.dependencies[name]);
  const entries = await extensionDependencies(root, lock);
  for (const entry of entries) {
    add(entry.alias, `npm:${entry.packageName}@${entry.version}`);
    if (entry.dependency === '@vscode/hubrpc') add(entry.dependency, entry.version);
  }
  return { dependencies: Object.fromEntries(Object.entries(dependencies).sort(([a], [b]) => a.localeCompare(b, 'en'))), entries };
}

export function verifyCheckout(root, expected) {
  const git = (cwd, args) => execFileSync('git', args, { cwd, encoding: 'utf8', windowsHide: true }).trim();
  const link = git(root, ['ls-files', '--stage', '--', 'upstream']);
  const commit = git(join(root, 'upstream'), ['rev-parse', 'HEAD']);
  if (link !== `160000 ${expected} 0\tupstream` || commit !== expected) {
    throw new Error(`上游版本不匹配：gitlink=${link}，HEAD=${commit}，要求 ${expected}`);
  }
  return commit;
}

export async function verifyDependencies(root) {
  const pkg = await json(join(root, 'package.json'));
  const { dependencies, entries } = await workbenchDependencies(root, pkg);
  const lock = Bun.JSONC.parse(await readFile(join(root, 'bun.lock'), 'utf8'));
  if (!isDeepStrictEqual(dependencies, pkg.dependencies) || !isDeepStrictEqual(dependencies, lock.workspaces[''].dependencies)) {
    throw new Error('Workbench 清单、独立 Bun 锁与上游锁不一致，请重新同步依赖');
  }
  await Promise.all(Object.entries(dependencies).map(async ([name, specifier]) => {
    const installed = await json(join(root, 'node_modules', name, 'package.json'));
    const exact = `${installed.name}@${installed.version}`;
    const alias = specifier.startsWith('npm:');
    if (lock.packages[name]?.[0] !== exact || !(alias ? specifier.slice(4) === exact :
        installed.name === name && satisfies(installed.version, specifier))) {
      throw new Error(`Workbench 依赖 ${name} 安装了 ${exact}，要求 ${specifier} 与独立 Bun 锁一致`);
    }
  }));
  return entries;
}

if (import.meta.main) {
  const root = resolve(import.meta.dirname, '..');
  const pkg = await json(join(root, 'package.json'));
  pkg.dependencies = (await workbenchDependencies(root, pkg)).dependencies;
  await writeFile(join(root, 'package.json'), JSON.stringify(pkg, null, 2) + '\n');
}
