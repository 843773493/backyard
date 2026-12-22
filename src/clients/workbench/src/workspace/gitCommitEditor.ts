import { Disposable, type IDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { generateUuid } from '../../upstream/src/vs/base/common/uuid.js';
import { CommandsRegistry } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { IFileService } from '../../upstream/src/vs/platform/files/common/files.js';
import { InMemoryFileSystemProvider } from '../../upstream/src/vs/platform/files/common/inMemoryFilesystemProvider.js';
import { getWorkbenchContribution, registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { ITextFileService } from '../../upstream/src/vs/workbench/services/textfile/common/textfiles.js';
import { t } from '../../../shared/core/i18n/index.js';

const scheme = 'backyard-git-commit';
const scissors = '# ------------------------ >8 ------------------------';

export class GitCommitEditor extends Disposable {
  static readonly ID = 'backyard.gitCommitEditor';
  private readonly files = this._register(new InMemoryFileSystemProvider());
  private readonly editing = new Map<string, { uri: URI; discarded: boolean }>();

  constructor(@IFileService files: IFileService, @IEditorService private readonly editors: IEditorService,
    @ITextFileService private readonly textFiles: ITextFileService,
  ) {
    super();
    this._register(files.registerProvider(scheme, this.files));
  }

  async readMessage(repository: string, initial: string, amend: boolean, patch: string): Promise<string | undefined> {
    const previous = this.editing.get(repository);
    if (previous) {
      await this.editors.openEditor({ resource: previous.uri, options: { pinned: true } });
      return undefined;
    }
    const uri = URI.from({ scheme, authority: generateUuid(), path: '/COMMIT_EDITMSG' });
    const entry = { uri, discarded: false };
    this.editing.set(repository, entry);
    const contents = patch ? `${initial.trimEnd()}\n\n${scissors}\n${patch}` : initial;
    const initialBytes = new TextEncoder().encode(contents);
    let closeListener: IDisposable | undefined;
    try {
      await this.files.writeFile(uri, initialBytes, { create: true, overwrite: false, unlock: false, atomic: false });
      const closed = new Promise<void>(resolve => {
        closeListener = this.editors.onDidCloseEditor(event => {
          if (event.editor.resource?.toString() === uri.toString() && !this.editors.findEditors(uri).length) resolve();
        });
      });
      const editor = await this.editors.openEditor({ resource: uri, languageId: 'git-commit', options: { pinned: true, transient: true } });
      if (!editor) return undefined;
      await closed;
      if (entry.discarded) return undefined;
      let message = new TextDecoder().decode(await this.files.readFile(uri));
      if (patch) {
        const cut = message.indexOf('\n' + scissors + '\n');
        if (cut !== -1) message = message.slice(0, cut);
        else if (message.endsWith(patch)) message = message.slice(0, -patch.length);
      }
      if (!amend && message.trim() === initial.trim()) return undefined;
      return message.trim() ? message : undefined;
    } finally {
      closeListener?.dispose();
      this.editing.delete(repository);
      await this.files.delete(uri, { recursive: false, useTrash: false, atomic: false });
    }
  }

  async finish(uri: URI | undefined, discard: boolean): Promise<void> {
    const entry = uri && [...this.editing.values()].find(value => value.uri.toString() === uri.toString());
    if (!entry) return;
    if (discard) {
      await this.textFiles.revert(entry.uri);
      entry.discarded = true;
    } else if (this.textFiles.isDirty(entry.uri) && !await this.textFiles.save(entry.uri)) {
      throw new Error(t('workbench.git.selectionSaveFailed'));
    }
    await this.editors.closeEditors(this.editors.findEditors(entry.uri));
  }
}

registerWorkbenchContribution2(GitCommitEditor.ID, GitCommitEditor, WorkbenchPhase.AfterRestored);

for (const discard of [false, true]) {
  CommandsRegistry.registerCommand(discard ? 'git.commitMessageDiscard' : 'git.commitMessageAccept', (accessor, resource?: URI) => {
    const uri = resource ?? accessor.get(IEditorService).activeEditor?.resource;
    return getWorkbenchContribution<GitCommitEditor>(GitCommitEditor.ID).finish(uri, discard);
  });
}
