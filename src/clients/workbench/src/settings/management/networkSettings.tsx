import { useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import { workspaceContext } from '../../workspace/workspaceContext.js';
import { sourceDocumentPath, workspaceSourceInfo } from '../sources/sourceOwner.js';
import { ConfigurationProxyFields, type ChooseProxyCredential } from '../../../../web/src/components/settings/ConfigurationProxyFields.js';
import { definitionObject, definitionValue, localProfilePath } from '../../../../web/src/components/settings/configurationDefinition.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import type { INotificationService } from '../../../upstream/src/vs/platform/notification/common/notification.js';
import type { SourceSettings } from '../sources/editor.js';

export function networkSettings(source: SourceSettings, check: () => void, notifications: INotificationService, chooseCredential: ChooseProxyCredential) {
  try {
    const draft = source.readDraft(), path = ['network', 'proxy'];
    const local = definitionValue(draft, ['settings', ...path]);
    const inherited = definitionValue(source.document.source_inherited, path);
    return <div className="settings-form-content settings-network-content">
      <ConfigurationProxyFields onChooseCredential={chooseCredential} key={source.resource.toString()}
        local={local === undefined ? undefined : definitionObject(local)}
        inherited={inherited === undefined ? undefined : definitionObject(inherited)}
        disabled={!source.document.writable} allowInherit={typeof draft.extends === 'string'}
        onChange={value => {
          try { check(); source.editPath(path, value); }
          catch (error) { notifications.error(errorSummary(error)); }
        }} />
      {source.location.workspace_id && <ToolNetwork key={'tools:' + source.resource.toString()} {...{ source, draft, check, notifications, chooseCredential }} />}
    </div>;
  } catch (error) {
    return <div className="settings-form-content settings-network-content"><p className="bkyd-error-notice" role="alert">{errorSummary(error)}</p></div>;
  }
}

const tools = ['web_search', 'fetch_webpage', 'openBrowserPage'] as const;
const path = ['tooling', 'network'];
const builtin = ['workspace', 'direct', 'environment', 'native'];
const label = (key: string) => t(`settings.toolNetwork.${key}`);

function ToolNetwork({ source, draft, check, notifications, chooseCredential }: {
  source: SourceSettings; draft: Record<string, unknown>; check: () => void;
  notifications: INotificationService; chooseCredential: ChooseProxyCredential;
}) {
  const [id, setId] = useState('');
  const [existing, setExisting] = useState('');
  const document = source.document;
  if (!('tool_network' in document) || !document.tool_network) {
    return <p role="status">{label('unavailable')}</p>;
  }
  const base = sourceDocumentPath(source.location, path);
  const local = definitionObject(definitionValue(draft, base));
  const parent = definitionObject(definitionValue(document.source_inherited, path));
  const localProfiles = definitionObject(local.profiles);
  const profiles = { ...definitionObject(parent.profiles), ...localProfiles };
  const active = definitionObject(document.tool_network.profiles);
  const target = workspaceContext.getSnapshot().workspaces.find(item =>
    item.gateway_id === document.gateway_id && item.workspace_id === document.workspace_id);
  const sourceName = (key: string) => workspaceSourceInfo(document.layers.find(layer => layer.source_key === key)?.layer ?? '')?.label
    ?? (key === document.source_key ? source.location.name : key);
  const nodes = definitionObject(draft.profiles);
  const disabled = !document.writable;
  const name = (key: string) => builtin.includes(key)
    ? (key === 'direct' || key === 'environment' ? t(`configuration.node.proxy.${key}`) : label(key))
    : String(definitionObject(profiles[key] ?? active[key]).label || key);
  const description = (info: Record<string, unknown>) => {
    if (info.unavailable) return label('unavailable');
    if (info.authenticated) return label('auth');
    const addresses = Object.entries(definitionObject(info.addresses));
    return addresses.map(([scheme, address]) => scheme === 'all' ? String(address) : scheme.toUpperCase() + ' · ' + address).join(' · ')
      || (info.mode ? name(String(info.mode)) : label('pending'));
  };
  const edit = (edits: Parameters<SourceSettings['editDocumentPaths']>[0]) => {
    try { check(); source.editDocumentPaths(edits); return true; }
    catch (error) { notifications.error(errorSummary(error)); return false; }
  };
  const add = () => {
    if (!/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$/.test(id) || builtin.includes(id) || id in localProfiles || (!existing && id in nodes)) {
      notifications.error(label('error')); return;
    }
    const ref = encodeURIComponent((existing || id).replaceAll('~', '~0').replaceAll('/', '~1'));
    if (edit([
      ...(!existing ? [{ path: ['profiles', id], value: { settings: { network: { proxy: { mode: 'direct' } } } } }] : []),
      { path: [...base, 'profiles', id], value: { label: id, config_ref: '#/profiles/' + ref } },
    ])) { setId(''); setExisting(''); }
  };
  return <section className="settings-tool-network">
    <h3>{label('title')}</h3>
    <p>{t('settings.toolNetwork.target', target?.name ?? document.workspace_id)} · {label('untested')}</p>
    {document.status?.pending_revision != null && document.status.state !== 'active' && <p role="status">{label('pending')}</p>}
    <div className="settings-tool-routes">{tools.map(tool => {
      const browser = tool === 'openBrowserPage';
      const selected = String(definitionObject(local.defaults)[tool] ?? '');
      const inherited = String(definitionObject(parent.defaults)[tool] ?? (browser ? 'native' : 'workspace'));
      const effective = String(definitionObject(document.tool_network?.defaults)[tool]);
      const origin = document.active_origins.find(item => item.path === '/tooling/network/defaults/' + tool);
      const keys = [...builtin.filter(key => browser || key !== 'native'), ...Object.keys(profiles)];
      const unsupported = (key: string) => Boolean(definitionObject(active[key]).unavailable
        || (browser && definitionObject(active[key]).browser_unavailable));
      return <label key={tool} className="configuration-entity-field">
        {label(tool)}
        <select data-network-tool={tool} disabled={disabled} value={selected}
          onChange={event => edit([{ path: [...base, 'defaults', tool], value: event.target.value || undefined }])}>
          <option value="">{t('settings.toolNetwork.inherit', name(inherited))}</option>
          {selected && !keys.includes(selected) && <option disabled value={selected}>{t('settings.toolNetwork.missing', selected)}</option>}
          {keys.map(key => <option key={key} value={key} disabled={unsupported(key)}>{name(key)}{name(key) !== key && !builtin.includes(key) ? ' · ' + key : ''}</option>)}
        </select>
        <small>{t('settings.toolNetwork.active', name(effective), origin ? sourceName(origin.source_key) : t('configuration.entities.defaultValue'))}</small>
      </label>;
    })}</div>
    <p>{label('hint')}</p>
    {['workspace', 'environment'].map(key => <details key={key}>
      <summary>{name(key)}</summary>
      <p>{description(definitionObject(active[key]))}</p>
    </details>)}
    {Object.keys(active).some(key => definitionObject(active[key]).browser_unavailable) && <p>{label('unsupported')}</p>}
    {Object.entries(profiles).map(([key, entry]) => {
      const route = definitionObject(entry);
      const info = definitionObject(active[key]);
      const own = Object.hasOwn(localProfiles, key);
      const profile = own && localProfilePath(route.config_ref);
      const proxyPath = profile && [...profile, 'settings', 'network', 'proxy'];
      const proxy = proxyPath && definitionValue(draft, proxyPath);
      return <details key={key} data-network-profile={key}>
        <summary>{name(key)}{name(key) !== key && ' · ' + key}</summary>
        <p>{sourceName(String(info.source_key ?? document.source_key))} · {description(info)}</p>
        {own && <>
          <label className="configuration-entity-field">{t('configuration.entities.name')}
            <input disabled={disabled} value={String(route.label ?? '')} onChange={event =>
              edit([{ path: [...base, 'profiles', key, 'label'], value: event.target.value }])} />
          </label>
          {proxyPath && profile && Object.hasOwn(nodes, profile[1]) && <ConfigurationProxyFields
            disabled={disabled} onChooseCredential={chooseCredential} allowInherit={typeof definitionValue(draft, [...profile, 'extends']) === 'string'}
            local={proxy === undefined ? undefined : definitionObject(proxy)} onChange={value => edit([{ path: proxyPath, value }])} />}
          <p>{label('shared')}</p>
          <button type="button" disabled={disabled} onClick={() => edit([{ path: [...base, 'profiles', key], value: undefined }])}>{label('remove')}</button>
        </>}
      </details>;
    })}
    {!disabled && <details>
      <summary>{label('new')}</summary>
      <label className="configuration-entity-field">{label('name')}
        <input value={id} onChange={event => setId(event.target.value)} maxLength={64} />
      </label>
      <label className="configuration-entity-field">{label('ref')}
        <select value={existing} onChange={event => setExisting(event.target.value)}>
          <option value="">{label('create')}</option>
          {Object.keys(nodes).map(key => <option key={key} value={key}>{key}</option>)}
        </select>
      </label>
      <button type="button" disabled={!id} onClick={add}>{label('new')}</button>
    </details>}
    <p>{label('shell')}</p>
  </section>;
}
