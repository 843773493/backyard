import { join } from 'node:path';
import { pruneUnusedImportsAndConstants } from '../extensions/extensionManagementTransform.mjs';

const paths = {
  host: 'src/vs/workbench/services/host/browser/browserHostService.ts',
  environment: 'src/vs/workbench/services/environment/browser/environmentService.ts',
  fileCommands: 'src/vs/workbench/contrib/files/browser/fileCommands.ts',
  editing: 'src/vs/workbench/services/workspaces/browser/workspaceEditingService.ts',
  workspaces: 'src/vs/workbench/services/workspaces/browser/workspacesService.ts',
  commands: 'src/vs/workbench/browser/actions/workspaceCommands.ts',
  actions: 'src/vs/workbench/browser/actions/workspaceActions.ts',
  layout: 'src/vs/workbench/browser/layout.ts',
  watermark: 'src/vs/workbench/browser/parts/editor/editorGroupWatermark.ts',
  preferences: 'src/vs/workbench/services/preferences/browser/preferencesService.ts',
};
export const nativeWorkspaceSourcePaths = Object.values(paths);

function replaceBetween(source, first, next, replacement = '') {
  const start = source.indexOf(first);
  const end = source.indexOf(next, start + first.length);
  if (start === -1 || end === -1) throw new Error(`缺少固定上游的原生项目边界：${first}`);
  if (start !== source.lastIndexOf(first)) throw new Error(`原生项目锚点必须恰好一次：${first}`);
  return source.slice(0, start) + replacement + source.slice(end);
}

export function transformNativeWorkspace(root, path, contents, replaceOnce) {
  const source = kind => path === join(root, 'upstream', paths[kind]);
  const binding = JSON.stringify(join(root, 'src/host/code-oss/workspace.js'));
  const windowFile = JSON.stringify(join(root, 'src/host/code-oss/windowFile.js'));
  const windowFileResources = {
    mergeFile1: 'editors[0].resource', mergeFile2: 'editors[1].resource', mergeFileBase: 'editors[2].resource',
    mergeFileResult: 'editors[3].resource', diffFileSecondary: 'editors[0].resource', diffFilePrimary: 'editors[1].resource',
    openFile: 'openable.fileUri',
  };
  if (source('environment')) {
    contents = replaceOnce(contents, 'fileUri: fileUri.with({ path: pathColumnAware.path }),',
      "fileUri: restoreWindowFile(this.payload, 'openFile', fileUri.with({ path: pathColumnAware.path })),");
    contents = replaceOnce(contents, 'return [{ fileUri }];',
      "return [{ fileUri: restoreWindowFile(this.payload, 'openFile', fileUri) }];");
    for (const key of Object.keys(windowFileResources)) {
      if (key === 'openFile') continue;
      const variable = key.replace(/^diffFile/, 'fileToDiff').replace(/^mergeFile/, 'fileToMerge');
      contents = replaceOnce(contents, `URI.parse(${variable})`, `restoreWindowFile(this.payload, '${key}', URI.parse(${variable}))`);
    }
    return `import { restoreWindowFile } from ${windowFile};\n` + contents;
  }
  if (source('fileCommands')) {
    return replaceOnce(contents, 'hostService.openWindow(toOpen, options);', 'return hostService.openWindow(toOpen, options);');
  }
  if (source('layout')) {
    // 空窗口仍有主侧栏业务导航；已有显隐状态继续由布局服务恢复。
    return replaceOnce(contents, 'LayoutStateKeys.SIDEBAR_HIDDEN.defaultValue = workbenchState === WorkbenchState.EMPTY || auxiliaryBarForceMaximized === true;',
      'LayoutStateKeys.SIDEBAR_HIDDEN.defaultValue = auxiliaryBarForceMaximized === true;');
  }
  if (source('watermark')) {
    contents = replaceOnce(contents, "\t...(isMacintosh && !isWeb ? [openFileOrFolder] : [openFile, openFolder]),", '\topenFile,');
    return pruneUnusedImportsAndConstants(path, contents);
  }
  if (source('host')) {
    for (const [key, resource] of Object.entries(windowFileResources)) {
      contents = replaceOnce(contents, `environment.set('${key}', ${resource}.toString());`,
        `setWindowFile(environment, '${key}', ${resource});`);
    }
    contents = `import { setWindowFile } from ${windowFile};\n` + contents;
    contents = replaceBetween(contents, '\t\tconst payload = this.preservePayload(false', '\t\t// Handle Files', `\t\tconst fileOpenables = toOpen.filter(isFileToOpen);
		if (fileOpenables.length !== toOpen.length) rejectNativeProject();
		for (const file of fileOpenables) file.label ||= this.labelService.getUriLabel(file.fileUri, { appendWorkspaceSuffix: true });

`);
    // 私有打开入口仅剩空窗，在启动回调前不执行项目或根目录操作。
    contents = replaceBetween(contents, '\t\t// When we are in a temporary workspace', '\t\t// We know that', '\t\tif (workspace) rejectNativeProject();\n\n');
    contents = replaceBetween(contents, '\tprivate getRecentLabel(', '\tprivate shouldReuse(');
    contents = replaceBetween(contents, '\t\t\t\tmessage: workspace ?', '\t\t\t\tcustom:', '\t\t\t\tmessage: localize(\'unableToOpenExternal\', "The browser blocked opening a new tab or window. Press \'Retry\' to try again."),\n');
  } else if (source('editing')) {
    contents = replaceBetween(contents, 'export class BrowserWorkspaceEditingService', 'registerSingleton(', '');
    contents = replaceOnce(contents, 'IWorkspaceEditingService, BrowserWorkspaceEditingService,', 'IWorkspaceEditingService, EmptyWindowWorkspaceEditingService,');
    contents = `import { EmptyWindowWorkspaceEditingService } from ${binding};\n` + contents;
  } else if (source('workspaces')) {
    contents = replaceBetween(contents, '\t\t// Opening a workspace should push it as most', '\t\tthis.registerListeners();');
    contents = replaceBetween(contents, '\n\t\t// Workspace\n', '\tasync getRecentlyOpened()', '\n\t}\n\n');
    contents = replaceBetween(contents, '\tasync getRecentlyOpened()', '\tasync removeRecentlyOpened', `
	async getRecentlyOpened(): Promise<IRecentlyOpened> {
		return { workspaces: [], files: this.readRecentlyOpened().files };
	}

	private readRecentlyOpened(): IRecentlyOpened {
		const raw = this.storageService.get(BrowserWorkspacesService.RECENTLY_OPENED_KEY, StorageScope.APPLICATION);
		return raw ? restoreRecentlyOpened(JSON.parse(raw), this.logService) : { workspaces: [], files: [] };
	}

	async addRecentlyOpened(recents: IRecent[]): Promise<void> {
		const files = recents.filter(isRecentFile);
		if (files.length !== recents.length) rejectNativeProject();
		const recentlyOpened = this.readRecentlyOpened();
		for (const recent of files) {
			this.doRemoveRecentlyOpened(recentlyOpened, [recent.fileUri]);
			recentlyOpened.files.unshift(recent);
		}
		return this.saveRecentlyOpened(recentlyOpened);
	}

`);
    contents = replaceOnce(contents, 'const recentlyOpened = await this.getRecentlyOpened();', 'const recentlyOpened = this.readRecentlyOpened();');
    contents = replaceBetween(contents, '\tasync enterWorkspace(', '\tasync getWorkspaceIdentifier(', `
	async enterWorkspace(): Promise<never> { return rejectNativeProject(); }
	async createUntitledWorkspace(): Promise<never> { return rejectNativeProject(); }
	async deleteUntitledWorkspace(): Promise<never> { return rejectNativeProject(); }

`);
    for (const field of ['IWorkspaceContextService', 'IFileService', 'IWorkbenchEnvironmentService', 'IUriIdentityService']) {
      const line = contents.match(new RegExp(`^\\s*@${field} private readonly [^\\n]+\\n`, 'm'));
      if (!line) throw new Error(`缺少固定上游的项目服务依赖：${field}`);
      contents = replaceOnce(contents, line[0], '\n');
    }
  } else if (source('commands')) {
    contents = replaceBetween(contents, "CommandsRegistry.registerCommand({\n\tid: 'workbench.action.files.openFileFolderInNewWindow'", "CommandsRegistry.registerCommand({\n\tid: 'workbench.action.files.openFileInNewWindow'");
    contents = replaceBetween(contents, "CommandsRegistry.registerCommand({\n\tid: 'workbench.action.openWorkspaceInNewWindow'", 'CommandsRegistry.registerCommand(PICK_WORKSPACE_FOLDER_COMMAND_ID', `
for (const command of ['_files.pickFolderAndOpen', 'workbench.action.files.openFolderInNewWindow',
	'workbench.action.openWorkspaceInNewWindow', ADD_ROOT_FOLDER_COMMAND_ID, SET_ROOT_FOLDER_COMMAND_ID, 'vscode.openFolder']) {
	CommandsRegistry.registerCommand(command, rejectNativeProject);
}
CommandsRegistry.registerCommand('workbench.action.files.openFileFolderInNewWindow', accessor =>
	accessor.get(IFileDialogService).pickFileAndOpen({ forceNewWindow: true }));

`);
    contents = replaceBetween(contents, 'interface IOpenFolderAPICommandOptions', 'interface INewWindowAPICommandOptions');
  } else if (source('preferences')) {
    contents = replaceOnce(contents, '\t\t@INotificationService private readonly notificationService: INotificationService,\n', '');
    contents = replaceBetween(contents, '\topenWorkspaceSettings(options:', '\tasync openGlobalKeybindingSettings', `
	async openWorkspaceSettings(): Promise<never> { return rejectNativeProject(); }
	async openFolderSettings(): Promise<never> { return rejectNativeProject(); }
	async openLayoutSettings(): Promise<never> { return rejectNativeProject(); }

`);
  } else if (source('actions')) {
    contents = replaceBetween(contents, '// --- Actions Registration', '// --- Menu Registration', `registerAction2(OpenFileAction);
for (const action of [AddRootFolderAction, RemoveRootFolderAction, OpenFolderAction, OpenFolderViaWorkspaceAction,
	OpenWorkspaceAction, OpenWorkspaceConfigFileAction, CloseWorkspaceAction, SaveWorkspaceAsAction, DuplicateWorkspaceInNewWindowAction]) {
	CommandsRegistry.registerCommand(action.ID, rejectNativeProject);
}
CommandsRegistry.registerCommand(OpenFileFolderAction.ID, accessor =>
	accessor.get(IFileDialogService).pickFileAndOpen({ forceNewWindow: false }));

`);
    const nextMenu = '\nMenuRegistry.appendMenuItem(MenuId.MenubarFileMenu, {\n\tgroup: \'2_open\',\n\tcommand: {\n\t\tid: OpenFolderAction.ID,';
    if (!contents.includes(nextMenu)) throw new Error('缺少固定上游的项目菜单边界');
    contents = contents.slice(0, contents.indexOf(nextMenu)).replaceAll('IsMacNativeContext.toNegated()', 'undefined');
    contents = replaceOnce(contents, 'import { ICommandService }', 'import { CommandsRegistry, ICommandService }');
  } else return contents;
  if (!source('editing')) contents = `import { rejectNativeProject } from ${binding};\n` + contents;
  return pruneUnusedImportsAndConstants(path, contents);
}
