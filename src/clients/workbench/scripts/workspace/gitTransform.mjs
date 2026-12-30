import { join } from 'node:path';

export const gitCommandsPath = 'extensions/git/src/commands.ts';
export const gitImplementationPath = 'extensions/git/src/git.ts';
export const gitModelPath = 'extensions/git/src/model.ts';
export const gitSourceControlPath = 'extensions/git/src/sourceControl.ts';
export const gitRepositoryPath = 'extensions/git/src/repository.ts';
export const gitPostCommitPath = 'extensions/git/src/postCommitCommands.ts';
export const gitStatusbarPath = 'extensions/git/src/statusbar.ts';
export const gitActionButtonPath = 'extensions/git/src/actionButton.ts';
export const gitArtifactProviderPath = 'extensions/git/src/artifactProvider.ts';
export const gitTimelineProviderPath = 'extensions/git/src/timelineProvider.ts';
export const gitBlamePath = 'extensions/git/src/blame.ts';
export const gitDiagnosticsPath = 'extensions/git/src/diagnostics.ts';
export const gitCloneManagerPath = 'extensions/git/src/cloneManager.ts';
export const gitMultiDiffSourcePath = 'src/vs/workbench/contrib/multiDiffEditor/browser/scmMultiDiffSourceResolver.ts';
export const gitMultiDiffTemplatePath = 'src/vs/editor/browser/widget/multiDiffEditor/diffEditorItemTemplate.ts';
export const gitMultiDiffFileListPath = 'src/vs/workbench/contrib/multiDiffEditor/browser/multiDiffEditorFileList.ts';
export const builtinScannerPath = 'src/vs/workbench/services/extensionManagement/browser/builtinExtensionsScannerService.ts';
const refresh = 'git.refresh';
const openParents = 'git.openRepositoriesInParentFolders';
const manageUnsafe = 'git.manageUnsafeRepositories';
const localCommands = ['git.init', 'git.stage', 'git.stageAll', 'git.stageAllTracked', 'git.stageAllUntracked', 'git.stageAllMerge',
  'git.unstage', 'git.unstageAll', 'git.commit', 'git.undoCommit', 'git.checkout', 'git.branch',
  'git.clean', 'git.cleanAll', 'git.cleanAllTracked', 'git.cleanAllUntracked', 'git.createWorktree', 'git.openWorktree',
  'git.deleteWorktree', 'git.deleteWorktree2', 'git.migrateWorktreeChanges',
  'git.openRepository', 'git.reopenClosedRepositories', 'git.close', 'git.closeOtherRepositories', 'git.openWorktreeInNewWindow',
  'git.merge', 'git.mergeAbort', 'git.rebase', 'git.rebaseAbort', 'git.cherryPick', 'git.cherryPickAbort',
  'git.renameBranch', 'git.deleteBranch', 'git.openFile', 'git.openFile2', 'git.openHEADFile', 'git.openChange',
  'git.branchFrom', 'git.checkoutDetached', 'git.createTag', 'git.deleteTag',
  'git.openAllChanges', 'git.viewChanges', 'git.viewStagedChanges', 'git.viewUntrackedChanges', 'git.stageFile', 'git.unstageFile', 'git.ignore',
  'git.rename', 'git.delete', 'git.revealInExplorer', 'git.openMergeEditor', 'git.compareWithWorkspace', 'git.showOutput',
  'git.commitMessageAccept', 'git.commitMessageDiscard', 'git.restoreCommitTemplate',
  'git.closeAllDiffEditors', 'git.closeAllUnmodifiedEditors'];
const networkCommands = ['git.fetch', 'git.fetchAll', 'git.fetchPrune', 'git.fetchRef', 'git.pull', 'git.pullRef', 'git.pullRebase',
  'git.push', 'git.pushRef', 'git.pushForce', 'git.sync', 'git.syncRebase', 'git.publish',
  'git.pullFrom', 'git.pushTo', 'git.pushToForce', 'git.pushWithTags', 'git.pushWithTagsForce', 'git.pushTags',
  'git.addRemote', 'git.removeRemote', 'git.deleteRemoteBranch', 'git.deleteRemoteTag'];
const cloneCommands = ['git.clone', 'git.cloneRecursive'];
const stashCommands = ['git.stash', 'git.stashStaged', 'git.stashIncludeUntracked', 'git.stashApply', 'git.stashApplyLatest',
  'git.stashPop', 'git.stashPopLatest', 'git.stashDrop', 'git.stashDropAll', 'git.stashView',
  'git.stashApplyEditor', 'git.stashPopEditor', 'git.stashDropEditor'];
const diffCommands = ['git.diff.stageHunk', 'git.diff.stageSelection'];
const quickDiffCommands = ['git.stageChange', 'git.revertChange'];
const rangeCommands = ['git.stageSelectedRanges', 'git.unstageSelectedRanges', 'git.revertSelectedRanges'];
const acceptMerge = 'git.acceptMerge';
const mergeCommands = [acceptMerge, 'git.runGitMerge', 'git.runGitMergeDiff3'];
const historyItemCommands = ['git.graph.cherryPick', 'git.graph.checkout', 'git.graph.checkoutDetached', 'git.graph.compareRef',
  'git.graph.compareWithRemote', 'git.graph.compareWithMergeBase', 'git.copyCommitId', 'git.copyCommitMessage', 'git.createTag', 'git.branch'];
const historyRefCommands = ['git.graph.deleteBranch', 'git.graph.deleteTag'];
const timelineCommands = ['git.timeline.openDiff', 'git.timeline.copyCommitId', 'git.timeline.copyCommitMessage',
  'git.timeline.selectForCompare', 'git.timeline.compareWithSelected', 'git.timeline.viewCommit'];
const blameCommands = ['git.blame.toggleEditorDecoration', 'git.blame.toggleStatusBarItem', 'git.viewCommit'];
const blameSettings = ['git.blame.editorDecoration.enabled', 'git.blame.editorDecoration.template',
  'git.blame.editorDecoration.disableHover', 'git.blame.statusBarItem.enabled', 'git.blame.statusBarItem.template',
  'git.blame.ignoreWhitespace'];
const isCommitVariant = id => /^git\.commit(?:Amend|Signed|Staged|All|Empty|NoVerify)(?:Amend|Signed|NoVerify)*$/.test(id);

export function transformGitArtifacts(source) {
  const refs = source.match(/function sortRefByName\([^\n]+\{[\s\S]*?\r?\n\}/)?.[0];
  const worktrees = source.match(/function sortByWorktreeTypeAndNameAsc\([^\n]+\{[\s\S]*?\r?\n\}/)?.[0];
  const groups = source.match(/this\._groups = (\[\s*\{ id: 'branches',[\s\S]*?\]);/)?.[1];
  if (!refs || !worktrees || !groups) throw new Error('固定 Code OSS 的 Git 仓库工件已变更');
  return source.slice(0, source.indexOf('import ')) + `
type Ref = { name?: string };
type Worktree = { main: boolean; name: string };
export ${refs}
export ${worktrees}
export function gitArtifactGroups<T>(translate: (message: string) => string, Icons: Record<'branch' | 'stash' | 'tag' | 'worktree', T>) {
  return ${groups.replaceAll('l10n.t(', 'translate(')};
}
`;
}

export function transformGitTimeline(source) {
  const paging = source.match(/export function getWorkspaceTimelinePage[^\n]+\{[\s\S]*?\r?\n\}/)?.[0];
  if (!paging) throw new Error('固定 Code OSS 的 Git 时间线分页已变更');
  return source.slice(0, source.indexOf('import ')) + paging;
}

export function transformGitBlame(source) {
  const formatting = source.match(/return template\.replace\([\s\S]*?\r?\n\t\t\}\);/)?.[0];
  if (!formatting) throw new Error('固定 Code OSS 的 Git Blame 模板已变更');
  return source.slice(0, source.indexOf('import ')) + `
type BlameInformationTemplateTokens = Record<string, string>;
export function gitBlameText(template: string, templateTokens: BlameInformationTemplateTokens): string {
  ${formatting}
}
`;
}

export function transformGitDiagnostics(source) {
  const codes = source.match(/export enum DiagnosticCodes \{[\s\S]*?\r?\n\}/)?.[0];
  const whitespace = source.match(/if \((\/[^\n]+\/\.test\(document\.getText\(\)\))\) \{/)?.[1];
  const message = source.match(/const lineLengthMessage = [\s\S]*?;/)?.[0];
  const wrap = source.match(/const lineSegments: string\[\] = \[\];[\s\S]*?return lineSegments;/)?.[0];
  if (!codes || !whitespace || !message || !wrap) throw new Error('固定 Code OSS 的 Git 提交输入诊断已变更');
  return source.slice(0, source.indexOf('import ')) + `
${codes}
export function gitWhitespaceMessage(text: string): boolean {
  return ${whitespace.replace('document.getText()', 'text')};
}
export function gitLineLengthMessage(charactersOver: number, threshold: number,
  translate: (message: string, ...values: number[]) => string): string {
  ${message.replaceAll('l10n.t(', 'translate(')}
  return lineLengthMessage;
}
export function gitWrapMessageLine(text: string, lineLengthThreshold: number): string[] {
  const lineText = text.trim();
  ${wrap.replace('const lineText = document.lineAt(line).text.trim();', '')}
}
`;
}

// 固定版 CommandCenter 混入了 Node 的 os/path 及会导入 fs、child_process 的 Git/Repository。
// 第一片保留原方法体，替换的只是装饰器注册和参数的目标仓库接口。
export function transformGitCommands(source) {
  const match = source.match(/\t@command\('git\.refresh', \{ repository: true \}\)\r?\n\tasync refresh\(repository: Repository\): Promise<void> (\{[\s\S]*?\r?\n\t\})/);
  const parent = source.match(/\t@command\('git\.openRepositoriesInParentFolders'\)\r?\n\tasync openRepositoriesInParentFolders\(\): Promise<void> (\{[\s\S]*?\r?\n\t\})/);
  const repoItem = source.match(/class RepositoryItem implements QuickPickItem \{[\s\S]*?\r?\n\}/);
  const reopen = source.match(/\tasync reopenClosedRepositories\(\): Promise<void> (\{[\s\S]*?\r?\n\t\})/);
  const unsafe = source.match(/\tasync manageUnsafeRepositories\(\): Promise<void> (\{[\s\S]*?\r?\n\t\})/);
  const compareLabel = source.match(/function compareRepositoryLabel\(repositoryRoot1: string, repositoryRoot2: string\): number \{[\s\S]*?\r?\n\}/);
  const branchName = source.match(/function sanitizeBranchName\([^\n]*\{[\s\S]*?\r?\n\}/);
  const worktreeName = source.match(/const worktreeName = (\(\(branch \?\? commitish\)[\s\S]*?\));/);
  const localGroup = ['stageAll', 'stageAllTracked', 'stageAllUntracked', 'unstageAll'].map(name => {
    const body = source.match(new RegExp(`\\tasync ${name}\\(repository: Repository\\): Promise<void> (\\{[\\s\\S]*?\\r?\\n\\t\\})`))?.[1];
    if (!body) throw new Error(`固定 Code OSS 的 Git 命令接缝已变更：${name}`);
    return `export async function ${name}(repository: GroupRepository, ${name === 'stageAll' ? 'config' : '_config'}?: GitConfig): Promise<void> ${body
      .replace("const config = workspace.getConfiguration('git', Uri.file(repository.root));", '')
      .replace("config.get<'mixed' | 'separate' | 'hidden'>('untrackedChanges')", "config?.get('untrackedChanges')")}`;
  });
  const smart = source.match(/\/\/ no changes, and the user has not configured to commit all in this case([\s\S]*?)\r?\n\t\t\}/);
  const stageWarning = source.match(/const message = unresolved\.length > 1[\s\S]*?(?=\r?\n\t\t\tif \(pick !== yes\))/)?.[0];
  const stageDeletion = source.match(/\tprivate async _stageDeletionConflict[\s\S]*?(if \(resource\.type === Status\.DELETED_BY_THEM\)[\s\S]*?)\r?\n\t\}/)?.[1];
  if (!stageWarning || !stageDeletion) throw new Error('固定 Code OSS 的 Git 冲突暂存接缝已变更');
  const emptyCommit = source.match(/\t\tconst shouldPrompt = config\.get<boolean>\('confirmEmptyCommits'\)[\s\S]*?(?=\r?\n\t\tawait this\.commitWithAnyInput\(repository, \{ empty: true)/)?.[0];
  const noVerify = source.match(/\t\tif \(opts\.noVerify\) \{([\s\S]*?)\r?\n\t\t\}/)?.[1];
  const protection = source.match(/\t\tconst branchProtectionPrompt = [\s\S]*?(?=\r?\n\r?\n\t\tawait repository\.commit\(message, opts\);)/)?.[0];
  const diagnostics = source.match(/\tconst diagnostics: Map<Uri, number> = new Map\(\);[\s\S]*?\r?\n\treturn false;\r?\n\}/)?.[0];
  const commitVariants = [...source.matchAll(/@command\('(git\.commit\w+)', \{ repository: true \}\)\s+async \w+\(repository: Repository\): Promise<void> \{\s+await this\.(?:commitWithAnyInput\(repository, \{ ([\w: ,]+) \}|_commitEmpty\(repository(, true)?)(?:\));\s+\}/g)]
    .filter(([_, id]) => isCommitVariant(id))
    .map(([, id, options, skip]) => `  ${JSON.stringify(id)}: { ${options ?? (skip ? 'empty: true, noVerify: true' : 'empty: true')} },`);
  const sync = source.match(/\t\tconst shouldPrompt = !isReadonly[\s\S]*?\r?\n\t\tawait repository\.sync\(HEAD, rebase\);/)?.[0];
  const force = source.match(/\t\tif \(pushOptions\.forcePush\) \{([\s\S]*?)\r?\n\t\t\}/)?.[1];
  const undo = source.match(/\t\tif \(commit\.parents\.length > 1\) \{[\s\S]*?\r?\n\t\t\}/)?.[0];
  const checkoutItems = source.match(/abstract class CheckoutCommandItem implements QuickPickItem \{[\s\S]*?class CheckoutDetachedItem extends CheckoutCommandItem \{[\s\S]*?\r?\n\}/)?.[0];
  const checkoutTypes = source.match(/\tlet checkoutTypes: string\[\];[\s\S]*?(?=\r?\n\tconst refs = await repository\.getRefs)/)?.[0];
  const tagName = source.match(/const name = (inputTagName\.replace\([^\n]+\));/)?.[1];
  const remoteName = source.match(/function sanitizeRemoteName\([^\n]*\{[\s\S]*?\r?\n\}/)?.[0];
  const stashItem = source.match(/class StashItem implements QuickPickItem \{[\s\S]*?\r?\n\}/)?.[0];
  const worktreeItems = source.match(/class WorktreeItem implements QuickPickItem \{[\s\S]*?class WorktreeDeleteItem extends WorktreeItem \{[\s\S]*?\r?\n\}/)?.[0];
  const openChanges = source.match(/\tasync openChanges\(repository: Repository\): Promise<void> (\{[\s\S]*?\r?\n\t\})/)?.[1];
  const viewResourceGroupChanges = source.match(/\tprivate async _viewResourceGroupChanges\(repository: Repository, resourceGroup: GitResourceGroup\): Promise<void> (\{[\s\S]*?\r?\n\t\})/)?.[1];
  if (!openChanges || !viewResourceGroupChanges) throw new Error('固定 Code OSS 的 Git 批量查看接缝已变更');
  if (!checkoutItems || !checkoutTypes || !tagName || !stashItem || !remoteName || !worktreeItems) {
    throw new Error('固定 Code OSS 的 Git 签出、远端、标签、储藏或工作树接缝已变更');
  }
  const refItems = ['RefItemSeparator', 'RefItem', 'BranchItem', 'RebaseUpstreamItem', 'RefProcessor', 'RefItemsProcessor'].map(name => {
    const body = source.match(new RegExp(`class ${name} (?:implements|extends|\\{)[\\s\\S]*?\\r?\\n\\}`))?.[0];
    if (!body) throw new Error(`固定 Code OSS 的 Git 引用选择接缝已变更：${name}`);
    return body.replaceAll('l10n.t(', 'translate(').replace('extends RebaseItem', 'extends BranchItem')
      .replace(/\s*private _buttons\?[\s\S]*?(?=\n\tconstructor)/, '')
      .replace('protected readonly repository: Repository,', 'protected readonly current: string | undefined, protected readonly upstream: string | undefined,')
      .replace('const config = workspace.getConfiguration(\'git\', Uri.file(repository.root));', '')
      .replace("config.get<number>('commitShortHashLength', 7)", 'hashLength')
      .replaceAll('this.repository.HEAD?.name', 'this.current').replaceAll('this.repository.HEAD.name', 'this.current')
      .replace('this.repository.HEAD?.upstream', 'this.upstream')
      .replace('${this.repository.HEAD.upstream.remote}/${this.repository.HEAD.upstream.name}', '${this.upstream}')
      .replace('QuickPickItem[] {', 'RefPick[] {')
      .replace('number): QuickPickItem }', 'number): RefItem }')
      .replace('const result: QuickPickItem[]', 'const result: RefPick[]');
  }).join('\n');
  const discardMethods = ['_cleanAll', '_cleanTrackedChanges', '_cleanUntrackedChanges'].map(name => {
    const body = source.match(new RegExp(`\\tprivate async ${name}\\(resources: Resource\\[\\]\\): Promise<void> (\\{[\\s\\S]*?\\r?\\n\\t\\})`))?.[1];
    if (!body) throw new Error(`固定 Code OSS 的 Git 丢弃接缝已变更：${name}`);
    return `async function ${name}<R extends DiscardResource>(resources: R[], prompt: DiscardPrompt, translate: GitTranslate): Promise<R[] | undefined> ${body
      .replaceAll('l10n.t(', 'translate(').replaceAll('window.showWarningMessage(', 'prompt(')
      .replaceAll('path.basename(', 'getRepositoryLabel(').replaceAll('.resourceUri.fsPath', '.resourceUri')
      .replaceAll('this.getDiscardUntrackedChangesDialogDetails(resources)', 'getDiscardUntrackedChangesDialogDetails(resources, translate)')
      .replaceAll('this.getDiscardUntrackedChangesDialogDetails(untrackedResources)', 'getDiscardUntrackedChangesDialogDetails(untrackedResources, translate)')
      .replace(/await this\.(_cleanTrackedChanges|_cleanUntrackedChanges)\(resources\);/g, 'return $1(resources, prompt, translate);')
      .replace(/const resourceUris = resources\.map\(r => r\.resourceUri\);\r?\n\s*await this\.runByRepository\(resourceUris, async \(repository, resources\) => repository\.clean\(resources\)\);/, 'return resources;')}`;
  });
  const discardDetails = source.match(/\tprivate getDiscardUntrackedChangesDialogDetails\(resources: Resource\[\]\): \[string, string, string\] (\{[\s\S]*?\r?\n\t\})/)?.[1];
  if (!discardDetails) throw new Error('固定 Code OSS 的 Git 丢弃对话框已变更');
  if (!branchName || !worktreeName || !smart || !sync || !force || !undo) throw new Error('固定 Code OSS 的 Git 分支、工作树或提交、网络确认接缝已变更');
  if (!emptyCommit || !noVerify || !protection || !diagnostics || commitVariants.length !== 19) throw new Error('固定 Code OSS 的 Git 提交变体接缝已变更');
  if (!match || !parent || !reopen || !unsafe || !repoItem || !compareLabel) throw new Error('固定 Code OSS 的 Git 命令接缝已变更');
  return `${source.slice(0, source.indexOf('*/') + 2)}
type QuickPickItem = { label: string; description?: string; kind?: -1 };
const QuickPickItemKind = { Separator: -1 } as const;
type QuickPickItemKind = -1;
export function sanitizeTagName(inputTagName: string): string { return ${tagName}; }
export ${remoteName}
export function gitStashPick<S extends { index: number; description: string }>(stash: S, getStashDescription: (value: S) => string) {
  type Stash = S;
  ${stashItem}
  return new StashItem(stash);
}
export function gitWorktreePick<T extends { name: string; native_root: string; branch?: string | null;
  commit?: string | null; subject?: string | null }>(item: T, hashLength: number, translate: GitTranslate, remove: boolean) {
  type Worktree = { name: string; path: string; detached: boolean; ref: string; commitDetails?: { hash: string; message: string } };
  ${worktreeItems.replace(/\r?\n\tasync run\([\s\S]*?\r?\n\t\}/, '').replaceAll('l10n.t(', 'translate(')
    .replace('return coalesce([', 'return [').replace("]).join(", "].filter(Boolean).join(")}
  const Item = remove ? WorktreeDeleteItem : WorktreeItem;
  const pick = new Item({ name: item.name, path: item.native_root, detached: !item.branch,
    ref: item.branch ? 'refs/heads/' + item.branch : item.commit ?? '',
    commitDetails: item.commit ? { hash: item.commit, message: item.subject ?? '' } : undefined }, hashLength);
  return { label: pick.label, description: pick.description, detail: pick instanceof WorktreeDeleteItem ? pick.detail : undefined, item };
}
export function gitCheckoutActions(translate: GitTranslate) {
  ${checkoutItems.replaceAll('l10n.t(', 'translate(')}
  return [
    { action: 'branch', label: new CreateBranchItem().label, alwaysShow: true },
    { action: 'branchFrom', label: new CreateBranchFromItem().label, alwaysShow: true },
    { action: 'checkoutDetached', label: new CheckoutDetachedItem().label, alwaysShow: true },
  ] as const;
}
export function gitCheckoutTypes(checkoutTypeConfig: string | string[] | undefined, detached: boolean) {
  ${checkoutTypes}
  return checkoutTypes;
}
export function gitRefPicks<T extends { id: string; revision?: string | null; author?: string | null;
  subject?: string | null; timestamp?: number | null }>(
  refs: T[], options: { kinds: readonly string[]; omitCurrent?: string; omitUpstream?: T | null; rebaseUpstream?: T | null;
    branchRows?: boolean | 'all'; noSeparators?: boolean }, hashLength: number,
  translate: GitTranslate, fromNow: (date: number, appendAgoLabel?: boolean, useFullTimeWords?: boolean) => string,
) {
  enum RefType { Head, RemoteHead, Tag }
  type Ref = { type: RefType; name: string; commit?: string; remote?: string; commitDetails?: {
    commitDate?: number; authorName?: string; message?: string;
  } };
  type Branch = Ref & { ahead?: number; behind?: number };
  type RefPick = RefItem | RefItemSeparator;
  ${refItems}
  const toRef = (ref: T): Ref => {
    const [, scope] = ref.id.split('/');
    return { type: scope === 'heads' ? RefType.Head : scope === 'remotes' ? RefType.RemoteHead : RefType.Tag,
      name: ref.id.slice(6 + scope.length), commit: ref.revision ?? undefined,
      commitDetails: ref.timestamp ? { commitDate: ref.timestamp, authorName: ref.author ?? undefined, message: ref.subject ?? undefined } : undefined };
  };
  const { kinds, omitCurrent, omitUpstream, rebaseUpstream, branchRows } = options;
  const types = { local: RefType.Head, remote: RefType.RemoteHead, tags: RefType.Tag };
  const processors = kinds.filter((type): type is keyof typeof types => Object.hasOwn(types, type))
    .map(type => new RefProcessor(types[type], branchRows === 'all' || branchRows && type === 'local' ? BranchItem : RefItem));
  const items = new RefItemsProcessor(omitCurrent, omitUpstream ? toRef(omitUpstream).name : undefined, processors,
    { skipCurrentBranch: !!omitCurrent, skipCurrentBranchRemote: !!omitUpstream }).processRefs(refs.map(toRef));
  if (rebaseUpstream) items.unshift(new RebaseUpstreamItem(toRef(rebaseUpstream), hashLength));
  const byId = new Map(refs.map(ref => [ref.id, ref]));
  return items.filter(item => !options.noSeparators || !(item instanceof RefItemSeparator))
    .map(item => item instanceof RefItemSeparator ? { type: 'separator' as const, label: item.label }
    : { label: item.label, description: item.description, detail: item.detail, ref: byId.get(item.refId) });
}
function getRepositoryLabel(path: string): string { return path.split(/[\\\\/]/).at(-1) || path; }
${repoItem[0]}
${compareLabel[0]}
export ${branchName[0]}
export function gitWorktreeName(branch: string | undefined, commitish: string, branchPrefix: string): string {
  return ${worktreeName[1]};
}
type GroupResource = { resourceUri: string; type: string };
export async function openAllGitChanges<R>(
  repository: { workingTreeChanges: { resourceUri: R; type: string }[]; untrackedChanges: { resourceUri: R; type: string }[] },
  open: (uri: R) => Promise<unknown>,
): Promise<void> {
  const Status = { DELETED: 'D', DELETED_BY_THEM: 'UD', DELETED_BY_US: 'DU', BOTH_DELETED: 'DD' };
  ${openChanges.slice(1, -1).replace(/void commands\.executeCommand\([\s\S]*?\);/, 'await open(resource.resourceUri);')}
}
export async function viewGitGroupChanges<R>(
  repository: { root: R; sourceControl: { label: string } },
  resourceGroup: { id: string; label: string; resourceStates: readonly unknown[] },
  open: (title: string, repositoryUri: R, groupId: string) => Promise<unknown>,
  info: (message: string) => void, translate: GitTranslate,
): Promise<void> ${viewResourceGroupChanges.replaceAll('window.showInformationMessage(l10n.t(', 'info(translate(')
    .replace(/await commands\.executeCommand\('_workbench\.openScmMultiDiffEditor', \{[\s\S]*?\}\);/,
      'await open(`\${repository.sourceControl.label}: \${resourceGroup.label}`, repository.root, resourceGroup.id);')}
type GroupRepository = {
  workingTreeChanges: GroupResource[];
  untrackedChanges: GroupResource[];
  add(paths: string[], options?: { update: boolean }): Promise<void>;
  revert(paths: string[]): Promise<void>;
};
const Status = { UNTRACKED: 'untracked', IGNORED: 'ignored', DELETED: 'deleted' } as const;
type GitConfig = { get<T>(setting: string): T; update(setting: string, value: boolean, global: boolean): Promise<void> };
${localGroup.join('\n')}
type DiscardResource = { resourceUri: string; type: string };
type GitTranslate = (message: string, ...values: (string | number)[]) => string;
type DiscardPrompt = (message: string, options: { detail?: string; modal: boolean }, ...choices: string[]) => Promise<string | undefined>;
export async function confirmUnresolvedStage(unresolved: string[], prompt: DiscardPrompt, translate: GitTranslate): Promise<boolean> {
  if (!unresolved.length) return true;
  ${stageWarning.replaceAll('l10n.t(', 'translate(').replace('path.basename(unresolved[0].resourceUri.fsPath)', 'unresolved[0]')
    .replace('window.showWarningMessage(', 'prompt(')}
  return pick === yes;
}
export async function chooseConflictDeletion(status: string, name: string, prompt: DiscardPrompt,
  translate: GitTranslate): Promise<'stage' | 'delete' | undefined> {
  ${stageDeletion.replaceAll('l10n.t(', 'translate(').replaceAll('window.showInformationMessage(', 'prompt(')
    .replaceAll('path.basename(uri.fsPath)', 'name')
    .replace('resource.type === Status.DELETED_BY_THEM', "status === 'UD'").replace('resource.type === Status.DELETED_BY_US', "status === 'DU'")
    .replaceAll('await repository.add([uri]);', "return 'stage';").replaceAll('await repository.rm([uri]);', "return 'delete';")
    .replaceAll("throw new Error('Cancelled');", 'return undefined;')}
  return undefined;
}
function getDiscardUntrackedChangesDialogDetails(resources: DiscardResource[], translate: GitTranslate): [string, string, string] ${discardDetails
    .replace("const config = workspace.getConfiguration('git');", '')
    .replace(/const discardUntrackedChangesToTrash = .*;/, 'const discardUntrackedChangesToTrash = false;')
    .replaceAll('l10n.t(', 'translate(').replaceAll('path.basename(', 'getRepositoryLabel(')
    .replaceAll('.resourceUri.fsPath', '.resourceUri').replaceAll('isWindows', 'false')}
${discardMethods.join('\n')}
export const confirmDiscard = _cleanAll;
type CommitVariant = { all?: boolean; amend?: boolean; empty?: boolean; noVerify?: boolean; signoff?: boolean };
export const commitVariants: Readonly<Record<string, CommitVariant>> = {
${commitVariants.join('\n')}
};
export async function confirmEmptyCommit(config: GitConfig, prompt: DiscardPrompt, translate: GitTranslate): Promise<boolean> {
  ${emptyCommit.replaceAll('l10n.t(', 'translate(').replace('window.showWarningMessage(', 'prompt(').replace('return;', 'return false;')}
  return true;
}
export async function confirmNoVerifyCommit(config: GitConfig, prompt: DiscardPrompt,
  error: (message: string) => void, translate: GitTranslate): Promise<boolean> {
  ${noVerify.replaceAll('l10n.t(', 'translate(').replace('await window.showErrorMessage(', 'error(')
    .replace('window.showWarningMessage(', 'prompt(').replaceAll('return;', 'return false;')
    .replace("config.update(", "await config.update(")}
  return true;
}
export async function chooseProtectedCommitBranch(config: GitConfig, protectedBranch: boolean, prompt: DiscardPrompt,
  promptForBranchName: () => Promise<string | undefined>, translate: GitTranslate): Promise<string | null | undefined> {
  ${protection.replace('repository.isBranchProtected()', 'protectedBranch').replaceAll('l10n.t(', 'translate(')
    .replace('window.showWarningMessage(', 'prompt(').replace('this.promptForBranchName(repository)', 'promptForBranchName()')
    .replace('await repository.branch(branchName, true);', 'return branchName;')}
  return null;
}
export async function smartCommitMode(
  config: GitConfig, noStagedChanges: boolean, noUnstagedChanges: boolean,
  canContinueWithoutStaging: boolean, mergeReadyToCommit: boolean,
  prompt: (message: string, options: { modal: boolean }, ...choices: string[]) => Promise<string | undefined>,
  translate: (message: string) => string,
): Promise<'index' | 'tracked' | 'all' | undefined> {
  let opts: { all?: boolean; amend?: boolean } = {};
  let enableSmartCommit = config.get<boolean>('enableSmartCommit') === true;
  ${smart[1].replaceAll('l10n.t(', 'translate(').replace('window.showWarningMessage(', 'prompt(')
    .replaceAll("config.update(", "await config.update(")}
  return !opts.all ? (noStagedChanges && !mergeReadyToCommit && !canContinueWithoutStaging ? undefined : 'index') :
    config.get('smartCommitChanges') === 'tracked' || config.get('untrackedChanges') !== 'mixed' ? 'tracked' : 'all';
}
export async function confirmSync(
  config: GitConfig,
  HEAD: { upstream: { remote: string; name: string } },
  isReadonly: boolean,
  prompt: (message: string, options: { modal: boolean }, ...choices: string[]) => Promise<string | undefined>,
  translate: (message: string, ...values: string[]) => string,
): Promise<boolean> {
  ${sync.replaceAll('l10n.t(', 'translate(').replace('window.showWarningMessage(', 'prompt(')
    .replace('return;', 'return false;').replace('await repository.sync(HEAD, rebase);', 'return true;')}
}
const ForcePushMode = { Force: 'force', ForceWithLease: 'lease', ForceWithLeaseIfIncludes: 'lease_if_includes' } as const;
export async function confirmForcePush(
  config: GitConfig,
  prompt: (message: string, options: { modal: boolean }, ...choices: string[]) => Promise<string | undefined>,
  showError: (message: string) => void,
  translate: (message: string) => string,
): Promise<typeof ForcePushMode[keyof typeof ForcePushMode] | undefined> {
  let forcePushMode: typeof ForcePushMode[keyof typeof ForcePushMode];
  ${force.replaceAll('l10n.t(', 'translate(').replace('await window.showErrorMessage(', 'showError(')
    .replace('window.showWarningMessage(', 'prompt(').replace("config.update(", "await config.update(")}
  return forcePushMode;
}
export async function confirmUndoCommit(
  commit: { parents: readonly string[] },
  prompt: (message: string, options: { modal: boolean }, ...choices: string[]) => Promise<string | undefined>,
  translate: (message: string) => string,
): Promise<boolean> {
  ${undo.replaceAll('l10n.t(', 'translate(').replace('window.showWarningMessage(', 'prompt(').replace('return;', 'return false;')}
  return true;
}
export const refreshCommand = ${JSON.stringify(refresh)};
export async function confirmCommitDiagnostics<R>(
  resources: readonly R[], sourceSeverity: Record<string, string>,
  read: (resource: R) => readonly { source?: string; severity: number }[],
  basename: (resource: R) => string,
  prompt: (message: string, options: { modal: boolean }, ...choices: string[]) => Promise<string | undefined>,
  viewProblems: () => void, translate: GitTranslate,
): Promise<boolean> {
  const levels: Record<string, number> = { error: 0, warning: 1, information: 2 };
  const toDiagnosticSeverity = (value: string) => levels[value] ?? 3;
  ${diagnostics.replace('Map<Uri, number>', 'Map<R, number>').replaceAll('languages.getDiagnostics(', 'read(')
    .replace(/^\s*logger\.trace\(.*\);\r?\n/gm, '\n').replaceAll('l10n.t(', 'translate(')
    .replace('path.basename(diagnostics.keys().next().value!.fsPath)', 'basename(diagnostics.keys().next().value!)')
    .replace('window.showWarningMessage(', 'prompt(').replace("commands.executeCommand('workbench.panel.markers.view.focus')", 'viewProblems()')}
export async function refresh(repository: { refresh(): Promise<void> }): Promise<void> ${match[1]}
export const openParentsCommand = ${JSON.stringify(openParents)};
export async function openRepositoriesInParentFolders(
  model: { parentRepositories: string[]; openParentRepository(path: string): Promise<void> },
  showQuickPick: (items: QuickPickItem[], options: { title: string; placeHolder: string }) => Promise<QuickPickItem | undefined>,
  translate: (message: string) => string,
): Promise<void> ${parent[1].replaceAll('this.model', 'model').replaceAll('l10n.t(', 'translate(').replace('window.showQuickPick(', 'showQuickPick(')}
export async function reopenClosedRepositories(
  roots: string[],
  open: (roots: string[]) => Promise<void>,
  showQuickPick: (items: QuickPickItem[], options: { title: string; placeHolder: string }) => Promise<QuickPickItem | undefined>,
  translate: (message: string) => string,
): Promise<void> ${reopen[1].replaceAll('this.model.closedRepositories', 'roots').replaceAll('l10n.t(', 'translate(')
    .replace('window.showQuickPick(', 'showQuickPick(')
    .replace(/for \(const repository of closedRepositories\) \{[\s\S]*?\n\t\t\}/, 'await open(closedRepositories);')}
export async function manageUnsafeRepositories(
  roots: string[],
  trust: (root: string) => Promise<void>,
  showQuickPick: (items: QuickPickItem[], options: { title: string; placeHolder: string }) => Promise<QuickPickItem | undefined>,
  translate: (message: string) => string,
): Promise<void> ${unsafe[1].replaceAll('this.model.unsafeRepositories', 'roots').replaceAll('l10n.t(', 'translate(')
    .replace('const quickpick = window.createQuickPick();', '')
    .replace('quickpick.title = ', 'const title = ').replace('quickpick.placeholder = ', 'const placeHolder = ')
    .replace('quickpick.items = ', 'const items = ')
    .replace(/quickpick\.show\(\);[\s\S]*?quickpick\.hide\(\);/, 'const repositoryItem = await showQuickPick(items, { title, placeHolder });')
    .replace('repositoryItem.label === allRepositoriesLabel', 'repositoryItem === allRepositoriesQuickPickItem')
    .replace(/for \(const unsafeRepository of unsafeRepositories\) \{[\s\S]*?\n\t\t\}/,
      'for (const unsafeRepository of unsafeRepositories) await trust(unsafeRepository);')}
`;
}

export function transformGitClone(source) {
  const folder = source.match(/const baseFolderName = options.targetName \|\| (.+);/);
  if (!folder) throw new Error('固定 Code OSS 的 Git 克隆目录命名接缝已变更');
  return `${source.slice(0, source.indexOf('*/') + 2)}
export function gitCloneFolder(url: string): string {
  return ${folder[1]};
}
`;
}

export function transformGitCloneManager(source) {
  const decision = source.match(/\t\tlet action: PostCloneAction \| undefined = undefined;([\s\S]*?)\r?\n\t\t\/\* __GDPR__/);
  if (!decision) throw new Error('固定 Code OSS 的 Git 克隆后打开接缝已变更');
  return `${source.slice(0, source.indexOf('*/') + 2)}
export enum PostCloneAction { Open, OpenNewWindow, AddToWorkspace, None }
export async function choosePostCloneAction(
  openAfterClone: 'always' | 'alwaysNewWindow' | 'whenNoFolderOpen' | 'prompt',
  hasWorkspace: boolean,
  showInformationMessage: (message: string, choices: string[]) => Promise<string | undefined>,
  translate: (message: string) => string,
  postCloneAction?: 'none',
): Promise<PostCloneAction | undefined> {
  let action: PostCloneAction | undefined;
  ${decision[1].replaceAll('workspace.workspaceFolders', 'hasWorkspace').replaceAll('l10n.t(', 'translate(')
    .replace('window.showInformationMessage(message, { modal: true }, ...choices)', 'showInformationMessage(message, choices)')}
  return action;
}`;
}

export function transformGitModel(source) {
  const method = source.match(/\tprivate async showParentRepositoryNotification\(\): Promise<void> (\{[\s\S]*?\r?\n\t\})/);
  const unsafe = source.match(/\tprivate async showUnsafeRepositoryNotification\(\): Promise<void> (\{[\s\S]*?\r?\n\t\})/);
  if (!method || !unsafe) throw new Error('固定 Code OSS 的 Git 仓库发现提示接缝已变更');
  return `${source.slice(0, source.indexOf('*/') + 2)}
export async function showParentRepositoryNotification(
  model: { parentRepositories: string[]; openParentRepository(path: string): Promise<void> },
  prompt: (message: string, options: { notificationId: string }, ...choices: string[]) => Promise<string | undefined>,
  translate: (message: string) => string,
  openRepositories: () => void,
  config: { update(setting: string, value: 'always' | 'never', global: boolean): Promise<void> },
): Promise<void> ${method[1].replaceAll('this.', 'model.').replaceAll('l10n.t(', 'translate(')
    .replace('window.showInformationMessage(', 'prompt(')
    .replace("commands.executeCommand('git.openRepositoriesInParentFolders')", 'openRepositories()')
    .replace("const config = workspace.getConfiguration('git');", '')}
export async function showUnsafeRepositoryNotification(
  repositoryCount: number, unsafeCount: number,
  prompt: (message: string, options: { notificationId: string }, ...choices: string[]) => Promise<string | undefined>,
  translate: (message: string) => string,
  manage: () => void, openDocs: (url: string) => void,
): Promise<void> ${unsafe[1].replace('this.repositories.length', 'repositoryCount')
    .replace('this.unsafeRepositories.length', 'unsafeCount').replaceAll('l10n.t(', 'translate(')
    .replace('window.showErrorMessage(', 'prompt(').replace("commands.executeCommand('git.manageUnsafeRepositories')", 'manage()')
    .replace("commands.executeCommand('vscode.open', Uri.parse('https://aka.ms/vscode-git-unsafe-repository'))",
      "openDocs('https://aka.ms/vscode-git-unsafe-repository')")}
`;
}

export function transformGitSourceControl(source) {
  const count = source.match(/\tprivate setCountBadge\(\): void \{[\s\S]*?(\t\tlet count =\s*[\s\S]*?)(?=\t\tthis\.sourceControl\.count = count;)/);
  if (!count) throw new Error('上游 Git 徽标计算入口已变化');
  return `export function gitCountBadge<T>(
  countBadge: 'all' | 'tracked' | 'off', untrackedChanges: 'mixed' | 'separate' | 'hidden',
  merge: readonly T[], index: readonly T[], workingTree: readonly T[], untracked: readonly T[],
  isUntracked: (resource: T) => boolean,
): number {
  ${count[1].replace(/this\.repository\.(merge|index|workingTree|untracked)Changes/g, '$1')
    .replace('r => r.type === Status.UNTRACKED || r.type === Status.IGNORED', 'isUntracked')}
  return count;
}
`;
}

export function transformGitRepository(source) {
  const headLabel = source.match(/get headLabel\(\): string (\{[\s\S]*?\r?\n\t\})/)?.[1];
  const syncTooltip = source.match(/get syncTooltip\(\): string (\{[\s\S]*?\r?\n\t\})/)?.[1];
  const statusColor = source.match(/static getStatusColor\(type: Status\): ThemeColor (\{[\s\S]*?\r?\n\t\})/)?.[1];
  const statusText = source.match(/static getStatusText\(type: Status\) (\{[\s\S]*?\r?\n\t\})/)?.[1];
  const iconPath = source.match(/private getIconPath\(theme: 'light' \| 'dark'\): Uri (\{[\s\S]*?\r?\n\t\})/)?.[1];
  const icons = [...source.matchAll(/(\w+): getIconUri\('(status-[-\w]+)', 'light'\)/g)];
  const ignore = source.match(/\tasync ignore\(files: Uri\[\]\): Promise<void> \{[\s\S]*?\r?\n\t\}/)?.[0];
  const ignorePaths = ignore?.match(/const textToAppend = files[\s\S]*?\.join\([^\n]+\);/)?.[0];
  const ignoreText = ignore?.match(/const text = lastLine\.isEmptyOrWhitespace \? [^\n]+;/)?.[0];
  const randomName = source.match(/async generateRandomBranchName\(\): Promise<string \| undefined> \{[\s\S]*?(\t\tconst dictionaries:[\s\S]*?\r?\n\t\})/)?.[1];
  if (!headLabel || !syncTooltip || !statusColor || !statusText || !iconPath || !icons.length || !ignorePaths || !ignoreText || !randomName) {
    throw new Error('固定 Code OSS 的 Git 仓库展示或忽略文件接缝已变更');
  }
  return `${source.slice(0, source.indexOf('*/') + 2)}
import { Status } from './api/git.constants.js';
import { uniqueNamesGenerator, adjectives, animals, colors, NumberDictionary } from '@joaomoreno/unique-names-generator';
export function generateRandomBranchName(branchPrefix: string, branchWhitespaceChar: string,
  branchRandomNameDictionary: readonly string[], names: readonly string[]): string | undefined {
${randomName.replace(/const refs = await this.getRefs\([^\n]+\);\s*if \(refs.length === 0\)/,
    'if (!names.includes(branchPrefix + randomName))')}
export function gitStatusColor(type: Status): string ${statusColor.replace(/new ThemeColor\(([^)]+)\)/g, '$1')}
export function gitStatusText(type: Status, translate: (message: string) => string): string ${statusText.replaceAll('l10n.t(', 'translate(')}
const gitIcons = ${JSON.stringify(Object.fromEntries(icons.map(([, name, icon]) => [name, icon])))};
export function gitStatusIcon(type: Status): string ${iconPath.replaceAll('this.type', 'type').replaceAll('Resource.Icons[theme]', 'gitIcons')}
export function appendGitIgnore(paths: string[], lastLine: string): string {
  ${ignorePaths.replace('files', 'paths').replace('uri => relativePath(this.repository.root, uri.fsPath)', 'path => path')}
  ${ignoreText.replace('lastLine.isEmptyOrWhitespace', '!lastLine.trim()')}
  return text;
}
export function gitHeadLabel(HEAD: { name?: string; commit?: string }, unstaged: number, staged: number, integrating: boolean): string ${headLabel
    .replace('const HEAD = this.HEAD;', '')
    .replace('this.workingTreeChanges.length + this.untrackedChanges.length', 'unstaged')
    .replace('this.indexChanges.length', 'staged')
    .replace('this.mergeInProgress || !!this.rebaseCommit', 'integrating')}
export function gitSyncTooltip(HEAD: { name?: string; commit?: string; upstream?: string; ahead: number; behind: number },
  translate: (message: string, ...args: (string | number)[]) => string): string ${syncTooltip
    .replaceAll('this.HEAD', 'HEAD').replaceAll('l10n.t(', 'translate(')
    .replace(/const remoteName = [\s\S]*?const remote = .*?;/,
      "const separator = HEAD.upstream.indexOf('/');\n\t\tconst remote = separator < 0 ? '.' : HEAD.upstream.slice(0, separator);\n\t\tconst branch = HEAD.upstream.slice(separator + 1);")
    .replace('(remote && remote.isReadOnly) || ', '')
    .replaceAll('HEAD.upstream.remote, HEAD.upstream.name', 'remote, branch')}
`;
}

export function transformGitStatusbar(source) {
  const checkout = source.match(/get command\(\): Command \| undefined \{[\s\S]*?(const rebasing = [\s\S]*?)\r?\n\t\}/)?.[1];
  const sync = source.match(/const HEAD = this\.state\.HEAD;([\s\S]*?)\r?\n\t\}/)?.[1];
  const icon = source.match(/private getIcon\(\): string \{([\s\S]*?)\r?\n\t\}/)?.[1];
  const tooltip = source.match(/private getTooltip\(\): string \{([\s\S]*?)\r?\n\t\}/)?.[1];
  if (!checkout || !sync || !icon || !tooltip) throw new Error('固定 Code OSS 的 Git 状态栏接缝已变更');
  const adapt = body => body.replaceAll('this.sourceControl', 'sourceControl').replaceAll('this.state.', 'state.').replaceAll('this.repository.', 'repository.')
    .replaceAll('l10n.t(', 'translate(');
  return `${source.slice(0, source.indexOf('*/') + 2)}
import { gitHeadLabel } from './repository.js';
export type GitHead = { name?: string; commit?: string; upstream?: string; ahead: number; behind: number };
export type GitOperation = 'checkout' | 'commit' | 'sync' | 'other';
type Translate = (message: string, ...args: (string | number)[]) => string;
export function gitStatusCommands<T>(sourceControl: T, HEAD: GitHead, hasRemotes: boolean, syncEnabled: boolean,
  operation: GitOperation | undefined, staged: number, unstaged: number, integration: 'merge' | 'rebase' | undefined,
  syncTooltip: string, translate: Translate) {
  const state = { isCheckoutRunning: operation === 'checkout', isCommitRunning: operation === 'commit', isSyncRunning: operation === 'sync' };
  const repository = { rebaseCommit: integration === 'rebase', headLabel: gitHeadLabel(HEAD, unstaged, staged, !!integration),
    syncLabel: \`\${HEAD.behind}↓ \${HEAD.ahead}↑\`, syncTooltip };
  const checkoutIcon = () => {
    ${adapt(icon).replace(/if \(!repository\.HEAD\) \{[\s\S]*?\}/, '')
      .replace('repository.HEAD.type === RefType.Head && repository.HEAD.name', 'HEAD.name')
      .replace(/\s*case repository\.isBranchProtected\(\):\s*return '\$\(lock\)';/, '')
      .replace('repository.mergeInProgress || !!repository.rebaseCommit', '!!integration')
      .replace('repository.indexChanges.length', 'staged')
      .replace('repository.workingTreeChanges.length + repository.untrackedChanges.length', 'unstaged')
      .replace(/\s*\/\/ Tag\s*if \(repository\.HEAD\.type === RefType\.Tag\) \{[\s\S]*?\}/, '')}
  };
  const checkoutTooltip = () => {${adapt(tooltip)}};
  const checkout = () => {
    ${adapt(checkout).replace('operationData[0]?.refLabel ?? ', '').replace('this.getTooltip()', 'checkoutTooltip()')
      .replace('this.getIcon()', 'checkoutIcon()')}
  };
  const sync = () => {${adapt(sync)}};
  return syncEnabled && hasRemotes ? [checkout(), sync()] : [checkout()];
}
`;
}

export function transformGitActionButton(source) {
  const publish = source.match(/private getPublishBranchActionButton\(\): SourceControlActionButton \| undefined \{[\s\S]*?(\/\/ Not a branch[\s\S]*?)\r?\n\t\}/)?.[1];
  const sync = source.match(/private getSyncChangesActionButton\(\): SourceControlActionButton \| undefined \{[\s\S]*?(const branchIsAheadOrBehind[\s\S]*?)\r?\n\t\}/)?.[1];
  const eligibility = source.match(/private repositoryHasChangesToCommit\(\): boolean \{[\s\S]*?(const resources = [\s\S]*?)\r?\n\t\}/)?.[1];
  if (!publish || !sync || !eligibility) throw new Error('固定 Code OSS 的 Git 操作按钮接缝已变更');
  const adapt = body => body.replaceAll('this.sourceControl', 'sourceControl').replaceAll('this.state.', 'state.').replaceAll('this.repository.', 'repository.')
    .replaceAll('l10n.t(', 'translate(').replaceAll(/state\.HEAD\?\.type === RefType\.Tag \|\| /g, '')
    .replace(/translate\(\{ message: ('[^']+'), args: \[([^\]]+)\], comment: \[[^\]]+\] \}\)/g, 'translate($1, $2)')
    .replace(/translate\(\{ message: ('[^']+'), comment: \[[^\]]+\] \}\)/g, 'translate($1)');
  return `${source.slice(0, source.indexOf('*/') + 2)}
import type { GitHead, GitOperation } from './statusbar.js';
type Translate = (message: string, ...args: (string | number)[]) => string;
export function gitActionNetworkButtons<T>(sourceControl: T, HEAD: GitHead, operation: GitOperation | undefined,
  integration: 'merge' | 'rebase' | undefined, showActionButton: { publish: boolean; sync: boolean },
  syncTooltip: string, translate: Translate) {
  const state = { HEAD, isCommitInProgress: operation === 'commit', isSyncInProgress: operation === 'sync',
    isCheckoutInProgress: operation === 'checkout', isMergeInProgress: integration === 'merge', isRebaseInProgress: integration === 'rebase' };
  const repository = { HEAD, syncTooltip };
  const publish = () => {${adapt(publish)}};
  const sync = () => {${adapt(sync)}};
  return publish() ?? sync();
}
export function gitHasChangesToCommit<T>(index: readonly T[], working: readonly T[], isTracked: (resource: T) => boolean,
  enableSmartCommit: boolean, suggestSmartCommit: boolean, smartCommitChanges: 'all' | 'tracked'): boolean {
  ${eligibility.replace('const resources = [...this.repository.indexChanges];', 'if (index.length) return true;')
    .replace('resources.push(...this.repository.workingTreeChanges);', 'return working.length !== 0;')
    .replace('resources.push(...this.repository.workingTreeChanges.filter(r => r.type !== Status.UNTRACKED));', 'return working.some(isTracked);')
    .replace('return resources.length !== 0;', 'return false;')}
}
`;
}

export function transformGitPostCommit(source) {
  // 保留内置 Git 的操作标题、分组和默认选择；运行与记忆分别由目标 Git 和 Workbench 负责。
  const commands = source.match(/private getCommitCommands\(\): Command\[\] \{[\s\S]*?(\t\treturn \[[\s\S]*?\r?\n\t\t\];)/)?.[1];
  const network = source.match(/getCommands\(apiRepository: ApiRepository\): Command\[\] \{[\s\S]*?(\t\treturn \[\r?\n\t\t\t\{[\s\S]*?\r?\n\t\t\];)/)?.[1];
  const primary = source.match(/getPrimaryCommand\(\): Command \{([\s\S]*?)\r?\n\t\}/)?.[1];
  const commitLabels = source.match(/private getCommitCommands\(\): Command\[\] \{[\s\S]*?(\t\t\/\/ Icon[\s\S]*?)(?=\r?\n\r?\n\t\treturn \[)/)?.[1];
  const networkLabels = source.match(/getCommands\(apiRepository: ApiRepository\): Command\[\] \{[\s\S]*?(\t\t\/\/ Icon[\s\S]*?)(?=\r?\n\r?\n\t\treturn \[)/)?.[1];
  if (!commands || !network || !primary || !commitLabels || !networkLabels) throw new Error('固定 Code OSS 的 Git 提交操作接缝已变更');
  const localize = value => value.replaceAll('l10n.t(', 'translate(');
  return `${source.slice(0, source.indexOf('*/') + 2)}
type Command = { command: string; title: string; tooltip?: string; arguments?: unknown[] };
type Translate = (key: string, ...args: string[]) => string;
export type GitBranchProtectionPrompt = 'alwaysCommit' | 'alwaysCommitToNewBranch' | 'alwaysPrompt';
export function gitPostCommitCommands(sourceControl: unknown, branch: string | undefined, running: boolean,
  branchProtectionPrompt: GitBranchProtectionPrompt, isBranchProtected: boolean, translate: Translate): Command[][] {
  const alwaysPrompt = isBranchProtected && branchProtectionPrompt === 'alwaysPrompt';
  const alwaysCommitToNewBranch = isBranchProtected && branchProtectionPrompt === 'alwaysCommitToNewBranch';
  const commit = () => {
    ${localize(commitLabels).replace('const branch = this.repository.HEAD?.name;', '').replace('this.repository.operations.isRunning(OperationKind.Commit)', 'running')}
    ${localize(commands).replaceAll('this.repository.sourceControl.sourceControl', 'sourceControl')}
  };
  const getNetwork = () => {
    ${localize(networkLabels).replace(/const isCommitInProgress = [^\n]+;/, 'const isCommitInProgress = running;')}
    ${localize(network)}
  };
  return [commit(), getNetwork().map(c => ({ ...c, command: 'git.commit', arguments: [sourceControl, c.command] }))];
}
export function gitPrimaryCommit(groups: Command[][], remembered: string | null | undefined, setting: string | undefined): Command {
  ${primary.replace('this.getSecondaryCommands()', 'groups').replace('this.getPostCommitCommandStringFromStorage()', 'remembered')
    .replace('this.getPostCommitCommandStringFromSetting()', 'setting').replace('this.getCommitCommands()[0]', 'groups[0][0]')}
}
`;
}

export function localizeBuiltinGit(root, source, replaceOnce) {
  const signature = 'private async localizeManifest(extensionId: string, manifest: IExtensionManifest, fallbackTranslations: ITranslations): Promise<IExtensionManifest> {';
  return `import gitChinese from ${JSON.stringify(join(root, 'resources/localization/extensions/vscode.git.i18n.json'))};\n`
    + replaceOnce(source, signature, `${signature}
    if (extensionId === 'vscode.git' && Language.value().toLowerCase() === 'zh-cn') {
      return localizeManifest(this.logService, manifest, gitChinese.contents.package, fallbackTranslations);
    }`);
}

export function transformGitMultiDiffSource(source, replaceOnce) {
  source = replaceOnce(source, 'new MultiDiffEditorItem(change.originalUri, change.modifiedUri, change.modifiedUri, goToFileEditorTitle)',
    `new MultiDiffEditorItem(change.originalUri, change.modifiedUri, change.modifiedUri, goToFileEditorTitle,
      'gitRenamed' in change && typeof change.gitRenamed === 'boolean' ? { gitRenamed: change.gitRenamed } : undefined)`);
  return replaceOnce(source, 'new MultiDiffEditorItem(e.multiDiffEditorOriginalUri, e.multiDiffEditorModifiedUri, e.sourceUri)',
    `new MultiDiffEditorItem(e.multiDiffEditorOriginalUri, e.multiDiffEditorModifiedUri, e.sourceUri, undefined,
      'gitComparisonUri' in e && URI.isUri(e.gitComparisonUri)
        ? { gitComparisonUri: e.gitComparisonUri.toString(), gitRenamed: 'gitRenamed' in e && e.gitRenamed === true } : undefined)`);
}

// 比较 URI 的路径包含仓库和左右侧身份。标题与文件列表共用 Git 本组的改名结论，其它来源保留原生判断。
export function transformGitMultiDiffRename(source, replaceOnce) {
  const comparison = 'item.modifiedUri.path !== item.originalUri.path';
  return replaceOnce(source, comparison, `(item.documentDiffItem.contextKeys?.gitRenamed ?? (${comparison}))`);
}

export function transformGitMultiDiffTemplate(source, replaceOnce) {
  const runner = "import { ActionRunnerWithContext } from './utils.js';";
  source = replaceOnce(source, runner, `import { ActionRunner, type IAction } from '../../../../base/common/actions.js';
import { URI } from '../../../../base/common/uri.js';`);
  const toolbar = 'this._register(instantiationService.createInstance(MenuWorkbenchToolBar,';
  source = replaceOnce(source, toolbar, `const viewModel = this._viewModel;
    ${toolbar}`);
  return replaceOnce(source,
    'actionRunner: this._register(new ActionRunnerWithContext(() => (this._viewModel.get()?.modifiedUri ?? this._viewModel.get()?.originalUri))),',
    `actionRunner: this._register(new class extends ActionRunner {
      protected override runAction(action: IAction): Promise<void> {
        const item = viewModel.get();
        const gitComparison = item?.documentDiffItem.contextKeys?.gitComparisonUri;
        const resource = typeof gitComparison === 'string' && (action.id === 'git.stageFile' || action.id === 'git.unstageFile')
          ? URI.parse(gitComparison) : item?.modifiedUri ?? item?.originalUri;
        return super.runAction(action, resource);
      }
    }),`);
}

export function projectGitManifest({ name, publisher, version, displayName, description, engines, icon, license,
  enabledApiProposals: upstreamProposals, contributes }) {
  const active = new Set([refresh, openParents, manageUnsafe, ...localCommands, ...networkCommands, ...cloneCommands, ...stashCommands, ...diffCommands,
    ...rangeCommands, ...quickDiffCommands, ...historyItemCommands, ...historyRefCommands, ...timelineCommands, ...blameCommands, ...mergeCommands,
    ...contributes.commands.map(item => item.command).filter(id => isCommitVariant(id) || id.startsWith('git.repositories.'))]);
  const usedProposals = ['agentsWindowConfiguration', 'contribDiffEditorGutterToolBarMenus', 'contribEditorContentMenu',
    'contribMultiDiffEditorMenus', 'contribSourceControlTitleMenu', 'contribSourceControlHistoryItemMenu', 'contribSourceControlHistoryTitleMenu',
    'contribSourceControlArtifactGroupMenu', 'contribSourceControlArtifactMenu', 'contribViewsWelcome'];
  const enabledApiProposals = upstreamProposals.filter(proposal => usedProposals.includes(proposal));
  const mergeContext = 'mergeEditorBaseUri =~ /^backyard-git-comparison:/';
  const unstagedDiff = 'diffEditorOriginalUri =~ /^backyard-git-comparison:.*\\/unstaged\\/original\\/.*%26worktree_file%3D1$/ && diffEditorModifiedUri =~ /^backyard-file:/';
  const stagedDiff = 'diffEditorOriginalUri =~ /^backyard-git-comparison:.*\\/staged\\/original\\// && diffEditorModifiedUri =~ /^backyard-git-comparison:.*\\/staged\\/modified\\//';
  const rangeContext = item => item.when.replace(/resourceScheme == (?:git|file)/g, 'isInDiffEditor && isInDiffRightEditor')
    + ' && ' + (item.command === 'git.unstageSelectedRanges' ? stagedDiff : unstagedDiff);
  const fileContext = item => ({
    ...item, when: item.when.replace('/^git$|^file$/', '/^backyard-git-comparison$|^backyard-file$/')
      .replaceAll('resourceScheme == git', 'resourceScheme == backyard-git-comparison')
      .replaceAll('resourceScheme == file', 'resourceScheme == backyard-file'),
  });
  const fileCommands = new Set(['git.openFile', 'git.openFile2', 'git.openHEADFile', 'git.openChange', 'git.ignore', 'git.stage', 'git.unstage',
    'git.rename', 'git.delete', 'git.openMergeEditor']);
  const commands = contributes.commands.filter(item => active.has(item.command)).map(item => mergeCommands.includes(item.command)
    ? { ...item, enablement: 'isMergeEditor && ' + mergeContext } : item);
  const submenus = (contributes.submenus ?? []).filter(item => contributes.menus[item.id]?.some(entry => active.has(entry.command)));
  const submenuIds = new Set(submenus.map(item => item.id));
  const menus = Object.fromEntries(Object.entries(contributes.menus)
    .map(([location, entries]) => [location, entries.flatMap(item => {
      if (location === 'scm/historyItem/context' && !historyItemCommands.includes(item.command)) return [];
      if (diffCommands.includes(item.command)) {
        if (location === 'commandPalette') return [{ ...item, when: 'false' }];
        if (!location.startsWith('diffEditor/gutter/')) return [];
        // 上游的 git: index 内容地址换成原 Diff 模型对应的目标 URI。
        return [{ ...item, when: 'config.git.enabled && ' + unstagedDiff }];
      }
      if (rangeCommands.includes(item.command)) return [{ ...item, when: rangeContext(item) }];
      if (location === 'scm/change/title' && quickDiffCommands.includes(item.command)) {
        return [{ ...item, when: 'config.git.enabled && originalResource =~ /^backyard-git-comparison:.*\\/baseline\\/modified\\//' }];
      }
      if (item.command === acceptMerge) return [{ ...item, when: 'isMergeResultEditor && ' + mergeContext }];
      if (location === 'editor/title' && item.when?.includes('&& isInDiffEditor')) {
        if (item.command === 'git.stage') {
          return [{ ...item, when: fileContext(item).when + ' && ' + unstagedDiff.replace('unstaged', '(?:unstaged|untracked)') }];
        }
        if (item.command === 'git.unstage') return [{ ...item, when: fileContext(item).when + ' && ' + stagedDiff }];
      }
      if (item.when && fileCommands.has(item.command)) return [fileContext(item)];
      return active.has(item.command) || submenuIds.has(item.submenu) ? [item] : [];
    })])
    .filter(([, entries]) => entries.length));
  const keybindings = (contributes.keybindings ?? []).filter(item => active.has(item.command))
    .map(item => rangeCommands.includes(item.command) ? { ...item, when: 'config.git.enabled && ' + rangeContext(item) }
      : item.when && fileCommands.has(item.command) ? fileContext(item) : item);
  const { title, properties } = contributes.configuration;
  const supportedSettings = Object.fromEntries(['git.enabled', 'git.openRepositoryInParentFolders', 'git.defaultBranchName',
    'git.branchWhitespaceChar', 'git.branchPrefix', 'git.branchValidationRegex', 'git.branchProtection', 'git.branchProtectionPrompt',
    'git.branchRandomName.enable', 'git.branchRandomName.dictionary',
    'git.untrackedChanges', 'git.countBadge', 'git.showCommitInput', 'git.alwaysShowStagedChangesResourceGroup',
    'git.openDiffOnClick', 'git.showInlineOpenFileAction', 'git.closeDiffOnOperation', 'git.checkoutType',
    'git.inputValidation', 'git.inputValidationLength', 'git.inputValidationSubjectLength', 'git.decorations.enabled',
    'git.diagnosticsCommitHook.enabled', 'git.diagnosticsCommitHook.sources',
    'git.promptToSaveFilesBeforeStash', 'git.promptToSaveFilesBeforeCommit', 'git.useCommitInputAsStashMessage',
    'git.enableSmartCommit', 'git.suggestSmartCommit', 'git.smartCommitChanges', 'git.useEditorAsCommitInput', 'git.verboseCommit',
    'git.showActionButton', 'git.showProgress', 'git.enableStatusBarSync', 'git.confirmSync', 'git.supportCancellation',
    'git.allowForcePush', 'git.confirmForcePush', 'git.useForcePushWithLease', 'git.useForcePushIfIncludes',
    'git.mergeEditor', 'git.autoRepositoryDetection', 'git.repositoryScanMaxDepth',
    'git.repositoryScanIgnoredFolders', 'git.scanRepositories', 'git.ignoredRepositories', 'git.ignoreSubmodules',
    'git.similarityThreshold', 'git.statusLimit', 'git.detectSubmodules', 'git.detectSubmodulesLimit',
    'git.detectWorktrees', 'git.detectWorktreesLimit', 'git.worktreeIncludeFiles', 'git.worktreeSymlinkFolders', 'git.commitShortHashLength',
    'git.autofetch', 'git.autofetchPeriod', 'git.pruneOnFetch', 'git.rebaseWhenSync', 'git.followTagsWhenSync', 'git.openAfterClone', 'git.defaultCloneDirectory',
    'git.fetchOnPull', 'git.pullTags', 'git.replaceTagsWhenPull', 'git.pullBeforeCheckout', 'git.autoStash', 'git.showPushSuccessNotification',
    'git.ignoreRebaseWarning',
    'git.showReferenceDetails', 'git.branchSortOrder', 'git.allowNoVerifyCommit', 'git.confirmNoVerifyCommit', 'git.confirmEmptyCommits',
    'git.timeline.date', 'git.timeline.showAuthor', 'git.timeline.showUncommitted', ...blameSettings,
    'git.alwaysSignOff', 'git.enableCommitSigning', 'git.requireGitUserConfig', 'git.postCommitCommand', 'git.rememberPostCommitCommand']
    .map(key => [key, properties[key]]));
  const viewsWelcome = contributes.viewsWelcome.flatMap(item => {
    if (['%view.workbench.scm.repositoryInParentFolders%', '%view.workbench.scm.disabled%',
      '%view.workbench.scm.closedRepository%', '%view.workbench.scm.closedRepositories%',
      '%view.workbench.scm.unsafeRepository%', '%view.workbench.scm.unsafeRepositories%'].includes(item.contents)) return [item];
    // 工作区来源来自 Backyard，不能靠全局 workbenchState 判断当前选择是否含仓库。
    if (item.contents === '%view.workbench.scm.folder%') return [{ ...item, when:
      item.when.replace('workbenchState == folder', 'backyard.scmState == not-git') }];
    if (item.contents === '%view.workbench.cloneRepository%') return [{ ...item, view: 'scm', when:
      item.when + ' && backyard.scmState == not-git' }];
    return [];
  });
  if (commands.length !== active.size || enabledApiProposals.length !== usedProposals.length ||
    !menus['scm/title'] || !menus.commandPalette || viewsWelcome.length !== 8
    || Object.values(supportedSettings).some(value => !value)) {
    throw new Error('固定 Code OSS 的 Git 贡献已变更');
  }
  return { name, publisher, version, displayName, description, engines, icon, license, enabledApiProposals, contributes: {
    commands, menus, submenus, keybindings, viewsWelcome, configuration: { title, properties: supportedSettings },
    colors: contributes.colors.filter(item => item.id.startsWith('gitDecoration.') || item.id === 'git.blame.editorDecorationForeground'),
  } };
}
