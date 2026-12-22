import { URI } from '../../../upstream/src/vs/base/common/uri.js';
import { prepareQuery } from '../../../upstream/src/vs/base/common/fuzzyScorer.js';
import type { IInstantiationService } from '../../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { ServiceCollection } from '../../../upstream/src/vs/platform/instantiation/common/serviceCollection.js';
import { IUriIdentityService } from '../../../upstream/src/vs/platform/uriIdentity/common/uriIdentity.js';
import { IWorkspaceContextService } from '../../../upstream/src/vs/platform/workspace/common/workspace.js';
import { QueryBuilder } from '../../../upstream/src/vs/workbench/services/search/common/queryBuilder.js';
import type { FederatedSearchQueryDTO } from '../../../../web/src/types/protocol_generated/backyard/search/v1/public.js';
import type { TurnMessageMatchDTO, LLMRequestLogMatchDTO, TraceMatchDTO } from '../../../../web/src/types/protocol_generated/backyard/workspace/v2/public.js';
import type { GatewayDiagnosticLogLocateRequest } from '../../../../web/src/types/protocol_generated/backyard/gateway/v2/public.js';
import { workspaceFileSource } from '../../workspace/workspaceFiles.js';
import { fileOptions, validateQuery } from '../query.js';
import { SearchWorkspaceContext, type SearchScope } from '../scope.js';
import { t } from '../../../../shared/core/i18n/index.js';

export type NameSearchCategory = '会话' | 'Thread' | '文件';
export type ContentSearchCategory = '会话消息' | '工具结果' | 'LLM 请求记录' | 'Trace' | '运行日志' | 'Gateway 日志';
export type SearchCategory = NameSearchCategory | ContentSearchCategory;
const categoryMessageKeys: Record<SearchCategory, string> = {
  '会话': 'quickAccess.category.sessions', 'Thread': 'quickAccess.category.threads', '文件': 'quickAccess.category.files',
  '会话消息': 'quickAccess.category.messages', '工具结果': 'quickAccess.category.tools', 'LLM 请求记录': 'quickAccess.category.requests',
  'Trace': 'quickAccess.category.traces', '运行日志': 'quickAccess.category.runtimeLogs', 'Gateway 日志': 'quickAccess.category.gatewayLogs',
};
export function searchCategoryLabel(category: SearchCategory): string { return t(categoryMessageKeys[category]); }

export type ResourceSearchItem = { title: string; description: string; detail: string } & (
  { kind: 'resource'; resource: URI; uri: string; message?: TurnMessageMatchDTO; trace?: TraceMatchDTO } | { kind: 'session'; sessionId: string; uri: string; requestLog?: LLMRequestLogMatchDTO } | { kind: 'folder'; nodeId: string } | { kind: 'log'; location: GatewayDiagnosticLogLocateRequest; gatewayConnectionId?: string }
);

/** 原 QueryBuilder 继续解释配置；只构建根局部条件，远端分发统一交 Gateway。 */
export function quickAccessFileQuery(filter: string, scope: SearchScope, instantiation: IInstantiationService): FederatedSearchQueryDTO {
  const context = new SearchWorkspaceContext(scope);
  try {
    const child = context.ownChild(instantiation.createChild(new ServiceCollection([IWorkspaceContextService, context])));
    const builder = child.createInstance(QueryBuilder);
    const identity = child.invokeFunction(accessor => accessor.get(IUriIdentityService)).extUri;
    // 沿原 Anything：多词先按首词召回，完整输入仍由原 scorer 评分和过滤。
    const prepared = prepareQuery(filter);
    const filePattern = prepared.values && prepared.values.length > 1 ? prepared.values[0].original : filter;
    const query = validateQuery(builder.file(context.getWorkspace().folders, { filePattern, maxResults: 50 }), identity);
    return { category: 'file', operation: 'name', contract_version: 1, query: query.filePattern || '**/*',
      match_mode: query.shouldGlobMatchFilePattern || !query.filePattern ? 'glob' : 'fuzzy', limit: 50,
      diagnostic_targets: [],
      file_targets: query.folderQueries.map(folder => {
        const owner = workspaceFileSource(folder.folder);
        return { owner: { gateway_id: owner.gatewayId, workspace_id: owner.workspaceId },
          target: { uri: owner.path, search_options: fileOptions(query, folder, identity), max_bytes: 65536 } };
      }) };
  } finally { context.dispose(); }
}
