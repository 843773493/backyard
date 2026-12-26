import { setLocaleResources } from '../../../../../src/clients/shared/core/i18n/index.js';
import chinese from '../../../../../src/clients/shared/core/i18n/messages/zh-cn.json';
import { installBackendFiles } from '../../../../../src/clients/workbench/src/workspace/workspaceFiles.js';
import { extUri } from '../../../../../src/clients/workbench/upstream/src/vs/base/common/resources.js';
import type { IUriIdentityService } from '../../../../../src/clients/workbench/upstream/src/vs/platform/uriIdentity/common/uriIdentity.js';
import type { IFileService, IFileSystemProvider } from '../../../../../src/clients/workbench/upstream/src/vs/platform/files/common/files.js';
export { FileChangeType, FileSystemProviderErrorCode, toFileSystemProviderErrorCode } from '../../../../../src/clients/workbench/upstream/src/vs/platform/files/common/files.js';
export { workspaceFileUri } from '../../../../../src/clients/workbench/src/workspace/workspaceFiles.js';
export { installSessionApiFetchMock, unwrapSessionApiFetch } from '../../../../../src/clients/web/src/api/session/sessionApiFetchMock.js';
export { invalidateGatewayToken } from '../../../../../src/clients/web/src/api/http.js';
export { workspaceContext } from '../../../../../src/clients/workbench/src/workspace/workspaceContext.js';

setLocaleResources('zh-cn', chinese);

/** 通过真实注册入口取得 Provider；FileService 注册及出站 HTTP 是显式装具边界。 */
export function fileProvider(): IFileSystemProvider {
  let registered: IFileSystemProvider | undefined;
  installBackendFiles({ registerProvider(_scheme: string, provider: IFileSystemProvider) { registered = provider; } } as unknown as IFileService,
    { extUri } as IUriIdentityService);
  if (!registered) throw new Error('原文件 Provider 未注册');
  return registered;
}
