import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { useEffect, useState } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import { EditorPane } from '../../upstream/src/vs/workbench/browser/parts/editor/editorPane.js';
import { EditorInput } from '../../upstream/src/vs/workbench/common/editor/editorInput.js';
import { EditorExtensions, type IEditorOpenContext } from '../../upstream/src/vs/workbench/common/editor.js';
import { EditorPaneDescriptor, type IEditorPaneRegistry } from '../../upstream/src/vs/workbench/browser/editor.js';
import { SyncDescriptor } from '../../upstream/src/vs/platform/instantiation/common/descriptors.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import type { IEditorOptions } from '../../upstream/src/vs/platform/editor/common/editor.js';
import { IEditorGroup } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { ITelemetryService } from '../../upstream/src/vs/platform/telemetry/common/telemetry.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { IStorageService } from '../../upstream/src/vs/platform/storage/common/storage.js';
import { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { CancellationError } from '../../upstream/src/vs/base/common/errors.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { Dimension } from '../../upstream/src/vs/base/browser/dom.js';
import type { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import type { McpServerDefinitionDTO, McpServerDTO, McpServiceReferenceDTO } from '@backyard/protocol/json/workspace/v2/public';
import type { PluginInventoryResultDTO, PluginRuntimeStatusDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { gateway } from '../workspace/agentApi.js';
import { ReactSurface } from '../react/surface.js';
import { chooseDesktop, changeRegistration, RegistrationUnknown, registrationActions } from './configuration.js';
import { openWorkspaceMcpServerCommand } from './service.js';
import type { McpWorkspaceRequestTarget } from './catalog.js';
import styles from './registrationEditor.css?text';

export class RegistrationInput extends EditorInput {
  static readonly ID = 'backyard.mcp.registration';
  readonly resource = undefined;
  constructor(readonly route: McpWorkspaceRequestTarget, readonly entry: string, readonly owner: string,
    readonly server?: McpServerDTO, readonly templateName?: string) { super(); }
  get typeId() { return RegistrationInput.ID; }
  override getName() { return this.server ? registrationActions.edit : registrationActions.register; }
  override getDescription() { return this.owner; }
}

class RegistrationPane extends EditorPane {
  static readonly ID = 'backyard.mcp.registrationPane';
  private container!: HTMLElement;
  private surface?: ReactSurface;
  constructor(group: IEditorGroup,
    @IInstantiationService private readonly instantiation: IInstantiationService, @ITelemetryService telemetry: ITelemetryService, @IThemeService themes: IThemeService,
    @IStorageService storage: IStorageService, @IDialogService private readonly dialogs: IDialogService,
    @IQuickInputService private readonly quick: IQuickInputService,
    @ICommandService private readonly commands: ICommandService) { super(RegistrationPane.ID, group, telemetry, themes, storage); }
  protected override createEditor(parent: HTMLElement) {
    this.container = parent.ownerDocument.createElement('section');
    parent.append(this.container);
  }
  override async setInput(input: RegistrationInput, options: IEditorOptions | undefined, context: IEditorOpenContext, token: CancellationToken) {
    this.clearInput();
    await super.setInput(input, options, context, token);
    if (token.isCancellationRequested || this.input !== input) return;
    this.surface = this.instantiation.createInstance(ReactSurface, this.container, [styles], undefined);
    this.surface.render(<RegistrationForm input={input} quick={this.quick} dialogs={this.dialogs} commands={this.commands}
      close={() => this.group.closeEditor(input)} />);
  }
  override layout(size: Dimension) { this.container.style.height = `${size.height}px`; }
  override focus() { this.surface?.focus('.mcp-registration select'); }
  override clearInput() { this.surface?.dispose(); this.surface = undefined; super.clearInput(); }
  override dispose() { this.clearInput(); super.dispose(); }
}

Registry.as<IEditorPaneRegistry>(EditorExtensions.EditorPane).registerEditorPane(
  EditorPaneDescriptor.create(RegistrationPane, RegistrationPane.ID, registrationActions.register), [new SyncDescriptor(RegistrationInput)]);

async function loadServices(route: McpWorkspaceRequestTarget, signal: AbortSignal): Promise<McpServiceReferenceDTO[]> {
  const { gateway_id, gateway_connection_id, workspace_id } = route;
  const target = { gateway_id, gateway_connection_id };
  const options = { method: 'POST', target, body: JSON.stringify(target), signal };
  const [inventory, runtime] = await Promise.all([
    gateway.request<PluginInventoryResultDTO>('/api/gateway/service-plugins/inventory', options),
    gateway.request<PluginRuntimeStatusDTO>('/api/gateway/service-plugins/status', options),
  ]);
  return inventory.packages.flatMap(({ manifest }) => manifest?.plugins.flatMap(plugin => {
    const scope = plugin.instance_scope === 'workspace' ? workspace_id : undefined;
    // 已绑定的休眠工作区服务可以被显式配置；只读选择不触发实例启动。
    if (!runtime.plugins.some(slot => (slot.state === 'ready' || (scope && slot.state === 'sleeping')) &&
      slot.binding?.package_id === manifest.package_id &&
      slot.binding.package_version === manifest.version && slot.binding.plugin_id === plugin.id &&
      (slot.binding.workspace_id ?? undefined) === scope)) return [];
    return (plugin.contributes?.services ?? []).filter(item => item.service_type === 'mcp' && item.protocol === 'streamable-http')
      .map(item => ({ gateway_id, workspace_id: scope, package_id: manifest.package_id,
        package_version: manifest.version, plugin_id: plugin.id, service_id: item.service_id }));
  }) ?? []);
}

const serviceKey = (service: McpServiceReferenceDTO) =>
  `${service.package_id}@${service.package_version} · ${service.plugin_id}/${service.service_id}`;

function RegistrationForm({ input, quick, dialogs, commands, close }: {
  input: RegistrationInput; quick: IQuickInputService; dialogs: IDialogService; commands: ICommandService; close: () => Promise<boolean>;
}) {
  const { route, server } = input;
  const initial = server?.definition;
  const [transport, setTransport] = useState(initial?.transport ?? 'streamable_http');
  const [services, setServices] = useState<McpServiceReferenceDTO[]>();
  const [desktop, setDesktop] = useState<Awaited<ReturnType<typeof chooseDesktop>>>();
  const [controller] = useState(() => new AbortController());
  useEffect(() => () => controller.abort(), [controller]);
  const [privateFields, setPrivateFields] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [locked, setLocked] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    if (transport === 'streamable_http') return;
    const controller = new AbortController();
    loadServices(route, controller.signal).then(items => {
      if (!controller.signal.aborted) setServices(items);
    }, cause => { if (!controller.signal.aborted) setError(errorMessage(cause)); });
    return () => controller.abort();
  }, [route, transport]);
  const choices = services?.filter(service => transport !== 'stdio' ||
    (service.package_id === 'backyard.mcp-stdio' && service.plugin_id === 'stdio' && service.service_id === 'mcp'));
  return <form className="mcp-registration" autoComplete="off" onSubmit={async event => {
    event.preventDefault();
    if (busy || locked) return;
    const data = new FormData(event.currentTarget);
    const value = (key: string) => String(data.get(key) ?? '');
    setBusy(true);
    setError('');
    const secrets = new Map<string, string>();
    try {
      const definition: McpServerDefinitionDTO = { transport, enabled: data.has('enabled'),
        display_name: value('displayName').trim() || undefined, args: [], env: {}, headers: {}, plain_headers: {} };
      if (transport === 'streamable_http') {
        definition.url = value('url');
        definition.redirect_uri = value('redirect') || undefined;
        definition.plain_headers = parseAssignments(value('plainHeaders'));
        const names = new Set<string>();
        const checkName = (name: string) => {
          if (name.length > 256 || !/^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/.test(name)) throw new Error(t('workbench.mcp.headerNameInvalid'));
          if (names.has(name.toLowerCase())) throw new Error(t('workbench.mcp.headerNameDuplicate'));
          names.add(name.toLowerCase());
        };
        for (const name of Object.keys(definition.plain_headers)) checkName(name);
        for (const [name, ref] of Object.entries(initial?.headers ?? {})) {
          if (!data.has('keep:' + name)) continue;
          if (ref.endpoint !== definition.url) throw new Error(t('workbench.mcp.rebindHeader'));
          checkName(name);
          definition.headers[name] = ref;
        }
        for (const id of privateFields) {
          const name = value('key:' + id);
          checkName(name);
          secrets.set(name, value('secret:' + id));
        }
      } else {
        const service = desktop?.service ?? choices?.find(item => serviceKey(item) === value('service'));
        if (!service) throw new Error(t('workbench.mcp.noPluginService'));
        definition.service = service;
        if (transport === 'stdio') {
          definition.command = value('command');
          definition.cwd = value('cwd') || undefined;
          definition.args = value('args') ? value('args').split('\n') : [];
          definition.env = parseAssignments(value('env'));
        }
      }
      const saved = await changeRegistration(route, input.entry, dialogs, server ? 'edit' : 'register', {
        definition, service_route: definition.enabled ? desktop?.route : undefined, server_id: server?.server_id ?? (value('id') || undefined), registration_id: server?.registration_id,
        persistent: server?.persistent ?? data.has('persistent'),
      }, secrets);
      if (!saved) return;
      setLocked(true);
      try {
        await commands.executeCommand(openWorkspaceMcpServerCommand, { target: route, serverId: saved.server_id, registrationId: saved.registration_id });
        await close();
      } catch (cause) {
        setError(t('workbench.mcp.registeredButUnavailable', saved.server_id, errorMessage(cause)));
      }
    } catch (cause) {
      if (cause instanceof RegistrationUnknown) setLocked(true);
      setError(errorMessage(cause));
    } finally { secrets.clear(); setBusy(false); }
  }}>
    <h2>{input.getName()}</h2>
    <p>{input.owner}</p>
    <fieldset disabled={busy || locked}>
      <label>{t('workbench.mcp.chooseSource')}
        <select value={transport} onChange={event => { setDesktop(undefined); setTransport(event.target.value); setPrivateFields([]); setServices(undefined); setError(''); }}>
          <option value="streamable_http">{t('workbench.mcp.httpService')}</option>
          <option value="stdio">{t('workbench.mcp.commandService')}</option>
          <option value="plugin">{t('workbench.mcp.installedPlugin')}</option>
        </select>
      </label>
      <label>{t('workbench.mcp.displayName')}<input name="displayName" defaultValue={initial?.display_name ?? input.templateName} /></label>
      {transport === 'streamable_http' ? <>
        <label>{t('workbench.mcp.httpEndpoint')}<input name="url" required defaultValue={initial?.url} /></label>
        <label>{t('workbench.mcp.redirectTitle')}<input name="redirect" type="url" defaultValue={initial?.redirect_uri} /></label>
        <label>{t('workbench.mcp.plainHeaders')}<textarea name="plainHeaders" defaultValue={assignments(initial?.plain_headers)} /></label>
        {Object.keys(initial?.headers ?? {}).map(key => <label key={key}><input type="checkbox" defaultChecked name={'keep:' + key} />
          {t('workbench.mcp.keepHeader', key)}</label>)}
        {privateFields.map(id => <div key={id} className="mcp-secret">
          <label>{t('workbench.mcp.headerName')}<input required name={'key:' + id} /></label>
          <label>{t('workbench.mcp.privateValue')}<input required type="password" autoComplete="new-password" maxLength={8192} name={'secret:' + id} /></label>
          <button type="button" onClick={() => setPrivateFields(privateFields.filter(item => item !== id))}>{t('workbench.mcp.deleteHeader')}</button>
        </div>)}
        <button type="button" onClick={() => setPrivateFields([...privateFields, crypto.randomUUID()])}>{t('workbench.mcp.addPrivateHeader')}</button>
      </> : <>
        {transport === 'plugin' && route.gateway_id === input.entry && <button type="button" onClick={async () => {
          setError('');
          if (desktop) { setDesktop(undefined); return; }
          setBusy(true);
          try { setDesktop(await chooseDesktop(quick, input.entry, controller.signal)); }
          catch (cause) { if (!(cause instanceof CancellationError)) setError(errorMessage(cause)); }
          finally { setBusy(false); }
        }}>{desktop ? t('workbench.managementTarget.local') : t('workbench.mcp.gatewayConnectionLabel')}</button>}
        {desktop ? <p>{desktop.service.gateway_id} · {desktop.route.gateway_connection_id} · {serviceKey(desktop.service)}</p>
          : choices?.length ? <label>{t('workbench.mcp.choosePluginService')}
          <select name="service" required defaultValue={initial?.service?.gateway_id === route.gateway_id ? serviceKey(initial.service) : ''}>
            <option disabled value="">{t('workbench.mcp.choosePluginService')}</option>
            {choices.map(service => <option key={serviceKey(service)}>{serviceKey(service)}</option>)}
          </select></label> : choices && <p>{t('workbench.mcp.noPluginService')}</p>}
        <button type="button" onClick={() => void commands.executeCommand('backyard.mcp.plugins', route).catch(cause => setError(errorMessage(cause)))}>
          {t('workbench.mcp.managePlugins')}</button>
        {transport === 'stdio' && <>
          <label>{t('workbench.mcp.program')}<input required name="command" defaultValue={initial?.command} /></label>
          <label>{t('workbench.mcp.args')}<textarea name="args" defaultValue={initial?.args.join('\n')} /></label>
          <label>{t('workbench.mcp.cwd')}<input name="cwd" defaultValue={initial?.cwd} /></label>
          <label>{t('workbench.mcp.env')}<textarea name="env" defaultValue={assignments(initial?.env)} /></label>
        </>}
      </>}
      {!server && <label><input type="checkbox" name="persistent" defaultChecked /> {t('workbench.mcp.saveToWorkspace')}</label>}
      <label><input type="checkbox" name="enabled" defaultChecked={initial?.enabled ?? false} /> {t('workbench.mcp.enableAutomatic')}</label>
      <details><summary>{t('workbench.mcp.advanced')}</summary>
        <p>{t('workbench.mcp.workspaceOwner', input.owner, route.gateway_id, route.workspace_id)}</p>
        <label>Server ID<input name="id" readOnly={Boolean(server)} defaultValue={server?.server_id} placeholder={t('workbench.mcp.serverIdHint')} /></label>
      </details>
    </fieldset>
    {error && <p role="alert">{error}</p>}
    <div className="mcp-actions">
      <button className="primary" type="submit" disabled={busy || locked || (transport !== 'streamable_http' && !desktop && !choices?.length)}>{t('workbench.mcp.review')}</button>
      <button type="button" disabled={busy} onClick={() => void close()}>{t('workbench.mcp.cancel')}</button>
    </div>
  </form>;
}

function assignments(values?: Record<string, string>) {
  return Object.entries(values ?? {}).map(([key, value]) => `${key}=${value}`).join('\n');
}

function parseAssignments(lines: string) {
  const values: Record<string, string> = Object.create(null);
  for (const line of lines.split('\n')) {
    if (!line.trim()) continue;
    const separator = line.indexOf('=');
    const key = line.slice(0, separator).trim();
    if (separator < 1 || !key || Object.hasOwn(values, key)) throw new Error(t('workbench.mcp.invalidAssignment', key));
    values[key] = line.slice(separator + 1);
  }
  return values;
}
