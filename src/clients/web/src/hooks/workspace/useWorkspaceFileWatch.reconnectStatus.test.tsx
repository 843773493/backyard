import { afterEach, describe, expect, spyOn, test } from "bun:test";
import React from "react";
import { act, create, type ReactTestRenderer } from "react-test-renderer";

import * as api from "../../api";
import { useWorkspaceFileWatch } from "./useWorkspaceFileWatch";

const PORT = 49_503;

let renderer: ReactTestRenderer | undefined;

async function flush(): Promise<void> {
  await act(async () => {
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  });
}

async function mountWatch(onStatusChange: (message: string) => void): Promise<void> {
  function Probe(): React.ReactNode {
    useWorkspaceFileWatch({
      active: true,
      port: PORT,
      workspaceId: "ws_watch",
      paths: ["/tmp/shortcut"],
      onOverflow: () => undefined,
      onStatusChange,
    });
    return null;
  }
  await act(async () => {
    renderer = create(<Probe />);
  });
}

afterEach(() => {
  if (renderer) {
    act(() => renderer!.unmount());
    renderer = undefined;
  }
});

describe("useWorkspaceFileWatch 重连后的状态对齐", () => {
  test("首次就绪重核范围且不写恢复状态", async () => {
    const statuses: string[] = [];
    const streamSpy = spyOn(api, "streamWorkspaceFileEvents")
      .mockImplementation(async (_port, _paths, options) => {
        options?.onReady?.([]);
        await new Promise<void>((resolve) => {
          options?.signal?.addEventListener("abort", () => resolve());
        });
      });

    await mountWatch((message) => statuses.push(message));
    await flush();
    await flush();

    // 一次成功建连不该宣称「已恢复」——只有真的从断流里接回来才写恢复文案。
    expect(statuses).toEqual([]);

    streamSpy.mockRestore();
  });
});
