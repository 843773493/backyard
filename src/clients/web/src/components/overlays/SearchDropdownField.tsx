import { createContext, useContext, useLayoutEffect, useRef } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';

export type SearchDropdownChoice = {
  id: string;
  label: string;
  description?: string;
  disabled?: boolean;
};

export type SearchDropdownOptions<T extends SearchDropdownChoice> = {
  label: string;
  searchLabel: string;
  fixed?: readonly T[];
  items: readonly T[];
  selected?: string;
  focusSelected?: boolean;
  onSelect(item: T): void;
};

type OpenSearchDropdown = <T extends SearchDropdownChoice>(anchor: HTMLButtonElement,
  options: SearchDropdownOptions<T>) => () => void;
export type PrepareSearchDropdownSelection = <T extends SearchDropdownChoice>(apply: (item: T) => void) => (item: T) => void;

export const SearchDropdownContext = createContext<OpenSearchDropdown | undefined>(undefined);

export function SearchDropdownField<T extends SearchDropdownChoice>({ caption, disabled, id, className, autoFocus,
  prepareSelection, searchLabel = t('navigation.filter.title'), ...options }: Omit<SearchDropdownOptions<T>, 'searchLabel'> & {
  caption?: string;
  disabled?: boolean;
  id?: string;
  className?: string;
  autoFocus?: boolean;
  searchLabel?: string;
  prepareSelection?(apply: (item: T) => void): (item: T) => void;
}) {
  const open = useContext(SearchDropdownContext);
  const close = useRef<() => void>();
  const choices = [...(options.fixed ?? []), ...options.items];
  const current = useRef({ choices, onSelect: options.onSelect });
  current.current = { choices, onSelect: options.onSelect };
  const locked = disabled || !choices.length;
  useLayoutEffect(() => {
    if (locked) close.current?.();
    return () => close.current?.();
  }, [locked]);

  return <button id={id} type="button" className={['backyard-search-trigger', className].filter(Boolean).join(' ')}
    autoFocus={autoFocus} disabled={locked} aria-label={options.label} aria-haspopup="listbox" aria-expanded={false}
    onClick={event => {
      if (!open) throw new Error('缺少下拉菜单宿主');
      const apply = ({ id: choiceId }: T) => {
        const item = current.current.choices.find(choice => choice.id === choiceId);
        if (item && !item.disabled) current.current.onSelect(item);
      };
      close.current = open(event.currentTarget, { ...options, searchLabel, onSelect: prepareSelection?.(apply) ?? apply });
    }}>
    <span>{caption ?? choices.find(choice => choice.id === options.selected)?.label ?? options.label}</span>
    <span className="codicon codicon-chevron-down" aria-hidden="true" />
  </button>;
}
