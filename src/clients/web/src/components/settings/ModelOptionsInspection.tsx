import TooltipButton, { TooltipText } from '../overlays/TooltipButton.js';
import PanelFeedback from '../feedback/PanelFeedback.js';
import { ActionButton } from '../feedback/ActionButton.js';
import { useEffect, useRef, useState } from 'react';
import { t } from '../../../../shared/core/i18n/index.js';
import type { ConfigActiveOptionsInspectionDTO, ConfigSourcePreflightDTO } from '../../types/protocol_generated/boxteam/workspace/v2/public.js';
import type { ConfigurationSelector } from './configurationDefinition.js';
import { errorSummary } from '../../utils/errorMessage.js';

export type ConfigurationOptionsReceipt = ConfigSourcePreflightDTO | ConfigActiveOptionsInspectionDTO;

/** 只展示原来源预检的版本化回执，编辑时不在前端重算或自动重测。 */
export function ModelOptionsInspection({ modelRef, version, inspect, onOpenSource }: {
  modelRef: ConfigurationSelector; version: number;
  inspect: (modelRef: ConfigurationSelector, signal: AbortSignal) => Promise<ConfigurationOptionsReceipt>;
  onOpenSource: (sourceKey: string, definitionPath: string) => void;
}) {
  const [receipt, setReceipt] = useState<{ version: number; data: ConfigurationOptionsReceipt }>();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>();
  const request = useRef<AbortController>();
  useEffect(() => {
    setLoading(false); setError(undefined);
    return () => { request.current?.abort(); request.current = undefined; };
  }, [version, modelRef.provider_id, modelRef.model_id]);
  const run = async () => {
    request.current?.abort();
    const controller = new AbortController(); request.current = controller;
    setLoading(true); setError(undefined);
    try {
      const data = await inspect(modelRef, controller.signal);
      if (!controller.signal.aborted) setReceipt({ version, data });
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause);
    } finally {
      if (request.current === controller) { request.current = undefined; setLoading(false); }
    }
  };
  const inspected = modelRef.model_id === undefined ? receipt?.data.provider_options : receipt?.data.model_options;
  const current = inspected && ('provider_id' in inspected ? inspected.provider_id === modelRef.provider_id
    : inspected.model_ref?.provider_id === modelRef.provider_id && inspected.model_ref.model_id === modelRef.model_id) ? receipt : undefined;
  return <section className="configuration-model-inspection">
    <h4>{t('configuration.inspect.title')}</h4>
    <p>{t('configuration.inspect.boundary')}</p>
    <div className="configuration-inspection-actions">
      <ActionButton busy={loading} label={t('configuration.inspect.run')} progress={t('configuration.inspect.loading')} onClick={() => void run()} />
      {error ? <PanelFeedback message={errorSummary(error)} /> : null}
    </div>
    {current ? <>
      <p role="status">{t(current.version !== version ? 'configuration.inspect.stale'
        : 'active_digest' in current.data ? 'configuration.inspect.published' : 'configuration.inspect.current')}</p>
      {('active_digest' in current.data ? ['active'] as const : ['draft', 'active'] as const).map(kind => {
        const data = current.data;
        const options = modelRef.model_id === undefined
          ? kind === 'draft' || 'active_digest' in data ? data.provider_options : data.active_provider_options
          : kind === 'draft' || 'active_digest' in data ? data.model_options : data.active_model_options;
        return <section key={kind} data-model-options={kind}>
          <h5>{t(`configuration.inspect.${kind}`)}</h5>
          {kind === 'active' ? <p>{t('configuration.inspect.activeRevision', 'active_digest' in data ? data.active_revision : data.document?.active_revision ?? '')}</p> : null}
          {options ? <>
            <dl><dt>{t('configuration.inspect.endpoint')}</dt><dd><code>{options.options?.endpoint}</code></dd>
              <dt>{t('configuration.inspect.protocol')}</dt><dd><code>{options.options?.api_mode?.protocol}</code></dd>
              <dt>{t('configuration.inspect.catalogUrl')}</dt><dd><code>{options.catalog_url ?? t('configuration.inspect.noCatalog')}</code></dd></dl>
            <p>{t('configuration.node.reference')} <code>{options.config_ref}</code></p>
            <ol>{options.chain.map(node => <li key={node.node_id}>
              <SourceLocation sourceKey={node.source_key} path={node.definition_path} uri={node.source_uri}
                onOpen={node.source_uri ? onOpenSource : undefined} />
            </li>)}</ol>
            <details><summary>{t('configuration.node.local')}</summary><pre>{JSON.stringify(options.local_settings, null, 2)}</pre></details>
            <details><summary>{t('configuration.node.inherited')}</summary><pre>{JSON.stringify(options.inherited_settings, null, 2)}</pre></details>
            <details><summary>{t('configuration.node.network')}</summary><pre>{JSON.stringify(options.network, null, 2)}</pre></details>
            <pre>{JSON.stringify(options.options, null, 2)}</pre>
            <details><summary>{t('configuration.inspect.origins')}</summary>
              <table><thead><tr><th>{t('configuration.inspect.field')}</th><th>{t('configuration.inspect.definition')}</th><th>{t('configuration.inspect.source')}</th></tr></thead>
                <tbody>{options.origins.map(origin => <tr key={origin.path}>
                  <td><code>{origin.path}</code></td>
                  <td>{t(origin.definition === 'catalog' ? 'configuration.origin.catalog'
                    : origin.definition === 'builtin' ? 'configuration.origin.builtin' : 'configuration.origin.file')}</td>
                  <td><SourceLocation sourceKey={origin.source_key} path={origin.definition_path}
                    uri={options.chain.find(node => node.node_id === origin.node_id)?.source_uri}
                    onOpen={origin.definition === 'node' ? onOpenSource : undefined} /></td>
                </tr>)}</tbody></table>
            </details>
          </> : <p>{t('configuration.inspect.notActive')}</p>}
        </section>;
      })}
    </> : null}
  </section>;
}

// URI 标识逻辑来源，只有已知的发行配置才有固定文件名。
const sourceFiles = new Map([
  ['inline', 'workspace_inline.jsonc'],
  ['workspace_mutable_override', 'workspace.jsonc'],
  ['workspace_local_mutable_override', 'workspace_local.jsonc'],
  ['workspace_root_mutable_override', '.boxteam/workspace.jsonc'],
]);

function SourceLocation({ sourceKey, path, uri, onOpen }: {
  sourceKey: string; path: string; uri?: string; onOpen?: (key: string, path: string) => void;
}) {
  const tooltip = [uri ?? sourceKey, path].filter(Boolean).join('\n');
  const label = <>{sourceFiles.get(sourceKey) ?? sourceKey} <code>{path}</code></>;
  return onOpen ? <TooltipButton type="button" tooltip={tooltip} onClick={() => onOpen(sourceKey, path)}>{label}</TooltipButton>
    : <TooltipText tooltip={tooltip}>{label}</TooltipText>;
}
