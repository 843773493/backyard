import { spawnSync } from 'node:child_process';
import { existsSync, lstatSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { inspectComponent } from '../../packages/launcher/src/configuration/component-files.mjs';
import { COMPONENT_PROTOCOL } from '../../packages/launcher/src/configuration/component-manifest.mjs';
import { componentLayout } from '../runtime/component-release.mjs';
import { productEdition } from '../../packages/launcher/src/configuration/product-edition.mjs';

function windowsPath(relative) {
  return relative.replaceAll('/', '\\').replaceAll('$', () => '$$');
}

async function writePayload(packageRoot, directory, release, online) {
  const stage = ['!macro ExtractPayload'];
  const retained = ['!macro RetainedComponents ACTION'];
  const manifest = ['[installation]', 'target=windows-x64',
    `protocol=${COMPONENT_PROTOCOL}`, `version=${release.version}`, `commit=${release.commit ?? ''}`, '[sha256-v1]'];
  const components = release.components ?? await Promise.all(
    [...await componentLayout(packageRoot, 'windows-x64')].map(async ([id, paths]) => ({
      id, paths, content_sha256: (await inspectComponent(packageRoot, paths, 'windows-x64')).digest,
    })),
  );
  for (const { id, paths, content_sha256: digest } of components) {
    manifest.push(`${id}=${digest}`);
    const canRetain = online || id !== 'application';
    if (canRetain) {
      if (online) {
        // 计划要求重新安装的组件应使用已核实的暂存，整组路径在下面校验。
        for (const source of paths) {
          stage.push(`  IfFileExists "$Incoming\\${windowsPath(source)}" extract_${id}`);
        }
      }
      for (const source of paths) {
        stage.push(`  IfFileExists "$INSTDIR\\${windowsPath(source)}" 0 extract_${id}`);
      }
      stage.push(`  !insertmacro SelectComponent "${id}" "${digest}"`, `  extract_${id}:`);
    }
    paths.forEach((source, index) => {
      const absolute = path.join(packageRoot, source);
      const directory = lstatSync(absolute).isDirectory();
      const destination = windowsPath(directory ? source : path.posix.dirname(source));
      const parent = windowsPath(path.posix.dirname(source));
      const entry = windowsPath(source);
      if (canRetain) retained.push(`  !insertmacro \${ACTION} "${id}" "${id}_${index}" "${entry}" "${parent}"`);
      if (online) {
        stage.push(`  IfFileExists "$Incoming\\${entry}" staged_${id}_${index}`,
          `  !insertmacro Fail "" "更新暂存缺少 ${entry}，原程序未修改。"`,
          `  staged_${id}_${index}:`);
        return;
      }
      stage.push('  ClearErrors', `  SetOutPath "$Incoming\\${destination}"`);
      const input = directory ? `${entry}\\*` : entry;
      stage.push(`  File ${directory ? '/nonfatal /r ' : ''}"\${INPUTDIR}\\${input}"`);
      stage.push('  \${If} \${Errors}', `    !insertmacro Fail "" "无法解包 ${entry}，原程序未修改。"`, '  \${EndIf}');
    });
    if (canRetain) stage.push(`  payload_done_${id}:`);
  }
  const manifestPath = path.join(directory, 'components.ini');
  writeFileSync(manifestPath, manifest.join('\r\n') + '\r\n');
  stage.push('  ClearErrors', '  SetOutPath "$Incoming\\runtime"',
    '  File /oname=.boxteam-components.ini "${COMPONENT_MANIFEST}"',
    '  ${If} ${Errors}', '    !insertmacro Fail "" "无法写入安装组件清单，原程序未修改。"', '  ${EndIf}', '!macroend');
  const payload = path.join(directory, 'payload.nsh');
  writeFileSync(payload, '\uFEFF' + [...stage, ...retained, '!macroend', ''].join('\n'));
  return { payload, manifestPath };
}

export async function compileWindowsInstaller({ projectRoot, packageRoot, version, output, release = { version }, online = false, edition = productEdition() }) {
  const stage = mkdtempSync(path.join(path.dirname(packageRoot), 'nsis-'));
  try {
    const { payload, manifestPath } = await writePayload(packageRoot, stage, release, online);
    const result = spawnSync(process.env.BOXTEAM_NSIS_BIN ?? 'makensis', [
      `-DVERSION=${version}`, `-DINPUTDIR=${packageRoot}`, `-DOUTPUT=${output}`,
      `-DPRODUCT_NAME=${edition.name}`, `-DPRODUCT_HOME=${edition.homeDirectory}`,
      ...(online ? ['-DONLINE_UPDATE'] : []),
      `-DCOMPONENT_PAYLOAD=${payload}`, `-DCOMPONENT_MANIFEST=${manifestPath}`,
      path.join(projectRoot, 'packaging/installers/windows.nsi'),
    ], { stdio: 'inherit', windowsHide: true, env: process.env.BOXTEAM_NSIS_ROOT
      ? { ...process.env, NSISDIR: process.env.BOXTEAM_NSIS_ROOT } : process.env });
    if (result.error) throw result.error;
    if (result.status !== 0 || !existsSync(output)) {
      throw new Error(`Windows 安装器构建失败: exit=${result.status}, signal=${result.signal}, output=${output}`);
    }
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
}
