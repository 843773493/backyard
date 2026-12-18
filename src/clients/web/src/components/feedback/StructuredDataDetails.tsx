import { useState, type ReactNode } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import CopyButton from './CopyButton';

export default function StructuredDataDetails({ label, value, children }: {
  label: string; value: unknown; children?: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  if (value === undefined) return null;
  const text = open ? typeof value === 'string' ? value : JSON.stringify(value, null, 2) : '';
  return <details className="structured-data" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{label}</summary>
    {open && <>{children}<pre tabIndex={0}>{text}</pre><CopyButton label={t('chat.actions.copy')} text={text} /></>}
  </details>;
}
