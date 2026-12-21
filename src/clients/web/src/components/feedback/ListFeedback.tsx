import { ActionButton } from './ActionButton.js';
import { t } from '../../../../shared/core/i18n/index.js';

type Props =
  | { kind: 'loading'; message: string }
  | { kind: 'empty'; message: string; icon: string; heading?: string }
  | { kind: 'error'; message: string; retry?: () => void; retrying?: boolean };

export default function ListFeedback(props: Props) {
  const { kind, message } = props;
  const icon = kind === 'loading' ? 'loading codicon-modifier-spin'
    : kind === 'empty' ? props.icon : 'error';
  return <div className={`list-feedback${kind === 'error' ? ' bkyd-error-notice' : ''}`} data-list-feedback={kind}>
    <span className={`codicon codicon-${icon}`} aria-hidden="true" />
    <div className="list-feedback-message" role={kind === 'error' ? 'alert' : 'status'}>
      {kind === 'empty' && props.heading ? <strong>{props.heading}</strong> : null}
      <span>{message}</span>
    </div>
    {kind === 'error' && props.retry ? <ActionButton className="bkyd-error-action" busy={!!props.retrying}
      onClick={props.retry} label={t('listFeedback.retry')} progress={t('listFeedback.retrying')} /> : null}
  </div>;
}
