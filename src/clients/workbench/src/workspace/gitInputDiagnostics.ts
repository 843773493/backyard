import { DisposableStore, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import type { URI } from '../../upstream/src/vs/base/common/uri.js';
import { Range } from '../../upstream/src/vs/editor/common/core/range.js';
import type { CodeAction } from '../../upstream/src/vs/editor/common/languages.js';
import type { ITextModel } from '../../upstream/src/vs/editor/common/model.js';
import type { ILanguageFeaturesService } from '../../upstream/src/vs/editor/common/services/languageFeatures.js';
import { IModelService } from '../../upstream/src/vs/editor/common/services/model.js';
import { CommandsRegistry } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { IConfigurationService } from '../../upstream/src/vs/platform/configuration/common/configuration.js';
import { MarkerSeverity, type IMarkerData, type IMarkerService } from '../../upstream/src/vs/platform/markers/common/markers.js';
import { DiagnosticCodes, gitLineLengthMessage, gitWhitespaceMessage, gitWrapMessageLine } from '../../upstream/extensions/git/src/diagnostics.js';

const keys = ['git.inputValidation', 'git.inputValidationLength', 'git.inputValidationSubjectLength'];
const owner = 'git';
const applyInputFix = '_backyard.git.applyInputFix';

CommandsRegistry.registerCommand(applyInputFix, (accessor, resource: URI, version: number,
  edits: { range: Range; text: string }[]) => {
  // SCM provider 已持有模型。直接操作同一模型，避免 BulkEdit 的临时引用释放它。
  const model = accessor.get(IModelService).getModel(resource);
  if (!model || model.getVersionId() !== version) return;
  model.pushStackElement();
  model.pushEditOperations(null, edits, () => null);
  model.pushStackElement();
});

export function observeGitInputDiagnostics(model: ITextModel, resource: URI, configuration: IConfigurationService,
  markers: IMarkerService, features: ILanguageFeaturesService, translate: (message: string, ...values: number[]) => string,
): DisposableStore {
  const disposables = new DisposableStore();
  const threshold = (line: number) => {
    const limit = configuration.getValue<number>('git.inputValidationLength', { resource }) ?? 50;
    return Math.max(1, line === 1 ? configuration.getValue<number>('git.inputValidationSubjectLength', { resource }) ?? limit : limit);
  };
  const update = () => {
    const diagnostics: IMarkerData[] = [];
    if (configuration.getValue<boolean>('git.inputValidation', { resource })) {
      if (gitWhitespaceMessage(model.getValue())) {
        diagnostics.push({ ...model.getFullModelRange(), severity: MarkerSeverity.Warning, code: DiagnosticCodes.empty_message,
          message: translate('Current commit message only contains whitespace characters') });
      } else {
        for (let line = 1; line <= model.getLineCount(); line++) {
          const length = model.getLineLength(line), limit = threshold(line);
          if (length <= limit) continue;
          diagnostics.push({ ...new Range(line, 1, line, length + 1), severity: MarkerSeverity.Warning,
            code: DiagnosticCodes.line_length, message: gitLineLengthMessage(length - limit, limit, translate) });
        }
      }
    }
    markers.changeOne(owner, model.uri, diagnostics);
  };
  disposables.add(model.onDidChangeContent(update));
  disposables.add(configuration.onDidChangeConfiguration(event => {
    if (keys.some(key => event.affectsConfiguration(key, { resource }))) update();
  }));
  disposables.add(toDisposable(() => markers.remove(owner, [model.uri])));
  disposables.add(features.codeActionProvider.register({ language: 'scminput', scheme: model.uri.scheme, pattern: model.uri.path }, {
    providedCodeActionKinds: ['quickfix'],
    provideCodeActions(document, selection) {
      if (document !== model) return;
      const diagnostics = markers.read({ owner, resource: model.uri });
      const wrap = (diagnostic: IMarkerData) => gitWrapMessageLine(model.getLineContent(diagnostic.startLineNumber),
        threshold(diagnostic.startLineNumber)).join(model.getEOL());
      const action = (title: string, values: IMarkerData[], edit: (value: IMarkerData) => string): CodeAction => ({
        title: translate(title), kind: 'quickfix', diagnostics: values,
        command: { id: applyInputFix, title: translate(title), arguments: [model.uri, model.getVersionId(),
          values.map(value => ({ range: Range.lift(value), text: edit(value) }))] },
      });
      const actions: CodeAction[] = [];
      const matching = diagnostics.find(value => Range.containsRange(value, selection));
      if (matching?.code === DiagnosticCodes.empty_message) actions.push(action('Clear whitespace characters', [matching], () => ''));
      if (matching?.code === DiagnosticCodes.line_length) {
        actions.push(action('Hard wrap line', [matching], wrap));
        const longLines = diagnostics.filter(value => value.code === DiagnosticCodes.line_length);
        if (longLines.length > 1) actions.push(action('Hard wrap all lines', longLines, wrap));
      }
      return { actions, dispose() {} };
    },
  }));
  update();
  return disposables;
}
