import { RunOnceScheduler } from '../../upstream/src/vs/base/common/async.js';
import type { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { Codicon } from '../../upstream/src/vs/base/common/codicons.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { Disposable, DisposableMap } from '../../upstream/src/vs/base/common/lifecycle.js';
import { basename } from '../../upstream/src/vs/base/common/resources.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { IClipboardService } from '../../upstream/src/vs/platform/clipboard/common/clipboardService.js';
import { CommandsRegistry, ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { IContextKeyService, RawContextKey } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';
import { ISCMService } from '../../upstream/src/vs/workbench/contrib/scm/common/scm.js';
import { ITimelineService, type TimelineItem, type TimelineOptions, type TimelineProvider } from '../../upstream/src/vs/workbench/contrib/timeline/common/timeline.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { getWorkspaceTimelinePage } from '../../upstream/extensions/git/src/timelineProvider.js';
import type { WorkspaceGitTimelineEntry } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import { gitComparisonSource, gitDiffResources, type GitComparison } from '../resources/gitComparisonDocuments.js';
import type { WorkspaceGitProvider, WorkspaceGitResource } from './sourceControl.js';
import { gitProviderForUri } from './gitLocalActions.js';
import { workspaceFileConnection, workspaceFileSource } from './workspaceFiles.js';

interface TimelineTarget {
  repository: string;
  revision?: string;
  diff?: GitComparison;
  file?: string;
  workingFile?: boolean;
}

type TimelineCursor = { commit: string; path?: string; skip?: number };

export class WorkspaceGitTimeline extends Disposable implements TimelineProvider {
  readonly id = 'git-history';
  readonly scheme = 'backyard-file';
  readonly label;
  private readonly changes = this._register(new Emitter<readonly URI[] | undefined>());
  readonly onDidChange = this.changes.event;
  private readonly workspaceChanges = this._register(new Emitter<void>());
  private readonly repositories = this._register(new DisposableMap<string>());
  private readonly refresh = this._register(new RunOnceScheduler(() => {
    this.changes.fire(undefined);
    this.workspaceChanges.fire();
  }, 0));
  private selection?: TimelineTarget;

  constructor(private readonly translate: (message: string) => string, private readonly Provider: typeof WorkspaceGitProvider,
    @ISCMService private readonly scm: ISCMService,
    @ITimelineService timeline: ITimelineService,
    @IConfigurationService private readonly configuration: IConfigurationService,
    @IContextKeyService contexts: IContextKeyService,
  ) {
    super();
    this.label = translate('Git History');
    const selectedForCompare = new RawContextKey<boolean>('git.timeline.selectedForCompare', false).bindTo(contexts);
    const add = (provider: unknown) => {
      if (!(provider instanceof Provider)) return;
      this.repositories.set(provider.id, provider.onDidChangeResources(() => this.refresh.schedule()));
      this.refresh.schedule();
    };
    for (const { provider } of scm.repositories) add(provider);
    this._register(scm.onDidAddRepository(({ provider }) => add(provider)));
    this._register(scm.onDidRemoveRepository(({ provider }) => {
      this.repositories.deleteAndDispose(provider.id);
      if (this.selection?.repository === provider.id) {
        this.selection = undefined;
        selectedForCompare.reset();
      }
      this.refresh.schedule();
    }));
    this._register(configuration.onDidChangeConfiguration(event => {
      if (event.affectsConfiguration('git.timeline')) this.refresh.schedule();
    }));
    this._register(timeline.registerTimelineProvider(this));
    this._register(timeline.registerWorkspaceTimelineProvider({
      id: this.id, label: this.label, onDidChange: this.workspaceChanges.event,
      provideWorkspaceTimeline: (options, token) => this.provideWorkspaceTimeline(options, token),
      dispose() {},
    }));
    this._register(CommandsRegistry.registerCommand('git.timeline.selectForCompare', (_accessor, context: TimelineItem) => {
      const entry = this.target(context);
      if (!entry?.diff) return;
      this.selection = entry;
      selectedForCompare.set(true);
    }));
    this._register(CommandsRegistry.registerCommand('git.timeline.compareWithSelected', async (accessor, context: TimelineItem) => {
      const entry = this.target(context), selected = this.selection;
      if (!entry?.diff || !selected?.diff || !entry.file || selected.file !== entry.file
        || selected.repository !== entry.repository) return;
      await accessor.get(IEditorService).openEditor({ original: { resource: this.resources(selected).modified },
        modified: { resource: this.resources(entry).modified }, options: { pinned: false, preserveFocus: true } });
    }));
    this._register(CommandsRegistry.registerCommand('git.timeline.openDiff', async (accessor, context: TimelineItem) => {
      const entry = this.target(context);
      if (!entry?.diff) return;
      const { original, modified } = this.resources(entry);
      const file = entry.file ? basename(URI.parse(entry.file)) : '';
      const comparison = entry.diff.group === 'staged' ? this.translate('{0} (Index)').replace('{0}', file)
        : entry.diff.group === 'unstaged' ? this.translate('{0} (Working Tree)').replace('{0}', file)
          : `${file} (${entry.diff.baseCommit?.slice(0, 8) ?? '∅'}) ↔ ${file} (${entry.revision?.slice(0, 8)})`;
      await accessor.get(IEditorService).openEditor({ original: { resource: original }, modified: { resource: modified },
        label: comparison, options: { pinned: false, preserveFocus: true } });
    }));
    this._register(CommandsRegistry.registerCommand('git.timeline.viewCommit', async (accessor, context: TimelineItem) => {
      const entry = this.target(context);
      const provider = entry && this.providers().find(candidate => candidate.id === entry.repository);
      if (!provider || !entry?.revision) return;
      await openGitCommit(accessor.get(ICommandService), provider, entry.revision, entry.diff?.path,
        entry.diff && this.resources(entry).modified);
    }));
    for (const id of ['git.timeline.copyCommitId', 'git.timeline.copyCommitMessage']) {
      this._register(CommandsRegistry.registerCommand(id, async (accessor, context: TimelineItem) => {
        const entry = this.target(context);
        const clipboard = accessor.get(IClipboardService);
        if (!entry?.revision) return;
        const provider = this.providers().find(candidate => candidate.id === entry.repository);
        if (!provider) return;
        const content = id.endsWith('CommitId') ? entry.revision : (await provider.history.resolveHistoryItem(entry.revision,
          undefined, entry.diff && this.resources(entry).modified))?.message;
        if (content !== undefined) await clipboard.writeText(content);
      }));
    }
  }

  private providers(): WorkspaceGitProvider[] {
    return [...this.scm.repositories].map(value => value.provider).filter(provider => provider instanceof this.Provider);
  }

  private target(item: TimelineItem | undefined): TimelineTarget | undefined {
    if (item?.source !== this.id || !item.handle) return;
    return JSON.parse(item.handle) as TimelineTarget;
  }

  private resources(entry: TimelineTarget) {
    return gitDiffResources(entry.diff!, entry.workingFile && entry.file ? URI.parse(entry.file) : undefined);
  }

  async provideTimeline(uri: URI, options: TimelineOptions, token: CancellationToken) {
    const repo = gitProviderForUri(uri, this.providers());
    if (!repo) return { source: this.id, items: [] };
    const { path } = workspaceFileSource(uri);
    const root = workspaceFileSource(repo.rootUri).path;
    const cursor = options.cursor ? JSON.parse(options.cursor) as TimelineCursor : undefined;
    const response = await repo.history.timeline(path, cursor, Math.min(options.limit ?? 50, 100), token, uri);
    if (!response) return;
    const items = response.entries.map(entry => this.commitItem(repo, root, entry, uri));
    if (!cursor) {
      const config = { resource: repo.rootUri };
      const changes = repo.groups.flatMap(group => group.resources.filter(resource => resource.file.toString() === uri.toString()));
      const staged = changes.find(entry => entry.resourceGroup.kind === 'staged');
      const unstaged = changes.find(entry => entry.resourceGroup.kind === 'unstaged' && !!entry.entry.unstaged);
      if (staged) items.unshift(this.changeItem(repo, staged, root, false, uri));
      if (unstaged && this.configuration.getValue<boolean>('git.timeline.showUncommitted', config)) {
        items.unshift(this.changeItem(repo, unstaged, root, true, uri));
      }
    }
    return { source: this.id, items, cursor: response.next_commit
      ? JSON.stringify({ commit: response.next_commit, path: response.next_path }) : undefined };
  }

  private async provideWorkspaceTimeline(options: TimelineOptions, token: CancellationToken) {
    const saved = options.cursor ? JSON.parse(options.cursor) as Record<string, TimelineCursor> : undefined;
    const limit = Math.min(options.limit ?? 50, 99);
    const rows = await Promise.all(this.providers().flatMap(repo => {
      const cursor = saved ? saved[repo.id] : repo.committedRevision && { commit: repo.committedRevision, skip: 0 };
      if (!cursor) return [];
      return [repo.history.timeline(undefined, cursor, limit + 1, token).then(result => ({
        root: repo.id, commits: result?.entries ?? [], skip: cursor.skip ?? 0, repo, cursor,
      }))];
    }));
    const { page, nextSkip } = getWorkspaceTimelinePage(rows, limit, (entry, index) => this.timestamp(rows[index].repo, entry));
    const items = page.map(({ log, commit }) => {
      const { repo } = rows[log];
      return this.commitItem(repo, workspaceFileSource(repo.rootUri).path, commit);
    });
    const next = nextSkip && Object.fromEntries(rows.filter(row => nextSkip[row.root] !== undefined)
      .map(row => [row.root, { ...row.cursor, skip: nextSkip[row.root] }]));
    return { source: this.id, items, cursor: next && JSON.stringify(next) };
  }

  private timestamp(repo: WorkspaceGitProvider, entry: WorkspaceGitTimelineEntry): number {
    return Number(this.configuration.getValue<string>('git.timeline.date', { resource: repo.rootUri }) === 'authored'
      ? entry.commit?.timestamp : entry.committed_at);
  }

  private item(target: TimelineTarget, contextValue: string, label: string, timestamp: number,
    description?: string, tooltip?: string): TimelineItem {
    const handle = JSON.stringify(target);
    const id = target.diff ? 'git.timeline.openDiff' : 'git.timeline.viewCommit';
    return { source: this.id, handle, contextValue, label, description, timestamp, tooltip,
      themeIcon: target.diff?.group === 'unstaged' ? Codicon.circleOutline : Codicon.gitCommit,
      command: { id, title: this.translate(target.diff ? 'Open Comparison' : 'Open Commit'), arguments: [{ source: this.id, handle }] } };
  }

  private commitItem(repo: WorkspaceGitProvider, root: string, entry: WorkspaceGitTimelineEntry, uri?: URI): TimelineItem {
    const commit = entry.commit!;
    const diff: GitComparison | undefined = entry.path ? { ...repo.owner, gatewayConnectionId: workspaceFileConnection(repo.owner, uri),
      repositoryRoot: root, repositoryId: repo.repositoryId,
      path: entry.path, group: 'history', commit: commit.id, baseCommit: entry.previous_commit ?? undefined,
      originalRepositoryPath: entry.previous_path ?? undefined } : undefined;
    const description = [!uri ? repo.name : undefined,
      this.configuration.getValue<boolean>('git.timeline.showAuthor', { resource: repo.rootUri }) ? commit.author : undefined]
      .filter(Boolean).join(' • ');
    return this.item({ repository: repo.id, revision: commit.id, diff, file: uri?.toString() },
      `git:${diff ? 'file' : uri ? 'folder' : 'workspace'}:commit`, commit.subject, this.timestamp(repo, entry), description,
      [commit.author, commit.message].filter(Boolean).join('\n\n'));
  }

  private changeItem(repo: WorkspaceGitProvider, entry: WorkspaceGitResource, root: string, workingFile: boolean, uri: URI): TimelineItem {
    const diff: GitComparison = { ...repo.owner, gatewayConnectionId: workspaceFileConnection(repo.owner, uri),
      repositoryId: repo.repositoryId, repositoryRoot: root, path: entry.entry.path,
      group: workingFile ? 'unstaged' : 'staged', originalRepositoryPath: entry.entry.original_repository_path ?? undefined };
    return this.item({ repository: repo.id, diff, file: entry.file.toString(), workingFile: workingFile && entry.entry.unstaged !== 'D' },
      workingFile ? 'git:file:working' : 'git:file:index', this.translate(workingFile ? 'Uncommitted Changes' : 'Staged Changes'),
      Date.now(), undefined, typeof entry.decorations.tooltip === 'string' ? entry.decorations.tooltip : undefined);
  }
}

export async function openGitCommit(commands: ICommandService, provider: WorkspaceGitProvider, revision: string, path?: string, resource?: URI) {
  const commit = await provider.history.resolveHistoryItem(revision, undefined, resource);
  if (!commit) return;
  const parent = commit.parentIds[0];
  const resources = await provider.history.provideHistoryItemChanges(commit.id, parent, undefined, resource);
  const modifiedUri = path ? resources.find(change =>
    change.modifiedUri && gitComparisonSource(change.modifiedUri).path === path)?.modifiedUri : undefined;
  const multiDiffSourceUri = URI.from({ scheme: 'scm-history-item', authority: provider.owner.gatewayId,
    path: `/${provider.owner.workspaceId}/${provider.repositoryId}/${parent ?? ''}..${commit.id}` });
  await commands.executeCommand('_workbench.openMultiDiffEditor', {
    multiDiffSourceUri, title: `${commit.displayId} - ${commit.subject}`, resources,
    reveal: modifiedUri ? { modifiedUri } : undefined,
  });
}
