"""Scoped maintenance-session API. No ADB, shell, or heartbeat authority."""
import copy
import datetime as dt
import hashlib
import json
import re
import secrets
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from automation import token_hash
from core import now_iso, checklist_steps, complete_maintenance, validate_maintenance, validate_asset

VERSION = '1'
SCOPES = ['inventory:write', 'health:write', 'security:write', 'diagnostic:write', 'incident:write', 'maintenance:read', 'maintenance:write']
LIMIT = 262144
WINDOW_DAYS = 30


class APIError(Exception):
    def __init__(self, code, message, status=400):
        self.code, self.message, self.status = code, message, status
        super().__init__(message)


def require(ok, message, code='invalid_request', status=400):
    if not ok:
        raise APIError(code, message, status)


def obj(value, required, optional=()):
    require(isinstance(value, dict) and set(required) <= set(value) and not set(value)-set(required)-set(optional), 'Missing or unknown fields.')
    return value


def text(value, limit=1000):
    require(isinstance(value, str) and 0 < len(value.strip()) <= limit, 'Expected nonempty bounded text.')
    return value


def ident(value):
    require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value), 'Invalid identifier.')
    return value


def utc():
    return dt.datetime.now(dt.timezone.utc)


def timestamp(value):
    text(value, 60)
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise APIError('invalid_timestamp', 'Use an ISO timestamp with a timezone.')
    require(parsed.tzinfo is not None, 'Timestamp must include a timezone.')
    return parsed.astimezone(dt.timezone.utc)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def procedure(m):
    value = {k: m[k] for k in ['id', 'title', 'notes', 'next_due', 'last_completed', 'status', 'frequency_days']}
    value['steps'] = checklist_steps(m['notes'])
    value['revision'] = digest(value)
    return value


def initialize(store):
    with store.connect() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS mobile_devices(id TEXT PRIMARY KEY, asset_id TEXT UNIQUE NOT NULL, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS mobile_keys(id TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES mobile_devices(id), token_hash TEXT UNIQUE NOT NULL, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS mobile_runs(id TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES mobile_devices(id), data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS mobile_receipts(device_id TEXT NOT NULL, event_id TEXT NOT NULL, digest TEXT NOT NULL, received_at TEXT NOT NULL, ack TEXT NOT NULL, PRIMARY KEY(device_id,event_id));
        CREATE TABLE IF NOT EXISTS mobile_reports(id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL, kind TEXT NOT NULL, adverse INTEGER NOT NULL, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS mobile_audit(id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL, data TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS mobile_reports_device ON mobile_reports(device_id,id);
        CREATE INDEX IF NOT EXISTS mobile_runs_device ON mobile_runs(device_id);
        CREATE INDEX IF NOT EXISTS mobile_audit_device ON mobile_audit(device_id,id);
        ''')


def invalidate_import(db, asset_ids, revoke_all):
    # Store.replace deletes/reinserts all assets; do not FK-cascade healthy device records.
    if not db.execute("SELECT name FROM sqlite_master WHERE name='mobile_devices'").fetchone():
        return
    for row in db.execute('SELECT data FROM mobile_devices').fetchall():
        d = json.loads(row['data'])
        if revoke_all or d['asset_id'] not in asset_ids:
            d['enabled'] = False
            d['revision'] += 1
            db.execute('UPDATE mobile_devices SET data=? WHERE id=?', (canonical(d), d['id']))
            for k in db.execute('SELECT data FROM mobile_keys WHERE device_id=?', (d['id'],)).fetchall():
                value = json.loads(k['data']); value['revoked'] = True
                db.execute('UPDATE mobile_keys SET data=? WHERE id=?', (canonical(value), value['id']))
            audit(db, d['id'], 'registration_invalidated', 'desktop', {'reason': 'import_or_asset_removal'})


def audit(db, device_id, action, actor, details=None):
    value = dict(at=now_iso(), action=action, actor=actor, details=details or {})
    db.execute('INSERT INTO mobile_audit(device_id,data) VALUES (?,?)', (device_id, canonical(value)))
    db.execute('DELETE FROM mobile_audit WHERE device_id=? AND id NOT IN (SELECT id FROM mobile_audit WHERE device_id=? ORDER BY id DESC LIMIT 1000)', (device_id, device_id))


def row_json(db, table, id):
    # Table identifiers are internal constants only.
    row = db.execute(f'SELECT data FROM {table} WHERE id=?', (id,)).fetchone()
    require(row is not None, 'Record not found.', 'not_found', 404)
    return json.loads(row['data'])


def put(db, table, value):
    db.execute(f'UPDATE {table} SET data=? WHERE id=?', (canonical(value), value['id']))


class MobileService:
    def __init__(self, server):
        self.server, self.store = server, server.store
        initialize(self.store)

    def device(self, db, id):
        d = row_json(db, 'mobile_devices', id)
        require(d['enabled'], 'Device registration revoked.', 'revoked', 401)
        a = row_json(db, 'assets', d['asset_id'])
        require(a['type'] == 'Machine', 'Device asset is no longer a Machine.', 'asset_changed', 409)
        return d, a

    def credential(self, db, secret):
        require(isinstance(secret, str) and secret.startswith('reborn_mobile_') and len(secret) < 200, 'Mobile credential required.', 'unauthorized', 401)
        r = db.execute('SELECT data FROM mobile_keys WHERE token_hash=?', (token_hash(secret),)).fetchone()
        require(r is not None, 'Invalid mobile credential.', 'unauthorized', 401)
        key = json.loads(r['data'])
        require(not key['revoked'] and timestamp(key['expires_at']) > utc(), 'Credential expired or revoked.', 'unauthorized', 401)
        d, a = self.device(db, key['device_id'])
        return key, d, a

    def issue(self, db, d, body):
        scopes = body['scopes']
        require(isinstance(scopes, list) and scopes and all(isinstance(s, str) and s in SCOPES for s in scopes), 'Invalid scopes.')
        host = text(body['bridge_name'], 150)
        require(body['platform'] in ['windows', 'linux'], 'Bridge platform must be windows or linux.')
        key = dict(id=str(uuid.uuid4()), device_id=d['id'], bridge_name=host, platform=body['platform'], scopes=sorted(set(scopes)), created_at=now_iso(), expires_at=(utc()+dt.timedelta(days=90)).isoformat(), revoked=False)
        secret = 'reborn_mobile_'+secrets.token_urlsafe(32)
        db.execute('INSERT INTO mobile_keys VALUES (?,?,?,?)', (key['id'], d['id'], token_hash(secret), canonical(key)))
        audit(db, d['id'], 'credential_issued', 'desktop', {'credential_id': key['id']})
        return {'credential': key, 'secret': secret}

    def admin(self, operation, body):
        with self.server.lock, self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if operation == 'register':
                obj(body, ['asset_id', 'label', 'bridge_name', 'platform', 'scopes'])
                a = row_json(db, 'assets', ident(body['asset_id']))
                require(a['type'] == 'Machine', 'Register an existing Machine asset.')
                require(not db.execute('SELECT id FROM mobile_devices WHERE asset_id=?', (a['id'],)).fetchone(), 'This asset already has a registration. Re-enable it or issue another bridge key.', 'conflict', 409)
                d = dict(id=str(uuid.uuid4()), asset_id=a['id'], label=text(body['label'], 150), enabled=True, revision=1, created_at=now_iso())
                db.execute('INSERT INTO mobile_devices VALUES (?,?,?)', (d['id'], a['id'], canonical(d)))
                result = self.issue(db, d, body)
                return dict(device=d, **result)
            if operation in ['issue', 'enable', 'revoke-device']:
                required = ['device_id', 'revision'] + (['bridge_name', 'platform', 'scopes'] if operation == 'issue' else [])
                obj(body, required)
                d = row_json(db, 'mobile_devices', ident(body['device_id']))
                require(type(body['revision']) is int and body['revision'] == d['revision'], 'Registration changed. Refresh first.', 'conflict', 409)
                if operation == 'issue':
                    self.device(db, d['id'])
                    return self.issue(db, d, body)
                if operation == 'enable':
                    a = row_json(db, 'assets', d['asset_id'])
                    require(a['type'] == 'Machine', 'Existing Machine asset required.')
                d['enabled'] = operation == 'enable'; d['revision'] += 1
                put(db, 'mobile_devices', d)
                if not d['enabled']:
                    for row in db.execute('SELECT data FROM mobile_keys WHERE device_id=?', (d['id'],)).fetchall():
                        k = json.loads(row['data']); k['revoked'] = True; put(db, 'mobile_keys', k)
                audit(db, d['id'], operation, 'desktop')
                return {'device': d}
            if operation in ['rotate', 'revoke-key']:
                obj(body, ['credential_id'])
                k = row_json(db, 'mobile_keys', ident(body['credential_id']))
                d, _ = self.device(db, k['device_id'])
                require(not k['revoked'], 'Credential already revoked.', 'conflict', 409)
                if operation == 'rotate':
                    # Stable credential ID preserves in-flight claim ownership and receipts.
                    secret = 'reborn_mobile_'+secrets.token_urlsafe(32)
                    k['expires_at'] = (utc()+dt.timedelta(days=90)).isoformat()
                    db.execute('UPDATE mobile_keys SET token_hash=?,data=? WHERE id=?', (token_hash(secret), canonical(k), k['id']))
                    result = {'credential': k, 'secret': secret}
                else:
                    k['revoked'] = True; put(db, 'mobile_keys', k); result = {'ok': True}
                audit(db, d['id'], operation, 'desktop', {'credential_id': k['id']})
                return result
            if operation == 'request-run':
                obj(body, ['device_id', 'procedure_id', 'procedure_revision', 'request_id'])
                d, a = self.device(db, ident(body['device_id']))
                request_id = ident(body['request_id'])
                for row in db.execute('SELECT data FROM mobile_runs WHERE device_id=?', (d['id'],)):
                    r = json.loads(row['data'])
                    if r['request_id'] == request_id:
                        require(r['procedure']['id'] == body['procedure_id'] and r['procedure']['revision'] == body['procedure_revision'], 'Request ID reused with different content.', 'conflict', 409)
                        return {'run': self.public_run(r), 'duplicate': True}
                m = row_json(db, 'maintenance', ident(body['procedure_id']))
                require(m['asset_id'] == a['id'], 'Procedure belongs to another asset.', 'forbidden', 403)
                p = procedure(m)
                require(p['revision'] == body['procedure_revision'], 'Procedure changed. Refresh before requesting.', 'conflict', 409)
                runs = [json.loads(x['data']) for x in db.execute('SELECT data FROM mobile_runs WHERE device_id=?', (d['id'],))]
                require(not any(r['procedure']['id'] == m['id'] and r['status'] in ['pending', 'claimed', 'submitted'] for r in runs), 'An unfinished run already exists for this procedure.', 'conflict', 409)
                require(len(runs) < 1000, 'Run archive full. Export and archive before requesting more.', 'capacity', 429)
                r = dict(id=str(uuid.uuid4()), device_id=d['id'], request_id=request_id, procedure=p, status='pending', created_at=now_iso(), expires_at=(utc()+dt.timedelta(hours=24)).isoformat(), credential_id='', claim_id='', result=None)
                db.execute('INSERT INTO mobile_runs VALUES (?,?,?)', (r['id'], d['id'], canonical(r)))
                audit(db, d['id'], 'run_requested', 'desktop', {'run_id': r['id']})
                return {'run': self.public_run(r)}
            if operation == 'cancel-run':
                obj(body, ['run_id'])
                r = row_json(db, 'mobile_runs', ident(body['run_id']))
                require(r['status'] in ['pending', 'claimed'], 'Run already closed.', 'conflict', 409)
                r['status'] = 'cancelled'
                r['closed_at'] = now_iso(); put(db, 'mobile_runs', r)
                audit(db, r['device_id'], operation, 'desktop', {'run_id': r['id'], 'status': r['status']})
                return {'run': self.public_run(r)}
            if operation == 'apply-inventory':
                obj(body,['device_id','record_id','asset_revision'])
                d,a=self.device(db,ident(body['device_id']))
                require(type(body['record_id']) is int,'Invalid report ID.')
                row=db.execute('SELECT data FROM mobile_reports WHERE id=? AND device_id=? AND kind=?',(body['record_id'],d['id'],'inventory')).fetchone()
                require(row is not None,'Inventory observation no longer available.','not_found',404)
                r=json.loads(row['data'])
                require(not r.get('reviewed_at'),'Observation already applied.','conflict',409)
                require(type(body['asset_revision']) is int and a['revision']==body['asset_revision'],'Asset changed. Review the latest values first.','conflict',409)
                p=r['payload'];before=copy.deepcopy(a['details'])
                a['details']['hardware']=p['manufacturer']+' '+p['model']
                a['details']['operating_system']=p['os_version']+(' (security patch: '+p['security_patch']+')' if p.get('security_patch') else '')
                if 'storage_total_bytes' in p and 'storage_free_bytes' in p:
                    a['details']['storage']=f"{p['storage_total_bytes']} bytes total; {p['storage_free_bytes']} bytes free (observed {r['observed_at']})"
                a['revision']+=1;put(db,'assets',validate_asset(a))
                r['reviewed_at']=now_iso();db.execute('UPDATE mobile_reports SET data=? WHERE id=?',(canonical(r),body['record_id']))
                audit(db,d['id'],'inventory_applied','desktop',{'record_id':body['record_id'],'before':before,'after':a['details']})
                return {'ok':True,'revision':a['revision']}
            raise APIError('not_found', 'Unknown mobile operation.', 404)

    @staticmethod
    def public_run(r, claim=False):
        return {k:v for k,v in r.items() if k != 'claim_id' or claim}

    def snapshot(self):
        with self.server.lock, self.store.connect() as db:
            devices = [json.loads(r['data']) for r in db.execute('SELECT data FROM mobile_devices')]
            for d in devices:
                id = d['id']
                d['credentials'] = [json.loads(r['data']) for r in db.execute('SELECT data FROM mobile_keys WHERE device_id=?', (id,))]
                d['reports'] = [dict(record_id=r['id'], **json.loads(r['data'])) for r in db.execute('SELECT id,data FROM mobile_reports WHERE device_id=? ORDER BY id DESC LIMIT 60', (id,))]
                d['runs'] = [self.public_run(json.loads(r['data'])) for r in db.execute('SELECT data FROM mobile_runs WHERE device_id=? ORDER BY rowid DESC LIMIT 100', (id,))]
                d['audit'] = [json.loads(r['data']) for r in db.execute('SELECT data FROM mobile_audit WHERE device_id=? ORDER BY id DESC LIMIT 100', (id,))]
                d['procedures'] = [procedure(json.loads(r['data'])) for r in db.execute('SELECT data FROM maintenance WHERE asset_id=?', (d['asset_id'],))]
            return dict(api_version=VERSION, scopes=SCOPES, devices=devices, listener_port=getattr(self.server, 'mobile_port', None))

    def call(self, secret, method, path, body=None):
        with self.server.lock, self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            key, device, asset = self.credential(db, secret)
            def scope(s):
                require(s in key['scopes'], 'Credential lacks required scope.', 'forbidden', 403)
            if method == 'GET' and path == '/api/mobile/v1/health':
                return dict(api_version=VERSION, status='ok', device_id=device['id'], asset_id=asset['id'], credential_id=key['id'], scopes=key['scopes'], server_time=now_iso(), capabilities=['reports', 'maintenance_sessions', 'maintenance_completion', 'offline_sync', 'idempotency'], limits={'batch_events':20,'body_bytes':LIMIT,'offline_days':WINDOW_DAYS}, heartbeat_authority=False)
            if method == 'GET' and path == '/api/mobile/v1/device':
                return dict(device=device, asset={'id':asset['id'], 'name':asset['name'], 'revision':asset['revision']})
            if method == 'GET' and path in ['/api/mobile/v1/procedures', '/api/mobile/v1/history']:
                scope('maintenance:read')
                ms = [json.loads(r['data']) for r in db.execute('SELECT data FROM maintenance WHERE asset_id=?', (asset['id'],))]
                if path.endswith('/procedures'):
                    runs = [json.loads(r['data']) for r in db.execute('SELECT data FROM mobile_runs WHERE device_id=?', (device['id'],))]
                    return {'procedures':[procedure(m) for m in ms], 'runs':[self.public_run(r) for r in runs if r['status'] in ['pending','claimed','submitted']]}
                return {'maintenance':[{'procedure_id':m['id'], 'completion_history':m['completion_history']} for m in ms]}
            if method == 'POST' and path == '/api/mobile/v1/runs/claim':
                scope('maintenance:read'); scope('maintenance:write')
                obj(body, ['run_id', 'claim_id']); ident(body['claim_id'])
                r = row_json(db, 'mobile_runs', ident(body['run_id']))
                require(r['device_id'] == device['id'], 'Run belongs to another device.', 'forbidden', 403)
                if r['status'] == 'claimed' and r['credential_id'] == key['id'] and r['claim_id'] == body['claim_id']:
                    return {'run':self.public_run(r, True), 'duplicate':True}
                require(r['status'] == 'pending', 'Run already claimed or closed.', 'conflict', 409)
                require(timestamp(r['expires_at']) > utc(), 'Unclaimed run expired. Request a new session.', 'expired', 409)
                m = row_json(db, 'maintenance', r['procedure']['id'])
                require(m['asset_id'] == asset['id'] and procedure(m)['revision'] == r['procedure']['revision'], 'Procedure changed. Cancel and request again.', 'conflict', 409)
                r.update(status='claimed', credential_id=key['id'], claim_id=body['claim_id'], claimed_at=now_iso())
                put(db, 'mobile_runs', r); audit(db, device['id'], 'run_claimed', key['id'], {'run_id':r['id']})
                return {'run':self.public_run(r, True), 'duplicate':False}
            if method == 'POST' and path == '/api/mobile/v1/sync':
                obj(body, ['events'])
                events = body['events']
                require(isinstance(events, list) and 1 <= len(events) <= 20, 'Send 1–20 events.')
                for e in events:
                    self.validate_event(e)
                    scope(e['kind']+':write')
                acknowledgements = [self.event(db, key, device, e) for e in events]
                return dict(api_version=VERSION, acknowledgements=acknowledgements, server_time=now_iso())
            raise APIError('not_found', 'Not found.', 404)

    def validate_event(self, e):
        obj(e, ['event_id','kind','observed_at','payload'])
        ident(e['event_id']); timestamp(e['observed_at'])
        require(e['kind'] in ['inventory','health','security','diagnostic','incident','maintenance'], 'Unsupported event kind.')
        p=e['payload']; kind=e['kind']
        if kind == 'inventory':
            obj(p, ['manufacturer','model','os_version'], ['security_patch','storage_total_bytes','storage_free_bytes'])
            for k in ['manufacturer','model','os_version']:text(p[k],200)
            if 'security_patch' in p:
                require(isinstance(p['security_patch'],str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}',p['security_patch']), 'Invalid security patch date.')
                dt.date.fromisoformat(p['security_patch'])
            for k in ['storage_total_bytes','storage_free_bytes']:
                if k in p:require(type(p[k]) is int and 0 <= p[k] <= 10**15, 'Invalid storage bytes.')
            if all(k in p for k in ['storage_total_bytes','storage_free_bytes']):require(p['storage_free_bytes']<=p['storage_total_bytes'],'Free storage exceeds total.')
        elif kind in ['health','security','diagnostic']:
            obj(p,['summary','checks']);text(p['summary'],4000)
            require(isinstance(p['checks'],list) and len(p['checks'])<=100,'At most 100 checks.')
            for c in p['checks']:
                obj(c,['id','label','result','detail']);ident(c['id']);text(c['label'],200)
                require(c['result'] in ['pass','warn','fail','unknown','skipped'],'Invalid check result.')
                require(isinstance(c['detail'],str) and len(c['detail'])<=4000,'Invalid check detail.')
        elif kind=='incident':
            obj(p,['title','severity','description']);text(p['title'],200);text(p['description'],8000)
            require(p['severity'] in ['info','warning','critical'],'Invalid incident severity.')
        else:
            obj(p,['run_id','claim_id','procedure_revision','outcome','steps','notes'])
            ident(p['run_id']);ident(p['claim_id']);text(p['procedure_revision'],64)
            require(p['outcome'] in ['completed','failed','cancelled'],'Invalid execution outcome.')
            require(isinstance(p['steps'],list) and len(p['steps'])<=500,'Every checklist step needs a result.')
            for step in p['steps']:
                obj(step,['checked','method','evidence'])
                require(type(step['checked']) is bool and step['method'] in ['automated','manual','skipped'],'Invalid step state or method.')
                require(not (step['checked'] and step['method']=='skipped'),'Skipped steps cannot be checked.')
                text(step['evidence'],1000)
            require(isinstance(p['notes'],str) and len(p['notes'])<=18000,'Review notes too long.')

    def event(self, db, key, device, e):
        id, event_id = device['id'], e['event_id']
        old=db.execute('SELECT digest,ack FROM mobile_receipts WHERE device_id=? AND event_id=?',(id,event_id)).fetchone()
        if old:
            if old['digest']!=digest(e):return dict(event_id=event_id,status='conflict',code='event_id_reused')
            return dict(json.loads(old['ack']),duplicate=True)
        observed=timestamp(e['observed_at']); age=(utc()-observed).total_seconds()
        if age < -300 or age > WINDOW_DAYS*86400:
            return dict(event_id=event_id,status='rejected',code='timestamp_outside_window')
        cutoff=(utc()-dt.timedelta(days=WINDOW_DAYS+1)).isoformat()
        db.execute('DELETE FROM mobile_receipts WHERE received_at<?',(cutoff,))
        count=db.execute('SELECT COUNT(*) FROM mobile_receipts WHERE device_id=?',(id,)).fetchone()[0]
        require(count<10000,'Device sync receipt limit reached; retry after retention expiry.','capacity',429)
        ack=dict(event_id=event_id,status='accepted',duplicate=False,received_at=now_iso())
        p=e['payload']; kind=e['kind']
        if kind=='maintenance':
            r=row_json(db,'mobile_runs',p['run_id'])
            if r['device_id']!=id or r['credential_id']!=key['id'] or r['claim_id']!=p['claim_id']:
                ack.update(status='conflict',code='claim_mismatch')
            elif r['status']!='claimed' or p['procedure_revision']!=r['procedure']['revision']:
                ack.update(status='conflict',code='run_changed')
            elif len(p['steps'])!=len(r['procedure']['steps']):
                ack.update(status='conflict',code='checklist_mismatch')
            else:
                current=db.execute('SELECT data FROM maintenance WHERE id=?',(r['procedure']['id'],)).fetchone()
                if not current or json.loads(current['data'])['asset_id']!=device['asset_id'] or procedure(json.loads(current['data']))['revision']!=r['procedure']['revision']:
                    ack.update(status='conflict',code='procedure_changed')
                else:
                    if p['outcome']=='completed':
                        m=json.loads(current['data']);result=complete_maintenance(m)
                        notes=p['notes']+f"\n\nMobile maintenance run {r['id']}; observed {e['observed_at']}. Step methods and evidence retained in Mobile maintenance."
                        result['completion_history']=(m['completion_history']+[dict(at=result['last_completed'],notes=notes,steps=[dict(label=label,checked=step['checked']) for label,step in zip(r['procedure']['steps'],p['steps'])])])[-100:]
                        put(db,'maintenance',validate_maintenance(result,{device['asset_id']}))
                    r.update(status=p['outcome'],result={k:v for k,v in p.items() if k!='claim_id'},closed_at=now_iso(),submitted_at=now_iso(),observed_at=e['observed_at'])
                    put(db,'mobile_runs',r);ack['run_id']=r['id']
        if ack['status']=='accepted':
            adverse=kind in ['incident','maintenance'] or any(c['result'] in ['warn','fail'] for c in p.get('checks',[]))
            report=dict(event_id=event_id,kind=kind,observed_at=e['observed_at'],received_at=ack['received_at'],credential_id=key['id'],payload={k:v for k,v in p.items() if k!='claim_id'})
            # Latest observation by device timestamp, not arrival order; adverse reports retained separately.
            latest=db.execute('SELECT id,data FROM mobile_reports WHERE device_id=? AND kind=? AND adverse=0',(id,kind)).fetchone()
            if not adverse and latest and timestamp(json.loads(latest['data'])['observed_at']) >= observed:
                ack['status']='superseded'
            else:
                if not adverse:db.execute('DELETE FROM mobile_reports WHERE device_id=? AND kind=? AND adverse=0',(id,kind))
                db.execute('INSERT INTO mobile_reports(device_id,kind,adverse,data) VALUES (?,?,?,?)',(id,kind,int(adverse),canonical(report)))
                db.execute('DELETE FROM mobile_reports WHERE device_id=? AND adverse=1 AND id NOT IN (SELECT id FROM mobile_reports WHERE device_id=? AND adverse=1 ORDER BY id DESC LIMIT 100)',(id,id))
        audit(db,id,'event_'+ack['status'],key['id'],{'event_id':event_id,'kind':kind})
        db.execute('INSERT INTO mobile_receipts VALUES (?,?,?,?,?)',(id,event_id,digest(e),utc().isoformat(),canonical(ack)))
        return ack


class MobileServer(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,address,service):
        require(address[0]=='127.0.0.1','Mobile listener must bind to loopback.')
        self.service=service
        super().__init__(address,MobileHandler)


class MobileHandler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def do_GET(self):self.dispatch()
    def do_POST(self):self.dispatch()
    def dispatch(self):
        try:
            require(self.headers.get('Host') in [f'127.0.0.1:{self.server.server_port}',f'localhost:{self.server.server_port}'],'Loopback Host required.','forbidden',403)
            require(not self.headers.get('Origin') and not self.headers.get('Sec-Fetch-Site'),'Browser requests are not allowed.','forbidden',403)
            require(not urlparse(self.path).query,'Query parameters are not supported.')
            path=urlparse(self.path).path
            require(path in ['/api/mobile/v1/health','/api/mobile/v1/device','/api/mobile/v1/procedures','/api/mobile/v1/history','/api/mobile/v1/runs/claim','/api/mobile/v1/sync'],'Not found.','not_found',404)
            auth=self.headers.get('Authorization','')
            require(auth.startswith('Bearer ') and len(auth)<250,'Mobile credential required.','unauthorized',401)
            body=None
            if self.command=='POST':
                require(self.headers.get('Transfer-Encoding') is None and len(self.headers.get_all('Content-Length',[]))==1,'Content-Length required.')
                length=int(self.headers.get('Content-Length','0'));require(0<length<=LIMIT,'Payload too large.','body_size',413)
                require(self.headers.get_content_type()=='application/json','JSON required.','content_type',415)
                self.connection.settimeout(10)
                raw=self.rfile.read(length);require(len(raw)==length,'Incomplete body.')
                def pairs(items):
                    d={}
                    for k,v in items:
                        require(k not in d,'Duplicate JSON field.');d[k]=v
                    return d
                body=json.loads(raw,object_pairs_hook=pairs,parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            result=self.server.service.call(auth[7:],self.command,path,body)
            self.reply(200,result)
        except APIError as e:self.reply(e.status,{'error':{'code':e.code,'message':e.message}})
        except (ValueError,TypeError,KeyError,RecursionError):self.reply(400,{'error':{'code':'invalid_request','message':'Invalid JSON or field value.'}})
        except Exception:self.reply(503,{'error':{'code':'unavailable','message':'Backend unavailable; retry the same event IDs.'}})
    def reply(self,status,value):
        data=canonical(value).encode()
        self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.end_headers();self.wfile.write(data)
