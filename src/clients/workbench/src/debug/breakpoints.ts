import { sha256 } from '@noble/hashes/sha2.js';
import { DeferredPromise } from '../../upstream/src/vs/base/common/async.js';
import { Emitter } from '../../upstream/src/vs/base/common/event.js';
import { encodeHex, VSBuffer } from '../../upstream/src/vs/base/common/buffer.js';
import { t } from '../../../shared/core/i18n/index.js';
import { validateNodeDebugConfigurationDTO } from '../../../../shared/sseRuntimeValidators.js';
import { defineRealtimeEvent, RealtimeProtocolError } from '../../../../shared/realtime.js';
import { consumeRealtimeSubscription } from '../../../web/src/api/stream/realtime.js';
import { workspaceHeader } from '../../../web/src/api/http.js';
import type { NodeDebugConfigurationDTO, NodeDebugBreakpointPatchRequest, NodeDebugUpdateBreakpointParams, WorkspaceFileRootsDTO } from '../../../web/src/types/protocol_generated/boxteam/workspace/v2/public.js';
import type { URI } from '../../upstream/src/vs/base/common/uri.js';
import type { ITextModel } from '../../upstream/src/vs/editor/common/model.js';
import type { IBreakpoint, IBreakpointData, IBreakpointUpdateData, IDebugService } from '../../upstream/src/vs/workbench/contrib/debug/common/debug.js';
import type { DebugModel } from '../../upstream/src/vs/workbench/contrib/debug/common/debugModel.js';
import type { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { gateway } from '../workspace/agentApi.js';
import { workspaceFileSource, workspaceFileUri } from '../workspace/workspaceFiles.js';
import type { DebugSelection } from './adapter.js';

interface SelectedConfiguration {
  readonly target: DebugSelection;
  readonly id: string;
  readonly name: string;
  readonly lifetime: AbortController;
  readonly debug: IDebugService;
  readonly notification: INotificationService;
  root?: string;
  snapshot?: NodeDebugConfigurationDTO;
  busy: boolean;
  connected: boolean;
}

type NullableBreakpointFields = 'condition' | 'hit_condition' | 'log_message';
type Update = Omit<NodeDebugUpdateBreakpointParams, NullableBreakpointFields> & {
  [K in NullableBreakpointFields]?: NodeDebugUpdateBreakpointParams[K] | null;
};

type Changes = Partial<Pick<NodeDebugBreakpointPatchRequest, 'add' | 'remove'>> & { update?: Update[] };

let selected: SelectedConfiguration | undefined;
const selectionChanged = new Emitter<void>();
export const onBreakpointSelectionChanged = selectionChanged.event;
export function workspaceBreakpointConfiguration(workspaceKey: string | undefined): NodeDebugConfigurationDTO | undefined {
  if (selected?.target.source === 'workspace' && selected.target.workspaceKey === workspaceKey && selected.connected) {
    return selected.snapshot;
  }
}

export function breakpointSelectionLabel() {
  if (!selected) return undefined;
  return {
    name: selected.snapshot?.name ?? selected.name,
    scope: selected.target.source,
    owner: selected.target.title,
    ready: selected.connected && !!selected.snapshot,
  };
}

export function unavailableBreakpointMessage(): string {
  if (!selected) return t('workbench.debug.selectBreakpointConfiguration');
  if (!selected.snapshot) return t('workbench.debug.breakpointSelectionUnavailable');
  return t('workbench.debug.breakpointSourceMismatch');
}

function isDisplayedBreakpointConfiguration(owner: DebugSelection, configurationId: string): boolean {
  if (selected?.id !== configurationId || selected.target.workspaceKey !== owner.workspaceKey) return false;
  const target = selected.target;
  return owner.source === 'thread' ? target.source === 'thread' && target.sessionId === owner.sessionId && target.threadId === owner.threadId
    : target.source === 'workspace';
}

const breakpointProjectionPrefix = (snapshot: NodeDebugConfigurationDTO) =>
  `${snapshot.configuration_id}@${snapshot.revision}:`;

function storedBreakpointId(selection: SelectedConfiguration, id: string): string {
  if (!selection.snapshot) throw new Error(t('workbench.debug.breakpointEditStale'));
  const prefix = breakpointProjectionPrefix(selection.snapshot);
  if (!id.startsWith(prefix)) throw new Error(t('workbench.debug.breakpointEditStale'));
  return id.slice(prefix.length);
}

export function scopedBreakpointSessionData(owner: DebugSelection, configurationId: string,
  points: ReadonlyMap<string, DebugProtocol.Breakpoint>): Map<string, DebugProtocol.Breakpoint> | undefined {
  if (!selected?.snapshot || !isDisplayedBreakpointConfiguration(owner, configurationId)) return undefined;
  const prefix = breakpointProjectionPrefix(selected.snapshot);
  return new Map([...points].map(([id, value]) => [prefix + id, value]));
}

export function captureBreakpointDraft(uri?: URI): (() => boolean) | undefined {
  if (uri?.scheme !== 'boxteam-file') return;
  const selection = selected, snapshot = selection?.snapshot;
  // 打开条件／日志断点编辑器时固定目标。未保存的草稿不能随配置选择漂移。
  return () => !!snapshot && selected === selection && selection?.connected === true && selection.snapshot === snapshot;
}
export const fromScope = (target: DebugSelection) => new URLSearchParams(target.source === 'thread'
  ? { session_id: target.sessionId, thread_id: target.threadId } : undefined);

function configResource(selection: SelectedConfiguration): string {
  const prefix = selection.target.source === 'workspace' ? '/workspace' : '';
  return `/api/v1/debug/node${prefix}/configurations/${encodeURIComponent(selection.id)}?${fromScope(selection.target)}`;
}

function publish(selection: SelectedConfiguration, value: NodeDebugConfigurationDTO | undefined): void {
  if (selected !== selection || !selection.root
    || (value && selection.snapshot && (selection.snapshot.revision ?? 0) >= (value.revision ?? 0))) return;
  selection.snapshot = value;
  selectionChanged.fire();
  const model = selection.debug.getModel() as DebugModel;
  model.removeBreakpoints(model.getBreakpoints().filter(point => point.originalUri.scheme === 'boxteam-file'));
  if (!value) return;
  const prefix = breakpointProjectionPrefix(value);
  for (const point of value.breakpoints) {
    const path = selection.root + '/' + point.path.split('/').map(segment => encodeURIComponent(segment).replace(/[!'()*]/g, char => '%' + char.charCodeAt(0).toString(16).toUpperCase())).join('/');
    const uri = workspaceFileUri(selection.target, path, selection.root);
    model.addBreakpoints(uri, [{
      id: prefix + point.breakpoint_id, lineNumber: point.line, column: point.column,
      enabled: point.enabled !== false && (point.relocation_status ?? 'current') === 'current',
      condition: point.condition ?? undefined,
      hitCondition: point.hit_condition?.toString(), logMessage: point.log_message ?? undefined,
    }]);
  }
}

export async function selectBreakpointConfiguration(
  debug: IDebugService, notification: INotificationService, target: DebugSelection, configurationId: string,
  name: string, preloadedRoots?: WorkspaceFileRootsDTO,
): Promise<boolean> {
  if (selected) {
    publish(selected, undefined);
    selected.lifetime.abort();
  }
  const selection: SelectedConfiguration = {
    debug, notification, target, id: configurationId, name, busy: false, connected: false, lifetime: new AbortController(),
  };
  selected = selection;
  selectionChanged.fire();
  const { signal } = selection.lifetime;
  const roots = preloadedRoots ?? await gateway.request<WorkspaceFileRootsDTO>('/api/v1/workspace/files/roots', { signal }, target.workspaceKey);
  if (selected !== selection) return false;
  selection.root = roots.workspace_uri;
  const query = fromScope(target);
  query.set('configuration_id', configurationId);
  const ready = new DeferredPromise<void>();
  signal.addEventListener('abort', () => void ready.complete(), { once: true });
  const stream = consumeRealtimeSubscription(0, () => ({
    path: `/api/v1/debug/node/configuration-events?${query}`, headers: workspaceHeader(target.workspaceKey),
  }), {
    signal,
    onDisconnected: () => { selection.connected = false; publish(selection, undefined); },
    allowEnd: () => selected !== selection || selection.lifetime.signal.aborted,
    events: {
      configuration: defineRealtimeEvent(data => {
        const value = data as NodeDebugConfigurationDTO;
        if (!validateNodeDebugConfigurationDTO(data) || value.configuration_id !== configurationId) {
          throw new RealtimeProtocolError('无效的配置断点快照');
        }
        return value;
      }, value => { selection.connected = true; publish(selection, value); void ready.complete(); }),
      removed: defineRealtimeEvent(data => data, () => {
        publish(selection, undefined);
        selection.lifetime.abort();
        notification.warn(t('workbench.debug.breakpointConfigurationRemoved'));
      }),
    },
  });
  void stream.catch((error: unknown) => {
    if (!signal.aborted && selected === selection) {
      publish(selection, undefined);
      if (ready.isResolved) notification.error(error instanceof Error ? error : String(error));
      else void ready.error(error);
    }
  });
  await ready.p;
  return selected === selection && selection.snapshot !== undefined;
}

export function allowsBoxteamBreakpoint(model: ITextModel): boolean {
  const state = selected;
  if (!state?.connected || !state.snapshot || !state.root || !/\.(c|m)?js$/i.test(model.uri.path)) return false;
  const source = workspaceFileSource(model.uri);
  return source.gatewayId === state.target.gatewayId && source.workspaceId === state.target.workspaceId
    && source.path.startsWith(state.root + '/');
}

function checkedSelection(uri: URI): SelectedConfiguration {
  const state = selected;
  if (!state?.connected || !state.snapshot || !state.root) throw new Error(t('workbench.debug.selectBreakpointConfiguration'));
  const source = workspaceFileSource(uri);
  if (source.gatewayId !== state.target.gatewayId || source.workspaceId !== state.target.workspaceId
    || !source.path.startsWith(state.root + '/') || !/\.(c|m)?js$/i.test(uri.path)) {
    throw new Error(t('workbench.debug.breakpointSourceMismatch'));
  }
  return state;
}

function fileDigest(model: ITextModel | null): string {
  if (!model) throw new Error(t('workbench.debug.breakpointSourceUnavailable'));
  return encodeHex(VSBuffer.wrap(sha256(new TextEncoder().encode(model.getValue(undefined, true)))));
}

async function patch(state: SelectedConfiguration, changes: Changes, digest?: string): Promise<NodeDebugConfigurationDTO | undefined> {
  const revision = state.snapshot?.revision;
  if (selected !== state || revision === undefined) throw new Error(t('workbench.debug.selectBreakpointConfiguration'));
  if (state.busy) throw new Error(t('workbench.debug.breakpointEditPending'));
  state.busy = true;
  try {
    const response = await gateway.request<NodeDebugConfigurationDTO>(
      `/api/v1/debug/node/configurations/${encodeURIComponent(state.id)}/breakpoints?${fromScope(state.target)}`,
      { method: 'PATCH', body: JSON.stringify({ expected_revision: revision, source_digest: digest, ...changes }) },
      state.target.workspaceKey);
    if (state.connected) publish(state, response);
    return selected === state ? response : undefined;
  } catch (error) {
    if (selected === state && state.connected) {
      // 失败也以 owner 的当前快照重新启用界面。
      publish(state, undefined);
      try {
        const current = await gateway.request<NodeDebugConfigurationDTO>(configResource(state), {}, state.target.workspaceKey);
        if (state.connected) publish(state, current);
      }
      catch (reloadError) { state.notification.error(reloadError instanceof Error ? reloadError : String(reloadError)); }
    }
    throw error;
  } finally { state.busy = false; }
}

function hitCondition(input: string | undefined): number | undefined {
  if (!input) return undefined;
  if (!/^[1-9]\d*$/.test(input) || !Number.isSafeInteger(Number(input))) {
    throw new Error(t('workbench.debug.hitCountInvalid'));
  }
  return Number(input);
}

export async function toggleBoxteamBreakpointLines(model: ITextModel, lines: readonly number[]): Promise<void> {
  const state = checkedSelection(model.uri), source = workspaceFileSource(model.uri);
  const points = state.debug.getModel().getBreakpoints({ uri: model.uri });
  const remove = points.filter(point => lines.includes(point.lineNumber)).map(point => storedBreakpointId(state, point.getId()));
  const add = lines.filter(line => !points.some(point => point.lineNumber === line)).map(line => ({
    path: source.path, line, column: 1, enabled: true,
  }));
  await patch(state, { add, remove }, add.length ? fileDigest(model) : undefined);
}

export async function addBoxteamBreakpoints(uri: URI, model: ITextModel | null, points: IBreakpointData[]): Promise<IBreakpoint[]> {
  const state = checkedSelection(uri), source = workspaceFileSource(uri);
  if (points.some(point => point.triggeredBy || point.mode)) throw new Error(t('workbench.debug.breakpointModeUnsupported'));
  const value = await patch(state, { add: points.map(point => ({
    path: source.path, line: point.lineNumber, column: point.column ?? 1, enabled: point.enabled,
    condition: point.condition, hit_condition: hitCondition(point.hitCondition), log_message: point.logMessage,
  })) }, fileDigest(model));
  if (!value) return [];
  return state.debug.getModel().getBreakpoints({ uri }).filter(item =>
    points.some(point => point.lineNumber === item.lineNumber && (point.column ?? 1) === (item.column ?? 1)));
}

export async function updateBoxteamBreakpoints(uri: URI, model: ITextModel | null, updates: Map<string, IBreakpointUpdateData>): Promise<void> {
  // 编辑器调整装饰位置不是用户提交断点；显式编辑单独走此入口。
  const state = checkedSelection(uri);
  const points = state.snapshot?.breakpoints ?? [];
  await patch(state, { update: [...updates].map(([id, point]) => {
    if (point.triggeredBy || point.mode) throw new Error(t('workbench.debug.breakpointModeUnsupported'));
    const breakpointId = storedBreakpointId(state, id);
    if (!points.some(item => item.breakpoint_id === breakpointId)) throw new Error(t('workbench.debug.breakpointConfigurationRemoved'));
    return { breakpoint_id: breakpointId, line: point.lineNumber, column: point.column,
      ...('condition' in point ? { condition: point.condition ?? null } : {}),
      ...('hitCondition' in point ? { hit_condition: hitCondition(point.hitCondition) ?? null } : {}),
      ...('logMessage' in point ? { log_message: point.logMessage ?? null } : {}) };
  }) }, fileDigest(model));
}

export async function removeBoxteamBreakpoints(points: readonly IBreakpoint[]): Promise<void> {
  if (!points.length) return;
  const state = checkedSelection(points[0].originalUri);
  await patch(state, { remove: points.map(point => storedBreakpointId(state, point.getId())) });
}

export async function toggleBoxteamBreakpoints(points: readonly IBreakpoint[], enabled: boolean): Promise<void> {
  if (!points.length) return;
  const state = checkedSelection(points[0].originalUri);
  await patch(state, { update: points.map(point => ({ breakpoint_id: storedBreakpointId(state, point.getId()), enabled })) });
}
