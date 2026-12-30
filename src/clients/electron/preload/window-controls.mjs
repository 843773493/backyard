import { contextBridge, ipcRenderer } from 'electron';

if (process.isMainFrame) {
  if (process.argv.includes('--backyard-update-trial')) {
    contextBridge.exposeInMainWorld('backyardUpdateTrial', {
      readState: () => ipcRenderer.invoke('backyard:update-trial', 'read-state'),
      /** @param {{current_version: string; status: string; operation: string}} result */
      ready: result => ipcRenderer.invoke('backyard:update-trial', 'ready', result),
    });
  }
  // 代次仅保留在隔离世界。相同来源的重载也必须重新取得绑定。
  /** @type {Promise<number> | undefined} */
  let binding;
  const current = () => binding ??= ipcRenderer.invoke('backyard:native-document').catch(error => {
    binding = undefined;
    throw error;
  });
  /** @param {'badge' | 'colors'} kind @param {string | number} first @param {string} second */
  const publish = async (kind, first, second) => ipcRenderer.invoke('backyard:native-state', await current(), kind, first, second);
  if (process.platform === 'win32') {
    contextBridge.exposeInMainWorld('backyardWindowControls', {
      /** @param {string} active @param {string} inactive */
      setSymbolColors(active, inactive) {
        return publish('colors', active, inactive);
      },
    });
  }
  // 导航目标只留在原页面。主进程只能回传本次通知的随机标识。
  /** @type {Map<string, () => void>} */
  const notificationClicks = new Map();
  ipcRenderer.on('backyard:session-notification-click', (_event, id) => {
    const open = notificationClicks.get(id);
    notificationClicks.delete(id);
    open?.();
  });
  contextBridge.exposeInMainWorld('backyardThreadAttention', {
    /** @param {number} count @param {string} description */
    setUnreadSessions(count, description) {
      return publish('badge', count, description);
    },
    ...(process.argv.includes('--backyard-unread-notifications') ? {
      ...(process.platform === 'win32' ? {
        openWindowsNotificationSettings: async () => ipcRenderer.invoke('backyard:open-notification-settings', await current()),
      } : {}),
      /** @param {string} title @param {string} body @param {boolean} sound @param {() => void} onClick */
      notifyUnreadSession(title, body, sound, onClick) {
        const id = crypto.randomUUID();
        notificationClicks.set(id, onClick);
        if (notificationClicks.size > 128) {
          const oldest = notificationClicks.keys().next();
          if (!oldest.done) notificationClicks.delete(oldest.value);
        }
        void current().then(token => ipcRenderer.send('backyard:unread-session-notification', token, title, body, sound, id))
          .catch(error => { notificationClicks.delete(id); console.error('通知绑定失败', error); });
      },
    } : {}),
  });
  if (process.argv.includes('--backyard-managed-updates')) {
    const channel = 'backyard:installed-update';
    const stateChannel = 'backyard:installed-update-state';
    contextBridge.exposeInMainWorld('backyardInstalledUpdates', {
      state: () => ipcRenderer.invoke(channel, 'state'),
      installation: () => ipcRenderer.invoke(channel, 'installation'),
      retry: () => ipcRenderer.invoke(channel, 'retry'),
      /** @param {string} version */
      rollback: version => ipcRenderer.invoke(channel, 'rollback', version),
      check: () => ipcRenderer.invoke(channel, 'check'),
      download: () => ipcRenderer.invoke(channel, 'download'),
      restart: () => ipcRenderer.invoke(channel, 'restart'),
      cancel: () => ipcRenderer.invoke(channel, 'cancel'),
      source: () => ipcRenderer.invoke(channel, 'source'),
      /** @param {string | null} value */
      setSource: value => ipcRenderer.invoke(channel, 'set-source', value),
      /** @param {(state: import('../main/installed-updates.mjs').InstalledUpdateState, recovered?: boolean) => void} receive */
      observe(receive) {
        /** @type {(event: Electron.IpcRendererEvent, state: import('../main/installed-updates.mjs').InstalledUpdateState, recovered?: boolean) => void} */
        const listener = (_event, state, recovered) => receive(state, recovered);
        ipcRenderer.on(stateChannel, listener);
        return () => { ipcRenderer.removeListener(stateChannel, listener); };
      },
    });
  }
}
