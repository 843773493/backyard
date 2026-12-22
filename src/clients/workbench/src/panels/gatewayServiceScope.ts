import { RawContextKey } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';

export const gatewayServicePanels = {
  runtime: 'backyard.gatewayServices.runtime',
  diagnostics: 'backyard.gatewayServices.diagnostics',
} as const;
export const gatewayDiagnosticsWorkspaceScoped = new RawContextKey('backyardGatewayDiagnosticsWorkspaceScoped', false);
