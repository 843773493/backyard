import { RawContextKey } from '../../upstream/src/vs/platform/contextkey/common/contextkey.js';

export const gatewayServicePanels = {
  runtime: 'boxteam.gatewayServices.runtime',
  diagnostics: 'boxteam.gatewayServices.diagnostics',
} as const;
export const gatewayDiagnosticsWorkspaceScoped = new RawContextKey('boxteamGatewayDiagnosticsWorkspaceScoped', false);
