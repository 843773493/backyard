import { expect, test } from "bun:test";
import { useRef } from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { undoFocusedTree, useTreeUndo } from "./useResourceTreeSelection";

test("宿主只派发给实际焦点树，替换回调和卸载不遗留接收者", () => {
  const calls: string[] = [];
  const tree = {
    dataset: { selectionKey: "a" },
    closest(selector: string) { return selector.startsWith("[data-") || selector === '[role="tree"]' ? this : null; },
  } as unknown as HTMLElement;
  function Host({ id }: { id: string }) {
    const ref = useRef(tree);
    useTreeUndo(ref, key => calls.push(id + ":" + key));
    return null;
  }
  let renderer!: ReactTestRenderer;
  act(() => { renderer = create(<Host id="first" />); });
  expect(undoFocusedTree(tree)).toBe(true);
  act(() => renderer.update(<Host id="second" />));
  expect(undoFocusedTree(tree)).toBe(true);
  expect(undoFocusedTree(null)).toBe(false);
  act(() => renderer.unmount());
  expect(undoFocusedTree(tree)).toBe(false);
  expect(calls).toEqual(["first:a", "second:a"]);
});
