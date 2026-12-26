import { useEffect, useState } from 'react';
import type { SecretMetadataDTO } from '@backyard/protocol/json/gateway/v2/secrets';
import { t } from '../../../../shared/core/i18n/index.js';
import { observeSecretMetadata, SecretsClient } from '../../../../web/src/api/secrets.js';
import type { GatewayRequestTarget } from '../../../../web/src/api/workspaceIdentity.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { credentialDetails } from '../secrets.js';

export function VaultSettings({ target, revision, manage }: {
  target: GatewayRequestTarget; revision: number; manage: (id: string) => void;
}) {
  const [items, setItems] = useState<SecretMetadataDTO[]>();
  const [error, setError] = useState<string>();
  const [query, setQuery] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    const unsubscribe = observeSecretMetadata(target, snapshot => {
      if (!snapshot) { setItems(undefined); setError(t('gateway.connections.accessChanged')); return; }
      setError(undefined);
      if ('items' in snapshot) setItems(snapshot.items);
      else if (snapshot.item) {
        const item = snapshot.item;
        setItems(current => current && [...current.filter(entry => entry.id !== item.id), item]);
      }
    });
    void new SecretsClient(target, controller.signal).list().catch(cause => {
      if (!controller.signal.aborted) { setItems(undefined); setError(errorSummary(cause)); }
    });
    return () => { unsubscribe(); controller.abort(); };
  }, [target, revision]);
  const rows = items?.map(item => ({ item, detail: credentialDetails(item) }))
    .filter(({ item, detail }) => [item.name, item.id, detail].join(' ').toLowerCase().includes(query.trim().toLowerCase()));
  return <section className="settings-form-content settings-vault">
    <p>{t('settings.secrets.target', target.gateway_id)}</p>
    <label className="configuration-entity-field">{t('settings.secrets.filter')}
      <input type="search" value={query} onChange={event => setQuery(event.target.value)} />
    </label>
    {error ? <p role="alert" className="bkyd-error-notice">{error}</p>
      : !rows ? <p role="status">{t('configuration.inspect.loading')}</p>
      : !rows.length ? <p role="status">{t('settings.secrets.noResults')}</p>
      : rows.map(({ item, detail }) => <article key={item.id}>
        <button type="button" className="settings-management-form-button" onClick={() => manage(item.id)}>{item.name}</button>
        <p>{detail}</p>
      </article>)}
  </section>;
}
