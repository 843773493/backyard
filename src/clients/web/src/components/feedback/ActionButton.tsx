import { type ComponentPropsWithoutRef, useEffect, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';

export function useDelayedBusy(busy: boolean) {
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    if (!busy) { setVisible(false); return; }
    const timer = setTimeout(() => setVisible(true), 500);
    return () => clearTimeout(timer);
  }, [busy]);
  return busy && visible;
}

export function useActionFeedback() {
  const [notice, setNotice] = useState<{ id: string; message: string }>();
  useEffect(() => {
    if (!notice) return;
    const timer = setTimeout(() => setNotice(undefined), 2200);
    return () => clearTimeout(timer);
  }, [notice]);
  return [notice, setNotice] as const;
}

/** 文字始终参与测量，慢操作只替换按钮的绘制内容。 */
export function BusyLabel({ busy, label, progress }: { busy: boolean; label: string; progress: string }) {
  const delayed = useDelayedBusy(busy);
  return <span className="action-progress"><span style={{ opacity: delayed ? 0 : 1 }}>{label}</span>
    {delayed && <span className="codicon codicon-loading codicon-modifier-spin" role="status" aria-label={progress} />}
  </span>;
}

export function ActionButton({ busy, label, progress = t('dialogs.processing'), disabled, type = 'button', ...props }:
  Omit<ComponentPropsWithoutRef<'button'>, 'children'> & { busy: boolean; label: string; progress?: string }) {
  return <button {...props} type={type} disabled={busy || disabled} aria-busy={busy} aria-label={label}>
    <BusyLabel busy={busy} label={label} progress={progress} />
  </button>;
}
