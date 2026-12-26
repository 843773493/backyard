import { useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';

type ProxyDefinition = Record<string, unknown>;
export type ChooseProxyCredential = (target: string, username: string, apply: (reference: string) => void) => void;
const proxyModes = ['environment', 'direct', 'explicit'] as const;
const bypassHosts = (input: string) => input.split(',').map(host => host.trim()).filter(Boolean);

/** proxy 是 schema 声明的原子块，模式切换和字段编辑都提交完整本地块。 */
export function ConfigurationProxyFields({ local, inherited, disabled, allowInherit = true, onChooseCredential, onChange }: {
  local?: ProxyDefinition; inherited?: ProxyDefinition; disabled: boolean; allowInherit?: boolean;
  onChooseCredential?: ChooseProxyCredential;
  onChange: (value: ProxyDefinition | undefined) => void;
}) {
  const value = local ?? inherited;
  const mode = typeof local?.mode === 'string' ? local.mode : '';
  const inheritedMode = proxyModes.find(mode => mode === inherited?.mode);
  const bypass = Array.isArray(value?.bypass) ? value.bypass.join(', ') : '';
  const [bypassInput, setBypassInput] = useState<string>();
  const auth = value?.auth && typeof value.auth === 'object' ? value.auth as ProxyDefinition : undefined;
  const field = (label: string, key: string, current: unknown, change: (text: string) => void) => <label className="configuration-entity-field">
    {label}<input disabled={disabled} value={typeof current === 'string' ? current : ''} data-proxy-field={key}
      onChange={event => change(event.target.value)} />
  </label>;
  return <section className="configuration-proxy-fields">
    <label className="configuration-entity-field">{t('configuration.node.proxy')}
      <select disabled={disabled} value={mode} onChange={event => onChange(event.target.value
        ? { mode: event.target.value, ...(event.target.value === 'explicit' ? { url: '' } : {}) } : undefined)}>
        {allowInherit ? <option value="" disabled={local === undefined}>{t('configuration.entities.defaultValue')}</option> : null}
        {proxyModes.map(mode => <option key={mode} value={mode}>{t(`configuration.node.proxy.${mode}`)}</option>)}
      </select>
    </label>
    {!local && inheritedMode ? <p>{t('configuration.entities.inheritedValue', t(`configuration.node.proxy.${inheritedMode}`))}</p> : null}
    {value?.mode === 'explicit' ? <>
      {field(t('configuration.node.proxyUrl'), 'url', value.url, url => onChange({ ...value, url }))}
      {!value.url ? <p>{t('configuration.node.proxyUrlExample', 'http://127.0.0.1:8080')}</p> : null}
      <label className="configuration-entity-field">{t('configuration.node.proxyBypass')}
        <input disabled={disabled} data-proxy-field="bypass" value={bypassInput !== undefined && bypassHosts(bypassInput).join(', ') === bypass ? bypassInput : bypass}
          onBlur={() => setBypassInput(undefined)} onChange={event => {
            const input = event.target.value;
            setBypassInput(input);
            const hosts = bypassHosts(input);
            if (hosts.join(', ') !== bypass) onChange({ ...value, bypass: hosts });
          }} />
      </label>
      <label className="configuration-entity-field configuration-proxy-auth"><input type="checkbox" disabled={disabled} checked={Boolean(auth)}
        onChange={event => { const { auth: _auth, ...rest } = value; onChange(event.target.checked ? { ...rest, auth: { username: '', password: '' } } : rest); }} />
        {t('configuration.node.proxyAuth')}</label>
      {auth ? <>
        {field(t('configuration.node.proxyUsername'), 'username', auth.username, username => onChange({ ...value, auth: { ...auth, username } }))}
        <div className="configuration-credential-controls">
          <span>{typeof auth.password === 'string' && /^secret:sec_[0-9a-f]{32}$/.test(auth.password)
            ? auth.password : t('configuration.entities.credentialMissing')}</span>
          <button type="button" disabled={disabled || !onChooseCredential || !value.url || !auth.username}
            onClick={() => onChooseCredential?.(String(value.url), String(auth.username),
              password => onChange({ ...value, auth: { ...auth, password } }))}>{t('settings.secrets.proxy')}</button>
        </div>
      </> : null}
    </> : null}
    <p>{t('configuration.node.networkScope')}</p>
  </section>;
}
