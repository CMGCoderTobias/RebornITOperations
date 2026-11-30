'use strict';
const {app, BrowserWindow, Menu, Tray, nativeImage, dialog, shell, session, ipcMain, safeStorage} = require('electron');
const {spawn} = require('node:child_process');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');

const root = __dirname;
// Packaged distribution stays under this project's desktop/ directory.
// Managed versions live beneath the original installation. Keep settings outside them.
function installationRoot() {
  let directory = path.dirname(process.execPath);
  for (let candidate = directory; candidate !== path.dirname(candidate); candidate = path.dirname(candidate)) {
    if (fs.existsSync(path.join(candidate, '.reborn', 'active.json'))) return candidate;
  }
  return directory;
}
const dataDir = process.env.REBORN_DATA_DIR || (app.isPackaged
  ? process.platform === 'linux' ? path.join(process.env.XDG_CONFIG_HOME || path.join(os.homedir(), '.config'), 'reborn-it-operations') : path.resolve(installationRoot(), '../data')
  : path.join(root, 'data'));
const version = process.env.REBORN_APP_VERSION || app.getVersion();
function agentCommand(command) {
  const executable = process.env.REBORN_UPDATE_AGENT_EXE;
  if (!executable || process.env.REBORN_APP_ID !== 'rebornitoperations') return;
  const args = [command, '--app', 'rebornitoperations'];
  if (command === 'health') args.push('--version', process.env.REBORN_APP_VERSION);
  const child = spawn(executable, args, {windowsHide:true, stdio:'ignore'});
  child.on('error', error => log('Updater: '+error.message));
}
const port = process.env.REBORN_PORT || '8741';
let win, tray, quitting = false, appUrl;
let bridgeProcess = null;
let bridgeRuntime = null;
fs.mkdirSync(dataDir, {recursive:true});
function log(message) { fs.appendFileSync(path.join(dataDir,'desktop.log'),new Date().toISOString()+' '+message+'\n'); }
function detectAdb() {
  return new Promise(resolve => {
    const child = spawn(process.platform === 'win32' ? 'adb.exe' : 'adb', ['devices','-l'], {windowsHide:true, stdio:['ignore','pipe','pipe']});
    let stdout='', stderr='';
    child.stdout.on('data', chunk => { stdout += chunk.toString(); });
    child.stderr.on('data', chunk => { stderr += chunk.toString(); });
    child.on('error', error => resolve({ok:false, devices:[], error:error.code === 'ENOENT' ? 'ADB is not installed or is not on PATH.' : error.message}));
    child.on('close', code => {
      const devices = stdout.split(/\r?\n/).slice(1).map(line => line.trim()).filter(line => line && !line.startsWith('*'))
        .map(line => { const [serial,status,...details] = line.split(/\s+/); return {serial,status,details:details.join(' ')}; });
      resolve({ok:code===0, devices, error:code===0?'':(stderr.trim()||`ADB exited with code ${code}.`)});
    });
  });
}
ipcMain.handle('reborn:detect-adb', detectAdb);
const bridgeCredentialFile = () => path.join(dataDir, 'mobile-bridge-credential.json');
function validateCredential(value) {
  if (!value || typeof value !== 'object' || typeof value.secret !== 'string' || !value.secret || typeof value.deviceId !== 'string' || !value.deviceId) throw new Error('A device ID and bridge credential are required.');
  return {deviceId:value.deviceId, credentialId:String(value.credentialId||''), bridgeName:String(value.bridgeName||''), secret:value.secret};
}
function saveBridgeCredential(value) {
  if (!safeStorage.isEncryptionAvailable()) throw new Error('Secure desktop credential storage is unavailable.');
  const credential = validateCredential(value);
  fs.writeFileSync(bridgeCredentialFile(), JSON.stringify({version:1,encrypted:safeStorage.encryptString(JSON.stringify(credential)).toString('base64')}), {mode:0o600});
  return {ok:true,deviceId:credential.deviceId,credentialId:credential.credentialId,bridgeName:credential.bridgeName};
}
function loadBridgeCredential(deviceId) {
  const file=bridgeCredentialFile();
  if(!fs.existsSync(file)) throw new Error('Save this computer’s scoped bridge credential first.');
  if(!safeStorage.isEncryptionAvailable()) throw new Error('Secure desktop credential storage is unavailable.');
  const saved=JSON.parse(fs.readFileSync(file,'utf8'));
  const credential=JSON.parse(safeStorage.decryptString(Buffer.from(saved.encrypted,'base64')));
  if(credential.deviceId!==deviceId) throw new Error('The saved bridge credential belongs to a different registered device.');
  return validateCredential(credential);
}
const bridgePort = () => Number(process.env.REBORN_BRIDGE_PORT||8765);
const bridgeUrl = () => `http://127.0.0.1:${bridgePort()}`;
function bridgePython() { return process.env.REBORN_PYTHON || (process.platform==='win32'?'python':'python3'); }
function bridgeScript() { return path.join(root,'bridge','reborn_bridge.py'); }
async function bridgeRequest(method, endpoint, controlToken, body) {
  const response=await fetch(bridgeUrl()+endpoint,{method,headers:{'X-Reborn-Session-Token':controlToken,'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body),signal:AbortSignal.timeout(2500)});
  const value=await response.json().catch(()=>({error:'Bridge returned invalid JSON.'}));
  if(!response.ok) { const error=new Error(value.error||`Bridge request failed (${response.status}).`); error.status=response.status; error.value=value; throw error; }
  return value;
}
async function waitForBridge(controlToken) {
  for(let attempt=0;attempt<20;attempt++) { try { return await bridgeRequest('GET','/v1/session/status',controlToken); } catch { await new Promise(resolve=>setTimeout(resolve,250)); } }
  throw new Error('The local ADB bridge did not start. Check that Python and ADB are installed.');
}
async function stopBridge() {
  const runtime=bridgeRuntime;
  if(!runtime && !bridgeProcess)return {ok:true,state:'stopped'};
  if(runtime) { try { await bridgeRequest('POST','/v1/session/stop',runtime.controlToken); } catch(error) { log('Bridge stop: '+error.message); } }
  if(bridgeProcess) { bridgeProcess.kill(); bridgeProcess=null; }
  bridgeRuntime=null;
  return {ok:true,state:'stopped'};
}
async function connectBridge(value) {
  const deviceId=String(value?.deviceId||'');
  if(!deviceId) throw new Error('A registered device is required.');
  const detected=await detectAdb();
  const ready=(detected.devices||[]).filter(device=>device.status==='device');
  if(!ready.length) return {ok:false,adb:detected,error:(detected.devices||[]).some(device=>device.status==='unauthorized')?'Unlock the phone and approve USB debugging, then retry.':detected.error||'No authorized USB ADB device detected.'};
  const credential=loadBridgeCredential(deviceId);
  await stopBridge();
  const pairingCode=crypto.randomBytes(9).toString('base64url');
  const controlToken=crypto.randomBytes(24).toString('base64url');
  const env={...process.env,REBORN_BRIDGE_TOKEN:pairingCode,REBORN_PAIRING_CODE:pairingCode,REBORN_SESSION_TOKEN:controlToken,REBORN_MOBILE_TOKEN:credential.secret,REBORN_MOBILE_API_URL:process.env.REBORN_MOBILE_API_URL||'http://127.0.0.1:8743',REBORN_DEVICE_SERIAL:ready[0].serial,REBORN_BRIDGE_PORT:String(bridgePort()),REBORN_BRIDGE_BIND:'127.0.0.1',REBORN_BRIDGE_AUTOSTART:'0'};
  if(!fs.existsSync(bridgeScript())) throw new Error('The managed bridge helper is not installed with this desktop build.');
  bridgeProcess=spawn(bridgePython(),[bridgeScript()],{env,windowsHide:true,stdio:['ignore','pipe','pipe']});
  bridgeProcess.stderr.on('data',chunk=>log('Bridge: '+chunk.toString().trim()));
  bridgeProcess.on('error',error=>log('Bridge process: '+error.message));
  bridgeProcess.on('exit',()=>{bridgeProcess=null;bridgeRuntime=null;});
  bridgeRuntime={controlToken,pairingCode,deviceId,serial:ready[0].serial};
  try {
    await waitForBridge(controlToken);
    const started=await bridgeRequest('POST','/v1/session/start',controlToken);
    const session=started.session||{};
    return {ok:true,state:session.state,serial:session.serial||ready[0].serial,pairingCode,session};
  } catch(error) { await stopBridge(); return {ok:false,error:error.message,adb:detected}; }
}
ipcMain.handle('reborn:save-mobile-credential',(_event,value)=>saveBridgeCredential(value));
ipcMain.handle('reborn:import-mobile-credential',async(_event,value)=>{
  const deviceId=String(value?.deviceId||'');
  if(!deviceId) throw new Error('A registered device is required.');
  const result=await dialog.showOpenDialog(win,{title:'Import legacy bridge credential',properties:['openFile'],filters:[{name:'Credential recovery file',extensions:['txt']},{name:'All files',extensions:['*']} ]});
  if(result.canceled||!result.filePaths.length)return {ok:false,canceled:true};
  const source=result.filePaths[0];
  const raw=fs.readFileSync(source,'utf8').replace(/^\uFEFF/,'').trim();
  if(!/^[A-Za-z0-9._~:-]{16,512}$/.test(raw))throw new Error('The selected file is not a supported single-line bridge credential.');
  const saved=saveBridgeCredential({deviceId,credentialId:'legacy-import',bridgeName:'Imported legacy credential',secret:raw});
  return {...saved,source:path.basename(source)};
});
ipcMain.handle('reborn:connect-adb',(_event,value)=>connectBridge(value));
ipcMain.handle('reborn:bridge-status',async()=>bridgeRuntime?bridgeRequest('GET','/v1/session/status',bridgeRuntime.controlToken):{session:{state:'stopped'}});
ipcMain.handle('reborn:disconnect-adb',()=>stopBridge());
app.setName('Reborn IT Operations');
app.setAppUserModelId('com.reborn.itoperations');
app.setPath('userData', path.join(dataDir, 'desktop-profile'));
const hasLock = app.requestSingleInstanceLock();
if (!hasLock) app.quit();
else if (process.argv.includes('--quit')) app.quit();
else {
  app.on('second-instance', (_event, argv) => argv.includes('--quit') ? app.quit() : showWindow());
  app.on('activate', () => showWindow());
  app.on('window-all-closed', () => app.quit());
  app.on('before-quit', () => { quitting = true; void stopBridge(); });
  app.whenReady().then(start).catch(fail);
}

function showWindow() {
  if (!win) return;
  if (win.isMinimized()) win.restore();
  win.show(); win.focus();
}

function fail(error) {
  log('Startup/runtime error: '+error.message);
  dialog.showErrorBox('Reborn IT Operations could not start', `${error.message}\n\nYour inventory is unchanged. Check the server connection and SSH tunnel. Your inventory remains on the server.`);
  quitting = true; app.quit();
}

async function startBackend() {
  const connectionFile = path.join(dataDir, 'backend-connection.json');
  const savedUrl = fs.existsSync(connectionFile) ? JSON.parse(fs.readFileSync(connectionFile, 'utf8')).url : '';
  const configuredUrl = process.env.REBORN_BACKEND_URL || savedUrl;
  const url = configuredUrl || `http://127.0.0.1:${port}`;
  const parsed = new URL(url);
  if (parsed.protocol !== 'http:' || !['127.0.0.1','localhost'].includes(parsed.hostname) || parsed.username || parsed.password || parsed.pathname !== '/' || parsed.search || parsed.hash) throw new Error('Use a loopback backend URL. Remote hosting requires a secure local tunnel until remote UI authentication is implemented.');
  const origin = parsed.origin;
  async function healthy() {
    try { const response = await fetch(origin+'/api/health', {signal:AbortSignal.timeout(1500)}); const value = await response.json(); return response.ok && value.app === 'RebornITOperations'; } catch { return false; }
  }
  for(let attempt=0;attempt<30;attempt++){
    if(await healthy())return origin;
    await new Promise(resolve=>setTimeout(resolve,500));
  }
  if (configuredUrl) throw new Error('Configured backend is unavailable. Check the independent backend or secure tunnel.');
  throw new Error('Backend unavailable. Connect the VPN or check the SSH tunnel. This desktop never starts a local database.');
}

async function start() {
  log('Connecting to shared inventory backend');
  fs.mkdirSync(dataDir, {recursive:true});
  appUrl = await startBackend();
  log('Shared backend ready at '+appUrl);
  const icon = nativeImage.createFromPath(path.join(root, 'assets', 'icon.png'));
  session.defaultSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  session.defaultSession.setPermissionCheckHandler(() => false);
  // The renderer only needs its own local inventory service.
  session.defaultSession.webRequest.onBeforeRequest((details, callback) => {
    callback({cancel: !(details.url === appUrl || details.url.startsWith(appUrl + '/') || details.url.startsWith('devtools://'))});
  });
  win = new BrowserWindow({width:1390,height:900,minWidth:760,minHeight:560,title:'Reborn IT Operations',icon,show:false,backgroundColor:'#f5f7f8',webPreferences:{nodeIntegration:false,contextIsolation:true,sandbox:true,webSecurity:true,preload:path.join(root,'preload.cjs'),additionalArguments:['--reborn-client-version='+version],devTools:!app.isPackaged}});
  log('Desktop window created');
  win.webContents.setWindowOpenHandler(() => ({action:'deny'}));
  win.webContents.on('will-navigate', (event, url) => { if (!(url === appUrl+'/' || url.startsWith(appUrl+'/#'))) event.preventDefault(); });
  const show = () => showWindow();
  const openData = () => shell.openPath(dataDir);
  const quit = () => app.quit();
  win.webContents.on('context-menu', (_event, params) => {
    const items = params.isEditable ? [{role:'undo'},{role:'redo'},{type:'separator'},{role:'cut'},{role:'copy'},{role:'paste'},{role:'selectAll'}] : [{role:'copy',enabled:Boolean(params.selectionText)},{role:'selectAll'}];
    Menu.buildFromTemplate([...items,{type:'separator'},{label:'Quit Reborn IT Operations',click:quit}]).popup({window:win});
  });
  if(process.platform==='win32') app.setUserTasks([{program:process.execPath,arguments:'--quit',title:'Quit Reborn IT Operations',description:'Close the desktop client; monitoring continues on the backend.'}]);
  tray = new Tray(icon.resize({width:32,height:32}));
  tray.setToolTip('Reborn IT Operations — independent backend');
  tray.setContextMenu(Menu.buildFromTemplate([{label:'Open Reborn IT Operations',click:show},{label:'Open data folder',click:openData},{type:'separator'},{label:'Quit desktop app',click:quit}]));
  tray.on('double-click', show);
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    {label:'File',submenu:[{label:'Open data folder',click:openData},{label:'Hide to tray',click:()=>win.hide()},{type:'separator'},{label:'Quit desktop app',accelerator:'Alt+F4',click:quit}]},
    {label:'Edit',submenu:[{role:'undo'},{role:'redo'},{type:'separator'},{role:'cut'},{role:'copy'},{role:'paste'},{role:'selectAll'}]},
    {label:'View',submenu:[{role:'reload'},{role:'resetZoom'},{role:'zoomIn'},{role:'zoomOut'},{role:'togglefullscreen'}]},
    {label:'Help',submenu:[{label:'Check for updates',click:()=>agentCommand('request-check')},{label:'About Reborn IT Operations',click:()=>dialog.showMessageBox(win,{type:'info',title:'Reborn IT Operations',message:'Reborn IT Operations '+version,detail:'Desktop client for the shared Reborn IT backend.\n\nThe database and monitoring run independently. Quitting this client does not stop the backend.\n\nData: '+dataDir})}]}
  ]));
  await win.loadURL(appUrl);
  log('Interface loaded');
  win.show();
  log('Desktop window shown');
  agentCommand('health');
}
