import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

export { build, stop } from 'esbuild';

export function readProductIdentity(repository) {
  const softwarePackage = JSON.parse(readFileSync(join(repository, 'package.json'), 'utf8'));
  // 打包阶段沿用入口已核验的同一份提交身份，不再让嵌套构建启动 Git。
  let { BACKYARD_RELEASE_COMMIT: commit, BACKYARD_RELEASE_DATE: date } = process.env;
  if (commit === undefined && date === undefined) {
    [commit, date] = execFileSync('git', ['show', '-s', '--format=%H%n%cI', 'HEAD'], {
      cwd: repository, encoding: 'utf8', timeout: 10_000, windowsHide: true,
    }).trim().split(/\r?\n/);
  }
  if (!commit || !date) throw new Error('Workbench 构建缺少完整的 Git 提交身份');
  return {
    nameShort: softwarePackage.displayName,
    nameLong: softwarePackage.displayName,
    reportIssueUrl: softwarePackage.bugs.url,
    version: softwarePackage.version,
    commit,
    date,
  };
}
