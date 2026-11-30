# Managed bridge session contract v1

The Reborn IT Operations desktop client owns the temporary process lifecycle. It
starts `start-bridge.sh` with protected environment variables and then calls the
loopback control API. The bridge never exposes the backend mobile credential to
the phone.

## Control authentication

Desktop control requests use `X-Reborn-Session-Token`, supplied through the
protected `REBORN_SESSION_TOKEN` environment variable. Phone requests use
`X-Reborn-Bridge-Token`. The two tokens may be equal only for the developer
fallback; production desktop sessions must generate separate random values.

## Endpoints

- `GET /v1/session/status` — session state, ADB state, selected serial, and last error.
- `GET /v1/session/pairing` — desktop-only temporary pairing code and bridge port.
- `POST /v1/session/start` — detect an authorized ADB device, create `adb reverse`, and return `ready` or a 409 with a guided error.
- `POST /v1/session/claim` — claim the requested maintenance run through the scoped backend credential and retain the receipt in session state.
- `POST /v1/session/stop` — remove the reverse route and mark the session stopped.

The bridge continues to support the existing allowlisted ADB and mobile API
endpoints. `REBORN_BRIDGE_AUTOSTART=0` starts in `waiting` so the desktop can
show a pending state until the user presses **Connect ADB device**.

The default bind remains `127.0.0.1`. A private VPN fallback may set
`REBORN_BRIDGE_BIND` to the configured VPN interface address, never `0.0.0.0`.
