import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

export { build } from 'esbuild';

export function readProductIdentity(repository) {
  const softwarePackage = JSON.parse(readFileSync(join(repository, 'package.json'), 'utf8'));
  const [commit, date] = execFileSync('git', ['show', '-s', '--format=%H%n%cI', 'HEAD'], {
    cwd: repository, encoding: 'utf8', timeout: 10_000,
  }).trim().split(/\r?\n/);
  return {
    nameShort: softwarePackage.displayName,
    nameLong: softwarePackage.displayName,
    reportIssueUrl: softwarePackage.bugs.url,
    version: softwarePackage.version,
    commit,
    date,
  };
}
