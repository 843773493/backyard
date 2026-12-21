import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { CommandsRegistry } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { ILoggerService } from '../../upstream/src/vs/platform/log/common/log.js';
import { getWorkbenchContribution, registerWorkbenchContribution2, WorkbenchPhase } from '../../upstream/src/vs/workbench/common/contributions.js';
import { IOutputService } from '../../upstream/src/vs/workbench/services/output/common/output.js';
import type { WorkspaceOwner } from '../../../web/src/api/workspaceIdentity.js';

const channel = 'backyard.git';

class GitOutput extends Disposable {
  static readonly ID = 'backyard.gitOutput';
  readonly logger;

  constructor(@ILoggerService logs: ILoggerService) {
    super();
    this.logger = this._register(logs.createLogger(channel, { name: 'Git' }));
  }
}

registerWorkbenchContribution2(GitOutput.ID, GitOutput, WorkbenchPhase.AfterRestored);

CommandsRegistry.registerCommand('git.showOutput', accessor => accessor.get(IOutputService).showChannel(channel));

export async function observeGitOperation<T extends { outcome: string } | undefined>(
  owner: WorkspaceOwner, repository: string | undefined, action: string, run: () => Promise<T>,
): Promise<T> {
  const { logger } = getWorkbenchContribution<GitOutput>(GitOutput.ID);
  const start = performance.now();
  const operation = `${owner.gatewayId}/${owner.workspaceId}${repository ? '/' + repository.slice(0, 12) : ''} ${action}`;
  try {
    const receipt = await run();
    logger.info(`${operation} → ${receipt?.outcome ?? 'cancelled'} [${Math.round(performance.now() - start)}ms]`);
    return receipt;
  } catch (error) {
    // 不把 remote URL、提交说明或请求参数复制到诊断日志；错误由目标公开出口提供。
    logger.error(`${operation} [${Math.round(performance.now() - start)}ms]: ${String(error)}`);
    throw error;
  }
}
