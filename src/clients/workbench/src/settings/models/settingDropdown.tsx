export type SettingChoice = { id: string; label: string; description?: string };

type DropdownOptions<T extends SettingChoice> = {
  label: string;
  choices: T[];
  selected?: string;
  onSelect(choice: T): void;
};

export type OpenSettingDropdown = <T extends SettingChoice>(anchor: HTMLButtonElement, options: DropdownOptions<T>) => void;

export function SettingDropdown<T extends SettingChoice>({ caption, disabled, open, ...options }: DropdownOptions<T> & {
  caption: string;
  disabled?: boolean;
  open: OpenSettingDropdown;
}) {
  return <button type="button" className="configuration-setting-dropdown" aria-haspopup="listbox" aria-expanded={false}
    aria-label={options.label} title={caption} disabled={disabled || !options.choices.length}
    onClick={event => open(event.currentTarget, options)}>
    <span>{caption}</span><span className="codicon codicon-chevron-down" aria-hidden="true" />
  </button>;
}
