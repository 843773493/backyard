import { useId, useRef, type FormEvent, type ReactNode } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import type { VoiceModelCapabilitiesDTO } from '@backyard/protocol/json/workspace/v2/public';
import { settingCompletion } from './settingCompletion.js';
import { SearchDropdownField } from '../overlays/SearchDropdownField.js';

interface OptionSchema {
  type?: string | string[];
  title?: string;
  description?: string;
  minimum?: number;
  maximum?: number;
  enum?: unknown[];
  properties?: Record<string, OptionSchema>;
  "x-key-aliases"?: Record<string, string>;
  "x-protocol-key-aliases"?: Record<string, Record<string, string>>;
}

type OptionPath = string[];
type CapabilityDefault = { value: number | boolean; source: string };

function shown(value: unknown): string {
  return value === undefined ? '' : JSON.stringify(value, null, 2);
}

const capacityNumber = new Intl.NumberFormat('en-US');
const capacityCompact = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 2 });

/** 千位分隔只属于展示；原来源仍接收整数，按数字位置恢复编辑光标。 */
function ContextCapacityInput({ id, value, suggested, minimum, maximum, disabled, onEdit }: {
  id: string; value: unknown; suggested?: { value: number; source: string };
  minimum?: number; maximum?: number; disabled: boolean; onEdit: (value: number | undefined) => void;
}) {
  const selection = useRef<[number, number]>();
  const inputRef = useRef<HTMLInputElement | null>(null);
  const formatted = typeof value === 'number' ? capacityNumber.format(value) : '';
  const suggestion = suggested === undefined ? '' : capacityNumber.format(suggested.value);
  const accept = () => {
    if (suggested === undefined) return;
    inputRef.current?.setCustomValidity('');
    inputRef.current?.focus();
    onEdit(suggested.value);
  };
  const completion = settingCompletion(id, suggestion, disabled, accept);
  const restoreSelection = (element: HTMLInputElement) => {
    if (!selection.current) return;
    const position = (digits: number) => {
      let offset = 0, seen = 0;
      while (offset < element.value.length && seen < digits) {
        if (element.value[offset] !== ',') seen++;
        offset++;
      }
      return offset;
    };
    element.setSelectionRange(position(selection.current[0]), position(selection.current[1]));
  };
  return <span className="configuration-capacity-input">
    <input id={id} ref={element => {
      inputRef.current = element;
      if (element) { restoreSelection(element); selection.current = undefined; }
    }} type="text" inputMode="numeric" value={formatted} disabled={disabled}
      {...completion.inputProps}
      aria-describedby={suggested ? [`${id}-source`, completion.inputProps['aria-describedby']].filter(Boolean).join(' ') : undefined}
      onBlur={() => { selection.current = undefined; }} onKeyDown={event => {
        completion.inputProps.onKeyDown(event);
        if (event.defaultPrevented) return;
        const element = event.currentTarget, caret = element.selectionStart;
        if (caret === null || caret !== element.selectionEnd || event.ctrlKey || event.metaKey || event.altKey) return;
        if (event.key === 'Backspace' && element.value[caret - 1] === ',') element.setSelectionRange(caret - 1, caret - 1);
        if (event.key === 'Delete' && element.value[caret] === ',') element.setSelectionRange(caret + 1, caret + 1);
      }} onChange={event => {
        const element = event.currentTarget, raw = element.value, digits = raw.replaceAll(',', '');
        const next = digits === '' ? undefined : Number(digits);
        if (!/^[0-9,]*$/.test(raw) || next !== undefined && (!Number.isSafeInteger(next) || next < (minimum ?? 1) || maximum !== undefined && next > maximum)) {
          element.setCustomValidity(t('configuration.options.capacityInvalid')); element.reportValidity(); return;
        }
        element.setCustomValidity('');
        selection.current = [element.selectionStart ?? raw.length, element.selectionEnd ?? raw.length]
          .map(offset => raw.slice(0, offset).replaceAll(',', '').length) as [number, number];
        element.value = next === undefined ? '' : capacityNumber.format(next);
        restoreSelection(element);
        onEdit(next);
      }} />
    {suggested ? <>
      <small id={`${id}-source`}>{suggested.source}</small>
      {completion.hint}
      {!disabled ? <button type="button" className="configuration-field-reset"
        aria-label={t('configuration.options.useSuggestion', suggestion, suggested.source)}
        onClick={accept}>{t('configuration.options.acceptSuggestion')}</button> : null}
    </> : null}
    {typeof value === 'number' && value >= 1000 ? <small>{t('configuration.options.capacityApprox', capacityCompact.format(value))}</small> : null}
  </span>;
}

/** JSON 输入只是待确认的单个字段；应用后只改原来源文本，不持有另一份配置。 */
function JsonOption({ label, value, inherited, inheritedSource, disabled, objectOnly = false, onEdit, actions }: {
  label: string; value: unknown; inherited: unknown; inheritedSource?: string; disabled: boolean; objectOnly?: boolean;
  onEdit: (value: unknown) => void; actions?: ReactNode;
}) {
  const id = useId();
  const suggestion = shown(inherited);
  const completion = settingCompletion(id, suggestion, disabled, input => {
    input.value = suggestion;
    input.setCustomValidity('');
  });
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const input = event.currentTarget.elements.namedItem('value') as HTMLTextAreaElement;
    let parsed: unknown;
    try {
      parsed = JSON.parse(input.value);
      if (objectOnly && (!parsed || typeof parsed !== 'object' || Array.isArray(parsed))) throw new Error(t('configuration.options.objectRequired'));
    } catch (error) {
      input.setCustomValidity(error instanceof Error ? error.message : String(error)); input.reportValidity(); return;
    }
    onEdit(parsed);
  };
  const scalar = !objectOnly && (value === undefined || value === null || typeof value !== 'object') && (inherited === undefined || inherited === null || typeof inherited !== 'object');
  return <div className={scalar ? 'configuration-option-json configuration-option-scalar' : 'configuration-option-json'}>
    <form onSubmit={submit}>
      <label className="configuration-entity-field"><span>{label}</span>
        {scalar ? <input type={typeof (value ?? inherited) === 'number' ? 'number' : 'text'} step="any" key={shown(value)} name="value" aria-label={label} defaultValue={shown(value)} {...completion.inputProps} required disabled={disabled}
          onInput={event => event.currentTarget.setCustomValidity('')} />
          : <textarea key={shown(value)} name="value" aria-label={label} defaultValue={shown(value)} {...completion.inputProps} rows={3} required disabled={disabled}
            onInput={event => event.currentTarget.setCustomValidity('')} />}
      </label>
      <div className="configuration-option-actions">
        <button type="submit" disabled={disabled}>{t('configuration.options.applyValue')}</button>
        {value !== undefined ? <button type="button" disabled={disabled} onClick={() => onEdit(undefined)}>{t(inherited === undefined ? 'configuration.options.clear' : 'configuration.entities.restoreField')}</button> : null}
        {actions}
        {completion.hint}
      </div>
    </form>
    {inherited !== undefined ? <small>{t('configuration.options.lowerDefinition', shown(inherited))}{inheritedSource ? ` · ${inheritedSource}` : ''}</small> : null}
  </div>;
}

/** 方案和模型共用字段、JSON 编辑器及继承／省略操作。 */
export function ModelRequestParameterFields({ schema, protocol, local, inherited, inheritedSource, inheritedMember, disabled, onEdit }: {
  schema?: OptionSchema; local: unknown; inherited: unknown; inheritedSource?: (key: string) => string | undefined;
  protocol?: unknown;
  inheritedMember?: { parameters: unknown; source: string };
  disabled: boolean; onEdit: (key: string, value: unknown) => void;
}) {
  const entries = (value: unknown) => value && typeof value === 'object' && !Array.isArray(value)
    ? Object.entries(value) as [string, unknown][] : [];
  // 同一 Responses 上限只展示一行；已有 JSON 属性保留原写法。
  const protocolAliases = typeof protocol === 'string' ? schema?.['x-protocol-key-aliases']?.[protocol] : undefined;
  const canonical = (key: string) => {
    const wire = Object.hasOwn(protocolAliases ?? {}, key) ? protocolAliases![key] : key;
    const configAliases = schema?.['x-key-aliases'];
    return Object.hasOwn(configAliases ?? {}, wire) ? configAliases![wire] : wire;
  };
  const index = (value: unknown) => Map.groupBy(entries(value), ([key]) => canonical(key));
  const own = index(local), member = index(inheritedMember?.parameters);
  const lower = new Map([...index(inherited), ...member]);
  const sourceOf = (key: string) => member.has(canonical(key)) ? inheritedMember?.source : inheritedSource?.(key);
  const keys = new Set([...Object.keys(schema?.properties ?? {}).map(canonical), ...lower.keys(), ...own.keys()]);
  const reasoning = 'reasoning_effort';
  keys.delete(reasoning);
  const efforts = schema?.properties?.[reasoning]?.enum ?? [];
  const effort = own.get(reasoning)?.[0][1], lowerEffort = lower.get(reasoning)?.[0][1];
  const effortSource = sourceOf(reasoning);
  const omitValue = ':omit';
  const edit = (name: string, value: unknown) => {
    const local = own.get(canonical(name));
    onEdit(local?.length === 1 ? local[0][0] : name, value);
  };
  const addParameter = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    const name = form.elements.namedItem('parameter') as HTMLInputElement;
    const input = form.elements.namedItem('value') as HTMLInputElement;
    let value: unknown;
    try { value = JSON.parse(input.value); }
    catch (error) { input.setCustomValidity(error instanceof Error ? error.message : String(error)); input.reportValidity(); return; }
    if (!name.value.trim()) { name.setCustomValidity(t('configuration.entities.required')); name.reportValidity(); return; }
    const key = name.value.trim();
    edit(own.has(canonical(key)) ? key : canonical(key), value);
    form.reset();
  };
  return <>
    {efforts.length ? <label className="configuration-entity-field">{t('configuration.options.reasoningEffort')}
      <SearchDropdownField label={t('configuration.options.reasoningEffort')} disabled={disabled}
        selected={effort === null ? omitValue : typeof effort === 'string' ? effort : ''}
        fixed={[{ id: '', label: t('configuration.entities.inherit') },
          ...(efforts.includes(null) ? [{ id: omitValue, label: t('configuration.options.omit') }] : [])]}
        items={efforts.flatMap(id => typeof id === 'string' ? [{ id, label: t(`configuration.reasoningEffort.${id}`) }] : [])}
        onSelect={({ id }) => edit(reasoning, id === omitValue ? null : id || undefined)} />
      <small>{effort === undefined && typeof lowerEffort === 'string'
        ? t('configuration.options.reasoningEffortInherited', t(`configuration.reasoningEffort.${lowerEffort}`))
        : effort === null || effort === undefined && lowerEffort === null
          ? t('configuration.options.omitted') : t('configuration.options.reasoningEffortHint')}
      {effort === undefined && effortSource ? ` · ${effortSource}` : ''}</small>
    </label> : null}
    <details className="configuration-option-section"><summary>{t('configuration.options.parameters')}</summary>
      <p>{t('configuration.options.parametersHint')}</p>
      {[...keys].flatMap(name => {
        const local = own.get(name), parent = lower.get(name)?.[0];
        const conflict = (local?.length ?? 0) > 1;
        return (local ?? [[name, undefined] as const]).map(([key, value], index) => {
          const label = conflict ? key : name;
          return <section key={key} className="configuration-request-parameter" data-parameter={label}>
            <strong>{label}</strong>{conflict && index === 0
              ? <small className="failure-summary" role="alert">{t('configuration.options.parameterAliasConflict')}</small>
              : <small>{t(value === undefined ? 'configuration.entities.inherit' : value === null ? 'configuration.options.omitted' : 'configuration.options.explicit')}</small>}
            <JsonOption label={t('configuration.options.parameterValue', label)} value={value} inherited={parent?.[1]}
              inheritedSource={parent && sourceOf(parent[0])} disabled={disabled}
              onEdit={next => onEdit(key, next)}
              actions={<button type="button" disabled={disabled} onClick={() => onEdit(key, null)}>{t('configuration.options.omit')}</button>} />
          </section>;
        });
      })}
      <form className="configuration-parameter-add" onSubmit={addParameter}>
        <label className="configuration-entity-field">{t('configuration.options.parameterName')}
          <input name="parameter" required disabled={disabled} onInput={event => event.currentTarget.setCustomValidity('')} />
        </label>
        <label className="configuration-entity-field">{t('configuration.options.newParameterValue')}
          <input name="value" required disabled={disabled} onInput={event => event.currentTarget.setCustomValidity('')} />
        </label>
        <button type="submit" disabled={disabled}>{t('configuration.options.addParameter')}</button>
      </form>
    </details>
  </>;
}

/** 只编辑当前来源的明确选项；有效选项和协议一致性仍由原 Backend resolver 决定。 */
export function ModelOptionFields({ schema, parameterSchema, read, inherited, disabled, onEdit, scope, advanced, capabilityDefault, capabilityFeedback, voice }: {
  schema: OptionSchema; parameterSchema?: OptionSchema; read: (path: OptionPath) => unknown; inherited: (path: OptionPath) => unknown;
  disabled: boolean; onEdit: (path: OptionPath, value: unknown) => void;
  scope: 'provider' | 'model'; advanced?: ReactNode;
  capabilityDefault?: (key: string) => CapabilityDefault | undefined;
  capabilityFeedback?: ReactNode;
  voice?: VoiceModelCapabilitiesDTO;
}) {
  const fieldsId = useId();
  const apiMode = schema.properties?.api_mode?.properties;
  const protocol = read(['api_mode', 'protocol']);
  const stream = read(['api_mode', 'streaming']);
  const booleanField = (name: string, path: OptionPath, description?: string) => {
    const key = path.at(-1)!;
    const value = read(path), label = t(`configuration.capability.${key}`);
    const suggested = value === undefined ? capabilityDefault?.(key) : undefined;
    return <label key={name} className="configuration-entity-field" data-search-key={path.join('.')} title={description}>{label}
      <select aria-label={label} value={typeof value === 'boolean' ? String(value) : ''} disabled={disabled}
        onChange={event => onEdit(path, event.target.value === '' ? undefined : event.target.value === 'true')}>
        <option value="">{typeof suggested?.value === 'boolean'
          ? t('configuration.options.suggestedDefault', t(suggested.value ? 'configuration.options.enabled' : 'configuration.options.disabled'), suggested.source)
          : t('configuration.entities.defaultValue')}</option>
        <option value="true">{t('configuration.options.enabled')}</option><option value="false">{t('configuration.options.disabled')}</option>
      </select>

    </label>;
  };
  return <>
    <div className="configuration-form-grid">
    <label className="configuration-entity-field">{t('configuration.entities.protocolLabel')}
      <select aria-label={t('configuration.entities.protocolLabel')} value={typeof protocol === 'string' ? protocol : ''} disabled={disabled} onChange={event => {
        const value = read(['api_mode']);
        const next = value && typeof value === 'object' && !Array.isArray(value) ? { ...value } as Record<string, unknown> : {};
        if (event.target.value) { next.protocol = event.target.value; next.supports_reasoning = {}; }
        else { delete next.protocol; delete next.supports_reasoning; }
        if (next.model_info && typeof next.model_info === 'object' && !Array.isArray(next.model_info)) {
          const info = { ...next.model_info as Record<string, unknown> };
          delete info.supports_reasoning;
          if (Object.keys(info).length) next.model_info = info;
          else delete next.model_info;
        }
        onEdit(['api_mode'], Object.keys(next).length ? next : undefined);
      }}>
        <option value="">{t(scope === 'model' ? 'configuration.entities.useServiceDefault' : 'configuration.entities.defaultValue')}</option>
        {apiMode?.protocol.enum?.filter((value): value is string => typeof value === 'string').map(value => <option key={value} value={value}>{t(`configuration.protocol.${value}`)}</option>)}
      </select>
    </label>
    <label className="configuration-entity-field">{t('configuration.entities.streaming')}
      <select aria-label={t('configuration.entities.streaming')} value={typeof stream === 'boolean' ? String(stream) : ''} disabled={disabled}
        onChange={event => onEdit(['api_mode', 'streaming'], event.target.value === '' ? undefined : event.target.value === 'true')}>
        <option value="">{t(scope === 'model' ? 'configuration.entities.useServiceDefault'
          : inherited(['api_mode', 'streaming']) === undefined ? 'configuration.entities.defaultStreaming' : 'configuration.entities.defaultValue')}</option>
        <option value="true">{t('configuration.entities.streamEnabled')}</option>
        <option value="false">{t('configuration.entities.streamDisabled')}</option>
      </select>
    </label>

    </div>
    <div className="configuration-model-options">
      {advanced}
      {scope === 'model' && <details className="configuration-option-section">
        <summary>{t('voice.settings.title')}</summary>
        <p>{t('voice.settings.fieldsHint')}</p>
        <label className="configuration-entity-field">{t('voice.settings.mode')}
          <input aria-label={t('voice.settings.mode')} disabled={disabled} value={String(read(['mode']) ?? '')}
            placeholder={voice?.mode ?? t('voice.settings.unknown')} onChange={event => onEdit(['mode'], event.currentTarget.value || undefined)} />
          <small>{voice?.sources.mode ?? t('voice.settings.unknown')}</small>
        </label>
        <JsonOption label={t('voice.settings.endpoints')} value={read(['supported_endpoints'])}
          inherited={inherited(['supported_endpoints']) ?? (voice?.sources.supported_endpoints === 'litellm' ? voice.supported_endpoints : undefined)}
          inheritedSource={voice?.sources.supported_endpoints} disabled={disabled} onEdit={value => onEdit(['supported_endpoints'], value)} />
      </details>}
      <details className="configuration-option-section"><summary>{t('configuration.options.capabilities')}</summary>
      <div className="feedback-row">
        <p>{t('configuration.catalog.autoCapabilities')}</p>
        <span className="feedback-row-status">{capabilityFeedback}</span>
      </div>
      <div className="configuration-form-grid">
      {Object.entries(apiMode?.model_info.properties ?? {}).map(([key, field]) => {
        const path = ['api_mode', 'model_info', key], value = read(path);
        if (key === 'supports_reasoning') {
          const effective = capabilityDefault?.(key);
          return typeof effective?.value === 'boolean'
            ? <div key={key} className="configuration-entity-field" data-search-key={path.join('.')} title={field.description}>
              <span>{t('configuration.capability.supports_reasoning')}</span>
              <output>{t(effective.value ? 'configuration.options.enabled' : 'configuration.options.disabled')}</output>
            </div>
            : null;
        }
        if (field.type === 'boolean') return booleanField(field.title ?? key, path, field.description);
        const id = `${fieldsId}-${key}`, suggested = value === undefined ? capabilityDefault?.(key) : undefined;
        return <div key={key} className="configuration-entity-field" data-search-key={path.join('.')} title={field.description}>
          <label htmlFor={id}>{t(`configuration.capability.${key}`)}</label>
          {key === 'max_input_tokens' || key === 'context_window' ? <ContextCapacityInput id={id} value={value} minimum={field.minimum} maximum={field.maximum}
            suggested={typeof suggested?.value === 'number' ? { value: suggested.value, source: suggested.source } : undefined}
            disabled={disabled} onEdit={next => onEdit(path, next)} /> : <input id={id} type="number" value={typeof value === 'number' ? value : ''} step={field.type === 'integer' ? 1 : 'any'}
            min={field.minimum} max={field.maximum} disabled={disabled} onChange={event => {
              if (event.target.value === '') onEdit(path, undefined);
              else if (event.target.validity.valid) onEdit(path, event.target.valueAsNumber);
            }} />}

        </div>;
      })}
      </div></details>
      <details className="configuration-option-section"><summary>{t('configuration.options.reasoning')}</summary>
      <p>{t('configuration.options.reasoningHint')}</p>
      <JsonOption label={t('configuration.options.reasoning')} value={read(['api_mode', 'supports_reasoning'])} inherited={inherited(['api_mode', 'supports_reasoning'])}
        objectOnly disabled={disabled} onEdit={value => onEdit(['api_mode', 'supports_reasoning'], value)}
        actions={<button type="button" disabled={disabled} onClick={() => onEdit(['api_mode', 'supports_reasoning'], {})}>{t('configuration.options.emptyReasoning')}</button>} />
      </details>
      <ModelRequestParameterFields schema={parameterSchema} protocol={protocol ?? inherited(['api_mode', 'protocol'])}
        local={read(['request_options', 'parameters'])} inherited={inherited(['request_options', 'parameters'])}
        disabled={disabled} onEdit={(key, value) => onEdit(['request_options', 'parameters', key], value)} />
      <details className="configuration-option-section"><summary>{t('configuration.options.network')}</summary>
      <JsonOption label={t('configuration.options.headers')} value={read(['request_options', 'default_headers'])}
        inherited={inherited(['request_options', 'default_headers'])} objectOnly disabled={disabled}
        onEdit={value => onEdit(['request_options', 'default_headers'], value)} />
      </details>
    </div>
  </>;
}
