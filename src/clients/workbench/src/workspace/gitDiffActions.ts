import { workspaceFileRequestKey } from "./workspaceFiles.js";
import type { DiffEditorSelectionHunkToolbarContext } from '../../upstream/src/vs/editor/browser/widget/diffEditor/features/gutterFeature.js';
import { getCodeEditor, isDiffEditor } from '../../upstream/src/vs/editor/browser/editorBrowser.js';
import { Range } from '../../upstream/src/vs/editor/common/core/range.js';
import { TextModelText } from '../../upstream/src/vs/editor/common/model/textModelText.js';
import { TextEdit } from '../../upstream/src/vs/editor/common/core/edits/textEdit.js';
import type { IChange } from '../../upstream/src/vs/editor/common/diff/legacyLinesDiffComputer.js';
import type { URI } from '../../upstream/src/vs/base/common/uri.js';
import { CommandsRegistry, ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IFileService } from '../../upstream/src/vs/platform/files/common/files.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { getWorkbenchContribution } from '../../upstream/src/vs/workbench/common/contributions.js';
import { EditorResourceAccessor, EditorsOrder, SideBySideEditor } from '../../upstream/src/vs/workbench/common/editor.js';
import { MergeEditorInput } from '../../upstream/src/vs/workbench/contrib/mergeEditor/browser/mergeEditorInput.js';
import { MultiDiffEditorInput } from '../../upstream/src/vs/workbench/contrib/multiDiffEditor/browser/multiDiffEditorInput.js';
import { IQuickDiffModelService } from '../../upstream/src/vs/workbench/contrib/scm/browser/quickDiffModel.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { ITextFileService } from '../../upstream/src/vs/workbench/services/textfile/common/textfiles.js';
import { gatewayWorkspaceKey } from '../../../web/src/api/workspaceIdentity.js';
import { t } from '../../../shared/core/i18n/index.js';
import { GitComparisonDocuments, gitComparisonScheme, gitComparisonSource, gitRepositoryPath } from '../resources/gitComparisonDocuments.js';
import { gateway } from './agentApi.js';
import { runLocalGitAction } from './gitLocalActions.js';
import type { WorkspaceGitProvider } from './sourceControl.js';
import { workspaceFileExpectedRevision, workspaceFileSource } from './workspaceFiles.js';

export function closeGitDiffEditors(editors: IEditorService, provider: WorkspaceGitProvider,
  paths?: { staged: ReadonlySet<string>; working: ReadonlySet<string> },
): Promise<void> {
  const ownerKey = gatewayWorkspaceKey(provider.owner);
  const matches = (uri: URI | undefined) => {
    if (uri?.scheme !== gitComparisonScheme) return false;
    const source = gitComparisonSource(uri);
    if (source.repositoryId !== provider.repositoryId || gatewayWorkspaceKey(source) !== ownerKey) return false;
    if (!paths) return true;
    const affected = source.group === 'staged' ? paths.staged
      : source.group === 'unstaged' || source.group === 'untracked' ? paths.working : undefined;
    return affected?.has(gitRepositoryPath(source)) ?? false;
  };
  return editors.closeEditors(editors.getEditors(EditorsOrder.SEQUENTIAL).filter(({ editor }) => {
    if (editor.isDirty()) return false;
    if (editor instanceof MultiDiffEditorInput) {
      const entries = editor.resources.get() ?? editor.initialResources;
      return !!entries?.length && entries.every(item => matches(item.originalUri) || matches(item.modifiedUri));
    }
    const pair = EditorResourceAccessor.getCanonicalUri(editor, { supportSideBySide: SideBySideEditor.BOTH });
    return !!pair && !('scheme' in pair) && (matches(pair.primary) || matches(pair.secondary));
  }), { preserveFocus: true });
}

// 选区取当前原生 Diff 的映射；只把经核对的结果交给实际 index 或原文本文件 writer。
for (const id of ['git.diff.stageHunk', 'git.diff.stageSelection', 'git.stageSelectedRanges',
  'git.unstageSelectedRanges', 'git.revertSelectedRanges'] as const) {
  CommandsRegistry.registerCommand(id, async (accessor, context?: DiffEditorSelectionHunkToolbarContext) => {
    const editors = accessor.get(IEditorService), files = accessor.get(IFileService);
    const textFiles = accessor.get(ITextFileService), notifications = accessor.get(INotificationService);
    const editor = editors.activeTextEditorControl;
    if (!isDiffEditor(editor)) return;
    const pair = editor.getModel();
    if (!pair) return;
    const { original, modified } = pair;
    if (original.uri.scheme !== gitComparisonScheme) return;
    const source = gitComparisonSource(original.uri);
    const unstage = id === 'git.unstageSelectedRanges', revert = id === 'git.revertSelectedRanges';
    const documents = getWorkbenchContribution<GitComparisonDocuments>(GitComparisonDocuments.ID);
    const base = documents.revision(original.uri);
    const right = unstage ? documents.revision(modified.uri) : workspaceFileExpectedRevision(files, modified.uri);
    if (!base || !right || source.side !== 'original' || source.originalRepositoryPath ||
      (unstage ? source.group !== 'staged' : source.group !== 'unstaged' || !source.worktreeFile) ||
      (context && (context.originalUri.toString() !== original.uri.toString() || context.modifiedUri.toString() !== modified.uri.toString()))) {
      throw new Error(t('workbench.git.selectionChanged'));
    }
    const modifiedEditor = editor.getModifiedEditor();
    const selections = modifiedEditor.getSelections() ?? [];
    const diff = editor.getDiffComputationResult();
    if (!context && (!diff || diff.quitEarly)) throw new Error(t('workbench.git.selectionChanged'));
    const mapping = context?.mapping.innerChanges ?? diff?.changes2.flatMap(change => {
      if (id === 'git.diff.stageHunk') return change.modified.contains(modifiedEditor.getPosition()?.lineNumber ?? 0)
        ? change.withInnerChangesFromLineRanges().innerChanges ?? [] : [];
      const ranges = revert ? change.withInnerChangesFromLineRanges().innerChanges : change.innerChanges;
      return (ranges ?? []).filter(item => selections.some(selection => Range.areIntersecting(item.modifiedRange, selection)
        || (item.modifiedRange.isEmpty() && selection.containsPosition(item.modifiedRange.getStartPosition()))));
    }) ?? [];
    if (!context && !mapping.length) {
      notifications.info(t('workbench.git.selectionEmpty'));
      return;
    }
    const version = modified.getVersionId(), originalVersion = original.getVersionId();
    const leftText = new TextModelText(original), rightText = new TextModelText(modified);
    const edits = mapping.map(change => unstage || revert
      ? change.flip().toTextEdit(leftText) : change.toTextEdit(rightText));
    const content = revert ? undefined : context?.originalWithModifiedChanges
      ?? new TextEdit(edits).apply(unstage ? rightText : leftText);
    const receipt = await runLocalGitAction(source, { action: revert ? 'verify_revert_selection' : unstage ? 'unstage_selection' : 'stage_selection',
      repository_id: source.repositoryId, repository_paths: [gitRepositoryPath(source)],
      selection: { base_revision: base, modified_revision: right, content } });
    if (revert) {
      if (editors.activeTextEditorControl !== editor || original.isDisposed() || modified.isDisposed()
        || original.getVersionId() !== originalVersion || modified.getVersionId() !== version
        || workspaceFileExpectedRevision(files, modified.uri) !== right) throw new Error(t('workbench.git.selectionChanged'));
      modifiedEditor.pushUndoStop();
      if (!modifiedEditor.executeEdits('git.revertSelectedRanges', edits, selections)) throw new Error(t('workbench.git.selectionChanged'));
      modifiedEditor.pushUndoStop();
      if (!await textFiles.save(modified.uri)) throw new Error(t('workbench.git.selectionSaveFailed'));
      return;
    }
    if (!receipt.selection) throw new Error(t('workbench.git.outcomeUnknown'));
    documents.replaceSide(unstage ? modified.uri : original.uri, unstage ? right : base,
      receipt.selection.content, receipt.selection.revision);
  });
}

for (const id of ['git.stageChange', 'git.revertChange']) {
  CommandsRegistry.registerCommand(id, async (accessor, resource: URI, changes: IChange[], index: number) => {
    const editors = accessor.get(IEditorService), files = accessor.get(IFileService);
    const service = accessor.get(IQuickDiffModelService), textFiles = accessor.get(ITextFileService);
    const notifications = accessor.get(INotificationService);
    if (!resource || !changes?.[index]) return;
    // Peek 和文件编辑器共享文本模型。沿菜单传入的资源找到原文件编辑器。
    const editor = editors.visibleTextEditorControls.map(getCodeEditor)
      .find(control => control?.getModel()?.uri.toString() === resource.toString());
    const model = editor?.getModel();
    const reference = service.createQuickDiffModelReference(resource);
    try {
      if (!editor || !model || !reference) throw new Error(t('workbench.git.selectionChanged'));
      const version = model.getVersionId();
      const quick = reference.object;
      const diff = quick.getQuickDiffResults().find(result => result.providerId === 'git.quickDiffProvider');
      const sameChanges = diff?.changes.length === changes.length && diff.changes.every((row, offset) => {
        const other = changes[offset];
        return row.originalStartLineNumber === other.originalStartLineNumber && row.originalEndLineNumber === other.originalEndLineNumber
          && row.modifiedStartLineNumber === other.modifiedStartLineNumber && row.modifiedEndLineNumber === other.modifiedEndLineNumber;
      });
      const pair = diff && quick.getDiffEditorModel(diff.original);
      if (!diff || !pair || !sameChanges || quick.changesVersionId !== version) throw new Error(t('workbench.git.selectionChanged'));
      const source = gitComparisonSource(diff.original);
      const documents = getWorkbenchContribution<GitComparisonDocuments>(GitComparisonDocuments.ID);
      const base = documents.revision(diff.original), onDisk = workspaceFileExpectedRevision(files, resource);
      if (source.group !== 'baseline' || !base || !onDisk) throw new Error(t('workbench.git.selectionChanged'));
      const revert = id === 'git.revertChange';
      const left = new TextModelText(pair.original), right = new TextModelText(model);
      const range = diff.changes2[index].toRangeMapping();
      const edit = revert ? range.flip().toTextEdit(left) : range.toTextEdit(right);
      await runLocalGitAction(source, { action: revert ? 'verify_revert_selection' : 'stage_selection',
        repository_id: source.repositoryId, repository_paths: [gitRepositoryPath(source)],
        selection: { base_revision: base, modified_revision: onDisk, content: revert ? undefined : new TextEdit([edit]).apply(left) } });
      if (revert) {
        if (editor.getModel() !== model || model.getVersionId() !== version || workspaceFileExpectedRevision(files, resource) !== onDisk) {
          throw new Error(t('workbench.git.selectionChanged'));
        }
        editor.pushUndoStop();
        if (!editor.executeEdits(id, [edit])) throw new Error(t('workbench.git.selectionChanged'));
        editor.pushUndoStop();
        if (!await textFiles.save(resource)) throw new Error(t('workbench.git.selectionSaveFailed'));
      }
    } catch (error) {
      // Peek 的 ActionRunner 只根据错误决定是否关闭，命令负责显示失败原因。
      notifications.error(error instanceof Error ? error : String(error));
      throw error;
    } finally { reference?.dispose(); }
  });
}

for (const id of ['git.acceptMerge', 'git.runGitMerge', 'git.runGitMergeDiff3']) {
  CommandsRegistry.registerCommand(id, async accessor => {
    const editors = accessor.get(IEditorService);
    const editor = editors.activeEditor;
    if (!(editor instanceof MergeEditorInput) || editor.base.scheme !== gitComparisonScheme) return;
    const source = gitComparisonSource(editor.base);
    const file = workspaceFileSource(editor.result);
    if (source.group !== 'conflict' || file.gatewayId !== source.gatewayId || file.workspaceId !== source.workspaceId
      || file.path !== source.path) {
      throw new Error(t('workbench.git.ownerMismatch'));
    }
    if (id !== 'git.acceptMerge') {
      const { model: { resultTextModel: result } } = await editor.resolve();
      const version = result.getVersionId();
      const query = new URLSearchParams({ repository_id: source.repositoryId, repository_root: source.repositoryRoot,
        path: source.path, diff3: String(id === 'git.runGitMergeDiff3') });
      const merged = await gateway.request<string>('/api/v1/workspace/git/merge-preview?' + query, {}, workspaceFileRequestKey(source, editor.base));
      if (editors.activeEditor !== editor || result.isDisposed() || result.getVersionId() !== version) {
        throw new Error(t('workbench.git.selectionChanged'));
      }
      result.pushStackElement();
      result.pushEditOperations(null, [{ range: result.getFullModelRange(), text: merged }], () => null);
      result.pushStackElement();
      return;
    }
    const commands = accessor.get(ICommandService);
    const receipt = await commands.executeCommand<{ successful: boolean }>('mergeEditor.acceptMerge');
    if (receipt?.successful) {
      await runLocalGitAction(source, { action: 'stage', repository_paths: [gitRepositoryPath(source)], repository_id: source.repositoryId });
      await commands.executeCommand('workbench.view.scm');
    }
});
}
