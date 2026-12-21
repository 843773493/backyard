import { relative, resolve, sep } from 'node:path';

const commonMain = 'src/vs/workbench/workbench.common.main.ts';
const webMain = 'src/vs/workbench/workbench.web.main.ts';
const helpActions = 'src/vs/workbench/browser/actions/helpActions.ts';
const windowActions = 'src/vs/workbench/browser/actions/windowActions.ts';
const browserDialog = 'src/vs/workbench/browser/parts/dialogs/dialog.ts';
const menubarControl = 'src/vs/workbench/browser/parts/titlebar/menubarControl.ts';
const browserUpdateService = 'src/vs/workbench/services/update/browser/updateService.ts';
const updateContribution = 'src/vs/workbench/contrib/update/browser/update.ts';
const updateTitleBarEntry = 'src/vs/workbench/contrib/update/browser/updateTitleBarEntry.ts';
const updateTooltip = 'src/vs/workbench/contrib/update/browser/updateTooltip.ts';
const editorConfiguration = 'src/vs/workbench/browser/parts/editor/editorConfiguration.ts';
const issueService = 'src/vs/workbench/contrib/issue/browser/issueService.ts';
const issueReporterOverlay = 'src/vs/workbench/contrib/issue/browser/issueReporterOverlay.ts';
const issueReporterModel = 'src/vs/workbench/contrib/issue/browser/issueReporterModel.ts';
const baseIssueReporterService = 'src/vs/workbench/contrib/issue/browser/baseIssueReporterService.ts';
const startupPage = 'src/vs/workbench/contrib/welcomeGettingStarted/browser/startupPage.ts';
const gettingStarted = 'src/vs/workbench/contrib/welcomeGettingStarted/browser/gettingStarted.contribution.ts';
const gettingStartedContent = 'src/vs/workbench/contrib/welcomeGettingStarted/common/gettingStartedContent.ts';
const gettingStartedService = 'src/vs/workbench/contrib/welcomeGettingStarted/browser/gettingStartedService.ts';
const layout = 'src/vs/workbench/browser/layout.ts';
const commandsQuickAccess = 'src/vs/workbench/contrib/quickaccess/browser/commandsQuickAccess.ts';
const anythingQuickAccess = 'src/vs/workbench/contrib/search/browser/anythingQuickAccess.ts';
const quickAccess = 'src/vs/workbench/browser/quickaccess.ts';
const workbenchConfiguration = 'src/vs/workbench/browser/workbench.contribution.ts';
const editorAccessibilityHelp = 'src/vs/workbench/contrib/accessibility/browser/editorAccessibilityHelp.ts';
const standaloneStrings = 'src/vs/editor/common/standaloneStrings.ts';
const chatSessionStore = 'src/vs/workbench/contrib/chat/common/model/chatSessionStore.ts';
const releaseIdentity = "declare const __BACKYARD_RELEASE__: { version: string; commit: string; date: string };\n";

export const productSurfaceSourcePaths = [
  commonMain, webMain, helpActions, editorConfiguration, issueService, issueReporterOverlay, issueReporterModel, baseIssueReporterService,
  startupPage, gettingStarted, gettingStartedContent, gettingStartedService, layout, commandsQuickAccess, anythingQuickAccess, quickAccess,
  workbenchConfiguration, editorAccessibilityHelp, standaloneStrings, chatSessionStore, windowActions, browserDialog,
  menubarControl, browserUpdateService, updateContribution, updateTitleBarEntry, updateTooltip,
];

function removeSection(source, from, to) {
  const start = source.indexOf(from);
  const end = source.indexOf(to, start + from.length);
  if (start < 0 || end < 0) throw new Error(`上游入口边界已变化：${from} → ${to}`);
  return source.slice(0, start) + source.slice(end);
}

export function transformProductSurfaces(upstream, path, source, replaceOnce) {
  switch (relative(upstream, path).split(sep).join('/')) {
    case commonMain:
      // 连接目标和端口转发由 Gateway 管理。
      for (const name of [
        'remote/browser/remote.contribution',
        'welcomeAgentSessions/browser/agentSessionsWelcome.contribution',
        'welcomeOnboarding/browser/welcomeOnboarding.contribution',
        'chat/browser/onboarding/modelPickerTryout.contribution',
        'chat/browser/onboarding/chatInputSpotlightTour',
      ]) source = replaceOnce(source, `import './contrib/${name}.js';\n`, '');
      return source;
    case webMain:
      return replaceOnce(source, "import './contrib/remote/browser/remoteStartEntry.contribution.js';\n", '');
    case helpActions: {
      source = removeSection(source, 'class AskVSCodeCopilot extends Action2 {', '// --- Actions Registration');
      source = replaceOnce(source, 'registerAction2(AskVSCodeCopilot);\n', '');
      source = replaceOnce(source, 'registerAction2, MenuRegistry }', 'registerAction2 }');
      return replaceOnce(source, "import { ContextKeyExpr } from '../../../platform/contextkey/common/contextkey.js';\n", '');
    }
    case windowActions:
      source = replaceOnce(source, `localize2('about', "About")`,
        `localize2('backyardAbout', "About {0}", __BACKYARD_PRODUCT__.nameLong)`);
      return 'declare const __BACKYARD_PRODUCT__: { nameLong: string };\n' +
        replaceOnce(source, `key: 'miAbout', comment: ['&& denotes a mnemonic'] }, "&&About")`,
          `key: 'miBackyardAbout', comment: ['&& denotes a mnemonic'] }, "&&About {0}", __BACKYARD_PRODUCT__.nameLong)`);
    case menubarControl: {
      const service = JSON.stringify(resolve(upstream, '../src/host/code-oss/installedUpdates.js'));
      source = replaceOnce(source, 'if (!isMacintosh && !isWeb) {', 'if (!isMacintosh && (!isWeb || hasInstalledUpdates())) {');
      source = replaceOnce(source, `label: localize({ key: 'download now', comment: ['&& denotes a mnemonic'] }, "D&&ownload Update")`,
        `label: hasInstalledUpdates() ? localize('backyardUpdate', "Update") : localize({ key: 'download now', comment: ['&& denotes a mnemonic'] }, "D&&ownload Update")`);
      source = replaceOnce(source, `label: localize('installingUpdate', "Installing Update...")`,
        `label: hasInstalledUpdates() ? localize('backyardPreparingUpdate', "Preparing Update…") : localize('installingUpdate', "Installing Update...")`);
      source = replaceOnce(source, `label: localize({ key: 'restartToUpdate', comment: ['&& denotes a mnemonic'] }, "Restart to &&Update")`,
        `label: hasInstalledUpdates() ? localize('backyardRestartNow', "Restart Now") : localize({ key: 'restartToUpdate', comment: ['&& denotes a mnemonic'] }, "Restart to &&Update")`);
      source = replaceOnce(source, 'target.push(updateAction);\n\t\t\t\t\t\ttarget.push(new Separator());', `target.push(updateAction);
        if (hasInstalledUpdates() && (this.updateService.state.type === StateType.Downloading || this.updateService.state.type === StateType.CheckingForUpdates)) {
          target.push(toAction({ id: 'backyard.update.cancel', label: localize('backyardCancelUpdate', "Cancel Update"),
            run: () => this.commandService.executeCommand('backyard.update.cancel') }));
        }
        target.push(new Separator());`);
      return `import { hasInstalledUpdates } from ${service};\n` + source;
    }
    case browserUpdateService: {
      const service = JSON.stringify(resolve(upstream, '../src/host/code-oss/installedUpdates.js'));
      source = replaceOnce(source, 'registerSingleton(IUpdateService, BrowserUpdateService, InstantiationType.Eager);',
        `if (hasInstalledUpdates()) {
          registerSingleton(IUpdateService, InstalledUpdateService, InstantiationType.Eager);
        } else {
          registerSingleton(IUpdateService, BrowserUpdateService, InstantiationType.Eager);
        }`);
      return `import { hasInstalledUpdates, InstalledUpdateService } from ${service};\n` + source;
    }
    case updateTitleBarEntry: {
      const service = JSON.stringify(resolve(upstream, '../src/host/code-oss/installedUpdates.js'));
      source = replaceOnce(source, 'if (isWeb) {\n\t\t\treturn; // Electron only',
        'if (isWeb && !hasInstalledUpdates()) {\n\t\t\treturn;');
      source = replaceOnce(source, 'if (!ACTIONABLE_STATES.includes(this.state.type) && !DETAILED_STATES.includes(this.state.type)) {',
        'if (!installedUpdateDetails(this.state)?.backgroundError && !DETAILED_STATES.includes(this.state.type)) {');
      source = replaceOnce(source, 'if (this.tooltipVisible || !await this.hostService.hadLastFocus()) {',
        `const onlySync = this.tooltipVisible || !await this.hostService.hadLastFocus();
        const backgroundError = installedUpdateDetails(this.state)?.backgroundError === true;
        if (onlySync) {`);
      source = replaceOnce(source, 'this.context.set(this.tooltipVisible || ACTIONABLE_STATES.includes(this.state.type));',
        'this.context.set(this.tooltipVisible || backgroundError || (hasInstalledUpdates() ? DETAILED_STATES : ACTIONABLE_STATES).includes(this.state.type));');
      source = replaceOnce(source, 'showTooltip = !!this.state.error;',
        'context = backgroundError;\n\t\t\t\tshowTooltip = !!this.state.error && !backgroundError;');
      source = replaceOnce(source, 'private async runAction() {\n\t\tlet commandId:',
        'private async runAction() {\n\t\tif (hasInstalledUpdates()) {\n\t\t\tthis.showTooltip(true);\n\t\t\treturn;\n\t\t}\n\t\tlet commandId:');
      source = replaceOnce(source, 'case StateType.Downloading:\n\t\t\tcase StateType.Updating:',
        `case StateType.CheckingForUpdates:
        context = hasInstalledUpdates();
        break;
      case StateType.Downloading:
      case StateType.Updating:`);
      source = replaceOnce(source, `label.textContent = localize('updateIndicator.installing', "Installing...");`,
        `label.textContent = hasInstalledUpdates() ? localize('backyardPreparingUpdate', "Preparing Update…") : localize('updateIndicator.installing', "Installing...");`);
      return `import { hasInstalledUpdates, installedUpdateDetails } from ${service};\n` + source;
    }
    case updateContribution: {
      const service = JSON.stringify(resolve(upstream, '../src/host/code-oss/installedUpdates.js'));
      for (const [original, installed] of [
        [`nls.localize('download update_1', "Download Update (1)")`, `nls.localize('backyardUpdate', "Update")`],
        [`nls.localize('installingUpdate', "Installing Update...")`, `nls.localize('backyardPreparingUpdate', "Preparing Update…")`],
        [`nls.localize('restartToUpdate', "Restart to Update (1)")`, `nls.localize('backyardRestartNow', "Restart Now")`],
      ]) source = replaceOnce(source, `title: ${original}`, `title: hasInstalledUpdates() ? ${installed} : ${original}`);
      return `import { hasInstalledUpdates } from ${service};\n` + source;
    }
    case updateTooltip: {
      const service = JSON.stringify(resolve(upstream, '../src/host/code-oss/installedUpdates.js'));
      source = replaceOnce(source, 'const productVersion = this.productService.version;',
        'const product = hasInstalledUpdates() ? __BACKYARD_RELEASE__ : this.productService;\n\t\tconst productVersion = product.version;');
      source = replaceOnce(source, 'const currentCommitId = this.productService.commit?.substring(0, 7);',
        'const currentCommitId = product.commit?.substring(0, 7);');
      source = replaceOnce(source, '${productVersion} (${this.productService.commit})', '${productVersion} (${product.commit})');
      source = replaceOnce(source,
        `this.renderMessage(localize('updateTooltip.checkingPleaseWait', "Checking for updates, please wait..."));`,
        `this.renderMessage(localize('updateTooltip.checkingPleaseWait', "Checking for updates, please wait..."));
        if (hasInstalledUpdates()) this.renderActionButton(localize('backyardCancelUpdate', "Cancel Update"), 'backyard.update.cancel');`);
      source = replaceOnce(source, 'private renderAvailableForDownload({ update }: AvailableForDownload) {',
        `private renderAvailableForDownload(state: AvailableForDownload) {
        const { update } = state;`);
      source = replaceOnce(source, `this.renderActionButton(localize('updateTooltip.downloadButton', "Download"), 'update.downloadNow');`,
        `const budget = installedUpdateDetails(state)?.downloadBudget;
        if (budget !== undefined) this.renderMessage(localize('backyardUpdateBudget', "Download up to {0}.", formatBytes(budget)));
        this.renderActionButton(hasInstalledUpdates() ? localize('backyardUpdate', "Update") : localize('updateTooltip.downloadButton', "Download"), 'update.downloadNow');`);
      source = replaceOnce(source, 'const { downloadedBytes, totalBytes } = state;', `const { downloadedBytes, totalBytes } = state;
        const preparation = installedUpdateDetails(state);
        if (preparation) this.renderActionButton(localize('backyardCancelUpdate', "Cancel Update"), 'backyard.update.cancel');`);
      source = replaceOnce(source, `this.progressSizeNode.textContent = \`\${formatBytes(downloadedBytes)} / \${formatBytes(totalBytes)}\`;`,
        `this.progressSizeNode.textContent = preparation?.reused
          ? localize('backyardUpdateTransfer', "{0} / {1} downloaded · {2} reused", formatBytes(downloadedBytes), formatBytes(totalBytes), formatBytes(preparation.reused))
          : \`\${formatBytes(downloadedBytes)} / \${formatBytes(totalBytes)}\`;`);
      source = replaceOnce(source, 'private renderUpdating({ update, currentProgress, maxProgress }: Updating) {',
        `private renderUpdating(state: Updating) {
        const { update, currentProgress, maxProgress } = state;
        if (installedUpdateDetails(state)?.preparing) {
          this.renderTitleAndInfo(localize('backyardPreparingUpdate', "Preparing Update…"), update);
          this.renderMessage(localize('backyardPreparingDetail', "Verifying and preparing the update. You can continue working."));
          return;
        }`);
      source = replaceOnce(source, 'private renderReady({ update }: Ready) {',
        `private renderReady(state: Ready) {
        const { update } = state;
        if (hasInstalledUpdates()) {
          this.renderTitleAndInfo(localize('backyardUpdateReady', "Update Ready"), update);
          const error = installedUpdateDetails(state)?.error;
          if (error) this.renderMessage(error, Codicon.warning);
          this.renderActionButton(localize('backyardRestartNow', "Restart Now"), 'update.restart');
          return;
        }`);
      return releaseIdentity + `import { hasInstalledUpdates, installedUpdateDetails } from ${service};\n` + source;
    }
    case browserDialog: {
      // 原弹窗只展示本产品的构建身份；扩展宿主的上游 API 版本不变。
      source = replaceOnce(source, "import { fromNow } from '../../../../base/common/date.js';\n", '');
      const entry = 'export function createBrowserAboutDialogDetails(';
      const start = source.indexOf(entry);
      const end = source.indexOf('\n}', start);
      if (start < 0 || end < start) throw new Error('上游 About 函数边界已变化');
      return replaceOnce(source, source.slice(start, end + 2),
        `${releaseIdentity}declare const __BACKYARD_PRODUCT__: Pick<IProductService, 'nameLong'>;
${entry}_productService: IProductService): { title: string; details: string; detailsToCopy: string } {
  const title = __BACKYARD_PRODUCT__.nameLong;
  const { version, commit, date } = __BACKYARD_RELEASE__;
  const userAgent = navigator.userAgent;
  const electron = userAgent.match(/\\bElectron\\/([^\\s]+)/)?.[1];
  const client = electron
    ? localize('backyardDesktopClient', "Desktop (Electron {0})", electron)
    : localize('backyardWebClient', "Web");
  const details = localize('backyardAboutDetails',
    "Version: {0}\\nCommit: {1}\\nCommit date: {2}\\nClient: {3}", version, commit, date, client);
  return { title, details, detailsToCopy: [title, details, 'User Agent: ' + userAgent].join('\\n') };
}`);
    }
    case editorConfiguration:
      source = replaceOnce(source, "\t\t'mainThreadWebview-simpleBrowser.view',\n", '');
      return replaceOnce(source, `		{
			id: 'mainThreadWebview-simpleBrowser.view',
			label: localize('simpleBrowser', "Simple Browser"),
			priority: toRegisteredEditorPriorityInfo(RegisteredEditorPriority.builtin)
		},
`, '');
    case issueService:
      source = replaceOnce(source, 'Version: ${this.productService.version}', 'Version: ${__BACKYARD_RELEASE__.version}');
      return releaseIdentity + replaceOnce(source, "Commit: ${this.productService.commit ?? 'unknown'}", 'Commit: ${__BACKYARD_RELEASE__.commit}');
    case issueReporterOverlay:
      source = replaceOnce(source, "\t\t\t{ label: localize('agentsWindow', \"Agents Window\"), value: IssueSource.AgentsWindow },\n", '');
      source = replaceOnce(source, "\t\t\t{ label: localize('marketplace', \"Extensions Marketplace\"), value: IssueSource.Marketplace },\n", '');
      source = replaceOnce(source, "this.addDiagRow(sysTable, 'VS Code', modelData.versionInfo.vscodeVersion)",
        "this.addDiagRow(sysTable, 'Product version', modelData.versionInfo.vscodeVersion)");
      source = replaceOnce(source, "['VS Code Version', modelData.versionInfo.vscodeVersion]", "['Product version', modelData.versionInfo.vscodeVersion]");
      return releaseIdentity + replaceOnce(source, "['VS Code Version', modelData.versionInfo?.vscodeVersion ?? product.version]",
        "['Product version', modelData.versionInfo?.vscodeVersion ?? __BACKYARD_RELEASE__.version]");
    case issueReporterModel:
      return replaceOnce(source, 'VS Code version: ${this._data.versionInfo', 'Product version: ${this._data.versionInfo');
    case baseIssueReporterService:
      source = replaceOnce(source, "${!!product.darwinUniversalAssetId ? `${product.version} (Universal)` : product.version} (${product.commit || 'Commit unknown'}, ${product.date || 'Date unknown'})",
        '${__BACKYARD_RELEASE__.version} (${__BACKYARD_RELEASE__.commit}, ${__BACKYARD_RELEASE__.date})');
      return releaseIdentity + replaceOnce(source, 'this.makeOption(IssueSource.VSCode, localize(\'vscode\', "Visual Studio Code"), false)',
        'this.makeOption(IssueSource.VSCode, this.product.nameLong, false)');
    case startupPage: {
      for (const line of [
        "import { isWeb } from '../../../../base/common/platform.js';",
        "import { IOnboardingService } from '../../welcomeOnboarding/common/onboardingService.js';",
        "import { ONBOARDING_STORAGE_KEY } from '../../welcomeOnboarding/common/onboardingTypes.js';",
        "import { IChatEntitlementService } from '../../../services/chat/common/chatEntitlementService.js';",
        '\t\t@IOnboardingService private readonly onboardingService: IOnboardingService,',
        '\t\t@IChatEntitlementService private readonly chatEntitlementService: IChatEntitlementService,',
        '\t\tthis.tryShowOnboarding();',
      ]) source = replaceOnce(source, line + '\n', '');
      return removeSection(source, '\n\tprivate tryShowOnboarding(): void {', '\n}\n\nfunction isStartupPageEnabled(');
    }
    case gettingStarted: {
      for (const line of [
        "import { IConfigurationService } from '../../../../platform/configuration/common/configuration.js';",
        "import { AgentSessionsWelcomePage } from '../../welcomeAgentSessions/browser/agentSessionsWelcome.js';",
        "import { IChatEntitlementService } from '../../../services/chat/common/chatEntitlementService.js';",
        '\t\tconst configurationService = accessor.get(IConfigurationService);',
        '\t\tconst chatEntitlementService = accessor.get(IChatEntitlementService);',
      ]) source = replaceOnce(source, line + '\n', '');
      const oldWelcome = '\t\t// If no specific walkthrough is requested and agent sessions welcome is preferred';
      const start = source.indexOf('\t\t\tif (walkthroughID) {', source.indexOf(oldWelcome));
      const end = source.indexOf('\n\t\t}\n\t}\n});', start);
      if (start < 0 || end < 0) throw new Error('上游欢迎页命令边界已变化');
      const openWelcome = source.slice(start, end).replace(/^\t/gm, '');
      source = removeSection(source, oldWelcome, '\n\t}\n});');
      source = replaceOnce(source, 'const activeEditor = editorService.activeEditor;\n', 'const activeEditor = editorService.activeEditor;\n\n' + openWelcome);
      source = replaceOnce(source, ", 'agentSessionsWelcomePage'", '');
      source = removeSection(source, "\t\t\t\tlocalize({ comment: ['This is the description for a setting. Values surrounded by single quotes are not to be translated.'], key: 'workbench.startupEditor.agentSessionsWelcomePage'", '\t\t\t],');
      return removeSection(source, "\t\t'workbench.welcomePage.experimentalOnboarding': {", '\n\t}\n});');
    }
    case gettingStartedContent:
      source = removeSection(source, 'export type BuiltinGettingStartedStartEntry = {', 'type GettingStartedWalkthroughContent =');
      return removeSection(source, 'type GettingStartedStartEntryContent =', 'const Button =');
    case gettingStartedService:
      source = replaceOnce(source, "\t\tconst startupEditor = this.configurationService.getValue<string>('workbench.startupEditor');\n", '');
      return replaceOnce(source, " && startupEditor !== 'agentSessionsWelcomePage'", '');
    case layout:
      source = removeSection(source, "\t\t\tconst startupEditor = this.configurationService.getValue<'none'", '\t\t\t} else if (');
      source = replaceOnce(source, "\t\t\t} else if (\n\t\t\t\tdefaultAuxiliaryBarVisibility", "\t\t\tif (\n\t\t\t\tdefaultAuxiliaryBarVisibility");
      return removeSection(source, '\tprivate applyAuxiliaryBarHiddenOverride(', '\tsave(workspace: boolean, global: boolean)');
    case commandsQuickAccess: {
      for (const line of [
        "import { CHAT_OPEN_ACTION_ID } from '../../chat/browser/actions/chatActions.js';",
        "import { ASK_QUICK_QUESTION_ACTION_ID } from '../../chat/browser/actions/chatQuickInputActions.js';",
        "import { IChatAgentService } from '../../chat/common/participants/chatAgents.js';",
        "import { ChatAgentLocation } from '../../chat/common/constants.js';",
        '\t\t@IChatAgentService private readonly chatAgentService: IChatAgentService,',
        '\t\t\tshowAskInChat: commandPaletteConfig.showAskInChat,',
      ]) source = replaceOnce(source, line + '\n', '');
      source = replaceOnce(source, '// Ignore and continue to add "Ask in Chat" option', '// 相关命令查询失败时保留已有候选。');
      return removeSection(source, '\t\t// If enabled in settings, add "Ask in Chat" option', '\t\treturn additionalPicks;');
    }
    case anythingQuickAccess: {
      source = replaceOnce(source, "import { ASK_QUICK_QUESTION_ACTION_ID } from '../../chat/browser/actions/chatQuickInputActions.js';\n", '');
      source = replaceOnce(source, 'IChatWidgetService, IQuickChatService', 'IChatWidgetService');
      source = replaceOnce(source, '\t\t@IQuickChatService private readonly quickChatService: IQuickChatService,\n', '');
      return removeSection(source, '\t\t// TODO: There has to be a better place for this,', '\t\treturn providers.sort(');
    }
    case quickAccess:
      source = replaceOnce(source, '\t\t\treadonly showAskInChat: boolean;\n', '');
      return replaceOnce(source, "\t\t\t\treadonly askChatLocation: 'quickChat' | 'chatView';\n", '');
    case workbenchConfiguration:
      return removeSection(source, "\t\t\t'workbench.commandPalette.experimental.askChatLocation': {",
        "\t\t\t'workbench.commandPalette.experimental.enableNaturalLanguageSearch': {");
    case editorAccessibilityHelp:
      return replaceOnce(source, "return [AccessibilityHelpNLS.quickChat, AccessibilityHelpNLS.startInlineChat].join('\\n');",
        'return AccessibilityHelpNLS.startInlineChat;');
    case standaloneStrings:
      return removeSection(source, '\texport const quickChat =', '\texport const startInlineChat =');
    case chatSessionStore:
      source = replaceOnce(source, "import { IOpenerService } from '../../../../../platform/opener/common/opener.js';",
        "import { ICommandService } from '../../../../../platform/commands/common/commands.js';");
      source = replaceOnce(source, '@IOpenerService private readonly openerService: IOpenerService,',
        '@ICommandService private readonly commandService: ICommandService,');
      source = replaceOnce(source, 'Please report this issue to the VS Code team', 'Please report this issue');
      return replaceOnce(source, "this.openerService.open('https://github.com/microsoft/vscode/issues/new?template=bug_report.md')",
        "this.commandService.executeCommand('workbench.action.openIssueReporter')");
    default:
      return source;
  }
}
