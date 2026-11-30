#!/usr/bin/env python3
"""Loopback laptop bridge for Reborn Debug Agent.

The phone reaches this service through `adb reverse tcp:8765 tcp:8765`.
The bridge owns the ADB connection and forwards only validated report data to
the configured Reborn IT Operations automation endpoint.
"""
import json
import os
import secrets
import subprocess
import time
import urllib.error
import urllib.request
import datetime as dt
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPORTS = ROOT / "reports"
REPORTS.mkdir(exist_ok=True)
EVENTS = ROOT / "events"
EVENTS.mkdir(exist_ok=True)
TOKEN = os.environ.get("REBORN_BRIDGE_TOKEN", "")
CONTROL_TOKEN = os.environ.get("REBORN_SESSION_TOKEN", "") or TOKEN
ADB = os.environ.get("REBORN_ADB", "adb")
SERIAL = os.environ.get("REBORN_DEVICE_SERIAL", "")
PORT = int(os.environ.get("REBORN_BRIDGE_PORT", "8765"))
AUTOSTART = os.environ.get("REBORN_BRIDGE_AUTOSTART", "1").lower() in {"1", "true", "yes"}
REBORN_MOBILE_URL = os.environ.get("REBORN_MOBILE_API_URL", "").rstrip("/")
REBORN_MOBILE_SECRET = os.environ.get("REBORN_MOBILE_TOKEN", "")
PAIRING_CODE = os.environ.get("REBORN_PAIRING_CODE", "") or secrets.token_urlsafe(9)

SESSION = {
    "state": "starting" if AUTOSTART else "waiting",
    "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    "serial": SERIAL or None,
    "pairing_code": PAIRING_CODE,
    "claim": None,
    "last_error": None,
}
SESSION_LOCK = threading.Lock()


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def adb_args(*args):
    return [ADB] + (["-s", SERIAL] if SERIAL else []) + list(args)


def run_adb(*args, timeout=20, max_bytes=524288):
    completed = subprocess.run(adb_args(*args), capture_output=True, timeout=timeout, check=False)
    output = completed.stdout[:max_bytes].decode("utf-8", errors="replace")
    error = completed.stderr[:8192].decode("utf-8", errors="replace")
    if completed.returncode:
        raise RuntimeError(error.strip() or f"adb exited {completed.returncode}")
    return output


def select_authorized_device():
    """Return one authorized USB/Wi-Fi ADB serial, or raise a useful error."""
    if SERIAL:
        state = run_adb("get-state", timeout=4).strip()
        if state != "device":
            raise RuntimeError(f"configured ADB device is {state or 'unavailable'}")
        return SERIAL
    output = subprocess.run([ADB, "devices"], capture_output=True, timeout=5, check=False)
    if output.returncode:
        raise RuntimeError(output.stderr.decode("utf-8", errors="replace").strip() or "adb devices failed")
    candidates = []
    for line in output.stdout.decode("utf-8", errors="replace").splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "device":
            candidates.append(fields[0])
    if not candidates:
        raise RuntimeError("no authorized ADB device detected")
    return candidates[0]


def begin_session():
    """Detect the authorized device and create the temporary reverse route."""
    global SERIAL
    with SESSION_LOCK:
        try:
            SERIAL = select_authorized_device()
            subprocess.run(adb_args("reverse", f"tcp:{PORT}", f"tcp:{PORT}"), capture_output=True, timeout=8, check=True)
            SESSION.update({"state": "ready", "serial": SERIAL, "last_error": None})
            return dict(SESSION)
        except (OSError, subprocess.SubprocessError, RuntimeError) as error:
            SESSION.update({"state": "waiting", "last_error": str(error)})
            raise


def end_session(shutdown=False):
    with SESSION_LOCK:
        try:
            subprocess.run(adb_args("reverse", "--remove", f"tcp:{PORT}"), capture_output=True, timeout=8, check=False)
        finally:
            SESSION.update({"state": "stopped", "last_error": None})
    if shutdown:
        threading.Thread(target=HTTP_SERVER.shutdown, daemon=True).start()


def session_view(include_pairing=False):
    with SESSION_LOCK:
        value = dict(SESSION)
    if not include_pairing:
        value.pop("pairing_code", None)
    value["adb_state"] = "unknown"
    try:
        value["adb_state"] = run_adb("get-state", timeout=4).strip()
    except Exception as error:
        value["adb_state"] = str(error)
    return value


def server_request(method, path, body=None):
    if not (REBORN_MOBILE_URL and REBORN_MOBILE_SECRET):
        raise RuntimeError("Reborn mobile API is not configured on this bridge")
    data = json_bytes(body) if body is not None else None
    request = urllib.request.Request(
        REBORN_MOBILE_URL + path,
        data=data,
        headers={
            "Authorization": "Bearer " + REBORN_MOBILE_SECRET,
            "Accept": "application/json",
            "Host": "127.0.0.1:8743",
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read(4096).decode("utf-8", errors="replace")
        raise RuntimeError(f"Reborn API {error.code}: {detail}")


def persist_events(events):
    for event in events:
        event_id = event.get("event_id", "")
        if not event_id:
            raise ValueError("event_id is required")
        target = EVENTS / f"{event_id}.json"
        if target.exists() and target.read_text(encoding="utf-8") != json.dumps(event, ensure_ascii=False, sort_keys=True):
            raise ValueError("event_id reused with different content")
        if not target.exists():
            target.write_text(json.dumps(event, ensure_ascii=False, sort_keys=True), encoding="utf-8")


def forward_report(payload):
    if not (REBORN_MOBILE_URL and REBORN_MOBILE_SECRET):
        return {"forwarded": False, "reason": "Reborn mobile API forwarding is not configured"}
    event = {
        "event_id": payload.get("event_id") or secrets.token_hex(12),
        "kind": payload.get("kind", "inventory"),
        "observed_at": payload.get("observed_at") or dt.datetime.now(dt.timezone.utc).isoformat(),
        "payload": {
            "manufacturer": payload.get("manufacturer", "unknown"),
            "model": payload.get("model", payload.get("device", "unknown")),
            "os_version": payload.get("os_version", payload.get("android", "unknown")),
            "security_patch": payload.get("security_patch", ""),
            "storage_total_bytes": payload.get("storage_total_bytes", 0),
            "storage_free_bytes": payload.get("storage_free_bytes", 0),
        },
    }
    try:
        persist_events([event])
        result = server_request("POST", "/api/mobile/v1/sync", {"events": [event]})
        return {"forwarded": True, "acknowledgements": result.get("acknowledgements", [])}
    except (OSError, urllib.error.URLError, RuntimeError, ValueError):
        return {"forwarded": False, "reason": "Reborn API unavailable; report retained locally"}


class Handler(BaseHTTPRequestHandler):
    server_version = "RebornDebugBridge/0.1"

    def log_message(self, *_args):
        pass

    def reply(self, status, value):
        body = json_bytes(value)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        supplied = self.headers.get("X-Reborn-Bridge-Token", "")
        return bool(TOKEN) and secrets.compare_digest(supplied, TOKEN)

    def control_authorized(self):
        supplied = self.headers.get("X-Reborn-Session-Token", "")
        return bool(CONTROL_TOKEN) and secrets.compare_digest(supplied, CONTROL_TOKEN)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 65536:
            raise ValueError("payload must be between 1 and 65536 bytes")
        value = json.loads(self.rfile.read(length))
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
        return value

    def do_GET(self):
        if self.path == "/v1/session/status":
            if not (self.authorized() or self.control_authorized()):
                return self.reply(401, {"error": "session authorization required"})
            return self.reply(200, {"session": session_view(self.control_authorized())})
        if self.path == "/v1/session/pairing":
            if not self.control_authorized():
                return self.reply(401, {"error": "session control authorization required"})
            return self.reply(200, {"pairing_code": SESSION["pairing_code"], "state": SESSION["state"], "port": PORT})
        if self.path == "/v1/health":
            try:
                state = run_adb("get-state", timeout=4).strip()
            except Exception as error:
                state = str(error)
            server = None
            if REBORN_MOBILE_URL and REBORN_MOBILE_SECRET:
                try: server = server_request("GET", "/api/mobile/v1/health")
                except Exception as error: server = {"error": str(error)}
            return self.reply(200, {"bridge": "RebornDebugBridge", "version": "0.4", "adb_state": state, "session": session_view(False), "reborn_configured": bool(REBORN_MOBILE_URL and REBORN_MOBILE_SECRET), "server": server})
        if self.path == "/v1/capabilities":
            if not self.authorized():
                return self.reply(401, {"error": "bridge authorization required"})
            return self.reply(200, {"operations": ["logcat", "packages", "properties", "service", "bugreport", "device_report", "maintenance_action", "maintenance_claim", "event_sync"], "actions": ["battery_snapshot", "storage_snapshot", "memory_snapshot", "package_list", "logcat"]})
        if self.path in {"/v1/mobile/procedures", "/v1/mobile/history", "/v1/mobile/device"}:
            if not self.authorized(): return self.reply(401, {"error": "bridge authorization required"})
            path = self.path.replace("/v1/mobile", "/api/mobile/v1")
            return self.reply(200, server_request("GET", path))
        if self.path == "/v1/actions":
            if not self.authorized(): return self.reply(401, {"error": "bridge authorization required"})
            return self.reply(200, {"actions": [
                {"id": "battery_snapshot", "destructive": False, "description": "Read battery state"},
                {"id": "storage_snapshot", "destructive": False, "description": "Read storage state"},
                {"id": "memory_snapshot", "destructive": False, "description": "Read memory state"},
                {"id": "package_list", "destructive": False, "description": "List installed third-party packages"},
                {"id": "logcat", "destructive": False, "description": "Collect bounded redacted logcat"},
            ]})
        return self.reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/v1/session/start":
            if not self.control_authorized():
                return self.reply(401, {"error": "session control authorization required"})
            try:
                return self.reply(200, {"session": begin_session()})
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                return self.reply(409, {"error": str(error), "session": session_view(False)})
        if self.path == "/v1/session/stop":
            if not self.control_authorized():
                return self.reply(401, {"error": "session control authorization required"})
            end_session(shutdown=False)
            return self.reply(200, {"session": session_view(False)})
        if self.path == "/v1/session/claim":
            if not (self.authorized() or self.control_authorized()):
                return self.reply(401, {"error": "session authorization required"})
            try:
                body = self.read_json()
                result = server_request("POST", "/api/mobile/v1/runs/claim", body)
                with SESSION_LOCK:
                    SESSION["claim"] = result
                return self.reply(200, {"session": session_view(False), "claim": result})
            except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as error:
                return self.reply(400, {"error": str(error)})
        if not self.authorized():
            return self.reply(401, {"error": "bridge authorization required"})
        try:
            body = self.read_json()
            if self.path == "/v1/adb/execute":
                operation = body.get("operation")
                if operation == "logcat":
                    lines = min(max(int(body.get("lines", 200)), 1), 2000)
                    return self.reply(200, {"operation": operation, "output": run_adb("logcat", "-d", "-t", str(lines), timeout=20)})
                if operation == "packages":
                    return self.reply(200, {"operation": operation, "output": run_adb("shell", "pm", "list", "packages", "-3")})
                if operation == "properties":
                    return self.reply(200, {"operation": operation, "output": run_adb("shell", "getprop")})
                if operation == "service":
                    service = body.get("service")
                    if service not in {"activity", "battery", "meminfo", "package", "wifi"}:
                        raise ValueError("service is not allowlisted")
                    return self.reply(200, {"operation": operation, "service": service, "output": run_adb("shell", "dumpsys", service, timeout=30)})
                if operation == "bugreport":
                    destination = REPORTS / f"bugreport-{int(time.time())}"
                    destination.mkdir(exist_ok=False)
                    run_adb("bugreport", str(destination), timeout=120, max_bytes=65536)
                    return self.reply(200, {"operation": operation, "path": str(destination.name)})
                raise ValueError("operation is not allowlisted")
            if self.path == "/v1/maintenance/action":
                action = body.get("action")
                if action == "package_list": output = run_adb("shell", "pm", "list", "packages", "-3")
                elif action == "logcat": output = run_adb("logcat", "-d", "-t", str(min(max(int(body.get("lines", 200)), 1), 2000)))
                elif action == "battery_snapshot": output = run_adb("shell", "dumpsys", "battery", timeout=20)
                elif action == "storage_snapshot": output = run_adb("shell", "df", "-h", "/data", timeout=20)
                elif action == "memory_snapshot": output = run_adb("shell", "dumpsys", "meminfo", timeout=20)
                else: raise ValueError("action is not allowlisted")
                return self.reply(200, {"action": action, "output": output, "evidence": f"Supported action {action} completed on the current bridge."})
            if self.path == "/v1/mobile/runs/claim":
                return self.reply(200, server_request("POST", "/api/mobile/v1/runs/claim", body))
            if self.path == "/v1/mobile/sync":
                events = body.get("events")
                if not isinstance(events, list) or not 1 <= len(events) <= 20: raise ValueError("events must contain 1-20 items")
                persist_events(events)
                return self.reply(200, server_request("POST", "/api/mobile/v1/sync", {"events": events}))
            if self.path == "/v1/reports/device":
                payload = body.copy()
                payload["received_at"] = int(time.time() * 1000)
                target = REPORTS / f"device-{payload.get('event_id') or secrets.token_hex(8)}.json"
                target.write_bytes(json_bytes(payload))
                return self.reply(200, {"stored": target.name, **forward_report(payload)})
            return self.reply(404, {"error": "not found"})
        except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as error:
            return self.reply(400, {"error": str(error)})


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set REBORN_BRIDGE_TOKEN before starting the bridge")
    HTTP_SERVER = ThreadingHTTPServer((os.environ.get("REBORN_BRIDGE_BIND", "127.0.0.1"), PORT), Handler)
    if AUTOSTART:
        try:
            begin_session()
        except Exception as error:
            SESSION["last_error"] = str(error)
            print("Reborn Debug Bridge waiting for ADB: " + str(error), flush=True)
    print("Reborn Debug Bridge listening on " + HTTP_SERVER.server_address[0] + ":" + str(HTTP_SERVER.server_port), flush=True)
    HTTP_SERVER.serve_forever()
