import { useEffect, useRef, useState } from 'react';
import { t } from '../../../shared/core/i18n/index.js';
import { controlWorkspaceResource, navigateHtmlBrowser, openHtmlBrowser, type ResourceThreadRef } from '../../../web/src/api/workspaceResources.js';
import WorkspaceRuntimePreviewArea from '../../../web/src/components/workspace/WorkspaceRuntimePreviewArea.js';
import { buildGatewayAttachUrl } from '../../../web/src/utils/attachUrls.js';
import { errorMessage } from '../../../web/src/utils/errorMessage.js';
import { URI } from '../../upstream/src/vs/base/common/uri.js';
import { basename, isEqual } from '../../upstream/src/vs/base/common/resources.js';
import { EditorInput } from '../../upstream/src/vs/workbench/common/editor/editorInput.js';
import type { IUntypedEditorInput } from '../../upstream/src/vs/workbench/common/editor.js';
import type { ITextFileService } from '../../upstream/src/vs/workbench/services/textfile/common/textfiles.js';
import { isHtmlFileReference } from '../../../web/src/utils/workspaceFileReferences.js';
import { workspaceFileRequestKey, workspaceFileSource } from '../workspace/workspaceFiles.js';

/** 网页与源码各有自己的标签，预览只在可见时占用受管浏览器。 */
export class HtmlPreviewInput extends EditorInput {
  static readonly ID = 'backyard.editor.htmlPreview';
  readonly resource: URI;
  readonly path: string;
  readonly workspace: string;

  constructor(readonly file: URI) {
    super();
    const source = workspaceFileSource(file);
    if (!isHtmlFileReference(source.path)) throw new Error(t('workbench.resource.referenceTargetMissing'));
    this.resource = file.with({ scheme: 'backyard-html-preview' });
    this.path = source.path;
    this.workspace = workspaceFileRequestKey(source, file);
  }

  get typeId(): string { return HtmlPreviewInput.ID; }
  override get editorId(): string { return HtmlPreviewInput.ID; }
  override getName(): string { return t('workspace.preview.html.title', basename(this.file)); }
  override matches(other: EditorInput | IUntypedEditorInput): boolean {
    return other instanceof HtmlPreviewInput && this.workspace === other.workspace && isEqual(this.file, other.file);
  }
}

/** 网页预览独占一个临时浏览器，不接管用户已有的浏览器。 */
export function HtmlPreview({ workspace, path, thread, onError, editor }: {
  editor?: { file: URI; textFiles: ITextFileService };
  workspace: string; path: string; thread?: ResourceThreadRef; onError: (message: string) => void;
}) {
  const [browserId, setBrowserId] = useState<string>();
  const [error, setError] = useState<string>();
  const report = useRef(onError);
  report.current = onError;
  useEffect(() => {
    let disposed = false;
    let pending = openHtmlBrowser(0, workspace, path, thread).then(browser => {
      if (!disposed) setBrowserId(browser.resource_id);
      return browser;
    }, cause => { if (!disposed) setError(errorMessage(cause)); else report.current(errorMessage(cause)); });
    // 保存时复用同一 Browser 和上次回执版本。导航在途时只留一次尾随刷新。
    let queued = false;
    const listener = editor?.textFiles.files.onDidSave(({ model }) => {
      if (!isEqual(model.resource, editor.file) || queued) return;
      queued = true;
      pending = pending.then(async browser => {
        queued = false;
        if (!browser || disposed) return browser;
        try {
          return await navigateHtmlBrowser(0, workspace, browser, path, thread);
        } catch (cause) {
          report.current(errorMessage(cause));
          return browser;
        }
      });
    });
    return () => {
      disposed = true;
      listener?.dispose();
      // 即使用户在 Chromium 启动期间关闭预览，迟到的创建回执仍要交回原 owner 停止。
      void pending.then(browser => {
        if (browser) return controlWorkspaceResource(0, workspace, browser, 'stop', thread);
      }).catch(cause => report.current(errorMessage(cause)));
    };
  }, [workspace, path, thread, editor]);
  if (error) return <div className="workspace-preview-error" role="alert">{error}</div>;
  if (!browserId) return <div className="workspace-preview-empty" role="status">{t('workspace.preview.loadingFile')}</div>;
  return <WorkspaceRuntimePreviewArea browserChrome="editor" browserWorkspaceTarget={workspace}
    tab={{ previewType: 'browser', path, name: path.split('/').at(-1)!, browserId,
      attachUrl: buildGatewayAttachUrl('browser', workspace, browserId, true, thread) + '#follow-window' }}
    onClose={async () => {}} />;
}
