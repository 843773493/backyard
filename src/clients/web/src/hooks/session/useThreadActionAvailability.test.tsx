import React, { useState } from "react";
import { expect, spyOn, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { ObservationInvalidatedError } from "../../api/stream/sharedObservation";
import { HttpRequestError } from "../../api/http";
import * as sessions from "../../api/session/sessions";
import { mergeThreadSelection } from "../../state/session/sessions";
import type { ThreadSelectionDTO } from "../../types/backend";
import { useThreadActionAvailability } from "./useThreadActionAvailability";

test("精确 Thread 仅接受当前观察的有效版本，旧动作不能借新目标的确认放行", async () => {
  const observations: Array<{
    signal: AbortSignal;
    frame: (selection: ThreadSelectionDTO) => void;
    disconnect: () => void;
    fail: (error: Error) => void;
  }> = [];
  const observe = spyOn(sessions, "observeThreadSelection").mockImplementation((_port, _workspace, _session, _thread, signal, frame, disconnect) =>
    new Promise<void>((resolve, fail) => {
      observations.push({ signal, frame, disconnect: disconnect!, fail });
      signal.addEventListener("abort", () => resolve(), { once: true });
    }));
  const errors: string[] = [];
  const onError = (message: string) => errors.push(message);
  let value!: ReturnType<typeof useThreadActionAvailability>;
  function Probe({ threadId, cachedHistory = false }: { threadId: string; cachedHistory?: boolean }) {
    const [selection, setSelection] = useState<ThreadSelectionDTO | null>(null);
    const applySelection = React.useCallback((next: ThreadSelectionDTO) => setSelection(current => mergeThreadSelection(current, next)), []);
    value = useThreadActionAvailability({
      active: true, workspaceKey: "workspace", sessionId: "session", threadId, selection, cachedHistory, applySelection, onError,
    });
    return null;
  }
  const selection = {
    session_id: "session", thread_id: "main", agent_id: "default", model_plan_id: "default", revision: 2,
    session_node_revision: 7, thread_catalog_revision: 10, session_archived_at: undefined, archived_at: undefined,
    session_archive_operation: undefined, thread_archive_operation: undefined, thread_delete_operation: undefined,
  } satisfies ThreadSelectionDTO;
  let renderer: ReactTestRenderer | undefined;
  try {
    act(() => { renderer = create(<Probe threadId="main" />); });
    const first = observations[0]!;
    const oldAction = value.requireAction;
    act(() => first.frame({ ...selection, thread_id: "not-my-thread" }));
    expect(value.connection?.status).toBe("checking");
    act(() => first.frame(selection));
    expect(oldAction("write")).toEqual(selection);

    act(() => {
      first.disconnect();
      // 执行检查不能等待 React 提交下一个渲染。
      expect(() => oldAction("write")).toThrow();
    });
    expect(value.connection?.status).toBe("disconnected");
    act(() => first.frame({ ...selection, thread_catalog_revision: 9 }));
    expect(() => oldAction("write")).toThrow();
    act(() => first.frame({ ...selection }));
    expect(oldAction("write")).toEqual(selection);
    const running = { operation_id: "archive-operation", sequence: 1, state: "running", receipt_revision: 1 };
    act(() => first.frame({ ...selection, thread_archive_operation: running }));
    expect(value.archive?.restore).toBeNull();
    expect(() => oldAction("write")).toThrow();
    expect(() => oldAction("archive")).toThrow();
    act(() => first.frame({ ...selection, thread_archive_operation: { ...running, state: "rejected", receipt_revision: 2 } }));
    expect(oldAction("write").thread_archive_operation?.state).toBe("rejected");

    act(() => renderer!.update(<Probe threadId="main" cachedHistory />));
    expect(value.write).toBeNull();
    expect(value.submit).not.toBeNull();
    expect(() => oldAction("submit")).toThrow();
    act(() => renderer!.update(<Probe threadId="child" />));
    expect(first.signal.aborted).toBe(true);
    act(() => first.frame(selection));
    expect(value.connection?.status).toBe("checking");
    const next = { ...selection, thread_id: "child", archived_at: "2026-12-09T00:00:00Z" };
    act(() => observations[1]!.frame(next));
    expect(value.archive?.restore).toBe("thread");
    expect(value.history).toBeNull();
    expect(() => value.requireAction("write")).toThrow();
    expect(value.requireAction("archive")).toEqual(next);
    expect(() => oldAction("archive")).toThrow();

    await act(async () => { observations[1]!.fail(new HttpRequestError(403, "Forbidden", "目标授权已撤销", "/selection", null)); });
    expect(value.connection?.status).toBe("denied");
    expect(value.accessDenied).toBe(true);
    expect(value.archive).toBeNull();
    expect(errors[0]).toContain("目标授权已撤销");
    act(() => value.retry());
    expect(value.connection?.status).toBe("checking");
    expect(value.accessDenied).toBe(true);
    expect(observations).toHaveLength(3);
    act(() => observations[2]!.frame(next));
    expect(value.accessDenied).toBe(false);
    await act(async () => observations[2]!.fail(new ObservationInvalidatedError()));
    act(() => {
      value.denyAccess(new ObservationInvalidatedError());
      observations[2]!.frame(next);
    });
    expect(value.accessDenied).toBe(true);
    expect(value.connection?.status).toBe("denied");
    expect(() => value.requireAction("archive")).toThrow();
    expect(errors).toHaveLength(2);
  } finally {
    act(() => renderer?.unmount());
    observe.mockRestore();
  }
});
