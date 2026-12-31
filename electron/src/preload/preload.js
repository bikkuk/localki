const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('electron', {
  selectFolder: () => ipcRenderer.invoke('select-folder'),
  selectFile: () => ipcRenderer.invoke('select-file'),
  openPath: (p) => ipcRenderer.invoke('open-path', p),
  getBackendUrl: () => ipcRenderer.invoke('get-backend-url'),
  openSourceFile: (filePath, pageNumber) => ipcRenderer.invoke('open-source-file', filePath, pageNumber),
  saveFile: (buffer, defaultName) => ipcRenderer.invoke('save-file', buffer, defaultName),
  startWatcher: () => ipcRenderer.invoke('start-watcher'),
  stopWatcher: (pid) => ipcRenderer.invoke('stop-watcher', pid),
})
