import { verifyCheckout, verifyDependencies } from './dependencies.mjs';
import { workbenchAssetsDigest, workbenchSourceDigests } from './build-receipt.mjs';
import { buildSourcePlugin, pinnedUpstreamCommit, sourceTransform, transformedSourcePaths } from './sourceTransform.mjs';
import { actionTitleKeys, parseUniqueJson, writeActionTitleProjection, writeBootstrapMessageProjection } from './actionTitles.mjs';
import { buildExtensions } from './extensions.mjs';
import { injectReleaseIdentity, injectStartupFailure } from './startupFailure.mjs';
import { build, checkProtobufRuntime, readProductIdentity, stop } from './buildEnvironment.mjs';
import { materializeWorkbenchAssets } from './bundleCache.mjs';
import { brandingDirectory, brandingIcons } from '../../../../resources/branding/branding.mjs';
import { productEdition } from '../../../../packages/launcher/src/configuration/product-edition.mjs';
import { createHash } from 'node:crypto';
import { cp, link, mkdir, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { resolve, join, relative, dirname, basename, extname, sep } from 'node:path';
import { execFileSync } from 'node:child_process';
import { parseArgs } from 'node:util';
import { gzipSync } from 'node:zlib';

const root = resolve(import.meta.dirname, '..');
await writeActionTitleProjection(root, actionTitleKeys);
await writeBootstrapMessageProjection(root);
const upstream = join(root, 'upstream');
const { values } = parseArgs({ options: { entry: { type: 'string' }, outdir: { type: 'string' },
  'desktop-renderer': { type: 'string' }, 'extension-cache': { type: 'string' }, 'bundle-cache': { type: 'string' },
  'measure-protocol': { type: 'boolean', default: false },
  'assets-only': { type: 'boolean', default: false } } });
const dist = resolve(values.outdir ?? join(root, 'dist'));
const workbenchEntry = join(root, 'src/bootstrap.ts');
const desktopEntry = resolve(root, '../electron-web/main.ts');
const entry = resolve(values.entry ?? workbenchEntry);
const desktopRenderer = values['desktop-renderer'] && resolve(values['desktop-renderer']);
const rendererPath = output => basename(output) === 'renderer' && basename(dirname(output)) === 'app';
if (dist === root || (basename(dist) !== 'dist' && !(entry === desktopEntry && rendererPath(dist)))) {
  throw new Error('构建输出必须是独立的 dist 或桌面 app/renderer 目录');
}
if (desktopRenderer && (!rendererPath(desktopRenderer) || entry !== workbenchEntry || values['assets-only'] ||
    desktopRenderer.startsWith(dist + sep) || dist.startsWith(desktopRenderer + sep))) {
  throw new Error('共享 Workbench 构建必须使用 Web 入口与独立的桌面 app/renderer');
}
const gitUpstream = args => execFileSync('git', args, { cwd: upstream, encoding: 'utf8', windowsHide: true }).trim();
const commit = verifyCheckout(root, pinnedUpstreamCommit);
const dependencies = await verifyDependencies(root);
// 两份上游锁的 YAML 语法树不参与打包，启动 esbuild 前归还这批临时对象。
Bun.gc(true);
const product = JSON.parse(await readFile(join(upstream, 'product.json'), 'utf8'));
const upstreamPackage = JSON.parse(await readFile(join(upstream, 'package.json'), 'utf8'));
if (upstreamPackage.version !== '1.151.1') throw new Error(`Code OSS 版本不匹配：${upstreamPackage.version}`);
const repository = execFileSync('git', ['rev-parse', '--show-toplevel'], { cwd: root, encoding: 'utf8' }).trim();
const edition = productEdition(process.env.BACKYARD_PACKAGE_EDITION);
const brandingRoot = brandingDirectory(repository, edition);
const mode = desktopRenderer ? 'joint' : entry === workbenchEntry ? 'web' : entry === desktopEntry ? 'desktop' : null;
const withDesktop = mode === 'joint' || mode === 'desktop';
const sourceDigests = mode && !values['assets-only'] ? workbenchSourceDigests(repository, withDesktop) : null;
const upstreamStatusArgs = ['status', '--porcelain=v2', '--branch', '--untracked-files=normal', '--ignored=matching', '--',
  'pnpm-lock.yaml', 'remote/pnpm-lock.yaml', 'src', 'extensions', 'build/lib', 'remote/web', 'package.json', 'product.json', 'LICENSE.txt', 'ThirdPartyNotices.txt'];
function upstreamUnchanged() {
  const lines = gitUpstream(upstreamStatusArgs).split(/\r?\n/);
  return lines.includes(`# branch.oid ${commit}`) && lines.every(line => line.startsWith('# '));
}
const upstreamClean = Boolean(sourceDigests && !process.env.ESBUILD_BINARY_PATH && upstreamUnchanged());
const key = upstreamClean && !values['measure-protocol']
  ? createHash('sha256').update(JSON.stringify([sourceDigests.bundle, commit, edition.id, process.versions.bun])).digest('hex')
  : null;
// 原上游版本继续用于构建核验；嵌入宿主通过原 productConfiguration 提供本产品身份。
const productIdentity = readProductIdentity(repository);
const { version: _version, commit: _commit, date: _date, ...branding } = productIdentity;
const englishPath = join(root, '../shared/core/i18n/messages/en.json');
const chinesePath = join(root, '../shared/core/i18n/messages/zh-cn.json');
await rm(dist, { recursive: true, force: true });
await mkdir(dist, { recursive: true });
await mkdir(join(dist, 'out'), { recursive: true });
const nlsCollector = new Map();
const localizationDirectory = join(root, 'resources/localization/extensions');
const availableLocalizationAssets = {};
const availableExtensionLocalizationHashes = {};
const localizationSources = new Map();
const extensionDigest = createHash('sha256');
const localizationFiles = (await readdir(localizationDirectory)).sort();
for (const name of localizationFiles) {
  if (!name.endsWith('.i18n.json')) continue;
  const id = name.slice(0, -'.i18n.json'.length);
  const source = await readFile(join(localizationDirectory, name));
  parseUniqueJson(join(localizationDirectory, name), source.toString('utf8'));
  const digest = createHash('sha256').update(source).digest('hex');
  const asset = `localization/extensions/${id}-${digest.slice(0, 16)}.i18n.json`;
  extensionDigest.update(name).update('\0').update(digest);
  availableLocalizationAssets[id] = asset;
  availableExtensionLocalizationHashes[id] = digest;
  localizationSources.set(id, source);
}
if (extensionDigest.digest('hex') !== '924d845da08133387cb346ef4479156430bc8a351f1da890aa09ad5055342534') {
  throw new Error('内置扩展翻译与固定输入不一致');
}
const translationPath = join(root, 'resources/localization/zh-cn-upstream-main.json');
const translationSource = await readFile(translationPath);
const mainSha256 = createHash('sha256').update(translationSource).digest('hex');
if (mainSha256 !== 'fcede4d4c33463d231bca71bd2d069dcade71230474f15dcb2162e7f4ebdeaa0') {
  throw new Error(`Workbench 主翻译与固定输入不一致：${mainSha256}`);
}
const discoverSource = sourceTransform(root, { ...product, version: upstreamPackage.version, commit, quality: 'stable' }, [], nlsCollector, availableLocalizationAssets);
const extensions = await buildExtensions(root, dist, discoverSource, {
  directory: resolve(values['extension-cache'] ?? join(repository, 'out/packaging/.workbench-extensions')),
  repository, commit, upstreamClean, dependencies,
});
async function buildAssets() {
  const assetsStarted = performance.now();
  const immutableAssets = new Set();
  const projectTranslationPath = join(root, 'resources/localization/zh-cn-project.json');
  const [englishCatalog, chineseCatalog, projectTranslationSource] =
    await Promise.all([englishPath, chinesePath, projectTranslationPath].map(path => readFile(path)));
  const projectTranslations = parseUniqueJson(projectTranslationPath, projectTranslationSource.toString('utf8')).contents;
  const englishMessages = parseUniqueJson(englishPath, englishCatalog.toString('utf8'));
  const chineseMessages = parseUniqueJson(chinesePath, chineseCatalog.toString('utf8'));
  const productCatalogSha256 = createHash('sha256').update(englishCatalog).update('\0').update(chineseCatalog).digest('hex');
  const englishKeys = Object.keys(englishMessages).sort();
  if (JSON.stringify(englishKeys) !== JSON.stringify(Object.keys(chineseMessages).sort())) throw new Error('产品中英文 catalog 的 key 不一致');
  const placeholders = message => [...message.matchAll(/\{(\d+)\}/g)].map(match => match[1]).sort().join(',');
  for (const key of englishKeys) {
    if (placeholders(englishMessages[key]) !== placeholders(chineseMessages[key])) throw new Error(`产品翻译占位符不匹配：${key}`);
  }
  const webSources = [];
  async function collectWebSources(folder) {
    for (const item of await readdir(folder, { withFileTypes: true })) {
      const path = join(folder, item.name);
      if (item.isDirectory()) await collectWebSources(path);
      else if (/\.tsx?$/.test(item.name)) webSources.push(path);
    }
  }
  await collectWebSources(join(root, '../web/src'));
  await collectWebSources(join(root, 'src'));
  for (const path of webSources) {
    const source = await readFile(path, 'utf8');
    for (const match of source.matchAll(/\bt\(\s*(['"])([^'"]+)\1/g)) {
      if (!(match[2] in englishMessages)) throw new Error(`缺少产品翻译 key ${match[2]}：${path}`);
    }
  }
  const nlsBuildHash = createHash('sha256').update(commit).update(englishCatalog).update(chineseCatalog).update(translationSource).update(projectTranslationSource);
  for (const [id, source] of [...localizationSources].sort(([left], [right]) => left.localeCompare(right))) nlsBuildHash.update(id).update(source);
  async function hashScripts(directory = join(root, 'scripts')) {
    for (const entry of (await readdir(directory, { withFileTypes: true })).sort((left, right) => left.name.localeCompare(right.name))) {
      const path = join(directory, entry.name);
      if (entry.isDirectory()) await hashScripts(path);
      else if (entry.isFile() && entry.name.endsWith('.mjs') && !entry.name.includes('.test.')) {
        nlsBuildHash.update(relative(root, path)).update(await readFile(path));
      }
    }
  }
  await hashScripts();
  for (const path of [...transformedSourcePaths].sort()) nlsBuildHash.update(path).update(await readFile(join(upstream, path)));
  const nlsBuildId = nlsBuildHash.digest('hex');
  const nlsManifestPath = `/out/nls-assets-${nlsBuildId}.json`;
  const extensionIds = extensions.map(extension => `vscode.${extension.packageJSON.name}`);
  const localizationAssets = {};
  const extensionLocalizationHashes = {};
  for (const id of extensionIds) {
    const asset = availableLocalizationAssets[id];
    const source = localizationSources.get(id);
    if (!asset || !source) throw new Error(`缺少内置扩展本地化资源：${id}`);
    localizationAssets[id] = asset;
    extensionLocalizationHashes[id] = availableExtensionLocalizationHashes[id];
    const target = join(dist, 'out', asset);
    await mkdir(dirname(target), { recursive: true });
    await writeFile(target, source);
    immutableAssets.add(`out/${asset}`);
  }
  await writeFile(join(dist, 'localization-assets.json'), JSON.stringify(localizationAssets));
  const transform = sourceTransform(root, { ...product, version: upstreamPackage.version, commit, quality: 'stable' }, extensions, nlsCollector, localizationAssets);
  const inject = buildSourcePlugin(root, transform, brandingRoot);
  if (values['assets-only']) {
    // Vite 按需转换主程序；先沿同一转换器提取注入文案，才能在启动前供应完整资源。
    for (const path of transformedSourcePaths.filter(path => path.startsWith('src/'))) {
      const source = join(upstream, path);
      await transform(source, await readFile(source, 'utf8'));
    }
  }
  const workers = [
    'vs/editor/common/services/editorWebWorkerMain',
    'vs/workbench/api/worker/extensionHostWorkerMain',
    'vs/workbench/contrib/notebook/common/services/notebookWebWorkerMain',
    'vs/workbench/services/languageDetection/browser/languageDetectionWebWorkerMain',
    'vs/workbench/services/search/worker/localFileSearchMain',
    'vs/workbench/contrib/output/common/outputLinkComputerMain',
    'vs/workbench/contrib/mediaPreview/browser/imageEncoderWorkerMain',
    'vs/workbench/services/textMate/browser/backgroundTokenization/worker/textMateTokenizationWorker.workerMain',
    ...['linux', 'darwin', 'win'].map(os => `vs/workbench/services/keybinding/browser/keyboardLayouts/layout.contribution.${os}`),
  ];
  const options = {
    bundle: true, format: 'esm', platform: 'browser', target: 'es2024', minify: true,
    nodePaths: [join(root, 'node_modules')],
    tsconfig: join(root, 'tsconfig.jsonc'),
    // 同名包别名让 esbuild 从统一工作目录按 exports 解析根和各子路径。
    absWorkingDir: root,
    alias: { react: join(root, 'node_modules/react'), 'react-dom': join(root, 'node_modules/react-dom'),
      '@bufbuild/protobuf': '@bufbuild/protobuf' },
    loader: { '.ttf': 'file', '.svg': 'file', '.png': 'file', '.sh': 'file', '.wasm': 'file' },
    assetNames: 'media/[name]-[hash]', plugins: [inject], logLevel: 'info',
    define: { __BACKYARD_NLS_MANIFEST__: JSON.stringify(nlsManifestPath), __BACKYARD_PRODUCT__: JSON.stringify(branding) },
  };
  async function recordAssets() {
    // esbuild 生成的内容地址资源仅落在这两个目录；NLS manifest 等固定名字资源不缓存为 immutable。
    for (const folder of ['chunks', 'media']) {
      async function collect(path) {
        for (const item of await readdir(path, { withFileTypes: true })) {
          const target = join(path, item.name);
          if (item.isDirectory()) await collect(target);
          else immutableAssets.add(relative(dist, target).split(sep).join('/'));
        }
      }
      const path = join(dist, 'out', folder);
      if (await readdir(path).then(() => true, error => error.code === 'ENOENT' ? false : Promise.reject(error))) await collect(path);
    }
  }
  // Vite 直接转换业务入口；开发资源准备不再额外编译无人使用的发布版主包。
  if (!values['assets-only']) {
    const entryPoints = desktopRenderer ? { main: entry, 'desktop-main': desktopEntry } : { main: entry };
    const { metafile } = await build({ ...options, entryPoints, splitting: true, metafile: values['measure-protocol'], chunkNames: 'chunks/[name]-[hash]',
      outdir: join(dist, 'out') });
    if (metafile) console.log(`[package:protobuf] bytes=${checkProtobufRuntime(metafile.outputs)}`);
  }
  for (const entry of workers) {
    await build({ ...options, entryPoints: [join(upstream, 'src', `${entry}.ts`)], outfile: join(dist, 'out', `${entry}.js`) });
  }
  await build({ ...options, entryPoints: [join(root, 'src/search/openModelSearchWorker.ts')],
    outfile: join(dist, 'out/backyard/openModelSearchWorker.js') });
  await build({ ...options, entryPoints: [join(root, 'src/theme/sceneRenderer.ts')],
    outfile: join(dist, 'out/backyard/sceneRenderer.js') });
  await writeFile(join(dist, 'index.html'), await injectStartupFailure(root, await readFile(join(root, 'index.html'), 'utf8')));
  await build({ entryPoints: [join(root, 'src/maintenance.ts')], outfile: join(dist, 'out/backyard/maintenance.js'),
    bundle: true, format: 'iife', platform: 'browser', minify: true, logLevel: 'info' });
  await cp(join(root, 'maintenance.html'), join(dist, 'maintenance.html'));
  await stop();
  await recordAssets();
  console.log(`[package:workbench-bundles] ms=${Math.round(performance.now() - assetsStarted)}`);
  // 源码转换结束后先回收打包缓冲，再解析整份翻译表。
  Bun.gc(true);
  const staticStarted = performance.now();
  await cp(join(root, 'src/theme/sceneRenderer.html'), join(dist, 'out/backyard/sceneRenderer.html'));
  const translationFile = parseUniqueJson(translationPath, translationSource.toString('utf8'));
  const extensionTranslations = {};
  for (const id of extensionIds) {
    const path = join(localizationDirectory, `${id}.i18n.json`);
    const resource = parseUniqueJson(path, localizationSources.get(id).toString('utf8'));
    extensionTranslations[id] = resource.contents?.bundle ?? {};
  }
  const missing = [];
  const localizedWorkbenchMessages = { ...translationFile.contents };
  for (const [moduleId, translations] of Object.entries(projectTranslations)) {
    for (const [key, translated] of Object.entries(translations)) {
      const identity = `${moduleId}#${key}`;
      const original = nlsCollector.get(identity);
      if (original === undefined) {
        if (!values['assets-only']) throw new Error(`项目补译没有有效 NLS 调用：${identity}`);
      } else if (typeof translated !== 'string' || placeholders(translated) !== placeholders(original)) {
        throw new Error(`项目补译占位符不匹配：${identity}`);
      }
    }
    localizedWorkbenchMessages[moduleId] = { ...localizedWorkbenchMessages[moduleId], ...translations };
  }
  for (const [identity, original] of nlsCollector) {
    const separator = identity.indexOf('#');
    const key = identity.slice(separator + 1);
    if (!key.startsWith('workbench.') || !Object.hasOwn(englishMessages, key)) continue;
    if (englishMessages[key] !== original) throw new Error(`Workbench NLS original 与产品 catalog 不匹配：${identity}`);
    const translated = chineseMessages[key];
    const moduleId = identity.slice(0, separator);
    localizedWorkbenchMessages[moduleId] = { ...localizedWorkbenchMessages[moduleId], [key]: translated };
  }
  for (const [identity, original] of nlsCollector) {
    const separator = identity.indexOf('#');
    const moduleId = identity.slice(0, separator);
    const extension = /^extensions\/([^/]+)/.exec(moduleId)?.[1];
    const translated = extension
      ? extensionTranslations[`vscode.${extension}`]?.[original]
      : localizedWorkbenchMessages[moduleId]?.[identity.slice(separator + 1)];
    if (typeof translated !== 'string') missing.push({ identity, reason: 'missing-translation' });
    else if (placeholders(translated) !== placeholders(original)) missing.push({ identity, reason: 'placeholder-mismatch' });
  }
  // 并行收集翻译时到达顺序不固定，诊断文件按原始标识排序后随 Workbench 发行。
  missing.sort((left, right) => left.identity < right.identity ? -1 : left.identity > right.identity ? 1 : 0);
  await writeFile(join(dist, 'out/nls.zh-cn.missing.json'), JSON.stringify(missing, null, 2));
  const languageResources = {
    en: Buffer.from(JSON.stringify({ buildId: nlsBuildId, contents: {}, extensions: {} })),
    'zh-cn': Buffer.from(JSON.stringify({ buildId: nlsBuildId, contents: localizedWorkbenchMessages, extensions: extensionTranslations })),
  };
  const languageAssets = {};
  for (const [locale, contents] of Object.entries(languageResources)) {
    const filename = `nls-${locale}-${createHash('sha256').update(contents).digest('hex').slice(0, 16)}.json`;
    await writeFile(join(dist, 'out', filename), contents);
    languageAssets[locale] = `/out/${filename}`;
    immutableAssets.add(`out/${filename}`);
  }
  const nlsManifest = { buildId: nlsBuildId, assets: languageAssets };
  await writeFile(join(dist, 'out', nlsManifestPath.slice('/out/'.length)), JSON.stringify(nlsManifest));
  immutableAssets.add(nlsManifestPath.slice(1));
  console.log(`[nls] ${nlsCollector.size} source messages, ${missing.length} upstream translation gaps; see out/nls.zh-cn.missing.json`);
  // 上游通过 FileAccess 按原路径加载的静态资源，保留相同目录结构。
  async function copyResources(folder) {
    for (const item of await readdir(folder, { withFileTypes: true })) {
      const path = join(folder, item.name);
      if (item.isDirectory()) {
        if (!['test', 'node', 'electron-main', 'electron-browser', 'electron-utility'].includes(item.name)) await copyResources(path);
      } else if (!['.ts', '.css', '.map'].includes(extname(path))) {
        const target = join(dist, 'out', relative(join(upstream, 'src'), path));
        await mkdir(dirname(target), { recursive: true });
        await cp(path, target);
      }
    }
  }
  await copyResources(join(upstream, 'src/vs'));
  await mkdir(join(dist, 'out/branding'), { recursive: true });
  for (const name of brandingIcons) {
    await cp(join(brandingRoot, name), join(dist, 'out/branding', name));
  }
  // AMD 和 WASM 加载器使用独立 Web 依赖的原始发行文件。
  for (const name of Object.keys(JSON.parse(await readFile(join(upstream, 'remote/web/package.json'), 'utf8')).dependencies)) {
    await cp(join(root, 'node_modules', name), join(dist, 'node_modules', name), { recursive: true, dereference: true });
  }
  // 此发行版将 CPU 后端拆成 Node require chunk；静态合并唯一分块，保留原 AMD 与模型加载合同。
  const detectionLibrary = join(dist, 'node_modules/@vscode/vscode-languagedetection/dist/lib');
  const detectionIndex = await readFile(join(detectionLibrary, 'index.js'), 'utf8');
  const cpuBackend = await readFile(join(detectionLibrary, '979.js'), 'utf8');
  const cpuChunkImport = 'require("./"+r.u(e))';
  if (detectionIndex.split(cpuChunkImport).length !== 2) throw new Error('语言检测 CPU 分块与固定依赖不匹配');
  await writeFile(join(detectionLibrary, 'index.js'), detectionIndex.replace(cpuChunkImport,
    () => `(()=>{const exports={};${cpuBackend}\nreturn exports;})()`));
  await rm(join(detectionLibrary, '979.js'));
  // 私有回调与 Web 共用唯一源文件，不加载 Workbench 或第三方资源。
  await cp(join(root, '../web/mcp-oauth-callback.html'), join(dist, 'mcp-oauth-callback.html'));
  await cp(join(repository, 'LICENSE'), join(dist, 'LICENSE'));
  await cp(join(upstream, 'LICENSE.txt'), join(dist, 'LICENSE.txt'));
  const notices = await Promise.all([
    readFile(join(upstream, 'ThirdPartyNotices.txt'), 'utf8'),
    ...['webwallgl', 'mediabunny', '@joaomoreno/unique-names-generator'].map(async packageName => {
      const licenseRoot = join(root, 'node_modules', packageName);
      const { version } = JSON.parse(await readFile(join(licenseRoot, 'package.json'), 'utf8'));
      return `${packageName}@${version}\n${await readFile(join(licenseRoot, 'LICENSE'), 'utf8')}`;
    }),
  ]);
  await writeFile(join(dist, 'ThirdPartyNotices.txt'), notices.join('\n\n'));
  for (const name of ['LICENSE', 'LICENSE-CODE']) {
    await cp(join(root, 'node_modules/@vscode/codicons', name), join(dist, `CODICONS-${name}.txt`));
  }
  await cp(join(root, 'resources/localization/LICENSE.txt'), join(dist, 'LOCALIZATION-LICENSE.txt'));
  await cp(join(root, 'resources/localization/README.md'), join(dist, 'LOCALIZATION-SOURCE.md'));
  await writeFile(join(dist, 'version.json'), JSON.stringify({
    commit,
    version: upstreamPackage.version,
    extensions: extensions.length,
    localization: {
      source: 'microsoft/vscode-loc',
      sourceCommit: 'f2ec9f33e8558c4d98766c64f312382fc985d9e2',
      projectExtensions: ['vscode.pdf-preview'],
      mainSha256,
      productCatalogSha256,
      nlsManifest: nlsManifestPath,
      extensions: extensionLocalizationHashes,
      nlsAssets: languageAssets,
    },
  }));
  console.log(`[package:workbench-static] ms=${Math.round(performance.now() - staticStarted)}`);
  // 内容地址资源在构建时压缩；请求只选择已有表示，不重复压缩大型模块。
  // 释放打包与本地化阶段的临时对象，避免与大块压缩缓冲同时占用内存。
  Bun.gc(true);
  const gzipStarted = performance.now();
  for (const asset of [...immutableAssets]) {
    if (!/\.(js|css|json|svg)$/.test(asset)) continue;
    const source = await readFile(join(dist, asset));
    if (source.length < 1024) continue;
    const compressed = gzipSync(source);
    if (compressed.length >= source.length) continue;
    await writeFile(join(dist, `${asset}.gz`), compressed);
    immutableAssets.add(`${asset}.gz`);
  }
  await writeFile(join(dist, 'immutable-assets.json'), JSON.stringify([...immutableAssets].sort()));
  console.log(`[package:workbench-gzip] ms=${Math.round(performance.now() - gzipStarted)}`);
}

const bundleCache = join(resolve(values['bundle-cache'] ?? join(repository, 'out/packaging/.workbench-bundles')),
  `${process.platform}-${process.arch}-${mode}`);
await materializeWorkbenchAssets(bundleCache, key, dist, buildAssets, built => {
  if ((sourceDigests && workbenchSourceDigests(repository, withDesktop).source !== sourceDigests.source)
      || (built && key && !upstreamUnchanged())) {
    throw new Error('Workbench 源码在构建期间发生变化');
  }
});
const versionPath = join(dist, 'version.json');
const indexPath = join(dist, 'index.html');
const version = JSON.parse(await readFile(versionPath, 'utf8'));
await writeFile(versionPath, JSON.stringify({ ...version, product: productIdentity }));
await writeFile(indexPath, injectReleaseIdentity(await readFile(indexPath, 'utf8'), productIdentity));
if (desktopRenderer) {
  await rm(desktopRenderer, { recursive: true, force: true });
  async function placeDesktopAssets(from, destination) {
    await mkdir(destination, { recursive: true });
    const entryDirectory = from === join(dist, 'out');
    const items = await readdir(from, { withFileTypes: true });
    await Promise.all(items.map(async item => {
      if (entryDirectory && /^main\.(css|js)$/.test(item.name)) return;
      const source = join(from, item.name);
      const target = join(destination, entryDirectory ? item.name.replace(/^desktop-main\./, 'main.') : item.name);
      if (item.isDirectory()) {
        await placeDesktopAssets(source, target);
      } else {
        try {
          await link(source, target);
        } catch (error) {
          if (error.code !== 'EXDEV') throw error;
          await cp(source, target);
        }
      }
    }));
  }
  await placeDesktopAssets(dist, desktopRenderer);
  await rm(join(dist, 'out', 'desktop-main.js'));
  await rm(join(dist, 'out', 'desktop-main.css'), { force: true });
}
if (sourceDigests && entry === workbenchEntry) {
  await writeFile(join(dist, "build-receipt.json"), JSON.stringify({
    source_sha256: sourceDigests.source, assets_sha256: workbenchAssetsDigest(dist),
    ...(desktopRenderer && { with_desktop: true }),
    upstream: commit, product: productIdentity.commit, bun: process.versions.bun,
  }) + "\n");
}
console.log(`${values['assets-only'] ? 'Workbench 开发资源' : '完整 Workbench'}构建完成：${commit}，${extensions.length} 个内置 Web 扩展`);
