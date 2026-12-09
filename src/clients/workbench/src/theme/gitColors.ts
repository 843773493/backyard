import { registerColor } from '../../upstream/src/vs/platform/theme/common/colorRegistry.js';
import { t } from '../../../shared/core/i18n/index.js';

const changed = { dark: '#E2C08D', light: '#895503', hcDark: '#E2C08D', hcLight: '#895503' };
const added = { dark: '#73C991', light: '#345E06', hcDark: '#A1E3AD', hcLight: '#374E06' };
const removed = { dark: '#F48771', light: '#AD0707', hcDark: '#FF9988', hcLight: '#AD0707' };

/** 复用基础主题已有颜色项。Web 不加载 Git 扩展，默认值由工作台注册。 */
export const gitColors = {
  modified: registerColor('gitDecoration.modifiedResourceForeground', changed, t('workbench.git.modified')),
  staged: registerColor('gitDecoration.stageModifiedResourceForeground', changed, t('workbench.git.staged')),
  added: registerColor('gitDecoration.addedResourceForeground', added, t('workbench.git.added')),
  untracked: registerColor('gitDecoration.untrackedResourceForeground', added, t('workbench.git.untracked')),
  deleted: registerColor('gitDecoration.deletedResourceForeground', removed, t('workbench.git.deleted')),
  stagedDeleted: registerColor('gitDecoration.stageDeletedResourceForeground', removed, t('workbench.git.deleted')),
  conflict: registerColor('gitDecoration.conflictingResourceForeground', removed, t('workbench.git.conflict')),
};
