import PanelFeedback from '../../feedback/PanelFeedback.js';
import { BusyLabel } from '../../feedback/ActionButton.js';
import { useEffect, useId, useRef, useState } from 'react';
import { t } from '../../../../../shared/core/i18n/index.js';
import { listGatewaySshConnections, resolveGatewaySshAlias, testRemoteGatewayConnection } from '../../../gatewayApi';
import type { AddRemoteGatewayConnectionRequest, SshConnectionOption } from '../../../types/backend';
import type { GatewayManagementTargetDTO, RemoteGatewayTestResultDTO } from '@backyard/protocol/json/gateway/v2/public';
import { errorSummary } from '../../../utils/errorMessage';
import { parsePortLiteral } from '../portLiteral';
import AnchoredOverlay from '../../overlays/AnchoredOverlay';

export interface ManualSshForm {
  name: string; host: string; port: string; username: string; privateKeyPath: string; remoteGatewayPort: string;
}

export function buildManualSshConnectionRequest(form: ManualSshForm): AddRemoteGatewayConnectionRequest {
  const host = form.host.trim(), username = form.username.trim(), privateKeyPath = form.privateKeyPath.trim();
  if (!host) throw new Error(t('gateway.connection.hostRequired'));
  if (!username) throw new Error(t('gateway.connection.usernameRequired'));
  if (!privateKeyPath) throw new Error(t('gateway.connection.privateKeyPathRequired'));
  return { name: form.name.trim() || null, host, username, private_key_path: privateKeyPath,
    port: parsePortLiteral(form.port, t('gateway.connection.sshPort')),
    remote_gateway_port: parsePortLiteral(form.remoteGatewayPort, t('gateway.connection.remoteGatewayPort')) };
}

export function buildSelectedSshConnectionRequest(connection: SshConnectionOption, remoteGatewayPort = '8014'): AddRemoteGatewayConnectionRequest {
  const remote_gateway_port = parsePortLiteral(remoteGatewayPort, t('gateway.connection.remoteGatewayPort'));
  if (connection.source === 'backyard') return { connection_id: connection.connection_id, remote_gateway_port };
  if (connection.ssh_config_host) return { ssh_config_host: connection.ssh_config_host, remote_gateway_port };
  throw new Error(t('gateway.connection.missingSshConfiguration', connection.label));
}

export function GatewayConnectionEditor({ apiPort, existing, signal, onSave, onCancel, onReload }: {
  apiPort: number; existing?: GatewayManagementTargetDTO; signal: AbortSignal;
  onSave: (name: string, connection: AddRemoteGatewayConnectionRequest | undefined, expectedRevision?: string) => Promise<void>;
  onCancel: () => void; onReload: () => void;
}) {
  // 已打开草稿固定原始版本，WS 更新不能覆盖输入或替换 CAS 基线。
  const [baseline] = useState(existing);
  const [form, setForm] = useState<ManualSshForm>(() => ({ name: existing?.name ?? '', host: existing?.ssh_config_host || existing?.host || '',
    port: String(existing?.port ?? 22), username: existing?.username ?? '', privateKeyPath: existing?.private_key_path ?? '',
    remoteGatewayPort: String(existing?.remote_gateway_port ?? 8014) }));
  const [alias, setAlias] = useState(existing?.ssh_config_host ?? '');
  const manual = !alias;
  const [choices, setChoices] = useState<SshConnectionOption[]>([]);
  const [hostQuery, setHostQuery] = useState<string | null>(null);
  const [activeHost, setActiveHost] = useState(-1);
  const hostAnchor = useRef<HTMLDivElement>(null);
  const hostList = useRef<HTMLDivElement>(null);
  const [configPath, setConfigPath] = useState('');
  const [aliasesVersion, setAliasesVersion] = useState(0);
  const [loading, setLoading] = useState(true);
  const [resolved, setResolved] = useState<SshConnectionOption>();
  const [listError, setListError] = useState<unknown>();
  const [aliasError, setAliasError] = useState<unknown>();
  const [error, setError] = useState<unknown>();
  const [busy, setBusy] = useState<'save' | 'test'>();
  const [result, setResult] = useState<RemoteGatewayTestResultDTO>();
  const test = useRef<AbortController>();
  const id = useId();
  const hostOptions = choices.filter(item => item.label.toLowerCase().includes((hostQuery ?? '').toLowerCase()));
  const hostListOpen = hostQuery !== null && !busy && !signal.aborted;
  const selectHost = (item: SshConnectionOption) => {
    const host = item.ssh_config_host!;
    resetTest(); setForm({ ...form, host }); setAlias(host); setHostQuery(null);
  };
  const changedElsewhere = !!baseline && baseline.configuration_revision !== existing?.configuration_revision;
  const resetTest = () => { test.current?.abort(); setResult(undefined); setError(undefined); };
  useEffect(() => {
    hostList.current?.querySelectorAll('[role="option"]')[activeHost]?.scrollIntoView({ block: 'nearest' });
  }, [activeHost, hostQuery]);
  useEffect(() => () => test.current?.abort(), []);
  useEffect(() => {
    const controller = new AbortController(), requestSignal = AbortSignal.any([controller.signal, signal]);
    setLoading(true); setListError(undefined);
    listGatewaySshConnections(apiPort, requestSignal).then(value => {
      if (requestSignal.aborted) return;
      setChoices(value.items.filter(item => item.source === 'ssh_config')); setConfigPath(value.config_path);
    }, cause => { if (!requestSignal.aborted) setListError(cause); }).finally(() => { if (!requestSignal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [apiPort, signal, aliasesVersion]);
  useEffect(() => {
    setResolved(undefined); setAliasError(undefined);
    if (!alias) return;
    const controller = new AbortController(), requestSignal = AbortSignal.any([controller.signal, signal]);
    resolveGatewaySshAlias(apiPort, alias, requestSignal).then(value => {
      if (!requestSignal.aborted) { setResolved(value); setAliasError(undefined); }
    }, cause => { if (!requestSignal.aborted) setAliasError(cause); });
    return () => controller.abort();
  }, [apiPort, alias, signal, aliasesVersion]);
  const connection = (): AddRemoteGatewayConnectionRequest => manual ? buildManualSshConnectionRequest(form)
    : buildSelectedSshConnectionRequest({ connection_id: `ssh-config:${alias}`, source: 'ssh_config', label: alias, ssh_config_host: alias || undefined }, form.remoteGatewayPort);
  const sourceChanged = () => !baseline || alias !== (baseline.ssh_config_host ?? '')
    || form.remoteGatewayPort !== String(baseline.remote_gateway_port) || manual && (form.host !== baseline.host
      || form.port !== String(baseline.port) || form.username !== baseline.username || form.privateKeyPath !== (baseline.private_key_path ?? ''));
  const save = async () => {
    setError(undefined);
    try {
      const name = form.name.trim() || (manual ? form.host.trim() : alias);
      if (!name) throw new Error(t('gateway.connections.nameRequired'));
      const payload = sourceChanged() ? connection() : undefined;
      setBusy('save'); await onSave(name, payload, baseline?.configuration_revision);
    } catch (cause) { if (!signal.aborted) setError(cause); }
    finally { if (!signal.aborted) setBusy(undefined); }
  };
  const probe = async () => {
    resetTest();
    const controller = new AbortController(); test.current = controller;
    const requestSignal = AbortSignal.any([controller.signal, signal]);
    try {
      const payload = connection(); setBusy('test');
      const value = await testRemoteGatewayConnection(apiPort, { connection: { ...payload, name: payload.name ?? undefined }, gateway_connection_id: baseline?.gateway_connection_id }, requestSignal);
      if (!requestSignal.aborted) setResult(value);
    } catch (cause) { if (!requestSignal.aborted) setError(cause); }
    finally { if (test.current === controller && !signal.aborted) setBusy(undefined); }
  };
  const field = (key: keyof ManualSshForm, label: string, required = true) => <label data-user-only={key === 'privateKeyPath' ? "" : undefined} htmlFor={`${id}-${key}`}>{label}
    <input id={`${id}-${key}`} required={required} value={form[key]} disabled={signal.aborted || !!busy} autoComplete="off"
      onChange={event => { if (key !== 'name') resetTest(); setForm({ ...form, [key]: event.target.value }); }} /></label>;
  return <form className="gateway-connection-editor" tabIndex={-1} onSubmit={event => { event.preventDefault(); void save(); }} aria-busy={!!busy}>
    {changedElsewhere ? <p role="status">{t('gateway.connections.changedElsewhere')} <button type="button" disabled={signal.aborted || !!busy || !existing} onClick={onReload}>{t('gateway.connections.reloadDraft')}</button></p> : null}
    {field('name', t('gateway.connection.connectionName'), false)}
    <label htmlFor={`${id}-host`}>{t('gateway.connection.sshHost')}</label>
    <div ref={hostAnchor} className="gateway-ssh-host-input">
      <input id={`${id}-host`} role="combobox" value={form.host} required autoComplete="off" aria-autocomplete="list"
        aria-expanded={hostListOpen} aria-controls={hostListOpen ? `${id}-hosts` : undefined}
        aria-activedescendant={hostListOpen && hostOptions[activeHost] ? `${id}-host-${activeHost}` : undefined}
        placeholder={t('gateway.connections.sshHostPlaceholder')} disabled={signal.aborted || !!busy}
        onFocus={() => { setHostQuery(''); setActiveHost(-1); }} onBlur={() => setHostQuery(null)}
        onChange={event => {
          const host = event.target.value;
          resetTest(); setForm({ ...form, host }); setHostQuery(host.trim()); setActiveHost(-1);
          setAlias(choices.find(item => item.ssh_config_host === host.trim())?.ssh_config_host ?? '');
        }} onKeyDown={event => {
          if (event.nativeEvent.isComposing) return;
          if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            if (!hostListOpen) { setHostQuery(''); setActiveHost(event.key === 'ArrowDown' ? 0 : choices.length - 1); }
            else setActiveHost(index => Math.max(0, Math.min(hostOptions.length - 1, index + (event.key === 'ArrowDown' ? 1 : -1))));
          } else if (event.key === 'Enter' && hostListOpen) {
            event.preventDefault();
            if (hostOptions[activeHost]) selectHost(hostOptions[activeHost]); else setHostQuery(null);
          } else if (event.key === 'Escape' && hostListOpen) {
            event.preventDefault(); event.stopPropagation(); setHostQuery(null);
          } else if (event.key === 'Tab') setHostQuery(null);
        }} />
      <button type="button" tabIndex={-1} aria-label={t('gateway.connection.selectSshConnection')} aria-haspopup="listbox"
        aria-expanded={hostListOpen} disabled={signal.aborted || !!busy} onMouseDown={event => event.preventDefault()}
        onClick={() => { hostAnchor.current?.querySelector('input')?.focus(); setHostQuery(hostListOpen ? null : ''); setActiveHost(-1); }}>
        <span className="codicon codicon-chevron-down" aria-hidden="true" />
      </button>
    </div>
    <AnchoredOverlay open={hostListOpen} anchorRef={hostAnchor} offset={2} manageFocus initialFocus={-1} onClose={() => setHostQuery(null)}>
      <div id={`${id}-hosts`} ref={hostList} role="listbox" aria-label={t('gateway.connection.sshHost')}
        className="gateway-ssh-host-options" style={{ width: hostAnchor.current?.getBoundingClientRect().width }}>
        {hostOptions.map((item, index) => <button key={item.connection_id} type="button" tabIndex={-1} role="option"
          id={`${id}-host-${index}`} aria-selected={activeHost === index} onMouseDown={event => event.preventDefault()}
          onMouseMove={() => setActiveHost(index)} onClick={() => selectHost(item)}>{item.label}</button>)}
        {loading ? <small role="status">{t('gateway.connections.loadingAliases')}</small>
          : !hostOptions.length ? <small>{t('gateway.connections.sshHostPlaceholder')}</small> : null}
      </div>
    </AnchoredOverlay>
    <small>{t('gateway.connections.sshConfigOrigin', configPath || '~/.ssh/config')}</small>
    <div className="gateway-alias-actions">
      <button type="button" className="gateway-connection-text-action" disabled={signal.aborted || !!busy || loading} onClick={() => { resetTest(); setAliasesVersion(value => value + 1); }}><BusyLabel busy={loading} label={t('gateway.connections.refreshAliases')} progress={t('gateway.connections.loadingAliases')} /></button>
      {resolved && <small>{resolved.username}@{resolved.host}:{resolved.port}</small>}
      {!loading && !choices.length && !listError && <small>{t('gateway.connections.noAliases')}</small>}
    </div>
    {Boolean(error || listError || aliasError) && <div className="gateway-connection-problem"><PanelFeedback
      message={[error, listError, aliasError].filter(Boolean).map(value => errorSummary(value)).join('\n')} /></div>}
    {manual && form.host.trim() ? <>{field('username', t('gateway.connection.username'))}
      {field('privateKeyPath', t('gateway.connection.privateKeyPath'))}
      <details><summary>{t('gateway.connections.sshAdvanced')}</summary>{field('port', t('gateway.connection.sshPort'))}</details></> : null}
    {field('remoteGatewayPort', t('gateway.connection.remoteGatewayPort'))}
    <small>{t('gateway.connections.authenticationHint')}</small>
    <div className="gateway-connection-form-actions">
      <button type="submit" data-user-only={sourceChanged() ? "" : undefined} className="primary" disabled={signal.aborted || !!busy || changedElsewhere}><BusyLabel busy={busy === 'save'} label={t(baseline ? 'gateway.connections.save' : 'gateway.connections.addAndConnect')} progress={t('gateway.connections.saving')} /></button>
      <button type="button" data-user-only="" disabled={signal.aborted || !!busy} onClick={() => void probe()}><BusyLabel busy={busy === 'test'} label={t('gateway.connections.test')} progress={t('gateway.connections.testing')} /></button>
      {busy === 'test' ? <button type="button" onClick={() => { test.current?.abort(); setBusy(undefined); }}>{t('gateway.connection.cancel')}</button>
        : <button type="button" disabled={signal.aborted || !!busy} onClick={onCancel}>{t('gateway.connection.cancel')}</button>}
    </div>
    {result ? <div data-user-only="" className="gateway-connection-test" role="status"><dl>{result.stages.map(stage => <div key={stage.stage}>
      <dt>{t(`gateway.connections.stage.${stage.stage}`)}</dt><dd><span className={`codicon codicon-${stage.status === 'passed' ? 'pass' : stage.status === 'failed' ? 'error' : 'circle-slash'}`} aria-hidden="true" /> {stage.detail} <small>{stage.elapsed_ms} ms</small></dd>
    </div>)}</dl><small>{t('gateway.connections.testSnapshot', result.elapsed_ms)}</small></div> : null}
  </form>;
}
