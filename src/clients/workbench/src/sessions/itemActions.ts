import { workspaceRequestKey } from "../../../web/src/api/workspaceIdentity.js";
import { inspectThreadItem } from "../../../web/src/api/session/sessionTurnHistory.js";
import { t } from '../../../shared/core/i18n/index.js';
import type { ModelRequestTarget } from '../../../web/src/state/tokenUsage.js';
import type { ChatItemMenuAction, ChatItemMenuRequest, ChatItemTarget } from '../../../web/src/components/chat/itemContextMenu.js';
import type { LLMRequestLogMatchDTO, ThreadItemInspectionDTO, ThreadItemInspectionRequest } from '@backyard/protocol/json/workspace/v2/public';
import type { ThreadOwner } from '../workspace/agentApi.js';
import { gateway } from '../workspace/agentApi.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { withWorkspaceFileConnection } from "../workspace/workspaceFiles.js";
import { contextContentUri, itemContentUri } from '../resources/itemDocuments.js';
import { resourceReference } from '../resources/resourceActions.js';
import { ThreadInput } from './threadInput.js';
import { onGatewayTokenInvalidated } from '../../../web/src/api/http.js';
import { getWorkspaceResource, type WorkspaceResourceDTO } from '../../../web/src/api/workspaceResources.js';
import { terminalResultResourceId } from '../../../web/src/state/display/toolDisplay.js';
import { resourceActionCommand, resourceFocusCommand } from '../resources/runtimeActions.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import type { ResourceOpenOptions } from '../resources/resourceOpener.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { IClipboardService } from '../../upstream/src/vs/platform/clipboard/common/clipboardService.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IOpenerService } from '../../upstream/src/vs/platform/opener/common/opener.js';
import { Disposable } from '../../upstream/src/vs/base/common/lifecycle.js';

export function inspectItem(owner: ThreadOwner, request: ThreadItemInspectionRequest, signal?: AbortSignal): Promise<ThreadItemInspectionDTO> {
  return inspectThreadItem(0, workspaceRequestKey(owner), owner.sessionId, owner.threadId, request, signal);
}

/** 只在菜单接受后查询；请求／Trace 交回发起 Tab 原有定位链路。 */
export class ChatItemActions extends Disposable {
  constructor(
    @IQuickInputService private readonly quick: IQuickInputService,
    @IClipboardService private readonly clipboard: IClipboardService,
    @IEditorService private readonly editors: IEditorService,
    @IEditorGroupsService private readonly groups: IEditorGroupsService,
    @IOpenerService private readonly opener: IOpenerService,
    @ICommandService private readonly commands: ICommandService,
  ) { super(); }

  private async run(groupId: number, action: (signal: AbortSignal, check: () => void) => Promise<void>): Promise<void> {
    const gatewayId = workspaceContext.getSnapshot().gatewayId, controller = new AbortController();
    const invalidate = () => controller.abort(new Error(t('quickAccess.resource.identityChanged')));
    const releaseToken = onGatewayTokenInvalidated(0, invalidate);
    const releaseGateway = workspaceContext.subscribe(() => { if (workspaceContext.getSnapshot().gatewayId !== gatewayId) invalidate(); });
    const check = () => {
      controller.signal.throwIfAborted();
      if (this._store.isDisposed) throw new Error(t('chat.itemMenu.sourceGone'));
      if (!this.groups.getGroup(groupId)) throw new Error(t('quickAccess.resource.invokingGroupClosed'));
    };
    try { check(); await action(controller.signal, check); }
    finally { releaseToken(); releaseGateway(); }
  }

  openModelRequest(origin: ThreadOwner, groupId: number, target: ModelRequestTarget): Promise<void> {
    return this.run(groupId, async (signal, check) => {
      const owner = { ...origin, sessionId: target.sessionId, threadId: target.threadId };
      const path = `/api/v1/sessions/${encodeURIComponent(owner.sessionId)}/threads/${encodeURIComponent(owner.threadId)}/llm-request-logs/by-model-call/${encodeURIComponent(target.modelCallId)}`;
      const match = await gateway.request<LLMRequestLogMatchDTO>(path, { signal }, workspaceRequestKey(owner));
      check();
      const uri = await resourceReference(ThreadInput.resourceForOwner(owner));
      check();
      const options: ResourceOpenOptions = { editorOptions: {
        sourceGroup: groupId, backyardRequestLog: match, backyardLogRecord: true,
      } };
      await this.opener.open(uri, options);
    });
  }

  openForkSource(uri: string, groupId: number, label?: string): Promise<void> {
    return this.run(groupId, async () => {
      const options: ResourceOpenOptions = { backyardResourceLabel: label, editorOptions: { sourceGroup: groupId } };
      await this.opener.open(uri, options);
    });
  }

  private async selectContextSource(sources: NonNullable<ChatItemTarget['contextSources']>) {
    return sources.length === 1 ? sources[0] : (await this.quick.pick(sources.map(value => ({
      label: value.name, description: value.detail, value,
    })), { placeHolder: t('chat.contextNotice.chooseSource') }))?.value;
  }

  /** 菜单与详情中的全文按钮共用同一打开链路和发起编辑器组。 */
  openContent(owner: ThreadOwner, groupId: number, target: ChatItemTarget, contentName?: string): Promise<void> {
    return this.run(groupId, async (signal, check) => {
      if (target.contextSources) {
        const source = await this.selectContextSource(target.contextSources);
        check();
        if (source) await this.editors.openEditor({ resource: withWorkspaceFileConnection(contextContentUri(owner, source.reference), owner.gatewayConnectionId), label: source.name,
          options: { pinned: true, sourceGroup: groupId } });
        return;
      }
      let itemId = target.itemIds?.at(-1)?.id;
      if (target.itemIds && target.itemIds.length > 1) {
        const pick = await this.quick.pick(target.itemIds.map((item, index) => ({ label: `${index + 1}. ${item.kind}`, description: item.id, item })),
          { placeHolder: t('chat.itemMenu.chooseItem') });
        check();
        if (!pick) return;
        itemId = pick.item.id;
      }
      const result = await inspectItem(owner, { operation: 'content_metadata', item_id: itemId,
        message_id: itemId ? undefined : target.messageId }, signal);
      check();
      const variants = result.contents.flatMap((content, index) => {
        if (contentName) return content.name === contentName && content.encoding === 'utf-8' && !content.uri
          ? [{ label: content.name, index, preview: false }] : [];
        if (content.uri) return [{ label: content.name, index, preview: false }];
        return content.language === 'markdown' ? [
          { label: t('chat.itemMenu.previewMarkdown'), description: content.name, index, preview: true },
          { label: t('chat.itemMenu.sourceMarkdown'), description: content.name, index, preview: false },
        ] : [{ label: content.name, description: content.language, index, preview: false }];
      });
      if (contentName && variants.length !== 1) {
        throw new Error(t('chat.itemMenu.skillSnapshotUnavailable', contentName));
      }
      const pick = variants.length === 1 ? variants[0] : await this.quick.pick(variants, {
        placeHolder: t('chat.itemMenu.chooseContent'),
      });
      check();
      if (!pick) return;
      const content = result.contents[pick.index];
      if (content.uri) {
        const options: ResourceOpenOptions = { openExternal: false, backyardResourceOwner: owner, editorOptions: { sourceGroup: groupId } };
        await this.opener.open(content.uri, options); return;
      }
      const resource = withWorkspaceFileConnection(itemContentUri(owner, result.location!.item_id, pick.index, content), owner.gatewayConnectionId);
      const label = decodeURIComponent(resource.path.slice(resource.path.lastIndexOf('/') + 1));
      await this.editors.openEditor({ resource, label, options: { pinned: true, sourceGroup: groupId,
        override: content.language === 'markdown' ? pick.preview ? 'vscode.markdown.preview.editor' : 'default' : undefined } });
    });
  }

  copyInput(owner: ThreadOwner, groupId: number, itemId: string): Promise<void> {
    return this.run(groupId, async (signal, check) => {
      const { contents } = await inspectItem(owner, { operation: 'input_text', item_id: itemId }, signal);
      check();
      const text = contents[0]?.content;
      if (!text) throw new Error(t('chat.itemMenu.sourceGone'));
      await this.clipboard.writeText(text);
    });
  }

  revealTerminal(owner: ThreadOwner, groupId: number, id: string): Promise<void> {
    return this.run(groupId, async (signal, check) => {
      const resource = await getWorkspaceResource(0, workspaceRequestKey(owner), id, signal, false);
      check();
      if (resource.kind !== 'terminal' || resource.resource_id !== id) throw new Error(t('chat.itemMenu.terminalUnavailable'));
      await this.commands.executeCommand(resourceFocusCommand, { owner, resource });
    });
  }

  actions(request: ChatItemMenuRequest, thread: ThreadOwner, groupId: number,
    navigate: (result: ThreadItemInspectionDTO, owner: ThreadOwner) => void): ChatItemMenuAction[] {
    const target = request.target;
    const owner = target ? { ...thread, sessionId: target.sessionId, threadId: target.threadId } : thread;
    const boundary = target?.itemIds?.at(-1)?.id;
    const enabled = Boolean(boundary || target?.messageId);
    const sources = target?.contextSources;
    if (sources) return [
      { id: 'openContextContent', label: t('chat.contextNotice.open'),
        tooltip: t('chat.contextNotice.openHint'), enabled: sources.length > 0,
        run: () => this.openContent(owner, groupId, { contextSources: sources }) },
      { id: 'copyContextContent', label: t('chat.contextNotice.copy'),
        tooltip: t('chat.contextNotice.copyHint'), enabled: sources.length > 0,
        run: () => this.run(groupId, async (signal, check) => {
          const source = await this.selectContextSource(sources);
          check();
          if (!source) return;
          const result = await inspectItem(owner, { operation: 'content', content_ref: source.reference }, signal);
          check();
          await this.clipboard.writeText(result.contents.map(content => content.content ?? '').join('\n\n'));
        }) },
    ];
    const inspect = (operation: ThreadItemInspectionRequest['operation'], signal: AbortSignal, itemId = boundary) => inspectItem(owner,
      { operation, item_id: itemId, message_id: itemId ? undefined : target?.messageId }, signal);
    const terminal = target?.terminal;
    return [
      ...(terminal ? [{
        id: 'keepTerminal',
        label: t(terminal.singleCommand ? 'resources.keepTerminalExecution' : 'resources.keep'),
        tooltip: t(terminal.singleCommand ? 'resources.keepTerminalExecutionHint' : 'chat.itemMenu.keepTerminalHint'),
        run: () => this.run(groupId, async (signal, check) => {
          const id = terminal.resourceId ?? terminalResultResourceId(
            (await inspect('raw_content', signal, terminal.itemId)).contents.find(content => content.name === 'result')?.content,
          );
          check();
          if (!id) throw new Error(t('chat.itemMenu.terminalUnavailable'));
          const resource = await getWorkspaceResource(0, workspaceRequestKey(owner), id, signal, false);
          check();
          if (resource.kind !== 'terminal' || resource.status === 'deleted') throw new Error(t('chat.itemMenu.terminalUnavailable'));
          const retained = resource.retention_scope === 'workspace' ? resource
            : await this.commands.executeCommand<WorkspaceResourceDTO | undefined>(resourceActionCommand('promote'), { owner, resource });
          check();
          if (retained) await this.commands.executeCommand(resourceFocusCommand, { owner, resource: retained });
        }),
      }] : []),
      { id: 'copyItemUri', label: t('chat.itemMenu.copyUri'), tooltip: t('chat.itemMenu.copyUriHint'), enabled,
        run: () => this.run(groupId, async (signal, check) => {
          const { location } = await inspect('location', signal);
          check();
          const input = new ThreadInput(owner);
          try {
            const uri = await resourceReference(input.resource, undefined, location!.item_id);
            check();
            await this.clipboard.writeText(uri);
          } finally { input.dispose(); }
        }) },
      { id: 'openItemContent', label: t('chat.itemMenu.openContent'), tooltip: t('chat.itemMenu.openContentHint'), enabled,
        run: () => this.openContent(owner, groupId, target ?? {}) },
      ...(['request', 'trace'] as const).map(operation => ({ id: `locateItem${operation}`, enabled,
        label: t(operation === 'request' ? 'chat.itemMenu.openRequest' : 'chat.itemMenu.openTrace'),
        tooltip: t(operation === 'request' ? 'chat.itemMenu.openRequestHint' : 'chat.itemMenu.openTraceHint'),
        run: () => this.run(groupId, async (signal, check) => { const result = await inspect(operation, signal); check(); navigate(result, owner); }),
      })),
    ];
  }
}
