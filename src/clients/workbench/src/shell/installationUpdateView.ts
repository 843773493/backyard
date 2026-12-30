import { t } from "../../../shared/core/i18n/index.js";
/** 本机安装更新的共享视图；宿主只提供权威快照和操作。 */
export interface InstallationUpdateSnapshot {
  status: 'unsupported' | 'idle' | 'running' | 'current' | 'updated' | 'blocked' | 'failed' | 'ready' | 'checking' | 'available' | 'downloading' | 'preparing' | 'cancelling' | 'restarting';
  operation: string | null;
  version: string | null;
  current_version?: string | null;
  previous_version?: string | null;
  backend_status?: 'ready' | 'failed' | 'starting' | 'external' | 'not-started' | null;
  error?: string | null;
  stage?: 'checking' | 'preparing' | 'switching' | 'retrying' | 'trial' | null;
  source_url?: string | null;
  transferred_bytes?: number | null;
  total_bytes?: number | null;
  received_bytes?: number | null;
  planned_bytes?: number | null;
  reused_bytes?: number | null;
  rollback_blocked_reason?: string | null;
}

export type InstallationUpdateAction = 'start' | 'retry' | 'rollback' | 'cancel' | 'restart' | 'source';
export interface InstallationUpdateHost {
  read(): Promise<InstallationUpdateSnapshot>;
  act(action: InstallationUpdateAction, snapshot: InstallationUpdateSnapshot, value?: string | null): Promise<InstallationUpdateSnapshot>;
}

const updateStatus = (snapshot: InstallationUpdateSnapshot): string =>
  t(`installationUpdate.view.status.${snapshot.stage ?? snapshot.status}`);
const backendStatus = (snapshot: InstallationUpdateSnapshot): string =>
  snapshot.backend_status ? t(`installationUpdate.view.backend.${snapshot.backend_status}`) : '—';

const css = `
.bkyd-update { box-sizing:border-box; display:flex; flex-direction:column; width:min(560px,90vw,100vw - 32px); max-height:min(90vh,100vh - 32px); margin:auto; overflow-wrap:anywhere; color-scheme:var(--bkyd-color-scheme,inherit); scrollbar-color:var(--vscode-scrollbarSlider-background) transparent; border:1px solid var(--vscode-panel-border,#777); border-radius:8px; background:var(--vscode-editor-background,Canvas); color:var(--vscode-editor-foreground,CanvasText); font:14px/1.5 system-ui,sans-serif; box-shadow:0 8px 28px #0003 }
.bkyd-update * { box-sizing:border-box }
.bkyd-update h1 { flex:none; margin:0; padding:24px 24px 0; font-size:22px; line-height:1.3 }
.bkyd-update-body { overflow:auto; padding:0 24px; user-select:text }
.bkyd-update dl { display:grid; grid-template-columns:max-content 1fr; gap:6px 16px; margin:16px 0 }
.bkyd-update dt { color:var(--vscode-descriptionForeground,CanvasText) }
.bkyd-update dd { margin:0; overflow-wrap:anywhere }
.bkyd-update .error { padding:10px; background:var(--vscode-inputValidation-errorBackground,#7f1d1d); color:var(--vscode-inputValidation-errorForeground,var(--vscode-editor-foreground,#fff)); border:1px solid var(--vscode-inputValidation-errorBorder,#a44); border-radius:4px; white-space:pre-wrap; overflow-wrap:anywhere }
.bkyd-update .actions { display:flex; flex-wrap:wrap; gap:8px }
.bkyd-update > .actions { flex:none; padding:16px 24px 24px }
.bkyd-update form .actions { margin-top:16px }
@media (max-height:360px) {
  .bkyd-update { display:block; overflow:auto }
  .bkyd-update-body { overflow:visible }
}
.bkyd-update button { min-height:32px; padding:5px 12px; border:1px solid var(--vscode-button-border,transparent); border-radius:4px; background:var(--vscode-button-background,#2463a6); color:var(--vscode-button-foreground,#fff); cursor:pointer }
.bkyd-update button:disabled { opacity:.5; cursor:default }
.bkyd-update button:focus-visible { outline:2px solid var(--vscode-focusBorder,#007fd4); outline-offset:2px }
.bkyd-update input { width:100%; min-height:32px; padding:5px 8px; background:var(--vscode-input-background,Canvas); color:var(--vscode-input-foreground,CanvasText); border:1px solid var(--vscode-input-border,#777); border-radius:4px }
.bkyd-update input:focus-visible { outline:2px solid var(--vscode-focusBorder,#007fd4); outline-offset:2px }
.bkyd-update progress { width:100%; height:10px }
`;
function installStyle(document: Document): void {
  if (document.getElementById('bkyd-update-style')) return;
  const style = document.createElement('style');
  style.id = 'bkyd-update-style';
  style.textContent = css;
  document.head.append(style);
}

export function mountInstallationUpdate(target: HTMLElement, host: InstallationUpdateHost, options: { trial?: boolean; close?: () => void; stream?: boolean; desktop?: boolean } = {}): { ready: Promise<void>; refresh(): Promise<void>; update(snapshot: InstallationUpdateSnapshot): void; showError(error: unknown): void; setStreamConnected(connected: boolean): void; dispose(): void } {
  const document = target.ownerDocument;
  installStyle(document);
  const root = document.createElement('section');
  root.className = 'bkyd-update';
  root.setAttribute('aria-label', t('installationUpdate.view.viewTitle'));
  target.append(root);
  let current: InstallationUpdateSnapshot | undefined;
  let disposed = false;
  let busy = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let reading = false;
  let pendingRead = false;
  let deadline = 0;
  let progress = '';
  let revision = 0;
  let expectedOperation: string | null = null;
  let notice: string | undefined;
  let streamConnected = options.stream ?? false;
  let editingSource = false;
  let sourceDraft = '';
  function appendText(parent: HTMLElement, tag: string, value: string, className?: string): HTMLElement {
    const element = document.createElement(tag);
    element.textContent = value;
    if (className) element.className = className;
    parent.append(element);
    return element;
  }
  function button(label: string, action: () => void, disabled = false, userOnly = true): void {
    const element = document.createElement('button');
    if (userOnly) element.dataset.userOnly = '';
    element.type = 'button'; element.textContent = label; element.disabled = disabled;
    element.addEventListener('click', action);
    actions.append(element);
  }
  const actions = document.createElement('div'); actions.className = 'actions';
  const body = document.createElement('div');
  body.className = 'bkyd-update-body';
  appendText(root, 'h1', t('installationUpdate.view.viewTitle'));
  root.append(body, actions);
  function render(snapshot: InstallationUpdateSnapshot, message?: string): void {
    body.replaceChildren();
    const details = document.createElement('dl');
    const row = (label: string, value: string | null | undefined) => { appendText(details, 'dt', label); appendText(details, 'dd', value || '—'); };
    row(t('installationUpdate.view.currentProgram'), snapshot.current_version);
    row(t('installationUpdate.view.target'), snapshot.version);
    row(t('installationUpdate.view.previous'), snapshot.previous_version);
    if (snapshot.source_url) {
      const source = URL.parse(snapshot.source_url);
      row(t('installationUpdate.view.source'), source?.origin);
    }
    row(t('installationUpdate.view.updateStatus'), updateStatus(snapshot));
    row(t('installationUpdate.view.backendStatus'), backendStatus(snapshot));
    body.append(details);
    const total = snapshot.total_bytes ?? snapshot.planned_bytes;
    const transferred = snapshot.transferred_bytes ?? snapshot.received_bytes;
    if (total && total > 0) {
      const progress = document.createElement('progress');
      progress.max = total; progress.value = Math.min(transferred ?? 0, total);
      progress.setAttribute('aria-label', '下载进度'); body.append(progress);
      appendText(body, 'p', `${Math.round((transferred ?? 0) / 1048576)} / ${Math.round(total / 1048576)} MiB`);
    }
    if (snapshot.error || message || notice) appendText(body, 'p', message || notice || snapshot.error || '', 'error');
    if (snapshot.rollback_blocked_reason) appendText(body, 'p', t('installationUpdate.view.rollbackBlocked', snapshot.rollback_blocked_reason), 'error');
    if (editingSource) {
      const form = document.createElement('form');
      const label = document.createElement('label');
      label.textContent = t('installationUpdate.view.sourcePrompt');
      const input = document.createElement('input');
      input.type = 'url'; input.value = sourceDraft;
      input.placeholder = t('installationUpdate.view.sourcePlaceholder');
      input.addEventListener('input', () => { sourceDraft = input.value; });
      label.append(input); form.append(label);
      const controls = document.createElement('div'); controls.className = 'actions';
      const save = document.createElement('button'); save.type = 'submit'; save.textContent = t('installationUpdate.view.saveSource'); save.disabled = busy;
      controls.append(save);
      const reset = document.createElement('button'); reset.type = 'button'; reset.textContent = t('installationUpdate.view.defaultSource'); reset.disabled = busy;
      reset.addEventListener('click', () => { void submit('source', null); }); controls.append(reset);
      const cancel = document.createElement('button'); cancel.type = 'button'; cancel.textContent = t('installationUpdate.view.close');
      cancel.addEventListener('click', () => { editingSource = false; render(snapshot); }); controls.append(cancel);
      form.append(controls);
      form.addEventListener('submit', event => { event.preventDefault(); void submit('source', sourceDraft); });
      body.append(form);
    }
    actions.replaceChildren();
    const active = ['running', 'checking', 'downloading', 'preparing', 'cancelling', 'restarting'].includes(snapshot.status);
    button(t('installationUpdate.view.refresh'), () => { void refresh(); }, busy, false);
    if (options.close) button(t('installationUpdate.view.close'), options.close);
    if (!options.trial && current && snapshot.status !== 'unsupported') {
      if (options.desktop && snapshot.status === 'ready') button(t('installationUpdate.view.restart'), () => { void submit('restart'); }, busy);
      else button(t('installationUpdate.view.start'), () => { void submit('start'); }, busy || active, false);
      if (options.desktop && snapshot.status === 'downloading') button(t('installationUpdate.view.cancel'), () => {
        // 取消由同一个正在下载的操作受理，不等待其 IPC 完成。
        void host.act('cancel', snapshot).then(() => refresh(), showError);
      });
      if (options.desktop) button(t('installationUpdate.view.editSource'), () => {
        sourceDraft = snapshot.source_url ?? '';
        editingSource = true;
        render(snapshot);
        body.querySelector('input')?.focus();
      }, busy || active);
      if (snapshot.backend_status === 'failed') button(t('installationUpdate.view.retry'), () => { void submit('retry'); }, busy || active);
      if (snapshot.previous_version) button(t('installationUpdate.view.rollback'), () => { void submit('rollback'); }, busy || active || !!snapshot.rollback_blocked_reason);
    }
  }
  function accept(snapshot: InstallationUpdateSnapshot): void {
    const marker = JSON.stringify([snapshot.operation, snapshot.status, snapshot.stage,
      snapshot.transferred_bytes, snapshot.received_bytes, snapshot.backend_status]);
    if (marker !== progress) {
      progress = marker;
      deadline = Date.now() + (snapshot.stage === 'preparing' || snapshot.stage === 'switching' ? 180_000 : 60_000);
    }
    if (expectedOperation && snapshot.operation !== expectedOperation) {
      notice = t('installationUpdate.view.operationChanged');
      expectedOperation = null;
    } else notice = undefined;
    current = snapshot;
    revision++;
    render(snapshot);
    schedule();
  }
  function schedule(): void {
    if (disposed || options.trial || streamConnected || timer ||
      (current && current.status !== 'running' && current.backend_status !== 'starting')) return;
    if (Date.now() >= deadline) {
      notice = t('installationUpdate.view.unknown');
      if (current) render(current);
      return;
    }
    timer = setTimeout(() => { timer = undefined; void refresh(false); }, 1500);
  }
  async function refresh(rearm = true): Promise<void> {
    // 桌面操作直到解包完成才返回，期间 IPC 观察仍须读取真实进度。
    if (disposed || (busy && !options.desktop)) return;
    if (timer) { clearTimeout(timer); timer = undefined; }
    if (rearm && Date.now() >= deadline) deadline = Date.now() + 60_000;
    if (reading) { revision++; pendingRead = true; return; }
    reading = true;
    const issued = ++revision;
    try {
      const next = await host.read();
      if (disposed || revision !== issued) return;
      accept(next);
    } catch (error) {
      if (!disposed && revision === issued) {
        if (!current && !deadline) deadline = Date.now() + 60_000;
        notice = t('installationUpdate.view.readError', String(error));
        render(current ?? { status:'failed', operation:null, version:null });
        schedule();
      }
      if (options.trial) throw error;
    } finally {
      reading = false;
      if (pendingRead && !disposed) { pendingRead = false; void refresh(false); }
    }
  }
  function update(_snapshot: InstallationUpdateSnapshot): void {
    if (disposed) return;
    if (busy) return;
    // 事件与 GET 没有可比较的序号；统一从 owner 读取，避免迟到事件倒退状态。
    void refresh();
  }
  function showError(error: unknown): void {
    if (disposed) return;
    notice = t('installationUpdate.view.readError', String(error));
    render(current ?? { status: 'failed', operation: null, version: null });
  }
  function setStreamConnected(connected: boolean): void {
    if (streamConnected === connected) return;
    streamConnected = connected;
    if (connected && timer) { clearTimeout(timer); timer = undefined; }
    else if (!connected) {
      deadline = Date.now() + (current?.stage === 'preparing' || current?.stage === 'switching' ? 180_000 : 60_000);
      schedule();
    }
  }
  async function submit(action: InstallationUpdateAction, source?: string | null): Promise<void> {
    if (busy || !current) return;
    const before = current;
    if (action === 'rollback' && !window.confirm(t('installationUpdate.view.confirmRollback', before.previous_version))) return;
    const issued = ++revision;
    pendingRead = false;
    let succeeded = false;
    busy = true; render(current);
    try {
      const next = await host.act(action, before, source);
      if (disposed) return;
      if (!options.desktop && (action === 'start' || action === 'rollback') &&
        (!next.operation || (next.operation === before.operation && next.status !== 'running'))) {
        throw new Error(t('installationUpdate.view.operationMismatch'));
      }
      if (action === 'source') editingSource = false;
      if (!options.desktop && (action === 'start' || action === 'rollback')) expectedOperation = next.operation;
      if (revision === issued) accept(next);
      succeeded = true;
    } catch (error) {
      if (!disposed) notice = t('installationUpdate.view.actionError', String(error));
    } finally {
      busy = false;
      if (!disposed && current) render(current);
      if (!disposed && succeeded) void refresh();
      else if (!disposed) schedule();
    }
  }
  const ready = refresh();
  return { ready, refresh, update, showError, setStreamConnected, dispose() { disposed = true; if (timer) clearTimeout(timer); root.remove(); } };
}
