import { expect, mock, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { useDisclosureFocus, useTranscriptView, type TranscriptView } from "./TranscriptViewContext";
import type { DisclosureOverrides } from "../../state/timeline/transcriptNodes";

test("自动收起只收回被隐藏子树的焦点，不抢 Composer 焦点", () => {
  const child = {}, composer = {};
  const tree = {activeElement:composer};
  const focus = mock(() => {});
  const header = {focus};
  const root = {getRootNode:()=>tree,contains:(node:object)=>node===child};
  function Disclosure({open}:{open:boolean}) {
    const refs = useDisclosureFocus(open);
    return <section ref={refs.root}><button ref={refs.header} />{open ? <div /> : null}</section>;
  }
  let renderer!:ReactTestRenderer;
  act(()=>{renderer=create(<Disclosure open />, {createNodeMock:element=>element.type==="section" ? root : header});});
  try {
    act(()=>renderer.update(<Disclosure open={false} />));
    expect(focus).not.toHaveBeenCalled();
    act(()=>renderer.update(<Disclosure open />));
    tree.activeElement=child;
    act(()=>renderer.update(<Disclosure open={false} />));
    expect(focus).toHaveBeenCalledTimes(1);
    expect(focus).toHaveBeenCalledWith({preventScroll:true});
  } finally {act(()=>renderer.unmount());}
});

test("同 Thread 的两个编辑器各自恢复并修改折叠状态", () => {
  const views = new Map<string, TranscriptView>();
  const saved = { group: true };
  function Editor({ id, initial }: { id: string; initial: DisclosureOverrides }) {
    views.set(id, useTranscriptView("thread", initial).transcriptView);
    return null;
  }
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<><Editor id="A" initial={saved} /><Editor id="B" initial={{}} /></>); });
  try {
    expect(views.get("A")!.disclosures).toEqual({ group: true });
    expect(views.get("B")!.disclosures).toEqual({});
    act(() => views.get("B")!.setDisclosure("second", true, false));
    expect(views.get("A")!.disclosures).toEqual({ group: true });
    expect(views.get("B")!.disclosures).toEqual({ second: true });
  } finally { act(() => renderer.unmount()); }
});
