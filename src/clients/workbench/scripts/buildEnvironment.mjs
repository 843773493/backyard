import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

export { build, stop } from 'esbuild';

// 以进入产物的模块为准。多个分块可引用同一模块，独立安装的同版本副本不能混用。
export function checkProtobufRuntime(outputs) {
  const roots = new Set();
  let bytes = 0;
  for (const output of Object.values(outputs)) {
    for (const [file, { bytesInOutput }] of Object.entries(output.inputs)) {
      const match = file.replaceAll('\\', '/').match(/^(.*\bnode_modules\/@bufbuild\/protobuf\/dist\/[^/]+)\//);
      if (!match || !bytesInOutput) continue;
      roots.add(match[1]);
      bytes += bytesInOutput;
    }
  }
  if (roots.size !== 1) throw new Error(`Workbench 需要唯一的 Protobuf 运行库，实际为 ${JSON.stringify([...roots])}`);
  return bytes;
}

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
