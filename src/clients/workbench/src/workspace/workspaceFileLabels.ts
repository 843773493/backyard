import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { Disposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { ILabelService, type ResourceLabelTemplateFormatter } from '../../upstream/src/vs/platform/label/common/label.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { t } from '../../../shared/core/i18n/index.js';
import { gitComparisonScheme } from '../resources/gitComparisonDocuments.js';
import { workspaceContext } from './workspaceContext.js';
import './workspaceFileLabels.css';

class WorkspaceFileLabels extends Disposable {
  constructor(@ILabelService labels: ILabelService) {
    super();
    const changed = this._register(new Emitter<void>());
    this._register(toDisposable(workspaceContext.subscribe(() => changed.fire())));
    const formatting: ResourceLabelTemplateFormatter['formatting'] = ({ resource, parameters }) => {
      const owner = workspaceContext.getSnapshot().workspaces.find(item => item.gateway_id === resource.authority
        && item.workspace_id === parameters.get('workspaceId'));
      return { label: owner?.name ?? t('statusbar.workspace'), separator: '/' };
    };
    for (const home of [
      // 到文件根或 Git 比较侧为止都是路由身份；只展示根内的真实相对路径。
      URI.from({ scheme: 'backyard-file', path: '/${workspaceId}/${fileRoot}' }),
      URI.from({ scheme: gitComparisonScheme, path: '/${workspaceId}/${repositoryId}/${group}/${side}' }),
    ]) this._register(labels.registerFormatter({ home, onDidChangeFormatting: changed.event, formatting }));
  }
}

registerWorkbenchContribution2('backyard.workspaceFileLabels', WorkspaceFileLabels, WorkbenchPhase.BlockRestore);
