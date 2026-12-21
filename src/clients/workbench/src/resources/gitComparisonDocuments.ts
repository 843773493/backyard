import { t } from '../../../shared/core/i18n/index.js';
import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { ILanguageService } from '../../upstream/src/vs/editor/common/languages/language.js';
import type { ITextModel } from '../../upstream/src/vs/editor/common/model.js';
import { IModelService } from '../../upstream/src/vs/editor/common/services/model.js';
import { ITextModelService, type ITextModelContentProvider } from '../../upstream/src/vs/editor/common/services/resolverService.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { createEditorOpenError, EditorInputCapabilities, type IResourceDiffEditorInput, type IResourceMergeEditorInput } from '../../upstream/src/vs/workbench/common/editor.js';
import { TextResourceEditorInput } from '../../upstream/src/vs/workbench/common/editor/textResourceEditorInput.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import type { WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import type { WorkspaceGitComparisonDTO } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { withWorkspaceFileConnection, workspaceComparisonResources, workspaceFileRequestKey } from '../workspace/workspaceFiles.js';
import { gateway } from '../workspace/agentApi.js';
import { workspaceFileUri } from '../workspace/workspaceFiles.js';
import { workspaceContext } from '../workspace/workspaceContext.js';

export const gitComparisonScheme = 'backyard-git-comparison';
export type GitGroup = 'staged' | 'unstaged' | 'untracked' | 'conflict';
export interface GitComparison extends WorkspaceRouteOwner {
  repositoryId: string;
  path: string;
  repositoryRoot: string;
  group: GitGroup | 'history' | 'baseline';
  commit?: string;
  baseCommit?: string;
  originalRepositoryPath?: string;
  worktreeFile?: boolean;
  baseline?: { version: number; indexOnly: boolean };
}
type ComparisonSide = 'original' | 'modified';
type MergeSide = 'base' | 'current' | 'incoming';
type Side = ComparisonSide | MergeSide;

export class GitComparisonSideInput extends TextResourceEditorInput {
  override get capabilities(): EditorInputCapabilities {
    return (super.capabilities | EditorInputCapabilities.Readonly) & ~EditorInputCapabilities.CanDropIntoEditor;
  }
  override isReadonly(): boolean { return true; }
}

export function gitComparisonUri(spec: GitComparison, side: Side): URI {
  const relative = side === 'original' && spec.originalRepositoryPath
    ? spec.originalRepositoryPath : gitRepositoryPath(spec);
  const query = new URLSearchParams({ path: spec.path, repository_root: spec.repositoryRoot });
  if (spec.originalRepositoryPath !== undefined) query.set('original_repository_path', spec.originalRepositoryPath);
  if (spec.commit) query.set('commit', spec.commit);
  if (spec.baseCommit) query.set('base_commit', spec.baseCommit);
  if (spec.worktreeFile) query.set('worktree_file', '1');
  if (spec.baseline) query.set('baseline', String(spec.baseline.version) + (spec.baseline.indexOnly ? 'I' : ''));
  return withWorkspaceFileConnection(URI.from({ scheme: gitComparisonScheme, authority: spec.gatewayId,
    path: `/${spec.workspaceId}/${spec.repositoryId}/${spec.group}/${side}/${relative}`,
    query: query.toString() }), spec.gatewayConnectionId);
}

export function gitComparisonSource(resource: URI): GitComparison & { side: Side } {
  const [, workspaceId, repositoryId, group, side] = resource.path.split('/');
  const query = new URLSearchParams(resource.query), path = query.get('path');
  const repositoryRoot = query.get('repository_root');
  const originalRepositoryPath = query.get('original_repository_path');
  const commit = query.get('commit'), baseCommit = query.get('base_commit');
  const objectId = /^[a-f0-9]{40}(?:[a-f0-9]{24})?$/;
  const worktreeFile = query.get('worktree_file') === '1';
  const baselineKey = query.get('baseline');
  const diffSide = side === 'original' || side === 'modified';
  const mergeSide = side === 'base' || side === 'current' || side === 'incoming';
  if (resource.scheme !== gitComparisonScheme || !resource.authority || !workspaceId || !/^[a-f0-9]{64}$/.test(repositoryId)
    || !(group === 'staged' || group === 'unstaged' || group === 'untracked' || group === 'conflict' || group === 'history' || group === 'baseline')
    || (!diffSide && !mergeSide) || (group === 'conflict' ? !mergeSide : !diffSide) || !path || !path.startsWith('backyard:')
    || (worktreeFile && (side !== 'original' || (group !== 'unstaged' && group !== 'untracked')))
    || !repositoryRoot || !resourceFileRootUri(repositoryRoot) || !path.startsWith(repositoryRoot + '/')
    || (group === 'history' ? !commit || !objectId.test(commit) || !!baseCommit && !objectId.test(baseCommit) : !!commit || !!baseCommit)
    || (group === 'baseline' ? !baselineKey || !/^\d+I?$/.test(baselineKey) : !!baselineKey)
    || resource.fragment || query.size !== 2 + Number(!!originalRepositoryPath) + Number(worktreeFile)
      + Number(!!commit) + Number(!!baseCommit) + Number(!!baselineKey)) throw new Error(t('workbench.git.invalidComparison'));
  return { gatewayId: resource.authority, workspaceId, repositoryId, path, repositoryRoot, group, side,
    ...(commit ? { commit } : {}), ...(baseCommit ? { baseCommit } : {}),
    ...(baselineKey ? { baseline: { version: parseInt(baselineKey, 10), indexOnly: baselineKey.endsWith('I') } } : {}),
    ...(originalRepositoryPath ? { originalRepositoryPath } : {}), ...(worktreeFile ? { worktreeFile } : {}) };
}

export function gitRepositoryPath(source: GitComparison): string {
  return source.path.slice(source.repositoryRoot.length + 1).split('/').map(decodeURIComponent).join('/');
}

export function gitDiffResources(spec: GitComparison, file?: URI) {
  const [original, modified] = workspaceComparisonResources(spec, [
    gitComparisonUri({ ...spec, worktreeFile: !!file }, 'original'), file ?? gitComparisonUri(spec, 'modified'),
  ]);
  return { original, modified };
}

/** 两侧和并发分屏共用同一次查询；完成后存活正文只由原生编辑器引用。 */
export class GitComparisonDocuments extends Disposable implements ITextModelContentProvider {
  static readonly ID = 'backyard.gitComparisonDocuments';
  private readonly pending = new Map<string, Promise<WorkspaceGitComparisonDTO>>();
  private readonly revisions = new WeakMap<ITextModel, string>();

  constructor(@ITextModelService resolver: ITextModelService,
    @IModelService private readonly models: IModelService,
    @ILanguageService private readonly languages: ILanguageService,
    @IConfigurationService private readonly configuration: IConfigurationService,
  ) {
    super();
    this._register(resolver.registerTextModelContentProvider(gitComparisonScheme, this));
  }

  private load(spec: GitComparison, workspaceKey: string): Promise<WorkspaceGitComparisonDTO> {
    const key = JSON.stringify([workspaceKey, gitComparisonUri(spec, spec.group === 'conflict' ? 'base' : 'original').toString()]);
    const current = this.pending.get(key);
    if (current) return current;
    const task = this.read(spec, workspaceKey).finally(() => { this.pending.delete(key); });
    this.pending.set(key, task);
    return task;
  }

  private async read(spec: GitComparison, workspaceKey: string): Promise<WorkspaceGitComparisonDTO> {
    const controller = new AbortController();
    const { signal } = controller;
    const invalidate = () => controller.abort(new Error(t('quickAccess.resource.identityChanged')));
    const releaseToken = onGatewayTokenInvalidated(0, invalidate);
    let entry = workspaceContext.getSnapshot().gatewayId;
    const releaseGateway = workspaceContext.subscribe(() => {
      const current = workspaceContext.getSnapshot().gatewayId;
      if (entry && current !== entry) invalidate();
      entry = current;
    });
    try {
      signal.throwIfAborted();
      const query = new URLSearchParams({ repository_id: spec.repositoryId, path: spec.path, repository_root: spec.repositoryRoot });
      const endpoint = spec.group === 'history' ? 'history/file' : 'comparison';
      if (spec.group === 'history') {
        query.set('commit', spec.commit!);
        if (spec.baseCommit) query.set('base_commit', spec.baseCommit);
      } else {
        query.set('comparison', spec.group);
        const root = resourceFileRootUri(spec.repositoryRoot)!;
        const resource = workspaceFileUri(spec, spec.repositoryRoot, root);
        const similarity = Math.trunc(this.configuration.getValue<number>('git.similarityThreshold', { resource }));
        if (similarity > 0 && similarity < 101 && similarity !== 50) query.set('similarity_threshold', String(similarity));
      }
      if (spec.originalRepositoryPath !== undefined) query.set('original_repository_path', spec.originalRepositoryPath);
      if (spec.worktreeFile || spec.baseline?.indexOnly) query.set('original_only', 'true');
      const data = await gateway.request<WorkspaceGitComparisonDTO>(
        `/api/v1/workspace/git/${endpoint}?${query}`, { signal }, workspaceKey);
      signal.throwIfAborted();
      if (data.workspace_id !== spec.workspaceId || data.repository_id !== spec.repositoryId || data.path !== spec.path
        || data.comparison !== spec.group || (data.original_repository_path ?? undefined) !== spec.originalRepositoryPath
        || (data.commit ?? undefined) !== spec.commit || (data.base_commit ?? undefined) !== spec.baseCommit) {
        throw new Error(t('workbench.git.ownerMismatch'));
      }
      return data;
    } finally { releaseToken(); releaseGateway(); }
  }

  async openInput(spec: GitComparison, label: string, preserveFocus: boolean, file?: URI): Promise<IResourceDiffEditorInput> {
    const { original, modified } = gitDiffResources(spec, file);
    const existing = [this.models.getModel(original), file ? null : this.models.getModel(modified)] as const;
    if (existing.some(Boolean)) {
      const result = await this.load({ ...spec, worktreeFile: !!file }, workspaceFileRequestKey(spec, original));
      for (const [index, model] of existing.entries()) {
        if (model && !model.isDisposed()) {
          const content = result[index ? 'modified' : 'original'] ?? '';
          if (model.getValue() !== content) model.setValue(content);
          const revision = index === 0 ? result.original_revision : result.modified_revision;
          if (revision) this.revisions.set(model, revision);
        }
      }
    }
    return { original: { resource: original }, modified: { resource: modified }, label,
      options: { pinned: true, preserveFocus } };
  }

  mergeInput(spec: GitComparison, result: URI, preserveFocus: boolean, rebasing: boolean,
    labels: { current: string; incoming: string }): IResourceMergeEditorInput {
    const [base, output, currentResource, incomingResource] = workspaceComparisonResources(spec, [
      gitComparisonUri(spec, 'base'), result, gitComparisonUri(spec, 'current'), gitComparisonUri(spec, 'incoming'),
    ]);
    const current = { resource: currentResource, label: labels.current };
    const incoming = { resource: incomingResource, label: labels.incoming };
    return { base: { resource: base }, result: { resource: output },
      input1: rebasing ? current : incoming, input2: rebasing ? incoming : current, options: { preserveFocus } };
  }

  async provideTextContent(resource: URI) {
    const spec = gitComparisonSource(resource);
    const existing = this.models.getModel(resource);
    if (existing) return existing;
    const result = await this.load(spec, workspaceFileRequestKey(spec, resource)).catch(error => {
      throw createEditorOpenError(error instanceof Error ? error : String(error), [], { forceMessage: true });
    });
    const existingAfterLoad = this.models.getModel(resource);
    if (existingAfterLoad) return existingAfterLoad;
    if (spec.baseline && result.original == null && result.modified == null) return null;
    if (spec.group === 'conflict' && !result.merge) throw new Error(t('workbench.git.ownerMismatch'));
    const text = spec.side === 'original' || spec.side === 'modified' ? result[spec.side] : result.merge?.[spec.side];
    const model = this.models.createModel(text ?? '', this.languages.createByFilepathOrFirstLine(resource), resource);
    const revision = spec.side === 'original' ? result.original_revision : spec.side === 'modified' ? result.modified_revision : undefined;
    if (revision) this.revisions.set(model, revision);
    return model;
  }

  revision(resource: URI): string | undefined {
    const model = this.models.getModel(resource);
    return model ? this.revisions.get(model) : undefined;
  }

  replaceSide(resource: URI, base: string, content: string, revision: string): void {
    const model = this.models.getModel(resource);
    if (model && this.revisions.get(model) === base) {
      this.revisions.set(model, revision);
      model.setValue(content);
    }
  }
}
registerWorkbenchContribution2(GitComparisonDocuments.ID, GitComparisonDocuments, WorkbenchPhase.BlockRestore);
