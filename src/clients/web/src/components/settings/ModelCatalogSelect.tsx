import PanelFeedback from '../feedback/PanelFeedback.js';
import { useEffect, useId, useRef, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import { listLlmCatalog, listLlmProviders } from '../../api/configSources.js';
import type { GatewayWorkspaceRequestTarget } from '../../api/workspaceIdentity.js';
import AnchoredOverlay from '../overlays/AnchoredOverlay.js';
import { modelMetadataDetails } from './modelMetadata.js';
import { errorSummary } from '../../utils/errorMessage.js';
import { acceptSettingTab } from './settingCompletion.js';

export interface CatalogChoice {
  id: string;
  label: string;
  detail?: string;
  endpoint?: string;
  protocol?: string;
}

/** 输入、过滤与目录选择共用一个输入框；目录失败仍允许手填，提交仍交原来源 writer。 */
export function ModelCatalogSelect({ kind, provider, value, target, signal, disabled, needsConnection = false, onInput, onSelect }: {
  kind: 'provider' | 'model'; provider: string; target: GatewayWorkspaceRequestTarget; signal: AbortSignal;
  value: string; disabled: boolean; needsConnection?: boolean;
  onInput?: (value: string) => void; onSelect: (choice: CatalogChoice) => void;
}) {
  const [choices, setChoices] = useState<CatalogChoice[]>();
  const [error, setError] = useState<unknown>();
  const [query, setQuery] = useState<string | null>(null);
  const [draft, setDraft] = useState<string | null>(null);
  const [active, setActive] = useState(-1);
  const anchor = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const id = useId();
  useEffect(() => {
    const controller = new AbortController();
    const requestSignal = AbortSignal.any([controller.signal, signal]);
    setChoices(undefined); setError(undefined);
    const request = kind === 'provider'
      ? listLlmProviders(target, requestSignal).then(result => result.providers
        .sort((a, b) => Number(Boolean(b.default_endpoint)) - Number(Boolean(a.default_endpoint)) || a.provider.localeCompare(b.provider)).map(item => ({
        id: item.provider, label: item.provider === 'chatgpt' ? t('configuration.catalog.codexAuthFile') : item.provider,
        endpoint: item.default_endpoint, protocol: item.protocol,
        detail: t(item.default_endpoint ? 'configuration.catalog.connectionTemplate' : 'configuration.catalog.manualSetup'),
      })))
      : provider ? listLlmCatalog(target, provider, requestSignal).then(result => result.models.map(item => ({
        id: item.model, label: item.model,
        detail: modelMetadataDetails(item.metadata),
      }))) : Promise.resolve([]);
    request.then(items => { if (!requestSignal.aborted) setChoices(items); }, cause => {
      if (!requestSignal.aborted) setError(cause);
    });
    return () => controller.abort();
  }, [kind, kind === 'model' ? provider : '', target.gateway_id, target.workspace_id, target.gateway_connection_id, signal]);
  useEffect(() => { setDraft(null); }, [value]);
  const open = query !== null && !disabled && !signal.aborted;
  const input = draft ?? value;
  const items = (choices ?? []).filter(item => `${item.id} ${item.label} ${item.detail ?? ''}`.toLowerCase().includes((query ?? '').trim().toLowerCase()));
  const selectedChoice = open ? items[active] : undefined;
  const current = kind === 'provider' ? choices?.find(item => item.id === provider) : undefined;
  const label = t(kind === 'provider' ? 'configuration.catalog.chooseProvider' : 'configuration.catalog.chooseModel');
  const select = (choice: CatalogChoice) => { setDraft(null); setQuery(null); onSelect(choice); };
  const commitInput = () => {
    setQuery(null);
    const id = input.trim();
    // 手填只提交名称，不把文字匹配冒充一次连接模板选择。
    if (id !== value) { setDraft(null); onSelect({ id, label: id }); }
  };
  useEffect(() => {
    list.current?.querySelectorAll('[role="option"]')[active]?.scrollIntoView({ block: 'nearest' });
  }, [active, query, open]);
  return <span className="configuration-catalog-select">
    <div ref={anchor} className="configuration-catalog-input">
      <input role="combobox" aria-label={label} placeholder={label} value={input} autoComplete="off"
        aria-autocomplete="list" aria-expanded={open} aria-controls={open ? id : undefined}
        aria-activedescendant={selectedChoice ? `${id}-${active}` : undefined}
        aria-keyshortcuts={selectedChoice ? 'Tab' : undefined}
        disabled={disabled || signal.aborted} onFocus={() => { setQuery(''); setActive(-1); }} onBlur={commitInput}
        onChange={event => { setDraft(event.target.value); setQuery(event.target.value); setActive(-1); onInput?.(event.target.value); }}
        onKeyDown={event => {
          if (event.nativeEvent.isComposing || acceptSettingTab(event, selectedChoice && (() => select(selectedChoice)))) return;
          if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            if (!open) { setQuery(''); setActive(-1); }
            else setActive(index => Math.max(0, Math.min(items.length - 1, index + (event.key === 'ArrowDown' ? 1 : -1))));
          } else if (event.key === 'Enter') {
            if (selectedChoice) { event.preventDefault(); select(selectedChoice); }
            else { if (kind === 'provider') event.preventDefault(); commitInput(); }
          } else if (event.key === 'Escape' && open) {
            event.preventDefault(); event.stopPropagation(); setQuery(null);
          } else if (event.key === 'Tab') setQuery(null);
        }} />
      <button type="button" tabIndex={-1} className="configuration-catalog-trigger" aria-label={label} aria-haspopup="listbox" aria-expanded={open}
        disabled={disabled || signal.aborted} onMouseDown={event => event.preventDefault()}
        onClick={() => { anchor.current?.querySelector('input')?.focus(); setQuery(open ? null : ''); setActive(-1); }}>
        <span className="codicon codicon-chevron-down" aria-hidden="true" />
      </button>
      {error ? <PanelFeedback message={errorSummary(error)} /> : null}
    </div>
    <AnchoredOverlay open={open} anchorRef={anchor} manageFocus initialFocus={-1} offset={2} onClose={() => setQuery(null)}>
      <div className="configuration-catalog-popup" onMouseDown={event => event.preventDefault()}>
        <div ref={list} id={id} role="listbox" aria-label={label} className="configuration-catalog-results panel-scroll-body" data-kind={kind}>
          {items.map((item, index) => <div key={item.id}>
            {kind === 'provider' && !query && (index === 0 || Boolean(item.endpoint) !== Boolean(items[index - 1].endpoint))
              ? <div className="configuration-catalog-group" role="presentation">{t(item.endpoint ? 'configuration.catalog.templatesGroup' : 'configuration.catalog.otherGroup')}</div> : null}
            <button type="button" tabIndex={-1} role="option" id={`${id}-${index}`} aria-selected={active === index}
              onMouseMove={() => setActive(index)} onClick={() => select(item)}>
              <span className="configuration-catalog-option-label">
                <span>{item.label}</span>{item.detail ? <small>{item.detail}</small> : null}
              </span>
            </button>
          </div>)}
          {!choices && !error ? <p role="status">{t('configuration.catalog.loading')}</p>
            : !items.length ? <p role="status">{t('configuration.catalog.manualInput')}</p> : null}
        </div>
        {items.length > 0 && <small className="configuration-tab-completion-hint picker-footer" aria-hidden={!selectedChoice}>
          {t('configuration.options.selectSuggestion')}
        </small>}
      </div>
    </AnchoredOverlay>
    {current && kind === 'provider' && !current.endpoint && needsConnection ? <small>{t('configuration.catalog.manualConnection')}</small> : null}
  </span>;
}
