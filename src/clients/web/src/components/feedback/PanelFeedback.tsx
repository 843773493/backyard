import CopyButton from './CopyButton.js';
import { ActionButton } from './ActionButton.js';
import { type ReactNode, useRef, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import AnchoredOverlay from '../overlays/AnchoredOverlay.js';
import TooltipButton from '../overlays/TooltipButton.js';

/** 已有内容的面板只在标题或控件旁显示入口。详情由当前窗口浮层承载。 */
export default function PanelFeedback({ message, summary = message, count, kind = 'error', retry, retrying, diagnostic, actions }: {
  message: string; summary?: string; count?: number; kind?: 'error' | 'warning' | 'info';
  retry?: () => void; retrying?: boolean; diagnostic?: string; actions?: ReactNode;
}) {
  const anchor = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  return <>
    <TooltipButton ref={anchor} type="button" className="panel-feedback-toggle" data-kind={kind}
      aria-label={summary} tooltip={open ? undefined : summary} aria-haspopup="dialog" aria-expanded={open}
      onClick={() => setOpen(value => !value)}>
      <span className={'codicon codicon-' + kind} aria-hidden="true" />
      {count !== undefined && <span>{count}</span>}
    </TooltipButton>
    <span className="feedback-announcement" role={kind === 'info' ? 'status' : 'alert'}>{summary}</span>
    <AnchoredOverlay open={open} anchorRef={anchor} placement="bottom-end" manageFocus onClose={() => setOpen(false)}>
      <div className="panel-feedback-details" role="dialog" aria-label={summary}>
        <div className="panel-feedback-message">{message}</div>
        <footer>
          {actions}
          {retry && <ActionButton busy={!!retrying} onClick={retry} label={t('listFeedback.retry')} progress={t('listFeedback.retrying')} />}
          <CopyButton label={t(diagnostic ? 'shell.copyDiagnostic' : 'chat.actions.copy')} text={diagnostic ?? message} />
          <button type="button" onClick={() => setOpen(false)}>{t('dialogs.close')}</button>
        </footer>
      </div>
    </AnchoredOverlay>
  </>;
}
