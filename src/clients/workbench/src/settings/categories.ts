import type { GatewaySettingsPage } from '../../../web/src/components/workspace/gateway/GatewaySettingsContent.js';
import type { WorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';
import { t } from '../../../shared/core/i18n/index.js';

export type SettingsScope = 'gateway' | 'backend' | 'workspace';
export const agentSharedGroups = ['tooling', 'mcp', 'resources'] as const;
export type AgentSharedGroup = typeof agentSharedGroups[number];
export const clientSettingsSections = ['appearance', 'commonlyUsed', 'editorAll'] as const;
export const isAppearanceSection = (section?: string) => section === undefined || section === 'appearance';
export const settingsCategories = [
  { id: 'client', label: 'settings.category.client', scopes: [], groups: [] },
  { id: 'providers', label: 'workbench.settings.modelsProviders', scopes: ['backend', 'workspace'], groups: [] },
  { id: 'modelPlans', label: 'workbench.settings.modelPlans', scopes: ['backend', 'workspace'], groups: [] },
  { id: 'agents', label: 'configuration.entities.agentsTitle', scopes: ['backend', 'workspace'], groups: ['agents', 'default_agent', ...agentSharedGroups] },
  { id: 'plugins', label: 'settings.category.plugins', scopes: ['gateway', 'workspace'], groups: ['plugins'] },
  { id: 'connections', label: 'settings.category.connections', scopes: ['gateway'], groups: ['workspaces'] },
  { id: 'auxiliaryWindows', label: 'workbench.auxiliaryWindows.title', scopes: ['gateway'], groups: ['auxiliary_windows'] },
  { id: 'network', label: 'settings.category.network', scopes: ['backend', 'workspace', 'gateway'], groups: ['network'] },
  { id: 'observability', label: 'settings.category.observability', scopes: ['gateway', 'backend', 'workspace'], groups: ['logging', 'telemetry', 'statistics', 'development'] },
  { id: 'runtime', label: 'settings.category.runtime', scopes: ['backend', 'workspace', 'gateway'], groups: ['runtime', 'context', 'ui', 'features', 'permissions'] },
] as const;
export type SettingsCategory = typeof settingsCategories[number]['id'];
export type ManagementPage = GatewaySettingsPage;

export interface SettingsCategoryOptions {
  settingsCategory?: SettingsCategory;
  settingsGroup?: AgentSharedGroup;
  settingsSection?: string;
  managementPage?: ManagementPage;
  revealAppearance?: 'advanced' | 'images';
  revealConnection?: { id: string };
  revealRuntimeWorkspace?: WorkspaceOwner;
}

export function settingsCategory(id: string | undefined) {
  return settingsCategories.find(category => `boxteam.settings.category.${category.id}` === id);
}

export function settingsGroupLabel(id: string): string {
  const category = settingsCategories.find(category => category.id !== 'runtime' && (category.groups as readonly string[]).includes(id));
  const labels: Record<string, string> = {
    appearance: 'settings.client.appearance', commonlyUsed: 'settings.client.editor', editorAll: 'settings.client.all',
    tooling: 'settings.editor.groupTools', mcp: 'settings.editor.groupMcp', resources: 'settings.editor.groupResources',
    agents: 'settings.editor.groupAgents', default_agent: 'settings.editor.groupDefaultAgent', workspaces: 'settings.editor.groupConnections',
    logging: 'settings.editor.groupLogging', telemetry: 'settings.editor.groupTelemetry', statistics: 'settings.editor.groupStatistics',
    runtime: 'settings.category.runtime', development: 'settings.category.development', context: 'settings.category.context',
    ui: 'settings.category.conversation', features: 'settings.category.features', permissions: 'settings.category.permissions',
  };
  return labels[id] ? t(labels[id]) : category ? t(category.label) : id;
}
