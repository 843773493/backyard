import PanelFeedback from '../../../web/src/components/feedback/PanelFeedback.js';
import { useId, useState, type FormEvent } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import ModalDialog from '../../../web/src/components/overlays/ModalDialog.js';
import { SearchDropdownField } from '../../../web/src/components/overlays/SearchDropdownField.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import type { Draft, Field, PortModel } from './model.js';

const endpoints = [
  ['listener', 'entryHeading', 'entryDescription', 'listener', 'listenAddress', 'listenPort'],
  ['destination', 'targetHeading', 'targetDescription', 'destination', 'serviceAddress', 'servicePort'],
] as const;

export function PortEditor({ model, initial, id, onClose }: {
  model: PortModel;
  initial: Draft;
  id?: string;
  onClose: () => void;
}) {
  const title = useId();
  const [values, setValues] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  function update(field: Field, value: string) {
    setValues(current => ({ ...current, [field]: value }));
    setError('');
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const submitter = (event.nativeEvent as SubmitEvent).submitter;
    setError('');
    setBusy(true);
    try {
      await model.save(values, id, submitter?.getAttribute('value') === 'start');
      onClose();
    } catch (cause) {
      setError(errorMessage(cause));
      setBusy(false);
    }
  }

  const hosts = model.hosts.map(host => ({
    id: host.host_id, label: host.label,
    description: host.kind === 'local' ? t('hostPorts.gatewayMachine') : host.description,
  }));

  return <ModalDialog className="workspace-dialog port-editor" labelledBy={title} initialFocus=".port-editor-host button"
    aria-busy={busy} busy={busy} onClose={onClose}>
    <div className="workspace-dialog-header dialog-heading"><h2 id={title}>{t(id ? 'hostPorts.edit' : 'hostPorts.add')}</h2>{error && <PanelFeedback message={error} />}</div>
    <form onSubmit={submit}>
      <div className="port-editor-scroll">
        {endpoints.map(([side, heading, description, hostLabel, addressLabel, portLabel]) => (
          <fieldset className="port-editor-endpoint" disabled={busy} key={side}>
            <legend>{t(`hostPorts.${heading}`)}</legend>
            <div className="workspace-dialog-grid port-editor-fields">
              <p className="workspace-dialog-wide">{t(`hostPorts.${description}`)}</p>
              <div className="port-editor-host">
                <label htmlFor={`${title}-${side}-host`}>{t(`hostPorts.${hostLabel}`)}</label>
                <SearchDropdownField id={`${title}-${side}-host`} label={t(`hostPorts.${hostLabel}`)}
                  items={hosts} selected={values[`${side}Host`]} disabled={busy}
                  caption={hosts.some(host => host.id === values[`${side}Host`]) ? undefined
                    : `${values[`${side}Host`]} · ${t('hostPorts.unavailable')}`}
                  onSelect={({ id }) => update(`${side}Host`, id)} />
              </div>
              <label>{t(`hostPorts.${addressLabel}`)}
                <input required value={values[`${side}Address`]} spellCheck={false}
                  onChange={event => update(`${side}Address`, event.currentTarget.value)} />
              </label>
              <label>{t(`hostPorts.${portLabel}`)}
                <input required inputMode="numeric" value={values[`${side}Port`]}
                  onChange={event => update(`${side}Port`, event.currentTarget.value)} />
              </label>
            </div>
          </fieldset>
        ))}
        <fieldset className="workspace-dialog-grid port-editor-options" disabled={busy}>
          <label>{t('hostPorts.optionalName')}
            <input value={values.label} onChange={event => update('label', event.currentTarget.value)} />
          </label>
          <label>{t('hostPorts.protocol')}
            <select value={values.protocol} aria-describedby={`${title}-protocol`}
              onChange={event => update('protocol', event.currentTarget.value)}>
              {['tcp', 'http', 'https'].map(protocol => <option key={protocol} value={protocol}>{protocol.toUpperCase()}</option>)}
            </select>
          </label>
          <p className="workspace-dialog-wide" id={`${title}-protocol`}>{t('hostPorts.protocolHint')}</p>
        </fieldset>
      </div>
      <div className="workspace-dialog-actions">
        <button type="button" disabled={busy} onClick={onClose}>{t('hostPorts.cancel')}</button>
        <button type="submit" disabled={busy} className={id ? 'workspace-dialog-primary' : undefined}>
          {t(id ? 'hostPorts.saveChanges' : 'hostPorts.saveOnly')}
        </button>
        {!id && <button type="submit" value="start" className="workspace-dialog-primary" disabled={busy}>
          {t('hostPorts.saveAndStart')}
        </button>}
      </div>
    </form>
  </ModalDialog>;
}
