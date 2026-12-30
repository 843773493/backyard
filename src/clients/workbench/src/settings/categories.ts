import type { GatewaySettingsPage } from '../../../web/src/components/workspace/gateway/GatewaySettingsContent.js';
import { t } from '../../../shared/core/i18n/index.js';
import { updateBridge } from '../host/code-oss/installedUpdateBridge.js';

export type SettingsScope = 'gateway' | 'backend' | 'workspace';
export const agentSharedGroups = ['tooling', 'mcp', 'resources'] as const;
export type AgentSharedGroup = typeof agentSharedGroups[number];
export const clientSettingsSections = ['appearance', 'notifications', 'commonlyUsed', 'editorAll'] as const;
export const isAppearanceSection = (section?: string) => section === undefined || section === 'appearance';
const categories = [
  { id: 'client', icon: 'color-mode', label: 'settings.category.client', scopes: [], groups: [] },
  { id: 'providers', icon: 'server', label: 'workbench.settings.modelsProviders', scopes: ['backend', 'workspace'], groups: [] },
  { id: 'voice', icon: 'mic', label: 'voice.settings.title', scopes: ['backend', 'workspace'], groups: [] },
  { id: 'modelPlans', icon: 'layers', label: 'workbench.settings.modelPlans', scopes: ['backend', 'workspace'], groups: [] },
  { id: 'agents', icon: 'hubot', label: 'configuration.entities.agentsTitle', scopes: ['backend', 'workspace'], groups: ['agents', 'default_agent', ...agentSharedGroups] },
  { id: 'channels', icon: 'comment-discussion', label: 'channels.title', scopes: ['gateway'], groups: [] },
  { id: 'plugins', icon: 'extensions', label: 'settings.category.plugins', scopes: ['gateway', 'workspace'], groups: ['plugins'] },
  { id: 'vault', icon: 'key', label: 'settings.category.vault', scopes: ['gateway', 'backend', 'workspace'], groups: [] },
  { id: 'userData', icon: 'account', label: 'settings.category.userData', scopes: ['gateway'], groups: [] },
  { id: 'connections', icon: 'remote', label: 'settings.category.connections', scopes: ['gateway'], groups: ['workspaces'] },
  { id: 'auxiliaryWindows', icon: 'multiple-windows', label: 'workbench.auxiliaryWindows.title', scopes: ['gateway'], groups: ['auxiliary_windows'] },
  { id: 'network', icon: 'globe', label: 'settings.category.network', scopes: ['backend', 'workspace', 'gateway'], groups: ['network'] },
  { id: 'observability', icon: 'pulse', label: 'settings.category.observability', scopes: ['gateway', 'backend', 'workspace'], groups: ['logging', 'telemetry', 'statistics', 'development'] },
  { id: 'runtime', icon: 'settings-gear', label: 'settings.category.runtime', scopes: ['backend', 'workspace', 'gateway'], groups: ['runtime', 'context', 'ui', 'features', 'permissions'] },
  { id: 'updates', icon: 'cloud-download', label: 'settings.updateSource.title', scopes: [], groups: [] },
] as const;
export type SettingsCategory = typeof categories[number]['id'];
export const settingsCategories = categories.filter(category => category.id !== 'updates' || updateBridge());
export const isLocalSettingsCategory = (category: SettingsCategory) => category === 'client' || category === 'updates';
export type ManagementPage = GatewaySettingsPage | 'maintenance' | 'updates';

export interface SettingsCategoryOptions {
  settingsCategory?: SettingsCategory;
  settingsGroup?: AgentSharedGroup;
  settingsSection?: string;
  managementPage?: ManagementPage;
  revealAppearance?: 'advanced' | 'images';
  revealChannelAccount?: { id: string };
  revealConnection?: { id: string };
}

export function settingsCategory(id: string | undefined) {
  return settingsCategories.find(category => `backyard.settings.category.${category.id}` === id);
}

export function settingsSections(category: typeof settingsCategories[number]): readonly string[] {
  if (category.id === 'client') return clientSettingsSections;
  // 来源分组仍用于字段搜索。每个分类的第一项对应原分类默认页。
  if (category.id === 'agents') return ['agentList', ...agentSharedGroups];
  return category.groups.length > 1 ? ['overview', ...category.groups] : [];
}

export function settingsGroupLabel(id: string): string {
  const labels: Record<string, string> = {
    agentList: 'configuration.entities.agentList', overview: 'settings.category.overview',
    appearance: 'settings.client.appearance', notifications: 'settings.notifications.title',
    commonlyUsed: 'settings.client.editor', editorAll: 'settings.client.all',
    tooling: 'settings.editor.groupTools', mcp: 'settings.editor.groupMcp', resources: 'settings.editor.groupResources',
    agents: 'settings.editor.groupAgents', default_agent: 'settings.editor.groupDefaultAgent', workspaces: 'settings.editor.groupConnections',
    logging: 'settings.editor.groupLogging', telemetry: 'settings.editor.groupTelemetry', statistics: 'settings.editor.groupStatistics',
    plugins: 'settings.editor.groupPlugins', network: 'settings.category.network', auxiliary_windows: 'workbench.auxiliaryWindows.title',
    runtime: 'settings.editor.groupRuntime', session_history: 'settings.editor.groupSessionHistory',
    development: 'settings.category.development', context: 'settings.category.context',
    ui: 'settings.category.conversation', features: 'settings.category.features', permissions: 'settings.category.permissions',
  };
  return labels[id] ? t(labels[id]) : id;
}
