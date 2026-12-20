import { contextBridge, ipcRenderer } from 'electron';

if (process.isMainFrame) {
  if (process.platform === 'win32') {
    contextBridge.exposeInMainWorld('boxteamWindowControls', {
      /** @param {string} active @param {string} inactive */
      setSymbolColors(active, inactive) {
        ipcRenderer.send('boxteam:window-control-colors', active, inactive);
      },
    });
  }
  contextBridge.exposeInMainWorld('boxteamThreadAttention', {
    /** @param {number} count @param {string} description */
    setUnreadSessions(count, description) {
      ipcRenderer.send('boxteam:unread-session-badge', count, description);
    },
    ...(process.argv.includes('--boxteam-unread-notifications') ? {
      /** @param {string} title @param {string} body @param {boolean} sound */
      notifyUnreadSession(title, body, sound) {
        ipcRenderer.send('boxteam:unread-session-notification', title, body, sound);
      },
    } : {}),
  });
  if (process.argv.includes('--boxteam-managed-updates')) {
    const channel = 'boxteam:installed-update';
    const stateChannel = 'boxteam:installed-update-state';
    contextBridge.exposeInMainWorld('boxteamInstalledUpdates', {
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
