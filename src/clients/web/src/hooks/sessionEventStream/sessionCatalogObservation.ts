import {
  streamSessionCatalogSnapshots,
  type SessionCatalogSnapshot,
} from "../../api/session/sessionCatalogOperations";
import type { GatewayWorkspaceRequestTarget } from "../../api/workspaceIdentity";

/** 串行消费最新通知；传输由共享入口恢复，消费失败保留原错误并终止。 */
export async function observeSessionCatalogChanges(
  port: number,
  target: GatewayWorkspaceRequestTarget,
  options: {
    signal: AbortSignal;
    onSnapshot: (snapshot: SessionCatalogSnapshot) => Promise<void>;
    onError: (error: unknown) => void;
  },
): Promise<void> {
  if (options.signal.aborted) return;
  const controller = new AbortController();
  const abort = () => controller.abort(options.signal.reason);
  options.signal.addEventListener("abort", abort, { once: true });
  let pending: SessionCatalogSnapshot | null = null;
  let syncing: Promise<void> | null = null;
  let failure: unknown;
  try {
    try {
      await streamSessionCatalogSnapshots(port, target, {
        signal: controller.signal,
        onSnapshot(snapshot) {
          pending = snapshot;
          if (syncing) return;
          syncing = Promise.resolve().then(async () => {
            try {
              while (pending && !controller.signal.aborted) {
                const current = pending;
                pending = null;
                await options.onSnapshot(current);
              }
            } catch (error) {
              failure = error;
              controller.abort();
            } finally {
              syncing = null;
            }
          });
        },
      });
    } catch (error) {
      failure ??= error;
    }
    if (syncing) await syncing;
    if (options.signal.aborted) return;
    const cause = failure ?? new Error("会话目录推送连接已关闭");
    options.onError(cause);
  } finally {
    options.signal.removeEventListener("abort", abort);
    controller.abort();
    if (syncing) await syncing;
  }
}
