import concurrent.futures
import copy
import datetime as dt
import json
import secrets
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import Server
from mobile import MobileService, procedure


class MobileAPITest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.server=Server(('127.0.0.1',0),Path(self.tmp.name)/'inventory.sqlite3')
        self.server.start_mobile(0)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.base=f'http://127.0.0.1:{self.server.server_port}'
        self.bridge=f'http://127.0.0.1:{self.server.mobile_port}'
        self.ui={'X-Reborn-Token':self.server.token}
        self.admin('assets/save',{'id':'phone','name':'Phone','type':'Machine','status':'UNKNOWN','purpose':'Keep manually entered purpose'})
        self.admin('assets/save',{'id':'other','name':'Other','type':'Machine','status':'UNKNOWN'})
        self.admin('maintenance/save',{'id':'review','asset_id':'phone','title':'Review','notes':'1. Battery\n2. Storage','frequency_days':30})
        self.d,self.key,self.secret=self.register('phone')

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.tmp.cleanup()

    def req(self,base,path,body=None,headers=None):
        headers=dict(headers or {})
        if body is not None:headers['Content-Type']='application/json'
        request=urllib.request.Request(base+path,data=json.dumps(body).encode() if body is not None else None,headers=headers)
        try:
            with urllib.request.urlopen(request,timeout=5) as r:return r.status,json.load(r)
        except urllib.error.HTTPError as r:return r.code,json.load(r)

    def admin(self,path,body):
        code,result=self.req(self.base,'/api/'+path,body,self.ui)
        self.assertEqual(code,200,result);return result

    def register(self,asset):
        r=self.admin('mobile/admin/register',dict(asset_id=asset,label=asset,bridge_name='Windows PC',platform='windows',scopes=['inventory:write','health:write','security:write','diagnostic:write','incident:write','maintenance:read','maintenance:write']))
        return r['device'],r['credential'],r['secret']

    def call(self,path,body=None,secret=None,headers=None):
        return self.req(self.bridge,'/api/mobile/v1/'+path,body,{'Authorization':'Bearer '+(secret or self.secret),**(headers or {})})

    def event(self,kind='inventory',payload=None,**extra):
        return dict(event_id=secrets.token_hex(12),kind=kind,observed_at=dt.datetime.now(dt.timezone.utc).isoformat(),payload=payload or dict(manufacturer='Motorola',model='Moto Play',os_version='Android 16'),**extra)

    def sync(self,*events,secret=None):return self.call('sync',{'events':list(events)},secret)

    def asset(self):return self.server.store.read()['assets'][0]

    def request_run(self):
        p=self.call('procedures')[1]['procedures'][0]
        r=self.admin('mobile/admin/request-run',dict(device_id=self.d['id'],procedure_id=p['id'],procedure_revision=p['revision'],request_id=secrets.token_hex(12)))['run']
        return r,p

    def claim(self,r,secret=None):return self.call('runs/claim',{'run_id':r['id'],'claim_id':'claim-unique-1'},secret)

    def result_event(self,r,p):
        return self.event('maintenance',dict(run_id=r['id'],claim_id='claim-unique-1',procedure_revision=p['revision'],outcome='completed',steps=[dict(checked=True,method='automated',evidence='ADB battery test passed'),dict(checked=False,method='skipped',evidence='Storage check deferred by user')],notes='Storage check skipped'))

    def test_separate_surface_auth_scopes_and_no_heartbeat(self):
        for p in ['/','/api/state','/api/export/json','/api/mobile/admin/state','/inventory.sqlite3','/api/automation/report']:
            self.assertEqual(self.req(self.bridge,p,headers={'Authorization':'Bearer '+self.secret})[0],404)
        self.assertEqual(self.req(self.bridge,'/api/mobile/v1/health')[0],401)
        self.assertEqual(self.call('health',headers={'Origin':self.bridge})[0],403)
        self.assertEqual(self.call('health',headers={'Sec-Fetch-Site':'same-origin'})[0],403)
        self.assertEqual(self.call('health',headers={'Host':'evil.example'})[0],403)
        self.assertEqual(self.call('health',secret=self.server.token)[0],401)
        health=self.call('health')[1];self.assertFalse(health['heartbeat_authority'])
        before=self.asset()
        for kind in ['health','security','diagnostic']:
            e=self.event(kind,{'summary':'Check complete','checks':[{'id':'battery','label':'Battery','result':'warn','detail':'Sample finding'}]})
            self.assertEqual(self.sync(e)[0],200)
        self.assertEqual(self.asset(),before)
        self.assertEqual(self.sync(self.event('heartbeat'))[0],400)
        narrow=self.admin('mobile/admin/issue',dict(device_id=self.d['id'],revision=1,bridge_name='Linux',platform='linux',scopes=['diagnostic:write']))
        self.assertEqual(self.call('procedures',secret=narrow['secret'])[0],403)
        self.assertEqual(self.sync(self.event(),secret=narrow['secret'])[0],403)
        self.assertEqual(self.req(self.base,'/api/mobile/admin/state',headers={'Authorization':'Bearer '+self.secret})[0],403)

    def test_inventory_review_conflict_and_retention(self):
        e=self.event();before=self.asset()
        self.assertEqual(self.sync(e)[0],200);self.assertEqual(self.asset(),before)
        d=self.server.mobile.snapshot()['devices'][0];report=d['reports'][0]
        body={'device_id':d['id'],'record_id':report['record_id'],'asset_revision':before['revision']-1}
        self.assertEqual(self.req(self.base,'/api/mobile/admin/apply-inventory',body,self.ui)[0],409)
        body['asset_revision']=before['revision'];self.admin('mobile/admin/apply-inventory',body)
        updated=self.asset();self.assertEqual(updated['details']['operating_system'],'Android 16')
        for k in ['status','last_heartbeat','last_verified','verification_history','purpose']:self.assertEqual(updated[k],before[k])
        self.assertEqual(self.req(self.base,'/api/mobile/admin/apply-inventory',body,self.ui)[0],409)
        older=self.event();older['observed_at']=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(hours=1)).isoformat()
        self.assertEqual(self.sync(older)[1]['acknowledgements'][0]['status'],'superseded')
        self.assertEqual(len(self.server.mobile.snapshot()['devices'][0]['reports']),1)

    def test_offline_idempotency_rotation_persistence_and_revocation(self):
        e=self.event();self.assertEqual(self.sync(e)[0],200)
        secret2=self.admin('mobile/admin/rotate',{'credential_id':self.key['id']})['secret']
        self.assertEqual(self.call('health')[0],401)
        self.secret=secret2
        self.server.mobile=MobileService(self.server);self.server.mobile_listener.service=self.server.mobile
        self.assertTrue(self.sync(e)[1]['acknowledgements'][0]['duplicate'])
        changed=copy.deepcopy(e);changed['payload']['model']='Other'
        self.assertEqual(self.sync(changed)[1]['acknowledgements'][0]['code'],'event_id_reused')
        old=self.event();old['observed_at']='2000-01-01T00:00:00Z'
        self.assertEqual(self.sync(old)[1]['acknowledgements'][0]['code'],'timestamp_outside_window')
        self.admin('mobile/admin/revoke-key',{'credential_id':self.key['id']})
        self.assertEqual(self.call('health')[0],401)
        data=self.server.store.read();self.assertNotIn(secret2,json.dumps(data))
        with self.server.store.connect() as db:
            self.assertNotIn(secret2,str([dict(x) for x in db.execute('SELECT * FROM mobile_keys')]))

    def test_two_bridges_claim_once_complete_partial_and_no_verification(self):
        second=self.admin('mobile/admin/issue',dict(device_id=self.d['id'],revision=1,bridge_name='Laptop',platform='linux',scopes=['maintenance:read','maintenance:write']))['secret']
        r,p=self.request_run()
        with concurrent.futures.ThreadPoolExecutor() as pool:
            results=list(pool.map(lambda s:(s,self.claim(r,s)[0]),[self.secret,second]))
        self.assertEqual(sorted(code for _,code in results),[200,409])
        winner=next(s for s,c in results if c==200)
        self.assertTrue(self.claim(r,winner)[1]['duplicate'])
        e=self.result_event(r,p);self.assertEqual(self.sync(e,secret=winner)[0],200)
        m=self.server.store.read()['maintenance'][0]
        self.assertTrue(m['last_completed'])
        self.assertEqual(m['completion_history'][0]['steps'],[{'label':'Battery','checked':True},{'label':'Storage','checked':False}])
        self.assertEqual(self.asset()['last_verified'],'')
        self.assertTrue(self.sync(e,secret=winner)[1]['acknowledgements'][0]['duplicate'])
        self.assertEqual(len(self.server.store.read()['maintenance'][0]['completion_history']),1)
        self.assertEqual(self.server.mobile.snapshot()['devices'][0]['runs'][0]['status'],'completed')

    def test_procedure_change_cancel_and_cross_device(self):
        r,p=self.request_run();self.claim(r)
        _,_,foreign=self.register('other')
        self.assertEqual(self.claim(r,foreign)[0],403)
        e=self.result_event(r,p)
        self.assertEqual(self.sync(e,secret=foreign)[1]['acknowledgements'][0]['status'],'conflict')
        m=self.server.store.read()['maintenance'][0];m['notes']='1. New checklist';self.admin('maintenance/save',m)
        ack=self.sync(e)[1]['acknowledgements'][0];self.assertEqual(ack['code'],'procedure_changed')
        self.admin('mobile/admin/cancel-run',{'run_id':r['id']})
        self.assertEqual(self.claim(r)[0],409)

    def test_failed_run_and_manual_completion_conflict(self):
        r,p=self.request_run();self.claim(r)
        e=self.result_event(r,p);e['payload']['outcome']='failed'
        self.assertEqual(self.sync(e)[1]['acknowledgements'][0]['status'],'accepted')
        self.assertEqual(self.server.store.read()['maintenance'][0]['last_completed'],'')
        r,p=self.request_run();self.claim(r)
        m=self.server.store.read()['maintenance'][0]
        self.admin('maintenance/complete',dict(id=m['id'],expected=[m['notes'],m['last_completed'],m['next_due']],checked=[True,False],notes='Done manually on Windows'))
        e=self.result_event(r,p)
        self.assertEqual(self.sync(e)[1]['acknowledgements'][0]['code'],'procedure_changed')
        self.assertEqual(len(self.server.store.read()['maintenance'][0]['completion_history']),1)

    def test_claim_expiry_evidence_validation_and_duplicate_concurrent_completion(self):
        r,p=self.request_run()
        with self.server.store.connect() as db:
            row=json.loads(db.execute('SELECT data FROM mobile_runs WHERE id=?',(r['id'],)).fetchone()['data'])
            row['expires_at']='2000-01-01T00:00:00Z'
            db.execute('UPDATE mobile_runs SET data=? WHERE id=?',(json.dumps(row),r['id']))
        self.assertEqual(self.claim(r)[0],409)
        self.admin('mobile/admin/cancel-run',{'run_id':r['id']})
        r,p=self.request_run();self.claim(r)
        e=self.result_event(r,p);e['payload']['steps'][0]['method']='skipped'
        self.assertEqual(self.sync(e)[0],400)
        e=self.result_event(r,p);e['payload']['steps'][0]['method']='manual'
        with concurrent.futures.ThreadPoolExecutor() as pool:
            results=list(pool.map(lambda _:self.sync(e),range(2)))
        self.assertEqual([r[0] for r in results],[200,200])
        self.assertEqual(sorted(r[1]['acknowledgements'][0]['duplicate'] for r in results),[False,True])
        self.assertEqual(len(self.server.store.read()['maintenance'][0]['completion_history']),1)

    def test_import_and_asset_delete_revoke(self):
        document=self.server.store.read()
        self.admin('import',document)
        self.assertEqual(self.call('health')[0],401)
        d=self.server.mobile.snapshot()['devices'][0]
        self.admin('mobile/admin/enable',{'device_id':d['id'],'revision':d['revision']})
        d=self.server.mobile.snapshot()['devices'][0]
        new=self.admin('mobile/admin/issue',dict(device_id=d['id'],revision=d['revision'],bridge_name='PC',platform='windows',scopes=['inventory:write']))
        self.admin('assets/delete',{'id':'phone'})
        self.assertEqual(self.call('health',secret=new['secret'])[0],401)

    def test_batch_validation_rolls_back_and_no_arbitrary_fields(self):
        e=self.event();bad=self.event();bad['payload']['shell']='rm -rf /'
        self.assertEqual(self.sync(e,bad)[0],400)
        self.assertEqual(self.server.mobile.snapshot()['devices'][0]['reports'],[])
        e['payload']['storage_total_bytes']=True;self.assertEqual(self.sync(e)[0],400)
        e=self.event();e['observed_at']='2026-11-30';self.assertEqual(self.sync(e)[0],400)
        e=self.event();e['payload']['os_version']='x'*300000;self.assertEqual(self.sync(e)[0],413)
        self.assertEqual(self.call('runs/execute',{'command':'adb shell'})[0],404)

    def test_new_desktop_assets_served_and_no_session_secret_in_mobile(self):
        self.assertEqual(self.req(self.base,'/api/mobile/admin/state',headers=self.ui)[0],200)
        with urllib.request.urlopen(self.base+'/mobile-ui.js') as r:self.assertIn(b'mobileView',r.read())
        with urllib.request.urlopen(self.base+'/') as r:self.assertIn(b'#mobile',r.read())
        self.assertNotIn(self.server.token,json.dumps(self.call('device')[1]))


if __name__=='__main__':unittest.main()
