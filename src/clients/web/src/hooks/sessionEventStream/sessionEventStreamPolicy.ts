import type { JobStatus } from "../../types/backend";


/** Job 已终结的状态集合：主动对账与后台会话活动只要命中其一，就必须停止把
 * 该 Job 当作在运行任务。此前两份逐字相同的副本分别存在于 job 对账与后台
 * 会话活动 hook，取值漂移会让两条链路对「任务是否已结束」给出不同判断。 */
export const TERMINAL_JOB_STATUSES = new Set<JobStatus>([
  "completed",
  "succeeded",
  "failed",
  "cancelled",
  "timed_out",
]);

/** 连续重连次数上限：连接成功（有活动）会把计数归零，因此这里限制的是
 * 「连续若干次都没能建立连接」的退避上限，耗尽后调用方必须给出可见终态。 */
export const SESSION_STREAM_MAX_RECONNECT_ATTEMPTS = 6;

const SESSION_STREAM_RECONNECT_INITIAL_MS = 1_000;
const SESSION_STREAM_RECONNECT_MAX_MS = 30_000;
const SESSION_STREAM_RECONNECT_JITTER_RATIO = 0.2;

export function sessionStreamReconnectDelay(
  attempt: number,
  randomValue: number = Math.random(),
): number {
  if (!Number.isInteger(attempt) || attempt < 0) {
    throw new Error(`事件流重连次数无效: ${attempt}`);
  }
  if (!Number.isFinite(randomValue) || randomValue < 0 || randomValue > 1) {
    throw new Error(`事件流重连随机值无效: ${randomValue}`);
  }

  const exponentialDelay = Math.min(
    SESSION_STREAM_RECONNECT_INITIAL_MS * 2 ** attempt,
    SESSION_STREAM_RECONNECT_MAX_MS,
  );
  const jitterMultiplier =
    1 - SESSION_STREAM_RECONNECT_JITTER_RATIO
    + 2 * SESSION_STREAM_RECONNECT_JITTER_RATIO * randomValue;
  return Math.round(
    Math.min(
      exponentialDelay * jitterMultiplier,
      SESSION_STREAM_RECONNECT_MAX_MS,
    ),
  );
}
