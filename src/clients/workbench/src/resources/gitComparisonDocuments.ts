import { t } from '../../../shared/core/i18n/index.js';
import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { ILanguageService } from '../../upstream/src/vs/editor/common/languages/language.js';
import { IModelService } from '../../upstream/src/vs/editor/common/services/model.js';
import { ITextModelService, type ITextModelContentProvider } from '../../upstream/src/vs/editor/common/services/resolverService.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { createEditorOpenError, EditorInputCapabilities, type IResourceDiffEditorInput } from '../../upstream/src/vs/workbench/common/editor.js';
import { TextResourceEditorInput } from '../../upstream/src/vs/workbench/common/editor/textResourceEditorInput.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { gatewayWorkspaceKey, type WorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import type { WorkspaceGitComparisonDTO } from '../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import { gateway } from '../workspace/agentApi.js';
import { workspaceContext } from '../workspace/workspaceContext.js';

export const gitComparisonScheme = 'boxteam-git-comparison';
export type GitGroup = 'staged' | 'unstaged' | 'untracked' | 'conflict';
export interface GitComparison extends WorkspaceOwner { repositoryId: string; path: string; group: GitGroup }
type Side = 'original' | 'modified';

export class GitComparisonSideInput extends TextResourceEditorInput {
  override get capabilities(): EditorInputCapabilities {
    return (super.capabilities | EditorInputCapabilities.Readonly) & ~EditorInputCapabilities.CanDropIntoEditor;
  }
  override isReadonly(): boolean { return true; }
}

export function gitComparisonUri(spec: GitComparison, side: Side): URI {
  const name = decodeURIComponent(spec.path.split('/').at(-1) ?? '');
  return URI.from({ scheme: gitComparisonScheme, authority: spec.gatewayId,
    path: `/${spec.workspaceId}/${spec.repositoryId}/${spec.group}/${side}/${name}`,
    query: new URLSearchParams({ path: spec.path }).toString() });
}

export function gitComparisonSource(resource: URI): GitComparison & { side: Side } {
  const [, workspaceId, repositoryId, group, side] = resource.path.split('/');
  const query = new URLSearchParams(resource.query), path = query.get('path');
  if (resource.scheme !== gitComparisonScheme || !resource.authority || !workspaceId || !/^[a-f0-9]{64}$/.test(repositoryId)
    || !(group === 'staged' || group === 'unstaged' || group === 'untracked' || group === 'conflict')
    || !(side === 'original' || side === 'modified') || !path || !path.startsWith('boxteam:')
    || resource.fragment || query.size !== 1) throw new Error(t('workbench.git.invalidComparison'));
  return { gatewayId: resource.authority, workspaceId, repositoryId, path, group, side };
}

/** 两侧和并发分屏共用同一次查询；完成后存活正文只由原生编辑器引用。 */
export class GitComparisonDocuments extends Disposable implements ITextModelContentProvider {
  static readonly ID = 'boxteam.gitComparisonDocuments';
  private readonly pending = new Map<string, Promise<WorkspaceGitComparisonDTO>>();

  constructor(@ITextModelService resolver: ITextModelService,
    @IModelService private readonly models: IModelService,
    @ILanguageService private readonly languages: ILanguageService,
  ) {
    super();
    this._register(resolver.registerTextModelContentProvider(gitComparisonScheme, this));
  }

  private load(spec: GitComparison): Promise<WorkspaceGitComparisonDTO> {
    const key = JSON.stringify([spec.gatewayId, spec.workspaceId, spec.repositoryId, spec.path, spec.group]);
    const current = this.pending.get(key);
    if (current) return current;
    const task = this.read(spec).finally(() => { this.pending.delete(key); });
    this.pending.set(key, task);
    return task;
  }

  private async read(spec: GitComparison): Promise<WorkspaceGitComparisonDTO> {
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
      const target = await gateway.resolveWorkspaceTarget(spec, signal);
      signal.throwIfAborted();
      if (target.status !== 'ready') throw new Error(t('workbench.git.workspaceUnavailable', target.status));
      const query = new URLSearchParams({ repository_id: spec.repositoryId, path: spec.path, comparison: spec.group });
      const data = await gateway.request<WorkspaceGitComparisonDTO>(
        `/api/v1/workspace/git/comparison?${query}`, { signal }, gatewayWorkspaceKey(target));
      signal.throwIfAborted();
      if (data.workspace_id !== spec.workspaceId || data.repository_id !== spec.repositoryId || data.path !== spec.path
        || data.comparison !== spec.group) throw new Error(t('workbench.git.ownerMismatch'));
      return data;
    } finally { releaseToken(); releaseGateway(); }
  }

  async openInput(spec: GitComparison, label: string, preserveFocus: boolean): Promise<IResourceDiffEditorInput> {
    const original = gitComparisonUri(spec, 'original'), modified = gitComparisonUri(spec, 'modified');
    const existing = [this.models.getModel(original), this.models.getModel(modified)] as const;
    if (existing.some(Boolean)) {
      const result = await this.load(spec);
      for (const [index, model] of existing.entries()) {
        if (model && !model.isDisposed()) {
          const content = result[index ? 'modified' : 'original'] ?? '';
          if (model.getValue() !== content) model.setValue(content);
        }
      }
    }
    return { original: { resource: original }, modified: { resource: modified }, label,
      options: { pinned: true, preserveFocus } };
  }

  async provideTextContent(resource: URI) {
    const spec = gitComparisonSource(resource);
    const existing = this.models.getModel(resource);
    if (existing) return existing;
    const text = (await this.load(spec).catch(error => {
      throw createEditorOpenError(error instanceof Error ? error : String(error), [], { forceMessage: true });
    }))[spec.side] ?? '';
    return this.models.getModel(resource) ?? this.models.createModel(text, this.languages.createByFilepathOrFirstLine(resource), resource);
  }
}
registerWorkbenchContribution2(GitComparisonDocuments.ID, GitComparisonDocuments, WorkbenchPhase.BlockRestore);
