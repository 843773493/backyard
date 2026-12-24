import { useEffect, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import { ActionButton, useActionFeedback } from '../../../../web/src/components/feedback/ActionButton.js';
import ListFeedback from '../../../../web/src/components/feedback/ListFeedback.js';
import PanelFeedback from '../../../../web/src/components/feedback/PanelFeedback.js';
import { TooltipText } from '../../../../web/src/components/overlays/TooltipButton.js';
import { errorMessage } from '../../../../web/src/utils/errorMessage.js';
import { updateBridge, type InstalledUpdateSource } from '../../host/code-oss/installedUpdateBridge.js';

export function UpdateSourceSettings() {
  const bridge = updateBridge()!;
  const [source, setSource] = useState<InstalledUpdateSource>();
  const [draft, setDraft] = useState('');
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useActionFeedback();
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let active = true;
    void bridge.source().then(value => {
      if (!active) return;
      setSource(value);
      setDraft(value.sourceUrl ?? '');
    }, cause => { if (active) setError(errorMessage(cause)); });
    return () => { active = false; };
  }, [bridge, attempt]);
  async function save(value: string | null) {
    setSaving(true);
    setError('');
    setSaved(undefined);
    try {
      const result = await bridge.setSource(value);
      setSource(result);
      setDraft(result.sourceUrl ?? '');
      setSaved({ id: 'source', message: t('settings.updateSource.saved') });
    } catch (cause) { setError(errorMessage(cause)); }
    finally { setSaving(false); }
  }
  return <div className="settings-form-content">
    <p>{t('settings.updateSource.description')}</p>
    <form aria-busy={!source && !error} className="settings-update-source" onSubmit={event => { event.preventDefault(); if (source && !saving) void save(draft); }}>
      <label className="configuration-entity-field">
        {t('settings.updateSource.address')}
        <input type="url" value={draft} placeholder={source?.defaultUrl ?? undefined} disabled={!source || saving}
          onChange={event => { setDraft(event.target.value); setSaved(undefined); }} />
      </label>
      <div className="settings-update-actions">
        <ActionButton type="submit" className="settings-management-form-button" busy={saving}
          disabled={!source || !draft.trim() || draft === source.sourceUrl} label={t('settings.updateSource.save')} />
        <button type="button" className="settings-management-form-button"
          disabled={!source || saving || source.sourceUrl === null} onClick={() => void save(null)}>
          {t(source?.defaultUrl === null ? 'settings.updateSource.clear' : 'settings.updateSource.reset')}
        </button>
        {source && error && <PanelFeedback message={error} />}
        {saved && <TooltipText role="status" tabIndex={0} aria-label={saved.message} tooltip={saved.message}
          className="codicon codicon-check" />}
      </div>
      {source ? <p>{source.defaultUrl ? t('settings.updateSource.default', source.defaultUrl) : t('settings.updateSource.customChannel')}</p>
        : error ? <ListFeedback kind="error" message={error} retry={() => { setError(''); setAttempt(n => n + 1); }} />
        : <ListFeedback kind="loading" message={t('gateway.diagnostics.loading')} />}
    </form>
  </div>;
}
