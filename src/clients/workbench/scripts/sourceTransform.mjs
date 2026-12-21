import { readFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { transformNlsCalls } from './shell/nlsTransform.mjs';
import { searchEditorSourcePaths, transformSearchEditor } from './search/searchEditorTransform.mjs';
import { searchModelSourcePaths, transformSearchModel } from './search/searchModelTransform.mjs';
import { findSourcePaths, transformFind } from './search/findTransform.mjs';
import { outlineSourcePaths, transformOutline } from './search/outlineTransform.mjs';
import { fileDialogSourcePaths, transformFileDialog } from './workspace/fileDialogTransform.mjs';
import { nativeWorkspaceSourcePaths, transformNativeWorkspace } from './workspace/nativeWorkspaceTransform.mjs';
import { mcpSourcePaths, transformMcp } from './mcp/mcpTransform.mjs';
import { extensionBrowserSourcePaths, transformExtensionBrowser } from './extensions/extensionBrowserTransform.mjs';
import { extensionManagementSourcePaths, transformExtensionManagement, pruneUnusedImportsAndConstants } from './extensions/extensionManagementTransform.mjs';
import { extensionDocumentSourcePaths, transformExtensionDocuments } from './extensions/extensionDocumentTransform.mjs';
import { extensionTabsSourcePaths, transformExtensionTabs } from './extensions/extensionTabsTransform.mjs';
import { extensionLanguageFeaturesSourcePaths, transformExtensionLanguageFeatures } from './extensions/extensionLanguageFeaturesTransform.mjs';
import { extensionFileEventsSourcePaths, transformExtensionFileEvents } from './extensions/extensionFileEventsTransform.mjs';
import { testingExtensionSourcePaths, transformTestingExtensions } from './extensions/testingExtensionTransform.mjs';
import { chatExtensionCompletionSourcePaths, transformChatExtensionCompletion } from './extensions/chatExtensionCompletionTransform.mjs';
import { settingsEditorScopeSourcePaths, transformSettingsEditorScope } from './settings/settingsEditorScopeTransform.mjs';
import { settingsEditorSourcePaths, transformSettingsEditor } from './settings/settingsEditorTransform.mjs';
import { settingsTreeScopeSourcePaths, transformSettingsTreeScope } from './settings/settingsTreeScopeTransform.mjs';
import { pluginDebugSourcePaths, transformPluginDebug } from './plugins/pluginDebugTransform.mjs';
import { pluginCommandSourcePaths, transformPluginCommands } from './plugins/pluginCommandTransform.mjs';
import { legacyCustomizationPluginSourcePaths, transformLegacyCustomizationPlugins } from './plugins/legacyCustomizationPluginTransform.mjs';
import { harnessWelcomeSourcePaths, transformHarnessWelcome } from './shell/harnessWelcomeTransform.mjs';
import { editorGroupSourcePaths, transformEditorGroups } from './workspace/editorGroupTransform.mjs';
import { outputSourcePaths, transformOutput } from './panels/outputTransform.mjs';
import { localHistorySourcePaths, transformLocalHistory } from './workspace/localHistoryTransform.mjs';
import { fileEditorsSourcePaths, transformFileEditors } from './workspace/fileEditorsTransform.mjs';
import { builtinScannerPath, gitActionButtonPath, gitArtifactProviderPath, gitBlamePath, gitCloneManagerPath, gitCommandsPath, gitDiagnosticsPath, gitImplementationPath, gitModelPath, gitMultiDiffSourcePath, gitMultiDiffTemplatePath, gitPostCommitPath, gitRepositoryPath, gitStatusbarPath, gitTimelineProviderPath, localizeBuiltinGit, transformGitActionButton, transformGitArtifacts, transformGitBlame, transformGitClone, transformGitCloneManager, transformGitCommands, transformGitDiagnostics, transformGitModel, transformGitMultiDiffSource, transformGitMultiDiffTemplate, transformGitPostCommit, transformGitRepository, transformGitStatusbar, transformGitTimeline } from './workspace/gitTransform.mjs';
import { quickAccessSourcePaths, transformQuickAccess } from './search/quickAccessTransform.mjs';
import { auxiliaryWindowSourcePaths, transformAuxiliaryWindows } from './shell/auxiliaryWindowTransform.mjs';
import { productSurfaceSourcePaths, transformProductSurfaces } from './shell/productSurfaceTransform.mjs';

export const pinnedUpstreamCommit = 'fc8954c90fe6dea1f4c411dd73fdfe5f1913b5ca';
const terminalMenusPath = 'src/vs/workbench/contrib/terminal/browser/terminalMenus.ts';
export const transformedSourcePaths = [...new Set([
  'src/vs/platform/actionWidget/browser/actionList.ts',
  'src/vs/workbench/services/notification/common/notificationService.ts',
  'src/vs/platform/files/common/files.ts',
  'src/vs/platform/files/common/fileService.ts',
  'src/vs/workbench/contrib/files/browser/editors/textFileSaveErrorHandler.ts',
  'src/vs/workbench/services/themes/browser/workbenchThemeService.ts',
  'src/vs/workbench/services/auxiliaryWindow/browser/auxiliaryWindowService.ts',
  ...auxiliaryWindowSourcePaths,
  'src/vs/workbench/services/themes/common/colorThemeData.ts',
  'src/vs/workbench/contrib/themes/browser/themes.contribution.ts',
  'src/vs/workbench/browser/web.main.ts',
  'src/vs/workbench/browser/layout.ts',
  terminalMenusPath,
  ...quickAccessSourcePaths,
  ...productSurfaceSourcePaths,
  ...localHistorySourcePaths,
  'src/vs/workbench/contrib/chat/browser/chat.shared.contribution.ts',
  'src/vs/workbench/contrib/chat/common/promptSyntax/utils/promptFilesLocator.ts',
  'src/vs/workbench/contrib/preferences/browser/keyboardLayoutPicker.ts',
  'src/vs/workbench/contrib/chat/common/plugins/agentPluginServiceImpl.ts',
  'src/vs/workbench/contrib/chat/browser/chat.view.contribution.ts',
  'src/vs/workbench/contrib/chat/browser/chatSlashCommands.ts',
  'src/vs/workbench/contrib/chat/browser/actions/chatPluginActions.ts',
  'src/vs/workbench/browser/parts/views/viewPaneContainer.ts',
  'src/vs/workbench/browser/parts/views/viewPane.ts',
  'src/vs/workbench/browser/parts/compositePart.ts',
  ...outputSourcePaths,
  ...fileEditorsSourcePaths,
  'src/vs/workbench/contrib/scm/browser/scmInput.ts',
  gitCommandsPath,
  gitArtifactProviderPath,
  gitTimelineProviderPath,
  gitBlamePath,
  gitDiagnosticsPath,
  gitImplementationPath,
  gitCloneManagerPath,
  gitModelPath,
  gitMultiDiffSourcePath,
  gitMultiDiffTemplatePath,
  gitPostCommitPath,
  gitRepositoryPath,
  gitActionButtonPath,
  gitStatusbarPath,
  builtinScannerPath,
  'src/vs/editor/contrib/documentSymbols/browser/outlineModel.ts',
  'src/vs/workbench/services/extensionManagement/browser/webExtensionsScannerService.ts',
  'src/vs/workbench/services/configuration/common/configurationCache.ts',
  'src/vs/workbench/services/configuration/browser/configuration.ts',
  'src/vs/platform/workspaces/common/workspaces.ts',
  'src/vs/platform/languagePacks/browser/languagePacks.ts',
  'src/vs/nls.ts',
  'src/vs/workbench/contrib/localization/common/localizationsActions.ts',
  'src/vs/workbench/contrib/localization/browser/localization.contribution.ts',
  'src/vs/workbench/services/localization/browser/localeService.ts',
  'src/vs/workbench/services/host/browser/browserHostService.ts',
  'src/vs/workbench/services/lifecycle/browser/lifecycleService.ts',
  'src/vs/platform/product/common/product.ts',
  'src/vs/workbench/contrib/webview/common/webview.ts',
  'src/vs/workbench/api/common/extHostWebview.ts',
  'src/vs/workbench/contrib/webview/browser/resourceLoading.ts',
  'src/vs/workbench/contrib/webview/browser/webviewService.ts',
  'src/vs/platform/webview/common/mimeTypes.ts',
  'extensions/markdown-language-features/src/preview/preview.ts',
  ...searchEditorSourcePaths,
  ...editorGroupSourcePaths,
  ...searchModelSourcePaths,
  ...findSourcePaths,
  ...outlineSourcePaths,
  ...fileDialogSourcePaths,
  ...nativeWorkspaceSourcePaths,
  ...mcpSourcePaths,
  ...extensionBrowserSourcePaths,
  ...extensionManagementSourcePaths,
  ...extensionDocumentSourcePaths,
  ...extensionTabsSourcePaths,
  ...extensionLanguageFeaturesSourcePaths,
  ...pluginDebugSourcePaths,
  ...pluginCommandSourcePaths,
  ...extensionFileEventsSourcePaths,
  ...testingExtensionSourcePaths,
  ...chatExtensionCompletionSourcePaths,
  ...legacyCustomizationPluginSourcePaths,
  ...harnessWelcomeSourcePaths,
  ...settingsEditorScopeSourcePaths,
  ...settingsEditorSourcePaths,
  ...settingsTreeScopeSourcePaths,
])];

function replaceOnce(source, marker, replacement) {
  if (source.split(marker).length !== 2) throw new Error(`上游转换锚点必须恰好一次：${marker}`);
  return source.replace(marker, () => replacement);
}

/** 构建与 Vite 共用上游源码定制，不改写固定子模块。 */
export function sourceTransform(root, productConfiguration, extensions, nlsMessages = new Map(), localizationAssets = {}) {
  if (productConfiguration.commit !== pinnedUpstreamCommit) throw new Error(`上游版本不匹配：要求 ${pinnedUpstreamCommit}`);
  const upstream = join(root, 'upstream');
  const product = {
    ...productConfiguration,
    // 官方 1.145.0 资源匹配当前 Webview v6 协议；保留原 UUID 子域隔离，替换上游陈旧的 v4 地址。
    webviewContentExternalBaseUrlTemplate: 'https://{{uuid}}.vscode-cdn.net/stable/a717861c07586a53d83b80d742cd3f59b20a6273/out/vs/workbench/contrib/webview/browser/pre/',
  };
  delete product.onboardingKeymaps;
  delete product.onboardingThemes;
  delete product.reportIssueUrl;
  delete product.nameShort;
  delete product.nameLong;
  const replacements = {
    '/*BUILD->INSERT_BUILTIN_EXTENSIONS*/': JSON.stringify(extensions).slice(1, -1),
  };
  const productFields = JSON.stringify(product).slice(1, -1);
  return async function transformSource(path, source) {
    // 严格文本锚点使用统一行尾，不改写固定上游的检出原件。
    let contents = source.replace(/\r\n/g, '\n');
    for (const [marker, value] of Object.entries(replacements)) contents = contents.replace(marker, () => value);
    if (path === join(upstream, 'src/vs/platform/product/common/product.ts')) {
      // 产品身份供原生服务与直接读取 product 的编辑器共用，构建仍沿用上游版本及提交号。
      const fallback = contents.indexOf('\n\t// Running out of sources\n\tif (Object.keys(product).length === 0)');
      const end = contents.indexOf('\n}\n\nexport default product;', fallback);
      if (fallback < 0 || end < 0) throw new Error('上游 Web 产品默认配置边界已变化');
      contents = contents.slice(0, fallback) + contents.slice(end);
      contents = 'declare const __BACKYARD_PRODUCT__: Pick<IProductConfiguration, "nameShort" | "nameLong" | "reportIssueUrl">;\n' +
        replaceOnce(contents, '/*BUILD->INSERT_PRODUCT_CONFIGURATION*/',
          `${productFields}, nameShort: __BACKYARD_PRODUCT__.nameShort, nameLong: __BACKYARD_PRODUCT__.nameLong, reportIssueUrl: __BACKYARD_PRODUCT__.reportIssueUrl`);
    }
    contents = transformAuxiliaryWindows(root, path, contents, replaceOnce);
    contents = transformProductSurfaces(upstream, path, contents, replaceOnce);
    if (path === join(upstream, terminalMenusPath)) {
      contents = replaceOnce(contents, "id: TerminalCommandId.New,\n\t\t\t\t\t\ttitle: localize({ key: 'miNewTerminal'",
        "id: 'backyard.terminal.newInActiveWorkspace',\n\t\t\t\t\t\ttitle: localize({ key: 'miNewTerminal'");
    }
    if (path === join(upstream, 'src/vs/workbench/services/auxiliaryWindow/browser/auxiliaryWindowService.ts')) {
      // React DOM 从容器所属文档创建节点。沿用主窗口的构造域，插入时由浏览器将节点收归目标文档。
      contents = replaceOnce(contents, `auxiliaryWindow.document.createElement = function () {
			// Disallow \`createElement\` because it would create
			// HTML Elements in the "wrong" context and break
			// code that does "instanceof HTMLElement" etc.
			throw new Error('Not allowed to create elements in child window JavaScript context. Always use the main window so that "xyz instanceof HTMLElement" continues to work.');
		};`, 'auxiliaryWindow.document.createElement = mainWindow.document.createElement.bind(mainWindow.document);');
      // 原生窗口类仍从宿主同步；外观由当前窗口投影，不能被主窗口下一次切焦或切主题冲掉。
      contents = replaceOnce(contents, "disposables.add(trackAttributes(this.layoutService.mainContainer, container, ['class'])); // only class attribute", `
        const mainContainer = this.layoutService.mainContainer;
        const ownsAppearance = (name: string) => name.startsWith('backyard-theme-') ||
          name === 'backyard-plugin-theme' || name === 'backyard-accessible-colors';
        const syncClasses = () => {
          const next = [...Array.from(mainContainer.classList).filter(name => !ownsAppearance(name)),
            ...Array.from(container.classList).filter(ownsAppearance)].join(' ');
          if (container.className !== next) container.className = next;
        };
        syncClasses();
        disposables.add(sharedMutationObserver.observe(mainContainer, disposables, { attributes: true, attributeFilter: ['class'] })(syncClasses));`);
    }
    if (path === join(upstream, 'src/vs/workbench/browser/parts/editor/auxiliaryEditorPart.ts')) {
      // 原生控制区所在的扩展窗口也需要共享标题栏承载背景并避让按钮。
      contents = replaceOnce(contents, 'const useCustomTitle = isNative && hasCustomTitlebar(this.configurationService); // custom title in aux windows only enabled in native',
        'const useCustomTitle = (isNative || Boolean(auxiliaryWindow.window.backyardWindowControls)) && hasCustomTitlebar(this.configurationService);');
    }
    if (path === join(upstream, 'src/vs/platform/actionWidget/browser/actionList.ts')) {
      // 已位于列表正上方的搜索框无需搬动。重复插入会让浏览器丢失输入焦点。
      contents = replaceOnce(contents, 'if (listParent && this._filterContainer?.parentElement === listParent) {',
        'if (listParent && this._filterContainer?.parentElement === listParent && this._filterContainer.nextElementSibling !== this.domNode) {');
    }
    if (path === join(upstream, 'src/vs/workbench/services/notification/common/notificationService.ts')) {
      contents = `import { errorDiagnostic, errorSummary, isErrorReported } from ${JSON.stringify(resolve(root, '../web/src/utils/errorMessage.js'))};
import { copyTextToClipboard } from ${JSON.stringify(resolve(root, '../web/src/utils/clipboard.js'))};
import { t } from ${JSON.stringify(resolve(root, '../shared/core/i18n/index.js'))};
import { ILogService } from '../../../../platform/log/common/log.js';
` + contents;
      contents = replaceOnce(contents, '@IStorageService private readonly storageService: IStorageService',
        '@IStorageService private readonly storageService: IStorageService,\n\t\t@ILogService private readonly logService: ILogService');
      contents = replaceOnce(contents, 'this.model.addNotification({ severity: Severity.Error, message });',
        'this.notify({ severity: Severity.Error, message });');
      contents = replaceOnce(contents, 'notify(notification: INotification): INotificationHandle {\n\t\tconst toDispose = new DisposableStore();', `notify(notification: INotification): INotificationHandle {
if (isErrorReported(notification.message)) return new NoOpNotification();
const toDispose = new DisposableStore();
if (notification.severity === Severity.Error && (typeof notification.message === 'string' || notification.message instanceof Error)) {
  const original = notification.message;
  const diagnostic = errorDiagnostic(original);
  if (original instanceof Error) this.logService.error(diagnostic);
  const copy = toDispose.add(new Action('backyard.notification.copyDiagnostic', t('shell.copyDiagnostic'), undefined, true, async () => {
    try { await copyTextToClipboard(diagnostic); }
    catch (error) { this.logService.error(errorDiagnostic(error)); this.warn(errorSummary(error)); }
  }));
  notification = { ...notification, message: errorSummary(original), actions: { ...notification.actions,
    secondary: [...(notification.actions?.secondary ?? []), copy] } };
}`);
    }
    if (path === join(upstream, 'src/vs/platform/files/common/files.ts')) {
      contents = replaceOnce(contents,
        'readonly options?: IReadFileOptions | IWriteFileOptions | ICreateFileOptions\n\t) {\n\t\tsuper(message);',
        'readonly options?: IReadFileOptions | IWriteFileOptions | ICreateFileOptions,\n\t\terrorOptions?: ErrorOptions\n\t) {\n\t\tsuper(message, errorOptions);');
    }
    if (path === join(upstream, 'src/vs/platform/files/common/fileService.ts')) {
      contents = replaceOnce(contents,
        'ensureFileSystemProviderError(error).toString()), toFileOperationResult(error), writeFileOptions);',
        'ensureFileSystemProviderError(error).toString()), toFileOperationResult(error), writeFileOptions, { cause: error });');
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/files/browser/editors/textFileSaveErrorHandler.ts')) {
      // 配置 owner 的原异常保留提交与 HTTP 诊断；仍由原保存通知维护动作、关闭和去重。
      contents = replaceOnce(contents,
        'message,\n\t\t\tactions\n\t\t});\n\t\tEvent.once(handle.onDidClose)',
        "message: resource.scheme === 'backyard-config-source' && fileOperationError.cause instanceof Error ? fileOperationError.cause : message,\n\t\t\tactions\n\t\t});\n\t\tEvent.once(handle.onDidClose)");
    }
    contents = transformOutput(root, path, contents, replaceOnce);
    contents = transformExtensionBrowser(root, path, contents, replaceOnce);
    contents = transformExtensionManagement(root, path, contents, replaceOnce);
    contents = transformExtensionDocuments(root, path, contents, replaceOnce);
    contents = transformPluginDebug(root, path, contents, replaceOnce);
    contents = transformPluginCommands(root, path, contents, replaceOnce);
    contents = transformExtensionLanguageFeatures(root, path, contents, replaceOnce);
    contents = transformExtensionFileEvents(root, path, contents, replaceOnce);
    contents = transformTestingExtensions(root, path, contents, replaceOnce);
    contents = transformHarnessWelcome(root, path, contents, replaceOnce);
    contents = transformEditorGroups(root, path, contents, replaceOnce);
    contents = transformChatExtensionCompletion(root, path, contents);
    contents = transformLegacyCustomizationPlugins(root, path, contents, replaceOnce);
    contents = transformFileDialog(root, path, contents, replaceOnce);
    contents = transformSettingsEditor(root, path, contents, replaceOnce);
    contents = transformSettingsTreeScope(root, path, contents, replaceOnce);
    contents = transformExtensionTabs(root, path, contents, replaceOnce);
    contents = transformLocalHistory(root, path, contents, replaceOnce);
    if (path === join(upstream, 'src/vs/platform/languagePacks/browser/languagePacks.ts')) {
      // 浏览器只提供随产物分发的两种语言；不得从 Gallery 查询或下载翻译。
      contents = replaceOnce(contents,
        "import { URI } from '../../../base/common/uri.js';\n",
        "import { URI } from '../../../base/common/uri.js';\nimport { Language } from '../../../base/common/platform.js';\n");
      const start = contents.indexOf('export class WebLanguagePacksService');
      if (start < 0) throw new Error('缺少 WebLanguagePacksService 定义');
      const localizationResourceMap = JSON.stringify(localizationAssets);
      contents = contents.slice(0, start) + `const builtinLocalizationResources: Record<string, string> = ${localizationResourceMap};

export class WebLanguagePacksService extends LanguagePackBaseService {
  constructor(@IExtensionGalleryService extensionGalleryService: IExtensionGalleryService) {
    super(extensionGalleryService);
  }

  async getAvailableLanguages(): Promise<ILanguagePackItem[]> {
    return [this.createQuickPickItem('zh-cn', Language.value() === 'en' ? 'Chinese (Simplified)' : '简体中文'), this.createQuickPickItem('en', 'English')];
  }

  async getBuiltInExtensionTranslationsUri(id: string, language: string): Promise<URI | undefined> {
    const path = language === 'zh-cn' ? builtinLocalizationResources[id] : undefined;
    if (!path) return undefined;
    const root = globalThis._VSCODE_FILE_ROOT;
    if (!root) throw new Error('缺少 Workbench 静态资源根目录');
    return URI.joinPath(URI.parse(root), path);
  }

  getInstalledLanguages(): Promise<ILanguagePackItem[]> {
    return Promise.resolve([]);
  }
}`;
      for (const unused of [
        "import { CancellationTokenSource } from '../../../base/common/cancellation.js';\n",
        "import { IExtensionResourceLoaderService } from '../../extensionResourceLoader/common/extensionResourceLoader.js';\n",
        "import { ILogService } from '../../log/common/log.js';\n",
      ]) contents = replaceOnce(contents, unused, '');
    }
    if (path === join(upstream, 'src/vs/nls.ts')) {
      contents = replaceOnce(contents,
        `export function localize(data: ILocalizeInfo | string /* | number when built */, message: string /* | null when built */, ...args: (string | number | boolean | undefined | null)[]): string {
	if (typeof data === 'number') {
		return _format(lookupMessage(data, message), args);
	}
	return _format(message, args);
}`,
        `export function localize(data: ILocalizeInfo | string /* | number when built */, message: string /* | null when built */, ...args: (string | number | boolean | undefined | null)[]): string {
  const key = typeof data === 'number' ? data : typeof data === 'string' ? data : data.key;
  return _format(lookupMessage(key, message), args);
}`);
      contents = replaceOnce(contents,
        'function lookupMessage(index: number, fallback: string | null): string {\n\tconst message = getNLSMessages()?.[index];',
        `function lookupMessage(index: number | string, fallback: string | null): string {
  const messages = getNLSMessages();
  let message: string | undefined;
  if (typeof index === 'number') message = messages?.[index];
  else {
    const separator = index.indexOf('#');
    if (separator >= 0) {
      const messageMap = messages as unknown as Record<string, Record<string, string>> | undefined;
      message = messageMap?.[index.slice(0, separator)]?.[index.slice(separator + 1)];
      if (typeof message !== 'string' && fallback) {
        const extension = /^extensions\\/([^/]+)/.exec(index.slice(0, separator))?.[1];
        if (extension) {
          const extensionMap = messages as unknown as { extensions?: Record<string, Record<string, string>> };
          message = extensionMap.extensions?.['vscode.' + extension]?.[fallback];
        }
      }
    }
  }`);
      contents = replaceOnce(contents,
        `export function localize2(data: ILocalizeInfo | string /* | number when built */, originalMessage: string, ...args: (string | number | boolean | undefined | null)[]): ILocalizedString {
	let message: string;
	if (typeof data === 'number') {
		message = lookupMessage(data, originalMessage);
	} else {
		message = originalMessage;
	}`,
        `export function localize2(data: ILocalizeInfo | string /* | number when built */, originalMessage: string, ...args: (string | number | boolean | undefined | null)[]): ILocalizedString {
  const key = typeof data === 'number' ? data : typeof data === 'string' ? data : data.key;
  const message = lookupMessage(key, originalMessage);`);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/localization/common/localizationsActions.ts')) {
      contents = replaceOnce(contents,
        `localize2('configureLocaleDescription', "Changes the locale of VS Code based on installed language packs. Common languages include French, Chinese, Spanish, Japanese, German, Korean, and more.")`,
        `localize2('backyardConfigureLocaleDescription', "Choose Simplified Chinese or English as the Workbench display language.")`);
      contents = contents.replace("import { ILocaleService } from '../../../services/localization/common/locale.js';\n", "import { ILocaleService } from '../../../services/localization/common/locale.js';\nimport { Language } from '../../../../base/common/platform.js';\n");
      contents = contents.replace("import { ServicesAccessor } from '../../../../platform/instantiation/common/instantiation.js';\n", "import { ServicesAccessor } from '../../../../platform/instantiation/common/instantiation.js';\nimport { INotificationService } from '../../../../platform/notification/common/notification.js';\n");
      contents = contents.replace("\t\tconst languagePackService: ILanguagePackService = accessor.get(ILanguagePackService);\n", '');
      contents = contents.replace("\t\tconst localeService: ILocaleService = accessor.get(ILocaleService);\n", "\t\tconst localeService: ILocaleService = accessor.get(ILocaleService);\n\t\tconst notificationService: INotificationService = accessor.get(INotificationService);\n");
      contents = contents.replace("import { IExtensionsWorkbenchService } from '../../extensions/common/extensions.js';\n", '');
      contents = contents.replace("\t\tconst extensionWorkbenchService: IExtensionsWorkbenchService = accessor.get(IExtensionsWorkbenchService);\n", '');
      contents = contents.replace("import { ILanguagePackItem, ILanguagePackService }", "import { ILanguagePackItem }");
      contents = contents.replace('useSeparators: true', 'useSeparators: false');
      const begin = contents.indexOf('\t\tconst installedLanguages = await languagePackService.getInstalledLanguages();');
      const finish = contents.indexOf('\n\t\tqp.show();', begin);
      if (begin < 0 || finish < 0) throw new Error('缺少显示语言 Quick Pick 区块');
      contents = contents.slice(0, begin) + `\t\tconst disposables = new DisposableStore();
\t\tconst qp = disposables.add(quickInputService.createQuickPick<ILanguagePackItem>({ useSeparators: false }));
\t\tqp.matchOnDescription = true;
\t\tqp.placeholder = localize('chooseLocale', 'Select Display Language');
\t\tqp.items = [
\t\t\t{ id: 'zh-cn', label: (Language.value() === 'en' ? 'Chinese (Simplified)' : '简体中文'), description: Language.value() === 'zh-cn' ? localize('currentDisplayLanguage', 'Current') : undefined },
\t\t\t{ id: 'en', label: 'English', description: Language.value() === 'en' ? localize('currentDisplayLanguage', 'Current') : undefined },
\t\t];
\t\tdisposables.add(qp.onDidHide(() => disposables.dispose()));
\t\tdisposables.add(qp.onDidAccept(async () => {
\t\t\tconst selectedLanguage = qp.activeItems[0] as ILanguagePackItem | undefined;
\t\t\tif (!selectedLanguage) return;
\t\t\tqp.hide();
\t\t\ttry {
\t\t\t\tawait localeService.setLocale(selectedLanguage);
\t\t\t} catch (error) {
\t\t\t\tnotificationService.error(error);
\t\t\t}
\t\t}));` + contents.slice(finish);
      contents = contents.replace("import { IQuickInputService, IQuickPickSeparator }", "import { IQuickInputService }");
      const buttonMethod = '\n\tprivate withMoreInfoButton';
      const buttonStart = contents.indexOf(buttonMethod);
      if (buttonStart >= 0) {
        const buttonEnd = contents.indexOf('\n\t}\n}', buttonStart);
        if (buttonEnd < 0) throw new Error('缺少扩展详情按钮方法结尾');
        contents = contents.slice(0, buttonStart) + contents.slice(buttonEnd + 3);
      }
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/localization/browser/localization.contribution.ts')) {
      contents = replaceOnce(contents,
        "import { Registry } from '../../../../platform/registry/common/platform.js';\n",
        '');
      contents = replaceOnce(contents,
        "import { Extensions as WorkbenchExtensions, IWorkbenchContributionsRegistry } from '../../../common/contributions.js';",
        "import { registerWorkbenchContribution2, WorkbenchPhase } from '../../../common/contributions.js';");
      contents = replaceOnce(contents,
        "import { LifecyclePhase } from '../../../services/lifecycle/common/lifecycle.js';\n",
        '');
      contents = replaceOnce(contents,
        "const workbenchRegistry = Registry.as<IWorkbenchContributionsRegistry>(WorkbenchExtensions.Workbench);\nworkbenchRegistry.registerWorkbenchContribution(WebLocalizationWorkbenchContribution, LifecyclePhase.Eventually);",
        "registerWorkbenchContribution2('backyard.localization.web', WebLocalizationWorkbenchContribution, WorkbenchPhase.BlockRestore);");
    }
    if (path === join(upstream, 'src/vs/workbench/services/localization/browser/localeService.ts')) {
      // 清除偏好回到固定中文；语言包扩展 ID 不再参与本地语言 owner。
      contents = contents.replaceAll('\t\t\tthis.hostService.restart();', '\t\t\tawait this.hostService.restart();');
      contents = replaceOnce(contents,
        "detail: localize('clearDisplayLanguageDetail', \"Press the reload button to refresh the page and use your browser's language.\"),",
        "detail: localize('clearDisplayLanguageDetail', \"Press the reload button to use Simplified Chinese.\"),");
      contents = replaceOnce(contents,
        'if (locale === Language.value() || (!locale && Language.value() === navigator.language.toLowerCase())) {',
        'if (locale === Language.value()) {');
      contents = replaceOnce(contents,
        'if (Language.value() === navigator.language.toLowerCase()) {',
        "if (Language.value() === 'zh-cn') {");
      contents = replaceOnce(contents,
        "\t\t\tif (languagePackItem.extensionId) {\n\t\t\t\tlocaleStorage.setExtensionId(languagePackItem.extensionId);\n\t\t\t}",
        '');
      contents = contents.replace(/\n\s*localeStorage\.clearExtensionId\(\);/g, '');
      contents = replaceOnce(contents, '\tprivate static readonly LOCAL_STORAGE_EXTENSION_ID_KEY = \'vscode.nls.languagePackExtensionId\';\n', '');
      contents = contents.replace(/\n\tsetExtensionId\(extensionId: string\): void \{[\s\S]*?\n\t\}/, '');
      contents = contents.replace(/\n\tgetExtensionId\(\): string \| null \{[\s\S]*?\n\t\}/, '');
      contents = contents.replace(/\n\tclearExtensionId\(\): void \{[\s\S]*?\n\t\}/, '');
      const serviceStart = contents.indexOf('class WebActiveLanguagePackService');
      const serviceEndMarker = '\nregisterSingleton(ILocaleService';
      const serviceEnd = contents.indexOf(serviceEndMarker, serviceStart);
      if (serviceStart < 0 || serviceEnd < 0) throw new Error('缺少 WebActiveLanguagePackService 边界');
      contents = contents.slice(0, serviceStart) + `class WebActiveLanguagePackService implements IActiveLanguagePackService {
  _serviceBrand: undefined;
  async getExtensionIdProvidingCurrentLocale(): Promise<string | undefined> { return undefined; }
}
` + contents.slice(serviceEnd);
      for (const unused of [
        ['Language, LANGUAGE_DEFAULT', 'Language'],
        "import { CancellationToken } from '../../../../base/common/cancellation.js';\n",
        "import { IExtensionGalleryService } from '../../../../platform/extensionManagement/common/extensionManagement.js';\n",
        "import { ILogService } from '../../../../platform/log/common/log.js';\n",
      ]) {
        if (Array.isArray(unused)) contents = replaceOnce(contents, unused[0], unused[1]);
        else contents = replaceOnce(contents, unused, '');
      }
    }
    if (path === join(upstream, 'src/vs/workbench/services/lifecycle/browser/lifecycleService.ts')) {
      // 其它 beforeunload 监听仍可否决关闭。文档实际离开时由原 pagehide 监听释放服务。
      contents = replaceOnce(contents,
        '\t\t// No veto, continue to shutdown\n\t\treturn this.onUnload();',
        '\t\tif (!vetoShutdown) {\n\t\t\tthis.onUnload();\n\t\t}');
    }
    if (path === join(upstream, 'src/vs/workbench/services/host/browser/browserHostService.ts')) {
      // renderer reload 与窗口关闭复用同一展示态提交入口。
      contents = replaceOnce(contents, '\t\tthis.reload();', '\t\tawait this.reload();');
      contents = replaceOnce(contents,
        '\tasync reload(): Promise<void> {\n\t\tawait this.handleExpectedShutdown(ShutdownReason.RELOAD);',
        `\tasync reload(): Promise<void> {
\t\tconst lifecycle = (globalThis as typeof globalThis & { backyardWorkbenchLifecycle?: { prepareToClose(): Promise<void> } }).backyardWorkbenchLifecycle;
\t\tif (!lifecycle) throw new Error('缺少 Workbench renderer 状态提交入口');
\t\tawait lifecycle.prepareToClose();
\t\tawait this.handleExpectedShutdown(ShutdownReason.RELOAD);`);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/preferences/browser/keyboardLayoutPicker.ts')) {
      // 保留原键盘布局命令与服务，取消每个会话都常驻的 US 布局提示。
      contents = replaceOnce(contents, 'registerWorkbenchContribution2(KeyboardLayoutPickerContribution.ID, KeyboardLayoutPickerContribution, WorkbenchPhase.BlockStartup);\n', '');
      const start = contents.indexOf('export class KeyboardLayoutPickerContribution');
      const end = contents.indexOf('interface LayoutQuickPickItem');
      if (start < 0 || end < start) throw new Error('缺少键盘布局状态栏贡献边界');
      contents = contents.slice(0, start) + contents.slice(end);
      contents = pruneUnusedImportsAndConstants(path, contents);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/chat/common/promptSyntax/utils/promptFilesLocator.ts')) {
      // BrowserPathService 在空窗口以 file:/// 占位。Profile 提示词仍走原 userDataFolder。
      contents = replaceOnce(contents, '\tprivate readonly userDataFolder: IResolvedPromptSourceFolder;', `	private readonly userDataFolder: IResolvedPromptSourceFolder;

	private async promptUserHome(): Promise<URI | undefined> {
		const home = await this.pathService.userHome();
		return isEqual(home, URI.file('/')) ? undefined : home;
	}`);
      contents = replaceOnce(contents, 'const userHome = await this.pathService.userHome();\n\t\t\tif (token.isCancellationRequested)',
        'const userHome = await this.promptUserHome();\n\t\t\tif (token.isCancellationRequested)');
      contents = replaceOnce(contents, 'if (watchClaudeFolders) {\n\t\t\t\taddWatch(joinPath(userHome,',
        'if (userHome && watchClaudeFolders) {\n\t\t\t\taddWatch(joinPath(userHome,');
      contents = replaceOnce(contents, 'if (watchCopilotFolders) {\n\t\t\t\taddWatch(joinPath(userHome,',
        'if (userHome && watchCopilotFolders) {\n\t\t\t\taddWatch(joinPath(userHome,');
      contents = replaceOnce(contents, 'const userHome = await this.pathService.userHome();\n\t\tconst rootFolders',
        'const userHome = await this.promptUserHome();\n\t\tconst rootFolders');
      contents = replaceOnce(contents, 'if (isTildePath(configuredLocation)) {\n\t\t\t\t\tconst uri',
        'if (isTildePath(configuredLocation)) {\n\t\t\t\t\tif (!userHome) {\n\t\t\t\t\t\tcontinue;\n\t\t\t\t\t}\n\t\t\t\t\tconst uri');
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/chat/browser/chat.shared.contribution.ts')) {
      // 本产品的 Agent 状态来自工作区，不能展示独立 Copilot 账号的状态。
      contents = replaceOnce(contents, "import { ChatSetupContribution, ChatTeardownContribution } from './chatSetup/chatSetupContributions.js';\n", '');
      contents = replaceOnce(contents, 'registerWorkbenchContribution2(ChatSetupContribution.ID, ChatSetupContribution, WorkbenchPhase.BlockRestore);\n', '');
      contents = replaceOnce(contents, 'registerWorkbenchContribution2(ChatTeardownContribution.ID, ChatTeardownContribution, WorkbenchPhase.AfterRestored);\n', '');
      contents = replaceOnce(contents, "import { registerQuickChatActions } from './actions/chatQuickInputActions.js';\n", '');
      contents = replaceOnce(contents, 'registerQuickChatActions();\n', '');
      contents = replaceOnce(contents, "import { ChatStatusBarEntry } from './chatStatus/chatStatusEntry.js';\n", '');
      contents = replaceOnce(contents, 'registerWorkbenchContribution2(ChatStatusBarEntry.ID, ChatStatusBarEntry, WorkbenchPhase.BlockRestore);\n', '');
      contents = replaceOnce(contents, "import { CodexStatusBarEntry } from './chatStatus/codexStatusEntry.js';\n", '');
      contents = replaceOnce(contents, 'registerWorkbenchContribution2(CodexStatusBarEntry.ID, CodexStatusBarEntry, WorkbenchPhase.BlockRestore);\n', '');
      contents = replaceOnce(contents, "import { EditorChatUsageContribution } from './editorChatUsage.contribution.js';\n", '');
      contents = replaceOnce(contents, 'registerWorkbenchContribution2(EditorChatUsageContribution.ID, EditorChatUsageContribution, WorkbenchPhase.BlockRestore);\n', '');
      contents = replaceOnce(contents,
        "import { AgentPluginDiscoveryPriority, IAgentPluginService, agentPluginDiscoveryRegistry } from '../common/plugins/agentPluginService.js';",
        "import { IAgentPluginService } from '../common/plugins/agentPluginService.js';");
      contents = replaceOnce(contents,
        "import { AgentPluginService, ConfiguredAgentPluginDiscovery, CopilotCliAgentPluginDiscovery, ExtensionAgentPluginDiscovery, MarketplaceAgentPluginDiscovery } from '../common/plugins/agentPluginServiceImpl.js';",
        "import { AgentPluginService } from '../common/plugins/agentPluginServiceImpl.js';");
      for (const registration of [
        'agentPluginDiscoveryRegistry.register(new SyncDescriptor(ConfiguredAgentPluginDiscovery), AgentPluginDiscoveryPriority.Configured);',
        'agentPluginDiscoveryRegistry.register(new SyncDescriptor(MarketplaceAgentPluginDiscovery), AgentPluginDiscoveryPriority.Marketplace);',
        'agentPluginDiscoveryRegistry.register(new SyncDescriptor(ExtensionAgentPluginDiscovery), AgentPluginDiscoveryPriority.Extension);',
        'agentPluginDiscoveryRegistry.register(new SyncDescriptor(CopilotCliAgentPluginDiscovery), AgentPluginDiscoveryPriority.CopilotCli);',
      ]) {
        contents = replaceOnce(contents, `${registration}\n`, '');
      }
      for (const registration of [
        "import { AgentPluginCommandsContribution } from './agentPluginCommands.js';\n",
        "import { AgentPluginEditor } from './agentPluginEditor/agentPluginEditor.js';\n",
        "import { AgentPluginEditorInput } from './agentPluginEditor/agentPluginEditorInput.js';\n",
        "import { AgentPluginRecommendations } from './claudePluginRecommendations.js';\n",
        "import { PluginAutoUpdate } from './pluginAutoUpdate.js';\n",
        "import { PluginUrlHandler } from './pluginUrlHandler.js';\n",
      ]) contents = replaceOnce(contents, registration, '');
      for (const registration of [
        'registerWorkbenchContribution2(PluginUrlHandler.ID, PluginUrlHandler, WorkbenchPhase.BlockRestore);\n',
        'registerWorkbenchContribution2(AgentPluginRecommendations.ID, AgentPluginRecommendations, WorkbenchPhase.Eventually);\n',
        'registerWorkbenchContribution2(AgentPluginCommandsContribution.ID, AgentPluginCommandsContribution, WorkbenchPhase.AfterRestored);\n',
        'registerWorkbenchContribution2(PluginAutoUpdate.ID, PluginAutoUpdate, WorkbenchPhase.Eventually);\n',
      ]) contents = replaceOnce(contents, registration, '');
      contents = pruneUnusedImportsAndConstants(path, contents);
      const editorRegistration = 'Registry.as<IEditorPaneRegistry>(EditorExtensions.EditorPane).registerEditorPane(\n\tEditorPaneDescriptor.create(\n\t\tAgentPluginEditor,\n\t\tAgentPluginEditor.ID,\n\t\tnls.localize(\'agentPlugin\', "Agent Plugin")\n\t),\n\t[\n\t\tnew SyncDescriptor(AgentPluginEditorInput)\n\t]\n);\n';
      contents = replaceOnce(contents, editorRegistration, '');
      contents = pruneUnusedImportsAndConstants(path, contents);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/chat/browser/chat.view.contribution.ts')) {
      contents = '';
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/chat/browser/chatSlashCommands.ts')) {
      contents = contents.replace(/\n\t\tthis\._store\.add\(slashCommandService\.registerSlashCommand\(\{\n\t\t\tcommand: 'plugins',[\s\S]*?\n\t\t\}\)\);/, '');
      contents = contents.replace("import { ManagePluginsAction } from './actions/chatPluginActions.js';\n", '');
      contents = pruneUnusedImportsAndConstants(path, contents);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/chat/common/plugins/agentPluginServiceImpl.ts')) {
      contents = `import { Disposable } from '../../../../../base/common/lifecycle.js';
import { observableValue, type IObservable } from '../../../../../base/common/observable.js';
import { IAgentPluginEnablementService, IAgentPluginService, type IAgentPlugin } from './agentPluginService.js';
import { type IEnablementModel } from '../enablement.js';

/** 旧Code OSS Agent Plugin发现链已从产品构建中退役。 */
export class AgentPluginService extends Disposable implements IAgentPluginService {
  declare readonly _serviceBrand: undefined;

  public readonly plugins: IObservable<readonly IAgentPlugin[]>;
  public readonly enablementModel: IEnablementModel;

  constructor(@IAgentPluginEnablementService enablementModel: IAgentPluginEnablementService) {
    super();
    this.plugins = observableValue<readonly IAgentPlugin[]>('discoveredAgentPlugins', []);
    this.enablementModel = enablementModel;
  }
}`;
    }
    if (path === join(upstream, 'src/vs/platform/workspaces/common/workspaces.ts')) {
      // 不透明文件根已在 URI.path 内编码；原 skipEncoding 会让重读时的 URI.parse 折叠路径段。
      contents = replaceOnce(contents, 'export function getStoredWorkspaceFolder(folderURI: URI, forceAbsolute: boolean, folderName: string | undefined, targetConfigFolderURI: URI, extUri: IExtUri): IStoredWorkspaceFolder {',
        `export function getStoredWorkspaceFolder(folderURI: URI, forceAbsolute: boolean, folderName: string | undefined, targetConfigFolderURI: URI, extUri: IExtUri): IStoredWorkspaceFolder {
      if (folderURI.scheme === 'backyard-file') return { name: folderName, uri: folderURI.toString() };`);
    }
    if (path === join(upstream, 'src/vs/workbench/browser/layout.ts')) {
      // 自动恢复关闭面板时不得抢走 Quick Input 等外部控件的焦点；只交回原本属于面板的焦点。
      const start = 'private setPanelHidden(hidden: boolean, skipLayout?: boolean): void {';
      const end = '\n\tprivate inMaximizedAuxiliaryBarTransition = false;';
      const method = contents.slice(contents.indexOf(start), contents.indexOf(end));
      let restored = replaceOnce(method, 'const wasHidden = !this.isVisible(Parts.PANEL_PART);',
        'const hadPanelFocus = this.hasFocus(Parts.PANEL_PART);\n\t\tconst wasHidden = !this.isVisible(Parts.PANEL_PART);');
      restored = replaceOnce(restored, 'focusEditor = true;', 'focusEditor = hadPanelFocus;');
      contents = replaceOnce(contents, method, restored);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/webview/common/webview.ts')) {
      // 允许根中的 HTTP 扩展文件也走原隔离 Worker；第三方 URL 保留直接加载语义。
      contents = replaceOnce(contents, 'export function asWebviewUri(resource: URI, remoteInfo?: WebviewRemoteInfo): URI {',
        'export function asWebviewUri(resource: URI, remoteInfo?: WebviewRemoteInfo, localResourceRoots: readonly URI[] = []): URI {');
      contents = replaceOnce(contents, 'if (resource.scheme === Schemas.http || resource.scheme === Schemas.https) {',
        "if ((resource.scheme === Schemas.http || resource.scheme === Schemas.https) && !localResourceRoots.some(root => isEqualOrParent(resource.with({ query: '' }), root, true))) {");
      contents = "import { isEqualOrParent } from '../../../../base/common/resources.js';\n" + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/api/common/extHostWebview.ts')) {
      contents = replaceOnce(contents, 'return asWebviewUri(resource, this.#remoteInfo);',
        'return asWebviewUri(resource, this.#remoteInfo, this.#options.localResourceRoots ?? getDefaultLocalResourceRoots(this.#extension, this.#workspace));');
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/webview/browser/webviewService.ts')) {
      contents = `import { onGatewayTokenInvalidated } from ${JSON.stringify(resolve(root, '../web/src/api/http.js'))};\nimport { workspaceContext } from ${JSON.stringify(join(root, 'src/workspace/workspaceContext.js'))};\nimport { INotificationService } from '../../../../platform/notification/common/notification.js';\nimport { localize } from '../../../../nls.js';\n` + contents;
      contents = replaceOnce(contents, "import { Disposable, DisposableStore }", "import { Disposable, DisposableStore, toDisposable }");
      contents = replaceOnce(contents, '@IInstantiationService protected readonly _instantiationService: IInstantiationService,',
        '@IInstantiationService protected readonly _instantiationService: IInstantiationService,\n@INotificationService notificationService: INotificationService,');
      const initialized = 'this._webviewThemeDataProvider = this._instantiationService.createInstance(WebviewThemeDataProvider);';
      contents = replaceOnce(contents, initialized, `${initialized}
// 沿原集合及 dispose 释放受控页面、Worker 通道和在途读取，不清持久缓存。
const invalidate = () => {
  let revoked = false;
  for (const webview of this._webviews) {
    if (webview.contentOptions.localResourceRoots?.some(root => root.scheme === 'backyard-file')) {
      webview.dispose();
      revoked = true;
    }
  }
  if (revoked) notificationService.warn(localize('backyard.webview.identityChanged', "Gateway or access credentials changed. Reopen the preview."));
};
this._register(toDisposable(onGatewayTokenInvalidated(0, invalidate)));
let gateway = workspaceContext.getSnapshot().gatewayId;
this._register(toDisposable(workspaceContext.subscribe(() => {
  const next = workspaceContext.getSnapshot().gatewayId;
  if (gateway && gateway !== next) invalidate();
  gateway = next;
})));`);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/webview/browser/resourceLoading.ts')) {
      contents = `import { workspaceFileMimeType } from ${JSON.stringify(join(root, 'src/workspace/workspaceFiles.js'))};\n` + contents;
      contents = replaceOnce(contents, 'const mime = getWebviewContentMimeType(requestUri); // Use the original path for the mime',
        'let mime = getWebviewContentMimeType(requestUri);');
      // 原 Fetch Provider 的 stat 是零值占位，不能据此让 Worker 永久命中；HTTP 文件沿 fetch 自身再验证。
      contents = replaceOnce(contents, 'const readOptions: { etag?: string; position?: number; length?: number } = { etag: options.ifNoneMatch };',
        'mime = await workspaceFileMimeType(requestUri, token) ?? mime;\nconst isHttpResource = resourceToLoad.scheme === Schemas.http || resourceToLoad.scheme === Schemas.https;\nconst readOptions: { etag?: string; position?: number; length?: number } = { etag: isHttpResource ? undefined : options.ifNoneMatch };');
      contents = replaceOnce(contents, 'logService.error(`Webview.loadLocalResource - Error using fileReader. requestUri=${requestUri}, resourceToLoad=${resourceToLoad}`);',
        'logService.error(`Webview.loadLocalResource - Error using fileReader. requestUri=${requestUri}, resourceToLoad=${resourceToLoad}`, err);');
      contents = replaceOnce(contents, 'new WebviewResourceResponse.StreamSuccess(result.value, result.etag, result.mtime, mime, result.size)',
        'new WebviewResourceResponse.StreamSuccess(result.value, isHttpResource ? undefined : result.etag, isHttpResource ? undefined : result.mtime, mime, result.size)');
    }
    if (path === join(upstream, 'src/vs/platform/webview/common/mimeTypes.ts')) {
      contents = replaceOnce(contents, "['.oft', 'font/otf'],",
        "['.otf', 'font/otf'],\n['.ttf', 'font/ttf'],\n['.woff', 'font/woff'],\n['.woff2', 'font/woff2'],");
    }
    if (path === join(upstream, 'extensions/markdown-language-features/src/preview/preview.ts')) {
      // 首次生成贡献资源 URL 前发布同一允许根，避免首帧继续直连本机 HTTP。
      const options = 'this.#webviewPanel.webview.options = this.#getWebviewOptions();';
      contents = replaceOnce(contents, options, '');
      contents = replaceOnce(contents, 'const content = await (shouldReloadPage', `${options}\nconst content = await (shouldReloadPage`);
    }
    if (path === join(upstream, 'src/vs/workbench/browser/web.main.ts')) {
      const closeDatabase = 'this.onWillShutdownDisposables.add(toDisposable(() => indexedDB?.close()));';
      const identity = 'const uriIdentityService = new UriIdentityService(fileService);';
      contents = replaceOnce(contents, identity, `${identity}\ninstallBackendFiles(fileService, uriIdentityService);`);
      contents = replaceOnce(contents, 'return UNKNOWN_EMPTY_WINDOW_WORKSPACE;', 'return emptyWindowIdentity();');
      contents = replaceOnce(contents, 'IWorkspaceContextService, UNKNOWN_EMPTY_WINDOW_WORKSPACE,', 'IWorkspaceContextService,');
      contents = replaceOnce(contents, 'environmentService, fileService);\n\t\tconst workspaceService = new WorkspaceService',
        'environmentService, fileService, logService);\n\t\tconst workspaceService = new WorkspaceService');
      // pagehide 的同步 shutdown 仍会产生延迟日志；数据库连接由浏览器随文档释放，不能提前关闭并中止事务。
      contents = replaceOnce(contents, closeDatabase, '// IndexedDB 连接随浏览器文档释放，保留关闭期间日志和设置写入的机会。');
      contents = `import { installBackendFiles } from ${JSON.stringify(join(root, 'src/workspace/workspaceFiles.js'))};\nimport { emptyWindowIdentity } from ${JSON.stringify(join(root, 'src/host/code-oss/workspace.js'))};\n` + contents;
    }
    contents = transformFileEditors(root, path, contents, replaceOnce);
    if (path === join(upstream, 'src/vs/workbench/contrib/scm/browser/scmInput.ts')) {
      contents = replaceOnce(contents, 'import { CodeActionController }',
        "import { MarkerDecorationsContribution } from '../../../../editor/browser/services/markerDecorations.js';\nimport { CodeActionController }");
      contents = replaceOnce(contents, 'CodeActionController.ID,', 'CodeActionController.ID,\n\t\t\t\tMarkerDecorationsContribution.ID,');
    }
    if (path === join(upstream, gitCommandsPath)) contents = transformGitCommands(contents);
    if (path === join(upstream, gitImplementationPath)) contents = transformGitClone(contents);
    if (path === join(upstream, gitCloneManagerPath)) contents = transformGitCloneManager(contents);
    if (path === join(upstream, gitModelPath)) contents = transformGitModel(contents);
    if (path === join(upstream, gitMultiDiffSourcePath)) contents = transformGitMultiDiffSource(contents, replaceOnce);
    if (path === join(upstream, gitMultiDiffTemplatePath)) contents = transformGitMultiDiffTemplate(contents, replaceOnce);
    if (path === join(upstream, gitPostCommitPath)) contents = transformGitPostCommit(contents);
    if (path === join(upstream, gitRepositoryPath)) contents = transformGitRepository(contents);
    if (path === join(upstream, gitBlamePath)) contents = transformGitBlame(contents);
    if (path === join(upstream, gitDiagnosticsPath)) contents = transformGitDiagnostics(contents);
    if (path === join(upstream, gitTimelineProviderPath)) contents = transformGitTimeline(contents);
    if (path === join(upstream, gitArtifactProviderPath)) contents = transformGitArtifacts(contents);
    if (path === join(upstream, gitActionButtonPath)) contents = transformGitActionButton(contents);
    if (path === join(upstream, gitStatusbarPath)) contents = transformGitStatusbar(contents);
    if (path === join(upstream, builtinScannerPath)) contents = localizeBuiltinGit(root, contents, replaceOnce);
    contents = transformSettingsEditorScope(root, path, contents, replaceOnce);
    if (path === join(upstream, 'src/vs/editor/contrib/documentSymbols/browser/outlineModel.ts')) {
      // 旧版本的最后一个消费者取消时，只释放原分析条目，不能删掉后来建立的新版本缓存。
      const cancel = `data.source.cancel();
\t\t\t\tthis._cache.delete(textModel.id);`;
      contents = replaceOnce(contents, cancel, `data.source.cancel();
if (this._cache.peek(textModel.id) === data) this._cache.delete(textModel.id);`);
    }
    if (path === join(upstream, 'src/vs/workbench/services/configuration/browser/configuration.ts')) {
      // 默认值／scope／信任变化只重解析已加载正文；真实文件变化仍由原 watcher 更新缓存。
      contents = replaceOnce(contents, `const configurationModel = this.folderConfiguration.reparse({ scopes: this.scopes, skipRestricted: this.isUntrusted() });
\t\tthis.updateCache();
\t\treturn configurationModel;`,
        'return this.folderConfiguration.reparse({ scopes: this.scopes, skipRestricted: this.isUntrusted() });');
    }
    if (path === join(upstream, 'src/vs/workbench/services/configuration/common/configurationCache.ts')) {
      contents = `import { ILogService } from '../../../../platform/log/common/log.js';\n` + contents;
      // 两个原缓存类共享启动时已有的 logger，不引入另一套诊断存储。
      contents = contents.replaceAll('private readonly fileService: IFileService\n',
        'private readonly fileService: IFileService,\n\t\tprivate readonly logService: ILogService\n');
      contents = replaceOnce(contents, 'new CachedConfiguration({ type, key }, this.cacheHome, this.fileService)',
        'new CachedConfiguration({ type, key }, this.cacheHome, this.fileService, this.logService)');
      contents = replaceOnce(contents, `} catch (e) {
\t\t\treturn '';
\t\t}`, `} catch (error) {
\t\t\tif ((error as FileOperationError).fileOperationResult === FileOperationResult.FILE_NOT_FOUND) return '';
\t\t\tthis.logService.error('[ConfigurationCache] Read failed', this.cachedConfigurationFileResource.toString(), error);
\t\t\tthrow error;
\t\t}`);
      const save = `\tasync save(content: string): Promise<void> {
\t\tconst created = await this.createCachedFolder();
\t\tif (created) {
\t\t\tawait this.queue.queue(async () => {
\t\t\t\tawait this.fileService.writeFile(this.cachedConfigurationFileResource, VSBuffer.fromString(content));
\t\t\t});
\t\t}
\t}`;
      // 目录准备和写入共用原条目队列，避免迟到保存越过更新／删除；FileService 已负责幂等递归建目录。
      contents = replaceOnce(contents, save, `\tasync save(content: string): Promise<void> {
\t\tawait this.queue.queue(async () => {
\t\t\tawait this.fileService.createFolder(this.cachedConfigurationFolderResource);
\t\t\tawait this.fileService.writeFile(this.cachedConfigurationFileResource, VSBuffer.fromString(content));
\t\t});
\t}`);
      const createFolder = `\n\tprivate async createCachedFolder(): Promise<boolean> {
\t\tif (await this.fileService.exists(this.cachedConfigurationFolderResource)) {
\t\t\treturn true;
\t\t}
\t\ttry {
\t\t\tawait this.fileService.createFolder(this.cachedConfigurationFolderResource);
\t\t\treturn true;
\t\t} catch (error) {
\t\t\treturn false;
\t\t}
\t}\n`;
      contents = replaceOnce(contents, createFolder, '');
    }
    contents = transformNativeWorkspace(root, path, contents, replaceOnce);
    contents = transformQuickAccess(root, path, contents, replaceOnce);
    if (path === join(upstream, 'src/vs/workbench/browser/parts/compositePart.ts')) {
      contents = replaceOnce(contents,
        'this.toolBar?.setActions(prepareActions(primaryActions), prepareActions(secondaryActions), menuIds);',
        `// 标题动作刷新会重挂载原筛选框；保留仍存活的输入焦点，已删除的按钮不恢复。
const focused = this.toolBar?.getElement().querySelector<HTMLElement>(':focus');
this.toolBar?.setActions(prepareActions(primaryActions), prepareActions(secondaryActions), menuIds);
if (focused?.isConnected) focused.focus();`);
    }
    if (path === join(upstream, 'src/vs/workbench/browser/parts/views/viewPane.ts')) {
      // 合并到容器标题的视图动作也应使用该视图菜单注册的原生控件。
      const fallback = 'return createActionViewItem(this.instantiationService, action, { ...options, ...{ menuAsChild: action instanceof SubmenuItemAction } });';
      contents = replaceOnce(contents, fallback, `const provider = this.instantiationService.invokeFunction(accessor =>
  accessor.get(IActionViewItemService).lookUp(this.menuActions.menuId,
    action instanceof SubmenuItemAction ? action.item.submenu.id : action.id));
const item = provider?.(action, options ?? {}, this.instantiationService, getWindowId(this.element.ownerDocument.defaultView!));
if (item) return item;
${fallback}`);
      contents = `import { IActionViewItemService } from '../../../../platform/actions/browser/actionViewItemService.js';
import { getWindowId } from '../../../../base/browser/dom.js';
` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/browser/parts/views/viewPaneContainer.ts')) {
      contents = replaceOnce(contents, 'return this.instantiationService.createInstance(viewDescriptor.ctorDescriptor.ctor, ...(viewDescriptor.ctorDescriptor.staticArguments || []), options);',
        'return createSearchView(this.instantiationService, viewDescriptor, options);');
      contents = `import { createSearchView } from ${JSON.stringify(join(root, 'src/search/viewFactory.js'))};\n` + contents;
    }
    contents = transformOutline(root, path, contents, replaceOnce);
    if (path === join(upstream, 'src/vs/workbench/contrib/themes/browser/themes.contribution.ts')) {
      // 原 picker 承担一次操作的通知；恢复仍交原主题服务，不交全局未处理异常出口。
      contents = replaceOnce(contents,
        '@IInstantiationService private readonly instantiationService: IInstantiationService\n',
        '@IInstantiationService private readonly instantiationService: IInstantiationService,\n\t\t@INotificationService private readonly notificationService: INotificationService\n');
      contents = replaceOnce(contents,
        'onUnexpectedError(err);\n\t\t\t\t\t\tthis.setTheme(currentTheme, undefined);',
        'this.notificationService.error(failureMessage(err));\n\t\t\t\t\t\tthis.setTheme(currentTheme, undefined);');
      contents = `import { failureMessage } from '@backyard/plugin-sdk/failures';\n` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/services/themes/common/colorThemeData.ts')) {
      // 现代标签栏按显式覆盖识别配色，运行态 overlay 与原自定义颜色使用同一优先级。
      contents = replaceOnce(contents,
        'public getColorCustomization(colorId: ColorIdentifier): Color | undefined {\n\t\tconst customColor = this.customColorMap[colorId];',
        'public getColorCustomization(colorId: ColorIdentifier): Color | undefined {\n\t\tconst customColor = this.transientColorMap?.[colorId] ?? this.customColorMap[colorId];');
    }
    if (path === join(upstream, 'src/vs/workbench/services/themes/browser/workbenchThemeService.ts')) {
      // 保留原生预览／默认恢复，只修复加载失败的原因交付。
      contents = replaceOnce(contents, 'themeData.location?.toString(), error.message));', 'themeData.location?.toString(), failureMessage(error)), { cause: error });');
      contents = replaceOnce(contents,
        "this.logService.info('Unable to reload {0}: {1}', this.currentColorTheme.location?.toString());",
        "this.logService.error('Unable to reload {0}: {1}', this.currentColorTheme.location?.toString(), failureMessage(error));");
      contents = `import { failureMessage } from '@backyard/plugin-sdk/failures';\n` + contents;
    }
    contents = transformMcp(root, path, contents, replaceOnce);
    contents = transformSearchEditor(root, path, contents, replaceOnce);
    contents = transformSearchModel(root, path, contents, replaceOnce);
    contents = transformFind(root, path, contents, replaceOnce);
    return transformNlsCalls(upstream, path, contents, nlsMessages);
  };
}

export function buildSourcePlugin(root, transformSource, brandingRoot) {
  return {
    name: 'upstream-build-configuration',
    setup(builder) {
      builder.onResolve({ filter: /\.css\?text$/ }, async ({ path, resolveDir, kind }) => {
        const stylesheet = await builder.resolve(path.slice(0, -5), { resolveDir, kind });
        if (stylesheet.errors.length) return { errors: stylesheet.errors };
        return { path: stylesheet.path, namespace: 'session-stylesheet' };
      });
      builder.onLoad({ filter: /.*/, namespace: 'session-stylesheet' }, async ({ path }) => ({ contents: await readFile(path, 'utf8'), loader: 'text' }));
      builder.onResolve({ filter: /^\.\/codicon\.ttf$/ }, () => ({ path: join(root, 'node_modules/@vscode/codicons/dist/codicon.ttf') }));
      // 产品品牌替换只发生在资源解析阶段，保留上游图标与样式原件。
      builder.onResolve({ filter: /(^|\/)(?:code-icon|letterpress-(?:light|dark|hcLight|hcDark))\.svg$/ }, () => ({ path: join(brandingRoot, 'icon.png') }));
      builder.onLoad({ filter: /\.ts$/ }, async ({ path }) => {
        if (path.endsWith('.d.ts')) return;
        const source = await readFile(path, 'utf8');
        const contents = await transformSource(path, source);
        if (contents !== source) return { contents, loader: 'ts' };
      });
      builder.onResolve({ filter: /node_modules\// }, ({ path }) => ({ path: join(root, 'node_modules', path.split('node_modules/').at(-1)) }));
    },
  };
}
