'use strict';
const {contextBridge, ipcRenderer} = require('electron');
const version = process.argv.find(value=>value.startsWith('--reborn-client-version='))?.split('=')[1] || '';
contextBridge.exposeInMainWorld('rebornDesktop', Object.freeze({
  version,
  detectAdb:()=>ipcRenderer.invoke('reborn:detect-adb'),
  saveMobileCredential:value=>ipcRenderer.invoke('reborn:save-mobile-credential',value),
  importMobileCredential:value=>ipcRenderer.invoke('reborn:import-mobile-credential',value),
  connectAdb:value=>ipcRenderer.invoke('reborn:connect-adb',value),
  bridgeStatus:()=>ipcRenderer.invoke('reborn:bridge-status'),
  disconnectAdb:()=>ipcRenderer.invoke('reborn:disconnect-adb')
}));
// Also correct the label when connecting to an older backend web interface.
window.addEventListener('DOMContentLoaded', () => {
  const label = document.querySelector('.version');
  if(label && version) label.textContent='REBORN / v'+version;
});
