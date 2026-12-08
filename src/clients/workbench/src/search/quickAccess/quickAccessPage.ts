import { HttpRequestError } from '../../../../web/src/api/http.js';

export interface SearchPageFailure {
  code?: string;
  error_owner?: string;
  reason?: string;
  retryable?: boolean;
}
export interface SearchPageState<Item> {
  picks: Item[];
  pending: boolean;
  inputCursor?: string;
  action?: { kind: 'more' | 'retry' | 'requery'; cursor?: string };
}

/** 只解释原 owner 的机器字段；普通冲突或错误正文不能使旧页失效。 */
export function rejectsSearchCursor(failure: SearchPageFailure): boolean {
  const codes: Record<string, readonly string[]> = {
    workspace_discovery: ['invalid_workspace_discovery_cursor', 'stale_workspace_discovery_cursor'],
    session_catalog: ['invalid_catalog_cursor', 'stale_catalog_cursor'],
    session_thread_search: ['invalid_thread_cursor', 'stale_thread_cursor'],
    session_thread_catalog: ['stale_thread_catalog'],
    canonical_history: ['invalid_turn_cursor', 'stale_turn_cursor', 'stale_message_search_cursor'],
    workspace_message_search: ['invalid_turn_cursor', 'stale_message_search_cursor'],
    llm_request_log: ['invalid_request_log_cursor', 'stale_request_log_cursor'],
    trace_event_store: ['invalid_trace_search_cursor', 'stale_trace_search_cursor'],
    runtime_log: ['invalid_runtime_log_cursor', 'stale_runtime_log_cursor'],
  };
  return !!failure.reason && (!!failure.code && !!failure.error_owner && !!codes[failure.error_owner]?.includes(failure.code)
    || failure.error_owner === 'resource_file_operations' && ['invalid_cursor', 'stale_cursor'].includes(failure.reason));
}

export function searchPageFailure(error: unknown): SearchPageFailure {
  if (!(error instanceof HttpRequestError) || !error.detail || typeof error.detail !== 'object') return {};
  const detail = error.detail as Record<string, unknown>;
  return { code: typeof detail.code === 'string' ? detail.code : undefined,
    error_owner: typeof detail.owner === 'string' ? detail.owner : undefined,
    reason: typeof detail.reason === 'string' ? detail.reason : undefined,
    retryable: typeof detail.retryable === 'boolean' ? detail.retryable : undefined };
}

export function beginSearchPage<Item>(state: SearchPageState<Item>, cursor?: string): void {
  state.inputCursor = cursor;
  state.pending = true;
  state.action = undefined;
}

export function mergeSearchPage<Item extends { id: string }>(state: SearchPageState<Item>, items: readonly Item[]): void {
  state.picks = [...new Map([...state.picks, ...items].map(item => [item.id, item])).values()];
}

export function failSearchPage<Item>(state: SearchPageState<Item>, failure: SearchPageFailure): void {
  if (['owner_mismatch', 'owner_unavailable', 'permission_denied', 'scope_gateway_mismatch'].includes(failure.code ?? '')) {
    state.picks = [];
    state.action = undefined;
  } else if (rejectsSearchCursor(failure)) {
    state.picks = [];
    state.action = { kind: 'requery' };
  } else state.action = failure.retryable !== false ? { kind: 'retry', cursor: state.inputCursor } : undefined;
}

export function completeSearchPage<Item>(state: SearchPageState<Item>, cursor?: string): void {
  state.action = cursor === undefined ? undefined : { kind: 'more', cursor };
}
