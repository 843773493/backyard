import { t } from '../../../shared/core/i18n/index.js';
import type { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { HttpRequestError } from '../../../web/src/api/http.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { requestMcpRegistration, writeMcpPrivateHeader } from '../../../web/src/api/mcpConnections.js';
import type { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { CancellationError } from '../../upstream/src/vs/base/common/errors.js';
import { listGatewayManagementTargets } from '../../../web/src/gatewayApi.js';
import type { PluginInventoryResultDTO, PluginRuntimeStatusDTO, ReverseDesktopBindingDTO, ReverseDesktopDirectoryDTO } from '@backyard/protocol/json/gateway/v2/service_plugin';
import { gateway } from '../workspace/agentApi.js';
import type { McpServiceReferenceDTO, McpServiceRouteDTO, McpRegistrationRequestDTO, McpServerDefinitionDTO } from '@backyard/protocol/json/workspace/v2/public';
import type { McpWorkspaceRequestTarget } from './catalog.js';
import { createManagementTargetLifecycle } from '../workspace/managementTarget.js';
import { workspaceContext } from '../workspace/workspaceContext.js';

export const registrationActions = {
  register: t('workbench.mcp.addService'), edit: t('workbench.mcp.editService'),
  retain: t('workbench.mcp.retain'), remove: t('workbench.mcp.remove'),
  stop: t('workbench.mcp.stopProcess'), enable: t('workbench.mcp.enableAutomatic'), disable: t('workbench.mcp.disableAutomatic'),
};

export class RegistrationUnknown extends Error {}

/** 从预览到确认和对账，始终使用同一工作区及原操作身份。 */
export async function changeRegistration(route: McpWorkspaceRequestTarget, entryGatewayId: string, dialogs: IDialogService,
  action: keyof typeof registrationActions, change: Pick<McpRegistrationRequestDTO, 'server_id' | 'registration_id' | 'persistent' | 'definition' | 'service_route'>,
  secrets = new Map<string, string>()) {
  const lifecycle = createManagementTargetLifecycle(t('workbench.mcp.configurationAccessChanged'), entryGatewayId, route);
  const { signal } = lifecycle;
  const { gateway_id, workspace_id } = route;
  const target = { kind: 'workspace', gateway_id, workspace_id };
  const intent: McpRegistrationRequestDTO = { target, action, operation_id: crypto.randomUUID(), ...change };
  const check = () => {
    lifecycle.check();
    const workspace = workspaceContext.getSnapshot().workspaces.find(item =>
      item.gateway_id === gateway_id && item.workspace_id === workspace_id && item.backend_id === route.backend_id);
    if (!workspace || (!route.gateway_connection_id && workspace.status !== 'ready')) throw new Error(t('workbench.mcp.workspaceChanged'));
    return workspace;
  };
  try {
    const workspace = check();
    let preview = await requestMcpRegistration(route, intent, 'preview', signal);
    check();
    const definition = change.definition;
    const { confirmed } = await dialogs.confirm({
      message: registrationActions[action],
      detail: [
        t('workbench.mcp.workspaceOwner', workspace.name, gateway_id, workspace_id),
        `${preview.display_name} · ${preview.server_id} · ${t(preview.persistent ? 'workbench.mcp.persistent' : 'workbench.mcp.temporary')}`,
        ...(change.service_route ? [`${definition?.service?.gateway_id} · ${change.service_route.gateway_connection_id}`] : []),
        definition ? describeDefinition(definition, secrets) : t(`workbench.mcp.impact.${action}`),
      ].join('\n'),
      primaryButton: registrationActions[action],
    });
    if (!confirmed) return;
    check();
    if (definition && secrets.size) {
      const server_id = preview.server_id;
      intent.server_id = server_id;
      try {
        for (const [header_name, value] of secrets) {
          definition.headers[header_name] = await writeMcpPrivateHeader(0, route,
            { target, server_id, header_name, value, endpoint: definition.url! }, signal);
          check();
        }
      } catch (error) {
        throw new RegistrationUnknown(t('workbench.mcp.privateHeaderUnconfirmed', workspace.name, server_id, errorMessage(error)));
      }
      preview = await requestMcpRegistration(route, intent, 'preview', signal);
      check();
    }
    intent.preview_id = preview.preview_id;
    try {
      return await requestMcpRegistration(route, intent, 'submit', signal);
    } catch (error) {
      if (error instanceof HttpRequestError && error.status >= 400 && error.status < 500) throw error;
      try {
        return await requestMcpRegistration(route, intent, 'receipt', signal);
      } catch (readError) {
        throw new RegistrationUnknown(t('workbench.mcp.registrationUnknown', intent.operation_id, errorMessage(error), errorMessage(readError)));
      }
    }
  } catch (cause) {
    if (secrets.size && intent.server_id && [...secrets.keys()].some(key => change.definition?.headers[key])) {
      throw new RegistrationUnknown(t('workbench.mcp.privateHeaderPartial', intent.server_id, errorMessage(cause)));
    }
    throw cause;
  } finally { lifecycle.dispose(); }
}

function describeDefinition(definition: McpServerDefinitionDTO, secrets: Map<string, string>) {
  const service = definition.service;
  return [
    definition.url, definition.redirect_uri,
    service && `${service.package_id}@${service.package_version} · ${service.plugin_id}/${service.service_id}`,
    definition.command && JSON.stringify([definition.command, ...definition.args]),
    definition.cwd, ...Object.entries(definition.env).map(([name, ref]) => `${name}=${ref}`),
    ...Object.keys(definition.plain_headers), ...Object.keys(definition.headers), ...secrets.keys(),
    t(definition.enabled ? 'workbench.mcp.enableAutomatic' : 'workbench.mcp.disableAutomatic'),
  ].filter(Boolean).join('\n');
}

// 仅在用户主动选路时查询该目标，连接身份不写入稳定服务定义。
export async function chooseDesktop(quick: IQuickInputService, source: string, signal: AbortSignal, existing?: McpServiceReferenceDTO) {
  // 反向通道由入口 Gateway 持有，选中的远端连接只随发现请求的正文提交。
  const entry = { gateway_id: source };
  const [directory, reverse] = await Promise.all([
    listGatewayManagementTargets(0, signal),
    gateway.request<ReverseDesktopDirectoryDTO>('/api/gateway/service-plugins/reverse-desktops', { target: entry, signal }),
  ]);
  if (directory.local_gateway_id !== source) throw new Error(t('workbench.mcp.configurationAccessChanged'));
  const forward = directory.items.flatMap(item => item.gateway_connection_id && item.registration_id &&
    item.status === 'connected' && (!existing || item.gateway_id === existing.gateway_id) ? [{
      label: item.name, description: item.gateway_id, detail: item.gateway_connection_id,
      gateway_id: item.gateway_id, gateway_connection_id: item.gateway_connection_id, registration_id: item.registration_id, channel: undefined,
    }] : []);
  const choices = [...forward, ...reverse.items.filter(item => !existing || item.gateway_id === existing.gateway_id)
    .map(channel => ({
      label: t('gateway.reverseAccess.label'), description: channel.gateway_id, detail: channel.gateway_connection_id,
      gateway_id: channel.gateway_id, gateway_connection_id: channel.gateway_connection_id, registration_id: undefined, channel,
    }))];
  if (!choices.length) throw new Error(t('workbench.mcp.noPluginService'));
  const selected = await quick.pick(choices, { title: t('workbench.mcp.gatewayConnectionLabel') });
  if (!selected) throw new CancellationError();
  signal.throwIfAborted();
  const { gateway_id, gateway_connection_id } = selected;
  if (selected.channel) {
    const binding = await gateway.request<ReverseDesktopBindingDTO>('/api/gateway/service-plugins/reverse-desktop', {
      method: 'POST', target: entry, body: JSON.stringify(selected.channel), signal,
    });
    const { reverse_channel_id } = selected.channel;
    if (!binding.channel || binding.channel.gateway_id !== gateway_id || binding.channel.gateway_connection_id !== gateway_connection_id ||
      binding.channel.reverse_channel_id !== reverse_channel_id || (existing && (existing.package_version !== binding.package_version ||
      existing.package_id !== 'backyard.cua-driver' || existing.plugin_id !== 'desktop' || existing.service_id !== 'mcp'))) {
      throw new Error(t('workbench.mcp.noPluginService'));
    }
    const service: McpServiceReferenceDTO = { gateway_id, package_id: 'backyard.cua-driver', package_version: binding.package_version,
      plugin_id: 'desktop', service_id: 'mcp' };
    const route: McpServiceRouteDTO = { gateway_connection_id, registration_id: binding.registration_id,
      instance_id: binding.instance_id, reverse_channel_id };
    return { service, route };
  }
  const target = { gateway_id, gateway_connection_id };
  const options = { method: 'POST', target, body: JSON.stringify(target), signal };
  const [inventory, status] = await Promise.all([
    gateway.request<PluginInventoryResultDTO>('/api/gateway/service-plugins/inventory', options),
    gateway.request<PluginRuntimeStatusDTO>('/api/gateway/service-plugins/status', options),
  ]);
  const slot = status.plugins.find(item => item.gateway_id === gateway_id && item.instance_scope === 'gateway' &&
    item.state === 'ready' && item.binding?.package_id === 'backyard.cua-driver' && item.binding.plugin_id === 'desktop');
  const binding = slot?.binding;
  if (!slot?.instance || !binding || (existing && (existing.package_version !== binding.package_version ||
    existing.plugin_id !== binding.plugin_id || existing.package_id !== binding.package_id || existing.service_id !== 'mcp')) ||
    !inventory.packages.some(({ manifest }) => manifest?.package_id === binding.package_id && manifest.version === binding.package_version &&
      manifest.plugins.some(plugin => plugin.id === binding.plugin_id && plugin.contributes?.services.some(service =>
        service.service_id === 'mcp' && service.service_type === 'mcp' && service.protocol === 'streamable-http')))) {
    throw new Error(t('workbench.mcp.noPluginService'));
  }
  const service: McpServiceReferenceDTO = { gateway_id, package_id: binding.package_id, package_version: binding.package_version,
    plugin_id: binding.plugin_id, service_id: 'mcp' };
  const route: McpServiceRouteDTO = { gateway_connection_id, registration_id: selected.registration_id, instance_id: slot.instance.instance_id };
  return { service, route };
}
