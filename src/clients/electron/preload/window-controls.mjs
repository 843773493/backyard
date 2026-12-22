import { contextBridge, ipcRenderer } from 'electron';

if (process.isMainFrame) {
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
      check: () => ipcRenderer.invoke(channel, 'check'),
      download: () => ipcRenderer.invoke(channel, 'download'),
      restart: () => ipcRenderer.invoke(channel, 'restart'),
      cancel: () => ipcRenderer.invoke(channel, 'cancel'),
      source: () => ipcRenderer.invoke(channel, 'source'),
      /** @param {string | null} value */
      setSource: value => ipcRenderer.invoke(channel, 'set-source', value),
      /** @param {(state: import('../main/installed-updates.mjs').InstalledUpdateState) => void} receive */
      observe(receive) {
        /** @type {(event: Electron.IpcRendererEvent, state: import('../main/installed-updates.mjs').InstalledUpdateState) => void} */
        const listener = (_event, state) => receive(state);
        ipcRenderer.on(stateChannel, listener);
        return () => { ipcRenderer.removeListener(stateChannel, listener); };
      },
    });
  }
}
