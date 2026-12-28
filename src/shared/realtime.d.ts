export const REALTIME_IDLE_TIMEOUT_MS: number;
export interface RealtimeSubscriptionRequest {
  path: string;
  method?: "GET" | "POST";
  headers?: Record<string, string>;
  body?: string;
}
export class RealtimeDisconnectedError extends TypeError {
  constructor(message: string, context?: {
    subscriptionId?: number;
    path?: string;
    cause?: unknown;
    stableWindowEligible?: boolean;
  });
  readonly subscriptionId?: number;
  readonly path?: string;
  readonly stableWindowEligible: boolean;
}
export class RealtimeConnectionExhaustedError extends Error {}
export function isTemporaryRealtimeStatus(status: number): boolean;
export function runWithRealtimeReconnect(
  operation: (markEstablished: () => void, sent: () => void) => Promise<void>,
  signal?: AbortSignal,
  options?: { retryLimit?: number; url?: string },
): Promise<void>;
export class RealtimeTransportError extends Error {
  constructor(status: number, message: string, requestId: string | null, context?: {
    detail?: unknown; subscriptionId?: number; path?: string; cause?: unknown;
  });
  readonly localAuthRejected?: boolean;
  readonly status: number;
  readonly requestId: string | null;
  readonly detail?: unknown;
  readonly subscriptionId?: number;
  readonly path?: string;
}
export function openRealtimeSubscription(
  url: string,
  credential: string | Promise<string>,
  request: RealtimeSubscriptionRequest,
  signal?: AbortSignal,
  headerTimeoutMs?: number,
  /** 准入通过时同步返回；返回等待时不占用名额，唤醒后再次复核。 */
  onSend?: (signal: AbortSignal) => void | Promise<void>,
): Promise<RealtimeSubscription>;
export function invalidateRealtimeConnection(url: string): void;

export interface RealtimeFrame { type: "event"; event: string; id: string | null; data: unknown; }
export class RealtimeProtocolError extends Error {}
export interface RealtimeEventDefinition<T = unknown> {
  decode(data: unknown, frame: RealtimeFrame): T;
  handle(value: T, frame: RealtimeFrame, signal: AbortSignal): void | Promise<void>;
}
export function defineRealtimeEvent<T>(decode: (data: unknown, frame: RealtimeFrame) => T,
  handle: (value: T, frame: RealtimeFrame, signal: AbortSignal) => void): RealtimeEventDefinition;
export interface RealtimeSubscription {
  status: number; ok: boolean; headers: Headers; errorBody?: string;
  signal?: AbortSignal;
  events: ReadableStream<RealtimeFrame | { type: "heartbeat" }>;
}
export interface ConsumeRealtimeEventsOptions {
  events: Readonly<Record<string, RealtimeEventDefinition>>;
  signal?: AbortSignal; idleTimeoutMs?: number; idleTimeoutError?: (ms: number) => Error;
  readError?: (cause: unknown) => Error; onActivity?: () => void; yieldBetweenEvents?: boolean;
}
export function consumeRealtimeEvents(subscription: RealtimeSubscription, options: ConsumeRealtimeEventsOptions): Promise<void>;
