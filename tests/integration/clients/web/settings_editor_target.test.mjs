import { equals } from '../../../../src/clients/workbench/upstream/src/vs/base/common/objects.js';
import { mergeSourceDraft } from '../../../../src/clients/workbench/src/settings/sources/sourceMerge.js';
import { readUserData } from '../../../../src/clients/workbench/src/settings/management/userDataDraft.js';
import { definitionObject, definitionValue } from '../../../../src/clients/web/src/components/settings/configurationDefinition.js';
import { t } from '../../../../src/clients/shared/core/i18n/index.js';
import { workspaceLabels } from '../../../../src/clients/web/src/components/workspace/workspaceOptions.js';
import { agentSharedGroups, clientSettingsSections, isAppearanceSection, isLocalSettingsCategory, settingsCategories, settingsCategory, settingsGroupLabel, settingsSections } from '../../../../src/clients/workbench/src/settings/categories.js';
import { gatewayRequestKey, requireGatewayWorkspaceRequestTarget } from '../../../../src/clients/web/src/api/workspaceIdentity.js';
import { HttpRequestError } from '../../../../src/clients/web/src/api/http.js';
import { errorSummary } from '../../../../src/clients/web/src/utils/errorMessage.js';
import { comparePluginVersionsNewestFirst } from '../../../../src/clients/workbench/src/extensions/packages/pluginInventory.js';
import { afterAll, expect, test } from 'bun:test';
import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import ts from '../../../../src/clients/workbench/node_modules/typescript/lib/typescript.js';
import { Action, Separator, SubmenuAction, toAction } from '../../../../src/clients/workbench/upstream/src/vs/base/common/actions.js';
import { CancellationToken, CancellationTokenSource } from '../../../../src/clients/workbench/upstream/src/vs/base/common/cancellation.js';
import { CancellationError } from '../../../../src/clients/workbench/upstream/src/vs/base/common/errors.js';
import { Emitter, Event } from '../../../../src/clients/workbench/upstream/src/vs/base/common/event.js';
import { Disposable, DisposableStore, MutableDisposable, toDisposable } from '../../../../src/clients/workbench/upstream/src/vs/base/common/lifecycle.js';
import { URI } from '../../../../src/clients/workbench/upstream/src/vs/base/common/uri.js';
import { VSBuffer } from '../../../../src/clients/workbench/upstream/src/vs/base/common/buffer.js';
import { isEqual, joinPath } from '../../../../src/clients/workbench/upstream/src/vs/base/common/resources.js';
import { Schemas } from '../../../../src/clients/workbench/upstream/src/vs/base/common/network.js';
import { parse, parseTree, findNodeAtLocation } from '../../../../src/clients/workbench/upstream/src/vs/base/common/json.js';
import { applyEdits, setProperty } from '../../../../src/clients/workbench/upstream/src/vs/base/common/jsonEdit.js';
import { Delayer, RunOnceScheduler } from '../../../../src/clients/workbench/upstream/src/vs/base/common/async.js';
import { isCancellationError } from '../../../../src/clients/workbench/upstream/src/vs/base/common/errors.js';
import { StopWatch } from '../../../../src/clients/workbench/upstream/src/vs/base/common/stopwatch.js';
import { ConfigurationTarget } from '../../../../src/clients/workbench/upstream/src/vs/platform/configuration/common/configuration.js';
import { ServiceCollection } from '../../../../src/clients/workbench/upstream/src/vs/platform/instantiation/common/serviceCollection.js';
import { ConfigurationScope } from '../../../../src/clients/workbench/upstream/src/vs/platform/configuration/common/configurationRegistry.js';
import { createValidator } from '../../../../src/clients/workbench/upstream/src/vs/workbench/services/preferences/common/preferencesValidation.js';
import { SettingMatchType } from '../../../../src/clients/workbench/upstream/src/vs/workbench/services/preferences/common/preferences.js';
import { MODIFIED_SETTING_TAG, POLICY_SETTING_TAG, AGENTS_WINDOW_SETTING_TAG, ENABLE_LANGUAGE_FILTER,
  EMBEDDINGS_SEARCH_PROVIDER_NAME, LLM_RANKED_SEARCH_PROVIDER_NAME, STRING_MATCH_SEARCH_PROVIDER_NAME,
  TF_IDF_SEARCH_PROVIDER_NAME, FILTER_MODEL_SEARCH_PROVIDER_NAME } from '../../../../src/clients/workbench/upstream/src/vs/workbench/contrib/preferences/common/preferences.js';
import { IAiSettingsSearchService, AiSettingsSearchResultKind } from '../../../../src/clients/workbench/upstream/src/vs/workbench/services/aiSettingsSearch/common/aiSettingsSearch.js';
import { AiSettingsSearchService } from '../../../../src/clients/workbench/upstream/src/vs/workbench/services/aiSettingsSearch/common/aiSettingsSearchService.js';
import { EditorModel } from '../../../../src/clients/workbench/upstream/src/vs/workbench/common/editor/editorModel.js';
import { SaveReason } from '../../../../src/clients/workbench/upstream/src/vs/workbench/common/editor.js';
import { pinnedUpstreamCommit, sourceTransform } from '../../../../src/clients/workbench/scripts/sourceTransform.mjs';
import { TestRunContext } from '../../../harness/js/run-context.mjs';

const run = await TestRunContext.fromTestFile('tests/integration/clients/web/settings_editor_target.test.mjs').prepare();
const root = resolve('src/clients/workbench'), upstream = join(root, 'upstream/src/vs');
const transform = sourceTransform(root, { commit: pinnedUpstreamCommit }, []);
const sources = new Map(), fingerprints = [], registered = [], executed = [], passed = [];
const artifactsSource = await readFile(import.meta.path, 'utf8');
await writeFile(join(run.artifactsDir, 'test-source.mjs'), artifactsSource);
fingerprints.push({ path: 'tests/integration/clients/web/settings_editor_target.test.mjs', original: createHash('sha256').update(artifactsSource).digest('hex') });

async function source(relative, local = false) {
  const key = `${local ? 'local:' : ''}${relative}`;
  if (!sources.has(key)) {
    const path = join(local ? root : upstream, relative), original = await readFile(path, 'utf8');
    const converted = local ? original : await transform(path, original);
    const parsed = ts.createSourceFile(path, converted, ts.ScriptTarget.Latest, true);
    if (parsed.parseDiagnostics.length) throw new Error(`转换源码不能解析：${relative}`);
    fingerprints.push({ path: key, original: createHash('sha256').update(original).digest('hex'), converted: createHash('sha256').update(converted).digest('hex') });
    await writeFile(join(run.artifactsDir, key.replaceAll('/', '__').replace(':', '__')), converted);
    sources.set(key, parsed);
  }
  return sources.get(key);
}

function evaluate(parsed, names, environment, classMembers, compilerOptions = {}) {
  environment = { t, ...environment };
  const declarations = names.map(name => {
    let node = parsed.statements.find(statement => statement.name?.text === name || ts.isVariableStatement(statement)
      && statement.declarationList.declarations.some(declaration => declaration.name.getText(parsed) === name));
    if (!node) throw new Error(`实际源码缺少声明：${parsed.fileName}#${name}`);
    if (classMembers) {
      const members = node.members.filter(member => classMembers.includes(member.name?.getText(parsed)));
      for (const member of classMembers) if (!members.some(candidate => candidate.name?.getText(parsed) === member)) {
        throw new Error(`实际类缺少成员：${name}.${member}`);
      }
      node = ts.factory.updateClassDeclaration(node, node.modifiers, node.name, node.typeParameters, node.heritageClauses, members);
    }
    return ts.createPrinter().printNode(ts.EmitHint.Unspecified, node, parsed).replace(/^export /gm, '');
  });
  const javascript = ts.transpile(declarations.join('\n'), { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None,
    useDefineForClassFields: false, experimentalDecorators: true, ...compilerOptions });
  return new Function(...Object.keys(environment), `${javascript}\nreturn { ${names.join(', ')} };`)(...Object.values(environment));
}

const serviceIdentifier = () => (..._args) => {};
const IConfigurationService = serviceIdentifier(), IPreferencesService = serviceIdentifier();
const IInstantiationService = serviceIdentifier(), IFileService = serviceIdentifier();
const windowSchemaReads = [];
const configurationRegistry = { onDidSchemaChange: Event.None,
  getConfigurationProperties() { windowSchemaReads.push('window schema read'); return { 'window.only': { type: 'boolean' } }; } };
const Registry = { as: () => configurationRegistry };
const ITargetSettingsContext = evaluate(await source('src/settings/scope.ts', true), ['ITargetSettingsContext'], {
  createDecorator: serviceIdentifier, registerSingleton() {}, InstantiationType: { Delayed: 0 },
}).ITargetSettingsContext;
const settingsHeaderRequests = [], settingsHeaderDirectory = {
  sources: [{ source_key: 'workspace_user', uri: 'backyard-source://gateway/workspace/source.jsonc' }],
  schema_uri: 'backyard-schema://gateway/workspace/schema.json',
};
const settingsHeaderSurfaces = [], settingsHeaderCommands = [];
let headerLifetimes = 0;
const { configSourceEditorUri } = evaluate(await source('src/settings/sources/sourceEditor.ts', true),
  ['configSourceScheme', 'configSourceEditorUri'], { URI });
const modelParsed = await source('workbench/services/preferences/common/preferencesModels.ts');
const { nullRange } = evaluate(modelParsed, ['nullRange'], {});
const modelEnvironment = { EditorModel, SettingMatchType: {}, Emitter, Event, Disposable, ConfigurationTarget: { USER_LOCAL: 3, USER_REMOTE: 4, DEFAULT: 7 },
  IConfigurationService, Extensions: { Configuration: 'configuration' }, Registry };
const { Settings2EditorModel, DefaultSettings } = evaluate(modelParsed,
  ['AbstractSettingsModel', 'Settings2EditorModel', 'DefaultSettings'], modelEnvironment);
const { sourceDocumentPath, settingsSourceScope, sourceFanoutStatus, workspaceSourceInfo, sourceEditorChoice } = evaluate(await source('src/settings/sources/sourceOwner.ts', true), ['sourceDocumentPath', 'settingsSourceScope', 'sourceFanoutStatus', 'workspaceSourceInfo', 'sourceEditorChoice'], {});
const { settingsEditorIdentity, settingsHistoryLocation, parseSettingsLocation, SourceSettings } =
  evaluate(await source('src/settings/sources/editor.ts', true),
    ['object', 'at', 'requestLogBaseLimit', 'fieldMessages', 'settingsEditorIdentity', 'settingsHistoryLocation', 'parseSettingsLocation', 'SourceDefaults', 'SourceSettings'], {
      Disposable, Emitter, URI, settingsGroupLabel, ConfigurationScope, ConfigurationTarget: { USER_LOCAL: 3, USER_REMOTE: 4, DEFAULT: 7 }, IConfigurationService,
      DefaultSettings, Settings2EditorModel, nullRange, parse, parseTree, findNodeAtLocation, setProperty, applyEdits, configSourceEditorUri,
      sourceDocumentPath, comparePluginVersionsNewestFirst, createValidator,
      configSourceFiles: files => files.getProvider(),
      inspectActiveConfigOptions: async (_target, selector) => {
        if (selector.provider_id !== 'active' || selector.model_id !== 'current') throw new Error('所选定义尚未发布');
        return { active_revision: 7, active_digest: 'active-digest', source_baseline: {}, model_options: { model: 'current' } };
      },
    });
class HeaderElement {
  style = {};
  children = [];
  listeners = new Map();
  attributes = new Map();
  text = '';
  before() {}
  append(...children) { this.children.push(...children); }
  setAttribute(name, value) { this.attributes.set(name, value); }
  addEventListener(name, listener) { this.listeners.set(name, listener); }
  dispatch(name) { this.listeners.get(name)?.({ preventDefault() {} }); }
  set textContent(value) { this.text = value; this.children = []; }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(''); }
}
const headerElement = (type, props, ...children) => ({ type, props, children: children.flat(Infinity) });
const { SourceInheritance } = evaluate(await source('src/settings/sources/sourceTree.tsx', true),
  ['sourceLayer', 'sourceFile', 'fileBranches', 'branches', 'caption', 'SourceInheritance'],
  { workspaceSourceInfo, TooltipButton: 'button', React: { createElement: headerElement } }, undefined, { jsx: ts.JsxEmit.React });
const { SettingsContextHeader } = evaluate(await source('src/settings/header.ts', true), ['SettingsContextHeader'], {
  errorSummary, SourceInheritance, treeStyles: '', configurationStyles: '',
  Disposable, DisposableStore, ITargetSettingsContext, ICommandService: serviceIdentifier(), INotificationService: serviceIdentifier(),
  IContextViewService: serviceIdentifier(), IInstantiationService: serviceIdentifier(), IEditorService: serviceIdentifier(),
  IEditorGroupsService: serviceIdentifier(), IQuickInputService: serviceIdentifier(), ILogService: serviceIdentifier(),
  Link: class {
    constructor(container, descriptor, options) {
      this.element = new HeaderElement(); this.element.textContent = descriptor.label;
      this.element.addEventListener('click', options.opener); container.append(this.element);
    }
    dispose() {}
  },
  SelectBox: class {
    constructor() { this.options = []; }
    render() {} onDidSelect() { return { dispose() {} }; }
    setOptions(options) { this.options = options; } setEnabled() {} layout() {} dispose() {}
  }, defaultSelectBoxStyles: {}, sourceStatus: () => '来源状态',
  ConfigurationSourceOwner: class { async list(signal) { settingsHeaderRequests.push(signal); return settingsHeaderDirectory; } },
  workspaceContext: { getSnapshot: () => ({ gatewayId: 'gateway-entry', workspaces: [], loading: false, error: null }),
    subscribe: () => () => {}, async ensureReady() {} },
  createManagementTargetLifecycle: () => {
    headerLifetimes++;
    return { signal: new AbortController().signal, token: CancellationToken.None, check() {}, dispose() {} };
  },
  listManagementTargets: async () => [{ gateway_id: 'gateway-entry', name: '本地', connection_kind: 'local' }],
  managementGateway: () => ({ gateway_id: 'gateway-entry', name: '本地', connection_kind: 'local' }),
  managementWorkspace: () => ({}), selectManagementTarget() {},
  createElement: (type, props, ...children) => type === SourceInheritance ? type(props) : headerElement(type, props, ...children), ChangeEvent: {},
  ReactSurface: class { constructor() { settingsHeaderSurfaces.push(this); } render(tree) { this.tree = tree; } dispose() {} },
  document: { createElement: () => new HeaderElement() }, clearNode: element => { element.textContent = ''; },
});
const { sourcePlanOptions } = evaluate(await source('src/settings/models/modelPlans.tsx', true),
  ['modelPlansPath', 'string', 'sourcePlanChoices', 'sourceModelChoices', 'referenceOf', 'identity', 'planOptions', 'sourcePlanOptions'],
  { definitionObject, definitionValue, modelReferenceKey: ref => JSON.stringify([ref.provider_id, ref.model_id]) });
const { agentDraftPath, sourceAgentEntries } = evaluate(await source('src/settings/models/agents.tsx', true),
  ['string', 'pointer', 'agentDraftPath', 'sourceAgentEntries'], { definitionObject, definitionValue });
let chooseCredentialImplementation = async () => '';
const { ConfigurationEntityView } = evaluate(await source('src/settings/models/entities.tsx', true), ['ConfigurationEntityView'],
  { Disposable, definitionObject, definitionValue, parse, sourcePlanOptions, generateUuid: () => '00000000-0000-4000-8000-000000000001',
    agentDraftPath, sourceAgentEntries },
  ['create', 'createAgent', 'input', 'check', 'assertDraftParent', 'editVoice']);
const { ProviderSettings } = evaluate(await source('src/settings/models/providers.tsx', true), ['ProviderSettings'],
  { Disposable, definitionObject, definitionValue, generateUuid: () => '00000000-0000-4000-8000-000000000001',
    localProfilePath: () => undefined, chooseCredential: (...args) => chooseCredentialImplementation(...args) },
  ['create', 'inputName', 'addModel', 'createModelNode', 'copyDefinition', 'setSecret', 'check', 'nodeKey', 'rememberNode',
    'nodeReady', 'editNode', 'editNodeFields', 'selectProvider', 'commitConnection']);
const parseSearchQuery = evaluate(await source('workbench/contrib/preferences/browser/settingsTreeModels.ts'),
  ['tagRegex', 'extensionRegex', 'featureRegex', 'idRegex', 'languageRegex', 'parseQuery'], {
    MODIFIED_SETTING_TAG, POLICY_SETTING_TAG, AGENTS_WINDOW_SETTING_TAG, ENABLE_LANGUAGE_FILTER,
    isFalsyOrWhitespace: value => typeof value !== 'string' || value.trim().length === 0,
  }).parseQuery;

const commonParsed = await source('workbench/common/editor.ts');
const common = evaluate(commonParsed, ['EditorInputCapabilities', 'Verbosity', 'AbstractEditorInput', 'isEditorInput'], { Disposable });
const { EditorInput } = evaluate(await source('workbench/common/editor/editorInput.ts'), ['EditorInput'], {
  ...common, Emitter, DisposableStore, URI, isEqual,
});
let prepareSettingsPaneImplementation = async (_parent, _location, _document, _lifetime, token) => {
  if (token.isCancellationRequested) throw new CancellationError();
  throw new Error('该测试尚未提供来源 Pane 准备结果');
};
const prepareSettingsPane = (...args) => prepareSettingsPaneImplementation(...args);
const { SettingsEditor2Input } = evaluate(await source('workbench/services/preferences/common/preferencesEditorInput.ts'), ['SettingsEditor2Input'], {
  EditorInput, Emitter, DisposableStore, ServiceCollection, URI, Schemas, isEqual, IPreferencesService,
  parseSettingsLocation, settingsEditorIdentity, ITargetSettingsContext, prepareSettingsPane: (...args) => prepareSettingsPane(...args),
  toDisposable, MutableDisposable, IInstantiationService, configSourceEditorUri, CancellationError, SaveReason,
  IFileService, configSourceFiles: files => files.getProvider(),
  SettingsEditorIcon: { id: 'settings-editor-test' }, nls: { localize: (_key, text) => text },
});
const { SettingsEditor2InputSerializer } = evaluate(await source('workbench/contrib/preferences/browser/preferences.contribution.ts'),
  ['SettingsEditor2InputSerializer'], { SettingsEditor2Input, parseSettingsLocation, settingsHistoryLocation });

class EditorPaneBoundary {
  managementView = { active: false, hide() {}, show() {}, setVisible() {} };
  rootElement = { classList: { toggle() {}, add() {}, remove() {} } };
  clearInput() { this.baseClearCount = (this.baseClearCount ?? 0) + 1; }
  dispose() { this.baseDisposeCount = (this.baseDisposeCount ?? 0) + 1; }
}
const settingsEditorMembers = ['notifySettingsDirty', 'discardSettingsUpdates', 'flushSettingsUpdates', 'cancelSettingsSearch',
  'disableAiSearchToggle', 'clearInput', 'dispose', 'onSearchInputChanged', 'triggerSearch', 'createFilterModel',
  'triggerFilterPreferences', 'onDidFinishSearch', 'doLocalSearch', 'doRemoteSearch', 'doAiSearch', 'getLLMRankedResults',
  'searchWithProvider', '_searchPreferencesModel', 'parseSettingFromJSON', 'onDidSettingsTargetChange',
  'getViewState', 'settingsViewSlot', 'rememberSettingsView', 'toAvailableSettingsTarget', '_setOptions', 'showDefinitions', 'showCategory', 'openSettingsFile',
  'updateSettingsCategoryFilter', 'leaveSettingsSearch', 'settingsSectionOptions'];

class SearchResultModelBoundary {
  rawResults = [];
  root = { children: [] };
  showAiResults = false;

  setResult(index, result) {
    this.rawResults[index] = result;
    this.root.children = (result?.filterMatches ?? []).map(match => ({ setting: match.setting }));
  }

  getRawResults() { return this.rawResults; }
}

const { SearchResultIdx } = evaluate(await source('workbench/contrib/preferences/browser/settingsTreeModels.ts'), ['SearchResultIdx'], {});
const { AiSearchProvider } = evaluate(await source('workbench/contrib/preferences/browser/preferencesSearch.ts'),
  ['cleanFilter', 'SettingsRecordProvider', 'EmbeddingsSearchProvider', 'AiSearchProvider'], {
    IAiSettingsSearchService, SettingMatchType, EMBEDDINGS_SEARCH_PROVIDER_NAME, LLM_RANKED_SEARCH_PROVIDER_NAME,
  });
const { SettingsEditor2 } = evaluate(await source('workbench/contrib/preferences/browser/settingsEditor2.ts'), ['SettingsEditor2'], {
  EditorPane: EditorPaneBoundary, ConfigurationTarget,
  SettingsTreeSettingElement: class SettingsTreeSettingElement {},
  MODIFIED_SETTING_TAG, SHOW_AI_RESULTS_DISABLED_LABEL: 'No AI results available',
  CancellationTokenSource, SearchResultIdx, SearchResultModel: SearchResultModelBoundary, SettingMatchType, StopWatch,
  isCancellationError, parseQuery: parseSearchQuery,
  EMBEDDINGS_SEARCH_PROVIDER_NAME, LLM_RANKED_SEARCH_PROVIDER_NAME, STRING_MATCH_SEARCH_PROVIDER_NAME,
  TF_IDF_SEARCH_PROVIDER_NAME, FILTER_MODEL_SEARCH_PROVIDER_NAME,
  ConfigurationEntityView: class {}, settingsHistoryLocation, isAppearanceSection, isLocalSettingsCategory, settingsCategory, t,
}, settingsEditorMembers);

function scenario(name, callback) {
  registered.push(name);
  test(name, async () => { executed.push(name); await callback(); passed.push(name); });
}

function sourceSelectionFixture(layers = [{ source_key: 'workspace_user', layer: 'user', presence: 'present', precedence: 1 }], readable = layers) {
  const auth = new Emitter(), context = new Emitter(), requests = [], picks = [], refreshes = [];
  let snapshot = { gatewayId: 'entry-A', workspaces: [
    { gateway_id: 'gateway-B', workspace_id: 'workspace-B', name: 'B', status: 'ready' },
    { gateway_id: 'gateway-C', workspace_id: 'workspace-C', name: 'C', status: 'ready' },
  ] };
  const target = { gateway_id: 'gateway-B', gateway_connection_id: 'route-B', name: '远端 B' };
  const quick = { pick: async (items, options, token) => {
    picks.push({ items, options, token });
    return options.title === '选择设置来源的所属目标' ? items.find(item => item.workspaceId === 'workspace-B') : items[0];
  } };
  const document = { jsonc: '{}', source_key: 'workspace_user' };
  class SourceOwnerBoundary {
    constructor(target) { this.target = { ...target }; }
    async list(signal) {
      requests.push({ operation: 'list', owner: this.target, signal });
      return { sources: layers };
    }
    async read(source, _key, signal) {
      requests.push({ operation: 'read', owner: this.target, source, signal });
      const detail = readable.find(item => item.source_key === source);
      if (!detail) throw new Error('原 owner 拒绝未知来源');
      return Object.assign(document, { source_key: source, layer: detail.layer, source_baseline: {} });
    }
  }
  const capture = evaluate(sources.get('local:src/settings/sources/editor.ts'), ['captureSettingsLocation'], {
    CancellationTokenSource, CancellationError, IQuickInputService: {}, ConfigurationSourceOwner: SourceOwnerBoundary,
    requireGatewayWorkspaceRequestTarget, settingsSourceScope, workspaceSourceInfo, sourceEditorChoice,
    managementGateway: () => target,
    workspaceContext: { getSnapshot: () => snapshot, subscribe: listener => {
      const subscription = context.event(listener); return () => subscription.dispose();
    }, async refresh() {
      refreshes.push(snapshot.gatewayId);
      await Promise.resolve();
      if (snapshot.gatewayId === 'entry-A') snapshot = { ...snapshot, workspaces: [
        ...snapshot.workspaces,
        { gateway_id: 'entry-A', workspace_id: 'workspace-new', name: '新登记目标', status: 'ready' },
      ] };
    } },
    onGatewayTokenInvalidated: (_port, listener) => { const subscription = auth.event(listener); return () => subscription.dispose(); },
  }).captureSettingsLocation;
  return { target, quick, requests, picks, document, auth, context, refreshes,
    capture: (token, explicit) => capture({ invokeFunction: callback => callback({ get: () => quick }) }, token ?? CancellationToken.None, target, explicit),
    changeEntry() { snapshot = { ...snapshot, gatewayId: 'entry-C' }; context.fire(); },
    setWorkspaceStatus(status) { snapshot = { ...snapshot, workspaces: snapshot.workspaces.map(workspace => workspace.workspace_id === 'workspace-B' ? { ...workspace, status } : workspace) }; },
    dispose() { auth.dispose(); context.dispose(); },
  };
}

scenario('两种设置入口共用来源选择，目标冻结且不重复读取工作区目录', async () => {
  // 原 owner 的来源 HTTP 边界可控；选择与取消运行实际生产函数。
  const f = sourceSelectionFixture();
  const pick = f.quick.pick;
  f.quick.pick = async (...args) => {
    const selected = await pick(...args);
    f.target.gateway_id = 'gateway-C'; f.target.gateway_connection_id = 'route-C';
    return selected;
  };
  try {
    const captured = await f.capture();
    expect(captured.location).toEqual({ version: 2, gateway_id: 'gateway-B', gateway_connection_id: 'route-B',
      workspace_id: 'workspace-B', source_key: 'workspace_user', name: t('workbench.settings.sharedDefaults') });
    expect(captured.document).toBe(f.document);
    expect(f.requests.map(item => item.operation)).toEqual(['list', 'read']);
    expect(f.requests.map(item => item.owner)).toEqual(Array(2).fill({ gateway_id: 'gateway-B', gateway_connection_id: 'route-B', workspace_id: 'workspace-B' }));
    expect(f.picks[0].items.map(item => item.label)).toEqual(['Gateway 配置', 'B']);
    expect(f.refreshes).toEqual(['entry-A']);
    expect(f.requests.every(item => item.signal.aborted)).toBe(true);
  } finally { f.dispose(); }
});

scenario('后端表单切换内置来源时，来源名称准确显示只读来源而不沿用默认设置名称', async () => {
  const f = sourceSelectionFixture([{ source_key: 'workspace_inline', layer: 'inline', presence: 'present', precedence: 0 }]);
  try {
    const captured = await f.capture(undefined, { workspace_id: 'workspace-B', source_key: 'workspace_inline', source_scope: 'backend' });
    expect(captured.location.name).toBe(t('workbench.settings.builtInSource'));
    expect(captured.location).toMatchObject({ gateway_id: 'gateway-B', workspace_id: 'workspace-B', source_key: 'workspace_inline' });
  } finally { f.dispose(); }
});

scenario('明确来源身份与 JSONC 共用 owner 读取，允许目录之外合法的只读父来源，未知来源仍由 owner 拒绝', async () => {
  const root = { source_key: 'root', layer: 'workspace', precedence: 0 };
  const f = sourceSelectionFixture([root], [root, { source_key: 'parent', layer: 'inline', precedence: 0 }]);
  try {
    const captured = await f.capture(undefined, { workspace_id: 'workspace-B', source_key: 'parent' });
    expect(captured.location).toMatchObject({ source_key: 'parent', name: t('workbench.settings.builtInSource') });
    expect(f.requests.map(item => item.operation)).toEqual(['read']);
    await expect(f.capture(undefined, { workspace_id: 'workspace-B', source_key: 'unknown' })).rejects.toThrow('原 owner 拒绝未知来源');
    expect(f.requests.map(item => item.source)).toEqual(['parent', 'unknown']);
    expect(f.picks).toEqual([]);
  } finally { f.dispose(); }
});

scenario('来源共享提示仅消费 owner 的 fanout 回执，不根据层名推测共享状态', () => {
  for (const layer of ['user', 'user_local', 'source', 'workspace']) {
    expect(sourceFanoutStatus({ workspace_id: 'workspace-B', layer })).toBe('');
  }
  expect(sourceFanoutStatus({ workspace_id: 'workspace-B', layer: 'workspace', fanout: {
    source_generation: 1, fanout_id: 'fanout-owner', result: 'applied', workspaces: [],
  } })).toContain('fanout-owner');
});

scenario('Backend 未就绪时设置来源入口显错且不读取或打开虚假空配置', async () => {
  const f = sourceSelectionFixture();
  try {
    delete f.target.gateway_connection_id;
    f.setWorkspaceStatus('starting');
    await expect(f.capture()).rejects.toThrow('尚未就绪（starting）');
    expect(f.refreshes).toEqual(['entry-A']);
    expect(f.requests).toEqual([]);
    expect(f.picks).toHaveLength(1);
  } finally { f.dispose(); }
});

scenario('配置菜单明确指定层时直接打开原 owner 来源，不弹目标或文件选择且不回退到其它层', async () => {
  const f = sourceSelectionFixture();
  try {
    await expect(f.capture(undefined, { workspace_id: 'workspace-B', source_scope: 'backend' }))
      .rejects.toThrow(t('settings.editor.selectedSourceIdentityMissing', 'backend'));
    const captured = await f.capture(undefined, { workspace_id: 'workspace-B', source_key: 'workspace_user' });
    expect(captured.location).toEqual({ version: 2, gateway_id: 'gateway-B', gateway_connection_id: 'route-B',
      workspace_id: 'workspace-B', source_key: 'workspace_user', name: t('workbench.settings.sharedDefaults') });
    expect(f.picks).toEqual([]);
    expect(f.requests.map(item => item.operation)).toEqual(['list', 'read']);
    await expect(f.capture(undefined, { workspace_id: 'workspace-B', source_scope: 'workspace' })).rejects.toThrow(t('settings.editor.selectedSourceIdentityMissing', 'workspace'));
    expect(f.requests.map(item => item.operation)).toEqual(['list', 'read', 'list']);
    expect(f.picks).toEqual([]);
  } finally { f.dispose(); }
});

scenario('Provider 默认入口按实际父链打开工作区来源；明确指定缺失后端范围时拒绝切换', async () => {
  const f = sourceSelectionFixture([{ source_key: 'workspace_root', layer: 'workspace', presence: 'present', precedence: 0 }]);
  try {
    const captured = await f.capture(undefined, { workspace_id: 'workspace-B', source_scope: 'default' });
    expect(captured.location).toMatchObject({ workspace_id: 'workspace-B', source_key: 'workspace_root', name: t('workbench.settings.workspaceOnly') });
    expect(f.picks).toEqual([]);
    await expect(f.capture(undefined, { workspace_id: 'workspace-B', source_scope: 'backend' }))
      .rejects.toThrow(t('settings.editor.selectedSourceIdentityMissing', 'backend'));
    expect(f.requests.map(item => item.operation)).toEqual(['list', 'read', 'list']);
  } finally { f.dispose(); }
});

scenario('共享范围和 Gateway 默认选择本地配置，即使自定义来源优先级更高', async () => {
  const f = sourceSelectionFixture([
    { source_key: 'root', layer: 'workspace', precedence: 3 },
    { source_key: 'user', layer: 'user', precedence: 1 },
    { source_key: 'local', layer: 'user_local', precedence: 2 },
    { source_key: 'inline', layer: 'inline', precedence: 0 },
  ]);
  try {
    const captured = await f.capture(undefined, { workspace_id: 'workspace-B', source_scope: 'default' });
    expect(captured.location.source_key).toBe('local');
    const gateway = await f.capture(undefined, { source_scope: 'gateway' });
    expect(gateway.location.workspace_id).toBeUndefined();
    expect(gateway.location.source_key).toBe('local');
    expect(settingsSourceScope({ workspace_id: 'workspace-B' }, { layer: 'source', uri: 'backyard://workspace/workspace-B/resources/config/custom' })).toBe('workspace');
    expect(settingsSourceScope({ workspace_id: 'workspace-B' }, { layer: 'source', uri: 'backyard://user/user-B/resources/config/custom' })).toBe('backend');
  } finally { f.dispose(); }
});

scenario('设置页隐藏释放声明长连接，显示恢复一次订阅且不改写草稿，失效后不重连', () => {
  const f = makeSource(location());
  const subscription = new MutableDisposable();
  let opened = 0, closed = 0;
  const observe = () => { opened += 1; return { dispose() { closed += 1; } }; };
  subscription.value = observe();
  f.source.bindSchemaObservation(subscription, observe);
  const original = f.model.textEditorModel.getValue();
  try {
    f.source.setVisible(true); expect(opened).toBe(1);
    f.source.setVisible(false); expect(closed).toBe(1);
    f.source.setVisible(false); expect(closed).toBe(1);
    f.source.setVisible(true); f.source.setVisible(true); expect(opened).toBe(2);
    expect(f.model.textEditorModel.getValue()).toBe(original);
    f.source.invalidateSchemas(); f.source.setVisible(true);
    expect(opened).toBe(2); expect(closed).toBe(2);
  } finally { subscription.dispose(); f.source.dispose(); }
});

scenario('目标来源选择先刷新已登记工作区快照并保留新候选', async () => {
  const f = sourceSelectionFixture();
  f.target.gateway_id = 'entry-A';
  f.target.gateway_connection_id = undefined;
  f.quick.pick = async (items, options) => options.title === '选择设置来源的所属目标'
    ? items.find(item => item.workspaceId === 'workspace-new')
    : items[0];
  try {
    const captured = await f.capture();
    expect(captured.location.workspace_id).toBe('workspace-new');
    expect(captured.location.gateway_id).toBe('entry-A');
    expect(f.refreshes).toEqual(['entry-A']);
    expect(f.requests.map(item => item.operation)).toEqual(['list', 'read']);
  } finally { f.dispose(); }
});

for (const invalidation of ['credential', 'entry', 'cancel']) scenario(`设置来源选择在 ${invalidation} 失效时取消 Picker 并拒绝迟到回执`, async () => {
  const f = sourceSelectionFixture(), cancellation = new CancellationTokenSource(), entered = Promise.withResolvers();
  f.quick.pick = async (_items, _options, token) => {
    entered.resolve(token);
    return new Promise(resolve => token.onCancellationRequested(() => resolve({ workspaceId: 'workspace-B', label: 'B' })));
  };
  try {
    const pending = f.capture(cancellation.token), pickerToken = await entered.promise;
    const rejected = pending.then(() => { throw new Error('失效的设置选择不应成功'); }, error => error);
    if (invalidation === 'credential') f.auth.fire();
    else if (invalidation === 'entry') f.changeEntry();
    else cancellation.cancel();
    expect(await rejected).toBeInstanceOf(Error);
    expect(pickerToken.isCancellationRequested).toBe(true);
    expect(f.requests).toEqual([]);
  } finally { cancellation.dispose(); f.dispose(); }
});

async function searchFixture() {
  const pane = new SettingsEditor2(), requests = [], countEvents = [], traces = [], refreshes = [];
  const ai = new AiSettingsSearchService();
  const registration = ai.registerSettingsSearchProvider({ searchSettings(query, _options, token) { requests.push({ query, token }); } });
  pane.searchDelayer = new Delayer(0);
  pane.searchInputDelayer = new Delayer(0);
  pane.targetSettingsContext = { target: undefined };
  pane.viewState = { settingsTarget: ConfigurationTarget.USER_REMOTE };
  pane.defaultSettingsEditorModel = { settingsGroups: [{ id: 'defaults', sections: [{ settings: [] }] }, { id: 'sample', sections: [{ settings: [] }] }] };
  pane.preferencesSearchService = {
    getLocalSearchProvider: () => ({ async searchModel() { return { filterMatches: [], exactMatch: false }; } }),
    getRemoteSearchProvider: () => undefined,
    getAiSearchProvider(query) { const provider = new AiSearchProvider(ai); provider.setFilter(query); return provider; },
  };
  pane.canShowAdvancedSettings = () => true;
  pane.settingsTargetsWidget = { settingsTarget: ConfigurationTarget.USER_REMOTE, updateLanguageFilterIndicators() {} };
  pane.onConfigUpdate = (...args) => { refreshes.push(args); return Promise.resolve(); };
  pane.editorProgressService = { show: () => ({ done() {} }) };
  pane.tocTreeModel = {};
  pane.rootElement = { classList: { contains: () => false, add() {}, remove() {}, toggle() {} } };
  pane.settingsNavigation = {};
  pane.settingsTreeModel = {};
  pane.managementView = { hide() {} };
  pane.tocTree = { setFocus() {}, setSelection() {}, expandAll() {} };
  pane.settingsTree = { scrollTop: 0, getHTMLElement: () => ({ style: {} }) };
  pane.workspaceTrustManagementService = { isWorkspaceTrusted: () => true };
  pane.instantiationService = { createInstance: () => new SearchResultModelBoundary() };
  pane.searchInputActionBar = { hasAction: () => true };
  pane.showAiResultsAction = { enabled: false, checked: false, label: '' };
  pane.aiResultsAvailable = { value: false, set(value) { this.value = value; } };
  pane.inSettingsEditorContextKey = { set() {} };
  pane.renderResultCountMessages = aiAvailable => countEvents.push({ aiAvailable, query: pane.viewState.query });
  pane.refreshTOCTree = () => {};
  pane.refreshTree = () => {};
  pane.renderTree = () => {};
  pane.toggleTocBySearchBehaviorType = () => {};
  pane.layoutSplitView = () => {};
  pane.searchWidget = { value: '', getValue() { return this.value; }, addToHistory() {}, setValue(value) { this.value = value; } };
  pane.updateSearchPlaceholder = () => {};
  pane.saveSearchHistory = () => {};
  pane.logService = { trace: (...args) => traces.push(args) };
  pane.telemetryService = { publicLog2() {} };
  pane.searchResultModel = new SearchResultModelBoundary();
  const alpha = { key: 'sample.alpha', range: { startLineNumber: 1, startColumn: 1, endLineNumber: 1, endColumn: 2 } };
  const beta = { key: 'sample.beta', range: { startLineNumber: 2, startColumn: 1, endLineNumber: 2, endColumn: 2 } };
  pane.defaultSettingsEditorModel.settingsGroups[1].sections[0].settings = [alpha, beta];
  pane.renderedSearchQuery = '';
  pane.currentSettingsModel = {};
  const release = async () => {
    const { query } = requests[0];
    ai.handleSearchResult({ query, kind: AiSettingsSearchResultKind.EMBEDDED, settings: ['sample.alpha'] });
    ai.handleSearchResult({ query, kind: AiSettingsSearchResultKind.LLM_RANKED, settings: ['sample.alpha'] });
    await new Promise(resolve => setTimeout(resolve, 0));
  };
  return { pane, requests, countEvents, traces, refreshes,
    query(value) { pane.searchWidget.setValue(value); return pane.onSearchInputChanged(true); },
    release,
    close() { pane.dispose(); pane.searchDelayer.dispose(); pane.searchInputDelayer.dispose(); registration.dispose(); ai.dispose(); },
  };
}

function location(overrides = {}) {
  return { version: 2, gateway_id: 'gateway-A', workspace_id: 'workspace-A', source_key: 'workspace_user', name: 'Workspace User',
    gateway_connection_id: 'connection-A', ...overrides };
}

function makeTextFileModel(initial, notifyReverted) {
  const content = new Emitter(), savedEvent = new Emitter(), dirtyEvent = new Emitter();
  let value = initial, saved = initial, dirty = false, version = 1;
  const textEditorModel = {
    getValue: () => value,
    getVersionId: () => version,
    getPositionAt: offset => { const lines = value.slice(0, offset).split('\n'); return { lineNumber: lines.length, column: lines.at(-1).length + 1 }; },
    getFullModelRange: () => ({ startLineNumber: 1, startColumn: 1, endLineNumber: 1, endColumn: value.length + 1 }),
    pushStackElement() {},
    pushEditOperations(_selections, operations) { setValue(operations[0].text); },
  };
  const setValue = next => {
    if (value !== next) version++;
    value = next;
    const nextDirty = value !== saved;
    if (dirty !== nextDirty) { dirty = nextDirty; dirtyEvent.fire(); }
    content.fire();
  };
  return {
    textEditorModel,
    onDidChangeContent: content.event, onDidSave: savedEvent.event, onDidSaveError: Event.None, onDidChangeDirty: dirtyEvent.event,
    isDirty: () => dirty,
    saveCalls: 0, revertCalls: 0,
    async save() {
      if (dirty) { this.saveCalls++; saved = value; dirty = false; dirtyEvent.fire(); savedEvent.fire(); }
      return true;
    },
    async revert() { this.revertCalls++; setValue(saved); notifyReverted(this); },
  };
}

function makeSource(locationValue) {
  const gateway = !locationValue.workspace_id;
  const jsonc = gateway
    ? `// 保留来源注释\n{\n  "config_version": 6,\n  "extends": "base",\n  "settings": { "gateway": {}, "network": {} },\n  "profiles": { "base": { "settings": { "network": {} } } }\n}\n`
    : `// 保留来源注释\n{\n  "config_version": 7,\n  "extends": "user:workspace_local",\n  "settings": { "workspace": { "network": {}, "llm": { "providers": {} }, "default_agent": "default", "agents": {}, "logging": {}, "a.b": { "c": "" }, "a": { "b.c": "" } } },\n  "profiles": {}\n}\n`;
  const properties = {
    logging: { type: 'object', properties: { runtime: { type: 'object', properties: { level: { type: 'string', default: 'info' } } } } },
    'a.b': { type: 'object', properties: { c: { type: 'string' } } },
    a: { type: 'object', properties: { 'b.c': { type: 'string' } } },
  };
  const document = {
    gateway_id: locationValue.gateway_id, ...(gateway ? {} : { workspace_id: locationValue.workspace_id }), source_key: locationValue.source_key,
    jsonc, writable: true,
    json_schema: gateway ? { type: 'object', properties: { config_version: { type: 'integer' }, settings: { '$ref': '#/$defs/scopeSettings' } },
      $defs: { scopeSettings: { type: 'object', properties: { gateway: { type: 'object' } } },
        gatewaySettings: { type: 'object', properties }, gatewayPayload: { type: 'object', properties: {
          logging: { '$ref': '#/$defs/gatewaySettings/properties/logging' },
          'a.b': { '$ref': '#/$defs/gatewaySettings/properties/a.b' },
          a: { '$ref': '#/$defs/gatewaySettings/properties/a' },
          network: { type: 'object', properties: { proxy: { type: 'object', properties: { mode: { type: 'string' } } } } },
        } } } } : { type: 'object', $defs: { workspacePayload: { type: 'object', properties: {
          ...properties, llm: { type: 'object', properties: { providers: { type: 'object' }, model_plans: { type: 'object' } } },
        } } } },
    source_effective: { logging: { runtime: { level: 'effective' } } },
    source_inherited: { logging: { runtime: { level: 'inherited' } } },
    nodes: [
      { node_id: 'workspace-user', source_key: locationValue.source_key, source_uri: 'backyard-source://workspace/workspace.jsonc',
        definition_path: '', reference: 'user:workspace_local' },
      { node_id: 'provider-primary', parent_id: 'workspace-user', source_key: locationValue.source_key,
        source_uri: 'backyard-source://workspace/workspace.jsonc', definition_path: '/profiles/provider.primary', reference: '#/profiles/provider.primary' },
    ],
    layers: [
      { source_key: 'gateway_inline', precedence: 1, payload: { logging: { runtime: { level: 'inherited' } } } },
      { source_key: locationValue.source_key, precedence: 10, payload: {} },
    ],
  };
  const reverted = new Emitter();
  const model = makeTextFileModel(jsonc, value => reverted.fire(value)), provider = { onDidChangeSource: Event.None, isSaving: () => false, pendingSubmission: () => undefined, currentDocument(resource) {
    if (resource.toString() !== configSourceEditorUri(locationValue, locationValue.source_key).toString()) throw new Error('来源资源身份不匹配');
    return document;
  } };
  const files = { getProvider: () => provider };
  const textFileModels = { onDidRevert: reverted.event };
  const schemaRequests = [], errors = [];
  const owner = { async configurationSchemas(signal) { schemaRequests.push(signal); return { plugins: [] }; } };
  provider.configurationSchemas = () => owner.configurationSchemas();
  const notifications = { error: error => errors.push(error) };
  const source = new SourceSettings(locationValue, model, files, { plugins: [] }, textFileModels);
  return { source, model, document, provider, files, textFileModels, owner, notifications, schemaRequests, errors };
}

const { SaveStatus } = evaluate(await source('src/settings/saveStatus.ts', true), ['SaveStatus'], {
  Disposable, RunOnceScheduler, document: { createElement: () => Object.assign(new HeaderElement(), { dataset: {} }) },
});
scenario('快速保存期间持久化提交编号不显示查询，也不会在保存结束后闪出进度', async () => {
  const { source, model, provider } = makeSource(location());
  const status = new SaveStatus(), action = new Action('save');
  try {
    model.textEditorModel.pushEditOperations([], [{ text: model.textEditorModel.getValue() + ' ' }]);
    status.update(source, action);
    expect(action.enabled).toBe(true);
    provider.isSaving = () => true;
    provider.pendingSubmission = () => 'in-flight';
    status.update(source, action);
    expect(action.label).toBe('保存来源');
    expect(action.enabled).toBe(false);
    expect(status.element.textContent).toBe('未保存');
    provider.isSaving = () => false;
    provider.pendingSubmission = () => undefined;
    await model.save();
    status.update(source, action);
    expect(action.enabled).toBe(false);
    await Bun.sleep(550);
    expect(status.element.hidden).toBe(true);
  } finally { status.dispose(); action.dispose(); source.dispose(); }
});

scenario('已保存但未发布的 Provider 或模型直接预检原来源，已发布模型沿用 active 查询', async () => {
  const { source, model, document, provider } = makeSource(location());
  const active = { models: { current: {} } };
  Object.assign(document, { active_revision: 7, active_digest: 'active-digest', source_baseline: {},
    effective: { llm: { providers: { active } } },
    source_effective: { llm: { providers: { active: { models: { ...active.models, pending: {} } }, pending: {} } } },
  });
  const selections = [];
  const signal = new AbortController().signal;
  provider.preflight = async (resource, text, receivedSignal, selector) => {
    expect(resource.toString()).toBe(source.resource.toString());
    expect(text).toBe(document.jsonc);
    expect(receivedSignal).toBe(signal);
    selections.push(selector);
    return { provider_options: { provider_id: selector.provider_id, options: { api_key: 'secret:configured' } },
      model_options: selector.model_id ? { model: selector.model_id } : undefined };
  };
  try {
    expect(model.isDirty()).toBe(false);
    const pendingProvider = { provider_id: 'pending' };
    const pendingModel = { provider_id: 'active', model_id: 'pending' };
    expect((await source.inspectOptions(signal, pendingProvider)).provider_options.options.api_key).toBe('secret:configured');
    expect((await source.inspectOptions(signal, pendingModel)).model_options.model).toBe('pending');
    expect((await source.inspectOptions(signal, { provider_id: 'active', model_id: 'current' })).model_options.model).toBe('current');
    expect(selections).toEqual([pendingProvider, pendingModel]);
  } finally {
    source.dispose();
  }
});

async function settingsHeader(target) {
  const element = new HeaderElement();
  const quickCalls = [], commandCount = settingsHeaderCommands.length;
  const header = new SettingsContextHeader(element, () => {}, { target }, { error() {} },
    { async pick(items, options) { quickCalls.push({ items, options }); } },
    { executeCommand: async (...args) => { settingsHeaderCommands.push(args); } },
    { createInstance: (Type, ...args) => new Type(...args) }, { error() {} });
  await Promise.resolve(); await Promise.resolve();
  return { element, header, quickCalls, surface: settingsHeaderSurfaces.at(-1), commandCount, text: element.textContent };
}

scenario('继承层变更只刷新预检基线；再次冲突或来源消失不写入', async () => {
  const { sourceBaseline } = evaluate(await source('src/settings/sources/sourceOwner.ts', true), ['sourceBaseline'], {});
  const { ConfigurationSourceFiles } = evaluate(await source('src/settings/sources/sourceEditor.ts', true), ['ConfigurationSourceFiles'],
    { Disposable, HttpRequestError, equals, sourceBaseline, onConnectionInvalidated: () => () => {}, getErrorMessage: error => error.message,
      configSourceEditorUri: () => 'resource' },
    ['saveSource', 'reconcileDraft', 'checkDraft', 'acceptBaseline', 'pendingSubmission', 'draftBaseline', 'prepareEditor',
      'preflight', 'inspectPlanModels', 'prepareDefinitionCopy', 'previewDefinitionSync']);
  for (const state of ['observed', 'changed', 'again', 'removed', 'readonly', 'layer']) {
    const original = { writable: true, file_digest: 'original', active_revision: 14, active_digest: 'active-14',
      layer_revision: 4, layer_digest: 'original', jsonc: '{}' };
    const latest = { ...original, writable: state !== 'readonly', active_revision: 16, active_digest: 'active-16',
      layer_revision: state === 'layer' ? 5 : 4, file_digest: state === 'removed' ? null : 'original' };
    const preflights = [], writes = [];
    const owner = { target: {}, read: async () => latest,
      intent: (source_key, jsonc, baseline) => ({ source_key, jsonc, ...baseline, idempotency_key: crypto.randomUUID() }),
      preflight: async intent => {
        preflights.push(intent);
        if (intent.expected_active_revision !== latest.active_revision || state === 'again') throw new HttpRequestError(409, 'Conflict', 'CAS', '/preflight', 'test');
        return { changed_paths: ['/mine'] };
      },
      save: async intent => {
        writes.push(intent);
        return { ...latest, jsonc: intent.jsonc, file_digest: 'saved', edit: { source_saved: true, file_digest: 'saved' } };
      } };
    const edit = { owner, sourceKey: 'workspace', baseline: sourceBaseline(original), document: original };
    const files = Object.assign(Object.create(ConfigurationSourceFiles.prototype), {
      edit: () => edit, edits: new Map([['resource', edit]]), models: { getModel: () => null }, changed: { fire() {} },
      setSubmission: async (_resource, current, pending) => { current.submission = pending; },
      update(_resource, item, document) { item.document = document; }, clearValidation() {}, showValidation() {}, reportSavedSource() {},
    });
    if (state === 'observed') {
      // 模型复用时，显式重开得到的更新和事件回读一样有效，迟到的旧文档不应倒退版本。
      files.prepareEditor(owner.target, edit.sourceKey, latest);
      files.prepareEditor(owner.target, edit.sourceKey, original);
      const baseline = edit.baseline;
      const draft = '{"mine":1}';
      owner.inspectPlanModels = (_source, _plan, intent) => intent;
      owner.prepareDefinitionCopy = owner.previewDefinitionSync = intent => intent;
      await files.preflight('resource', draft);
      for (const intent of [preflights.pop(), await files.inspectPlanModels('resource', 'plan', draft),
        files.prepareDefinitionCopy('resource', draft, 'provider', 'model', 'copy'), files.previewDefinitionSync('resource', draft, [])]) {
        expect(intent).toMatchObject({ ...sourceBaseline(latest), jsonc: draft });
      }
      expect(await files.inspectPlanModels('resource', 'plan', undefined)).toBeUndefined();
      expect(edit.baseline).toBe(baseline);
      expect(baseline.expected_active_revision).toBe(14);
      for (const patch of [{ file_digest: 'different' }, { layer_revision: 5 }, { layer_digest: 'other' },
        { writable: false }, { active_revision: 12 }]) {
        expect(files.draftBaseline(edit, { ...latest, ...patch })).toBe(baseline);
      }
      edit.submission = { key: 'unknown' };
      expect(files.draftBaseline(edit)).toBe(baseline);
      delete edit.submission;
    }
    const save = files.saveSource('resource', '{"mine":1}');
    if (state === 'observed' || state === 'changed') {
      await save;
      expect(writes).toEqual([preflights.at(-1)]);
      expect(writes[0].expected_active_revision).toBe(16);
      expect(writes[0].jsonc).toBe('{"mine":1}');
    } else {
      await expect(save).rejects.toThrow('草稿已保留');
      expect(writes).toHaveLength(0);
      expect(edit.baseline.expected_active_revision).toBe(14);
    }
    expect(preflights).toHaveLength(['changed', 'again'].includes(state) ? 2 : 1);
  }
});

scenario('同一来源三方合并保留独立修改，数组和删除冲突按完整字段选择', () => {
  const base = '{"config_version":7,"removed":{"value":1},"a":[1]}';
  const mine = '{"config_version":7,"a":[2],"new":{"mine":1}}';
  const saved = '// 远端注释\n{"config_version":7,"removed":{"value":2},"a":[3],"new":{"theirs":2}}';
  const merge = mergeSourceDraft(base, mine, saved);
  expect(merge.conflicts.sort()).toEqual(['/a', '/removed']);
  expect(parse(merge.resolve(true))).toEqual({ config_version: 7, a: [2], new: { mine: 1, theirs: 2 } });
  expect(parse(merge.resolve(false))).toEqual({ config_version: 7, removed: { value: 2 }, a: [3], new: { mine: 1, theirs: 2 } });
  expect(merge.resolve(true)).toContain('// 远端注释');
  expect(mergeSourceDraft(base, mine, mine).conflicts).toEqual([]);
  expect(mergeSourceDraft(base, '// 本地注释\n' + mine, saved)).toBeUndefined();
  expect(mergeSourceDraft(base, mine, saved.replace('7', '8'))).toBeUndefined();
  expect(mergeSourceDraft('{}', '{"a":1,"a":2}', '{}')).toBeUndefined();
});

scenario('分类和目标独立选择，不支持的分类不自动改来源；Gateway 与工作区不互相激活', async () => {
  const captures = [], opens = [], selections = [], errors = [];
  let finishReady, initialized = false;
  const ready = new Promise(resolve => { finishReady = () => { initialized = true; resolve(); }; });
  const local = { gateway_id: 'gateway-entry', connection_kind: 'local', name: '本地' };
  const remote = { gateway_id: 'gateway-remote', gateway_connection_id: 'ssh-remote', connection_kind: 'remote_gateway', name: '远端' };
  const alternate = { ...remote, gateway_connection_id: 'ssh-alternate', name: '远端备用连接' };
  const data = new Map();
  const storage = { getObject: key => data.get(key), store: (key, value) => data.set(key, value) };
  const shared = { gatewayRequestKey, StorageScope: { PROFILE: 0 }, StorageTarget: { MACHINE: 1 },
    workspaceContext: { ensureReady: () => ready, subscribe: () => () => {}, getSnapshot: () => ({ gatewayId: local.gateway_id, workspaces: [
      { gateway_id: local.gateway_id, workspace_id: 'local-workspace', name: '本地工作区' },
      { gateway_id: remote.gateway_id, workspace_id: 'remote-workspace', name: '远端工作区' },
    ] }) },
    managementTargetDisplayName: target => target.name,
    managementGateway: (_scope, id, route) => (id ?? route?.gateway_id) === remote.gateway_id ? { ...remote, ...route } : local,
  };
  const preferences = evaluate(await source('src/settings/scopePreference.ts', true),
    ['key', 'preferredSettingsTarget', 'preferredScope', 'rememberScope'], shared);
  const { SettingsCategoryNavigation } = evaluate(await source('src/settings/navigation.ts', true), ['compactCategories', 'SettingsCategoryNavigation'], {
    gatewayRequestKey,
    Disposable, MutableDisposable, toDisposable, CancellationTokenSource, isCancellationError, CancellationError, ITargetSettingsContext, agentSharedGroups, clientSettingsSections, isLocalSettingsCategory, settingsCategories, settingsCategory, settingsGroupLabel, settingsSections, settingsSourceScope, workspaceLabels,
    ObjectTreeElementCollapseState: { PreserveOrExpanded: 2 },
    IInstantiationService: serviceIdentifier(), IContextViewService: serviceIdentifier(), ILayoutService: serviceIdentifier(),
    IQuickInputService: serviceIdentifier(), IHoverService: serviceIdentifier(),
    INotificationService: serviceIdentifier(), IEditorProgressService: serviceIdentifier(),
    SettingsTreeGroupElement: class { constructor(id, count, label) { Object.assign(this, { id, count, label, children: [] }); } dispose() {} },
    SelectBox: class { render() {} onDidSelect() { return { dispose() {} }; } setOptions(options, selected) { this.options = options; this.selected = selected; } select(index) { this.selected = index; } setEnabled() {} dispose() {} },
    SearchDropdown: class { close() {} dispose() {} },
    ManagementTargetSelect: class {
      start(receive) { receive([local, remote, alternate]); }
      setCurrent(target) { this.current = target; }
      dispose() {}
    },
    defaultSelectBoxStyles: {}, document: { createElement: () => new HeaderElement() },
    createManagementTargetLifecycle: () => {
      if (!initialized) throw new Error('Gateway 尚未初始化');
      return { signal: new AbortController().signal, token: CancellationToken.None, check() {}, dispose() {} };
    },
    ...shared, ...preferences, IStorageService: serviceIdentifier(),
    managementWorkspace: (_scope, target) => ({ workspace_id: target.gateway_id === local.gateway_id ? 'local-workspace' : 'remote-workspace' }),
    selectManagementTarget: (...args) => selections.push(args),
    captureSettingsLocation: async (_parent, _token, target, scope) => {
      captures.push({ target, scope }); return { location: { ...target, ...scope }, document: {} };
    },
  });
  let changed = 0;
  const createPane = target => {
    const context = { target };
    return new SettingsCategoryNavigation(new HeaderElement(), new HeaderElement(), async () => {}, () => { changed++; },
      async (location, document, token) => { token.throwIfCancellationRequested?.(); opens.push({ location }); context.target = location ? { location,
        document: { layer: location.source_scope === 'workspace' ? 'workspace' : 'user', layers: [{ layer: 'user', writable: true }, { layer: 'workspace', writable: true }] }, groups: [] } : undefined; },
      context, {}, {}, {}, { error: error => errors.push(error) }, {}, { setupDelayedHover: () => ({ dispose() {} }) }, { show: () => ({ done() {} }) }, storage);
  };
  const pane = createPane(undefined);
  try {
    const pending = pane.openCategory('providers');
    await Promise.resolve(); expect(captures).toHaveLength(0);
    finishReady(); await pending;
    expect(captures[0]).toEqual({ target: local, scope: { workspace_id: 'local-workspace', source_key: undefined, source_scope: 'default' } });
    expect(pane.selected).toBe('providers');
    expect(opens).toHaveLength(1);
    // 模拟来源切换前后的真实分组：TOC 只保留导航结构，字段模型不跨来源存活。
    const Group = pane.selectedNode.constructor;
    const group = (id, children = []) => Object.assign(new Group(id, 1, id), { children });
    const clientRoot = group('client-root', [group('commonlyUsed'), group('editor', [group('font')])]);
    const active = pane.context.target;
    pane.context.target = undefined;
    pane.setCategory('client');
    const clientNavigation = pane.decorate(clientRoot, () => []);
    expect(clientNavigation[0].collapsed).toBe(2);
    expect(clientNavigation.slice(1).every(node => node.collapsed === undefined)).toBe(true);
    expect(clientNavigation[0].children.map(({ element }) => pane.groupId(element.id))).toEqual([...clientSettingsSections]);
    const clientSection = clientSettingsSections.indexOf('commonlyUsed');
    const clientBranch = clientNavigation[0].children[clientSection];
    expect(clientBranch.element).not.toBe(clientRoot.children[0]);
    pane.context.target = active;
    pane.setCategory('providers');
    const providerRoot = group('provider-root', [group('llm')]);
    const providerNavigation = pane.decorate(providerRoot, () => []);
    expect(providerNavigation[0].children[clientSection].element).toBe(clientBranch.element);
    expect(providerNavigation[0].element.children).toEqual([]);
    expect(pane.categoryForNode(clientBranch.element).id).toBe('client');
    expect(pane.currentGroup(clientBranch.element.id)).toBeUndefined();
    const ownedIds = [...new Set(settingsCategories.flatMap(category => [...category.groups]))];
    const remainingIds = ['custom-package/custom-plugin'];
    const sourceRoot = group('source-root', [...ownedIds, ...remainingIds].map(id => group(id)));
    for (const definition of settingsCategories.filter(category => category.id !== 'client')) {
      pane.setCategory(definition.id);
      pane.decorate(sourceRoot, () => []);
      const expectedIds = definition.id === 'runtime' ? [...definition.groups, ...remainingIds] : [...definition.groups];
      expect(pane.filter.children.map(child => child.id)).toEqual(expectedIds);
      for (const child of pane.filter.children) expect(sourceRoot.children).toContain(child);
    }
    const scopeText = pane.scopeCaption.textContent;
    pane.context.target = undefined;
    pane.setCategory('client');
    pane.decorate(clientRoot, () => []);
    expect(pane.currentGroup(clientBranch.element.id)).toBe(clientRoot.children[0]);
    pane.context.target = active;
    pane.setCategory('providers');
    await pane.openCategory('agents');
    expect(opens).toHaveLength(1);
    expect(pane.selected).toBe('agents');
    expect(pane.scopeCaption.textContent).toBe(scopeText);
    await pane.open(pane.selected, remote, 'workspace', 'remote-workspace');
    expect(pane.selected).toBe('agents');
    expect(captures.at(-1)).toEqual({ target: remote, scope: { workspace_id: 'remote-workspace', source_key: undefined, source_scope: 'workspace' } });
    expect(selections.at(-1)).toEqual(['settings', remote, 'remote-workspace']);
    const reopened = createPane(undefined);
    try {
      await reopened.openCategory('providers');
      expect(reopened.currentTarget()).toEqual(remote);
      expect(reopened.scopeCaption.textContent).toBe('远端工作区');
      expect(captures.at(-1).scope.source_scope).toBe('workspace');
      await reopened.selectTarget(alternate);
      expect(captures.at(-1).scope.source_scope).toBe('default');
      await reopened.selectTarget(remote);
      expect(captures.at(-1).scope.workspace_id).toBe('remote-workspace');
    } finally { reopened.dispose(); }
    const beforeUnsupported = captures.length;
    await pane.openCategory('connections');
    expect(pane.selected).toBe('connections');
    expect(pane.supportsSource).toBe(false);
    expect(captures).toHaveLength(beforeUnsupported);
    expect(pane.scopeCaption.textContent).toBe('远端工作区');
    await pane.open(pane.selected, remote, 'gateway');
    expect(pane.selected).toBe('connections');
    expect(pane.supportsSource).toBe(true);
    const gatewayCapture = { target: remote, scope: { workspace_id: undefined, source_key: undefined, source_scope: 'gateway' } };
    expect(captures.at(-1)).toEqual(gatewayCapture);
    const beforeGatewayCategoryChange = captures.length;
    await pane.openCategory('observability');
    expect(pane.selected).toBe('observability');
    expect(pane.context.target.location).toEqual({ ...remote, ...gatewayCapture.scope });
    await pane.openCategory('connections');
    expect(captures).toHaveLength(beforeGatewayCategoryChange);
    await pane.openCategory('client');
    expect(opens.at(-1)).toEqual({ location: undefined });
    expect(pane.selected).toBe('client');
    expect(changed).toBeGreaterThan(0);
    const restored = createPane({ location: { ...alternate, workspace_id: 'remote-workspace' }, document: { layer: 'workspace',
      layers: [{ layer: 'workspace', writable: true }, { layer: 'user', writable: false }] } });
    try {
      await restored.ready;
      expect(restored.currentTarget()).toEqual(alternate);
      expect(restored.targetSelector.current).toEqual(alternate);
      restored.setCategory('providers');
      expect(restored.scopeCaption.textContent).toBe('远端工作区');
    } finally { restored.dispose(); }
    expect(errors).toEqual([]);
  } finally { pane.dispose(); }

});

scenario('原设置过滤器按功能包含真实来源分组，不依赖伪造父链或字段数量', async () => {
  class Setting {}
  const { SettingsTreeElement, SettingsTreeGroupElement } = evaluate(await source('workbench/contrib/preferences/browser/settingsTreeModels.ts'),
    ['SettingsTreeElement', 'SettingsTreeGroupElement'], { Disposable, Emitter, SettingsTreeSettingElement: Setting });
  const { SettingsTreeFilter } = evaluate(await source('workbench/contrib/preferences/browser/settingsTree.ts'), ['SettingsTreeFilter'], {
    SettingsTreeGroupElement, SettingsTreeSettingElement: Setting, settingsCategory,
  }, ['groupIsRelatedToCategory', 'settingContainedInGroup']);
  const filter = new SettingsTreeFilter();
  const root = new SettingsTreeGroupElement('root', undefined, 'root', 0, false);
  const connections = new SettingsTreeGroupElement('workspaces', 1, '连接', 1, false);
  const logs = new SettingsTreeGroupElement('logging', 1, '日志', 1, false);
  const category = new SettingsTreeGroupElement('backyard.settings.category.connections', undefined, '连接与远程目标', 0, false);
  connections.parent = logs.parent = root;
  const setting = new Setting(); setting.setting = { key: 'workspaces' };
  connections.children = [setting]; category.children = [connections];
  expect(filter.groupIsRelatedToCategory(root, category)).toBe(true);
  expect(filter.groupIsRelatedToCategory(connections, category)).toBe(true);
  expect(filter.groupIsRelatedToCategory(logs, category)).toBe(false);
  expect(filter.settingContainedInGroup({ key: 'workspaces' }, category)).toBe(true);
  expect(connections.parent).toBe(root);
  expect(category.count).toBeUndefined();
  category.dispose(); connections.dispose(); logs.dispose(); root.dispose();
});

scenario('普通设置不读取业务来源；来源层和保存详情折叠在所属内容中', async () => {
  const fixture = makeSource(location({ workspace_id: undefined }));
  try {
    const previousLifetimes = headerLifetimes;
    const gateway = await settingsHeader(fixture.source);
    expect(headerLifetimes).toBe(previousLifetimes);
    expect(gateway.text).not.toContain(t('workbench.settings.modelsProviders'));
    expect(gateway.text).not.toContain(t('configuration.entities.agentsTitle'));
    gateway.header.dispose();
    const window = await settingsHeader(undefined);
    expect(headerLifetimes).toBe(previousLifetimes);
    expect(window.text).toBe('');
    expect(window.element.style.display).toBe('none');
    window.header.dispose();
    const workspace = makeSource(location());
    try {
      const header = await settingsHeader(workspace.source);
      expect(header.text).not.toContain(t('configuration.entities.agentsTitle'));
      const visit = node => node && typeof node === 'object'
        ? [node, ...(Array.isArray(node.children) ? node.children.flatMap(visit) : [])] : [];
      const providerNode = visit(header.surface.tree).find(node => node.type === 'button'
        && node.props.tooltip === '#/profiles/provider.primary');
      expect(providerNode).toBeDefined();
      providerNode.props.onClick();
      await Promise.resolve();
      expect(settingsHeaderCommands.slice(header.commandCount)).toEqual([['backyard.settings.openSource', {
        location: { ...workspace.source.location, source_key: workspace.source.location.source_key },
        definitionPath: '/profiles/provider.primary',
      }]]);
      const details = header.element.children.at(-1).children[0];
      details.open = true;
      const locationButton = header.element.children.at(-1).children[0].children.find(element => element.textContent === t('settings.editor.sourceLocations'));
      expect(locationButton).toBeDefined();
      header.header.update();
      expect(header.element.children.at(-1).children[0]).toBe(details);
      expect(details.open).toBe(true);
      expect(details.children).toContain(locationButton);
      locationButton.dispatch('click');
      await new Promise(resolve => setTimeout(resolve, 0));
      expect(settingsHeaderRequests).toHaveLength(1);
      expect(headerLifetimes).toBe(previousLifetimes + 1);
      expect(header.quickCalls).toHaveLength(1);
      expect(header.quickCalls[0].options.title).toBe(t('settings.editor.sourceLocations'));
      expect(header.quickCalls[0].items.map(item => item.detail)).toEqual([
        'backyard-source://gateway/workspace/source.jsonc', 'backyard-schema://gateway/workspace/schema.json',
      ]);
      header.header.dispose();
    } finally { workspace.source.dispose(); }
  } finally { fixture.source.dispose(); }
});

scenario('语音选择以完整引用写入同一来源，关闭与恢复继承分别写 null 和删除', () => {
  const edits = [];
  const source = { readDraft: () => ({}), document: { jsonc: '{}' }, editPath: (path, value) => edits.push([path, value]) };
  const view = Object.assign(new ConfigurationEntityView(), { source });
  const reference = { provider_id: 'provider-1', model_id: 'same-name' };
  view.editVoice('transcription', reference);
  view.editVoice('realtime', null);
  view.editVoice('realtime', undefined);
  expect(edits).toEqual([[['voice', 'transcription', 'model'], reference],
    [['voice', 'realtime', 'model'], null], [['voice', 'realtime', 'model'], undefined]]);
  view.dispose();
});

scenario('创建同名 Agent 使用独立稳定 ID，取消选择方案不编辑来源', async () => {
  for (const confirmed of [false, true]) {
    const edits = [];
    const values = ['本层名称', '本次输入的提示词'];
    const model_plans = { coding: { name: '代码方案', primary: { provider_id: 'primary', model_id: 'main' } } };
    const draft = { config_version: 5, extends: 'workspace_user', settings: { workspace: { agents: {} } } };
    const source = { readDraft: () => draft,
      model: { textEditorModel: { getVersionId: () => 1 } },
      document: { workspace_id: 'workspace', source_key: 'workspace', jsonc: JSON.stringify(draft),
        source_inherited_origins: [], voice_models: [],
        source_inherited: { llm: { model_plans }, agents: { coder: { name: '本层名称', instructions: { system_prompt_file: 'backyard-source://gateway/prompt.md' } } } },
      }, editDocumentPaths: paths => edits.push(...paths) };
    const view = Object.assign(new ConfigurationEntityView(), { kind: 'agents', visible: true, source, check() {}, render() {},
      lifetime: { token: CancellationToken.None }, input: async () => values.shift(), quick: { pick: async choices => {
        expect(choices.map(choice => choice.id)).toEqual(['coding']);
        return confirmed ? choices[0] : undefined;
      } } });
    await view.create();
    expect(edits).toHaveLength(confirmed ? 1 : 0);
    if (confirmed) expect(edits[0]).toEqual({ path: [...agentDraftPath, 'agent-00000000-0000-4000-8000-000000000001'],
      value: { name: '本层名称', instructions: { system_prompt: '本次输入的提示词' }, model_plan_id: 'coding' } });
    view.dispose();
  }
});

scenario('新 Provider 只建立独立 profile 与目录引用，不请求凭据', async () => {
  let version = 1, credentialRequests = 0;
  const edits = [];
  const source = { readDraft: () => ({ config_version: 5, settings: { workspace: { llm: { providers: {} } } }, profiles: {} }),
    model: { textEditorModel: { getVersionId: () => version } },
    document: { writable: true, workspace_id: 'workspace', source_key: 'workspace',
      source_effective: { llm: { providers: { team: { models: {} } } } }, layers: [] },
    editDocumentPaths: values => { edits.push(values); version++; } };
  chooseCredentialImplementation = async () => { credentialRequests++; return 'secret:created'; };
  const view = Object.assign(new ProviderSettings(), { kind: 'providers', source, check() {}, actions: { refresh() {} }, nodeTargets: new Map(),
    lifetime: { token: CancellationToken.None }, inputName: async () => 'team' });
  try {
    await view.create();
    expect(edits).toHaveLength(1);
    const [profile, provider] = edits[0];
    expect(profile.path[0]).toBe('profiles');
    const profileId = profile.path[1];
    expect(profile.value).toEqual({ extends: 'context:workspace', settings: {} });
    expect(provider.path.slice(0, 4)).toEqual(['settings', 'workspace', 'llm', 'providers']);
    expect(typeof provider.path[4]).toBe('string');
    expect(provider.value).toEqual({ name: t('configuration.catalog.newProvider'), config_ref: `#/profiles/${profileId}`, models: {} });
    expect(credentialRequests).toBe(0);
  } finally { view.dispose(); }
});

scenario('服务模板只补缺失字段，手填不猜协议，协议编辑不改适配器', () => {
  const template = { id: 'anthropic', label: 'anthropic', endpoint: 'https://api.anthropic.com', protocol: 'anthropic_messages' };
  for (const { local, inherited, choice, expected } of [
    { local: {}, inherited: {}, choice: template, expected: { custom_llm_provider: 'anthropic', endpoint: template.endpoint, 'api_mode.protocol': template.protocol } },
    { local: { endpoint: 'https://proxy.example/v1', api_mode: { protocol: 'responses', streaming: false, supports_reasoning: { reasoning_items: true } } },
      inherited: {}, choice: template, expected: { custom_llm_provider: 'anthropic' } },
    { local: {}, inherited: { endpoint: 'https://inherited.example', api_mode: { protocol: 'responses' } }, choice: template, expected: { custom_llm_provider: 'anthropic' } },
    { local: { endpoint: 'https://proxy.example/v1' }, inherited: {}, choice: { id: 'custom_adapter', label: 'custom_adapter' }, expected: { custom_llm_provider: 'custom_adapter' } },
  ]) {
    let version = 1;
    const edits = [];
    const source = { readDraft: () => ({ profiles: { provider: { settings: { model_options: local } } } }),
      model: { textEditorModel: { getVersionId: () => version } },
      editDocumentPaths: values => { edits.push(values); version++; } };
    const view = Object.assign(new ProviderSettings(), { source, check() {}, actions: { refresh() {} }, nodeTargets: new Map(), connectionEdits: new Map(), connectionCommits: new Map() });
    view.rememberNode({ provider_id: 'team' }, { path: ['profiles', 'provider'], resolved: inherited });
    try {
      view.selectProvider('team', choice);
      expect(edits).toEqual([Object.entries(expected).map(([key, value]) => ({ path: ['profiles', 'provider', 'settings', 'model_options', ...key.split('.')], value }))]);
      view.editNode({ provider_id: 'team' }, ['model_options', 'api_mode'], { protocol: 'chat_completions', supports_reasoning: {} });
      expect(edits[1]).toEqual([{ path: ['profiles', 'provider', 'settings', 'model_options', 'api_mode'], value: { protocol: 'chat_completions', supports_reasoning: {} } }]);
    } finally { view.dispose(); }
  }
});

scenario('凭据选择只向原脏草稿写公开引用，零保存且拒绝选择期间的并发编辑', async () => {
  for (const concurrent of [false, true]) {
    let version = 1;
    const edits = [], commits = [];
    const source = { location: { gateway_id: 'gateway-A' }, document: { workspace_id: 'workspace-A', writable: true },
      model: { textEditorModel: { getVersionId: () => version } },
      editDocumentPaths: values => { edits.push(values); version++; } };
    chooseCredentialImplementation = async () => { if (concurrent) version++; return 'secret:sec_' + '1'.repeat(32); };
    const view = Object.assign(new ProviderSettings(), { source, check() {},
      lifetime: { token: CancellationToken.None }, connectionEdits: new Map(), connectionCommits: new Map(),
      nodeTargets: new Map([[JSON.stringify(['team', undefined]), { version: 1, path: ['profiles', 'provider'], options: {} }]]),
      actions: { refresh() {} },
      commitConnection: id => commits.push(id) });
    try {
      if (concurrent) {
        await expect(view.setSecret('team')).rejects.toThrow(t('configuration.entities.definitionChanged', 'team'));
        expect(edits).toEqual([]); expect(commits).toEqual([]);
      } else {
        await view.setSecret('team');
        expect(edits).toEqual([[{ path: ['profiles', 'provider', 'settings', 'model_options', 'api_key'],
          value: 'secret:sec_' + '1'.repeat(32) }]]);
        expect(commits).toEqual(['team']);
      }
    } finally { view.dispose(); }
  }
});

scenario('新建 Model 写独立 profile，复制前拒绝已经变化的草稿', async () => {
  const edits = [];
  let version = 1;
  const source = { readDraft: () => ({}), document: { writable: true, workspace_id: 'workspace' },
    model: { textEditorModel: { getVersionId: () => version } },
    workspaceDraftKey: () => String(version),
    editDocumentPaths: values => { edits.push(values); version++; } };
  const view = Object.assign(new ProviderSettings(), { source, check() {}, actions: { refresh() {} }, nodeTargets: new Map(),
    lifetime: { signal: new AbortController().signal }, inputName: async () => { version++; return 'stale'; } });
  try {
    view.addModel('team', 'new-model');
    expect(edits).toHaveLength(1);
    const [profile, model] = edits[0];
    expect(profile.path[0]).toBe('profiles');
    expect(profile.value).toEqual({ extends: 'context:provider/team', settings: {} });
    expect(model.path).toEqual(['settings', 'workspace', 'llm', 'providers', 'team', 'models', 'new-model']);
    expect(model.value).toEqual({ model: 'new-model', config_ref: `#/profiles/${profile.path[1]}` });
    await expect(view.copyDefinition('team', 'preset')).rejects.toThrow(t('configuration.entities.definitionChanged', 'preset'));
    expect(edits).toHaveLength(1);
  } finally { view.dispose(); }
});

function childServices(source, configurationCalls) {
  const configurationService = {
    onDidChangeConfiguration: Event.None,
    updateValue(...args) { configurationCalls.push(args); return Promise.resolve(); },
  };
  const child = {
    invokeFunction(callback) { return callback({ get(id) {
      if (id === ITargetSettingsContext) return { target: source };
      if (id === IConfigurationService) return configurationService;
      throw new Error('未登记的设置服务');
    } }); },
    createInstance(Model, ...args) { return new Model(...args, configurationService); },
  };
  return { child, configurationService };
}

const modelBinding = { purpose: 'model', provider_id: 'team', target: 'https://models.example/v1' };
const secretFunctions = ['reference', 'creationKey', 'pendingCreations', 'writeCreations', 'forgetCreation',
  'isWriteRejected', 'targetName', 'inputSecret', 'writeSecret', 'credentialDetails', 'bindingLabel', 'createSecret', 'recoverCreation', 'chooseCredential', 'manageSecrets'];

scenario('命名密钥入口的目标提示与请求沿同一条明确连接，连接失效不借用同 Gateway 的其它连接', async () => {
  const primary = { gateway_id: 'gateway-remote', gateway_connection_id: 'ssh-primary', name: '主连接' };
  const alternate = { ...primary, gateway_connection_id: 'ssh-alternate', name: '备用连接' };
  const clients = [], prompts = [];
  const lifetime = { signal: new AbortController().signal, token: CancellationToken.None, check() {}, dispose() {} };
  const { chooseCredential, manageSecrets } = evaluate(await source('src/settings/secrets.ts', true),
    secretFunctions, {
      StorageScope: { WORKSPACE: 1 },
      SecretsClient: class {
        constructor(target) { this.target = target; }
        async list() { clients.push(this.target); return { items: [] }; }
      },
      listManagementTargets: async () => [primary, alternate], managementTargetDisplayName: target => target.name,
      createManagementTargetLifecycle: () => lifetime,
    });
  const quick = { async pick(_items, options) { prompts.push(options); return undefined; } };
  const storage = { getObject(_key, _scope, fallback) { return fallback; } };
  for (const invoke of [target => chooseCredential(target, quick, lifetime, storage, modelBinding), target => manageSecrets(target, quick, {}, storage)]) {
    await invoke(alternate);
    expect(JSON.stringify(prompts.at(-1))).toContain(alternate.name);
    expect(JSON.stringify(prompts.at(-1))).not.toContain(primary.name);
    expect(clients.at(-1)).toEqual(alternate);
    const reads = clients.length, picks = prompts.length;
    await expect(invoke({ ...alternate, gateway_connection_id: 'ssh-removed' })).rejects.toThrow(t('workbench.settings.targetOffline'));
    expect(clients).toHaveLength(reads);
    expect(prompts).toHaveLength(picks);
  }
});

scenario('密钥创建预定 ID，丢回执后只读原目标恢复，持久展示信息不含密码或摘要', async () => {
  const target = { gateway_id: 'gateway-A', gateway_connection_id: 'route-A', name: '原目标' };
  const sibling = { ...target, gateway_connection_id: 'route-B', name: '另一路由' };
  const state = new Map(), requests = [];
  const storage = { getObject(key, _scope, fallback) { return state.has(key) ? JSON.parse(state.get(key)) : fallback; },
    store(key, value) { state.set(key, JSON.stringify(value)); }, remove(key) { state.delete(key); },
    async flush() { requests.push({ method: 'FLUSH', state: [...state.values()] }); } };
  const lifetime = { signal: new AbortController().signal, token: CancellationToken.None, check() {}, dispose() {} };
  const id = 'sec_00000000000040008000000000000001';
  const item = { id, purpose: 'model', bindings: [modelBinding], name: '共享 Key', revision: 3, updated_at: 'updated' };
  let listItems = [item];
  const module = evaluate(await source('src/settings/secrets.ts', true), secretFunctions, {
    generateUuid: () => '00000000-0000-4000-8000-000000000001',
    StorageScope: { WORKSPACE: 1 }, StorageTarget: { MACHINE: 0 }, HttpRequestError: class extends Error {},
    listManagementTargets: async () => [target, sibling], managementTargetDisplayName: target => target.name,
    createManagementTargetLifecycle: () => lifetime,
    SecretsClient: class {
      constructor(target) { this.target = target; }
      async list() { requests.push({ method: 'GET', target: this.target }); return { items: listItems }; }
      async create(payload) { requests.push({ method: 'POST', target: this.target, payload }); throw new Error('connection lost after publication'); }
    },
  });
  const answers = ['共享 Key', 'transient-secret-value'];
  const quick = { async input() { return answers.shift(); }, async pick(items) { return items.find(item => item.action === 'create'); } };
  await expect(module.chooseCredential(target, quick, lifetime, storage, modelBinding)).rejects.toThrow(t('settings.secrets.creationUnknown', id));
  expect(requests.filter(item => item.method === 'POST')).toEqual([{ method: 'POST', target,
    payload: { id, purpose: 'model', bindings: [modelBinding], name: '共享 Key', value: 'transient-secret-value' } }]);
  expect(requests.map(item => item.method)).toEqual(['GET', 'FLUSH', 'POST']);
  expect(requests[1].state.map(value => JSON.parse(value))).toEqual([[{ kind: 'create', id }]]);
  expect(JSON.stringify([...state])).not.toContain('transient-secret-value');
  expect([...state.values()].map(value => JSON.parse(value))).toEqual([[{ kind: 'create', id }]]);
  await module.chooseCredential(sibling, { async pick(items) {
    expect(items.some(item => item.action?.startsWith('recover:'))).toBe(false);
    return undefined;
  } }, lifetime, storage, modelBinding);
  listItems = [];
  await expect(module.chooseCredential(target, { async pick(items) {
    return items.find(item => item.action === 'recover:' + id);
  } }, lifetime, storage, modelBinding)).rejects.toThrow(t('settings.secrets.creationNotFound', id));
  expect(state.size).toBe(1);
  listItems = [item];
  let picks = 0;
  const recovered = await module.chooseCredential(target, { async pick(items) {
    if (++picks === 1) return items.find(item => item.action === 'recover:' + id);
    expect(items[0].detail).toBe(t('settings.secrets.revision', 3, 'updated'));
    return items[0];
  } }, lifetime, storage, modelBinding);
  expect(recovered).toBe('secret:' + id);
  expect(state.size).toBe(0);
  expect(requests.filter(item => item.method === 'POST')).toHaveLength(1);
  expect(requests.filter(item => item.method === 'GET' && item.target.gateway_connection_id === target.gateway_connection_id)).toHaveLength(5);
});

scenario('密钥创建的明确拒绝不保留未知操作，恢复身份未落盘时不发请求', async () => {
  const id = 'sec_' + '0'.repeat(32), target = { gateway_id: 'gateway-A' };
  for (const storageFails of [false, true]) {
    const state = new Map(), calls = [];
    const failure = storageFails ? new Error('storage unavailable')
      : new HttpRequestError(409, 'Conflict', 'ID already exists', '/api/gateway/secrets', 'req_rejected');
    const storage = { getObject: key => state.get(key) ?? [], store: (key, items) => state.set(key, items),
      remove: key => state.delete(key), async flush() { calls.push('FLUSH'); if (storageFails) throw failure; } };
    const { createSecret } = evaluate(await source('src/settings/secrets.ts', true), secretFunctions, {
      generateUuid: () => '0'.repeat(32), HttpRequestError, StorageScope: { WORKSPACE: 1 }, StorageTarget: { MACHINE: 0 },
    });
    const inputs = ['Key', 'transient-secret'];
    await expect(createSecret({ async create() { calls.push('POST'); throw failure; } }, target, '原目标',
      { async input() { return inputs.shift(); } }, { check() {} }, storage, 'model', [modelBinding])).rejects.toBe(failure);
    expect(calls).toEqual(storageFails ? ['FLUSH'] : ['FLUSH', 'POST']);
    expect([...state.values()]).toEqual(storageFails ? [[{ kind: 'create', id }]] : []);
  }
});

scenario('密钥更新或删除区分明确拒绝与丢回执，当前版本或缺失不能冒充原操作成功', async () => {
  for (const [action, rejected] of [['rename', false], ['rename', true], ['delete', false], ['delete', true]]) {
    const target = { gateway_id: 'gateway-A', gateway_connection_id: 'route-A', name: '原目标' };
    const item = { id: 'sec_' + '1'.repeat(32), name: 'Key', purpose: 'model', bindings: [modelBinding], revision: 1, updated_at: 'before' };
    const lifetime = { signal: new AbortController().signal, token: CancellationToken.None, check() {}, dispose() {} };
    const calls = []; let reads = 0, picks = 0;
    const failure = rejected ? new HttpRequestError(409, 'Conflict', 'original revision rejected', '/api/gateway/secrets', 'req_rejected')
      : new Error('lost response');
    const { manageSecrets } = evaluate(await source('src/settings/secrets.ts', true), secretFunctions, {
      HttpRequestError, StorageScope: { WORKSPACE: 1 }, listManagementTargets: async () => [target], managementTargetDisplayName: target => target.name,
      createManagementTargetLifecycle: () => lifetime,
      SecretsClient: class {
        async list() { reads++; return { items: reads === 1 ? [item]
          : action === 'rename' ? [{ ...item, revision: 3, updated_at: 'concurrent' }] : [] }; }
        async update(...args) { calls.push(['PUT', ...args]); throw failure; }
        async delete(...args) { calls.push(['DELETE', ...args]); throw failure; }
      },
    });
    await expect(manageSecrets(target, {
      async pick(items) { return ++picks === 1 ? items.find(choice => choice.item) : items.find(choice => choice.action === action); },
      async input() { return 'Renamed'; },
    }, { async confirm() { return { confirmed: true }; } }, { getObject(_key, _scope, fallback) { return fallback; } })).rejects.toThrow(
      rejected ? failure.message : t('settings.secrets.writeUnknown', item.id, action === 'rename'
        ? t('settings.secrets.revision', 3, 'concurrent') : t('settings.secrets.currentMissing')));
    expect(calls).toHaveLength(1);
    expect(reads).toBe(2);
  }
});

scenario('source Input 身份只由 Gateway、工作区和 source key 决定，历史序列化剥离连接路由', () => {
  const preferences = { createSettings2EditorModel() { throw new Error('来源 Input 不应创建窗口设置模型'); } };
  const original = location(), input = new SettingsEditor2Input(original, undefined, preferences);
  const sameOwner = new SettingsEditor2Input(location({ name: '重命名', gateway_connection_id: 'connection-B' }), undefined, preferences);
  try {
    expect(input.location).toEqual(original);
    expect(input.getName()).toBe(t('workbench.settings.editorName'));
    expect(input.getDescription()).toBeUndefined();
    expect(input.getTitle()).toBe(t('workbench.settings.editorName'));
    expect(input.matches(sameOwner)).toBe(true);
    for (const change of [{ gateway_id: 'gateway-B' }, { workspace_id: 'workspace-B' }, { source_key: 'other_source' }]) {
      expect(input.matches(new SettingsEditor2Input(location(change), undefined, preferences))).toBe(false);
    }
    const serializer = new SettingsEditor2InputSerializer(), serialized = serializer.serialize(input);
    const stable = { version: 2, gateway_id: 'gateway-A', workspace_id: 'workspace-A', source_key: 'workspace_user', name: 'Workspace User' };
    expect(JSON.parse(serialized)).toEqual(stable);
    expect(serialized).not.toContain('connection-A');
    const restored = serializer.deserialize({ createInstance: (_type, value, document) => new SettingsEditor2Input(value, document, preferences) }, serialized);
    expect(restored.location).toEqual(stable);
    expect(restored.matches(input)).toBe(true);
    restored.dispose();
  } finally { input.dispose(); sameOwner.dispose(); }
});

scenario('会话历史按完整配置路径区分首次加载和定位加载，显示名称不改写键', async () => {
  const target = location(), f = makeSource(target);
  f.document.json_schema = parse(await readFile('configs/workspace_schema.jsonc', 'utf8'));
  const settings = new SourceSettings(target, f.model, f.files, { plugins: [] }, f.textFileModels);
  try {
    const group = settings.groups.find(item => item.id === 'session_history');
    expect(group.title).toBe(t('settings.editor.groupSessionHistory'));
    const fields = group.sections[0].settings;
    expect(fields.find(item => item.key === 'session_history.loading.initial.include').title).toBe(t('settings.history.initialInclude'));
    expect(fields.find(item => item.key === 'session_history.loading.anchor.include').title).toBe(t('settings.history.anchorInclude'));
    expect(fields.every(item => item.description[0] && item.title !== item.key.split('.').at(-1))).toBe(true);
  } finally { settings.dispose(); f.source.dispose(); }
});

scenario('来源 schema 只构造当前 Settings2EditorModel，JSONC 表单编辑保持路径、注释和继承投影', async () => {
  const target = location(), f = makeSource(target), configurationCalls = [];
  const targetSettings = new SourceSettings(target, f.model, f.files, { plugins: [] }, f.textFileModels);
  const child = childServices(targetSettings, configurationCalls).child;
  try {
    const model = targetSettings.createModel(child), groups = model.settingsGroups;
    const keys = groups.flatMap(group => group.sections.flatMap(section => section.settings.map(setting => setting.key)));
    expect(keys).toEqual(['logging.runtime.level', 'a%2Eb.c', 'a.b%2Ec']);
    expect(groups.map(group => group.id)).not.toContain('llm');
    expect(keys).not.toContain('window.only');
    expect(windowSchemaReads).toEqual([]);

    const inherited = targetSettings.inspect('logging.runtime.level');
    expect(inherited).toMatchObject({ defaultValue: 'inherited', value: 'effective' });
    targetSettings.edit('logging.runtime.level', 'debug');
    targetSettings.edit('a%2Eb.c', 'dot-property');
    targetSettings.edit('a.b%2Ec', 'nested-property');
    const draft = f.model.textEditorModel.getValue(), parsed = parse(draft);
    expect(draft).toContain('// 保留来源注释');
    expect(parsed).toMatchObject({ config_version: 7, extends: 'user:workspace_local', settings: { workspace: {
      logging: { runtime: { level: 'debug' } }, 'a.b': { c: 'dot-property' }, a: { 'b.c': 'nested-property' },
      network: {}, llm: { providers: {} }, default_agent: 'default', agents: {},
    } }, profiles: {} });
    expect(targetSettings.inspect('logging.runtime.level')).toMatchObject({ userRemoteValue: 'debug', value: 'debug', defaultValue: 'inherited' });
    expect(configurationCalls).toEqual([]);
    const selection = targetSettings.settingSelection('a%2Eb.c', true);
    const lines = draft.split('\n');
    expect(lines[selection.startLineNumber - 1].slice(selection.startColumn - 1, selection.endColumn - 1)).toBe('"dot-property"');
    expect(targetSettings.settingSelection('unknown.field', true)).toBeUndefined();
    model.dispose();
  } finally { targetSettings.dispose(); }
});

scenario('用户数据表单只整体继承来源，独立读取开关和同一 JSONC 草稿', async () => {
  const f = makeSource(location({ workspace_id: undefined, source_key: 'gateway_mutable_override' }));
  try {
    const remote = { gateway_id: 'gateway-B', connection_id: 'B-2' };
    f.document.source_inherited.user_data = { shared_source: remote, memory: { enabled: true },
      skills: { enabled: false }, instructions: { enabled: true } };
    const draftValue = () => readUserData(definitionValue(f.source.readDraft(), sourceDocumentPath(f.source.location, ['user_data'])),
      f.document.source_inherited.user_data, f.document.source_effective.user_data);
    expect(draftValue().selection).toEqual(remote);
    f.source.editPath(['user_data', 'shared_source'], { gateway_id: 'gateway-C' });
    f.source.editPath(['user_data', 'memory', 'enabled'], false);
    const draft = draftValue();
    expect(draft.selection).toEqual({ gateway_id: 'gateway-C', connection_id: null });
    expect(draft.switches).toEqual([
      { category: 'memory', enabled: false, overridden: true },
      { category: 'skills', enabled: false, overridden: false },
      { category: 'instructions', enabled: true, overridden: false },
    ]);
    f.source.editPath(['user_data', 'shared_source'], { gateway_id: null });
    expect(draftValue().selection).toEqual({ gateway_id: null, connection_id: null });
    f.source.editPath(['user_data', 'shared_source'], undefined);
    expect(draftValue().selection).toEqual(remote);
    expect(f.model.saveCalls).toBe(0);
  } finally { f.source.dispose(); }
});

scenario('Gateway v6 信封编辑业务与网络字段，保留 extends、profiles、注释和后端平铺投影', async () => {
  const target = location({ workspace_id: undefined, source_key: 'gateway_user' }), f = makeSource(target);
  try {
    f.document.layers[0].payload.logging.runtime.level = '物理层值不可代替 graph 继承';
    const keys = f.source.groups.flatMap(group => group.sections.flatMap(section => section.settings.map(setting => setting.key)));
    expect(keys).toContain('logging.runtime.level');
    expect(keys.some(key => key.startsWith('network.proxy'))).toBe(false);
    expect(keys).not.toContain('settings');
    expect(f.source.inspect('logging.runtime.level')).toMatchObject({ defaultValue: 'inherited', value: 'effective' });
    f.source.edit('logging.runtime.level', 'debug');
    f.source.editPath(['network', 'proxy'], { mode: 'direct' });
    const draft = f.model.textEditorModel.getValue(), parsed = parse(draft);
    expect(draft).toContain('// 保留来源注释');
    expect(parsed).toMatchObject({ config_version: 6, extends: 'base', profiles: { base: { settings: { network: {} } } },
      settings: { gateway: { logging: { runtime: { level: 'debug' } } }, network: { proxy: { mode: 'direct' } } } });
    expect(f.source.inspect('logging.runtime.level')).toMatchObject({ userRemoteValue: 'debug', value: 'debug' });
    expect(f.source.settingSelection('logging.runtime.level', true)).toBeDefined();
    expect(parsed.logging).toBeUndefined();
    expect(parsed.network).toBeUndefined();
    f.document.source_effective = { plugins: { runtime: { entries: [
      { package_id: 'sample.package', plugin_id: 'sample', package_version: '1.0.0', enabled: true },
    ] } } };
    f.source.replaceSchemas({ plugins: [{ package_id: 'sample.package', plugin_id: 'sample', package_version: '1.0.0',
      name: 'Sample', configuration_schema: { type: 'object', properties: { mode: { type: 'string' } } } }] });
    f.source.edit('plugins.configuration.values.sample%2Epackage.sample.mode', 'safe');
    f.source.editPath(['plugins', 'configuration', 'values', 'unused.package', 'unused', 'mode'], 'waiting');
    const pluginDraft = parse(f.model.textEditorModel.getValue());
    expect(pluginDraft.settings.gateway.plugins.configuration.values['sample.package'].sample.mode).toBe('safe');
    expect(f.source.unboundPluginParameters()).toEqual([{ packageId: 'unused.package', pluginId: 'unused', installation: 'unavailable' }]);
  } finally { f.source.dispose(); }
});

scenario('设置行内 JSON 入口保留精确字段定位和发起组，不受等待期间焦点或来源切换影响', async () => {
  const pane = new SettingsEditor2(), opened = [], pending = Promise.withResolvers();
  const resource = URI.parse('backyard-config-source://gateway-A/workspace-A/source.jsonc');
  const selection = { startLineNumber: 5, startColumn: 4, endLineNumber: 5, endColumn: 12 };
  const source = { resource, settingSelection: (key, edit) => { expect(key).toBe('a%2Eb.c'); expect(edit).toBe(true); return selection; } };
  Object.assign(pane, { group: { id: 17 }, targetSettingsContext: { target: source },
    flushSettingsUpdates: () => pending.promise, editorService: { openEditor: (...args) => { opened.push(args); } } });
  const opening = pane.openSettingsFile({ revealSetting: { key: 'a%2Eb.c', edit: true } });
  pane.group = { id: 99 }; pane.targetSettingsContext.target = undefined;
  pending.resolve(); await opening;
  expect(opened).toEqual([[{ resource, options: { pinned: true, selection }, languageId: 'jsonc', forceFile: true }, 17]]);
});

scenario('来源标题仅提示本目标非空未绑定参数，保留 JSONC 入口并区分安装态', async () => {
  const packageId = 'schema.probe', pluginId = 'preference', version = '1.0.0';
  const declaration = { package_id: packageId, plugin_id: pluginId, package_version: version, name: '参数插件',
    configuration_schema: { type: 'object', properties: { mode: { type: 'string' } } } };
  const a = makeSource(location());
  const b = makeSource(location({ gateway_id: 'gateway-B', workspace_id: 'workspace-B', gateway_connection_id: 'connection-B' }));
  const setValues = (fixture, values) => {
    const document = parse(fixture.model.textEditorModel.getValue());
    document.settings.workspace.plugins = { configuration: { values } };
    fixture.model.textEditorModel.pushEditOperations(null, [{ text: JSON.stringify(document) }]);
  };
  const setBinding = (fixture, entries) => { fixture.document.source_effective = { plugins: { runtime: { entries } } }; };
  try {
    setValues(a, { [packageId]: { [pluginId]: { mode: 'kept' } } });
    a.source.replaceSchemas({ plugins: [declaration] });
    const installedWarning = (await settingsHeader(a.source)).text;
    expect(installedWarning).toContain('参数未生效');
    expect(installedWarning).toContain('已安装但未绑定');
    expect(installedWarning).toContain('来源 JSONC 编辑或删除');
    expect(a.source.groups.filter(group => group.extensionInfo).map(group => group.id)).toEqual(['schema.probe/preference']);

    setValues(b, { [packageId]: { [pluginId]: { mode: 'bound' } } });
    setBinding(b, [{ package_id: packageId, plugin_id: pluginId, package_version: version, enabled: false }]);
    b.source.replaceSchemas({ plugins: [declaration] });
    expect((await settingsHeader(b.source)).text).not.toContain('参数未生效');
    expect(b.source.groups.filter(group => group.extensionInfo)).toHaveLength(1);
    expect((await settingsHeader(a.source)).text).toContain('已安装但未绑定');

    setValues(a, { [packageId]: { [pluginId]: {} } });
    expect((await settingsHeader(a.source)).text).not.toContain('参数未生效');
    setValues(a, { [packageId]: { [pluginId]: { mode: 'kept' } } });
    a.source.replaceSchemas({ plugins: [] });
    expect((await settingsHeader(a.source)).text).toContain('schema.probe/preference 当前目标未见配置声明（可能已卸载），参数未生效');
    a.source.replaceSchemas(undefined);
    expect((await settingsHeader(a.source)).text).toContain('schema.probe/preference 未绑定，安装声明不可用，参数未生效');
    a.model.textEditorModel.pushEditOperations(null, [{ text: '{' }]);
    expect((await settingsHeader(a.source)).text).toContain('当前来源 JSONC 无效，无法判定未绑定参数');
  } finally { a.source.dispose(); b.source.dispose(); }
});

scenario('source Input 通过原文本模型报告 dirty、显式 save 与 revert', async () => {
  const target = location(), f = makeSource(target), targetSettings = f.source, configurationCalls = [];
  const { child } = childServices(targetSettings, configurationCalls);
  const input = new SettingsEditor2Input(target, f.document, { createSettings2EditorModel() { return { dispose() {} }; } });
  const lifetime = new DisposableStore(), dirtyEvents = [];
  input.onDidChangeDirty(() => dirtyEvents.push(input.isDirty()));
  prepareSettingsPaneImplementation = async () => child;
  try {
    const context = { target: undefined };
    const prepared = [];
    f.provider.prepareEditor = (...args) => prepared.push(args);
    const paneServices = { invokeFunction: fn => fn({ get: service => service === IFileService ? f.files : context }) };
    const parent = { createChild: services => { Object.assign(context, services.get(ITargetSettingsContext)); return paneServices; } };
    expect(await input.prepareEditorPane(parent, lifetime, CancellationToken.None)).toBe(paneServices);
    const model = await input.resolve(paneServices);
    expect(model.settingsGroups.flatMap(group => group.sections.flatMap(section => section.settings.map(setting => setting.key))))
      .toEqual(['logging.runtime.level', 'a%2Eb.c', 'a.b%2Ec']);
    const textModel = f.model.textEditorModel;
    targetSettings.edit('logging.runtime.level', 'debug');
    expect(textModel.getValue()).toContain('"level": "debug"');
    expect(f.model.isDirty()).toBe(true);
    expect(input.isDirty()).toBe(true);
    expect(f.model.saveCalls).toBe(0);
    expect(configurationCalls).toEqual([]);
    await input.selectSource(paneServices, undefined, undefined, CancellationToken.None);
    expect(context.target).toBeUndefined();
    expect(input.getName()).toBe(t('workbench.settings.editorName'));
    expect(input.getDescription()).toBeUndefined();
    expect(input.getTitle()).toBe(t('workbench.settings.editorName'));
    expect(input.location).toEqual(target);
    expect(input.isDirty()).toBe(true);
    const refreshed = { ...f.document, active_revision: 16 };
    await input.selectSource(paneServices, target, refreshed, CancellationToken.None);
    expect(prepared).toEqual([[target, target.source_key, refreshed]]);
    expect(context.target).toBe(targetSettings);
    expect(await input.resolve(paneServices)).toBe(model);
    expect(textModel.getValue()).toContain('"level": "debug"');

    expect(await input.save(1, { reason: SaveReason.AUTO })).toBeUndefined();
    expect(f.model.saveCalls).toBe(0);
    expect(await input.save(1, { reason: SaveReason.EXPLICIT })).toBe(input);
    expect(f.model.saveCalls).toBe(1);
    expect(f.model.isDirty()).toBe(false);
    expect(input.isDirty()).toBe(false);

    targetSettings.edit('logging.runtime.level', 'temporary');
    expect(input.isDirty()).toBe(true);
    await input.revert();
    expect(f.model.revertCalls).toBe(1);
    expect(parse(textModel.getValue()).settings.workspace.logging.runtime.level).toBe('debug');
    expect(input.isDirty()).toBe(false);
    expect(dirtyEvents).toContain(true);
    expect(dirtyEvents.at(-1)).toBe(false);
    const dirtyEventCount = dirtyEvents.length;
    lifetime.dispose();
    expect(dirtyEvents).toHaveLength(dirtyEventCount);
  } finally { lifetime.dispose(); input.dispose(); targetSettings.dispose(); prepareSettingsPaneImplementation = async () => { throw new Error('该测试尚未提供来源 Pane 准备结果'); }; }
});

scenario('保存和还原按确切绑定版本显示 schema，解除 B 后显示最新可配置版本', async () => {
  const a = makeSource(location()), b = makeSource(location({ workspace_id: 'workspace-B' }));
  const binding = version => ({ package_id: 'schema.probe', plugin_id: 'preference', package_version: version, enabled: false });
  const schemas = { plugins: [
    { package_id: 'schema.probe', plugin_id: 'preference', package_version: '1.0.0', name: '版本一',
      configuration_schema: { type: 'object', properties: { mode: { type: 'string', default: 'first' }, onlyOne: { type: 'boolean' } } } },
    { package_id: 'schema.probe', plugin_id: 'preference', package_version: '2.0.0', name: '版本二',
      configuration_schema: { type: 'object', properties: { mode: { type: 'boolean', default: true }, onlyTwo: { type: 'number' } } } },
  ] };
  const receipt = (fixture, version) => {
    fixture.document.source_effective = { plugins: { runtime: { entries: version ? [binding(version)] : [] } } };
    fixture.model.textEditorModel.pushEditOperations(null, [{ text: JSON.stringify(fixture.document.source_effective) }]);
  };
  receipt(a, '1.0.0'); receipt(b, '2.0.0');
  const sourceA = new SourceSettings(location(), a.model, a.files, schemas, a.textFileModels);
  const sourceB = new SourceSettings(location({ workspace_id: 'workspace-B' }), b.model, b.files, schemas, b.textFileModels);
  const fields = source => source.groups.filter(group => group.extensionInfo).flatMap(group => group.sections.flatMap(section => section.settings));
  const mode = source => fields(source).find(setting => setting.key.endsWith('.mode'));
  try {
    expect(mode(sourceA)).toMatchObject({ type: 'string', value: 'first' });
    expect(mode(sourceB)).toMatchObject({ type: 'boolean', value: true });
    receipt(b, '1.0.0'); await b.model.save();
    expect(mode(sourceB)).toMatchObject({ type: 'string', value: 'first' });
    expect(fields(sourceB).map(setting => setting.key)).not.toContain('plugins.configuration.values.schema%2Eprobe.preference.onlyTwo');
    receipt(b, undefined); await b.model.save();
    expect(mode(sourceB)).toMatchObject({ type: 'boolean', value: true });
    expect(fields(sourceB).map(setting => setting.key)).not.toContain('plugins.configuration.values.schema%2Eprobe.preference.onlyOne');
    expect(() => sourceB.edit('plugins.configuration.values.schema%2Eprobe.preference.onlyOne', true)).toThrow('不属于当前来源');
    expect(mode(sourceA)).toMatchObject({ type: 'string', value: 'first' });
    receipt(b, '2.0.0'); await b.model.revert();
    expect(mode(sourceB)).toMatchObject({ type: 'boolean', value: true });
  } finally { sourceA.dispose(); sourceB.dispose(); a.source.dispose(); b.source.dispose(); }
});

scenario('安装事件替换声明后按当前绑定展示，保存不补读，卸载与失效移除字段', async () => {
  const f = makeSource(location());
  const plugin = version => ({ package_id: 'schema.probe', plugin_id: 'preference', package_version: version, name: version,
    configuration_schema: { type: 'object', properties: { mode: { type: version === '1.0.0' ? 'string' : 'boolean' } } } });
  const setBinding = version => {
    f.document.source_effective = { plugins: { runtime: { entries: version ? [{ ...plugin(version), enabled: false }] : [] } } };
    f.model.textEditorModel.pushEditOperations(null, [{ text: JSON.stringify(f.document.source_effective) }]);
  };
  const fields = () => f.source.groups.filter(group => group.extensionInfo).flatMap(group => group.sections.flatMap(section => section.settings));
  try {
    setBinding('1.0.0'); await f.model.save(); expect(fields()).toEqual([]);
    f.source.replaceSchemas({ plugins: [plugin('1.0.0'), plugin('2.0.0')] });
    expect(fields()[0].type).toBe('string');
    setBinding('2.0.0'); await f.model.save(); expect(fields()[0].type).toBe('boolean');
    expect(f.schemaRequests).toEqual([]);
    setBinding(undefined); await f.model.save();
    f.source.replaceSchemas({ plugins: [plugin('1.0.0')] }); expect(fields()[0].type).toBe('string');
    f.source.replaceSchemas({ plugins: [] }); expect(fields()).toEqual([]);
    f.source.replaceSchemas({ plugins: [plugin('1.0.0')] });
    setBinding('1.0.0'); await f.model.revert(); expect(fields()[0].type).toBe('string');
    f.source.replaceSchemas(undefined); expect(fields()).toEqual([]);
  } finally { f.source.dispose(); }
});

scenario('管理入口默认本地且与导航活动工作区独立，失效会捕获离开再返回', async () => {
  const parsed = await source('src/workspace/managementTarget.ts', true);
  const auth = new Emitter(), context = new Emitter(), selections = new Map();
  let gatewayId = 'gateway-local';
  const snapshot = { get gatewayId() { return gatewayId; }, activeId: 'workspace-other' };
  const flow = evaluate(parsed, ['managementGateway', 'selectManagementTarget', 'createManagementTargetLifecycle'], {
    selections, workspaceContext: { getSnapshot: () => snapshot, subscribe: listener => {
      const subscription = context.event(listener); return () => subscription.dispose();
    } }, onGatewayTokenInvalidated: (_port, listener) => {
      const subscription = auth.event(listener); return () => subscription.dispose();
    }, CancellationTokenSource, t: key => key === 'workbench.managementTarget.local' ? '本地' : key,
  });
  const remote = { gateway_id: 'gateway-remote', name: '远端', connection_kind: 'remote_gateway', gateway_connection_id: 'route-remote' };
  try {
    expect(flow.managementGateway('settings')).toEqual({ gateway_id: 'gateway-local', name: '本地', connection_kind: 'local' });
    flow.selectManagementTarget('settings', remote);
    expect(flow.managementGateway('settings')).toEqual(remote);
    expect(snapshot.activeId).toBe('workspace-other');

    const lifecycle = flow.createManagementTargetLifecycle('目标已失效');
    gatewayId = 'gateway-temporary'; context.fire();
    gatewayId = 'gateway-local'; context.fire();
    expect(() => lifecycle.check()).toThrow('目标已失效');
    lifecycle.dispose();
  } finally { auth.dispose(); context.dispose(); }
});

scenario('各管理入口按Gateway与入口分别记住远端目标及工作区，不影响活动工作区', async () => {
  const parsed = await source('src/workspace/managementTarget.ts', true);
  const workspaces = [
    { gateway_id: 'entry-A', workspace_id: 'local-1', name: '本地一', status: 'ready' },
    { gateway_id: 'entry-A', workspace_id: 'local-2', name: '本地二', status: 'ready' },
    { gateway_id: 'gateway-B', workspace_id: 'remote-1', name: '远端一', status: 'ready' },
    { gateway_id: 'gateway-B', workspace_id: 'remote-2', name: '远端二', status: 'ready' },
  ];
  const snapshot = { gatewayId: 'entry-A', workspaces, activeId: 'navigation-workspace' };
  const flow = evaluate(parsed, ['selections', 'workspaceSelections', 'workspaceSelectionKey', 'managementGateway', 'selectManagementTarget', 'managementWorkspace'], {
    workspaceContext: { getSnapshot: () => snapshot },
    panelManagementChanged: { fire() {} },
    t: key => key === 'workbench.managementTarget.local' ? '本地' : key,
  });
  const local = { gateway_id: 'entry-A', name: '本地', connection_kind: 'local' };
  const remote = { gateway_id: 'gateway-B', name: '远端 B', connection_kind: 'remote_gateway', gateway_connection_id: 'route-B' };
  expect(flow.managementWorkspace('settings', local).workspace_id).toBe('local-1');
  expect(flow.managementWorkspace('settings', local, 'local-2').workspace_id).toBe('local-2');
  expect(flow.managementWorkspace('settings', remote).workspace_id).toBe('remote-1');
  expect(flow.managementWorkspace('settings', remote, 'remote-2').workspace_id).toBe('remote-2');
  expect(flow.managementWorkspace('settings', local).workspace_id).toBe('local-2');
  expect(flow.managementWorkspace('settings', remote).workspace_id).toBe('remote-2');
  expect(flow.managementWorkspace('panel', local).workspace_id).toBe('local-1');
  expect(flow.managementGateway('panel')).toEqual(local);
  expect(flow.managementWorkspace('panel', local).workspace_id).toBe('local-1');
  expect(flow.managementWorkspace('panel', local, 'local-2').workspace_id).toBe('local-2');
  flow.selectManagementTarget('panel', remote);
  expect(flow.managementGateway('panel')).toEqual(remote);
  expect(flow.managementWorkspace('panel', remote).workspace_id).toBe('remote-1');
  expect(flow.managementWorkspace('panel', remote, 'remote-2').workspace_id).toBe('remote-2');
  expect(flow.managementWorkspace('panel', local).workspace_id).toBe('local-2');
  expect(flow.managementWorkspace('panel', remote).workspace_id).toBe('remote-2');
  flow.selectManagementTarget('settings', remote);
  expect(flow.managementGateway('settings')).toEqual(remote);
  expect(flow.managementGateway('extensions')).toEqual(local);
  expect(snapshot.activeId).toBe('navigation-workspace');
});

scenario('凭据失效保留各管理目标并取消在途选择，页面 Gateway 改变才清除选择', async () => {
  const parsed = await source('src/workspace/managementTarget.ts', true);
  const code = parsed.statements.filter(node => !ts.isImportDeclaration(node))
    .map(node => ts.createPrinter().printNode(ts.EmitHint.Unspecified, node, parsed)).join('\n').replace(/^export /gm, '');
  const auth = new Emitter(), context = new Emitter(), actions = [], changes = [];
  let entry = 'gateway-a', delayedPick;
  const remote = { gateway_id: 'gateway-b', name: 'B', connection_kind: 'remote_gateway', gateway_connection_id: 'route-b' };
  const environment = {
    t, actionTitles: { 'workbench.managementTarget.selectExtensions': 'Select Extension Target', 'workbench.panel.selectTarget': 'Select Panel Target', 'workbench.managementTarget.selectSettings': 'Select Settings Target' },
    CancellationTokenSource, MutableDisposable, Emitter,
    Action2: class { constructor(description) { this.id = description.id; } },
    MenuId: {}, MenuRegistry: { appendMenuItem: () => toDisposable(() => {}) }, ContextKeyExpr: { equals: () => ({}) },
    registerAction2: Action => actions.push(new Action()), VIEWLET_ID: 'extensions', IQuickInputService: {},
    onGatewayTokenInvalidated: (_port, listener) => { const subscription = auth.event(listener); return () => subscription.dispose(); },
    listGatewayManagementTargets: async () => ({ local_gateway_id: entry, items: [remote] }),
    workspaceContext: { getSnapshot: () => ({ gatewayId: entry }), subscribe: listener => {
      const subscription = context.event(listener); return () => subscription.dispose();
    } },
  };
  const flow = new Function(...Object.keys(environment), ts.transpile(code, { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None })
    + '\nreturn { managementGateway, selectManagementTarget, onDidChangeExtensionManagementTarget, onDidChangePanelManagementTarget };')(...Object.values(environment));
  const subscriptions = [flow.onDidChangeExtensionManagementTarget(() => changes.push('extensions')),
    flow.onDidChangePanelManagementTarget(() => changes.push('panel'))];
  const quick = { pick: async (items, _options, token) => delayedPick ? delayedPick(items, token) : items[0] };
  const accessor = { get: () => quick };
  try {
    for (const action of actions) await action.run(accessor);
    flow.selectManagementTarget('panel', remote);
    for (const scope of ['extensions', 'settings', 'panel']) expect(flow.managementGateway(scope)).toEqual(remote);
    changes.length = 0;
    auth.fire();
    expect(changes).toEqual([]);
    for (const scope of ['extensions', 'settings', 'panel']) expect(flow.managementGateway(scope)).toEqual(remote);

    const entered = Promise.withResolvers(), picked = Promise.withResolvers();
    delayedPick = (items, token) => { entered.resolve({ item: items[0], token }); return picked.promise; };
    const pending = actions[0].run(accessor).then(() => undefined, error => error);
    const input = await entered.promise;
    auth.fire();
    expect(input.token.isCancellationRequested).toBe(true);
    picked.resolve(input.item);
    const error = await pending;
    expect(error).toBeInstanceOf(Error);
    expect(error.message).toContain('页面 Gateway 或访问凭据已改变');
    expect(flow.managementGateway('extensions')).toEqual(remote);

    entry = 'gateway-c'; context.fire();
    expect(changes).toEqual(['extensions', 'panel']);
    for (const scope of ['extensions', 'settings', 'panel']) {
      expect(flow.managementGateway(scope)).toEqual({ gateway_id: entry, name: '本地', connection_kind: 'local' });
    }
  } finally { for (const subscription of subscriptions) subscription.dispose(); auth.dispose(); context.dispose(); }
});

scenario('管理跳转只允许唯一登记或本人选定的连接，选择后复核归属', async () => {
  const primary = { gateway_id: 'peer', gateway_connection_id: 'one', status: 'offline' };
  const second = { gateway_id: 'peer', gateway_connection_id: 'two', status: 'connected' };
  const other = { gateway_id: 'other', gateway_connection_id: 'three' };
  const local = { gateway_id: 'here' };
  const stable = { gateway_id: 'peer' };
  const lifetime = { check() {}, entryGatewayId: 'here', signal: new AbortController().signal };
  let directory = [other], pick;
  const parsed = await source('src/workspace/managementTarget.ts', true);
  const { resolveManagementTarget } = evaluate(parsed, ['resolveManagementTarget', 'registeredManagementTarget'], {
    listManagementTargets: async signal => {
      expect(signal).toBe(lifetime.signal);
      if (directory instanceof Error) throw directory;
      return directory;
    },
    pickManagementTarget: (_quick, _scope, choices) => {
      expect(choices).toEqual([primary, second]);
      return pick();
    },
  });
  const resolve = target => resolveManagementTarget({}, 'extensions', target, lifetime);
  expect(await resolve(local)).toMatchObject({ gateway_id: 'here', connection_kind: 'local' });
  await expect(resolve(stable)).rejects.toThrow('尚未登记');
  directory = [other, second];
  expect(await resolve(stable)).toBe(second);
  await expect(resolve(primary)).rejects.toThrow('原连接');
  directory = [primary, second, other];
  expect(await resolve(primary)).toBe(primary);
  expect(await resolve(second)).toBe(second);
  pick = () => undefined;
  expect(await resolve(stable)).toBeUndefined();
  pick = () => { directory = [primary, { ...second, gateway_id: 'other' }]; return second; };
  await expect(resolve(stable)).rejects.toThrow('原连接');
  directory = new Error('management unavailable');
  await expect(resolve(second)).rejects.toThrow('management unavailable');
});

scenario('配置声明沿冻结目标读取并拒绝错误 Gateway 或 workspace 回执', async () => {
  const calls = [];
  let receipt = { gateway_id: 'gateway-B', workspace_id: 'workspace-B', plugins: [] };
  const Owner = evaluate(await source('src/settings/sources/sourceOwner.ts', true), ['ConfigurationSourceOwner'], {
    gateway: { request: async (path, options) => { calls.push({ path, ...options }); return receipt; } },
    watchPluginConfigurationSchemas: async (target, signal) => { calls.push({ target, signal }); },
  }).ConfigurationSourceOwner;
  const target = { gateway_id: 'gateway-B', workspace_id: 'workspace-B', gateway_connection_id: 'route-B' };
  const owner = new Owner({ ...target, version: 2, name: '展示名称' }), abort = new AbortController();
  expect(await owner.configurationSchemas(abort.signal)).toBe(receipt);
  expect(calls[0].path).toBe('/api/gateway/service-plugins/configuration-schemas');
  expect(JSON.parse(calls[0].body)).toEqual(target);
  expect(calls[0].headers['X-Backyard-Target-Gateway-Id']).toBe('gateway-B');
  expect(calls[0].signal).toBe(abort.signal);
  await owner.watchConfigurationSchemas(abort.signal, () => {});
  expect(calls[1]).toEqual({ target, signal: abort.signal });
  for (const wrong of [{ gateway_id: 'gateway-A' }, { workspace_id: 'workspace-A' }]) {
    receipt = { ...target, ...wrong, plugins: [] };
    await expect(owner.configurationSchemas()).rejects.toThrow('不属于原目标');
  }
});


scenario('同来源分屏共享声明订阅，最后视图关闭回收，异路由与错误不串用', async () => {
  const Files = evaluate(await source('src/settings/sources/sourceEditor.ts', true), ['ConfigurationSourceFiles'],
    { Disposable, getErrorMessage: error => error.message, validationMarkerOwner: 'backyard.configSourceValidation' },
    ['observeConfigurationSchemas', 'release', 'clearValidation']).ConfigurationSourceFiles;
  const files = Object.create(Files.prototype), requests = [], received = [[], [], []], errors = [];
  const markerRemovals = [];
  files.markers = { remove: (...args) => markerRemovals.push(args) };
  const owner = { target: { gateway_connection_id: 'route-A' }, watchConfigurationSchemas(signal, next) {
    const reply = Promise.withResolvers(); requests.push({ signal, next, ...reply }); return reply.promise;
  } };
  const edit = { owner }; files.edit = () => edit;
  const observer = index => ({ next: value => received[index].push(value), error: error => errors.push(error.message) });
  const a = files.observeConfigurationSchemas(undefined, owner, observer(0));
  const b = files.observeConfigurationSchemas(undefined, owner, observer(1));
  expect(requests).toHaveLength(1);
  const first = { plugins: [] }; requests[0].next(first);
  expect(received[0]).toEqual([first]); expect(received[1]).toEqual([first]);
  const late = files.observeConfigurationSchemas(undefined, owner, observer(2));
  expect(received[2]).toEqual([first]); expect(requests).toHaveLength(1);
  const other = files.observeConfigurationSchemas(undefined,
    { ...owner, target: { gateway_connection_id: 'route-B' } }, observer(2));
  expect(requests).toHaveLength(2);
  a.dispose(); b.dispose(); expect(requests[0].signal.aborted).toBe(false);
  late.dispose(); expect(requests[0].signal.aborted).toBe(true);
  requests[0].next({ plugins: ['retired'] }); expect(received[0]).toEqual([first]);
  requests[1].reject(new Error('配置读取授权已撤销'));
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(errors).toEqual(['配置读取授权已撤销']);
  other.dispose(); expect(requests[1].signal.aborted).toBe(true); expect(edit.schemaStreams.size).toBe(0);
  const resource = { toString: () => 'same-source' };
  files.edits = new Map([[resource.toString(), edit]]);
  files.observeConfigurationSchemas(resource, owner, observer(0));
  files.release(resource);
  expect(requests[2].signal.aborted).toBe(true); expect(files.edits.size).toBe(0);
  expect(markerRemovals).toEqual([['backyard.configSourceValidation', [resource]]]);
});

scenario('Pane 取消来源准备后不绑定迟到模型，释放已取得的文本引用', async () => {
  const input = new SettingsEditor2Input(location(), undefined, { createSettings2EditorModel() { return undefined; } });
  const cancellation = new CancellationTokenSource(), lifetime = new DisposableStore(), entered = Promise.withResolvers(), release = Promise.withResolvers();
  const reference = { disposed: false, dispose() { this.disposed = true; } };
  const unusedSource = { createModel() { throw new Error('取消后不得构造设置模型'); }, onDidChange: Event.None, model: { isDirty: () => false } };
  const child = { invokeFunction: callback => callback({ get: () => ({ target: unusedSource }) }) };
  prepareSettingsPaneImplementation = async (_parent, _target, _document, disposables) => {
    disposables.add(reference); entered.resolve(); await release.promise; return child;
  };
  try {
    const context = { target: undefined }, paneChild = { invokeFunction: fn => fn({ get: () => context }) };
    const pending = input.prepareEditorPane({ createChild: () => paneChild }, lifetime, cancellation.token);
    await entered.promise;
    cancellation.cancel(); release.resolve();
    await expect(pending).rejects.toBeInstanceOf(CancellationError);
    expect(input.isDirty()).toBe(false);
    expect(context.target).toBeUndefined();
    await expect(input.resolve(paneChild)).rejects.toThrow('设置模型尚未绑定当前编辑器组');
    lifetime.dispose();
    expect(reference.disposed).toBe(true);
  } finally { release.resolve(); lifetime.dispose(); cancellation.dispose(); input.dispose(); prepareSettingsPaneImplementation = async () => { throw new Error('该测试尚未提供来源 Pane 准备结果'); }; }
});

scenario('业务设置沿原生按组视图缓存恢复实体选择，明确查询返回全部设置', () => {
  const pane = new SettingsEditor2(), cached = new Map(), source = { location: { workspace_id: 'workspace-A' } };
  const resource = URI.parse('vscode-settings:/settings-A');
  let disposed = false;
  Object.assign(pane, {
    input: { resource }, group: { id: 1 }, targetSettingsContext: { target: source },
    editorGroupService: { mainPart: { activeGroup: { id: 1 } } },
    inSettingsEditorContextKey: { set() {} }, cancelSettingsSearch() {},
    entityKind: 'providers', entityView: { selection: { definitionKind: 'providers', definitionId: 'provider-B', definitionModelId: 'model-C' }, dispose() { disposed = true; } },
    entityContainer: { style: {} }, bodyContainer: { style: {} }, searchWidget: { getValue: () => '', setValue() {} },
    settingsSourceHeader: { querySelector: () => undefined }, isSettingsTreeVisible: () => false,
    settingsTree: { getHTMLElement: () => pane.bodyContainer }, refreshTOCTree() {},
    rootElement: { classList: { toggle() {}, add() {}, remove() {} } }, scopePrompt: {}, managementView: { hide() {}, show() {} },
    settingsNavigation: { selected: 'providers', supportsSource: true, setCategory(category) { this.selected = category; } },
    settingsTreeModel: {}, settingsTargetsWidget: { settingsTarget: 4, updateTarget(value) { this.settingsTarget = value; } }, viewState: { settingsTarget: 4 },
    editorMemento: { saveEditorState(group, uri, state) { cached.set(`${group.id}:${uri}`, state); },
      loadEditorState(group, uri) { return cached.get(`${group.id}:${uri}`); } },
    modelDisposables: { add: value => value },
    instantiationService: { createInstance: () => ({ selection: {}, show(kind, id, modelId) { this.selection = { definitionKind: kind, definitionId: id, definitionModelId: modelId }; },
      setVisible(visible) { this.visible = visible; } }) },
  });
  pane.clearInput();
  expect(disposed).toBe(true);
  pane._setOptions({ viewState: pane.editorMemento.loadEditorState(...pane.settingsViewSlot(resource)) });
  expect(pane.getViewState()).toMatchObject({ definitionKind: 'providers', definitionId: 'provider-B', definitionModelId: 'model-C' });
  expect(pane.entityContainer.style.display).toBe('block');
  pane._setOptions({ query: '', viewState: { definitionKind: 'agents' } });
  expect(pane.entityKind).toBeUndefined();
  expect(pane.entityView.visible).toBe(false);
  expect(pane.bodyContainer.style.display).toBe('');
  pane.group = { id: 2 };
  pane.settingsNavigation.selected = 'runtime'; // 新组拥有自己的 Pane 和分类选择。
  expect(pane.editorMemento.loadEditorState(...pane.settingsViewSlot(resource))).toBeUndefined();
  pane._setOptions({});
  expect(pane.entityKind).toBeUndefined();
});

scenario('窗口设置 Pane 清空或关闭时取消旧搜索并清理延迟任务', async () => {
  const makePane = () => {
    const pane = new SettingsEditor2(), search = new CancellationTokenSource(), events = [];
    Object.assign(pane, {
      searchInProgress: search, searchDelayer: { cancel: () => events.push('search') }, searchInputDelayer: { cancel: () => events.push('input') },
      showAiResultsAction: { checked: true, enabled: true, label: '' }, aiResultsAvailable: { value: true, set(value) { this.value = value; } },
      inSettingsEditorContextKey: { set(value) { events.push(value); } },
      rootElement: { classList: { remove() {} } }, managementView: { hide() {} },
    });
    return { pane, search, events };
  };
  const cleared = makePane();
  cleared.pane.clearInput();
  expect(cleared.search.token.isCancellationRequested).toBe(true);
  expect(cleared.events).toEqual(['search', 'input', false]);
  expect(cleared.pane.showAiResultsAction).toMatchObject({ checked: false, enabled: false, label: 'No AI results available' });
  expect(cleared.pane.aiResultsAvailable.value).toBe(false);
  expect(cleared.pane.baseClearCount).toBe(1);

  const closed = makePane();
  closed.pane.dispose();
  expect(closed.search.token.isCancellationRequested).toBe(true);
  expect(closed.events).toEqual(['search', 'input']);
  expect(closed.pane.baseDisposeCount).toBe(1);
});

scenario('窗口原设置保存保持写入次序，新一轮 dirty 更新等前一轮结清', async () => {
  const pane = new SettingsEditor2(), entered = Promise.withResolvers(), release = Promise.withResolvers(), writes = [];
  const input = new SettingsEditor2Input(undefined, undefined, { createSettings2EditorModel: () => ({ dispose() {} }) });
  const dirtyEvents = [];
  input.onDidChangeDirty(() => dirtyEvents.push(input.isDirty()));
  Object.assign(pane, {
    pendingSettingUpdates: new Map(), pendingSettingWrite: undefined,
    settingFastUpdateDelayer: { cancel() {} }, settingSlowUpdateDelayer: { cancel() {} },
    settingsWriterInput: input,
    async updateChangedSetting(key, value) {
      writes.push([key, value]);
      if (value === 16) { entered.resolve(); await release.promise; }
    },
  });
  input.registerSettingsWriter(1, { pending: () => pane.pendingSettingUpdates.size > 0 || !!pane.pendingSettingWrite,
    save: () => pane.flushSettingsUpdates(), revert: () => pane.discardSettingsUpdates() });
  const first = { key: 'editor.fontSize', value: 16, inFlight: false };
  pane.pendingSettingUpdates.set('font', first);
  try {
    const firstSave = input.save();
    await entered.promise;
    pane.pendingSettingUpdates.set('font', { key: 'editor.fontSize', value: 19, inFlight: false });
    pane.pendingSettingUpdates.set('tabs', { key: 'editor.tabSize', value: 4, inFlight: false });
    const secondSave = input.save();
    expect(writes).toEqual([['editor.fontSize', 16]]);
    expect(input.isDirty()).toBe(true);
    release.resolve();
    await Promise.all([firstSave, secondSave]);
    expect(writes).toEqual([['editor.fontSize', 16], ['editor.fontSize', 19], ['editor.tabSize', 4]]);
    expect(pane.pendingSettingUpdates.size).toBe(0);
    expect(input.isDirty()).toBe(false);
    expect(dirtyEvents).toContain(true);
    expect(dirtyEvents.at(-1)).toBe(false);
  } finally { release.resolve(); input.dispose(); }
});

scenario('窗口原设置写入失败保留队列，下一次显式 save 可重试', async () => {
  const pane = new SettingsEditor2(), failure = new Error('配置写入失败'), writes = [];
  const input = new SettingsEditor2Input(undefined, undefined, { createSettings2EditorModel: () => ({ dispose() {} }) });
  const pending = { key: 'editor.fontSize', value: 17, inFlight: false };
  Object.assign(pane, {
    pendingSettingUpdates: new Map([['font', pending]]), pendingSettingWrite: undefined,
    settingFastUpdateDelayer: { cancel() {} }, settingSlowUpdateDelayer: { cancel() {} }, settingsWriterInput: input,
    async updateChangedSetting(key, value) { writes.push([key, value]); if (writes.length === 1) throw failure; },
  });
  input.registerSettingsWriter(1, { pending: () => pane.pendingSettingUpdates.size > 0 || !!pane.pendingSettingWrite,
    save: () => pane.flushSettingsUpdates(), revert: () => pane.discardSettingsUpdates() });
  try {
    await expect(input.save()).rejects.toBe(failure);
    expect(input.isDirty()).toBe(true);
    expect(pane.pendingSettingUpdates.get('font')).toBe(pending);
    expect(pending.inFlight).toBe(false);
    expect(await input.save()).toBe(input);
    expect(writes).toEqual([['editor.fontSize', 17], ['editor.fontSize', 17]]);
    expect(pane.pendingSettingUpdates.size).toBe(0);
    expect(input.isDirty()).toBe(false);
  } finally { input.dispose(); }
});

scenario('纯 @modified 查询撤销旧文字 AI 搜索，迟到结果不能替换当前过滤来源', async () => {
  const f = await searchFixture();
  try {
    await f.query('make the editor calm');
    expect(f.requests).toHaveLength(1);
    const token = f.requests[0].token, previous = f.pane.searchResultModel;
    expect(token.isCancellationRequested).toBe(false);
    await f.query('@modified');
    const current = f.pane.searchResultModel;
    expect(current).not.toBe(previous);
    expect(current.root.children.map(child => child.setting.key)).toEqual(['sample.alpha', 'sample.beta']);
    expect(token.isCancellationRequested).toBe(true);
    const counts = [...f.countEvents];
    await f.release();
    expect(f.pane.searchResultModel).toBe(current);
    expect(current.getRawResults()[SearchResultIdx.Embeddings]).toBeUndefined();
    expect(current.getRawResults()[SearchResultIdx.AiSelected]).toBeUndefined();
    expect(f.pane.showAiResultsAction.enabled).toBe(false);
    expect(f.pane.aiResultsAvailable.value).toBe(false);
    expect(f.countEvents).toEqual(counts);
    expect(f.traces).toEqual([]);
  } finally { f.close(); }
});

for (const lifecycle of ['clearInput', 'dispose']) scenario(`原 ${lifecycle} 撤销在途 AI 搜索，迟到结果不重建或发布设置模型`, async () => {
  const f = await searchFixture();
  try {
    await f.query('make the editor calm');
    expect(f.requests).toHaveLength(1);
    const token = f.requests[0].token, counts = [...f.countEvents];
    f.pane[lifecycle]();
    const current = f.pane.searchResultModel;
    expect(token.isCancellationRequested).toBe(true);
    await f.release();
    expect(f.pane.searchResultModel).toBe(current);
    expect(f.pane.searchResultModel?.getRawResults()[SearchResultIdx.Embeddings]).toBeUndefined();
    expect(f.pane.searchResultModel?.getRawResults()[SearchResultIdx.AiSelected]).toBeUndefined();
    expect(f.pane.showAiResultsAction.enabled).toBe(false);
    expect(f.pane.aiResultsAvailable.value).toBe(false);
    expect(f.countEvents).toEqual(counts);
    expect(f.traces).toEqual([]);
  } finally { f.close(); }
});

scenario('来源层切换撤销在途 AI 搜索，并按新来源重跑当前查询', async () => {
  const f = await searchFixture();
  try {
    await f.query('make the editor calm');
    expect(f.requests).toHaveLength(1);
    const token = f.requests[0].token, current = f.pane.searchResultModel, counts = [...f.countEvents];
    f.pane.settingsTargetsWidget.settingsTarget = ConfigurationTarget.WORKSPACE;
    f.pane.onDidSettingsTargetChange(ConfigurationTarget.WORKSPACE);
    expect(token.isCancellationRequested).toBe(true);
    expect(f.pane.viewState.settingsTarget).toBe(ConfigurationTarget.WORKSPACE);
    expect(f.refreshes.at(-1)).toEqual([undefined, true, true]);
    await f.release();
    expect(f.pane.searchResultModel).toBe(current);
    expect(current.getRawResults()[SearchResultIdx.Embeddings]).toBeUndefined();
    expect(current.getRawResults()[SearchResultIdx.AiSelected]).toBeUndefined();
    expect(f.pane.showAiResultsAction.enabled).toBe(false);
    expect(f.countEvents).toEqual(counts);
    expect(f.traces).toEqual([]);
  } finally { f.close(); }
});

scenario('普通设置分组沿统一 showCategory 精确过滤，并把 context 分组交给管理视图', async () => {
  const groups = { context: { id: 'context' }, ui: { id: 'ui' } };
  const shown = [], source = { location: { gateway_id: 'gateway-A', workspace_id: 'workspace-A' } };
  const pane = new SettingsEditor2();
  Object.assign(pane, {
    targetSettingsContext: { target: source }, viewState: {}, settingsTreeModel: {}, currentSettingsModel: undefined,
    rootElement: { classList: { toggle() {}, add() {}, remove() {} } }, scopePrompt: {},
    settingsNavigation: {
      supportsSource: true, filter: { id: 'runtime' }, selectedNode: { id: 'runtime' }, selectedGroupNode: undefined,
      setCategory() {}, currentGroup: id => groups[id],
    },
    refreshTOCTree() {}, searchWidget: { getValue: () => '' },
    managementView: { active: false, hide() {}, show: (...args) => shown.push(args) },
    settingsTree: { scrollTop: 73, getHTMLElement: () => ({ style: {} }) }, entityContainer: { style: {} },
  });
  pane.showCategory('runtime', undefined, { settingsSection: 'context' });
  expect(pane.viewState.categoryFilter).toBe(groups.context);
  expect(pane.settingsTree.scrollTop).toBe(0);
  expect(shown.at(-1)[2]).toEqual({ settingsSection: 'context' });
  pane.showCategory('runtime', undefined, { settingsSection: 'ui' });
  expect(pane.viewState.categoryFilter).toBe(groups.ui);
  expect(shown.at(-1)[2]).toEqual({ settingsSection: 'ui' });
});

scenario('压缩策略目录只占用 context 的 Workspace 来源区域，离开后恢复原工具栏布局', async () => {
  const parsed = await source('src/settings/management/management.tsx', true);
  const { compactionCatalogTarget } = evaluate(parsed, ['compactionCatalogTarget'], { settingsSourceScope });
  const CompactionPolicyCatalog = Symbol('CompactionPolicyCatalog');
  const createElement = (type, props, ...children) => ({ type, props, children });
  const { SettingsManagementView } = evaluate(parsed, ['SettingsManagementView'], {
    Disposable, compactionCatalogTarget, settingsCategories, CompactionPolicyCatalog, createElement,
  }, ['headerHeight', 'render'], { jsx: ts.JsxEmit.React, jsxFactory: 'createElement' });
  const classes = new Set(), renders = [], visibility = [];
  let toolbarItems = 0;
  const element = {
    style: {}, offsetHeight: 164,
    classList: {
      toggle(name, enabled) { if (enabled) classes.add(name); else classes.delete(name); },
      contains: name => classes.has(name),
    },
  };
  const workspaceSource = { location: { gateway_id: 'gateway-A', gateway_connection_id: 'route-A',
    workspace_id: 'workspace-A', source_key: 'workspace' }, document: { layer: 'workspace' } };
  const view = new SettingsManagementView();
  Object.assign(view, {
    lifetime: { signal: { aborted: false } }, category: 'runtime', source: workspaceSource,
    request: { settingsSection: 'context' }, page: undefined, paneVisible: true,
    element, header: { style: {} }, body: { style: {} }, heading: { textContent: '', title: '' },
    toolbar: { getItemsLength: () => toolbarItems }, surface: { render: tree => renders.push(tree) },
    visible: active => visibility.push(active),
  });

  view.render();
  expect(renders.at(-1)).toMatchObject({ type: CompactionPolicyCatalog, props: { target: {
    gateway_id: 'gateway-A', gateway_connection_id: 'route-A', workspace_id: 'workspace-A',
  } } });
  expect(element.style.display).toBe('');
  expect(classes.has('is-inline')).toBe(true);
  expect(view.headerHeight).toBe(164);

  view.request = { settingsSection: 'ui' };
  view.render();
  expect(renders.at(-1)).toBeNull();
  expect(element.style.display).toBe('none');
  expect(classes.has('is-inline')).toBe(false);
  expect(view.headerHeight).toBe(0);

  view.request = { settingsSection: 'context' };
  view.source = { ...workspaceSource, document: { layer: 'inline' } };
  view.render();
  expect(element.style.display).toBe('none');
  view.source = { location: { gateway_id: 'gateway-A', source_key: 'gateway' }, document: { layer: 'user' } };
  view.render();
  expect(element.style.display).toBe('none');

  toolbarItems = 1;
  view.request = {};
  view.render();
  expect(element.style.display).toBe('');
  expect(view.header.style.display).toBe('');
  expect(view.body.style.display).toBe('none');
  expect(classes.has('is-inline')).toBe(false);
  expect(visibility.at(-1)).toBe(false);
  expect(view.headerHeight).toBe(164);
});


afterAll(async () => {
  await writeFile(join(run.artifactsDir, 'source-fingerprints.json'), `${JSON.stringify({ pinnedUpstreamCommit, fingerprints, registered, executed, passed }, null, 2)}\n`);
  await run.writeResult(!executed.length ? 'skipped' : executed.length === passed.length ? 'passed' : 'failed', {
    boundary: 'Integration 源码合同：执行固定上游 sourceTransform 后 AST 调用真实 SettingsEditor2Input、serializer、SourceSettings、SourceDefaults、Settings2EditorModel 及 SettingsEditor2 的 dirty/save/revert、pending writer 和 AI 搜索取消方法。文件文本模型、Pane DI/owner 及 AI 搜索 provider 是具名边界；不经过真实 Gateway、配置 HTTP 或浏览器。',
    registered, executed, passed, filtered: registered.filter(name => !executed.includes(name)),
  });
  await run.close();
});

test('设置目录晚到与同分类范围刷新不能覆盖用户已选管理页，显式命令仍可切换', async () => {
  const parsed = await source('src/settings/management/management.tsx', true);
  const { SettingsManagementView } = evaluate(parsed, ['SettingsManagementView'], {
    Disposable, isAppearanceSection, workspaceContext: { getSnapshot: () => ({ gatewayId: 'local' }) },
    pageCategory: { connections: 'connections', credentials: 'connections', appearance: 'client', channels: 'plugins', network: 'network', auxiliaryWindows: 'auxiliaryWindows' },
  }, ['show']);
  const view = new SettingsManagementView();
  const bound = { location: { gateway_id: 'local' } };
  const pages = [];
  Object.assign(view, { category: 'client', request: {}, updateActions() {}, render() { pages.push(this.page); } });
  const pane = new SettingsEditor2();
  Object.assign(pane, { managementView: view, targetSettingsContext: { target: bound }, viewState: {}, settingsTreeModel: {},
    settingsNavigation: { supportsSource: true, setCategory() {}, selectedNode: undefined }, refreshTOCTree() {},
    rootElement: { classList: { toggle() {}, add() {}, remove() {} } }, scopePrompt: {},
    settingsTree: { getHTMLElement: () => ({ style: {} }) }, entityContainer: { style: {} }, searchWidget: { getValue: () => '' } });
  pane.showCategory('connections', undefined, { managementPage: 'connections' });
  view.page = 'credentials'; // 用户已通过工具栏切页，随后目录初始化回调重绘同分类。
  view.dialog = 'external-device';
  pane.showCategory('connections');
  expect(pages.at(-1)).toBe('credentials');
  expect(view.dialog).toBe('external-device');
  view.show('connections', bound, { managementPage: 'connections' });
  expect(view.dialog).toBeUndefined();
  expect(pages.at(-1)).toBe('connections');
  view.page = undefined; // 用户切回普通配置，同分类的来源重绘不能重新打开连接管理。
  view.show('connections', bound);
  expect(pages.at(-1)).toBeUndefined();
  view.show('connections', { location: { gateway_id: 'local' } });
  expect(pages.at(-1)).toBeUndefined();
  view.show('client', undefined);
  view.show('connections', undefined);
  view.show('connections', bound); // 首次来源晚到时仍使用本地连接管理默认页。
  expect(pages.at(-1)).toBe('connections');
  view.show('runtime', bound, { settingsSection: 'context' });
  view.show('runtime', bound); // 目标目录晚到只重绘同一来源，不能卸载已选目录区域。
  expect(view.request.settingsSection).toBe('context');
  view.show('runtime', bound, { settingsSection: 'ui' });
  expect(view.request.settingsSection).toBe('ui');
  view.show('runtime', { location: { gateway_id: 'remote' } });
  expect(view.request.settingsSection).toBeUndefined();
});

scenario('凭据按用途隔离，换址须用户确认，绑定和解绑只更新原修订', async () => {
  const target = { gateway_id: 'gateway-A', gateway_connection_id: 'route-A' };
  const lifetime = { signal: new AbortController().signal, token: CancellationToken.None, check() {}, dispose() {} };
  const storage = { getObject: () => [], remove() {} };
  const item = { id: 'sec_' + '1'.repeat(32), name: '共享模型凭据', revision: 3,
    purpose: 'model', bindings: [modelBinding], updated_at: 'updated' };
  const proxy = { ...item, id: 'sec_' + '2'.repeat(32), name: '代理口令', purpose: 'proxy', bindings: [] };
  const next = { ...modelBinding, target: 'https://new.example/v1' };
  const writes = [];
  const { chooseCredential, manageSecrets } = evaluate(await source('src/settings/secrets.ts', true), secretFunctions, {
    StorageScope: { WORKSPACE: 1 }, listManagementTargets: async () => [target], managementTargetDisplayName: () => '测试',
    createManagementTargetLifecycle: () => lifetime,
    SecretsClient: class {
      async list() { return { items: [item, proxy] }; }
      async update(id, change) {
        writes.push({ id, change });
        item.bindings = change.replace_bindings.items;
        item.revision++;
        return this.list();
      }
    },
  });
  await chooseCredential(target, { async pick(items) {
    expect(items.filter(entry => entry.action.startsWith('secret:')).map(entry => entry.action)).toEqual(['secret:' + proxy.id]);
    expect(items.map(entry => entry.action)).not.toContain('environment');
  } }, lifetime, storage, { purpose: 'proxy', username: 'team', target: 'https://proxy.example' });
  for (const accept of [false, true]) {
    let step = 0;
    const ref = await chooseCredential(target, { async pick(items) {
      expect(JSON.stringify(items)).not.toContain(proxy.name);
      if (++step === 1) {
        expect(items.map(entry => entry.action)).toEqual(['secret:' + item.id, 'create', 'environment', 'none']);
        return items.find(option => option.action === 'secret:' + item.id);
      }
      expect(items[0].detail).toContain(next.target);
      return accept ? items[0] : undefined;
    } }, lifetime, storage, next);
    expect(step).toBe(2);
    expect(ref).toBe(accept ? 'secret:' + item.id : undefined);
    expect(writes).toHaveLength(accept ? 1 : 0);
  }
  expect(writes[0]).toEqual({ id: item.id, change: { expected_revision: 3, name: item.name,
    replace_bindings: { items: [modelBinding, next] } } });
  await manageSecrets(target, { async pick(items) { return items.find(entry => entry.binding === next); } },
    { async confirm({ detail }) { expect(detail).toContain(next.target); return { confirmed: true }; } }, storage, item.id);
  expect(writes[1]).toEqual({ id: item.id, change: { expected_revision: 4, name: item.name,
    replace_bindings: { items: [modelBinding] } } });
});

test('设置快速导航的动态分类说明在两种语言中均可加载', async () => {
  for (const locale of ['en', 'zh-cn']) {
    const catalog = JSON.parse(await readFile(`src/clients/shared/core/i18n/messages/${locale}.json`, 'utf8'));
    for (const { id } of settingsCategories) expect(catalog[`settings.index.${id}`]).toBeTruthy();
  }
});
