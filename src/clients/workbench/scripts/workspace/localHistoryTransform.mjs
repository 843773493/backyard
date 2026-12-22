import { join } from 'node:path';

export const localHistorySourcePaths = [
  'src/vs/workbench/services/workingCopy/common/workingCopyHistoryTracker.ts',
  'src/vs/workbench/services/workingCopy/common/workingCopyBackupService.ts',
  'src/vs/workbench/services/workingCopy/common/workingCopyHistoryService.ts',
  'src/vs/workbench/contrib/localHistory/browser/localHistoryCommands.ts',
  'src/vs/workbench/contrib/localHistory/browser/localHistoryTimeline.ts',
  'src/vs/workbench/services/history/browser/historyService.ts',
  'src/vs/workbench/common/editor/textResourceEditorInput.ts',
];

export function transformLocalHistory(root, path, contents, replaceOnce) {
    const upstream = join(root, 'upstream');
    // 业务文件沿原本地历史保存、命令和时间线；不能投影为容器工作区而丢失 Gateway 归属。
    if (path === join(upstream, 'src/vs/workbench/services/workingCopy/common/workingCopyHistoryTracker.ts')) {
      contents = replaceOnce(contents, 'resource.scheme !== this.pathService.defaultUriScheme &&',
        "resource.scheme !== this.pathService.defaultUriScheme && resource.scheme !== 'backyard-file' &&");
    }
    if (path === join(upstream, 'src/vs/workbench/services/workingCopy/common/workingCopyBackupService.ts')) {
      // 备份属于恢复数据；损坏或拒读不能吞成缺失，再以磁盘正文冒充恢复成功。
      contents = replaceOnce(contents, '// ignore any errors',
        'if ((error as FileOperationError).fileOperationResult !== FileOperationResult.FILE_NOT_FOUND) throw error;');
      contents = replaceOnce(contents, 'if (!backupPreamble) {\n\t\t\t\treturn;\n\t\t\t}',
        'if (!backupPreamble) throw new Error(`Backup: Invalid preamble in ${backupResource}`);');
      contents = replaceOnce(contents,
        '// Unable to find matching string in file\n\t\treturn undefined;',
        'throw new Error(`Backup: Missing preamble end marker in ${backupResource}`);');
      contents = replaceOnce(contents,
        'this.logService.trace(`Backup: Could not find meta end marker in ${backupResource}. The file is probably corrupt (filesize: ${backupStream.size}).`);\n\n\t\t\t\treturn undefined;',
        'throw new Error(`Backup: Missing preamble end marker in ${backupResource} (filesize: ${backupStream.size})`);');
      contents = replaceOnce(contents, 'const firstBackupChunk = VSBuffer.concat(peekedBackupStream.buffer);',
        'try {\nconst firstBackupChunk = VSBuffer.concat(peekedBackupStream.buffer);');
      contents = replaceOnce(contents, 'res = { value, meta };', `res = { value, meta };
} catch (error) {
  // 解析失败也结清原读取流，原备份字节不变。
  peekedBackupStream.stream.destroy();
  this.logService.error(error);
  throw error;
}`);
      contents = replaceOnce(contents, 'this.parsePreambleMeta(metaPreamble);',
        'this.parsePreambleMeta(metaPreamble, backupResource);');
      contents = replaceOnce(contents, 'this.parsePreambleMeta(preambelRaw.substr(metaStartIndex + 1)).meta as T;',
        'this.parsePreambleMeta(preambelRaw.substr(metaStartIndex + 1), backupResource).meta as T;');
      contents = replaceOnce(contents, 'preambleMetaRaw: string | undefined): { typeId:',
        'preambleMetaRaw: string | undefined, backupResource: URI): { typeId:');
      contents = replaceOnce(contents, 'if (preambleMetaRaw) {', 'if (preambleMetaRaw !== undefined) {');
      contents = replaceOnce(contents, 'meta = JSON.parse(preambleMetaRaw);', `meta = JSON.parse(preambleMetaRaw);
if (!meta || typeof meta !== 'object' || Array.isArray(meta) || ('typeId' in meta && typeof meta.typeId !== 'string')) {
  throw new Error('Invalid backup metadata');
}`);
      contents = replaceOnce(contents, '// ignore JSON parse errors',
        'throw new Error(`Backup: Invalid metadata in ${backupResource}`, { cause: error });');
    }
    if (path === join(upstream, 'src/vs/workbench/services/workingCopy/common/workingCopyHistoryService.ts')) {
      // 本地历史是用户恢复数据；同一解析器保护定向读取和全部历史枚举。
      contents = replaceOnce(contents, 'export class WorkingCopyHistoryModel {', `function parseHistoryEntries(raw: string, location: URI, resource?: URI): ISerializedWorkingCopyHistoryModel {
  try {
    const model: ISerializedWorkingCopyHistoryModel = JSON.parse(raw);
    if (!model || model.version !== 1 || typeof model.resource !== 'string' || !URI.parse(model.resource).scheme
      || (resource && model.resource !== resource.toString()) || !Array.isArray(model.entries)
      || model.entries.some(entry => !entry || !entry.id || typeof entry.id !== 'string' || !Number.isFinite(entry.timestamp)
        || (entry.source !== undefined && typeof entry.source !== 'string')
        || (entry.sourceDescription !== undefined && typeof entry.sourceDescription !== 'string'))) {
      throw new Error('Invalid local history format, version or resource');
    }
    return model;
  } catch (error) {
    throw new Error(\`Local History: Invalid entries in \${location}\`, { cause: error });
  }
}

export class WorkingCopyHistoryModel {`);
      contents = replaceOnce(contents,
        'let entryToReplace: IWorkingCopyHistoryEntry | undefined = undefined;',
        'await this.resolveEntriesOnce();\n\nlet entryToReplace: IWorkingCopyHistoryEntry | undefined = undefined;');
      contents = replaceOnce(contents,
        'async moveEntries(target: WorkingCopyHistoryModel, source: SaveSource, token: CancellationToken): Promise<void> {',
        'async moveEntries(target: WorkingCopyHistoryModel, source: SaveSource, token: CancellationToken): Promise<void> {\nawait Promise.all([this.resolveEntriesOnce(), target.resolveEntriesOnce()]);');
      contents = replaceOnce(contents,
        'serializedModel = JSON.parse((await this.fileService.readFile(historyEntriesListingFile)).value.toString());',
        'serializedModel = parseHistoryEntries((await this.fileService.readFile(historyEntriesListingFile)).value.toString(), historyEntriesListingFile, this.workingCopyResource);');
      // 两处读取都只将真实缺失当作空历史，拒读及格式错误向原消费者传播。
      for (const next of ['return serializedModel;', 'if (!rawEntries) {']) contents = replaceOnce(contents,
        `if (!this.isFileNotFound(error)) {\n\t\t\t\tthis.traceError(error);\n\t\t\t}\n\t\t}\n\n\t\t${next}`,
        `if (!this.isFileNotFound(error)) {\n\t\t\t\tthis.logService.error(error);\n\t\t\t\tthrow error;\n\t\t\t}\n\t\t}\n\n\t\t${next}`);
      contents = replaceOnce(contents,
        'const serializedModel: ISerializedWorkingCopyHistoryModel = JSON.parse((await this.fileService.readFile(joinPath(child.resource, WorkingCopyHistoryModel.ENTRIES_FILE))).value.toString());',
        'const location = joinPath(child.resource, WorkingCopyHistoryModel.ENTRIES_FILE);\nconst serializedModel = parseHistoryEntries((await this.fileService.readFile(location)).value.toString(), location);');
      contents = replaceOnce(contents, '// ignore - model might be missing or corrupt, but we need it',
        'if (!(error instanceof FileOperationError && error.fileOperationResult === FileOperationResult.FILE_NOT_FOUND)) throw error;');
      contents = replaceOnce(contents, '// ignore - history might be entirely empty',
        'if (!(error instanceof FileOperationError && error.fileOperationResult === FileOperationResult.FILE_NOT_FOUND)) {\nthis.logService.error(error);\nthrow error;\n}');
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/localHistory/browser/localHistoryCommands.ts')) {
      contents = replaceOnce(contents, 'resource?.scheme !== pathService.defaultUriScheme && resource?.scheme !== Schemas.vscodeUserData',
        "resource?.scheme !== pathService.defaultUriScheme && resource?.scheme !== 'backyard-file' && resource?.scheme !== Schemas.vscodeUserData");
      // 读取失败先结清原选择器；新建历史的异步接受错误交原对话框展示。
      for (const [declaration, read, disposable] of [
        ['const resources', 'new ResourceSet(await workingCopyHistoryService.getAll(cts.token))', 'resourcePickerDisposables'],
        ['const entries', 'await workingCopyHistoryService.getEntries(resource, cts.token)', 'entryPickerDisposables'],
      ]) contents = replaceOnce(contents, `${declaration} = ${read};`,
        `${declaration.replace('const', 'let')}: ${declaration === 'const resources' ? 'ResourceSet' : 'readonly IWorkingCopyHistoryEntry[]'};\ntry { ${declaration.replace('const ', '')} = ${read}; }\ncatch (error) { ${disposable}.dispose(); throw error; }`);
      contents = replaceOnce(contents, "inputBox.title = localize('createLocalHistoryEntryTitle',",
        "const dialogService = accessor.get(IDialogService);\ninputBox.title = localize('createLocalHistoryEntryTitle',");
      contents = replaceOnce(contents,
        'await workingCopyHistoryService.addEntry({ resource, source: inputBox.value }, CancellationToken.None);',
        'try { await workingCopyHistoryService.addEntry({ resource, source: entrySource }, CancellationToken.None); }\ncatch (error) { await dialogService.error(toErrorMessage(error)); }');
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/localHistory/browser/localHistoryTimeline.ts')) {
      contents = replaceOnce(contents, 'uri.scheme === this.pathService.defaultUriScheme || uri.scheme === Schemas.vscodeUserData',
        "uri.scheme === this.pathService.defaultUriScheme || uri.scheme === 'backyard-file' || uri.scheme === Schemas.vscodeUserData");
    }
    if (path === join(upstream, 'src/vs/workbench/services/history/browser/historyService.ts')) {
      // 已有稳定输入与 resolver 的项目资源沿原历史存储；不为最近记录另建账本。
      contents = replaceOnce(contents, "import { mainWindow } from '../../../../base/browser/window.js';",
        "import { mainWindow } from '../../../../base/browser/window.js';\n\nconst backyardHistorySchemes = new Set(['backyard-thread', 'backyard-file', 'backyard-source', 'backyard-git-comparison']);");
      contents = replaceOnce(contents, 'resource?.scheme === this.pathService.defaultUriScheme;',
        'resource?.scheme === this.pathService.defaultUriScheme || !!resource && backyardHistorySchemes.has(resource.scheme);');
      // Thread 与只读内容由原编辑器 resolver 管理，不要求虚假的文件系统 Provider 才能去重。
      contents = replaceOnce(contents, '!this.fileService.hasProvider(inputResource)) {',
        '!this.fileService.hasProvider(inputResource) && !backyardHistorySchemes.has(inputResource.scheme)) {');
    }
    if (path === join(upstream, 'src/vs/workbench/common/editor/textResourceEditorInput.ts')) {
      // 来源与更改已有稳定引用和原输入工厂；历史只保存引用，不复制模型正文。
      contents = replaceOnce(contents, '\n\toverride getName(): string {', `
  override toUntyped(): IUntypedEditorInput | undefined {
    if (this.resource.scheme !== 'backyard-source' && this.resource.scheme !== 'backyard-git-comparison') return super.toUntyped();
    return { resource: this.resource, label: this.getName(), description: this.getDescription(), options: { override: this.editorId } };
  }

\toverride getName(): string {`);
    }
    return contents;
}
