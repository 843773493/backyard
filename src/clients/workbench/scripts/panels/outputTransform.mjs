import { join } from 'node:path';

export const outputSourcePaths = [
  'src/vs/workbench/browser/parts/panel/panelActions.ts',
  'src/vs/workbench/contrib/output/browser/output.contribution.ts',
  'src/vs/workbench/contrib/output/browser/outputView.ts',
  'src/vs/workbench/contrib/output/common/outputChannelModel.ts',
];

export function transformOutput(root, path, contents, replaceOnce) {
    const upstream = join(root, 'upstream');
    if (path === join(upstream, 'src/vs/workbench/browser/parts/panel/panelActions.ts')) {
      // 最大化保留原动作及键盘入口，仅收入原生“更多操作”菜单。
      contents = replaceOnce(contents,
        "id: MenuId.PanelTitle,\n\t\t\t\tgroup: 'navigation',\n\t\t\t\torder: 1,\n\t\t\t\twhen: panelMaximizationSupportedWhen",
        "id: MenuId.PanelTitle,\n\t\t\t\tgroup: '3_layout',\n\t\t\t\torder: 1,\n\t\t\t\twhen: panelMaximizationSupportedWhen");
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/output/browser/output.contribution.ts')) {
      // 低频输出操作进入原生更多菜单，通道选择继续留在标题栏。
      contents = replaceOnce(contents,
        "group: 'navigation',\n\t\t\t\t\t\torder: 2",
        "group: '3_output',\n\t\t\t\t\t\torder: 2");
      contents = replaceOnce(contents,
        "group: 'navigation',\n\t\t\t\t\t\torder: 3,",
        "group: '3_output',\n\t\t\t\t\t\torder: 3,");
      contents = replaceOnce(contents,
        "group: 'navigation',\n\t\t\twhen: ContextKeyExpr.and(ContextKeyExpr.equals('view', OUTPUT_VIEW_ID), CONTEXT_ACTIVE_OUTPUT_LEVEL_SETTABLE)",
        "group: '3_output',\n\t\t\twhen: ContextKeyExpr.and(ContextKeyExpr.equals('view', OUTPUT_VIEW_ID), CONTEXT_ACTIVE_OUTPUT_LEVEL_SETTABLE)");
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/output/browser/outputView.ts')) {
      // Monaco 不允许隐藏全部行；原始进程输出保留结尾空行承载“无匹配”状态。
      contents = replaceOnce(contents,
        'const lineCount = model.getLineCount();\n\t\tfor (let lineNumber = fromLineNumber; lineNumber <= lineCount; lineNumber++) {',
        'const lineCount = model.getLineCount();\n\t\tconst lastContentLine = model.getLineMaxColumn(lineCount) === 1 ? lineCount - 1 : lineCount;\n\t\tfor (let lineNumber = fromLineNumber; lineNumber <= lastContentLine; lineNumber++) {');
      contents = replaceOnce(contents,
        'if (e.reason !== CursorChangeReason.Explicit) {',
        "if (this.channelId?.startsWith('backyard.log.') || e.reason !== CursorChangeReason.Explicit) {");
      contents = replaceOnce(contents, 'private readonly editor: OutputEditor;',
        'private readonly editor: OutputEditor;\n\tget outputCodeEditor(): ICodeEditor | undefined { return this.editor.getControl(); }');
      contents = replaceOnce(contents,
        'fromLineNumber >= entry.range.startLineNumber && fromLineNumber <= entry.range.endLineNumber',
        "(activeChannel.id.startsWith('backyard.log.') || fromLineNumber >= entry.range.startLineNumber) && fromLineNumber <= entry.range.endLineNumber");
      contents = replaceOnce(contents, 'for (let i = fromLogLevelEntryIndex; i < logEntries.length; i++) {',
        `const firstEntryLine = logEntries[fromLogLevelEntryIndex].range.startLineNumber;
			if (activeChannel.id.startsWith('backyard.log.') && fromLineNumber < firstEntryLine
				&& (filters.includePatterns.length || filters.excludePatterns.length)) {
				const lastFragmentLine = firstEntryLine - 1;
				const range = new Range(fromLineNumber, 1, lastFragmentLine, model.getLineMaxColumn(lastFragmentLine));
				const result = this.shouldShowLine(model, range, filters.includePatterns, filters.excludePatterns);
				if (result.show) findMatches.push(...result.matches);
				else hiddenAreas.push(range);
			}
			for (let i = fromLogLevelEntryIndex; i < logEntries.length; i++) {`);
    }
    if (path === join(upstream, 'src/vs/workbench/contrib/output/common/outputChannelModel.ts')) {
      // 受管通道还要识别 SDK 实际写入的两种记录格式，原生通道继续使用原解析规则。
      contents = replaceOnce(contents, 'export function parseLogEntryAt(',
        String.raw`const RUNTIME_LOG_TIMESTAMP = '(\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}\\.\\d{3}Z)';
const RUNTIME_LOG_FIELDS = ' service=\\S+ pid=\\d+ runtime_instance_id=\\S+ logger=(\\S+)';
const RUNTIME_LOG_LEVEL = '(info|trace|debug|error|warning)';
const RUNTIME_PRETTY = new RegExp('^' + RUNTIME_LOG_TIMESTAMP + ' (\\[' + RUNTIME_LOG_LEVEL + '\\])' + RUNTIME_LOG_FIELDS, 'i');
const RUNTIME_COMPACT = new RegExp('^timestamp=' + RUNTIME_LOG_TIMESTAMP + ' (level=' + RUNTIME_LOG_LEVEL + ')' + RUNTIME_LOG_FIELDS, 'i');

function matchLogEntry(text: string, managed: boolean): RegExpExecArray | null {
	return LOG_ENTRY_REGEX.exec(text) ?? (managed ? RUNTIME_PRETTY.exec(text) ?? RUNTIME_COMPACT.exec(text) : null);
}

export function isOutputLogEntryStart(text: string): boolean { return matchLogEntry(text, true) !== null; }

export function parseLogEntryAt(`);
      contents = replaceOnce(contents, 'model: ITextModel, lineNumber: number): ILogEntry | null',
        'model: ITextModel, lineNumber: number, managed = false): ILogEntry | null');
      contents = replaceOnce(contents, 'LOG_ENTRY_REGEX.exec(lineContent)', 'matchLogEntry(lineContent, managed)');
      contents = replaceOnce(contents, 'const timestampRange = new Range(lineNumber, 1, lineNumber, match[1].length);',
        'const timestampColumn = match[0].indexOf(match[1]) + 1;\n\t\tconst timestampRange = new Range(lineNumber, timestampColumn, lineNumber, timestampColumn + match[1].length);');
      contents = replaceOnce(contents, 'LOG_ENTRY_REGEX.test(nextLineContent)', 'matchLogEntry(nextLineContent, managed)');
      contents = replaceOnce(contents, 'process: (logEntry: ILogEntry) => T): IterableIterator<T>',
        'process: (logEntry: ILogEntry) => T, managed = false): IterableIterator<T>');
      contents = replaceOnce(contents, 'parseLogEntryAt(model, lineNumber);', 'parseLogEntryAt(model, lineNumber, managed);');
      // 受管窗口可能从日志记录的中部开始，后续可解析记录仍用真实的物理行号参与筛选。
      contents = replaceOnce(contents, 'if (!parseLogEntryAt(model, 1)) {',
        "const managedWindow = this.resource.path.split('/').at(-1)?.startsWith('backyard.log.');\n\t\t\tif (!managedWindow && !parseLogEntryAt(model, 1)) {");
      contents = replaceOnce(contents, 'changeStartLineNumber(e, logEntryStartLineNumber)))',
        'changeStartLineNumber(e, managedWindow ? e.range.startLineNumber + (lastLogEntry?.range.endLineNumber ?? 0) : logEntryStartLineNumber), managedWindow))');
    }
    return contents;
}
