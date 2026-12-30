import { join } from 'node:path';

export const harnessWelcomeSourcePaths = [
  'src/vs/workbench/contrib/welcomeGettingStarted/browser/gettingStarted.ts',
];

/** 用产品首页替换原分类页，保留原生 EditorPane、启动设置和指南详情。 */
export function transformHarnessWelcome(root, path, contents, replaceOnce) {
  if (path !== join(root, 'upstream', harnessWelcomeSourcePaths[0])) return contents;
  const replace = (before, after = '') => { contents = replaceOnce(contents, before, after); };
  const between = (first, next, replacement = '') => {
    const start = contents.indexOf(first);
    const end = contents.indexOf(next, start + first.length);
    if (start === -1 || end === -1) throw new Error(`无法定位欢迎页上游源码：${first} → ${next}`);
    replace(contents.slice(start, end), replacement);
  };

  between('\t\tconst header =', '\t\tthis.registerDispatchListeners();', `		const welcome = this.categoriesSlideDisposables.add(mountWelcomePage(
			this.categoriesSlide,
			$('p.showOnStartup', {}, showOnStartupCheckbox.domNode, showOnStartupLabel),
			{
				commands: this.commandService, editor: this.editorService, group: this.group, history: this.historyService,
				instantiation: this.instantiationService, notifications: this.notificationService, quickInput: this.quickInputService,
				openGuide: () => this.openWalkthroughSelector(), layout: () => this.categoriesPageScrollbar?.scanDomNode(),
			},
		));

`);
  replace('\t\t\tfooter.appendChild(telemetryNotice);\n\t\t\tlayoutAgentsWindowGraphic();', '\t\t\twelcome.footer.appendChild(telemetryNotice);\n\t\t\tthis.categoriesPageScrollbar?.scanDomNode();');
  between('\t\t} else if (!this.productService.openToWelcomeMainPage', '\n\t\tthis.setSlide(\'categories\');', '\t\t}\n');
  between('\n\tprivate buildRecentlyOpenedList(', '\n\tlayout(size: Dimension)');
  between('\t\tthis.startList.value?.layout(size);', '\t\tif (this.editorInput?.selectedStep');
  between('\n\t/**\n\t * Shows the Agents window graphic', '\n\tprivate async scrollToCategory(');
  between('\n\tprivate iconWidgetFor(', '\n\tprivate focusSideEditorGroup(');
  between('\n\tprivate getKeybindingLabel(', '\n\tprivate getKeyBinding(');
  between('\n\t\t\t\tif (this.gettingStartedCategories.length !== this.gettingStartedList.value?.itemCount)', '\n\t\t\t\tthis.selectStep(undefined);');

  between('export interface IWelcomePageStartEntry', 'type GettingStartedActionClassification');
  between('type RecentEntry', 'const REDUCED_MOTION_KEY');
  between('\t// Ensure that the these are initialized before use.', '\tprivate gettingStartedCategories');
  between('\tprivate readonly recentlyOpenedList', '\tprivate stepsSlide');
  between('\tprivate readonly categoriesSlideShown', '\n\tget editorInput');
  between('\t\tthis.recentlyOpened =', '\t\tthis._register(this.gettingStartedService.onDidChangeWalkthrough');
  between('\t\t\tconst stats = this.getWalkthroughCompletionStats(category);', '\t\t\tourStep.done = step.done;');
  between('\n\tprivate getWalkthroughCompletionStats(', '\n\toverride async setInput(');
  between("\t\t\tcase 'showMoreRecents':", "\t\t\tcase 'seeAllWalkthroughs':");
  between("\t\t\tcase 'openFolder':", "\t\t\tcase 'selectCategory':");
  between("\t\t\tcase 'selectStartEntry':", "\t\t\t// Use selectTask");
  between('\n\tprivate hideCategory(', '\n\tprivate markAllStepsComplete(');
  between('\n\tprivate getHiddenCategories(', '\n\tprivate currentMediaComponent');
  replace('\t\t\tthis.hideCategory(this.currentWalkthrough?.id);\n');
  replace('\t\t\tthis.updateCategoryProgress();\n');
  replace('\t\tthis.layoutAgentsWindowGraphic?.();\n');
  replace("\t\tthis.categoriesSlideShown.set(toEnable === 'categories', undefined);", "\t\tthis.categoriesSlide.inert = toEnable !== 'categories';");
  for (const disabled of [false, true]) {
    for (const element of ['button', 'input']) {
      replace(`\t\t\t// eslint-disable-next-line eslint-js/no-restricted-syntax\n\t\t\tthis.container.querySelector('.gettingStartedSlideCategories')!.querySelectorAll('${element}').forEach(button => button.disabled = ${disabled});\n`);
    }
  }
  replace('override clearInput() {', 'override clearInput() {\n\t\tthis.categoriesSlideDisposables.clear();');

  replace('\t\t\t\t\tthis.gettingStartedList.value?.setEntries(this.gettingStartedCategories);\n');
  replace('getActiveElement, isAncestorOfActiveElement, isHTMLElement, ');
  replace('\t\t@IContextMenuService private readonly contextMenuService: IContextMenuService,\n');
  for (const name of ['IContextMenuService', 'WelcomeSignInCard', 'AgentsWindowGraphicVariant, getWelcomePageCardSurface, WelcomeSignInStyle',
    'logLevelUpWalkthroughTrigger', 'splitRecentLabel', 'IDefaultAccountService', 'GettingStartedIndexList', 'createAgentsBanner',
    'AgentsWindowGraphic, AgentsWindowGraphicDesign', 'IChatEntitlementService', 'startEntries', 'WorkbenchStateContext', 'OpenRecentAction',
    'IWindowOpenable', 'onUnexpectedError']) {
    const line = contents.match(new RegExp(`^import \\{ ${name} \\} from .+\\n`, 'm'));
    if (!line) throw new Error(`缺少欢迎页上游导入：${name}`);
    replace(line[0]);
  }
  for (const line of ['@IChatEntitlementService private readonly chatEntitlementService: IChatEntitlementService,',
    '@IDefaultAccountService private readonly defaultAccountService: IDefaultAccountService,',
    '@IWorkspacesService private readonly workspacesService: IWorkspacesService,',
    '@ILabelService private readonly labelService: ILabelService,']) replace(`\t\t${line}\n`);
  between("import { IRecentFolder,", "import { OpenFileFolderAction,");
  replace("import { ILabelService, Verbosity } from '../../../../platform/label/common/label.js';\n");
  replace("import { autorun, derived, observableFromEvent, observableValue } from '../../../../base/common/observable.js';\n");
  replace('ContextKeyExpr, ContextKeyExpression,', 'ContextKeyExpr,');
  replace('firstSessionDateStorageKey, ITelemetryService,', 'ITelemetryService,');
  replace('hiddenEntriesConfigurationKey, parseDescription', 'parseDescription');
  replace('OpenFileFolderAction, OpenFolderAction, OpenFolderViaWorkspaceAction', 'OpenFileFolderAction, OpenFolderAction');
  replace('@ICommandService private readonly commandService: ICommandService,', `@ICommandService private readonly commandService: ICommandService,
		@IEditorService private readonly editorService: IEditorService,
		@IHistoryService private readonly historyService: IHistoryService,`);
  return `import { mountWelcomePage } from ${JSON.stringify(join(root, 'src/shell/welcomePage.js'))};
import { IEditorService } from '../../../services/editor/common/editorService.js';
import { IHistoryService } from '../../../services/history/common/history.js';
` + contents;
}
