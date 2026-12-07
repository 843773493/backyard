import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { Disposable, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { ILabelService } from '../../upstream/src/vs/platform/label/common/label.js';
import { registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { t } from '../../../shared/core/i18n/index.js';
import { workspaceContext } from './workspaceContext.js';
import './workspaceFileLabels.css';

class WorkspaceFileLabels extends Disposable {
  constructor(@ILabelService labels: ILabelService) {
    super();
    const changed = this._register(new Emitter<void>());
    this._register(toDisposable(workspaceContext.subscribe(() => changed.fire())));
    this._register(labels.registerFormatter({
      // 到文件根为止都是路由身份，不属于用户可浏览的相对路径。
      home: URI.from({ scheme: 'boxteam-file', path: '/${workspaceId}/${fileRoot}' }),
      onDidChangeFormatting: changed.event,
      formatting: ({ resource, parameters }) => {
        const owner = workspaceContext.getSnapshot().workspaces.find(item => item.gateway_id === resource.authority
          && item.workspace_id === parameters.get('workspaceId'));
        return { label: owner?.name ?? t('statusbar.workspace'), separator: '/' };
      },
    }));
  }
}

registerWorkbenchContribution2('boxteam.workspaceFileLabels', WorkspaceFileLabels, WorkbenchPhase.BlockRestore);
