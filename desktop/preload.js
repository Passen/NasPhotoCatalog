const { contextBridge, ipcRenderer } = require('electron')
contextBridge.exposeInMainWorld('desktopApi', {
  isDesktop: true,
  minimizeToTray: () => ipcRenderer.send('minimize-to-tray')
})
