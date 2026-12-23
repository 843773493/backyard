import { mountInstallationUpdate, type InstallationUpdateSnapshot } from './shell/installationUpdateView.js';
import { getGatewayToken, invalidateGatewayToken } from '../../web/src/api/http.js';
import { setLocaleResources } from '../../shared/core/i18n/index.js';
import en from '../../shared/core/i18n/messages/en.json';
import zh from '../../shared/core/i18n/messages/zh-cn.json';

setLocaleResources(navigator.language.toLowerCase().startsWith('zh') ? 'zh-cn' : 'en',
  navigator.language.toLowerCase().startsWith('zh') ? zh : en);

interface TrialBridge {
  readState(): Promise<InstallationUpdateSnapshot>;
  ready(snapshot: { current_version: string | null | undefined; status: string; operation: string | null }): Promise<void>;
}
const trial = (window as Window & { backyardUpdateTrial?: TrialBridge }).backyardUpdateTrial;
const root = document.getElementById('maintenance')!;
if (!root) throw new Error('缺少软件更新容器');
let sawBackendUnavailable = false;

async function request(method: 'GET' | 'POST', body?: string): Promise<InstallationUpdateSnapshot> {
  const path = '/api/gateway/maintenance/installation-update';
  let token = await getGatewayToken(0);
  let response = await fetch(path, { method, body, credentials: 'include', cache: 'no-store',
    headers: { 'X-Local-Token': token, ...(body ? { 'Content-Type': 'application/json' } : {}) } });
  if (response.status === 401) {
    invalidateGatewayToken(0);
    token = await getGatewayToken(0);
    if (method === 'GET') response = await fetch(path, { method, credentials: 'include', cache: 'no-store',
      headers: { 'X-Local-Token': token } });
  }
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${await response.text()}`);
  const envelope = await response.json() as { data?: InstallationUpdateSnapshot };
  if (!envelope.data) throw new Error('更新状态缺少 data');
  return envelope.data;
}

async function read(): Promise<InstallationUpdateSnapshot> {
  if (trial) return trial.readState();
  let snapshot: InstallationUpdateSnapshot;
  try { snapshot = await request('GET'); }
  catch (error) { sawBackendUnavailable = true; throw error; }
  if (snapshot.backend_status === 'ready' && sawBackendUnavailable) window.location.reload();
  if (snapshot.backend_status === 'failed' || snapshot.backend_status === 'starting') sawBackendUnavailable = true;
  return snapshot;
}

async function start(): Promise<void> {
if (trial) {
  const snapshot = await read();
  const view = mountInstallationUpdate(root, { read: async () => snapshot, act: async () => { throw new Error('试启动期间只读'); } }, { trial: true });
  await view.ready;
  await new Promise<void>(resolve => requestAnimationFrame(() => resolve()));
  await trial.ready({ current_version: snapshot.current_version, status: snapshot.status, operation: snapshot.operation });
} else {
  const view = mountInstallationUpdate(root, {
    read,
    async act(action, snapshot) {
      if (action !== 'start' && action !== 'retry' && action !== 'rollback') throw new Error('维护页不支持此操作');
      const body = JSON.stringify({ action, operation: snapshot.operation,
        ...(action === 'rollback' ? { version: snapshot.previous_version } : {}) });
      return request('POST', body);
    },
  });
  window.addEventListener('focus', () => { void view.refresh(); });
}
}
void start().catch(error => {
  const message = document.createElement('p');
  message.setAttribute('role', 'alert');
  message.textContent = `软件更新页启动失败：${String(error)}`;
  root.append(message);
});
