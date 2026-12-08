import { describe, expect, spyOn, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import * as apiBarrel from "../../api";
import { useWorkspaceFileWatch } from "./useWorkspaceFileWatch";

async function flush(): Promise<void> {
  await act(async () => {
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  });
}

async function mountFileWatch(
  onStatusChange: (message: string) => void,
): Promise<ReactTestRenderer> {
  function Harness(): React.ReactNode {
    useWorkspaceFileWatch({
      active: true,
      port: 49_740,
      workspaceId: "ws-file-watch",
      paths: ["/workspace"],
      onOverflow: () => undefined,
      onStatusChange,
    });
    return null;
  }
  let renderer: ReactTestRenderer | undefined;
  await act(async () => {
    renderer = create(<Harness />);
  });
  return renderer!;
}

describe("useWorkspaceFileWatch 共享恢复", () => {
  test("共享入口交付传输失败后不在 Hook 重开第二份预算", async () => {
    const streamSpy = spyOn(apiBarrel, "streamWorkspaceFileEvents")
      .mockRejectedValue(new Error("连接被拒绝"));
    const statuses: string[] = [];
    const renderer = await mountFileWatch((message) => statuses.push(message));

    await flush();
    expect(streamSpy).toHaveBeenCalledTimes(1);
    expect(statuses).toEqual(["连接被拒绝"]);
    for (let round = 0; round < 10; round += 1) await flush();

    expect(streamSpy).toHaveBeenCalledTimes(1);
    streamSpy.mockRestore();
    act(() => renderer.unmount());
  });

  test("同一共享调用再次建立时报告恢复，卸载即取消", async () => {
    let observed: Parameters<typeof apiBarrel.streamWorkspaceFileEvents>[2];
    const streamSpy = spyOn(apiBarrel, "streamWorkspaceFileEvents")
      .mockImplementation(async (_port, _paths, options) => {
        observed = options;
        await new Promise<void>((resolve) => {
          options?.signal?.addEventListener("abort", () => resolve(), { once: true });
        });
      });
    const statuses: string[] = [];
    const renderer = await mountFileWatch((message) => statuses.push(message));

    expect(streamSpy).toHaveBeenCalledTimes(1);
    act(() => {
      observed?.onReady?.([]);
      observed?.onReady?.([]);
    });
    expect(statuses).toHaveLength(1);
    expect(statuses[0]).toContain("恢复");

    await act(async () => renderer.unmount());
    expect(observed?.signal?.aborted).toBe(true);
    streamSpy.mockRestore();
  });
});
