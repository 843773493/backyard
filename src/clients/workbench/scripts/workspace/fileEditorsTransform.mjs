import { join, resolve } from 'node:path';

export const fileEditorsSourcePaths = [
  'src/vs/workbench/services/editor/browser/editorResolverService.ts',
  'src/vs/workbench/services/textfile/common/textFileEditorModel.ts',
  'src/vs/workbench/services/textmodelResolver/common/textModelResolverService.ts',
  'src/vs/workbench/browser/parts/editor/editorGroupView.ts',
  'src/vs/workbench/browser/parts/editor/editorPanes.ts',
  'src/vs/workbench/browser/parts/editor/breadcrumbsControl.ts',
  'src/vs/workbench/browser/parts/editor/breadcrumbsModel.ts',
  'src/vs/workbench/browser/parts/editor/breadcrumbsPicker.ts',
  'src/vs/workbench/browser/parts/editor/editorWithViewState.ts',
  'src/vs/workbench/contrib/mediaPreview/browser/imagePreviewEditor.ts',
  'src/vs/workbench/contrib/files/browser/editors/fileEditorInput.ts',
  'src/vs/workbench/contrib/files/browser/editors/fileEditorHandler.ts',
  'src/vs/workbench/services/textfile/common/textEditorService.ts',
  'src/vs/workbench/contrib/scm/browser/activity.ts',
  'src/vs/workbench/contrib/scm/browser/scmViewPane.ts',
  'src/vs/workbench/contrib/scm/browser/scmViewService.ts',
  'src/vs/workbench/contrib/scm/common/scmService.ts',
];

export function transformFileEditors(root, path, contents, replaceOnce) {
    const upstream = join(root, 'upstream');
    if (path === join(upstream, 'src/vs/workbench/browser/parts/editor/breadcrumbsControl.ts')) {
      const marker = 'container.classList.add(FileKind[this.element.kind].toLowerCase());';
      contents = replaceOnce(contents, marker, `${marker}
if (this.element.kind === FileKind.ROOT_FOLDER && this.element.uri.scheme === 'backyard-file') container.classList.add('backyard-workspace-root');`);
    }
    if (path === join(upstream, 'src/vs/workbench/browser/parts/editor/breadcrumbsModel.ts')) {
      // 工作区显示根只留一个，即使原生窗口也挂载了同一目录。名称中有斜杠也仍是一个节点。
      const marker = 'let uriPrefix: URI | null = uri;';
      contents = replaceOnce(contents, marker, `const workspaceFileHome = uri.scheme === 'backyard-file' ? info.home : undefined;
if (workspaceFileHome) info.folder = undefined;
${marker}`);
      contents = replaceOnce(contents, 'if (info.home) {',
        `if (workspaceFileHome) {
  info.path.unshift(new FileElement(workspaceFileHome, FileKind.ROOT_FOLDER, this._labelService.getUriLabel(workspaceFileHome)));
} else if (info.home) {`);
    }
    if (path === join(upstream, 'src/vs/workbench/browser/parts/editor/breadcrumbsPicker.ts')) {
      // 产品工作区节点始终打开所属文件根，不读取原生窗口挂载的工作区列表。
      contents = replaceOnce(contents, 'input = this._workspaceService.getWorkspace();',
        "input = uri.scheme === 'backyard-file' ? uri : this._workspaceService.getWorkspace();");
    }
    if (path === join(upstream, 'src/vs/workbench/services/editor/browser/editorResolverService.ts')) {
      const entry = 'async resolveEditor(editor: IUntypedEditorInput, preferredGroup: PreferredGroup | undefined): Promise<ResolvedEditor> {';
      contents = replaceOnce(contents, entry, `${entry}\n[editor] = await canonicalWorkspaceFileInputs([editor], this,
  this.instantiationService.invokeFunction(accessor => accessor.get(IQuickInputService)));`);
      const resolved = 'const input = await this.doResolveEditor(untypedEditor, group, selectedEditor);';
      contents = replaceOnce(contents, resolved, `${resolved}
if (input && 'resource' in untypedEditor && untypedEditor.resource) holdWorkspaceFileConnection(input.editor, untypedEditor.resource);`);
      contents = `import { canonicalWorkspaceFileInputs, holdWorkspaceFileConnection } from ${JSON.stringify(join(root, 'src/workspace/workspaceFiles.js'))};\nimport { IQuickInputService } from '../../../../platform/quickinput/common/quickInput.js';\n` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/services/textfile/common/textFileEditorModel.ts')) {
      // 业务来源的并发写入由正式来源的 CAS 预检决定，保留恢复草稿原有的基线和诊断。
      contents = replaceOnce(contents, 'etag: (options.ignoreModifiedSince || !this.filesConfigurationService.preventSaveConflicts',
        'etag: (this.resource.scheme === configSourceScheme || options.ignoreModifiedSince || !this.filesConfigurationService.preventSaveConflicts');
      contents = replaceOnce(contents, 'interface IBackupMetaData extends IWorkingCopyBackupMeta {',
        'interface IBackupMetaData extends IWorkingCopyBackupMeta {\nbackyardFileRevision?: string;\nbackyardFileRoute?: FileRoute;\nbackyardConfigSource?: ConfigSourceBackup;');
      contents = replaceOnce(contents, 'return { meta, content };',
        'const revision = workspaceFileExpectedRevision(this.fileService, this.resource);\nif (meta && revision !== undefined) meta.backyardFileRevision = revision;\nconst route = workspaceFileRestoreRoute(this.resource);\nif (meta && route) meta.backyardFileRoute = route;\nconst source = configSourceBackup(this.fileService, this.resource);\nif (meta && source !== undefined) meta.backyardConfigSource = source;\nreturn { meta, content };');
      const restore = 'private async doResolveFromBackup(backup: IResolvedWorkingCopyBackup<IBackupMetaData>, encoding: string, options?: ITextFileResolveOptions): Promise<void> {';
      contents = replaceOnce(contents, restore, `${restore}\nrestoreWorkspaceFileRevision(this.fileService, this.resource, backup.meta?.backyardFileRevision, backup.meta?.backyardFileRoute);\nawait restoreConfigSourceBackup(this.fileService, this.resource, backup.meta?.backyardConfigSource);`);
      contents = `import { configSourceBackup, configSourceScheme, restoreConfigSourceBackup, type ConfigSourceBackup } from ${JSON.stringify(join(root, 'src/settings/sources/sourceEditor.js'))};\nimport { workspaceFileExpectedRevision, restoreWorkspaceFileRevision, workspaceFileRestoreRoute, type FileRoute } from ${JSON.stringify(join(root, 'src/workspace/workspaceFiles.js'))};\n` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/files/browser/editors/fileEditorHandler.ts')) {
      contents = replaceOnce(contents, 'interface ISerializedFileEditorInput {',
        'interface ISerializedFileEditorInput {\n\tbackyardFileRoute?: FileRoute;');
      contents = replaceOnce(contents, 'resourceJSON: resource.toJSON(),',
        'resourceJSON: resource.toJSON(),\n\t\t\tbackyardFileRoute: workspaceFileRestoreRoute(resource),');
      const create = 'const fileEditorInput = accessor.get(ITextEditorService).createTextEditor';
      contents = replaceOnce(contents, create, `prepareWorkspaceFileRestore(resource, serializedFileEditorInput.backyardFileRoute);\n\t\t\t${create}`);
      contents = replaceOnce(contents, 'return fileEditorInput;',
        'prepareWorkspaceFileRestore(fileEditorInput.resource, serializedFileEditorInput.backyardFileRoute);\n\t\t\treturn fileEditorInput;');
      contents = `import { prepareWorkspaceFileRestore, workspaceFileRestoreRoute, type FileRoute } from ${JSON.stringify(join(root, 'src/workspace/workspaceFiles.js'))};\n` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/services/textmodelResolver/common/textModelResolverService.ts')) {
      const entry = 'async createModelReference(resource: URI): Promise<IReference<IResolvedTextEditorModel>> {';
      // FileEditorInput 先通过原 files.resolve 建立真实模型；沿该模型直接复用，不再向 owner 重复请求。
      contents = replaceOnce(contents, entry, `${entry}\nif (!this.modelService.getModel(resource)) [resource] = await canonicalWorkspaceFileResources([resource]);`);
      contents = replaceOnce(contents, 'resource = this.uriIdentityService.asCanonicalUri(resource);',
        'resource = canonicalWorkspaceModelResource(resource, this.uriIdentityService.asCanonicalUri(resource));');
      contents = replaceOnce(contents, 'return await this.asyncModelCollection.acquire(resource.toString());',
        'return await this.asyncModelCollection.acquire(resource.toString(), resource);');
      // 引用仍按稳定 URI 复用，首次创建沿实际 URI 对象读取，包含没有 EditorInput 的 Quick Diff。
      contents = replaceOnce(contents, 'value?: string | ITextBufferFactory, languageSelection: ILanguageSelection | null = null)',
        'value?: string | ITextBufferFactory | URI, languageSelection: ILanguageSelection | null = null)');
      contents = replaceOnce(contents, 'if (value !== undefined) {', 'if (value !== undefined && !(value instanceof URI)) {');
      contents = replaceOnce(contents, 'return this.doCreateReferencedObject(key);', 'return this.doCreateReferencedObject(key, value ?? URI.parse(key));');
      contents = replaceOnce(contents, 'key: string, skipActivateProvider?: boolean): Promise<IResolvedTextEditorModel> {\n\t\tconst resource = URI.parse(key);',
        'key: string, resource: URI, skipActivateProvider?: boolean): Promise<IResolvedTextEditorModel> {');
      contents = replaceOnce(contents, 'return this.doCreateReferencedObject(key, true);', 'return this.doCreateReferencedObject(key, resource, true);');
      contents = `import { canonicalWorkspaceFileResources, canonicalWorkspaceModelResource } from ${JSON.stringify(join(root, 'src/workspace/workspaceFiles.js'))};\n` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/browser/parts/editor/editorGroupView.ts')) {
      const entry = 'private restoreEditors(from: IEditorGroupView | ISerializedEditorGroupModel | null, groupViewOptions?: IEditorGroupViewOptions): Promise<void> | undefined {';
      contents = replaceOnce(contents, entry, `private async restoreEditors(from: IEditorGroupView | ISerializedEditorGroupModel | null, groupViewOptions?: IEditorGroupViewOptions): Promise<void> {
try {
  await this.instantiationService.invokeFunction(accessor => {
    const textEditors = accessor.get(ITextEditorService);
    return canonicalRestoredWorkspaceFiles(this, input => textEditors.createTextEditor(input),
      this.fileService, accessor.get(IWorkingCopyBackupService), this.uriIdentityService,
      (source, target) => this.editorPane.restoreEditorViewState(source, target, this.uriIdentityService.extUri),
      accessor.get(IQuickInputService));
  });
} catch (error) {
  this.titleControl.openEditors(this.editors);
  this.instantiationService.invokeFunction(accessor => accessor.get(INotificationService).error(error instanceof Error ? error : String(error)));
  return;
}`);
      contents = `import { canonicalRestoredWorkspaceFiles } from ${JSON.stringify(join(root, 'src/workspace/workspaceFiles.js'))};\nimport { ITextEditorService } from '../../../services/textfile/common/textEditorService.js';\nimport { IWorkingCopyBackupService } from '../../../services/workingCopy/common/workingCopyBackup.js';\nimport { INotificationService } from '../../../../platform/notification/common/notification.js';\nimport { IQuickInputService } from '../../../../platform/quickinput/common/quickInput.js';\n` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/browser/parts/editor/editorPanes.ts')) {
      const entry = 'private doInstantiateEditorPane(descriptor: IEditorPaneDescriptor): EditorPane {';
      contents = replaceOnce(contents, entry, `restoreEditorViewState(source: EditorInput, target: EditorInput, comparer: IExtUri): object | undefined {
  // 复用原 Pane 和 Memento；冷恢复此时只构造，不创建 DOM 或读取模型。
  const pane = this.doInstantiateEditorPane(this.getEditorPaneDescriptor(source));
  return pane instanceof AbstractEditorWithViewState ? pane.restoreEditorViewState(source, target, comparer) : undefined;
}

${entry}`);
      contents = "import { AbstractEditorWithViewState } from './editorWithViewState.js';\nimport { IExtUri } from '../../../../base/common/resources.js';\n" + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/browser/parts/editor/editorWithViewState.ts')) {
      const entry = 'protected moveEditorViewState(source: URI, target: URI, comparer: IExtUri): void {';
      contents = replaceOnce(contents, entry, `restoreEditorViewState(source: EditorInput, target: EditorInput, comparer: IExtUri): T | undefined {
  const sourceResource = this.toEditorViewStateResource(source), targetResource = this.toEditorViewStateResource(target);
  if (sourceResource && targetResource) this.moveEditorViewState(sourceResource, targetResource, comparer);
  return this.loadEditorViewState(target);
}

${entry}`);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/mediaPreview/browser/imagePreviewEditor.ts')) {
      contents = `import { workspaceFileMimeType } from ${JSON.stringify(join(root, 'src/workspace/workspaceFiles.js'))};\n` + contents;
      contents = replaceOnce(contents, "const mimeType = getMediaMime(input.resource.path) ?? '';", "const mimeType = await workspaceFileMimeType(input.resource) ?? getMediaMime(input.resource.path) ?? '';\nif (!this._isCurrentLoad(loadId, input)) return;");
      // 重载的 MIME 和正文共用原错误展示；失败不能留下旧图或成为未处理拒绝。
      contents = replaceOnce(contents, 'content = await this._fileService.readFile(input.resource);',
        'content = await this._fileService.readFile(input.resource);\nawait this._showImage(loadId, input, content, viewState);');
      contents = replaceOnce(contents, '\n\t\tawait this._showImage(loadId, input, content, viewState);\n\t}\n\n\tprivate _isCurrentLoad',
        '\n\t}\n\n\tprivate _isCurrentLoad');
      contents = `import { onGatewayTokenInvalidated } from ${JSON.stringify(resolve(root, '../web/src/api/http.js'))};\n` + contents;
      // 身份撤销沿原 input 释放 watcher、解码与 URL；旧 input 不能自动重读或恢复旧图。
      const watch = 'this._inputDisposables.add(this._fileService.onDidFilesChange(onDidFilesChange));';
      contents = replaceOnce(contents, watch, `${watch}
if (input.resource.scheme === 'backyard-file') {
  this._inputDisposables.add(toDisposable(onGatewayTokenInvalidated(0, () => {
    this._inputDisposables.clear();
    this._loadId++;
    this._viewer?.clear();
    this._objectUrl.clear();
    this._fileSize = undefined;
    this._setMessage(localize('workbench.imagePreview.identityChanged', "Gateway or access credentials changed. Reopen the image."));
    this._onDidChangeImageInfo.fire();
  })));
}`);
      const read = 'const content = await this._fileService.readFile(input.resource, undefined, token);';
      contents = replaceOnce(contents, read, `if (!this._isCurrentLoad(loadId, input) || token.isCancellationRequested) return;
${read}`);
      // 待解码 URL 也归原 input；成功显示后再转交原 MutableDisposable，不另建引用账本。
      const createUrl = 'const url = URL.createObjectURL(blob);';
      contents = replaceOnce(contents, createUrl, `${createUrl}
const objectUrl = this._inputDisposables.add(toDisposable(() => URL.revokeObjectURL(url)));`);
      const decoded = `if (!this._isCurrentLoad(loadId, input)) {
\t\t\tURL.revokeObjectURL(url);`;
      contents = replaceOnce(contents, decoded, `this._inputDisposables.deleteAndLeak(objectUrl);
if (!this._isCurrentLoad(loadId, input)) {
  objectUrl.dispose();`);
      contents = replaceOnce(contents, 'this._objectUrl.value = toDisposable(() => URL.revokeObjectURL(url));',
        'this._objectUrl.value = objectUrl;');
      // 业务文件删除及读取失败不能继续把旧图当作当前成功；其余原生文件沿原版行为。
      contents = replaceOnce(contents, 'if (e.contains(input.resource, FileChangeType.UPDATED, FileChangeType.ADDED)) {',
        "if (e.contains(input.resource, FileChangeType.UPDATED, FileChangeType.ADDED) || input.resource.scheme === 'backyard-file' && e.contains(input.resource, FileChangeType.DELETED)) {");
      const swallowed = `} catch {
\t\t\t// Keep showing the previous image, e.g. when the file is in the middle of being written
\t\t\treturn;
\t\t}`;
      contents = replaceOnce(contents, swallowed, `} catch (error) {
if (input.resource.scheme === 'backyard-file' && this._isCurrentLoad(loadId, input)) {
  this._viewer?.clear();
  this._objectUrl.clear();
  this._fileSize = undefined;
  this._setMessage(localize('imagePreview.readFailed', "Unable to read image: {0}", error instanceof Error ? error.message : String(error)));
  this._onDidChangeImageInfo.fire();
}
return;
}`);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/files/browser/editors/fileEditorInput.ts')) {
      const reference = 'private cachedTextFileModelReference: IReference<ITextFileEditorModel> | undefined = undefined;';
      contents = replaceOnce(contents, reference, `${reference}
private pendingTextFileModelReference: Promise<IReference<ITextFileEditorModel>> | undefined;`);
      const acquire = `if (!this.cachedTextFileModelReference) {
\t\t\t\tthis.cachedTextFileModelReference = await this.textModelService.createModelReference(this.resource) as IReference<ITextFileEditorModel>;
\t\t\t}

\t\t\tconst model = this.cachedTextFileModelReference.object;`;
      // 分屏并发解析共用同一在途引用，只有取得引用的 Promise 写入缓存；关闭时仍由原 input 释放。
      contents = replaceOnce(contents, acquire, `const reference = this.cachedTextFileModelReference ?? await (this.pendingTextFileModelReference ??=
this.textModelService.createModelReference(this.resource).then(reference => {
  this.cachedTextFileModelReference = reference as IReference<ITextFileEditorModel>;
  return this.cachedTextFileModelReference;
}).finally(() => { this.pendingTextFileModelReference = undefined; }));
const model = reference.object;`);
    }
    if (path === join(upstream, 'src/vs/workbench/services/textfile/common/textEditorService.ts')) {
      contents = replaceOnce(contents, 'const textResourceEditorInput = input as IUntypedFileEditorInput;',
        'const textResourceEditorInput = normalizeReadonlyInput(input as IUntypedFileEditorInput);');
      contents = replaceOnce(contents, 'return this.createOrGetCached(canonicalResource, () => {',
        'const resolvedInput = this.createOrGetCached(canonicalResource, () => {');
      const end = '\n\t\t\t});\n\t\t}\n\n\t\tthrow new Error';
      contents = replaceOnce(contents, end, '\n\t\t\t});\n\t\t\tholdWorkspaceFileConnection(resolvedInput, preferredResource);\n\t\t\treturn resolvedInput;\n\t\t}\n\n\t\tthrow new Error');
      contents = replaceOnce(contents, 'createInstance(TextResourceEditorInput, canonicalResource,',
        'createInstance(canonicalResource.scheme === gitComparisonScheme ? GitComparisonSideInput : TextResourceEditorInput, canonicalResource,');
      contents = `import { gitComparisonScheme, GitComparisonSideInput } from ${JSON.stringify(join(root, 'src/resources/gitComparisonDocuments.js'))};
` + contents;
      contents = `import { holdWorkspaceFileConnection } from ${JSON.stringify(join(root, 'src/workspace/workspaceFiles.js'))};\nimport { normalizeReadonlyInput } from ${JSON.stringify(join(root, 'src/resources/readonlyDocuments.js'))};\n` + contents;
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/scm/browser/activity.ts')) {
      const root = 'basename(activeRepository.repository.provider.rootUri)';
      contents = replaceOnce(contents, root,
        "(activeRepository.repository.provider.rootUri.scheme === 'backyard-file' ? activeRepository.repository.provider.name : " + root + ')');
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/scm/browser/scmViewService.ts')) {
      contents = replaceOnce(contents, 'const folder = workspaceContextService.getWorkspaceFolder(repository.provider.rootUri);',
        "if (repository.provider.rootUri.scheme === 'backyard-file') return repository.provider.name;\n\tconst folder = workspaceContextService.getWorkspaceFolder(repository.provider.rootUri);");
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/scm/browser/scmViewPane.ts')) {
      // Throttler 只保留最后一个回调。仓库集合变化不能被随后单仓库的资源刷新覆盖。
      const update = 'private updateChildren(element?: ISCMRepository) {';
      contents = replaceOnce(contents, update, `private pendingRepository: ISCMRepository | null | undefined;

	${update}
		this.pendingRepository = this.pendingRepository === undefined || this.pendingRepository === element
			? element ?? null : null;`);
      const refresh = 'if (element && this.tree.hasNode(element)) {';
      contents = replaceOnce(contents, refresh, `const element = this.pendingRepository;
					this.pendingRepository = undefined;
					${refresh}`);
      // 跨目标仓库列表先更新，异步树随后刷新。只操作已挂入树的节点，与命令可用性判断一致。
      for (const action of ['collapse', 'expand']) {
        const operation = `if (this.tree.isCollapsible(repository)) {
				this.tree.${action}(repository);`;
        contents = replaceOnce(contents, operation, operation.replace('if (', 'if (this.tree.hasNode(repository) && '));
      }
      contents = replaceOnce(contents, 'import { basename, dirname, IExtUri }', 'import { basename, dirname, IExtUri, relativePath }');
      const tree = 'type TreeElement =';
      contents = replaceOnce(contents, tree, `function scmResourcePath(resource: URI, provider: ISCMResourceGroup['provider']): string | undefined {
	return resource.scheme === 'backyard-file' && provider.rootUri ? relativePath(provider.rootUri, resource) : undefined;
}

${tree}`);
      contents = replaceOnce(contents, 'readonly fileLabelOptions: Partial<IFileLabelOptions>;',
        'readonly fileLabelOptions: Partial<IFileLabelOptions>;\n\treadonly relativeDirectory?: string;');
      contents = replaceOnce(contents, 'tooltip, uri, fileLabelOptions: { hidePath, fileKind, matches, descriptionMatches, strikethrough }, iconResource',
        `tooltip, uri, fileLabelOptions: { hidePath, fileKind, matches, descriptionMatches, strikethrough }, iconResource,
			relativeDirectory: scmResourcePath(dirname(uri), ResourceTree.isResourceNode(resourceOrFolder)
				? resourceOrFolder.context.provider : resourceOrFolder.resourceGroup.provider)`);
      contents = replaceOnce(contents, 'fileDecorations: { colors: false, badges: true, alignBadgeLastCharacter: true }',
        "fileDecorations: { colors: folder.uri.scheme === 'backyard-file', badges: true, alignBadgeLastCharacter: true }");
      contents = replaceOnce(contents, `template.fileLabel.setFile(data.uri, {
			...data.fileLabelOptions,
			fileDecorations: { colors: false, badges: !icon, alignBadgeLastCharacter: true },
		});`, `const options = { ...data.fileLabelOptions, fileDecorations: { colors: data.uri.scheme === 'backyard-file', badges: !icon, alignBadgeLastCharacter: true } };
		if (data.relativeDirectory !== undefined) {
			template.fileLabel.setResource({ resource: data.uri, name: basename(data.uri),
				description: options.hidePath ? undefined : data.relativeDirectory }, options);
		} else {
			template.fileLabel.setFile(data.uri, options);
		}`);
      contents = replaceOnce(contents, 'const filePath = this.labelService.getUriLabel(element.sourceUri, { relative: true });',
        'const filePath = scmResourcePath(element.sourceUri, element.resourceGroup.provider)\n\t\t\t\t\t?? this.labelService.getUriLabel(element.sourceUri, { relative: true });');
      contents = replaceOnce(contents, 'return this.labelService.getUriLabel(element.uri, { relative: true, noPrefix: true }) || element.name;',
        'return (scmResourcePath(element.uri, element.context.provider)\n\t\t\t\t?? this.labelService.getUriLabel(element.uri, { relative: true, noPrefix: true })) || element.name;');
      contents = replaceOnce(contents, 'const path = this.labelService.getUriLabel(dirname(element.sourceUri), { relative: true, noPrefix: true });',
        'const directory = dirname(element.sourceUri);\n\t\t\tconst path = scmResourcePath(directory, element.resourceGroup.provider)\n\t\t\t\t?? this.labelService.getUriLabel(directory, { relative: true, noPrefix: true });');
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/scm/common/scmService.ts')) {
      contents = replaceOnce(contents, 'idOrResource.scheme !== Schemas.vscodeRemote)',
        "idOrResource.scheme !== Schemas.vscodeRemote && idOrResource.scheme !== 'backyard-file')");
    }
    return contents;
}
