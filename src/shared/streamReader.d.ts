export function readStreamChunk<T>(reader: ReadableStreamDefaultReader<T>, options: {
  signal?: AbortSignal; idleTimeoutMs?: number; idleTimeoutError?: (ms: number) => Error;
}, readError: (cause: unknown) => unknown): Promise<ReadableStreamReadResult<T>>;
