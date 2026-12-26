import { errorSummary } from '../../../web/src/utils/errorMessage.js';
import { t } from '../../../shared/core/i18n/index.js';
import { addDisposableListener, getWindow, isActiveElement, isHTMLTextAreaElement } from '../../upstream/src/vs/base/browser/dom.js';
import { StandardMouseEvent } from '../../upstream/src/vs/base/browser/mouseEvent.js';
import { Separator, toAction } from '../../upstream/src/vs/base/common/actions.js';
import { CancellationTokenSource } from '../../upstream/src/vs/base/common/cancellation.js';
import { escapeIcons } from '../../upstream/src/vs/base/common/iconLabels.js';
import { KeyCode, KeyMod } from '../../upstream/src/vs/base/common/keyCodes.js';
import { decodeKeybinding } from '../../upstream/src/vs/base/common/keybindings.js';
import { combinedDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { OS } from '../../upstream/src/vs/base/common/platform.js';
import { IClipboardService } from '../../upstream/src/vs/platform/clipboard/common/clipboardService.js';
import { IContextMenuService } from '../../upstream/src/vs/platform/contextview/browser/contextView.js';
import { IKeybindingService } from '../../upstream/src/vs/platform/keybinding/common/keybinding.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import type { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IQuickInputService } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { createTextInputActions } from '../../upstream/src/vs/workbench/browser/actions/textInputActions.js';
import type { ComposerEditorController } from '../../../web/src/hooks/composer/useComposerInputHistory.js';

const cut = 'editor.action.clipboardCutAction';
const copy = 'editor.action.clipboardCopyAction';
const paste = 'editor.action.clipboardPasteAction';
const selectAll = 'editor.action.selectAll';
const shortcuts = new Map([[cut, KeyCode.KeyX], [copy, KeyCode.KeyC], [paste, KeyCode.KeyV], [selectAll, KeyCode.KeyA]]);

export function bindComposerTextMenu(instantiation: IInstantiationService, container: HTMLElement,
  getRecall: () => ComposerEditorController['recallRecent']) {
  const show = (event: MouseEvent | KeyboardEvent) => {
    const input = event.target;
    if (event.defaultPrevented || !isHTMLTextAreaElement(input) || !input.closest('.composer-surface') || input.disabled) return;
    event.preventDefault();
    event.stopPropagation();
    const window = getWindow(input);
    const anchor = event.type === 'contextmenu' ? new StandardMouseEvent(window, event as MouseEvent) : input;
    input.focus({ preventScroll: true });
    const enabled = (id: string) => {
      if (input.disabled) return false;
      if (id === selectAll) return Boolean(input.value);
      if (id === paste) return !input.readOnly;
      return input.selectionStart !== input.selectionEnd && (id === copy || !input.readOnly);
    };
    instantiation.invokeFunction(accessor => {
      const clipboard = accessor.get(IClipboardService);
      const keys = accessor.get(IKeybindingService);
      const notifications = accessor.get(INotificationService);
      const actions = createTextInputActions(clipboard, accessor.get(ILogService)).filter(action => shortcuts.has(action.id))
        .map(action => toAction({
          id: action.id,
          label: action.label,
          enabled: enabled(action.id),
          run: async () => {
            if (!input.checkVisibility() || !enabled(action.id)) return;
            input.focus({ preventScroll: true });
            if (action.id === selectAll) input.select();
            else if (action.id !== paste) await action.run(input);
            else {
              try {
                const nativePaste = clipboard.triggerPaste(window.vscodeWindowId);
                if (nativePaste) return await nativePaste;
                const { value, selectionStart, selectionEnd } = input;
                // 直接读取以区分空剪贴板和浏览器拒绝访问。
                const text = await window.navigator.clipboard.readText();
                // 等权限提示期间，切走或继续编辑都应优先于迟到的粘贴。
                if (!text || !isActiveElement(input) || !enabled(paste) || value !== input.value
                  || selectionStart !== input.selectionStart || selectionEnd !== input.selectionEnd) return;
                // 让真实 input 事件进入原 React 草稿处理，并保留浏览器撤销栈。
                if (!input.ownerDocument.execCommand('insertText', false, text)) notifications.error(t('composer.textMenu.pasteFailed'));
              } catch (error) {
                notifications.error(errorSummary(error, t('composer.textMenu.pasteFailed')));
              }
            }
          },
        }));
      const recall = getRecall();
      actions.push(new Separator(), toAction({ id: 'backyard.composer.recentInputs', label: t('composer.history.menu'),
        enabled: Boolean(recall), run: async () => {
          if (!recall || getRecall() !== recall || !input.checkVisibility()) return;
          input.focus({ preventScroll: true });
          await recall(async (entries, signal) => {
            const quick = instantiation.invokeFunction(services => services.get(IQuickInputService));
            const cancellation = new CancellationTokenSource();
            const cancel = () => cancellation.cancel();
            signal.addEventListener('abort', cancel, { once: true });
            try {
              const selected = await quick.pick(entries.map(entry => ({ entry,
                label: escapeIcons(entry.content.replace(/\s+/g, ' ').trim().slice(0, 160) || t('composer.history.attachmentOnly')),
                description: entry.createdAt ? new Date(entry.createdAt).toLocaleString() : undefined,
              })), { placeHolder: t(entries.length ? 'composer.history.placeholder' : 'composer.history.empty'),
                sortByLabel: false }, cancellation.token);
              return selected?.entry;
            } finally {
              signal.removeEventListener('abort', cancel);
              cancellation.dispose();
            }
          });
        } }));
      accessor.get(IContextMenuService).showContextMenu({
        getAnchor: () => anchor,
        autoSelectItem: anchor === input,
        getKeyBinding: ({ id }) => {
          const code = shortcuts.get(id);
          return code === undefined ? undefined : keys.resolveKeybinding(decodeKeybinding(KeyMod.CtrlCmd | code, OS)!)[0];
        },
        getActions: () => actions,
      });
    });
  };

  return combinedDisposable(
    addDisposableListener(container, 'contextmenu', show),
    addDisposableListener(container, 'keydown', event => {
      if (event.key === 'ContextMenu' || (event.key === 'F10' && event.shiftKey)) show(event);
    }),
  );
}
