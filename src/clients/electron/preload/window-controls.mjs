import { contextBridge, ipcRenderer } from 'electron';

if (process.isMainFrame) {
  if (process.argv.includes('--backyard-update-trial')) {
    contextBridge.exposeInMainWorld('backyardUpdateTrial', {
      readState: () => ipcRenderer.invoke('backyard:update-trial', 'read-state'),
      /** @param {{current_version: string; status: string; operation: string}} result */
      ready: result => ipcRenderer.invoke('backyard:update-trial', 'ready', result),
    });
  }
  if (process.platform === 'win32') {
    contextBridge.exposeInMainWorld('backyardWindowControls', {
      /** @param {string} active @param {string} inactive */
      setSymbolColors(active, inactive) {
        ipcRenderer.send('backyard:window-control-colors', active, inactive);
      },
    });
  }
  contextBridge.exposeInMainWorld('backyardThreadAttention', {
    /** @param {number} count @param {string} description */
    setUnreadSessions(count, description) {
      ipcRenderer.send('backyard:unread-session-badge', count, description);
    },
    ...(process.argv.includes('--backyard-unread-notifications') ? {
      ...(process.platform === 'win32' ? {
        openWindowsNotificationSettings: () => ipcRenderer.invoke('backyard:open-notification-settings'),
      } : {}),
      /** @param {string} title @param {string} body @param {boolean} sound */
      notifyUnreadSession(title, body, sound) {
        ipcRenderer.send('backyard:unread-session-notification', title, body, sound);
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
