import { t } from '../../../shared/core/i18n/index.js';
import { APPEARANCE_SETTING } from '../../../web/src/theme/backgroundImage.js';
import { matchesFuzzy } from '../../upstream/src/vs/base/common/filters.js';
import { Extensions, type IConfigurationRegistry } from '../../upstream/src/vs/platform/configuration/common/configurationRegistry.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { appearanceAliases } from '../theme/appearanceConfiguration.js';
import { questionNotificationsSetting, replyNotificationsSetting } from '../notifications/replyNotifications.js';

const configurations = Registry.as<IConfigurationRegistry>(Extensions.Configuration);
let generation = 0;
configurations.onDidSchemaChange(() => generation++);
export function profileRevision() { return String(generation); }

export const pluginTheme = APPEARANCE_SETTING + '.theme';
export const background = APPEARANCE_SETTING + '.overrides.background';
export const overlay = background + '.overlay';
export const colorTheme = 'workbench.colorTheme';

/** 仅向工具交付原编辑器支持的偏好。程序、权限、密钥和外部路径不属于普通偏好。 */
export function profileDefinition(key: string) {
  const properties = configurations.getConfigurationProperties();
  const appearance = [pluginTheme, background, overlay].includes(key);
  const root = appearance ? APPEARANCE_SETTING : key.startsWith(replyNotificationsSetting + '.') ? replyNotificationsSetting : key;
  const definition = Object.hasOwn(properties, root) ? properties[root] : undefined;
  if (!definition || definition.restricted || definition.included === false || definition.deprecationMessage) return;
  if (appearance || key === colorTheme || key === questionNotificationsSetting) return definition;
  if (root === replyNotificationsSetting) return definition.properties?.[key.slice(root.length + 1)];
  if (!key.startsWith('editor.') || /(?:secret|token|credential|password|command|executable|path|url)/i.test(key)) return;
  if (definition.type === 'boolean' || definition.type === 'integer' || definition.type === 'number' ||
      definition.type === 'string' && (definition.enum || typeof definition.default === 'string')) return definition;
}

/** Quick Access 与客户端工具使用同一份原生注册表和结果顺序。 */
export function profileFields(query: string, offset: number, limit: number, forTool = false) {
  const registry = configurations.getConfigurationProperties();
  const rows = [];
  const text = query.replace(/^\//, '').trim();
  for (const [root, definition] of Object.entries(registry)) {
    const keys = root === APPEARANCE_SETTING ? [pluginTheme, background, overlay]
      : root === replyNotificationsSetting ? Object.keys(definition.properties ?? {}).map(k => root + '.' + k) : [root];
    for (const key of keys) {
      const field = profileDefinition(key);
      if (forTool && !field) continue;
      const description = field?.description ?? definition.description ?? definition.markdownDescription ?? '';
      const label = root === APPEARANCE_SETTING ? t('appearance.title') + ' · ' + key.slice(root.length + 1) : key;
      const appearance = root === APPEARANCE_SETTING;
      const aliases = appearance ? appearanceAliases[key] : definition.tags;
      const alias = aliases?.find(tag => text && (matchesFuzzy(text, tag) || text.toLowerCase().includes(tag.toLowerCase())));
      const match = matchesFuzzy(text, label), detail = matchesFuzzy(text, description);
      if (text && !match && !detail && !alias && !matchesFuzzy(text, key)) continue;
      const section = root === APPEARANCE_SETTING ? 'appearance' : root.startsWith('backyard.notifications.') ? 'notifications' : 'editorAll';
      const evidence = alias ?? description;
      rows.push({ key, root, label, section, evidence, rank: key === text ? 10000 : alias && appearance ? 2500 : key.startsWith(text) ? 100 : alias ? 70 : match ? 50 : 20,
        highlights: { label: match ?? undefined, detail: alias ? matchesFuzzy(text, alias) ?? undefined : detail ?? undefined } });
    }
  }
  rows.sort((a, b) => b.rank - a.rank || a.key.localeCompare(b.key));
  return { items: rows.slice(offset, offset + limit), next: offset + limit < rows.length ? offset + limit : null };
}
