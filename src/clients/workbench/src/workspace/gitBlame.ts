import { RunOnceScheduler } from '../../upstream/src/vs/base/common/async.js';
import { fromNow } from '../../upstream/src/vs/base/common/date.js';
import { MarkdownString } from '../../upstream/src/vs/base/common/htmlContent.js';
import { Disposable, DisposableStore, MutableDisposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { getCodeEditor, isDiffEditor, type ICodeEditor } from '../../upstream/src/vs/editor/browser/editorBrowser.js';
import { DefaultLinesDiffComputer } from '../../upstream/src/vs/editor/common/diff/defaultLinesDiffComputer/defaultLinesDiffComputer.js';
import type { LineRangeMapping } from '../../upstream/src/vs/editor/common/diff/rangeMapping.js';
import { InjectedTextCursorStops, type IModelDeltaDecoration, type ITextModel } from '../../upstream/src/vs/editor/common/model.js';
import { CommandsRegistry, ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { ConfigurationTarget, IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { ISCMService } from '../../upstream/src/vs/workbench/contrib/scm/common/scm.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IStatusbarService, StatusbarAlignment, type IStatusbarEntryAccessor } from '../../upstream/src/vs/workbench/services/statusbar/browser/statusbar.js';
import { gitBlameText } from '../../upstream/extensions/git/src/blame.js';
import type { WorkspaceGitBlameDTO, WorkspaceGitBlameRange } from '../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import { gitComparisonScheme, gitComparisonSource } from '../resources/gitComparisonDocuments.js';
import { gitProviderForUri } from './gitLocalActions.js';
import { openGitCommit } from './gitTimeline.js';
import type { WorkspaceGitProvider } from './sourceControl.js';
import { workspaceFileSource } from './workspaceFiles.js';
import './gitBlame.css';

const decoration = 'git.blame.editorDecoration';
const statusItem = 'git.blame.statusBarItem';
const diffComputer = new DefaultLinesDiffComputer();
const lines = (value: string) => value.split(/\r\n|\n|\r/);

interface BlameSource {
  path: string;
  commit?: string;
}

function blameSource(model: ITextModel): BlameSource | undefined {
  if (model.uri.scheme === 'backyard-file') return { path: workspaceFileSource(model.uri).path };
  if (model.uri.scheme !== gitComparisonScheme) return;
  const source = gitComparisonSource(model.uri);
  if (source.group !== 'history') return { path: source.path };
  const commit = source.side === 'original' ? source.baseCommit : source.commit;
  if (!commit) return;
  const path = source.side === 'original' && source.originalRepositoryPath
    ? source.repositoryRoot + '/' + source.originalRepositoryPath.split('/').map(encodeURIComponent).join('/') : source.path;
  return { path, commit };
}

function mapLine(line: number, changes: readonly LineRangeMapping[]): number | undefined {
  let offset = 0;
  for (const { original, modified } of changes) {
    if (line < modified.startLineNumber) break;
    if (modified.contains(line)) return;
    offset = original.endLineNumberExclusive - modified.endLineNumberExclusive;
  }
  return line + offset;
}

export class WorkspaceGitBlame extends Disposable {
  private readonly listeners = this._register(new MutableDisposable<DisposableStore>());
  private readonly status = this._register(new MutableDisposable<IStatusbarEntryAccessor>());
  private readonly rebind = this._register(new RunOnceScheduler(() => this.bind(), 0));

  constructor(private readonly translate: (text: string) => string, private readonly Provider: typeof WorkspaceGitProvider,
    @ISCMService private readonly scm: ISCMService,
    @IEditorService private readonly editors: IEditorService,
    @IConfigurationService private readonly configuration: IConfigurationService,
    @IStatusbarService private readonly statusbar: IStatusbarService,
    @INotificationService private readonly notifications: INotificationService,
  ) {
    super();
    this._register(scm.onDidAddRepository(() => this.rebind.schedule()));
    this._register(scm.onDidRemoveRepository(() => this.rebind.schedule()));
    this._register(editors.onDidActiveEditorChange(() => this.rebind.schedule()));
    this._register(configuration.onDidChangeConfiguration(event => {
      if (event.affectsConfiguration('git.blame') || event.affectsConfiguration('git.commitShortHashLength')) this.rebind.schedule();
    }));
    for (const [command, setting] of [['git.blame.toggleEditorDecoration', decoration], ['git.blame.toggleStatusBarItem', statusItem]]) {
      this._register(CommandsRegistry.registerCommand(command, () => {
        const key = setting + '.enabled';
        return configuration.updateValue(key, !configuration.getValue<boolean>(key), ConfigurationTarget.USER);
      }));
    }
    this._register(CommandsRegistry.registerCommand('git.viewCommit', async (accessor, resource: URI, revision: string, reveal?: URI) => {
      const provider = gitProviderForUri(resource, this.providers());
      if (!provider) return;
      const source = reveal?.scheme === 'backyard-file' ? workspaceFileSource(reveal) : undefined;
      await openGitCommit(accessor.get(ICommandService), provider, revision, source?.path, resource);
    }));
    this.rebind.schedule();
  }

  private providers(): WorkspaceGitProvider[] {
    return [...this.scm.repositories].map(({ provider }) => provider).filter(provider => provider instanceof this.Provider);
  }

  private activeCodeEditor(): ICodeEditor | null {
    const active = this.editors.activeTextEditorControl;
    if (isDiffEditor(active) && active.getOriginalEditor().hasTextFocus()) return active.getOriginalEditor();
    return getCodeEditor(active);
  }

  private bind(): void {
    this.listeners.clear();
    this.status.clear();
    const editor = this.activeCodeEditor(), model = editor?.getModel();
    if (!editor || !model) return;
    const scope = { resource: model.uri };
    const showEditor = this.configuration.getValue<boolean>(decoration + '.enabled', scope);
    const showStatus = this.configuration.getValue<boolean>(statusItem + '.enabled', scope);
    if (!showEditor && !showStatus) return;
    const store = new DisposableStore();
    this.listeners.value = store;
    store.add(editor.onDidChangeModel(() => this.rebind.schedule()));
    const diff = this.editors.activeTextEditorControl;
    if (isDiffEditor(diff)) {
      for (const side of [diff.getOriginalEditor(), diff.getModifiedEditor()]) {
        if (side !== editor) store.add(side.onDidFocusEditorText(() => this.rebind.schedule()));
      }
    }
    const provider = gitProviderForUri(model.uri, this.providers());
    const source = blameSource(model);
    if (!provider || !source || model.isTooLargeForSyncing()) return;
    const marks = editor.createDecorationsCollection();
    const showHover = !this.configuration.getValue<boolean>(decoration + '.disableHover', scope);
    const ignoreWhitespace = this.configuration.getValue<boolean>('git.blame.ignoreWhitespace', scope);
    const editorTemplate = this.configuration.getValue<string>(decoration + '.template', scope);
    const statusTemplate = this.configuration.getValue<string>(statusItem + '.template', scope);
    const hashLength = this.configuration.getValue<number>('git.commitShortHashLength', scope);
    let response: WorkspaceGitBlameDTO | undefined;
    let comparisons: { worktree: readonly LineRangeMapping[]; index: readonly LineRangeMapping[] } | undefined;
    let controller: AbortController | undefined;
    let navigated = false;
    const compare = () => {
      const index = response?.index ?? response?.committed;
      if (!response || index == null) return;
      const indexLines = lines(index), editorLines = model.getLinesContent();
      const options = { ignoreTrimWhitespace: false, maxComputationTimeMs: 100, computeMoves: false };
      const workingDiff = diffComputer.computeDiff(indexLines, editorLines, options);
      const indexDiff = diffComputer.computeDiff(lines(response.committed ?? ''), indexLines, options);
      return workingDiff.hitTimeout || indexDiff.hitTimeout ? undefined : { worktree: workingDiff.changes, index: indexDiff.changes };
    };
    const entry = (line: number): WorkspaceGitBlameRange | string | undefined => {
      if (!comparisons || !response) return;
      const indexLine = mapLine(line, comparisons.worktree);
      if (indexLine === undefined) return navigated ? this.translate('Not Committed Yet') : undefined;
      const headLine = mapLine(indexLine, comparisons.index);
      if (headLine === undefined) return this.translate('Not Committed Yet (Staged)');
      return response.ranges.find(row => row.start <= headLine && headLine < row.end);
    };
    const format = (template: string, row: WorkspaceGitBlameRange | string) => typeof row === 'string' ? row : gitBlameText(template, {
      hash: row.commit, hashShort: row.commit.slice(0, hashLength), subject: row.subject.slice(0, 50),
      authorName: row.author, authorEmail: row.email, authorDate: new Date(Number(row.timestamp)).toLocaleString(),
      authorDateAgo: fromNow(Number(row.timestamp), true, true),
    }).replace(/[\r\n]/g, ' ');
    const hover = (row: WorkspaceGitBlameRange) => new MarkdownString()
      .appendText(`${row.author} · ${new Date(Number(row.timestamp)).toLocaleString()}\n\n${row.subject}\n\n${row.commit.slice(0, hashLength)}`);
    const render = () => {
      if (editor.getModel() !== model) return;
      const selections = editor.getSelections() ?? [];
      const atStart = selections.length === 1 && selections[0].isEmpty() && selections[0].positionColumn === 1
        && selections[0].positionLineNumber === 1;
      const selectedLines = !navigated && atStart ? [] : [...new Set(selections.map(selection => selection.positionLineNumber))];
      if (selectedLines.length && !response && !controller && !fetchBlame.isScheduled()) fetchBlame.schedule();
      const decorations: IModelDeltaDecoration[] = [];
      for (const line of showEditor ? selectedLines : []) {
        const row = entry(line);
        if (!row) continue;
        const end = model.getLineMaxColumn(line);
        decorations.push({ range: { startLineNumber: line, endLineNumber: line, startColumn: end, endColumn: end },
          options: { description: 'git-blame', showIfCollapsed: true, after: {
            content: '    ' + format(editorTemplate, row), inlineClassName: 'backyard-git-blame',
            cursorStops: InjectedTextCursorStops.None,
          }, hoverMessage: showHover && typeof row !== 'string' ? hover(row) : undefined } });
      }
      marks.set(decorations);
      const row = showStatus && selectedLines.length ? entry(selectedLines[0]) : undefined;
      if (!row) { this.status.clear(); return; }
      const label = this.translate('Git Blame Information'), text = format(statusTemplate, row);
      const item = { name: label, text: '$(git-commit) ' + text, ariaLabel: label + ' ' + text,
        tooltip: typeof row === 'string' ? label : hover(row),
        command: typeof row === 'string' ? undefined : {
          id: 'git.viewCommit', title: this.translate('Open Commit'), arguments: [model.uri, row.commit, model.uri],
        } };
      if (this.status.value) this.status.value.update(item);
      else this.status.value = this.statusbar.getPart(editor.getContainerDomNode()).addEntry(item, 'git.blame', StatusbarAlignment.RIGHT, 200);
    };
    const recompute = store.add(new RunOnceScheduler(() => { comparisons = compare(); render(); }, 100));
    const fetchBlame = store.add(new RunOnceScheduler(() => {
      controller?.abort();
      const pending = controller = new AbortController();
      void provider.history.blame(model.uri, source.path, source.commit, ignoreWhitespace, pending.signal).then(result => {
        if (!pending.signal.aborted) { response = result; comparisons = compare(); render(); }
      }).catch(error => { if (!pending.signal.aborted) this.notifications.error(String(error)); });
    }, 100));
    store.add(toDisposable(() => { controller?.abort(); marks.clear(); }));
    store.add(model.onDidChangeContent(() => {
      comparisons = undefined;
      render();
      recompute.schedule();
    }));
    store.add(editor.onDidChangeCursorSelection(event => {
      if (event.source !== 'model' && event.source !== 'restoreState') navigated = true;
      render();
    }));
    if (!source.commit) store.add(provider.onDidChangeResources(() => {
      controller?.abort();
      controller = undefined;
      response = undefined;
      comparisons = undefined;
      render();
    }));
    render();
  }
}
