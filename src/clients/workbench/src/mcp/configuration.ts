import { t } from '../../../shared/core/i18n/index.js';
import type { IDialogService } from '../../upstream/src/vs/platform/dialogs/common/dialogs.js';
import { HttpRequestError } from '../../../web/src/api/http.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { requestMcpRegistration, writeMcpPrivateHeader } from '../../../web/src/api/mcpConnections.js';
import type { McpRegistrationRequestDTO, McpServerDefinitionDTO } from '@backyard/protocol/json/workspace/v2/public';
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
  action: keyof typeof registrationActions, change: Pick<McpRegistrationRequestDTO, 'server_id' | 'registration_id' | 'persistent' | 'definition'>,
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
