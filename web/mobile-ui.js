'use strict';
let mobileState = null;
let pendingMobileCredential = null;
async function loadMobile() {
  const response = await fetch('/api/mobile/admin/state', {headers:{'X-Reborn-Token':state.token}});
  if (!response.ok) throw Error('Could not load mobile maintenance connections.');
  mobileState = await response.json();
}
const mobileDevice = id => mobileState.devices.find(d=>d.id===id);
const mobileRun = id => mobileState.devices.flatMap(d=>d.runs).find(r=>r.id===id);
function mobileView() {
  if(!mobileState)return empty('Mobile maintenance unavailable','Refresh after checking the backend connection.');
  return heading('DEVICE SESSIONS','Mobile maintenance','Connect temporarily from Windows or Linux. Heartbeats remain separate in ZachsDeviceCoordinator.',button('Register device','mobile-register','','btn primary'))+
    `<p class="settings-copy">${mobileState.listener_port?'Bridge API is enabled.':'Bridge API listener is disabled.'} Requests wait for a connected bridge. Disconnecting a debug session does not mark the phone offline. Checks are never shell commands sent by this server.</p>`+
    (mobileState.devices.length?mobileState.devices.map(d=>`<section class="panel">${panelHead(d.label,asset(d.asset_id)?.name||'Asset removed')}
      <div class="detail-body"><p>${badge(d.enabled?'ACTIVE':'REVOKED')} ${d.enabled?button('Add Windows/Linux bridge','mobile-issue',d.id)+button('Import legacy credential','mobile-import-credential',d.id,'btn small')+button('Request maintenance','mobile-request',d.id)+button('Revoke device','mobile-revoke-device',d.id,'btn danger'):button('Re-enable registration','mobile-enable',d.id)}</p>
      <h3>Bridge credentials</h3>${d.credentials.map(k=>`<p><strong>${esc(k.bridge_name)}</strong> · ${esc(k.platform)} · ${k.revoked?'Revoked':'Expires '+day(k.expires_at)}<br><small>${k.scopes.map(esc).join(', ')}</small> ${!k.revoked&&d.enabled?button('Rotate key','mobile-rotate',k.id,'btn small')+button('Revoke key','mobile-revoke-key',k.id,'btn small danger'):''}</p>`).join('')}
      <h3>Maintenance sessions</h3>${d.runs.length?d.runs.map(r=>`<p><strong>${esc(r.procedure.title)}</strong> · ${esc(r.status)} ${r.status==='pending'&&Date.parse(r.expires_at)<Date.now()?'(expired; cancel and request again)':''}<br><small>Requested ${esc(new Date(r.created_at).toLocaleString())}</small> ${r.status==='pending'?button('Connect ADB device','mobile-connect-adb',d.id,'btn small primary'):''} ${r.result?button('View results','mobile-results',r.id,'btn small'):''} ${['pending','claimed'].includes(r.status)?button('Cancel','mobile-cancel',r.id,'btn small'):''}</p>`).join(''):'<p>No maintenance requested.</p>'}
      <h3>Observations and incidents</h3>${d.reports.length?d.reports.map(r=>`<details><summary>${esc(title(r.kind))} · observed ${esc(new Date(r.observed_at).toLocaleString())}</summary><pre class="code-example">${esc(JSON.stringify(r.payload,null,2))}</pre>${r.kind==='inventory'&&!r.reviewed_at&&d.enabled?button('Review inventory update','mobile-apply',d.id+'|'+r.record_id,'btn small'):''}</details>`).join(''):'<p>No debug reports received.</p>'}
      <details><summary>Audit trail</summary>${d.audit.map(e=>`<p>${esc(new Date(e.at).toLocaleString())} · ${esc(e.action)} · ${esc(e.actor)}</p>`).join('')}</details></div></section>`).join(''):empty('No mobile maintenance connections','Register an existing phone asset, then save a scoped key on each computer’s bridge.'));
}
async function mobileSecret(result) {
  const k=result.credential;
  pendingMobileCredential={deviceId:k.device_id,credentialId:k.id,bridgeName:k.bridge_name,secret:result.secret};
  try {
    if(!window.rebornDesktop?.saveMobileCredential)throw Error('Protected desktop storage is unavailable.');
    await window.rebornDesktop.saveMobileCredential(pendingMobileCredential);
    pendingMobileCredential=null;
    $('#dialog').innerHTML=`<div class="dialog-head"><h2 id="dialog-title">Bridge credential saved</h2>${button('×','close','','text-link')}</div><div class="dialog-body"><p>This computer’s scoped bridge credential was encrypted and saved automatically. It will be used for future maintenance sessions.</p><p>Device ID: <code>${esc(k.device_id)}</code><br>Credential ID: <code>${esc(k.id)}</code></p><p class="settings-copy">Keep your recovery copy separately. The credential is not stored on the phone or in inventory notes.</p></div><div class="dialog-foot">${button('Close','close','','btn primary')}</div>`;
  } catch(error) {
    $('#dialog').innerHTML=`<div class="dialog-head"><h2 id="dialog-title">Credential not saved</h2>${button('×','close','','text-link')}</div><div class="dialog-body"><p>${esc(error.message)}</p><p>Use the <strong>Import legacy credential</strong> action on the registered device to load an existing recovery TXT file, or retry credential creation after protected desktop storage is available.</p></div><div class="dialog-foot">${button('Close','close','','btn')}</div>`;
  }
  if(!$('#dialog').open)$('#dialog').showModal();
  $('#dialog').addEventListener('close',()=>{ const field=$('input[readonly]',$('#dialog'));if(field)field.value='';pendingMobileCredential=null; },{once:true});
}
function mobileKeyForm(d=null) {
  const machines=state.assets.filter(a=>a.type==='Machine'&&!mobileState.devices.some(x=>x.asset_id===a.id));
  if(!d&&!machines.length){notify('Add a phone asset first, or add a bridge to its existing registration.');return;}
  const fields=(d?'':select('asset_id','Phone asset',machines.map(a=>[a.id,a.name]),machines[0].id)+input('label','Device label',machines[0].name))+
    input('bridge_name','Computer / bridge name','','text','For example, RebornMachine or MoonshineSilver')+
    select('platform','Computer platform',[['windows','Windows'],['linux','Linux']],'windows')+
    `<h3>Allowed operations</h3>${mobileState.scopes.map(s=>`<label class="checkbox"><input name="scopes" type="checkbox" value="${esc(s)}" checked>${esc(s)}</label>`).join('')}`;
  openModal(d?'Add a bridge':'Register mobile maintenance',fields,async form=>{
    const body={bridge_name:form.get('bridge_name'),platform:form.get('platform'),scopes:form.getAll('scopes')};
    if(d)Object.assign(body,{device_id:d.id,revision:d.revision});else Object.assign(body,{asset_id:form.get('asset_id'),label:form.get('label')});
    const result=await api('mobile/admin/'+(d?'issue':'register'),body);
    await changed('Bridge credential created and saved');await mobileSecret(result);return {keepOpen:true};
  },'Create scoped key');
}
Object.assign(actions,{
  'mobile-register':()=>mobileKeyForm(),
  'mobile-issue':id=>mobileKeyForm(mobileDevice(id)),
  'mobile-enable':id=>confirmAction('Re-enable registration?','Previously revoked keys stay revoked. Issue a new bridge key after enabling.',async()=>{const d=mobileDevice(id);await api('mobile/admin/enable',{device_id:id,revision:d.revision});await changed('Registration enabled');},'Enable'),
  'mobile-revoke-device':id=>confirmAction('Revoke device access?','Both Windows and Linux bridge credentials for this device will stop working. Saved reports remain.',async()=>{const d=mobileDevice(id);await api('mobile/admin/revoke-device',{device_id:id,revision:d.revision});await changed('Device access revoked');},'Revoke'),
  'mobile-revoke-key':id=>confirmAction('Revoke this bridge key?','Only this bridge credential stops working. Its existing reports remain.',async()=>{await api('mobile/admin/revoke-key',{credential_id:id});await changed('Bridge key revoked');},'Revoke'),
  'mobile-rotate':id=>confirmAction('Replace this bridge key?','The old key stops working immediately. The replacement is encrypted into this computer’s protected storage automatically. Queued event IDs and claimed sessions remain valid.',async()=>{const result=await api('mobile/admin/rotate',{credential_id:id});await changed('Bridge key rotated and saved');await mobileSecret(result);return {keepOpen:true};},'Rotate'),
  'mobile-request':id=>{
    const d=mobileDevice(id);if(!d.procedures.length){notify('Create a maintenance checklist for this asset first.');return;}
    const requestId=crypto.randomUUID();
    openModal('Request a maintenance session',select('procedure_id','Assigned checklist',d.procedures.map(p=>[p.id,p.title]),d.procedures[0].id)+'<p>Only a connected, authorized Windows or Linux bridge can claim this request. The bridge must obtain local confirmation before running checks. This does not enable continuous ADB.</p>',async form=>{const p=d.procedures.find(p=>p.id===form.get('procedure_id'));await api('mobile/admin/request-run',{device_id:id,procedure_id:p.id,procedure_revision:p.revision,request_id:requestId});await changed('Maintenance requested');},'Request checks');
  },
  'mobile-connect-adb':async id=>{
    if(!window.rebornDesktop?.connectAdb){notify('Managed ADB connection is available from the desktop app.');return;}
    const result=await window.rebornDesktop.connectAdb({deviceId:id});
    if(!result.ok){notify(result.error||'Could not start the managed ADB session.');return;}
    $('#dialog').innerHTML=`<div class="dialog-head"><h2 id="dialog-title">ADB bridge ready</h2>${button('×','close','','text-link')}</div><div class="dialog-body"><p>Authorized device <strong>${esc(result.serial)}</strong> is connected through the temporary Reborn bridge.</p><p>Open Reborn Debug Agent on the phone, choose <strong>Advanced ADB</strong>, enter this temporary pairing code, and tap <strong>Pair with Reborn IT Operations</strong>:</p><p class="code-example"><strong>${esc(result.pairingCode)}</strong></p><p class="settings-copy">This code expires when the maintenance session stops. It is not the backend credential.</p></div><div class="dialog-foot">${button('Close','close','','btn primary')}</div>`;
    $('#dialog').showModal();
  },
  'mobile-import-credential':async id=>{
    if(!window.rebornDesktop?.importMobileCredential){notify('Legacy import is available from the updated desktop app.');return;}
    const result=await window.rebornDesktop.importMobileCredential({deviceId:id});
    if(result?.ok)notify('Legacy credential imported into protected desktop storage.');
  },
  'mobile-save-credential':async()=>{
    if(!pendingMobileCredential||!window.rebornDesktop?.saveMobileCredential){notify('Protected desktop storage is unavailable.');return;}
    await window.rebornDesktop.saveMobileCredential(pendingMobileCredential);pendingMobileCredential=null;notify('Bridge credential saved in protected desktop storage.');
  },
  'mobile-cancel':id=>confirmAction('Cancel this session?','The backend will reject further results for this run. This does not stop any check already executing on the bridge; stop it locally if needed.',async()=>{await api('mobile/admin/cancel-run',{run_id:id});await changed('Session cancelled');},'Cancel session'),
  'mobile-results':id=>{
    const r=mobileRun(id),p=r.result;
    $('#dialog').innerHTML=`<div class="dialog-head"><h2 id="dialog-title">Maintenance results</h2>${button('×','close','','text-link')}</div><div class="dialog-body"><p>${esc(r.procedure.title)} · ${esc(p.outcome)}</p><ul>${r.procedure.steps.map((s,i)=>`<li>${p.steps[i].checked?'☑':'☐'} ${esc(s)} — ${esc(p.steps[i].method)}<p>${esc(p.steps[i].evidence)}</p></li>`).join('')}</ul><h3>Notes</h3><p>${esc(p.notes)}</p><p>${p.outcome==='completed'?'Checklist completion is recorded, including unchecked steps.':'This run did not complete the checklist.'}</p></div><div class="dialog-foot">${button('Close','close','','btn primary')}</div>`;
    $('#dialog').showModal();
  },
  'mobile-apply':value=>{
    const [id,record]=value.split('|'),d=mobileDevice(id),r=d.reports.find(r=>r.record_id===Number(record)),a=asset(d.asset_id),revision=a.revision;
    confirmAction('Apply observed inventory?',`Observed ${new Date(r.observed_at).toLocaleString()}: ${r.payload.manufacturer} ${r.payload.model}, ${r.payload.os_version}. This replaces the asset hardware and OS fields, and storage when reported. Heartbeat, verification and notes remain unchanged.`,async()=>{await api('mobile/admin/apply-inventory',{device_id:id,record_id:Number(record),asset_revision:revision});await changed('Observed inventory applied');},'Apply inventory');
  }
});
