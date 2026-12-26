import { expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import AnchoredOverlay from "./AnchoredOverlay";
import TooltipButton from "./TooltipButton";

const wait = (ms: number) => act(async () => {
  await new Promise(resolve => setTimeout(resolve, ms));
});

test("列表提示停稳一秒才显示，滚动取消等待和已显示的提示，普通按钮仍用短延迟", async () => {
  const owner = new EventTarget();
  const element = { ownerDocument: owner, getRootNode: () => owner, matches: () => true };
  const pointer = { pointerType: "mouse", currentTarget: element, buttons: 0 };
  let tree!: ReactTestRenderer;
  act(() => {
    tree = create(<>
      <TooltipButton tooltip="工具">工具</TooltipButton>
      <TooltipButton tooltipMode="list" tooltip="文件路径">文件</TooltipButton>
    </>, { createNodeMock: () => element });
  });
  const [tool, row] = tree.root.findAllByType("button");
  const tips = () => tree.root.findAllByProps({ role: "tooltip" }).map(node => node.props.children);
  try {
    act(() => tool.props.onPointerEnter(pointer));
    await wait(450);
    expect(tips()).toEqual(["工具"]);
    act(() => {
      tool.props.onPointerLeave(pointer);
      row.props.onPointerEnter(pointer);
    });
    await wait(550);
    act(() => row.props.onPointerMove(pointer));
    await wait(550);
    expect(tips()).toEqual([]);
    await wait(550);
    expect(tips()).toEqual(["文件路径"]);
    expect(tree.root.findByType(AnchoredOverlay).props).toMatchObject({
      placement: "right", fallbackAxisSideDirection: "start",
    });
    act(() => { owner.dispatchEvent(new Event("scroll")); });
    expect(tips()).toEqual([]);
    act(() => {
      row.props.onPointerMove(pointer);
      owner.dispatchEvent(new Event("scroll"));
    });
    await wait(1100);
    expect(tips()).toEqual([]);
    act(() => row.props.onFocus(pointer));
    expect(tips()).toEqual(["文件路径"]);
    act(() => row.props.onPointerLeave(pointer));
    expect(tips()).toEqual([]);
  } finally {
    act(() => tree.unmount());
  }
});
