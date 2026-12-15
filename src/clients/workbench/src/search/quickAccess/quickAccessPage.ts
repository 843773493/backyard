import { HttpRequestError } from '../../../../web/src/api/http.js';

export interface SearchPageFailure {
  code?: string;
  retryable?: boolean;
  requery?: boolean;
}
export interface SearchPageState<Item> {
  picks: Item[];
  pending: boolean;
  inputCursor?: string;
  action?: { kind: 'more' | 'retry' | 'requery'; cursor?: string };
}

export function searchPageFailure(error: unknown): SearchPageFailure {
  if (error instanceof TypeError) return { retryable: true };
  if (!(error instanceof HttpRequestError) || !error.detail || typeof error.detail !== 'object') return {};
  const detail = error.detail as Record<string, unknown>;
  return { code: typeof detail.code === 'string' ? detail.code : undefined,
    retryable: detail.retryable === true, requery: detail.requery === true };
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
  } else if (failure.requery) {
    state.picks = [];
    state.action = { kind: 'requery' };
  } else state.action = failure.retryable ? { kind: 'retry', cursor: state.inputCursor } : undefined;
}

export function completeSearchPage<Item>(state: SearchPageState<Item>, cursor?: string): void {
  state.action = cursor === undefined ? undefined : { kind: 'more', cursor };
}
