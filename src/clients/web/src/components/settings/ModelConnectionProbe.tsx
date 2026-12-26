import DiagnosticDetails from '../feedback/DiagnosticDetails.js';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import ModelReferencePicker from './ModelReferencePicker.js';
import AnchoredOverlay from '../overlays/AnchoredOverlay.js';
import TooltipButton from '../overlays/TooltipButton.js';
import { modelMetadataDetails } from './modelMetadata.js';
import { errorDiagnostic, errorSummary } from '../../utils/errorMessage.js';
import { failureSummary } from '../../../../shared/core/failurePresentation.js';
import { discoverLlmModels, getConfigSourceDocument, testLlmModel } from '../../api/configSources.js';
import { observeSecretMetadata, SecretsClient } from '../../api/secrets.js';
import type { GatewaySecretsDTO } from '@backyard/protocol/json/gateway/v2/secrets';
import TestHistory from './TestHistory.js';
import { workspaceRequestKey, type GatewayWorkspaceRequestTarget } from '../../api/workspaceIdentity.js';
import { ConfigSourceBaselineDTO, type ConfigSourceDocumentDTO, type LlmDiscoverRequest, type LlmDiscoverResultDTO,
  type LlmDiscoveredModelDTO, type LlmProbeObservationDTO, type LlmTestResultDTO, type LlmTestStartDTO } from '@backyard/protocol/json/workspace/v2/public';

export interface ModelProbeEditor {
  target: GatewayWorkspaceRequestTarget;
  jsonc: string;
  version: number;
  dirty: boolean;
  signal: AbortSignal;
  connectionCommit: number;
  autoDiscover: boolean;
  onAutoDiscover: (enabled: boolean) => void;
}

export interface ModelProbeContent {
  addModel: ReactNode;
  renderModels: (testAction: ReactNode) => ReactNode;
  upstreamDiscovery?: boolean;
}

interface TestObservation {
  modelId: string;
  mode: 'configured' | 'stream' | 'complete';
  placement: 'model' | 'diagnostics';
  status: 'running' | 'passed' | 'failed' | 'cancelled';
  version: number;
  preview: string;
  start?: LlmTestStartDTO;
  result?: LlmTestResultDTO;
  error?: unknown;
}

type TestAction = 'model' | 'selected' | 'stream' | 'complete' | 'both';

function ProbeAction({ label, stopLabel, active, disabled, onStart, onStop }: {
  label: string; stopLabel: string; active: boolean; disabled?: boolean;
  onStart: () => void; onStop: () => void;
}) {
  const pressedActive = useRef<boolean>();
  return <button type="button" className="configuration-probe-action" aria-label={active ? stopLabel : label}
    disabled={!active && disabled} onPointerDown={() => { pressedActive.current = active; }}
    onClick={event => {
      // 离开连接表单可能在本次按下和点击之间启动自动获取，不能把这次点击变成停止。
      const pressed = pressedActive.current;
      pressedActive.current = undefined;
      if (event.detail && pressed !== undefined && pressed !== active) return;
      if (active) onStop();
      else onStart();
    }}>
    <span aria-hidden="true" data-visible={!active}>{label}</span>
    <span aria-hidden="true" data-visible={active}>{stopLabel}</span>
  </button>;
}

const testStatusIcons: Record<TestObservation['status'], string> = {
  running: 'loading codicon-modifier-spin', passed: 'check', failed: 'error', cancelled: 'circle-slash',
};

function ModelTestFeedback({ status, summary, children }: {
  status?: TestObservation['status']; summary?: string; children: ReactNode;
}) {
  const anchor = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  if (!summary || !status) return <span role="status" />;
  return <span className="configuration-test-feedback" role="status">
    <TooltipButton ref={anchor} type="button" className="configuration-test-summary" data-status={status}
      aria-label={summary} tooltip={open ? undefined : summary} aria-haspopup="dialog" aria-expanded={open}
      onClick={() => setOpen(!open)}>
      <span>{summary}</span><span className={`codicon codicon-${testStatusIcons[status]}`} aria-hidden="true" />
    </TooltipButton>
    <AnchoredOverlay open={open} anchorRef={anchor} placement="bottom-end" offset={4} manageFocus onClose={() => setOpen(false)}>
      <section className="configuration-test-popover" role="dialog" aria-label={t('configuration.probe.quickTest')}>
        <div className="configuration-test-popover-heading">
          <strong>{summary}</strong>
          <button type="button" className="configuration-actions-button" aria-label={t('dialogs.close')}
            onClick={() => { setOpen(false); anchor.current?.focus(); }}>
            <span className="codicon codicon-close" aria-hidden="true" />
          </button>
        </div>
        {children}
      </section>
    </AnchoredOverlay>
  </span>;
}

function baselineKey(document: ConfigSourceDocumentDTO | LlmProbeObservationDTO): string {
  return JSON.stringify(Object.entries(document.source_baseline).sort(([a], [b]) => a.localeCompare(b))
    .map(([key, value]) => [key, ConfigSourceBaselineDTO.toJSON(ConfigSourceBaselineDTO.fromJSON(value))]));
}

/** 只保留本表单的临时观察；配置修改仍交回同一个来源文本模型。 */
export function ModelConnectionProbe({ providerId, providerName, models, selectedModelId, document, editor, onImport, onApplyMode, canApplyMode, onOpenSource, content }: {
  providerId: string; providerName: string; models: { id: string; name: string; model: string }[]; selectedModelId?: string;
  document: ConfigSourceDocumentDTO; editor: ModelProbeEditor;
  onImport: (models: LlmDiscoveredModelDTO[], version: number) => void;
  onApplyMode: (modelId: string, streaming: boolean) => void;
  canApplyMode: (modelId: string) => boolean;
  onOpenSource?: () => void;
  content: ModelProbeContent;
}) {
  const [observedDocument, setObservedDocument] = useState(document);
  const [knownSecrets, setKnownSecrets] = useState<GatewaySecretsDTO>();
  const [mode, setMode] = useState<'draft' | 'active'>();
  const [secret, setSecret] = useState('');
  const [secretScope, setSecretScope] = useState<'provider' | 'model'>('provider');
  const [secretModelId, setSecretModelId] = useState<string>();
  const [secretVersion, setSecretVersion] = useState(0);
  const revision = useRef({ stamp: '', value: 0 });
  const stamp = `${editor.version}:${secretVersion}`;
  if (revision.current.stamp !== stamp) revision.current = { stamp, value: revision.current.value + 1 };
  const version = revision.current.value;
  const [catalog, setCatalog] = useState<{ result: LlmDiscoverResultDTO; version: number }>();
  const [discovering, setDiscovering] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<unknown>();
  const [search, setSearch] = useState('');
  const [modelFilter, setModelFilter] = useState('metadata');
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [testSelection, setTestSelection] = useState<Set<string>>(new Set());
  const [tests, setTests] = useState<Record<string, TestObservation>>({});
  const [testing, setTesting] = useState<TestAction>();
  const discovery = useRef<AbortController>();
  const batch = useRef<AbortController>();
  const versionRead = useRef<AbortController>();
  const committed = useRef(editor.connectionCommit);
  const secretEdited = useRef(false);
  const clearSecretAfterStop = useRef(false);
  const actualMode = mode ?? (editor.dirty || secret ? 'draft' : 'active');
  const changeSecret = (value: string) => {
    clearSecretAfterStop.current = false;
    setSecret(value); setSecretModelId(selectedModelId); setSecretVersion(value => value + 1);
  };

  useEffect(() => {
    // 更新临时密钥版本会中止目录请求，等仍在运行的另一项操作结束再清除。
    if (!discovering && !testing && clearSecretAfterStop.current) changeSecret('');
  }, [discovering, testing]);
  useEffect(() => { setObservedDocument(document); }, [document]);
  useEffect(() => {
    setKnownSecrets(undefined);
    return observeSecretMetadata(editor.target, snapshot => setKnownSecrets(previous => {
      if (!snapshot) return undefined;
      if ('items' in snapshot) return snapshot;
      const created = snapshot.item;
      if (!previous || !created) return previous;
      return { ...previous, items: [...previous.items.filter(item => item.id !== created.id), created] };
    }));
  }, [editor.target.gateway_id, editor.target.gateway_connection_id]);
  useEffect(() => {
    // 编辑使旧目录失效；测试保留其冻结观察，按版本明确显示过期。
    discovery.current?.abort();
  }, [version]);
  useEffect(() => {
    if (secretScope === 'model' && secretModelId !== selectedModelId) changeSecret('');
  }, [selectedModelId]);
  useEffect(() => {
    const stop = () => { discovery.current?.abort(); batch.current?.abort(); versionRead.current?.abort(); };
    const invalidate = () => { stop(); changeSecret(''); };
    editor.signal.addEventListener('abort', invalidate, { once: true });
    if (editor.signal.aborted) invalidate();
    return () => { editor.signal.removeEventListener('abort', invalidate); stop(); };
  }, [editor.signal]);

  const request = (inputMode: 'draft' | 'active'): LlmDiscoverRequest => {
    editor.signal.throwIfAborted();
    if (inputMode === 'active' && secret) throw new Error(t('configuration.probe.activeSecret'));
    const common = { gateway_id: editor.target.gateway_id, workspace_id: editor.target.workspace_id,
      mode: inputMode, provider_id: providerId, edit_version: version };
    if (inputMode === 'draft') return { ...common, source_key: document.source_key, jsonc: editor.jsonc,
      expected_source_baseline: observedDocument.source_baseline,
      ...(secret ? { credential_input: { scope: secretScope, provider_id: providerId,
        ...(secretScope === 'model' ? { model_id: secretModelId } : {}), value: secret } } : {}) };
    if (typeof observedDocument.active_revision !== 'number' || typeof observedDocument.active_digest !== 'string') {
      throw new Error(t('configuration.probe.activeMissing'));
    }
    return { ...common, expected_source_baseline: {}, expected_active_revision: observedDocument.active_revision,
      expected_active_digest: observedDocument.active_digest };
  };
  const stale = (observation: LlmProbeObservationDTO | undefined, resultVersion: number): boolean => {
    if (resultVersion !== version) return true;
    if (!observation) return false;
    const credential = observation.credential;
    if (credential?.source === 'vault' && knownSecrets?.gateway_id === observation.gateway_id
      && knownSecrets.items.find(item => item.id === credential.secret_id)?.revision !== credential.revision) return true;
    return observation.mode === 'draft' ? baselineKey(observation) !== baselineKey(observedDocument)
      : observation.active_revision !== observedDocument.active_revision || observation.active_digest !== observedDocument.active_digest;
  };
  const discover = async (inputMode = actualMode) => {
    // 连接失焦和紧接着的手动点击共用同一次获取。
    if (content.upstreamDiscovery === false || (discovery.current && !discovery.current.signal.aborted)) return;
    const controller = new AbortController(); discovery.current = controller;
    setDiscovering(true); setError(undefined);
    try {
      const result = await discoverLlmModels(0, editor.target, request(inputMode), controller.signal);
      if (controller.signal.aborted || discovery.current !== controller || revision.current.value !== version) return;
      setCatalog({ result, version }); setSelected(new Set());
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause);
    } finally {
      if (discovery.current === controller) { discovery.current = undefined; setDiscovering(false); }
    }
  };
  useEffect(() => {
    if (committed.current === editor.connectionCommit) return;
    committed.current = editor.connectionCommit;
    if (editor.autoDiscover) void discover('draft');
  }, [editor.connectionCommit]);

  const refreshVersions = async () => {
    versionRead.current?.abort();
    const controller = new AbortController(); versionRead.current = controller;
    setRefreshing(true); setError(undefined);
    try {
      const usesVault = catalog?.result.observation?.credential?.source === 'vault'
        || Object.values(tests).some(entry => (entry.result?.observation ?? entry.start?.observation)?.credential?.source === 'vault');
      const [current] = await Promise.all([
        getConfigSourceDocument(0, editor.target, document.source_key, { signal: controller.signal }),
        usesVault ? new SecretsClient(editor.target, controller.signal).list() : undefined,
      ]);
      if (!controller.signal.aborted) setObservedDocument(current);
    } catch (cause) { if (!controller.signal.aborted) setError(cause); }
    finally { if (versionRead.current === controller) { versionRead.current = undefined; setRefreshing(false); } }
  };
  const runTests = async (ids: string[], action: TestAction) => {
    if (!ids.length || batch.current) return;
    const controller = new AbortController(); batch.current = controller;
    const placement = action === 'model' ? 'model' : 'diagnostics';
    const testMode = action === 'model' || action === 'selected' ? 'configured' : action;
    setTesting(action); setError(undefined);
    const publish = (entry: TestObservation) => {
      if (batch.current !== controller || editor.signal.aborted) return;
      const key = placement === 'model' ? `model:${entry.modelId}` : `diagnostics:${entry.modelId}:${entry.mode}`;
      const snapshot = { ...entry };
      setTests(previous => ({ ...previous, [key]: snapshot }));
    };
    try {
      // 一次点击冻结全部输入，最多三个消费者；停止后不再领取剩余模型。
      const input = request(actualMode), target = { ...editor.target };
      const modes: TestObservation['mode'][] = testMode === 'both' ? ['stream', 'complete'] : [testMode];
      const queue = ids.flatMap(modelId => modes.map(mode => ({ modelId, mode })));
      let cursor = 0;
      const worker = async () => {
        while (!controller.signal.aborted && cursor < queue.length) {
          const { modelId, mode } = queue[cursor++];
          const entry: TestObservation = { modelId, mode, placement, status: 'running', version, preview: '' };
          publish(entry);
          try {
            const result = await testLlmModel(0, target, { ...input, model_id: modelId, timeout_seconds: 60,
              ...(mode === 'configured' ? {} : { streaming: mode === 'stream' }) }, {
              signal: controller.signal,
              onStart: start => { entry.start = start; publish(entry); },
              onDelta: delta => { entry.preview += delta.text; publish(entry); },
            });
            entry.result = result; entry.preview = result.preview;
            entry.status = result.status === 'cancelled' ? 'cancelled' : result.status === 'passed' ? 'passed' : 'failed';
          } catch (cause) { entry.status = controller.signal.aborted ? 'cancelled' : 'failed'; entry.error = controller.signal.aborted ? undefined : cause; }
          publish(entry);
        }
      };
      await Promise.all(Array.from({ length: Math.min(3, queue.length) }, worker));
    } catch (cause) {
      if (!controller.signal.aborted) {
        if (placement === 'model') publish({ modelId: ids[0], mode: 'configured', placement, status: 'failed', version, preview: '', error: cause });
        else setError(cause);
      }
    } finally { if (batch.current === controller) { batch.current = undefined; setTesting(undefined); } }
  };
  const stop = (controller: AbortController | undefined) => {
    secretEdited.current = false;
    clearSecretAfterStop.current = Boolean(secret);
    controller?.abort();
  };
  const configured = new Set(models.map(model => model.model));
  const hasMetadata = catalog?.result.models.some(item => Boolean(item.metadata));
  const visible = catalog?.result.models.filter(item => !configured.has(item.model) && (!hasMetadata || modelFilter === 'all' || Boolean(item.metadata))
    && `${item.model} ${item.name ?? ''}`.toLowerCase().includes(search.toLowerCase())) ?? [];
  const modelName = (id: string) => {
    const model = models.find(item => item.id === id);
    return model ? model.name && model.name !== model.model ? `${model.name} · ${model.model}` : model.model
      : t('configuration.modelPicker.missingModel');
  };
  const missing = models.filter(model => !catalog?.result.models.some(item => item.model === model.model));
  const observation = (value: LlmProbeObservationDTO) => <small>{value.mode} · {value.protocol} · {value.endpoint} · {value.observed_at}
    {value.request_url ? <> · {t('configuration.probe.requestUrl')}: <code>{value.request_url}</code></> : null}
    {' · '}{t('configuration.probe.editVersion', value.edit_version)} · {value.credential?.source}
    {value.credential?.revision == null ? '' : ` r${value.credential.revision}`}
    {value.mode === 'active' ? ` · active r${value.active_revision}` : ` · ${value.source_key}`}</small>;
  const testStale = (entry: TestObservation) => stale(entry.result?.observation ?? entry.start?.observation, entry.version);
  const renderTestDetails = (entry: TestObservation) => <>
    {entry.start ? <details><summary>{t('configuration.probe.observationDetails')}</summary>
      {entry.start.observation ? observation(entry.start.observation) : null}
      <small>request_id: {entry.start.request_id}</small>
    </details> : null}
    {entry.preview ? <pre>{entry.preview}</pre> : null}
    {entry.result ? <p>{t('configuration.probe.timing', entry.result.first_content_ms?.toFixed(0) ?? '—', entry.result.elapsed_ms.toFixed(0))}
      {entry.result.preview_truncated ? ` · ${t('configuration.probe.truncated')}` : ''}
      {entry.result.usage ? ` · usage ${JSON.stringify(entry.result.usage)}` : ''}</p> : null}
    {entry.error || entry.result?.error ? <DiagnosticDetails label={t('configuration.probe.errorDetails')}
      summary={entry.error ? errorSummary(entry.error) : failureSummary(entry.result!.error!.message)}
      text={(entry.error ? errorDiagnostic(entry.error) : formatProbeError(entry.result!.error!)) + (entry.start ? `\nrequest_id: ${entry.start.request_id}` : '')}>
      {onOpenSource ? <button type="button" className="bkyd-error-action" onClick={onOpenSource}>{t('configuration.entities.openJsonc')}</button> : null}
    </DiagnosticDetails> : null}
    {entry.status === 'passed' && entry.result ? <button type="button" disabled={!document.writable || !canApplyMode(entry.modelId) || testStale(entry) || !models.some(model => model.id === entry.modelId)} onClick={() => onApplyMode(entry.modelId, entry.result!.streaming)}>{t('configuration.probe.applyMode')}</button> : null}
  </>;
  const quickTest = tests[`model:${selectedModelId}`];
  const quickSummary = quickTest && [
    t(`configuration.probe.status.${quickTest.status}`),
    quickTest.result && t('configuration.probe.elapsed', quickTest.result.elapsed_ms.toFixed(0)),
    testStale(quickTest) && t('configuration.probe.outOfDate'),
  ].filter(Boolean).join(' · ');
  const testAction = <>
    <ModelTestFeedback key={selectedModelId} status={quickTest?.status} summary={quickSummary}>
      {quickTest ? renderTestDetails(quickTest) : null}
    </ModelTestFeedback>
    <ProbeAction label={t('configuration.probe.test.configured')} stopLabel={t('configuration.probe.stop')}
      active={testing === 'model'} disabled={Boolean(testing) || !selectedModelId}
      onStart={() => { if (selectedModelId) void runTests([selectedModelId], 'model'); }} onStop={() => stop(batch.current)} />
  </>;

  return <section className="configuration-model-probe" aria-label={t('configuration.probe.title')}>
    <div className="configuration-section-heading"><h3>{t('configuration.entities.models')}</h3>
      <div className="configuration-probe-actions">
        {content.upstreamDiscovery !== false ? <ProbeAction label={t('configuration.probe.discover')} stopLabel={t('configuration.probe.stopDiscovery')}
          active={discovering} disabled={Boolean(secret && secretScope === 'model')}
          onStart={() => void discover()} onStop={() => stop(discovery.current)} /> : null}
        {content.addModel}
      </div>
    </div>
    {content.upstreamDiscovery !== false && catalog ? <details className="configuration-upstream-candidates" open><summary>{t('configuration.probe.browse')}</summary>
      <p role="status">{t(catalog.result.complete ? 'configuration.probe.completeCatalog' : 'configuration.probe.incompleteCatalog', catalog.result.models.length)}
        {stale(catalog.result.observation, catalog.version) ? ` · ${t('configuration.probe.stale')}` : ''}</p>
      {catalog.result.observation ? <details><summary>{t('configuration.probe.observationDetails')}</summary>{observation(catalog.result.observation)}</details> : null}
      {catalog.result.error && <DiagnosticDetails label={t('configuration.probe.errorDetails')}
        summary={failureSummary(catalog.result.error.message)} text={formatProbeError(catalog.result.error)} />}
      {catalog.result.models.length > 0 ? <>
      <div className="configuration-form-grid"><label className="configuration-entity-field">{t('configuration.probe.modelType')}
        <select value={hasMetadata ? modelFilter : 'all'} onChange={event => setModelFilter(event.target.value)}>
          {hasMetadata ? <option value="metadata">{t('configuration.probe.modelsWithMetadata')}</option> : null}
          <option value="all">{t('configuration.probe.allModels')}</option>
        </select></label>
      <label className="configuration-entity-field">{t('configuration.probe.search')}<input value={search} onChange={event => setSearch(event.target.value)} /></label></div>
      <small>{t('configuration.probe.remaining')}</small>
      <button type="button" onClick={() => setSelected(new Set([...selected, ...visible.map(item => item.model)]))}>{t('configuration.probe.selectMatching')}</button>
      <div className="configuration-probe-models">{visible.map((item, index) => <label key={`${item.model}:${index}`}>
        <input type="checkbox" checked={selected.has(item.model)} onChange={event => setSelected(previous => {
          const next = new Set(previous); if (event.target.checked) next.add(item.model); else next.delete(item.model); return next;
        })} /><span className="configuration-upstream-name">{item.name ?? item.model}{item.name && item.name !== item.model ? <small>{item.model}</small> : null}</span>
        <small className="configuration-upstream-metadata">{modelMetadataDetails(item.metadata)}</small>
      </label>)}</div>

      <button type="button" disabled={!document.writable || !selected.size || stale(catalog.result.observation, catalog.version)} onClick={() => {
        try { onImport(catalog.result.models.filter(item => selected.has(item.model) && !configured.has(item.model)), editor.version); setSelected(new Set()); setCatalog(undefined); }
        catch (cause) { setError(cause); }
      }}>{t('configuration.probe.importSelected')}</button>
      </> : null}
      {missing.length ? <p>{t('configuration.probe.notReturned', missing.map(model => modelName(model.id)).join(', '))}</p> : null}
    </details> : null}
    {content.renderModels(testAction)}
    {selectedModelId && <TestHistory key={JSON.stringify([workspaceRequestKey(editor.target), providerId, selectedModelId])}
      target={editor.target} source={{ providerId, modelId: selectedModelId, testing: Boolean(testing) }} />}
    <details className="configuration-probe-more"><summary>{t('configuration.probe.diagnostics')}</summary>
    {content.upstreamDiscovery !== false ? <label><input type="checkbox" checked={editor.autoDiscover} onChange={event => editor.onAutoDiscover(event.target.checked)} /> {t('configuration.probe.autoDiscover')}</label> : null}
    <label className="configuration-entity-field">{t('configuration.probe.inputMode')}
      <select value={actualMode} disabled={discovering || Boolean(testing)} onChange={event => setMode(event.target.value as 'draft' | 'active')}>
        <option value="draft">{t('configuration.probe.draft')}</option><option value="active">{t('configuration.probe.active')}</option>
      </select>
      <small>{t('configuration.probe.versionSummary', editor.version, observedDocument.active_revision ?? '—', document.source_key)}</small>
    </label>
    <button type="button" disabled={refreshing} onClick={() => void refreshVersions()}>{t('configuration.probe.refreshVersions')}</button>
    <details><summary>{t('configuration.probe.temporaryKey')}</summary>
      <p>{t('configuration.probe.temporaryKeyHint')}</p>
      <label className="configuration-entity-field">{t('configuration.probe.keyScope')}
        <select value={secretScope} disabled={actualMode === 'active' || Boolean(testing) || discovering} onChange={event => {
          setSecretScope(event.target.value as 'provider' | 'model'); changeSecret('');
        }}><option value="provider">{providerName}</option>
          {selectedModelId ? <option value="model">{modelName(selectedModelId)}</option> : null}</select>
      </label>
      <label className="configuration-entity-field">{t('configuration.probe.temporaryKey')}
        <input type="password" autoComplete="off" value={secret} disabled={actualMode === 'active'} onChange={event => {
          secretEdited.current = true; changeSecret(event.target.value);
        }} onBlur={() => {
          if (!secretEdited.current) return;
          secretEdited.current = false;
          if (editor.autoDiscover && secretScope === 'provider') void discover('draft');
        }} />
      </label>
    </details>
    <p>{t('configuration.probe.testHint')}</p>
    {models.length ? <ModelReferencePicker multiple label={t('configuration.modelPicker.choose')}
      caption={testSelection.size ? t('configuration.modelPicker.selected', testSelection.size) : t('configuration.modelPicker.choose')}
      choices={models.map(model => ({ name: model.name, model: model.model, providerName,
        reference: { provider_id: providerId, model_id: model.id } }))}
      selected={models.filter(model => testSelection.has(model.id)).map(model => ({ provider_id: providerId, model_id: model.id }))}
      onChoose={({ model_id }) => setTestSelection(previous => {
        const next = new Set(previous);
        if (next.has(model_id)) next.delete(model_id); else next.add(model_id);
        return next;
      })} /> : null}
    <div className="configuration-probe-actions">{(['stream', 'complete', 'both'] as const).map(action => <ProbeAction key={action}
      label={t(`configuration.probe.test.${action}`)} stopLabel={t('configuration.probe.stop')}
      active={testing === action} disabled={Boolean(testing) || !selectedModelId}
      onStart={() => { if (selectedModelId) void runTests([selectedModelId], action); }} onStop={() => stop(batch.current)} />)}
      <ProbeAction label={t('configuration.probe.testSelected')} stopLabel={t('configuration.probe.stopBatch')}
        active={testing === 'selected'} disabled={Boolean(testing) || Boolean(secret && secretScope === 'model') || !models.some(model => testSelection.has(model.id))}
        onStart={() => void runTests(models.filter(model => testSelection.has(model.id)).map(model => model.id), 'selected')}
        onStop={() => stop(batch.current)} />
    </div>
    {Object.entries(tests).filter(([, entry]) => entry.placement === 'diagnostics').map(([key, entry]) => <section key={key} className="configuration-probe-result" data-probe-model={entry.modelId}>
      <p role="status">{modelName(entry.modelId)} · {t(`configuration.probe.test.${entry.mode}`)} · {t(`configuration.probe.status.${entry.status}`)}
        {testStale(entry) ? ` · ${t('configuration.probe.stale')}` : ''}</p>
      {renderTestDetails(entry)}
    </section>)}
    </details>
    {error ? <p role="alert" className="failure-summary bkyd-error-notice">{errorSummary(error)}</p> : null}
  </section>;
}

function formatProbeError(error: { category: string; field?: string | null; message: string }) {
  return `${error.category}${error.field ? ' · ' + error.field : ''}\n${error.message}`;
}
