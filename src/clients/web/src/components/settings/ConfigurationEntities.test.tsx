import React from 'react';
import { expect, mock, test } from 'bun:test';
import { renderToStaticMarkup } from 'react-dom/server';
import { act, create } from 'react-test-renderer';
import { readFileSync } from 'node:fs';
import { parse } from 'jsonc-parser';
import { t } from '../../../../shared/core/i18n/index.js';
import { ConfigSourceDocumentDTO, ConfigSourcePreflightDTO } from '@backyard/protocol/json/workspace/v2/public';
import { ConfigurationEntities } from './ConfigurationEntities';
import { localProfilePath } from './configurationDefinition';
import { ConfigurationProxyFields } from './ConfigurationProxyFields.js';
import { SearchDropdownField, type SearchDropdownChoice } from '../overlays/SearchDropdownField.js';
import { ModelOptionFields, ModelRequestParameterFields } from './ModelOptionFields.js';
import { installGatewayFetch, restoreGatewayTestEnvironment, TEST_GATEWAY_WORKSPACE_REQUEST_TARGET } from '../../tests/fixtures/session/gatewayEnvironment.js';

function sourceDocument(): ConfigSourceDocumentDTO {
  const document = ConfigSourceDocumentDTO.fromPartial({ gateway_id: 'gateway-a', workspace_id: 'workspace-a', source_key: 'workspace', layer: 'workspace', writable: true,
    jsonc: '{}', file_presence: 'present', json_schema: parse(readFileSync('configs/workspace_schema.jsonc', 'utf8')),
    effective: {}, source_effective: {},
    layers: [
      { source_key: 'user', layer: 'user', precedence: 1, writable: true, payload: {
        llm: { providers: { team: { config_ref: '#/profiles/provider', models: {
          main: { model: 'upstream-main', config_ref: '#/profiles/main' }, alternate: { model: 'upstream-alternate', config_ref: '#/profiles/alternate' } } },
          other: { config_ref: '#/profiles/other', models: {} } } },
      } },
      { source_key: 'workspace', layer: 'workspace', precedence: 2, writable: true, payload: {} },
      { source_key: 'runtime', layer: 'runtime_override', precedence: 3, writable: false, payload: {} },
    ] });
  document.source_inherited = document.layers[0].payload;
  document.source_inherited_origins = [
    { path: '/llm/providers/team', source_key: 'user', shadowed_sources: [] },
    { path: '/llm/providers/other', source_key: 'user', shadowed_sources: [] },
  ];
  for (const layer of document.layers) layer.payload = { config_version: 4, settings: { workspace: layer.payload } };
  return document;
}
const draft = (workspace: Record<string, unknown>, profiles: Record<string, unknown> = {}) => ({ config_version: 4, settings: { workspace }, profiles });
const profile = (options: Record<string, unknown>) => ({ extends: 'context:workspace', settings: { model_options: options } });
const providerDraft = (options: Record<string, unknown> = {}, modelOptions: Record<string, unknown> = {}) => draft({ llm: { providers: { team: {
  config_ref: '#/profiles/provider', models: { main: { model: 'my-model', config_ref: '#/profiles/main' } },
} } } }, { provider: profile(options), main: profile(modelOptions) });
const callbacks = { onSelect() {}, onEdit() {}, onOpenSource() {}, isNodeReady: () => true, async onPrepareOptions() {} };
const flush = () => new Promise<void>(resolve => setTimeout(resolve, 0));

test('重复输出参数保留原始键并可逐项恢复继承', () => {
  const onEdit = mock(() => {});
  const view = create(<ModelRequestParameterFields schema={{
    'x-key-aliases': { max_tokens: 'max_output_tokens' },
    'x-protocol-key-aliases': { responses: { max_completion_tokens: 'max_output_tokens' } },
  }} protocol="responses" local={{ max_output_tokens: 8, max_completion_tokens: 16 }}
    inherited={{ max_output_tokens: 32 }} disabled={false} onEdit={onEdit} />);
  const duplicate = view.root.findByProps({ 'data-parameter': 'max_completion_tokens' });
  expect(view.root.findByProps({ role: 'alert' }).children.join('')).toBe(t('configuration.options.parameterAliasConflict'));
  expect(duplicate.findByType('input').props.defaultValue).toBe('16');
  const restore = duplicate.findAllByType('button').find(button => button.children.includes(t('configuration.entities.restoreField')));
  expect(restore).toBeDefined();
  act(() => restore!.props.onClick());
  expect(onEdit).toHaveBeenCalledWith('max_completion_tokens', undefined);
});

test('来源、节点准备及实际目录请求的失败均显示安全短摘要，不改原原因', async () => {
  const reason = `配置读取失败 Authorization: Bearer model-form-secret\n${'完整诊断'.repeat(100)}`;
  const original = new Error(reason);
  const document = sourceDocument();
  let view: ReturnType<typeof create> | undefined;
  const check = () => {
    const alerts = view!.root.findAllByProps({ role: 'alert' });
    expect(alerts.length).toBeGreaterThan(0);
    for (const alert of alerts) {
      const visible = alert.children.join('');
      expect(visible).toContain('配置读取失败');
      expect(Array.from(visible).length).toBeLessThanOrEqual(160);
      expect(visible).not.toContain('model-form-secret');
      expect(visible).not.toContain('\n');
    }
  };
  try {
    await act(async () => {
      view = create(<ConfigurationEntities selectedId="team" selectedModelId="main"
        draft={providerDraft()} document={document} {...callbacks} error={reason} />);
      await flush();
    });
    check();
    await act(async () => {
      view!.update(<ConfigurationEntities selectedId="team" selectedModelId="main"
        draft={providerDraft()} document={document} {...callbacks} isNodeReady={() => false}
        onPrepareOptions={async () => { throw original; }} />);
      await flush();
    });
    check();
    installGatewayFetch(({ path }) => path.startsWith('/api/v1/config/llm/')
      ? Response.json({ detail: { message: reason } }, { status: 503, headers: { 'X-Request-ID': 'req_catalog_failure' } }) : undefined);
    await act(async () => {
      view!.update(<ConfigurationEntities selectedId="team" selectedModelId="main"
        draft={providerDraft({ custom_llm_provider: 'openai' })} document={document} {...callbacks}
        catalogTarget={TEST_GATEWAY_WORKSPACE_REQUEST_TARGET} catalogSignal={new AbortController().signal} />);
      await flush(); await flush();
    });
    check();
    expect(original.message).toBe(reason);
  } finally {
    act(() => view?.unmount());
    restoreGatewayTestEnvironment();
  }
});

test('节点归属未准备时禁用参数但允许修正引用，同文本版本的来源更新仍重新准备', async () => {
  const document = sourceDocument(), prepare = mock(async () => {});
  const props = { ...callbacks, isNodeReady: () => false, onPrepareOptions: prepare };
  let view: ReturnType<typeof create>;
  await act(async () => {
    view = create(<ConfigurationEntities selectedId="team" selectedModelId="main" draftVersion={7} submissionPending={false}
      draft={providerDraft({ endpoint: 'https://example.com/v1' })} document={document} {...props} onEditOptions={() => {}} />);
    await flush();
  });
  expect(prepare.mock.calls).toHaveLength(1);
  expect(view!.root.findAllByProps({ 'data-search-key': 'model_options.endpoint' })[0].findByType('input').props.disabled).toBe(true);
  expect(view!.root.findAllByProps({ 'data-search-key': 'config_ref' })[0].findByType('input').props.disabled).toBe(false);
  const update = (source: ConfigSourceDocumentDTO, submissionPending = false) => act(async () => {
    view!.update(<ConfigurationEntities selectedId="team" selectedModelId="main" draftVersion={7}
      draft={providerDraft({ endpoint: 'https://example.com/v1' })} document={source} {...props}
      submissionPending={submissionPending} onEditOptions={() => {}} />);
    await flush();
  });
  await update({ ...document });
  expect(prepare.mock.calls).toHaveLength(2);
  const saved = { ...document };
  await update(saved, true);
  expect(prepare.mock.calls).toHaveLength(2);
  await update(saved);
  expect(prepare.mock.calls).toHaveLength(3);
  view!.unmount();
});

test('继承 Provider 跳转使用后端父链归属，不按来源列表顺序猜测', () => {
  const document = sourceDocument();
  document.layers = [];
  document.source_inherited_origins = document.source_inherited_origins.map(origin =>
    origin.path === '/llm/providers/team' ? { ...origin, source_key: 'inline' } : origin);
  const open = mock();
  const view = create(<ConfigurationEntities selectedId="team" draft={draft({})}
    document={document} {...callbacks} onOpenSource={open} />);
  view.root.findAllByType('button').find(button => button.children.includes(t('configuration.entities.editOwningSource')))!.props.onClick();
  expect(open.mock.calls).toEqual([['inline']]);
  view.unmount();
});

test('显式打开已移除的 Provider 不得误展示第一条定义', () => {
  const html = renderToStaticMarkup(<ConfigurationEntities selectedId="removed" document={sourceDocument()}
    draft={providerDraft()} {...callbacks} />);
  expect(html).toContain(t('configuration.entities.definitionChanged', 'removed'));
  expect(html).not.toContain('class="configuration-definition-heading"');
});

test('节点本地端点没有预检继承值时不提供虚假重置，身份与选项分开编辑', () => {
  const onEdit = mock(), onEditOptions = mock();
  const view = create(<ConfigurationEntities selectedId="team" selectedModelId="main"
    draft={providerDraft({ endpoint: 'https://example.com/v1' })} document={sourceDocument()} {...callbacks} onEdit={onEdit} onEditOptions={onEditOptions} />);
  const endpoint = view.root.findAllByProps({ 'data-search-key': 'model_options.endpoint' })[0];
  expect(endpoint.findByType('input').props.value).toBe('https://example.com/v1');
  expect(endpoint.findAllByType('button')).toHaveLength(0);
  endpoint.findByType('input').props.onChange({ target: { value: 'https://changed.example/v1' } });
  expect(onEditOptions.mock.calls).toEqual([[{ provider_id: 'team' }, ['model_options', 'endpoint'], 'https://changed.example/v1']]);
  const reference = view.root.findAllByProps({ 'data-search-key': 'config_ref' })[0];
  reference.findByType('input').props.onChange({ target: { value: '#/profiles/other' } });
  expect(onEdit.mock.calls).toEqual([['team', ['config_ref'], '#/profiles/other']]);
  expect(view.root.findByProps({ className: 'configuration-model-overrides' }).props.open).not.toBe(true);
  view.unmount();
});

test('无父模型根不提供代理继承，子模型仍可恢复自己的覆盖', () => {
  const base = providerDraft();
  const source = { ...base, profiles: { ...base.profiles, main: { settings: { network: { proxy: { mode: 'direct' } } } } } };
  const view = create(<ConfigurationEntities selectedId="team" selectedModelId="main"
    draft={source} document={sourceDocument()} {...callbacks} onEditOptions={() => {}} />);
  const proxies = view.root.findAllByType(ConfigurationProxyFields);
  expect(proxies[0].props.allowInherit).toBe(true);
  expect(proxies[1].props.allowInherit).toBe(false);
  expect(proxies[1].findAllByType('option').map(option => option.props.value)).not.toContain('');
  view.unmount();
});

test('稳定键列表保留继承模型，局部覆盖不会整体替换目录', () => {
  const html = renderToStaticMarkup(<ConfigurationEntities selectedId="team" selectedModelId="alternate"
    draft={draft({ llm: { providers: { team: { models: { main: { name: '本层名称' } } } } } })} document={sourceDocument()} {...callbacks} />);
  expect(html).toContain('data-model-id="alternate"'); expect(html).toContain('placeholder="upstream-alternate"');
  expect(html).toContain('<strong>本层名称</strong>'); expect(html).toContain(`<strong>${t('configuration.modelPicker.unnamedProvider')}</strong>`);
  expect(html).not.toContain('<strong>other</strong>');
});

test('Tab 只采纳空字段的有效建议，不截获反向导航、手填和只读输入', () => {
  const onEditOptions = mock();
  const url = 'https://inherited.example/v1';
  const document = sourceDocument(), draft = providerDraft();
  const render = (writable: boolean, isNodeReady = () => true) =>
    <ConfigurationEntities selectedId="team" selectedModelId="main" draft={draft} document={{ ...document, writable }}
      {...callbacks} isNodeReady={isNodeReady} onEditOptions={onEditOptions} readPreparedConnection={() => ({ endpoint: url })} />;
  const view = create(render(true));
  const endpoint = () => view.root.findAllByProps({ 'data-search-key': 'model_options.endpoint' })[0].findByType('input');
  const event = { key: 'Tab', currentTarget: { value: '' }, nativeEvent: { isComposing: false }, preventDefault: mock() };
  expect(endpoint().props.placeholder).toBe(url);
  endpoint().props.onKeyDown({ ...event, shiftKey: true });
  endpoint().props.onKeyDown({ ...event, nativeEvent: { isComposing: true } });
  endpoint().props.onKeyDown({ ...event, currentTarget: { value: 'https://manual.example' } });
  expect(event.preventDefault).not.toHaveBeenCalled();
  expect(onEditOptions).not.toHaveBeenCalled();
  endpoint().props.onKeyDown(event);
  expect(event.preventDefault).toHaveBeenCalledTimes(1);
  expect(onEditOptions.mock.calls).toEqual([[{ provider_id: 'team' }, ['model_options', 'endpoint'], url]]);
  view.update(render(false));
  endpoint().props.onKeyDown(event);
  view.update(render(true, () => false));
  endpoint().props.onKeyDown(event);
  expect(event.preventDefault).toHaveBeenCalledTimes(1);
  expect(onEditOptions).toHaveBeenCalledTimes(1);
  view.unmount();
});

test('Tab 补全继承的 JSON 供继续编辑，应用后才提交字段', () => {
  const onEdit = mock(), inherited = { reasoning_content: true };
  const view = create(<ModelOptionFields schema={{}} scope="model" disabled={false} onEdit={onEdit}
    read={() => undefined} inherited={path => path.at(-1) === 'supports_reasoning' ? inherited : undefined} />);
  const input = view.root.findByProps({ 'aria-label': t('configuration.options.reasoning') });
  const element = { value: '', setCustomValidity: mock() };
  const preventDefault = mock();
  input.props.onKeyDown({ key: 'Tab', currentTarget: element, nativeEvent: { isComposing: false }, preventDefault });
  expect(preventDefault).toHaveBeenCalledTimes(1);
  expect(JSON.parse(element.value)).toEqual(inherited);
  expect(onEdit).not.toHaveBeenCalled();
  element.value = '{"reasoning_content": false}';
  view.root.findAllByType('form').find(form => form.findAllByProps({ 'aria-label': t('configuration.options.reasoning') }).length)!.props.onSubmit({ preventDefault, currentTarget: { elements: { namedItem: () => element } } });
  expect(onEdit.mock.calls).toEqual([[['api_mode', 'supports_reasoning'], { reasoning_content: false }]]);
  view.unmount();
});

test('思考强度以单一语义键写入请求参数，原始参数列表不重复展示', () => {
  const onEdit = mock();
  const parameterSchema = { properties: { reasoning_effort: { enum: [null, 'none', 'low', 'medium', 'high', 'xhigh', 'max'] } } };
  const view = create(<ModelOptionFields schema={{}} parameterSchema={parameterSchema} scope="model" disabled={false} onEdit={onEdit}
    read={path => path.join('.') === 'request_options.parameters' ? { reasoning_effort: 'high' } : undefined}
    inherited={() => undefined} />);
  const select = view.root.findByType(SearchDropdownField);
  expect(select.props.selected).toBe('high');
  for (const id of ['xhigh', ':omit', '']) {
    const item = [...select.props.fixed, ...select.props.items].find((item: SearchDropdownChoice) => item.id === id);
    expect(item).toBeDefined();
    select.props.onSelect(item);
  }
  expect(onEdit.mock.calls).toEqual([
    [['request_options', 'parameters', 'reasoning_effort'], 'xhigh'],
    [['request_options', 'parameters', 'reasoning_effort'], null],
    [['request_options', 'parameters', 'reasoning_effort'], undefined],
  ]);
  // 原始参数编辑器不再重复提供同名输入，只有这一个下拉控件。
  expect(view.root.findAllByProps({ 'aria-label': t('configuration.options.reasoningEffort') })).toHaveLength(1);
  view.unmount();
});

test('OAuth节点不误报缺少API密钥，显式预检后重置仅移除本地端点', async () => {
  const onEditOptions = mock(), onSetSecret = mock();
  const receipt = ConfigSourcePreflightDTO.fromPartial({ provider_options: { provider_id: 'team', inherited_settings: { model_options: { endpoint: 'https://inherited.example/v1' } } } });
  const view = create(<ConfigurationEntities selectedId="team" draftVersion={1}
    draft={providerDraft({ endpoint: 'https://chatgpt.com/backend-api/codex', auth: { type: 'oauth', method: 'chatgpt' } })}
    document={sourceDocument()} {...callbacks} onEditOptions={onEditOptions} onSetSecret={onSetSecret} onInspectModel={async () => receipt} />);
  const credential = view.root.findAllByProps({ className: 'configuration-credential' })[0];
  expect(credential.findByType('h4').children).toEqual([t('configuration.entities.authentication')]);
  expect(credential.findByType('p').children).toEqual([t('configuration.catalog.codexAuthFile')]); expect(credential.findAllByType('button')).toHaveLength(0);
  await act(async () => { view.root.findAllByProps({ className: 'configuration-model-inspection' })[0].findAllByType('button')[0].props.onClick(); await flush(); });
  const endpoint = view.root.findAllByProps({ 'data-search-key': 'model_options.endpoint' })[0];
  endpoint.findByType('button').props.onClick();
  expect(onEditOptions.mock.calls).toEqual([[{ provider_id: 'team' }, ['model_options', 'endpoint'], undefined]]);
  view.unmount();
});

test('当前来源的模型可从详情移除，继承模型不能在此删除', () => {
  const onShowActions = mock(), onRemoveModel = mock();
  const view = create(<ConfigurationEntities selectedId="team" selectedModelId="main"
    draft={providerDraft()} document={sourceDocument()} {...callbacks} onShowActions={onShowActions} onRemoveModel={onRemoveModel} />);
  const anchor = {} as HTMLElement;
  view.root.findByProps({ 'aria-label': t('configuration.entities.definitionActions', 'my-model') }).props.onClick({ currentTarget: anchor });
  view.root.findByProps({ 'aria-label': t('configuration.entities.modelActions', 'my-model') }).props.onClick({ currentTarget: anchor });
  expect(onShowActions.mock.calls).toEqual([['team', undefined, anchor], ['team', 'main', anchor]]);
  const remove = () => view.root.findAllByType('button').filter(button => button.children.includes(t('configuration.entities.removeModel')));
  expect(remove()).toHaveLength(1);
  remove()[0].props.onClick();
  expect(onRemoveModel.mock.calls).toEqual([['team', 'main']]);
  view.update(<ConfigurationEntities selectedId="team" selectedModelId="alternate"
    draft={providerDraft()} document={sourceDocument()} {...callbacks} onRemoveModel={onRemoveModel} />);
  expect(remove()).toHaveLength(0);
  view.unmount();
});

test('编辑继承模型写入精确身份，凭据操作沿相同目标', () => {
  const onEdit = mock(), onSetSecret = mock();
  const view = create(<ConfigurationEntities selectedId="team" selectedModelId="alternate"
    draft={draft({})} document={sourceDocument()} {...callbacks} onEdit={onEdit} onSetSecret={onSetSecret} />);
  const input = view.root.findAllByType('input').find(input => input.props.value === 'upstream-alternate')!;
  expect(input.props.disabled).toBe(false); input.props.onChange({ target: { value: 'changed-upstream' } });
  expect(onEdit.mock.calls).toEqual([['team', ['models', 'alternate', 'model'], 'changed-upstream']]);
  view.root.findByProps({ 'data-model-id': 'alternate' }).findAllByType('button').find(button => button.children.includes(t('configuration.entities.setSecret')))!.props.onClick();
  expect(onSetSecret.mock.calls).toEqual([['team', 'alternate', '']]); view.unmount();
});

test('协议切换替换本地reasoning整块，恢复继承保留streaming覆盖', () => {
  const onEditOptions = mock();
  const view = create(<ConfigurationEntities selectedId="team" draft={providerDraft({ api_mode: {
    protocol: 'responses', streaming: false, model_info: { supports_reasoning: true, supports_vision: true },
    supports_reasoning: { reasoning_items: { summary: true } },
  } })} document={sourceDocument()} {...callbacks} onEditOptions={onEditOptions} />);
  const protocol = view.root.findAllByType('select').find(select => select.props.value === 'responses')!;
  protocol.props.onChange({ target: { value: 'anthropic_messages' } }); protocol.props.onChange({ target: { value: '' } });
  expect(onEditOptions.mock.calls).toEqual([
    [{ provider_id: 'team' }, ['model_options', 'api_mode'], { protocol: 'anthropic_messages', streaming: false, model_info: { supports_vision: true }, supports_reasoning: {} }],
    [{ provider_id: 'team' }, ['model_options', 'api_mode'], { streaming: false, model_info: { supports_vision: true } }],
  ]); view.unmount();
});

test('服务清除密钥保留无认证配置，模型重置仅移除自身字段且只读禁用', () => {
  const onEditOptions = mock();
  const render = (writable: boolean) => <ConfigurationEntities selectedId="team" selectedModelId="main"
    draft={providerDraft({ api_key: 'secret:sec_' + '1'.repeat(32) }, { api_key: '' })} document={{ ...sourceDocument(), writable }} {...callbacks} onEditOptions={onEditOptions} />;
  const view = create(render(true)); const credentials = view.root.findAllByProps({ className: 'configuration-credential' });
  expect(credentials.map(section => section.props['data-credential-scope'])).toEqual(['provider', 'model']);
  expect(credentials[1].findByType('p').children).toEqual([t('configuration.entities.noAuthentication')]);
  for (const section of credentials) section.findByType('button').props.onClick();
  expect(onEditOptions.mock.calls).toEqual([
    [{ provider_id: 'team' }, ['model_options', 'api_key'], ''],
    [{ provider_id: 'team', model_id: 'main' }, ['model_options', 'api_key'], undefined],
  ]);
  view.update(render(false)); expect(view.root.findAllByProps({ className: 'configuration-credential' }).every(section => section.findByType('button').props.disabled)).toBe(true); view.unmount();
});

test('继承的同名fragment不能劫持本地profile，凭据仅使用后端预检结果', async () => {
  const inspect = mock(async () => ConfigSourcePreflightDTO.fromPartial({ provider_options: { provider_id: 'team',
    options: { api_key: '${INHERITED_KEY}' } } }));
  const view = create(<ConfigurationEntities selectedId="team" draftVersion={1}
    draft={draft({}, { provider: profile({ api_key: 'wrong-local-value' }) })} document={sourceDocument()} {...callbacks} onInspectModel={inspect} />);
  expect(inspect).not.toHaveBeenCalled(); expect(JSON.stringify(view.toJSON())).not.toContain('wrong-local-value');
  await act(async () => { view.root.findAllByProps({ className: 'configuration-model-inspection' })[0].findAllByType('button')[0].props.onClick(); await flush(); });
  const credential = view.root.findAllByProps({ className: 'configuration-credential' })[0];
  expect(credential.findByType('p').children).toEqual([t('configuration.credentials.environment', 'INHERITED_KEY')]);
  expect(credential.findAllByType('button')).toHaveLength(0); view.unmount();
  expect(localProfilePath('#/profiles/a~1b')).toEqual(['profiles', 'a/b']);
  expect(localProfilePath('user:workspace#/profiles/provider')).toBeUndefined();
});

test('能力容量不变成输出限制，参数null/0/删除与reasoning整块保持区别', () => {
  const onEditOptions = mock();
  const view = create(<ConfigurationEntities selectedId="team" selectedModelId="main" draft={providerDraft({}, { request_options: { parameters: { temperature: null } } })}
    document={sourceDocument()} {...callbacks} onEditOptions={onEditOptions} />);
  const provider = view.root.findAllByProps({ className: 'configuration-model-options' })[0];
  provider.findAllByType('label').find(label => label.children.includes(t('configuration.capability.supports_function_calling')))!.findByType('select').props.onChange({ target: { value: 'false' } });
  const capacity = provider.findByProps({ 'data-search-key': 'api_mode.model_info.max_input_tokens' }).findByType('input');
  expect(capacity.props.inputMode).toBe('numeric');
  const input = { value: '128000', selectionStart: 6, selectionEnd: 6, setCustomValidity: mock(), reportValidity: mock(), setSelectionRange: mock() };
  capacity.props.onChange({ currentTarget: input }); expect(input.value).toBe('128,000'); expect(input.setSelectionRange).toHaveBeenLastCalledWith(7, 7);
  const model = view.root.findByProps({ 'data-model-id': 'main' }), parameter = model.findByProps({ 'data-parameter': 'temperature' });
  expect(parameter.findAllByType('small').flatMap(node => node.children)).toContain(t('configuration.options.omitted'));
  parameter.findAllByType('button').find(button => button.children.includes(t('configuration.options.clear')))!.props.onClick();
  parameter.findAllByType('button').find(button => button.children.includes(t('configuration.options.omit')))!.props.onClick();
  const value = { value: '0', setCustomValidity: mock(), reportValidity: mock() };
  parameter.findByType('form').props.onSubmit({ preventDefault() {}, currentTarget: { elements: { namedItem: () => value } } });
  model.findByProps({ className: 'configuration-model-options' }).findAllByType('button').find(button => button.children.includes(t('configuration.options.emptyReasoning')))!.props.onClick();
  expect(onEditOptions.mock.calls).toEqual([
    [{ provider_id: 'team' }, ['model_options', 'api_mode', 'model_info', 'supports_function_calling'], false],
    [{ provider_id: 'team' }, ['model_options', 'api_mode', 'model_info', 'max_input_tokens'], 128000],
    [{ provider_id: 'team', model_id: 'main' }, ['model_options', 'request_options', 'parameters', 'temperature'], undefined],
    [{ provider_id: 'team', model_id: 'main' }, ['model_options', 'request_options', 'parameters', 'temperature'], null],
    [{ provider_id: 'team', model_id: 'main' }, ['model_options', 'request_options', 'parameters', 'temperature'], 0],
    [{ provider_id: 'team', model_id: 'main' }, ['model_options', 'api_mode', 'supports_reasoning'], {}],
  ]); expect(value.reportValidity).not.toHaveBeenCalled(); view.unmount();
});

test('总上下文窗口独立显示和编辑，非法整数不写入且清空恢复继承', () => {
  const onEditOptions = mock();
  const view = create(<ConfigurationEntities selectedId="team" selectedModelId="main"
    draft={providerDraft({ api_mode: { model_info: { max_input_tokens: 128000, context_window: 200000 } } },
      { api_mode: { model_info: { context_window: 160000 } } })}
    document={sourceDocument()} {...callbacks} onEditOptions={onEditOptions} />);
  const provider = view.root.findAllByProps({ className: 'configuration-model-options' })[0];
  expect(provider.findByProps({ 'data-search-key': 'api_mode.model_info.max_input_tokens' }).findByType('input').props.value).toBe('128,000');
  const field = provider.findByProps({ 'data-search-key': 'api_mode.model_info.context_window' });
  expect(field.findByType('label').children).toContain(t('configuration.capability.context_window'));
  expect(field.findByType('input').props.value).toBe('200,000');
  const model = view.root.findByProps({ 'data-model-id': 'main' });
  const capacity = model.findByProps({ 'data-search-key': 'api_mode.model_info.context_window' }).findByType('input');
  expect(capacity.props.value).toBe('160,000');
  const input = { value: '256000', selectionStart: 6, selectionEnd: 6, setCustomValidity: mock(), reportValidity: mock(), setSelectionRange: mock() };
  capacity.props.onChange({ currentTarget: input });
  expect(input.value).toBe('256,000');
  for (const invalid of ['0', '-1', '1.5', '9007199254740992']) {
    input.value = invalid; capacity.props.onChange({ currentTarget: input });
  }
  expect(input.reportValidity).toHaveBeenCalledTimes(4);
  input.value = ''; capacity.props.onChange({ currentTarget: input });
  expect(onEditOptions.mock.calls).toEqual([
    [{ provider_id: 'team', model_id: 'main' }, ['model_options', 'api_mode', 'model_info', 'context_window'], 256000],
    [{ provider_id: 'team', model_id: 'main' }, ['model_options', 'api_mode', 'model_info', 'context_window'], undefined],
  ]);
  view.unmount();
});
