'use strict';

/**
 * Sandboxed preload script for Popper Desktop.
 * IMPORTANT: When BrowserWindow has `sandbox: true`, only `require('electron')`
 * is available here — no Node.js built-in modules may be imported.
 */
function createPopperDesktopBridge(ipcRenderer) {
  if (!ipcRenderer || typeof ipcRenderer.invoke !== 'function') {
    throw new Error('ipcRenderer with invoke() is required');
  }

  return Object.freeze({
    isDesktop: true,
    selectDirectory(options) {
      return ipcRenderer.invoke('popper:select-directory', options);
    },
    openExternal(url) {
      return ipcRenderer.invoke('popper:open-external', url);
    },
    revealPath(targetPath) {
      return ipcRenderer.invoke('popper:reveal-path', targetPath);
    },
    getAppInfo() {
      return ipcRenderer.invoke('popper:app-info');
    },
    setTitleBarTheme(theme) {
      return ipcRenderer.invoke('popper:set-titlebar-theme', theme);
    },
  });
}

if (typeof process !== 'undefined' && process.versions && process.versions.electron) {
  const { contextBridge, ipcRenderer } = require('electron');
  if (contextBridge && typeof contextBridge.exposeInMainWorld === 'function') {
    contextBridge.exposeInMainWorld('popperDesktop', createPopperDesktopBridge(ipcRenderer));
  }
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { createPopperDesktopBridge };
}
