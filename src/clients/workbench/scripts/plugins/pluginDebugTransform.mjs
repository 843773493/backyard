import { join } from 'node:path';

export const pluginDebugSourcePaths = [
  'src/vs/workbench/contrib/debug/common/debug.ts',
  'src/vs/workbench/contrib/debug/common/debugger.ts',
  'src/vs/workbench/contrib/debug/common/debugTelemetry.ts',
  'src/vs/workbench/contrib/debug/common/nullDebugService.ts',
  'src/vs/workbench/contrib/debug/browser/debugAdapterManager.ts',
  'src/vs/workbench/contrib/debug/browser/debugService.ts',
  'src/vs/workbench/contrib/debug/browser/debugProgress.ts',
  'src/vs/workbench/contrib/debug/browser/breakpointEditorContribution.ts',
  'src/vs/workbench/contrib/debug/browser/breakpointsView.ts',
  'src/vs/workbench/contrib/debug/browser/debugSession.ts',
  'src/vs/workbench/contrib/debug/browser/debugConfigurationManager.ts',
  'src/vs/workbench/contrib/debug/common/debugStorage.ts',
  'src/vs/workbench/contrib/debug/browser/debugEditorActions.ts',
  'src/vs/workbench/contrib/debug/browser/debugViewlet.ts',
  'src/vs/workbench/contrib/debug/browser/debug.contribution.ts',
  'src/vs/workbench/contrib/debug/browser/breakpointWidget.ts',
  'src/vs/workbench/contrib/debug/browser/debugCommands.ts',
];

function replaceSection(source, start, end, replacement, replaceOnce) {
  const first = source.indexOf(start);
  const last = source.indexOf(end, first + start.length);
  if (first < 0 || last < 0) throw new Error(`上游调试转换缺少区段：${start} → ${end}`);
  return replaceOnce(source, source.slice(first, last), replacement);
}

/** 自有调试声明直接进入原 registry；不伪造 VSIX 描述，不合并不同目标的 schema。 */
export function transformPluginDebug(root, path, source, replaceOnce) {
  const index = pluginDebugSourcePaths.findIndex(relative => path === join(root, 'upstream', relative));
  if (index < 0) return source;
  let contents = source;
  if (index === 0) {
    contents = replaceOnce(contents, '// internals\n\t__configurationTarget?',
      '// internals\n\tpluginDebuggerRegistration?: string;\n\t__configurationTarget?');
    contents = replaceOnce(contents, 'getDebuggerLabel(type: string)', 'getDebuggerLabel(type: string, config?: IConfig)');
    contents = replaceOnce(contents, 'getDebugger(type: string)', 'getDebugger(type: string, config?: IConfig)');
    contents = replaceOnce(contents, 'getEnabledDebugger(type: string)', 'getEnabledDebugger(type: string, config?: IConfig)');
    contents = replaceOnce(contents, 'registerDebugAdapterFactory(debugTypes:',
      'registerPluginDebugger(registrationId: string, contribution: IDebuggerContribution, factory: IDebugAdapterFactory): IDisposable;\n\tregisterDebugAdapterFactory(debugTypes:');
  } else if (index === 1) {
    contents = replaceOnce(contents, 'extensionDescription: IExtensionDescription,', 'extensionDescription: IExtensionDescription | undefined,');
    contents = replaceOnce(contents, 'this.merge(dbgContribution, extensionDescription);',
      'if (extensionDescription) this.merge(dbgContribution, extensionDescription);\n\t\telse this.debuggerContribution = dbgContribution;');
    contents = replaceOnce(contents, "await this.adapterManager.activateDebuggers('onDebugAdapterProtocolTracker', this.type);",
      "if (!session.configuration.pluginDebuggerRegistration) await this.adapterManager.activateDebuggers('onDebugAdapterProtocolTracker', this.type);");
    contents = replaceOnce(contents, 'return await this.configurationResolverService.resolveWithInteractionReplace(',
      'if (config.pluginDebuggerRegistration) return substitutedConfig;\n\t\treturn await this.configurationResolverService.resolveWithInteractionReplace(');
    contents = replaceOnce(contents, 'getMainExtensionDescriptor(): IExtensionDescription {', 'getMainExtensionDescriptor(): IExtensionDescription | undefined {');
    contents = replaceOnce(contents, 'if (!aiKey) {', 'if (!aiKey || !this.getMainExtensionDescriptor()) {');
    contents = replaceOnce(contents, 'this.getMainExtensionDescriptor().publisher', 'this.getMainExtensionDescriptor()!.publisher');
  } else if (index === 2) {
    contents = replaceOnce(contents, 'const extension = dbgr.getMainExtensionDescriptor();',
      'const extension = dbgr.getMainExtensionDescriptor();\n\t\tif (!extension) return;');
  } else if (index === 3) {
    contents = replaceOnce(contents, 'registerDebugAdapterFactory() {', 'registerPluginDebugger() { return Disposable.None; },\n\tregisterDebugAdapterFactory() {');
  } else if (index === 4) {
    contents = replaceOnce(contents, 'IDebugSession, IGuessedDebugger,', 'IDebugSession, IDebuggerContribution, IGuessedDebugger,');
    contents = replaceOnce(contents, 'private debuggers: Debugger[];',
      'private debuggers: Debugger[];\n\tprivate readonly pluginDebuggers = new Map<string, { debugger: Debugger; references: number }>();');
    contents = replaceOnce(contents, 'Disposable, IDisposable }', 'Disposable, IDisposable, toDisposable }');
    contents = replaceOnce(contents, '\n\tregisterDebugAdapterFactory(', `
  registerPluginDebugger(registrationId: string, contribution: IDebuggerContribution, factory: IDebugAdapterFactory): IDisposable {
    const currentFactory = this.debugAdapterFactories.get(contribution.type);
    if (currentFactory && currentFactory !== factory) throw new Error('调试类型已有不同 dispatcher：' + contribution.type);
    let entry = this.pluginDebuggers.get(registrationId);
    if (!entry) {
      entry = { debugger: this.instantiationService.createInstance(Debugger, this, contribution, undefined), references: 0 };
      this.pluginDebuggers.set(registrationId, entry);
      this.debugAdapterFactories.set(contribution.type, factory);
      this.debuggersAvailable.set(this.hasEnabledDebuggers());
      this._onDidRegisterDebugger.fire();
    }
    entry.references++;
    return toDisposable(() => {
      if (--entry.references > 0) return;
      this.pluginDebuggers.delete(registrationId);
      if (![...this.pluginDebuggers.values()].some(value => value.debugger.type === contribution.type)) {
        this.debugAdapterFactories.delete(contribution.type);
      }
      this.debuggersAvailable.set(this.hasEnabledDebuggers());
      this._onDidRegisterDebugger.fire();
    });
  }

\tregisterDebugAdapterFactory(`);
    contents = replaceOnce(contents, 'hasEnabledDebuggers(): boolean {',
      'hasEnabledDebuggers(): boolean {\n    if ([...this.pluginDebuggers.values()].some(d => d.debugger.enabled && this.debugAdapterFactories.has(d.debugger.type))) return true;');
    contents = replaceOnce(contents, 'getDebuggerLabel(type: string): string | undefined {\n\t\tconst dbgr = this.getDebugger(type);',
      'getDebuggerLabel(type: string, config?: IConfig): string | undefined {\n\t\tconst dbgr = this.getDebugger(type, config);');

    contents = replaceOnce(contents, 'getDebugger(type: string): Debugger | undefined {', `getDebugger(type: string, config?: IConfig): Debugger | undefined {
    if (config?.pluginDebuggerRegistration) {
      const value = this.pluginDebuggers.get(config.pluginDebuggerRegistration)?.debugger;
      return value?.type === type ? value : undefined;
    }`);
    contents = replaceOnce(contents, 'getEnabledDebugger(type: string): Debugger | undefined {\n\t\tconst adapter = this.getDebugger(type);',
      'getEnabledDebugger(type: string, config?: IConfig): Debugger | undefined {\n\t\tconst adapter = this.getDebugger(type, config);');
    contents = replaceOnce(contents, 'if (descriptor.id &&', 'if (descriptor?.id &&');
    // 释放旧 factory 不能删除后来合法注册的同类型 factory。
    contents = replaceOnce(contents, 'debugTypes.forEach(debugType => this.debugAdapterFactories.delete(debugType));',
      'debugTypes.forEach(debugType => { if (this.debugAdapterFactories.get(debugType) === debugAdapterLauncher) this.debugAdapterFactories.delete(debugType); });\n          this.debuggersAvailable.set(this.hasEnabledDebuggers());');
  } else if (index === 5) {
    contents = `import { allowsBackyardBreakpoint, addBackyardBreakpoints, updateBackyardBreakpoints, removeBackyardBreakpoints, toggleBackyardBreakpoints } from ${JSON.stringify(join(root, 'src/debug/breakpoints.js'))};
import { IModelService } from '../../../../editor/common/services/model.js';
` + contents;
    contents = replaceOnce(contents, '@ITestService private readonly testService: ITestService,',
      '@ITestService private readonly testService: ITestService,\n    @IModelService private readonly backyardTextModels: IModelService,');
    contents = replaceOnce(contents, 'return this.adapterManager.canSetBreakpointsIn(model);',
      "return model.uri.scheme === 'backyard-file' ? allowsBackyardBreakpoint(model) : this.adapterManager.canSetBreakpointsIn(model);");
    const add = 'async addBreakpoints(uri: uri, rawBreakpoints: IBreakpointData[], ariaAnnounce = true): Promise<IBreakpoint[]> {';
    contents = replaceOnce(contents, add, add + `
    if (uri.scheme === 'backyard-file') {
      try { return await addBackyardBreakpoints(uri, this.backyardTextModels.getModel(uri), rawBreakpoints); }
      catch (error) { this.notificationService.error(error); return []; }
    }`);
    const update = 'async updateBreakpoints(uri: uri, data: Map<string, IBreakpointUpdateData>, sendOnResourceSaved: boolean): Promise<void> {';
    contents = replaceOnce(contents, update, update + `
    if (uri.scheme === 'backyard-file') {
      if (sendOnResourceSaved) return;
      try { await updateBackyardBreakpoints(uri, this.backyardTextModels.getModel(uri), data); }
      catch (error) { this.notificationService.error(error); }
      return;
    }`);
    const enable = 'async enableOrDisableBreakpoints(enable: boolean, breakpoint?: IEnablement): Promise<void> {';
    contents = replaceOnce(contents, enable, enable + `
    const points = breakpoint instanceof Breakpoint ? [breakpoint] : !breakpoint ? this.model.getBreakpoints() : [];
    const scoped = points.filter(point => point.originalUri.scheme === 'backyard-file');
    if (scoped.length) {
      try { await toggleBackyardBreakpoints(scoped, enable); }
      catch (error) { this.notificationService.error(error); }
      if (breakpoint) return;
    }`);
    contents = replaceOnce(contents, 'this.model.enableOrDisableAllBreakpoints(enable);', `
    if (!scoped.length) this.model.enableOrDisableAllBreakpoints(enable);
    else {
      const ordinary = [...this.model.getBreakpoints().filter(point => point.originalUri.scheme !== 'backyard-file'),
        ...this.model.getFunctionBreakpoints(), ...this.model.getDataBreakpoints(), ...this.model.getInstructionBreakpoints(), ...this.model.getExceptionBreakpoints()];
      for (const point of ordinary) this.model.setEnablement(point, enable);
    }`);
    contents = replaceOnce(contents, 'const toRemove = id === undefined', 'let toRemove = id === undefined');
    contents = replaceOnce(contents, '// note: using the debugger-resolved uri', `
    const scoped = toRemove.filter(point => point.originalUri.scheme === 'backyard-file');
    if (scoped.length) {
      try { await removeBackyardBreakpoints(scoped); }
      catch (error) { this.notificationService.error(error); }
      toRemove = toRemove.filter(point => point.originalUri.scheme !== 'backyard-file');
    }
    // note: using the debugger-resolved uri`);
    const restart = 'async restartSession(session: IDebugSession, restartData?: any): Promise<void> {';
    contents = replaceOnce(contents, restart, restart + `
    // 手动重启由原 owner 核实旧 run 后返回新回执；不以旧 DAP attach 配置重启。
    if (session.configuration.pluginDebuggerRegistration && session.configuration.request === 'attach') {
      if (!restartData) await this.commandService.executeCommand('backyard.debug.restartFocusedRun', session.configuration);
      return;
    }`);
    contents = replaceOnce(contents, "await this.extensionService.activateByEvent('onDebug');",
      "if (typeof configOrName === 'string' || !configOrName?.pluginDebuggerRegistration) await this.extensionService.activateByEvent('onDebug');");
    contents = replaceOnce(contents, 'await this.extensionService.whenInstalledExtensionsRegistered();',
      "if (typeof configOrName === 'string' || !configOrName?.pluginDebuggerRegistration) await this.extensionService.whenInstalledExtensionsRegistered();");
    for (const config of ['resolvedConfig', 'session.configuration', 'config']) {
      contents = replaceOnce(contents, `this.adapterManager.getDebugger(${config}.type)`, `this.adapterManager.getDebugger(${config}.type, ${config})`);
    }
  } else if (index === 6) {
    contents = replaceOnce(contents, 'getDebuggerLabel(session.configuration.type)', 'getDebuggerLabel(session.configuration.type, session.configuration)');
  } else if (index === 7) {
    const menu = 'public getContextMenuActionsAtPosition(lineNumber: number, model: ITextModel) {';
    contents = replaceOnce(contents, menu + '\n\t\tif (!this.debugService.getAdapterManager().hasEnabledDebuggers()) {',
      menu + "\n    if (model.uri.scheme !== 'backyard-file' && !this.debugService.getAdapterManager().hasEnabledDebuggers()) {");
    const click = 'this.editor.onMouseDown(async (e: IEditorMouseEvent) => {';
    contents = replaceOnce(contents, click + '\n\t\t\tif (!this.debugService.getAdapterManager().hasEnabledDebuggers()) {',
      click + "\n    if (this.editor.getModel()?.uri.scheme !== 'backyard-file' && !this.debugService.getAdapterManager().hasEnabledDebuggers()) {");
    const hover = 'this.editor.onMouseMove((e: IEditorMouseEvent) => {';
    contents = replaceOnce(contents, hover + '\n\t\t\t\tif (!this.debugService.getAdapterManager().hasEnabledDebuggers()) {',
      hover + "\n    if (this.editor.getModel()?.uri.scheme !== 'backyard-file' && !this.debugService.getAdapterManager().hasEnabledDebuggers()) {");
    contents = replaceOnce(contents, '!model || !debugService.getAdapterManager().hasEnabledDebuggers() || !debugService.canSetBreakpointsIn(model)',
      "!model || (model.uri.scheme !== 'backyard-file' && !debugService.getAdapterManager().hasEnabledDebuggers()) || !debugService.canSetBreakpointsIn(model)");
    contents = replaceOnce(contents, 'getDebugger(s.configuration.type)', 'getDebugger(s.configuration.type, s.configuration)');
  } else if (index === 8) {
    contents = replaceOnce(contents, 'getDebugger(currentType)', 'getDebugger(currentType, this.debugService.getViewModel().focusedSession?.configuration)');
  } else if (index === 9) {
    // 原生 Stop 仍等待后端核实；不能借 detach 的两秒关连接预算结算 Node 进程退出。
    contents = replaceOnce(contents, "this.raw.capabilities.supportsTerminateRequest && this._configuration.resolved.request === 'launch'",
      "this.raw.capabilities.supportsTerminateRequest && (this._configuration.resolved.request === 'launch' || !!this.configuration.pluginDebuggerRegistration)");
    contents = replaceOnce(contents, 'async sendBreakpoints(modelUri: URI, breakpointsToSend: IBreakpoint[], sourceModified: boolean): Promise<void> {',
      "async sendBreakpoints(modelUri: URI, breakpointsToSend: IBreakpoint[], sourceModified: boolean): Promise<void> {\n    if (modelUri.scheme === 'backyard-file' || this.configuration.pluginDebuggerRegistration) return;");
  } else if (index === 10) {
    // 产品工作区的调试配置只来自 Backend，不把普通 .vscode/launch.json 当作启动来源。
    contents = replaceOnce(contents, 'this.contextService.getWorkspace().folders.map(folder =>',
      "this.contextService.getWorkspace().folders.filter(folder => folder.uri.scheme !== 'backyard-file').map(folder =>");
    // 自有配置由目标 Backend 解释；旧窗口／VSIX 的通配 Provider 不参与这条链。
    for (const method of ['resolveConfigurationByProviders', 'resolveDebugConfigurationWithSubstitutedVariables']) {
      const marker = `async ${method}(folderUri: uri | undefined, type: string | undefined, config: IConfig, token: CancellationToken): Promise<IConfig | null | undefined> {`;
      contents = replaceOnce(contents, marker, marker + '\n    if (config.pluginDebuggerRegistration) return config;');
    }
  } else if (index === 11) {
    contents = replaceOnce(contents, 'return result || [];\n\t}\n\n\tprivate loadFunctionBreakpoints', "return (result || []).filter(point => point.originalUri.scheme !== 'backyard-file');\n\t}\n\n\tprivate loadFunctionBreakpoints");
    contents = replaceOnce(contents, 'const breakpoints = debugModel.getBreakpoints();',
      "const breakpoints = debugModel.getBreakpoints().filter(point => point.originalUri.scheme !== 'backyard-file');");
  } else if (index === 12) {
    contents = `import { toggleBackyardBreakpointLines, unavailableBreakpointMessage } from ${JSON.stringify(join(root, 'src/debug/breakpoints.js'))};
import { ResourceContextKey } from '../../../common/contextkeys.js';
` + contents;
    contents = replaceOnce(contents, 'precondition: CONTEXT_DEBUGGERS_AVAILABLE,\n\t\t\tkeybinding: {\n\t\t\t\twhen: ContextKeyExpr.or(EditorContextKeys.editorTextFocus, CONTEXT_DISASSEMBLY_VIEW_FOCUS),',
      "precondition: ContextKeyExpr.or(CONTEXT_DEBUGGERS_AVAILABLE, ResourceContextKey.Scheme.isEqualTo('backyard-file')),\n\t\t\tkeybinding: {\n\t\t\t\twhen: ContextKeyExpr.or(EditorContextKeys.editorTextFocus, CONTEXT_DISASSEMBLY_VIEW_FOCUS),");
    contents = replaceOnce(contents, 'const canSet = debugService.canSetBreakpointsIn(editor.getModel());', `const canSet = debugService.canSetBreakpointsIn(editor.getModel());
      if (!canSet && modelUri.scheme === 'backyard-file') {
        MessageController.get(editor)?.showMessage(unavailableBreakpointMessage(), editor.getPosition() ?? new Position(1, 1));
        return;
      }`);
    const lineNumbers = 'const lineNumbers = [...new Set(editor.getSelections().map(s => s.getPosition().lineNumber))];';
    contents = replaceOnce(contents, lineNumbers, lineNumbers + `
      if (modelUri.scheme === 'backyard-file') {
        try { await toggleBackyardBreakpointLines(editor.getModel(), lineNumbers); }
        catch (error) { MessageController.get(editor)?.showMessage(String(error), editor.getPosition() ?? new Position(1, 1)); }
        return;
      }`);
  } else if (index === 13) {
    // 保留调用栈、会话切换和控制栏，不挂载上游启动配置下拉框及齿轮。
    // 空闲时仅显示配置面板；保留它自己的标题和新建、刷新操作。
    contents = replaceOnce(contents, 'mergeViewWithContainerWhenSingleView: true', 'mergeViewWithContainerWhenSingleView: false');
    contents = replaceOnce(contents, ', StartDebugActionViewItem', '');
    contents = replaceOnce(contents, "import { WelcomeView } from './welcomeView.js';\n", '');
    contents = replaceOnce(contents, "import { WorkbenchStateContext } from '../../../common/contextkeys.js';\n", '');
    contents = replaceOnce(contents, "import { debugConfigure } from './debugIcons.js';\n", '');
    contents = replaceOnce(contents, "import { ICodeEditor } from '../../../../editor/browser/editorBrowser.js';\n", '');
    contents = replaceOnce(contents, "import { IQuickInputService } from '../../../../platform/quickinput/common/quickInput.js';\n", '');
    contents = replaceOnce(contents, 'DEBUG_CONFIGURE_COMMAND_ID, DEBUG_CONFIGURE_LABEL, DEBUG_START_COMMAND_ID, DEBUG_START_LABEL, ', '');
    contents = replaceOnce(contents, 'BREAKPOINTS_VIEW_ID, CONTEXT_DEBUGGERS_AVAILABLE, CONTEXT_DEBUG_STATE, CONTEXT_DEBUG_UX, CONTEXT_DEBUG_UX_KEY, getStateLabel, IDebugService, ILaunch, REPL_VIEW_ID, State, VIEWLET_ID, EDITOR_CONTRIBUTION_ID, IDebugEditorContribution',
      'BREAKPOINTS_VIEW_ID, CONTEXT_DEBUG_STATE, CONTEXT_DEBUG_UX_KEY, IDebugService, REPL_VIEW_ID, State, VIEWLET_ID');
    contents = replaceOnce(contents, '\tprivate startDebugActionViewItem: StartDebugActionViewItem | undefined;\n', '');
    contents = replaceSection(contents, '\toverride focus(): void {', '\toverride getActionViewItem(', '', replaceOnce);
    contents = replaceSection(contents, '\t\tif (action.id === DEBUG_START_COMMAND_ID)', '\t\tif (action.id === FOCUS_SESSION_ID)', '', replaceOnce);
    contents = replaceSection(contents, '\nMenuRegistry.appendMenuItem(MenuId.ViewContainerTitle, {',
      "\nregisterAction2(class extends Action2 {\n\tconstructor() {\n\t\tsuper({\n\t\t\tid: 'debug.toggleReplIgnoreFocus'", '\n', replaceOnce);
  } else if (index === 14) {
    const commandImports = contents.split('\n').find(line => line.startsWith('import { ADD_CONFIGURATION_ID'));
    if (!commandImports) throw new Error('缺少固定上游调试命令导入');
    // 刷新时工作区可在编辑器恢复完成前附加调试。原工具栏只监听后续变化。
    contents = replaceOnce(contents, 'DebugToolBar, WorkbenchPhase.AfterRestored);',
      'DebugToolBar, WorkbenchPhase.BlockRestore);');
    let productCommandImports = commandImports;
    // 这些符号只用于上游 launch 入口；其它调试动作仍由原 Workbench 注册。
    for (const name of ['ADD_CONFIGURATION_ID, ', 'DEBUG_QUICK_ACCESS_PREFIX, ', 'DEBUG_RUN_COMMAND_ID, DEBUG_RUN_LABEL, ', 'SELECT_AND_START_ID, SELECT_AND_START_LABEL, ']) {
      productCommandImports = replaceOnce(productCommandImports, name, '');
    }
    contents = replaceOnce(contents, commandImports, productCommandImports);
    for (const line of ["import { WelcomeView } from './welcomeView.js';",
      "import { StartDebugQuickAccessProvider } from './debugQuickAccess.js';",
      ...contents.split('\n').filter(line => line.startsWith('viewsRegistry.registerViews([{ id: WelcomeView.ID')
        || line.startsWith('registerDebugCommandPaletteItem(DEBUG_RUN_COMMAND_ID,')
        || line.startsWith('registerDebugCommandPaletteItem(SELECT_AND_START_ID,')
        || line.trimStart().startsWith('registerTouchBarEntry(DEBUG_RUN_COMMAND_ID,'))]) {
      contents = replaceOnce(contents, line + '\n', '');
    }
    contents = replaceSection(contents, '// Register Quick Access\n', '// Register quick access for debug console', '', replaceOnce);
    contents = replaceSection(contents, "MenuRegistry.appendMenuItem(MenuId.MenubarDebugMenu, {\n\tgroup: '1_debug',\n\tcommand: {\n\t\tid: DEBUG_RUN_COMMAND_ID,",
      "MenuRegistry.appendMenuItem(MenuId.MenubarDebugMenu, {\n\tgroup: '1_debug',\n\tcommand: {\n\t\tid: STOP_ID,", '', replaceOnce);
    contents = replaceSection(contents, '// Configuration\n', '// Step Commands', '', replaceOnce);
    contents = replaceSection(contents, '// Install Debuggers\n', '// register repl panel', '', replaceOnce);
    contents = replaceSection(contents, "\t\t'launch': {", "\t\t'debug.focusWindowOnBreak': {", '', replaceOnce);
    contents = replaceOnce(contents, "import { launchSchemaId } from '../../../services/configuration/common/configuration.js';\n", '');
  } else if (index === 15) {
    contents = `import { captureBreakpointDraft } from ${JSON.stringify(join(root, 'src/debug/breakpoints.js'))};
import { t as backyardDebugText } from ${JSON.stringify(join(root, '../shared/core/i18n/index.js'))};
import { INotificationService } from '../../../../platform/notification/common/notification.js';
` + contents;
    contents = replaceOnce(contents, 'private breakpoint: IBreakpoint | undefined;',
      'private breakpoint: IBreakpoint | undefined;\n  private readonly backyardDraftIsCurrent: (() => boolean) | undefined;');
    contents = replaceOnce(contents, '@IHoverService private readonly hoverService: IHoverService',
      '@IHoverService private readonly hoverService: IHoverService,\n    @INotificationService private readonly notificationService: INotificationService');
    contents = replaceOnce(contents, 'const model = this.editor.getModel();\n\t\tif (model)',
      'const model = this.editor.getModel();\n    this.backyardDraftIsCurrent = captureBreakpointDraft(model?.uri);\n\t\tif (model)');
    contents = replaceOnce(contents, 'close(success: boolean): void {\n\t\tif (success)',
      "close(success: boolean): void {\n    if (success && this.backyardDraftIsCurrent?.() === false) {\n      this.notificationService.warn(backyardDebugText('workbench.debug.breakpointEditStale'));\n      success = false;\n    }\n\t\tif (success)");
  } else if (index === 16) {
    contents = `import { t as backyardDebugText } from ${JSON.stringify(join(root, '../shared/core/i18n/index.js'))};\n` + contents;
    // F5、运行菜单、追加会话与调试错误里的管理入口都使用同一个产品选择器。
    contents = replaceOnce(contents, "export const DEBUG_CONFIGURE_COMMAND_ID = 'workbench.action.debug.configure';",
      "export const DEBUG_CONFIGURE_COMMAND_ID = 'backyard.debug.manage';");
    contents = replaceOnce(contents, "nls.localize('openLaunchJson', \"Open '{0}'\", 'launch.json')",
      "backyardDebugText('workbench.debug.manage')");
    contents = replaceSection(contents, 'CommandsRegistry.registerCommand({\n\tid: SELECT_AND_START_ID,',
      'CommandsRegistry.registerCommand({\n\tid: SELECT_DEBUG_CONSOLE_ID,',
      `CommandsRegistry.registerCommand({
	id: SELECT_AND_START_ID,
	handler: (accessor: ServicesAccessor) => accessor.get(ICommandService).executeCommand(DEBUG_CONFIGURE_COMMAND_ID)
});

`, replaceOnce);
    contents = replaceSection(contents, 'KeybindingsRegistry.registerCommandAndKeybindingRule({\n\tid: DEBUG_START_COMMAND_ID,',
      "KeybindingsRegistry.registerCommandAndKeybindingRule({\n\tid: 'debug.toggleBreakpoint',",
      `KeybindingsRegistry.registerCommandAndKeybindingRule({
	id: DEBUG_START_COMMAND_ID,
	weight: KeybindingWeight.WorkbenchContrib,
	primary: KeyCode.F5,
	when: CONTEXT_DEBUG_STATE.isEqualTo('inactive'),
	handler: async (accessor: ServicesAccessor) => {
		const commands = accessor.get(ICommandService);
		await saveAllBeforeDebugStart(accessor.get(IConfigurationService), accessor.get(IEditorService));
		await commands.executeCommand(DEBUG_CONFIGURE_COMMAND_ID);
	}
});

`, replaceOnce);
    contents = replaceSection(contents, 'registerAction2(class AddConfigurationAction extends Action2 {',
      'const inlineBreakpointHandler', '', replaceOnce);
    contents = replaceOnce(contents, "import { deepClone } from '../../../../base/common/objects.js';\n", '');
    contents = replaceOnce(contents, "import { ActiveEditorContext, PanelFocusContext, ResourceContextKey }",
      "import { PanelFocusContext }");
    contents = replaceOnce(contents, "import { TEXT_FILE_EDITOR_ID } from '../../files/common/files.js';\n", '');
    contents = replaceOnce(contents, 'EDITOR_CONTRIBUTION_ID, getStateLabel, ', '');
    contents = replaceOnce(contents, ', IDebugEditorContribution', '');
    contents = replaceOnce(contents, 'REPL_VIEW_ID, State, VIEWLET_ID', 'REPL_VIEW_ID, VIEWLET_ID');
  }
  return contents;
}
