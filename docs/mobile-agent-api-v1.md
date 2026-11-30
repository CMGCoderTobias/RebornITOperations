# Mobile maintenance API v1

This is the contract for Reborn IT Operations and Reborn Mobile Debug Agent.
The Windows PC **and** Linux laptop each run a local ADB bridge. The phone talks
only to its current bridge through ADB reverse/loopback. Each bridge talks to the
same Reborn backend through a secure tunnel. The backend runs no ADB, accepts no
shell commands, and never forwards a desktop session token to the phone/bridge.

**ZachsDeviceCoordinator owns continuous heartbeat.** Debug connectivity is
temporary. Health reports are maintenance observations, not heartbeats. None of
these endpoints change asset status, last heartbeat, or manual verification.

## Desktop integration and setup

The shared **Mobile maintenance** screen is served by the backend, so the
installed Windows and Linux Electron clients receive the same feature after a
reload; their Electron executable versions need not change for this UI update.

1. On either desktop, register the existing phone asset under Mobile maintenance.
   No duplicate asset is created. Choose the first bridge's name, platform and scopes.
2. Save the one-time credential in that computer's local protected credential
   storage. Add a second bridge credential for the other computer under the same
   registration. Credentials stay on the bridges, never on the phone. Use a
   separate localhost pairing/session token for the bridge-phone connection.
3. Forward the new API separately from the desktop API. The default server
   listener is `127.0.0.1:8743`, started by `server.py`/`backend_runner.py`.
   `--mobile-port 0` disables it. The existing 8741 desktop and 8742 legacy VPN
   report receiver are unchanged. Do not expose 8741 or the mobile listener on
   a public interface. The bridge tunnel must terminate at 8743, not 8741.
4. Example tunnel on either computer (use its existing approved SSH identity):
   `ssh -N -L 127.0.0.1:8743:127.0.0.1:8743 ubuntu@YOUR_BACKEND_HOST`.
   Prefer a tunnel-only SSH identity restricted with PermitOpen to
   `127.0.0.1:8743`. A general administrative SSH key can reach more services;
   the mobile API does not turn such a key into a restricted credential.
5. Bridge configuration: `REBORN_MOBILE_API_URL=http://127.0.0.1:8743`,
   `REBORN_MOBILE_TOKEN=<one-time secret>`. Device and credential IDs come from
   registration or the authenticated health endpoint. Never use `/api/state`
   or `X-Reborn-Token` from the bridge.

If forwarding to a different local port, send the backend's allowed Host header
(`127.0.0.1:8743`) explicitly. No CORS/browser support is provided. The phone must
not receive this API URL/token. Configure ADB reverse to a bridge-local port only.

## Transport and errors

All mobile routes below use `/api/mobile/v1/`. Every request, including health,
requires `Authorization: Bearer reborn_mobile_...`. Secrets are random 256-bit
values stored only as SHA-256 hashes on the server. Credentials expire after
90 days. Rotation invalidates the previous secret immediately but preserves the
credential ID, event receipt namespace, and claimed runs. Revocation is immediate.

JSON POSTs require `Content-Type: application/json` and one Content-Length.
Maximum body: 262144 bytes. No chunked encoding, duplicate JSON fields,
nonfinite numbers, unknown fields, Origin or Sec-Fetch-Site headers are accepted.
The service must be called by the bridge's HTTP client, not a browser renderer.

Error shape: `{"error":{"code":"conflict","message":"..."}}`.
Statuses: 400 invalid request; 401 absent/expired/revoked credential or device;
403 missing scope/cross-device access/browser or Host rejection; 404 absent route
or record; 409 changed/claimed/closed run; 413 oversized body; 415 non-JSON;
429 capacity; 503 temporary failure. Responses have Cache-Control: no-store.
No error contains credentials or raw request data. No SQLite/admin/export/static
route exists on this listener. Legacy automation tokens are not mobile tokens.

Scopes: `inventory:write`, `health:write`, `security:write`, `diagnostic:write`,
`incident:write`, `maintenance:read`, `maintenance:write`.
The credential binds one device and asset; requests cannot choose another asset.

## Common objects

Identifiers are 1–100 ASCII letters/digits/underscore/hyphen. Use UUIDs for new
event, claim and request IDs. Timestamps are ISO 8601 with an explicit timezone.

Device:
`{id, asset_id, label, enabled:boolean, revision:integer, created_at}`.

Credential (never includes the secret except the one-time creation response):
`{id, device_id, bridge_name, platform:"windows"|"linux", scopes:string[], created_at, expires_at, revoked:boolean}`.

Procedure:
`{id, title, notes, next_due, last_completed, status, frequency_days:number, steps:string[], revision:string}`.
`revision` is an opaque SHA-256 digest of the exact procedure/schedule snapshot.
Use the returned digest unchanged, never calculate it in the bridge.

Run:
`{id, device_id, request_id, procedure:Procedure, status, created_at, expires_at, credential_id, result:null|MaintenancePayload}`.
Optional fields after claiming/finishing: `claimed_at`, `submitted_at`,
`closed_at`, `observed_at`. Claim responses alone include `claim_id`.
Statuses: `pending`, `claimed`, `completed`, `failed`, `cancelled`.
An unclaimed run expires after 24 hours. Claimed runs are not automatically
reassigned: disconnecting must not cause another bridge to repeat a write action.
Cancel and request a new run explicitly if recovery is needed.

## Authenticated reads

- `GET health`: no additional scope. Returns
  `{api_version:"1",status:"ok",device_id,asset_id,credential_id,scopes,server_time,
  capabilities:["reports","maintenance_sessions","maintenance_completion","offline_sync","idempotency"],
  limits:{batch_events:20,body_bytes:262144,offline_days:30},heartbeat_authority:false}`.
- `GET device`: returns `{device:Device,asset:{id,name,revision}}`.
- `GET procedures`: maintenance:read. Returns
  `{procedures:Procedure[],runs:Run[]}` for this device's asset and active runs.
  Procedures describe the asset's assigned maintenance, not authorization to
  execute it continuously. Only a requested, successfully claimed run authorizes
  a maintenance session.
- `GET history`: maintenance:read. Returns
  `{maintenance:[{procedure_id,completion_history:[{at,notes,steps:[{label,checked:boolean}]}]}]}`.
  At most the existing 100 completion entries per checklist are returned.

## Start a triggered maintenance session

The user requests a checklist from either Reborn IT desktop. The bridge polls
`procedures` only while the debug/maintenance connection is in use, then calls:

`POST runs/claim` (requires both maintenance scopes):

```json
{"run_id":"returned-run-id","claim_id":"persisted-unique-claim-id"}
```

Response: `{run:Run,duplicate:boolean}`; includes the claim_id. Persist the
claim ID before sending. Retrying the same claim with the same credential is
idempotent. A different bridge/claim gets 409. Only one Windows/Linux bridge
can claim a run, including simultaneous requests. Claiming checks that the
procedure has not changed since the user's request.

The bridge/phone app performs supported maintenance **actions as well as checks**
within that explicit session. Map supported operations to an application-owned
allowlist; never interpret free-text checklist instructions as shell commands.
Do not execute destructive steps silently: use the phone/bridge's action-specific
confirmation and record the result. Unsupported steps are manual/skipped.
For manual steps, the app records the user's checked/unchecked choice and notes.
The server does not require another approval after the app submits completion.

## Event sync and exact payloads

`POST sync`: `{events:Event[]}` with 1–20 events. Each event requires the scope
matching its kind (`kind + ':write'`). All six kinds share this exact envelope:

```json
{
  "event_id":"persisted-unique-event-id",
  "kind":"inventory",
  "observed_at":"2026-11-30T18:00:00Z",
  "payload":{"manufacturer":"Motorola","model":"moto g play - 2026","os_version":"Android 16","security_patch":"2025-12-01"}
}
```

Allowed payloads (no additional fields):

| Kind | Required fields | Optional fields |
|---|---|---|
| inventory | manufacturer, model, os_version: nonempty strings ≤200 chars each | security_patch: YYYY-MM-DD; storage_total_bytes, storage_free_bytes: integers 0..10^15, free ≤ total when both present |
| health, security, diagnostic | summary: nonempty string ≤4000 chars; checks: array ≤100 of `{id,label,result,detail}` | none |
| incident | title: nonempty string ≤200; severity: info/warning/critical; description: nonempty string ≤8000 | none |
| maintenance | run_id, claim_id, procedure_revision, outcome, steps, notes | none |

Check object: id is an identifier; label is nonempty text ≤200; result is one of
`pass`, `warn`, `fail`, `unknown`, `skipped`; detail is text ≤4000 (may be empty).
Do not send secrets, full device logs containing credentials, arbitrary uploads,
or ADB command lines. Only structured, redacted findings/results cross this API.

MaintenancePayload example:

```json
{
  "run_id":"returned-run-id",
  "claim_id":"persisted-unique-claim-id",
  "procedure_revision":"returned-opaque-sha256",
  "outcome":"completed",
  "steps":[
    {"checked":true,"method":"automated","evidence":"Supported battery check passed."},
    {"checked":true,"method":"manual","evidence":"User confirmed the case and charge port were inspected."},
    {"checked":false,"method":"skipped","evidence":"Restore test deferred: no test backup yet."}
  ],
  "notes":"Two steps completed; restore test remains outstanding."
}
```

Outcome: completed/failed/cancelled. Steps must match the snapshotted checklist
length and order, with checked:boolean, method:automated/manual/skipped, and
nonempty evidence ≤1000 chars. A skipped step cannot be checked. Notes are text
≤18000 chars. Partial checklists can complete a review; unchecked steps are
retained. `completed` atomically records the existing maintenance completion,
next due date, exact labels/checked states, notes, run reference, detailed step
evidence and sync receipt. **No second desktop acceptance is required.** Failed
or cancelled runs do not advance the checklist. `last_verified` is never changed.

The submitting credential and claim must own the run; cancelled/closed runs,
changed checklist revisions and mismatched evidence return conflict acknowledgements.
Concurrent manual completion or a completion from the other desktop invalidates
the old revision; this prevents double completion and schedule overwrite.

Sync response:

```json
{"api_version":"1","server_time":"2026-11-30T18:01:00-05:00","acknowledgements":[{"event_id":"persisted-unique-event-id","status":"accepted","duplicate":false,"received_at":"2026-11-30T18:01:00-05:00"}]}
```

Acknowledgements are in request order and keyed by event_id. Accepted maintenance
acks also include run_id. Statuses: accepted, superseded (older routine snapshot),
conflict (event_id_reused, claim_mismatch, run_changed, checklist_mismatch,
procedure_changed), rejected (timestamp_outside_window). Conflict acks may include
received_at/duplicate; event-ID reuse and timestamp rejection do not.
Duplicate valid IDs return the stored ack with duplicate:true, even after restart
or credential rotation. IDs are scoped to the device, not the credential, so a
retry from another authorized bridge cannot reapply the same event.

Persist an immutable event before posting; retries must use exactly the same
content/ID/observed time. On 503/transport failure, retry with backoff. On 401,
fix credentials. On a conflict, keep the evidence for the user, refresh current
state, and create a **new** event/run only after reconciling. Never regenerate IDs
on blind retries. Invalid batches roll back fully; a successful HTTP 200 can
contain per-event conflicts and should not be treated as “all accepted.”

Offline events may be ≤30 days old and ≤5 minutes in the future. Receipts are
retained ≥31 days from receipt; events outside the window cannot apply even after
receipt expiry. Per-device receipt limit: 10000 in that retention window (429 if
full). Routine observations retain one latest per kind by observed time; older
arrivals cannot replace newer values. Up to 100 adverse observations and 1000
audit actions per device remain. Runs have a 1000-per-device admission limit;
v1 does not silently prune execution evidence. Full SQLite backups include these
tables; legacy JSON exports omit them and contain no mobile credentials.

## Desktop administration

These endpoints exist **only on the desktop listener** under `/api/mobile/admin/`
and require its existing local `X-Reborn-Token` and Host/Origin checks. They are
not part of the bridge credential surface.

| Method / path | Request | Response |
|---|---|---|
| GET state | none | `{api_version,scopes,listener_port,devices:[Device + credentials,reports,runs,audit,procedures]}` |
| POST register | `{asset_id,label,bridge_name,platform,scopes}` | `{device,credential,secret}` |
| POST issue | `{device_id,revision,bridge_name,platform,scopes}` | `{credential,secret}` |
| POST rotate | `{credential_id}` | `{credential,secret}` |
| POST revoke-key | `{credential_id}` | `{ok:true}` |
| POST revoke-device / enable | `{device_id,revision}` | `{device}` |
| POST request-run | `{device_id,procedure_id,procedure_revision,request_id}` | `{run,duplicate?:true}` |
| POST cancel-run | `{run_id}` | `{run}` |
| POST apply-inventory | `{device_id,record_id:integer,asset_revision:integer}` | `{ok:true,revision}` |

Re-enabling a registration does not restore revoked keys. Issue new bridge keys.
Deleting its asset or importing inventory revokes the registration/keys. Normal
manual edits do not revoke them. Registration and review actions are audited.
Applying inventory is an explicit desktop choice with asset revision protection;
diagnostics and health are never silently applied as everyday monitoring.
Cancelling a run stops acceptance of its result, not an ADB operation already
executing locally. Stop such operations in the bridge UI.

## Bridge implementation checklist

- Use a distinct credential on each host; connect only during debug/maintenance use.
- Phone traffic stays on ADB reverse/loopback with local session authentication.
- Persist claim IDs and immutable offline events; handle per-event acknowledgements.
- Respect claim conflicts; never automatically reassign another bridge's session.
- Show the actual checklist and run supported operations through local ADB handlers.
- Record manual confirmation, automated evidence, skipped steps, failures and notes.
- Submit completed runs once; no second desktop confirmation workflow is needed.
- Do not implement continuous heartbeat here; leave that to ZachsDeviceCoordinator.
- Do not infer end-to-end phone execution from the backend contract tests alone.

## Validation and deployment

Run `python -m unittest discover -s tests -v` and JavaScript syntax/UI checks.
Tests use isolated databases/listeners and simulate two authenticated bridges.
They verify credential isolation, rotation/revocation/import, durable retries,
concurrent claims, stale checklist conflicts, partial completion, and unchanged
heartbeat/manual verification. Deploy `mobile.py`, `server.py`, `storage.py` and
the shared web files together; back up SQLite first and restart only Reborn IT.
No existing legacy automation client or report-only VPN relay needs changing.
