import type { KeyboardEvent } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';

export function acceptSettingTab(event: KeyboardEvent, accept: (() => void) | undefined): boolean {
  if (!accept || event.defaultPrevented || event.key !== 'Tab' || event.shiftKey
    || event.altKey || event.ctrlKey || event.metaKey || event.nativeEvent.isComposing) return false;
  event.preventDefault();
  accept();
  return true;
}

/** 只补全空字段；提示本身不建立覆盖，采纳后调用字段原有的编辑入口。 */
export function settingCompletion(id: string, suggestion: string, disabled: boolean,
  accept: (input: HTMLInputElement | HTMLTextAreaElement) => void) {
  const available = Boolean(suggestion) && !disabled;
  const hintId = available ? `${id}-complete` : undefined;
  return {
    inputProps: {
      placeholder: suggestion || undefined,
      'aria-describedby': hintId,
      'aria-keyshortcuts': available ? 'Tab' : undefined,
      onKeyDown(event: KeyboardEvent<HTMLInputElement | HTMLTextAreaElement>) {
        const input = event.currentTarget;
        acceptSettingTab(event, available && input.value === '' ? () => accept(input) : undefined);
      },
    },
    hint: hintId ? <small id={hintId} className="configuration-tab-completion-hint">{t('configuration.options.selectSuggestion')}</small> : null,
  };
}
