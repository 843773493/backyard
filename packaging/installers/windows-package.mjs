import { spawnSync } from 'node:child_process';
import { existsSync, lstatSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { inspectComponent } from '../../packages/launcher/src/configuration/component-files.mjs';
import { COMPONENT_PROTOCOL, sha256 } from '../../packages/launcher/src/configuration/component-manifest.mjs';
import { componentLayout } from '../runtime/component-release.mjs';
import { productEdition } from '../../packages/launcher/src/configuration/product-edition.mjs';

function windowsPath(relative) {
  return relative.replaceAll('/', '\\').replaceAll('$', () => '$$');
}

async function writePayload(packageRoot, directory, release, componentOutput, edition) {
  const runtimeOnly = !existsSync(path.join(packageRoot, 'runtime', 'desktop', 'backyard.exe'));
  const stage = ['!macro ExtractPayload'];
  const manifest = ['[installation]', 'target=windows-x64',
    `protocol=${COMPONENT_PROTOCOL}`, `version=${release.version}`, `commit=${release.commit ?? ''}`, '[sha256-v1]'];
  const components = release.components ?? await Promise.all(
    [...await componentLayout(packageRoot, 'windows-x64')].map(async ([id, paths]) => {
      const inspected = await inspectComponent(packageRoot, paths, 'windows-x64');
      return { id, paths, content_sha256: inspected.digest, content_bytes: inspected.bytes };
    }),
  );
  // 离线首装先解包随包 Node。升级时沿用同一组件复用判断。
  const order = componentOutput ? [...components.filter(({ id }) => id === 'node'),
    ...components.filter(({ id }) => id !== 'node')] : components;
  for (const { id, paths, content_sha256: digest, archive, content_bytes, archive_bytes } of order) {
    manifest.push(`${id}=${digest}`);
    const packed = componentOutput && id !== 'node';
    paths.forEach((source, index) => {
      const parent = windowsPath(path.posix.dirname(source));
      const entry = windowsPath(source);
      if (packed) return;
      const directory = lstatSync(path.join(packageRoot, source)).isDirectory();
      const destination = directory ? entry : parent;
      stage.push('  ClearErrors', `  SetOutPath "$Incoming\\${destination}"`);
      const input = directory ? `${entry}\\*` : entry;
      stage.push(`  File ${directory ? '/nonfatal /r ' : ''}"\${INPUTDIR}\\${input}"`);
      stage.push('  \${If} \${Errors}', `    !insertmacro Fail "" "无法解包 ${entry}，原程序未修改。"`, '  \${EndIf}');
    });
    if (componentOutput && id === 'node') {
      stage.push('  SetOutPath "$PLUGINSDIR"', '  StrCpy $LifecycleNode "$Incoming\\runtime\\node\\node.exe"',
        '  nsExec::ExecToStack /TIMEOUT=300000 \'"$LifecycleNode" "$PLUGINSDIR\\extract.mjs" "$Incoming" "$PLUGINSDIR" --plan "$INSTDIR" "$InstallHome"\'',
        '  Pop $4', '  Pop $1', '  Push "$1"', '  Call LogMessage', '  ${If} $4 != 0',
        '    !insertmacro Fail "" "无法检查原安装组件（$4），原程序未修改。"', '  ${EndIf}');
    }
    if (packed) {
      const input = path.join(componentOutput, archive).replaceAll('$', () => '$$');
      // NSIS 已计入 File 的归档大小，补足安装目录中展开文件所需的空间。
      const extraKiB = Math.max(0, Math.ceil((content_bytes - archive_bytes) / 1024));
      stage.push('  ${IfNot} ${FileExists} "$PLUGINSDIR\\reuse-' + id + '"',
        '  SetOutPath "$PLUGINSDIR"', '  ClearErrors', '  SetCompress off',
        `  File /oname=${id}.tar.gz "${input}"`, '  SetCompress auto', `  AddSize ${extraKiB}`,
        '  \${If} \${Errors}', `    !insertmacro Fail "" "无法暂存 ${id} 归档，原程序未修改。"`, '  \${EndIf}',
        '  StrCpy $LifecycleNode "$Incoming\\runtime\\node\\node.exe"',
        `  nsExec::ExecToStack /TIMEOUT=$ComponentExtractTimeout '"$LifecycleNode" "$PLUGINSDIR\\extract.mjs" "$Incoming" "$PLUGINSDIR" ${id}'`,
        '  Pop $4', '  Pop $1', '  \${If} $4 != 0',
        '    Push "$1"', '    Call LogMessage',
        `    !insertmacro Fail "" "组件 ${id} 解包失败（$4），原程序未修改。"`,
        '  \${EndIf}', `  Delete "$PLUGINSDIR\\${id}.tar.gz"`, '  ${EndIf}');
    }
  }
  const manifestPath = path.join(directory, 'components.ini');
  writeFileSync(manifestPath, manifest.join('\r\n') + '\r\n');
  stage.push('  ClearErrors', '  SetOutPath "$Incoming\\runtime"',
    '  File /oname=.backyard-components.ini "${COMPONENT_MANIFEST}"',
    '  ${If} ${Errors}', '    !insertmacro Fail "" "无法写入安装组件清单，原程序未修改。"', '  ${EndIf}', '!macroend');
  const payload = path.join(directory, 'payload.nsh');
  writeFileSync(payload, '\uFEFF' + [...stage, ''].join('\n'));
  const { build_inputs: _buildInputs, build_sizes: _buildSizes, ...published } = release;
  const installManifest = { ...published, target: 'windows-x64', ...(runtimeOnly && { runtime_only: true, product: 'runtime' }),
    ...(edition.id !== 'stable' && { edition: edition.id }), components };
  return { payload, manifestPath, installManifest, digest: sha256(JSON.stringify(installManifest)), runtimeOnly };
}

export async function compileWindowsInstaller({ projectRoot, packageRoot, version, output,
  release = { version }, componentOutput, edition = productEdition() }) {
  const stage = mkdtempSync(path.join(path.dirname(packageRoot), 'nsis-'));
  try {
    const { payload, manifestPath, installManifest, digest, runtimeOnly } = await writePayload(packageRoot, stage, release, componentOutput, edition);
    const metadata = path.join(stage, 'payload.json');
    writeFileSync(metadata, JSON.stringify(installManifest));
    const worker = path.join(stage, 'windows-install-worker.mjs');
    await build({ entryPoints: [fileURLToPath(new URL('./windows-install-worker.mjs', import.meta.url))],
      outfile: worker, bundle: true, platform: 'node', format: 'esm', target: 'node22',
      banner: { js: "import { createRequire as __createRequire } from 'node:module'; const require = __createRequire(import.meta.url);" } });
    if (componentOutput) {
      const extractor = path.join(stage, 'extract.mjs');
      await build({ entryPoints: [fileURLToPath(new URL('./windows-extract-payload.mjs', import.meta.url))],
        outfile: extractor, bundle: true, platform: 'node', format: 'esm', target: 'node22',
        banner: { js: "import { createRequire as __createRequire } from 'node:module'; const require = __createRequire(import.meta.url);" } });
    }
    const started = performance.now();
    const result = spawnSync(process.env.BACKYARD_NSIS_BIN ?? 'makensis', [
      `-DVERSION=${version}`, `-DINPUTDIR=${packageRoot}`, `-DOUTPUT=${output}`,
      `-DMANIFEST_DIGEST=${digest}`,
      `-DPRODUCT_NAME=${edition.name}`, `-DPRODUCT_HOME=${edition.homeDirectory}`,
      `-DEDITION=${edition.id}`,
      ...(runtimeOnly ? ['-DRUNTIME_ONLY=1'] : []),
      `-DTOAST_ACTIVATOR=${edition.windowsToastActivator}`,
      ...(componentOutput ? [`-DCOMPONENT_EXTRACT_DIR=${stage}`] : []),
      `-DINSTALL_WORKER=${worker}`, `-DINSTALL_METADATA=${metadata}`,
      `-DCOMPONENT_PAYLOAD=${payload}`, `-DCOMPONENT_MANIFEST=${manifestPath}`,
      path.join(projectRoot, 'packaging/installers/windows.nsi'),
    ], { stdio: 'inherit', windowsHide: true, env: process.env.BACKYARD_NSIS_ROOT
      ? { ...process.env, NSISDIR: process.env.BACKYARD_NSIS_ROOT } : process.env });
    console.log(`[package:nsis] mode=offline ms=${Math.round(performance.now() - started)} exit=${result.status}`);
    if (result.error) throw result.error;
    if (result.status !== 0 || !existsSync(output)) {
      throw new Error(`Windows 安装器构建失败: exit=${result.status}, signal=${result.signal}, output=${output}`);
    }
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
}
