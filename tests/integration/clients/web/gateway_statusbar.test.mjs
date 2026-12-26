import { expect, test } from 'bun:test';
import { readFile } from 'node:fs/promises';
import ts from '../../../../src/clients/workbench/node_modules/typescript/lib/typescript.js';
import { Disposable, MutableDisposable, toDisposable } from '../../../../src/clients/workbench/upstream/src/vs/base/common/lifecycle.js';
import { Emitter, Event } from '../../../../src/clients/workbench/upstream/src/vs/base/common/event.js';
import { t } from '../../../../src/clients/shared/core/i18n/index.js';

test('状态栏按连续中断计时，合并入口与目标提示，手动关闭只影响本次故障', async () => {
  const path = 'src/clients/workbench/src/shell/statusbar.ts';
  const file = ts.createSourceFile(path, await readFile(path, 'utf8'), ts.ScriptTarget.Latest, true);
  const code = ts.transpile(file.statements.find(item => item.name?.text === 'HarnessStatusbar').getText(file),
    { target: ts.ScriptTarget.ES2022, experimentalDecorators: true });
  const timers = new Map(), notices = new Map();
  const noop = () => {};
  let publish, interrupt, signal, count = 0;
  const dependencies = {
    Disposable, MutableDisposable, toDisposable, t, Severity: { Warning: 1 }, failureSummary: (_, name) => name,
    IStatusbarService: noop, IEditorService: noop, INotificationService: noop,
    workspaceContext: { subscribe: () => noop, getSnapshot: () => ({ workspaces: [] }) },
    breakpointSelectionLabel: noop, onBreakpointSelectionChanged: Event.None,
    EditorResourceAccessor: { getCanonicalUri: noop }, SideBySideEditor: {}, StatusbarAlignment: {},
    ThreadInput: class {}, PersistentTasksInput: class {}, truncate: text => text, gatewayMenuCommand: 'menu',
    setTimeout(fn, delay) { timers.set(fn, delay); return fn; }, clearTimeout(fn) { timers.delete(fn); },
    async watchGatewayManagementTargets(_, update, abort, offline) {
      publish = update; interrupt = offline; signal = abort;
    },
  };
  const Statusbar = new Function(...Object.keys(dependencies), code + '\nreturn HarnessStatusbar;')(...Object.values(dependencies));
  const bar = new Statusbar({ addEntry: () => ({ update: noop, dispose: noop }) }, { onDidActiveEditorChange: Event.None }, {
    notify({ message }) {
      count++;
      const event = new Emitter();
      const handle = { onDidClose: event.event, close() { notices.delete(message); event.fire(); event.dispose(); } };
      notices.set(message, handle);
      return handle;
    },
  });
  const directory = (...ids) => publish({ instance_id: 'entry', items: ids.map(name => ({
    name, status: 'offline', gateway_connection_id: name,
  })) });
  try {
    interrupt(); interrupt();
    expect([...timers.values()]).toEqual([40000]);
    expect(count).toBe(0);
    directory('A', 'B');
    expect(timers.size).toBe(0);
    notices.get('A').close();
    directory('A', 'B');
    expect(count).toBe(2);
    interrupt(); interrupt();
    expect(notices.size).toBe(0);
    expect([...timers.values()]).toEqual([40000]);
    const [fire] = timers.keys(); timers.delete(fire); fire();
    expect(notices.size).toBe(1);
    [...notices.values()][0].close();
    interrupt();
    expect(timers.size).toBe(0);
    directory('A', 'B');
    expect([...notices.keys()]).toEqual(['B']);
    directory(); directory('A');
    expect([...notices.keys()]).toEqual(['A']);
    interrupt();
  } finally { bar.dispose(); }
  expect(signal.aborted).toBe(true);
  expect(timers.size).toBe(0);
  expect(notices.size).toBe(0);
});
