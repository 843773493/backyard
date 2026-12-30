import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
import type { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { observableValue, transaction } from '../../upstream/src/vs/base/common/observable.js';
import type { URI } from '../../upstream/src/vs/base/common/uri.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import type { ISCMHistoryItem, ISCMHistoryItemChange, ISCMHistoryItemRef, ISCMHistoryItemRefsChangeEvent,
  ISCMHistoryOptions, ISCMHistoryProvider } from '../../upstream/src/vs/workbench/contrib/scm/common/history.js';
import { t } from '../../../shared/core/i18n/index.js';
import { type WorkspaceRouteOwner } from '../../../web/src/api/workspaceIdentity.js';
import type { WorkspaceGitBlameDTO, WorkspaceGitHistoryAncestorDTO, WorkspaceGitHistoryChangesDTO, WorkspaceGitHistoryCommit,
  WorkspaceGitHistoryPageDTO, WorkspaceGitHistoryRef, WorkspaceGitHistoryRefsDTO, WorkspaceGitTimelineDTO } from '@backyard/protocol/json/workspace/v2/public';
import { resourceFileRootUri } from '../../../web/src/utils/workspaceFileReferences.js';
import { gitComparisonUri, type GitComparison } from '../resources/gitComparisonDocuments.js';
import { gateway } from './agentApi.js';
import { workspaceFileConnection, workspaceFileRequestKey, workspaceFileUri } from './workspaceFiles.js';

export interface WorkspaceGitHistoryItemRef extends ISCMHistoryItemRef {
  readonly tagObject?: string;
}

/** 原生 SCM History 管理分页、选择和图层；适配器只把目标 Git refs／对象投影到其公开接口。 */
export class WorkspaceGitHistory extends Disposable implements ISCMHistoryProvider {
  readonly historyItemRef = observableValue<ISCMHistoryItemRef | undefined>(this, undefined);
  readonly historyItemRemoteRef = observableValue<ISCMHistoryItemRef | undefined>(this, undefined);
  readonly historyItemBaseRef = observableValue<ISCMHistoryItemRef | undefined>(this, undefined);
  readonly historyItemRefChanges = observableValue<ISCMHistoryItemRefsChangeEvent>(this,
    { added: [], removed: [], modified: [], silent: false });
  private refs: readonly WorkspaceGitHistoryRef[] = [];
  private loadedRevision?: number;
  private observation?: { revision: number; controller: AbortController };

  constructor(private readonly owner: WorkspaceRouteOwner, private readonly id: string, private readonly root: string,
    private readonly rootUri: URI, private readonly configuration: IConfigurationService) { super(); }

  observe(revision: number | undefined, report: (error: unknown) => void): void {
    if (this.observation?.revision === revision) return;
    this.observation?.controller.abort();
    this.observation = undefined;
    if (revision === undefined || this.loadedRevision === revision) return;
    const controller = new AbortController();
    this.observation = { revision, controller };
    void this.updateRefs(controller.signal).then(() => {
      if (!controller.signal.aborted) this.loadedRevision = revision;
    }).catch(error => { if (!controller.signal.aborted) report(error); }).finally(() => {
      if (this.observation?.controller === controller) this.observation = undefined;
    });
  }

  private async request<T extends { workspace_id: string; repository_id: string }>(
    endpoint: string, query = new URLSearchParams(), signal?: AbortSignal, resource?: URI,
  ): Promise<T> {
    query.set('repository_id', this.id);
    const result = await gateway.request<T>(`/api/v1/workspace/git/history/${endpoint}?${query}`, { signal },
      resource ? workspaceFileRequestKey(this.owner, resource) : workspaceRequestKey(this.owner));
    signal?.throwIfAborted();
    if (result.workspace_id !== this.owner.workspaceId || result.repository_id !== this.id) throw new Error(t('workbench.git.ownerMismatch'));
    return result;
  }

  private async cancellable<T>(token: CancellationToken | undefined, read: (signal: AbortSignal) => Promise<T>): Promise<T | undefined> {
    if (token?.isCancellationRequested) return;
    const controller = new AbortController();
    const handle = token?.onCancellationRequested(() => controller.abort());
    try { return await read(controller.signal); }
    catch (error) { if (!controller.signal.aborted) throw error; }
    finally { handle?.dispose(); }
  }

  private toRef(ref: WorkspaceGitHistoryRef, current = false): WorkspaceGitHistoryItemRef {
    return { id: ref.id, name: ref.name, revision: ref.revision ?? undefined, tagObject: ref.tag_object ?? undefined,
      icon: current ? Codicon.target : ref.id.startsWith('refs/tags/') ? Codicon.tag : Codicon.gitBranch };
  }

  private async updateRefs(signal: AbortSignal): Promise<void> {
    const { head, upstream, base, refs: references } = await this.request<WorkspaceGitHistoryRefsDTO>('refs',
      new URLSearchParams({ include_branch_base: 'true' }), signal);
    if (!head) throw new Error(t('workbench.git.ownerMismatch'));
    const refs = references.filter(ref => ref.revision);
    const previous = new Map(this.refs.map(ref => [ref.id, ref]));
    const current = new Set(refs.map(ref => ref.id));
    const added = refs.filter(ref => !previous.has(ref.id)).map(ref => this.toRef(ref));
    const modified = refs.flatMap(ref => {
      const before = previous.get(ref.id);
      return before && (before.revision !== ref.revision || before.tag_object !== ref.tag_object) ? [this.toRef(ref)] : [];
    });
    const removed = this.refs.filter(ref => !current.has(ref.id)).map(ref => this.toRef(ref));
    const oldHead = this.historyItemRef.get(), oldUpstream = this.historyItemRemoteRef.get();
    const oldBase = this.historyItemBaseRef.get();
    const headChanged = head.id !== oldHead?.id || head.revision !== oldHead.revision;
    const upstreamChanged = (upstream?.id ?? undefined) !== oldUpstream?.id ||
      (upstream?.revision ?? undefined) !== oldUpstream?.revision;
    const baseChanged = base?.id !== oldBase?.id || (base?.revision ?? undefined) !== oldBase?.revision;
    this.refs = refs;
    transaction(tx => {
      if (headChanged) this.historyItemRef.set(this.toRef(head, true), tx);
      if (upstreamChanged) this.historyItemRemoteRef.set(upstream ? this.toRef(upstream) : undefined, tx);
      if (baseChanged) this.historyItemBaseRef.set(base ? this.toRef(base) : undefined, tx);
      if (added.length || modified.length || removed.length || headChanged || upstreamChanged || baseChanged) {
        this.historyItemRefChanges.set({ added, modified, removed, silent: false }, tx);
      }
    });
  }

  async provideHistoryItemRefs(ids?: string[]): Promise<ISCMHistoryItemRef[]> {
    return this.refs.filter(ref => !ids || ids.includes(ref.id)).map(ref => this.toRef(ref));
  }

  private toItem(commit: WorkspaceGitHistoryCommit): ISCMHistoryItem {
    const count = this.configuration.getValue<number>('git.commitShortHashLength', { resource: this.rootUri });
    return {
      id: commit.id, parentIds: commit.parents, subject: commit.subject, message: commit.message,
      author: commit.author, authorEmail: commit.email, authorIcon: Codicon.account, timestamp: Number(commit.timestamp),
      displayId: commit.id.slice(0, count),
      references: this.refs.filter(ref => ref.revision === commit.id).map(ref => this.toRef(ref, ref.id === this.historyItemRef.get()?.id)),
    };
  }

  async provideHistoryItems(options: ISCMHistoryOptions, token?: CancellationToken): Promise<ISCMHistoryItem[]> {
    const revisions = (options.historyItemRefs ?? []).filter(ref => !!ref.match(/^[0-9a-f]{40}(?:[0-9a-f]{24})?$/));
    if (!revisions.length) return [];
    const query = new URLSearchParams({ skip: String(options.skip ?? 0), limit: String(typeof options.limit === 'number' ? options.limit : 50) });
    for (const revision of new Set(revisions)) query.append('revision', revision);
    if (options.filterText?.trim()) query.set('search', options.filterText.trim());
    const page = await this.cancellable(token, signal => this.request<WorkspaceGitHistoryPageDTO>('commits', query, signal));
    return page?.commits.map(commit => this.toItem(commit)) ?? [];
  }

  async timeline(path: string | undefined, cursor: { commit: string; path?: string; skip?: number } | undefined, limit: number,
    token: CancellationToken, resource?: URI): Promise<WorkspaceGitTimelineDTO | undefined> {
    const query = new URLSearchParams({ repository_root: this.root, limit: String(limit) });
    if (path) query.set('path', path);
    if (cursor) {
      query.set('cursor', cursor.commit);
      if (cursor.path) query.set('cursor_path', cursor.path);
      if (cursor.skip) query.set('skip', String(cursor.skip));
    }
    return this.cancellable(token, signal => this.request<WorkspaceGitTimelineDTO>('timeline', query, signal, resource));
  }

  async blame(resource: URI, path: string, commit: string | undefined, ignoreWhitespace: boolean, signal: AbortSignal): Promise<WorkspaceGitBlameDTO> {
    const query = new URLSearchParams({ repository_root: this.root, path, ignore_whitespace: String(ignoreWhitespace) });
    if (commit) query.set('commit', commit);
    const result = await this.request<WorkspaceGitBlameDTO>('blame', query, signal, resource);
    if (result.path !== path) throw new Error(t('workbench.git.ownerMismatch'));
    return result;
  }

  async provideHistoryItemChanges(id: string, parent: string | undefined, token?: CancellationToken,
    resource?: URI): Promise<ISCMHistoryItemChange[]> {
    const query = new URLSearchParams({ commit: id });
    if (parent) query.set('base_commit', parent);
    const similarity = Math.trunc(this.configuration.getValue<number>('git.similarityThreshold', { resource: this.rootUri }));
    if (similarity >= 0 && similarity <= 100 && similarity !== 50) query.set('similarity_threshold', String(similarity));
    const page = await this.cancellable(token, signal => this.request<WorkspaceGitHistoryChangesDTO>('changes', query, signal, resource));
    if (!page) return [];
    if (page.commit !== id || (parent && page.base_commit !== parent)) throw new Error(t('workbench.git.ownerMismatch'));
    const owner = resource ? { ...this.owner, gatewayConnectionId: workspaceFileConnection(this.owner, resource) } : this.owner;
    return page.changes.map(change => {
      const spec: GitComparison = { ...owner, repositoryId: this.id, repositoryRoot: this.root,
        path: change.path, group: 'history', originalRepositoryPath: change.original_repository_path ?? undefined,
        commit: id, baseCommit: page.base_commit ?? undefined };
      return { uri: workspaceFileUri(this.owner, change.path, resourceFileRootUri(this.root)!).with({ query: 'ref=' + id }),
        gitRenamed: change.kind === 'R',
        originalUri: change.kind === 'A' ? undefined : gitComparisonUri(spec, 'original'),
        modifiedUri: change.kind === 'D' ? undefined : gitComparisonUri(spec, 'modified') };
    });
  }

  async resolveHistoryItem(id: string, token?: CancellationToken, resource?: URI): Promise<ISCMHistoryItem | undefined> {
    const page = await this.cancellable(token, signal => this.request<WorkspaceGitHistoryPageDTO>('commits', new URLSearchParams({ exact: id }), signal, resource));
    const commit = page?.commits[0];
    return commit ? this.toItem(commit) : undefined;
  }

  async resolveHistoryItemRefsCommonAncestor(refs: string[], token?: CancellationToken): Promise<string | undefined> {
    const all = [...this.refs, this.historyItemRef.get(), this.historyItemRemoteRef.get()];
    const [left, right] = refs.map(value => all.find(ref => ref?.name === value || ref?.id === value || ref?.revision === value)?.revision);
    if (!left || !right) return;
    const data = await this.cancellable(token, signal =>
      this.request<WorkspaceGitHistoryAncestorDTO>('ancestor', new URLSearchParams({ left, right }), signal));
    return data?.commit ?? undefined;
  }

  async resolveHistoryItemChatContext(): Promise<undefined> { return undefined; }
  async resolveHistoryItemChangeRangeChatContext(): Promise<undefined> { return undefined; }

  override dispose(): void {
    this.observation?.controller.abort();
    super.dispose();
  }
}
