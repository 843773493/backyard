import React from "react";
import { expect, test } from "bun:test";
import { act, create } from "react-test-renderer";
import { t } from "../../../../shared/core/i18n/index.js";
import type { useComposerVoice } from "../../hooks/composer/useComposerVoice";
import { ChatItemMenuContext, type ChatItemMenuRequest } from "../chat/itemContextMenu";
import ComposerActionButtons from "./ComposerActionButtons";
import ComposerInput from "./ComposerInput";

const disabled = { status: "disabled" };
const selected = { status: "available", model: { provider_id: "p", model_id: "m" } };
const noop = () => {};
test("语音快捷操作只替换空闲空发送，执行、附件与命令仍由原主操作处理", () => {
  let menu!: ChatItemMenuRequest;
  const actions: string[] = [];
  function render(dictate: boolean, call: boolean, props: Partial<React.ComponentProps<typeof ComposerActionButtons>> = {}) {
    const voice: ReturnType<typeof useComposerVoice> = { voice: {
      transcription: dictate ? selected : disabled, realtime: call ? selected : disabled,
    }, begin: async live => { actions.push(live ? "call" : "dictate"); },
    caption: { current: null }, activity: undefined, pending: undefined, error: undefined,
    current: undefined, insert: async () => {}, dismiss: noop };
    return <ChatItemMenuContext.Provider value={request => { menu = request; }}>
      <ComposerActionButtons voice={voice} writable hasContent={false} sendBlocked={false} hasActiveJob={false}
        stopPending={false} pausing={false} canResume={false} controlReady defaultStopAction="pause"
        defaultEnterAction="queue" onControl={action => actions.push(action)} onRefreshControl={noop}
        onSend={() => actions.push("send")} {...props} />
    </ChatItemMenuContext.Provider>;
  }
  const view = create(render(false, false));
  const names = () => view.root.findAllByType("button").map(button => button.props["aria-label"]);
  const last = () => view.root.findAllByType("button").at(-1)!;
  const mic = t("voice.composer.listen");
  const live = t("voice.composer.call");
  const empty = t("composer.actions.emptySend");
  expect(names()).toEqual([empty]);
  view.update(render(true, false));
  expect(names()).toEqual([mic, empty]);
  view.update(render(false, true));
  expect(names()).toEqual([live]);
  view.update(render(true, true));
  expect(names()).toEqual([mic, live]);
  for (const button of view.root.findAllByType("button")) button.props.onClick();
  expect(actions).toEqual(["dictate", "call"]);
  view.update(render(true, true, { hasContent: true }));
  expect(names()).toEqual([mic, t("composer.actions.send")]);
  last().props.onClick();
  view.update(render(true, true, { hasContent: true, slashSubmitLabel: "/goal" }));
  expect(names()).toEqual([mic, "/goal"]);
  view.update(render(true, true, { hasContent: true, hasActiveJob: true }));
  expect(names()).toEqual([mic, t("composer.execution.pause")]);
  last().props.onKeyDown({ key: "F10", shiftKey: true, preventDefault: noop, currentTarget: {} });
  expect(menu.actions[0].label).toBe(t("composer.actions.send.after_execution"));
  menu.actions[0].run();
  last().props.onClick();
  view.update(render(true, true, { hasActiveJob: true, defaultStopAction: "interrupt" }));
  expect(names()).toEqual([mic, t("composer.execution.interrupt")]);
  last().props.onClick();
  view.update(render(true, true, { canResume: true }));
  expect(names()).toEqual([mic, t("composer.execution.resume")]);
  last().props.onClick();
  expect(actions).toEqual(["dictate", "call", "send", "send", "pause", "interrupt", "resume"]);
  act(() => view.unmount());
});

test("加号菜单对禁用的附件仍保留语音配置", () => {
  let menu!: ChatItemMenuRequest;
  let configured = 0;
  const view = create(<ChatItemMenuContext.Provider value={request => { menu = request; }}>
    <ComposerInput input={{ readOnly: true }} attachments={{ attachments: [], apiPort: 0, sessionId: null,
      progress: new Map(), onRemove: noop, onRetry: noop }} onAttachFiles={noop}
      onConfigureVoice={() => { configured++; }} actions={null} />
  </ChatItemMenuContext.Provider>);
  const button = view.root.findByType("button");
  expect(button.props["aria-haspopup"]).toBe("menu");
  button.props.onClick({ currentTarget: {} });
  expect(menu.actions.map(item => item.id)).toEqual(["attach", "voice"]);
  expect(menu.actions[0].enabled).toBeFalse();
  menu.actions[1].run();
  expect(configured).toBe(1);
  act(() => view.unmount());
});
