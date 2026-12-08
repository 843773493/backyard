import { contextBridge, ipcRenderer } from 'electron';

if (process.isMainFrame) {
  contextBridge.exposeInMainWorld('boxteamWindowControls', {
    /** @param {string} active @param {string} inactive */
    setSymbolColors(active, inactive) {
      ipcRenderer.send('boxteam:window-control-colors', active, inactive);
    },
  });
}
