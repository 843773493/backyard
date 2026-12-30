import { afterAll, expect, test } from 'bun:test';
import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import ts from '../../../../src/clients/workbench/node_modules/typescript/lib/typescript.js';
import { parseTree, findNodeAtLocation } from '../../../../src/clients/workbench/upstream/src/vs/base/common/json.js';
import { RunOnceScheduler } from '../../../../src/clients/workbench/upstream/src/vs/base/common/async.js';
import { DisposableStore } from '../../../../src/clients/workbench/upstream/src/vs/base/common/lifecycle.js';
import { Emitter } from '../../../../src/clients/workbench/upstream/src/vs/base/common/event.js';
import { Severity } from '../../../../src/clients/workbench/upstream/src/vs/platform/notification/common/notification.js';
import { COMPARE_WITH_SAVED_COMMAND_ID } from '../../../../src/clients/workbench/upstream/src/vs/workbench/contrib/files/browser/fileConstants.js';
import { MarkerSeverity } from '../../../../src/clients/workbench/upstream/src/vs/platform/markers/common/markers.js';
import { HttpRequestError } from '../../../../src/clients/web/src/api/http.js';
import { TestRunContext } from '../../../harness/js/run-context.mjs';

const run = await TestRunContext.fromTestFile('tests/integration/clients/web/settings_source_diagnostics.test.mjs').prepare();
const path = 'src/clients/workbench/src/settings/sources/sourceEditor.ts';
const source = await readFile(path, 'utf8');
const parsed = ts.createSourceFile(path, source, ts.ScriptTarget.Latest, true);
const owner = parsed.statements.find(node => node.name?.text === 'ConfigurationSourceFiles');
const printer = ts.createPrinter();
const methods = ['checkDraft', 'preflight', 'showValidation', 'clearValidation', 'observeDraftVersion'].map(name => {
  const method = owner.members.find(node => node.name?.text === name);
  if (!method) throw new Error(`实际来源编辑器缺少 ${name}`);
  return printer.printNode(ts.EmitHint.Unspecified, method, parsed);
}).join('\n');
const Files = new Function('onConnectionInvalidated', 'parseTree', 'findNodeAtLocation', 'MarkerSeverity', 'HttpRequestError', 'validationMarkerOwner', 't',
  'DisposableStore', 'RunOnceScheduler', 'Severity', 'COMPARE_WITH_SAVED_COMMAND_ID',
  ts.transpile(`class Files { ${methods} }`, { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None }) + '\nreturn Files;')(
  () => () => {}, parseTree, findNodeAtLocation, MarkerSeverity, HttpRequestError, 'backyard.configSourceValidation', (...args) => args,
  DisposableStore, RunOnceScheduler, Severity, COMPARE_WITH_SAVED_COMMAND_ID);
afterAll(() => writeFile(join(run.artifactsDir, 'source-fingerprint.json'), JSON.stringify({ path,
  sha256: createHash('sha256').update(source).digest('hex') }, null, 2) + '\n'));

function fixture() {
  const resource = {}, uri = 'backyard://user/local/resources/config/workspace';
  let jsonc = '{\n  "emoji": "😀",\n  "field.with.dot": [{"value": false}, {"value": 7}]\n}', version = 3;
  const publications = [], removals = [];
  const model = { getVersionId: () => version, getValue: () => jsonc, getPositionAt(offset) {
    const lines = jsonc.slice(0, offset).split('\n'); return { lineNumber: lines.length, column: lines.at(-1).length + 1 };
  } };
  const files = new Files();
  const edit = { sourceKey: 'workspace', baseline: {}, document: { nodes: [{ source_key: 'parent', source_uri: uri + '/parent' },
    { source_key: 'workspace', source_uri: uri }] },
    owner: { intent: (_key, text) => ({ jsonc: text }), preflight: async () => ({}) } };
  Object.assign(files, { edits: new Map([[resource.toString(), edit]]), edit: () => edit, models: { getModel: key => key === resource ? model : undefined },
    markers: { changeOne: (owner, target, values) => publications.push({ owner, target, values }), remove: (_owner, targets) => removals.push(targets) } });
  const error = (issues, sourceUri = uri) => new HttpRequestError(422, 'Unprocessable Content', {
    code: 'unknown_error', message: '字段类型不正确', details: { source_uri: sourceUri, issues },
  }, '/api/v1/config/sources/workspace/preflight', 'request-original');
  return { files, resource, model, edit, publications, removals, error, get jsonc() { return jsonc; }, get version() { return version; },
    change(text) { jsonc = text; version++; } };
}
const issue = (path, path_exact = true) => ({ path, path_exact, code: 'type', message: '必须是整数' });

test('精确字段段和数组坐标定位原JSONC，不拆含点号键，坐标采用原模型UTF16语义', () => {
  const f = fixture();
  f.files.showValidation(f.resource, f.jsonc, f.model, f.version, f.error([issue(['field.with.dot', 1, 'value'])]));
  expect(f.publications).toHaveLength(1);
  const marker = f.publications[0].values[0], offset = f.jsonc.indexOf('7');
  expect(marker).toMatchObject({ severity: MarkerSeverity.Error, message: '必须是整数', code: 'type', modelVersionId: 3,
    startLineNumber: 3, startColumn: f.model.getPositionAt(offset).column, endColumn: f.model.getPositionAt(offset + 1).column });
});

test('脱敏或未声明精确、union伪段和缺失字段不猜位置；错误仍由原调用者持有', () => {
  const f = fixture(), error = f.error([issue(['field.with.dot', 1, 'value'], false),
    { path: ['field.with.dot', 0, 'value'], message: '未声明精确' }, issue(['union-label', 'value']), issue(['missing'])]);
  f.files.showValidation(f.resource, f.jsonc, f.model, f.version, error);
  expect(f.publications[0].values).toEqual([]);
  expect(error.message).toBe('字段类型不正确');
});

test('其他来源的精确路径不绑定到当前文档，数组重排后的迟到诊断也不定位', () => {
  const f = fixture(), original = f.jsonc, version = f.version;
  f.files.showValidation(f.resource, original, f.model, version, f.error([issue(['field.with.dot', 1, 'value'])], 'backyard://user/other/resources/config/workspace'));
  f.change(original.replace('[{"value": false}, {"value": 7}]', '[{"value": 7}, {"value": false}]'));
  f.files.showValidation(f.resource, original, f.model, version, f.error([issue(['field.with.dot', 1, 'value'])]));
  expect(f.publications).toHaveLength(0);
});

test('原预检入口保留同一个HTTP错误并发布精确诊断，后续成功清除原markers', async () => {
  const f = fixture(), error = f.error([issue(['field.with.dot', 1, 'value'])]);
  f.edit.owner.preflight = async () => { throw error; };
  await expect(f.files.preflight(f.resource, f.jsonc)).rejects.toBe(error);
  expect(f.publications[0].values).toHaveLength(1);
  f.edit.owner.preflight = async () => ({ accepted: true });
  await expect(f.files.preflight(f.resource, f.jsonc)).resolves.toEqual({ accepted: true });
  expect(f.removals).toEqual([[f.resource]]);
});

test('预检在途编辑使旧诊断失效，URI不变也不能发布到新草稿', async () => {
  const f = fixture(); let reject;
  f.edit.owner.preflight = () => new Promise((_resolve, rejectPromise) => { reject = rejectPromise; });
  const pending = f.files.preflight(f.resource, f.jsonc);
  f.change(f.jsonc + '\n');
  reject(f.error([issue(['field.with.dot', 1, 'value'])]));
  await expect(pending).rejects.toBeInstanceOf(HttpRequestError);
  expect(f.publications).toHaveLength(0);
});


test('同URI同version和正文的重建模型不接受旧实例诊断', () => {
  const f = fixture();
  f.files.models.getModel = () => ({ ...f.model });
  f.files.showValidation(f.resource, f.jsonc, f.model, f.version, f.error([issue(['field.with.dot', 1, 'value'])]));
  expect(f.publications).toHaveLength(0);
});

test('旧草稿提示按来源schema版本判断，比较固定原URI且不写草稿，编辑不重复弹窗', async () => {
  const files = new Files(), changed = new Emitter(), content = new Emitter(), resource = { toString: () => 'source-a' };
  let text = '// 草稿原注释\n{"config_version":3,"plugins":{}}', closed = 0;
  const notices = [], commands = [], model = { uri: resource, getValue: () => text, onDidChangeContent: content.event };
  files.edits = new Map([['source-a', { sourceKey: 'workspace_mutable_override', document: { json_schema: { properties: { config_version: { const: 4 } } } } }]]);
  files.onDidChangeSource = changed.event;
  files.notifications = { prompt: (...args) => { notices.push(args); return { close: () => closed++ }; } };
  const observer = files.observeDraftVersion(model, { executeCommand: (...args) => commands.push(args) });
  try {
    await Bun.sleep(20);
    expect(notices).toHaveLength(1);
    expect(notices[0][0]).toBe(Severity.Warning);
    expect(notices[0][1]).toEqual(['settings.editor.draftVersionMismatch', 'workspace_mutable_override', 3, 4]);
    const original = text;
    await notices[0][2][0].run();
    expect(commands).toEqual([[COMPARE_WITH_SAVED_COMMAND_ID, resource]]);
    expect(text).toBe(original);
    content.fire(); changed.fire(resource);
    await Bun.sleep(350);
    expect(notices).toHaveLength(1);
    text = '{"config_version":4,"settings":{}}'; content.fire();
    await Bun.sleep(350);
    expect(closed).toBe(1);
  } finally { observer.dispose(); changed.dispose(); content.dispose(); }
});

test('当前版本、缺版本和语法输入不猜旧格式；来源升级后提示并随原模型释放', async () => {
  const files = new Files(), changed = new Emitter(), content = new Emitter(), resource = { toString: () => 'source-b' };
  const edit = { sourceKey: 'workspace_root_mutable_override', document: { json_schema: { properties: { config_version: { const: 7 } } } } };
  let text = '{"config_version":7,"settings":{}}', closed = 0;
  const notices = [], model = { uri: resource, getValue: () => text, onDidChangeContent: content.event };
  files.edits = new Map([['source-b', edit]]); files.onDidChangeSource = changed.event;
  files.notifications = { prompt: (...args) => { notices.push(args); return { close: () => closed++ }; } };
  const observer = files.observeDraftVersion(model, { executeCommand() {} });
  try {
    await Bun.sleep(20); expect(notices).toHaveLength(0);
    for (const input of ['{}', '{"config_version":', '{"config_version":"7"}']) {
      text = input; content.fire(); await Bun.sleep(350); expect(notices).toHaveLength(0);
    }
    text = '{"config_version":7,"settings":{}}';
    edit.document.json_schema.properties.config_version.const = 8; changed.fire(resource);
    await Bun.sleep(350);
    expect(notices[0][1].slice(-2)).toEqual([7, 8]);
    observer.dispose();
    expect(closed).toBe(1);
    content.fire(); changed.fire(resource); await Bun.sleep(350);
    expect(notices).toHaveLength(1);
  } finally { observer.dispose(); changed.dispose(); content.dispose(); }
});
