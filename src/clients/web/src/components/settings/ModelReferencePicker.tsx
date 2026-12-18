import { useId, useRef, useState, type KeyboardEvent } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import type { ModelReference } from '../../types/backend.js';
import { modelReferenceKey } from '../../utils/modelReference.js';
import AnchoredOverlay from '../overlays/AnchoredOverlay.js';
import TooltipButton from '../overlays/TooltipButton.js';

export type ModelReferenceChoice = {
  reference: ModelReference;
  name?: string | null;
  model: string;
  providerName?: string | null;
  adapter?: string | null;
};

type Props = {
  label: string;
  caption: string;
  choices: readonly ModelReferenceChoice[];
  selected: readonly ModelReference[];
  multiple?: boolean;
  disabled?: boolean;
  onChoose(reference: ModelReference): void;
  prepareChoice?(): (reference: ModelReference) => void;
};

export default function ModelReferencePicker({ label, caption, choices, selected, multiple, disabled, onChoose, prepareChoice }: Props) {
  const anchor = useRef<HTMLButtonElement>(null);
  const commit = useRef(onChoose);
  const id = useId();
  const [open, setOpen] = useState(false);
  const visible = open && !disabled && choices.length > 0;
  const choose = (reference: ModelReference) => {
    if (multiple) onChoose(reference);
    else {
      setOpen(false);
      commit.current(reference);
    }
  };

  return <>
    <TooltipButton ref={anchor} type="button" className="configuration-setting-dropdown"
      aria-label={label} tooltip={visible ? undefined : caption} aria-haspopup="dialog" aria-expanded={visible}
      aria-controls={visible ? id : undefined} disabled={disabled || choices.length === 0}
      onClick={() => {
        if (visible) { setOpen(false); return; }
        commit.current = prepareChoice?.() ?? onChoose;
        setOpen(true);
      }}>
      <span>{caption}</span><span className="codicon codicon-chevron-down" aria-hidden="true" />
    </TooltipButton>
    <AnchoredOverlay anchorRef={anchor} open={visible} manageFocus onClose={() => setOpen(false)}>
      {visible ? <ModelReferenceOptions id={id} label={label} choices={choices} selected={selected}
        multiple={multiple} onChoose={choose} /> : null}
    </AnchoredOverlay>
  </>;
}

function ModelReferenceOptions({ id, label, choices, selected, multiple, onChoose }: Pick<Props,
  'label' | 'choices' | 'selected' | 'multiple' | 'onChoose'> & { id: string }) {
  const input = useRef<HTMLInputElement>(null);
  const providers = Map.groupBy(choices, choice => choice.reference.provider_id);
  const [providerId, setProviderId] = useState(() =>
    (!multiple ? selected[0]?.provider_id : undefined) ?? (providers.size === 1 ? providers.keys().next().value : undefined));
  const [query, setQuery] = useState('');
  const selectedKeys = new Set(selected.map(modelReferenceKey));
  const groups = [...providers].map(([key, models]) => ({
    key, models,
    name: models[0].providerName?.trim() || t('configuration.modelPicker.unnamedProvider'),
    adapter: models[0].adapter,
  })).sort((a, b) => a.name.localeCompare(b.name));
  const byLabel = Map.groupBy(groups, group => JSON.stringify([group.name, group.adapter || '']));
  const groupLabels = new Map(groups.map(group => {
    const peers = byLabel.get(JSON.stringify([group.name, group.adapter || '']))!;
    const detail = [group.adapter, peers.length > 1 ? t('configuration.modelPicker.entry', peers.indexOf(group) + 1) : undefined]
      .filter(Boolean).join(' · ');
    return [group.key, { name: group.name, detail }];
  }));

  const search = query.trim().toLocaleLowerCase();
  const terms = search ? search.split(/\s+/) : [];
  const group = providerId === undefined ? undefined : groupLabels.get(providerId);
  const matches = (value: string) => {
    const text = value.toLocaleLowerCase();
    return terms.every(term => text.includes(term));
  };
  const moveWithinResults = (event: KeyboardEvent<HTMLElement>) => {
    if (event.nativeEvent.isComposing || (event.key !== 'ArrowDown' && event.key !== 'ArrowUp')) return;
    const rows = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('[data-model-picker-row]')];
    if (!rows.length) return;
    const current = rows.indexOf(event.target as HTMLButtonElement);
    const step = event.key === 'ArrowDown' ? 1 : -1;
    const next = current < 0 ? (step > 0 ? rows[0] : rows.at(-1)) : rows[current + step];
    event.preventDefault();
    event.stopPropagation();
    (next ?? input.current)?.focus();
  };

  const showProvider = (key?: string) => {
    setProviderId(key);
    setQuery('');
    input.current?.focus();
  };

  const browseProviders = !search && !group;
  const candidates = search ? groups.flatMap(item => item.models) : providers.get(providerId ?? '') ?? [];
  const modelRows = candidates.map(choice => {
    const provider = groupLabels.get(choice.reference.provider_id)!;
    const name = choice.name?.trim() || choice.model || t('configuration.modelPicker.unnamedModel');
    const description = [
      choice.model !== name ? choice.model : undefined,
      search ? [provider.name, provider.detail].filter(Boolean).join(' · ') : undefined,
    ].filter(Boolean).join(' · ');
    return { choice, name, description };
  });
  const duplicates = Map.groupBy(modelRows, row => JSON.stringify([row.choice.reference.provider_id, row.name, row.description]));
  const visibleModels = modelRows.filter(row => matches(`${row.name} ${row.description}`));
  return (
    <div id={id} role="dialog" aria-label={label} className="configuration-catalog-popup configuration-model-picker"
      onKeyDown={moveWithinResults}>
      <input ref={input} type="search" aria-label={t('configuration.modelPicker.search')}
        placeholder={t('configuration.modelPicker.search')} value={query} onChange={event => setQuery(event.target.value)} />
      {group && !search && groups.length > 1 ? <TooltipButton type="button" className="configuration-model-picker-back"
        aria-label={t('configuration.catalog.backToProviders')} tooltip={group.name} onClick={() => showProvider()}>
        <span className="codicon codicon-chevron-left" aria-hidden="true" /><span>{group.name}</span>
      </TooltipButton> : null}
      <div className="configuration-catalog-results panel-scroll-body">
        {browseProviders ? groups.map(({ key }) => {
          const { name, detail } = groupLabels.get(key)!;
          return <TooltipButton key={key} type="button" data-model-picker-row
            tooltip={[name, detail].filter(Boolean).join(' · ')} onClick={() => showProvider(key)}>
            <span className="configuration-model-picker-label"><span>{name}</span>{detail && <small>{detail}</small>}</span>
            <span className="codicon codicon-chevron-right" aria-hidden="true" />
          </TooltipButton>;
        }) : visibleModels.map(row => {
          const { choice, name, description } = row;
          const key = modelReferenceKey(choice.reference);
          const checked = selectedKeys.has(key);
          const peers = duplicates.get(JSON.stringify([choice.reference.provider_id, name, description]))!;
          const detail = [description, peers.length > 1 ? t('configuration.modelPicker.entry', peers.indexOf(row) + 1) : undefined]
            .filter(Boolean).join(' · ');
          return <TooltipButton key={key} type="button" data-model-picker-row
            aria-pressed={checked} tooltip={[name, detail].filter(Boolean).join(' · ')} onClick={() => onChoose(choice.reference)}>
            <span className="configuration-model-picker-label"><span>{name}</span>{detail && <small>{detail}</small>}</span>
            <span className={`codicon codicon-${checked ? 'check' : 'blank'}`} aria-hidden="true" />
          </TooltipButton>;
        })}
        {!browseProviders && !visibleModels.length ? <p role="status">{t('configuration.catalog.noMatches')}</p> : null}
      </div>
    </div>
  );
}
