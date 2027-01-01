# Changelog

## 0.2.4

- Added custom video doorbell push broker `icon.png` (128×128) and `logo.png` (256×256) for the Home Assistant Add-on Store and app dashboard.

## 0.2.3

- Fixed Ingress `"Ingress access only."` when `s6-overlay` strips `SUPERVISOR_TOKEN` from `CMD`: added `ENTRYPOINT []` to `Dockerfile`, detected Home Assistant mode via `/data/options.json`, and added `/run/s6/container_environment/SUPERVISOR_TOKEN` fallback in `watcher.py`.

## 0.2.2

- Fixed `/app/run.sh: not found` startup crash caused by CRLF line endings.
- Updated `Dockerfile` to launch `python3 -u /app/run_addon.py` directly, strip any CR from `run.sh`, and enforce LF via `.gitattributes`.

## 0.2.1

- Fixed Home Assistant Ingress `"Ingress access only."` 403 error by allowing the `172.30.32.0/23` `hassio` network, IPv4-mapped IPv6 addresses, and loopback.
- Logged blocked non-ingress client IPs for diagnostics.

## 0.2.0

- Added Home Assistant add-on packaging (`config.yaml`, `build.yaml`, `Dockerfile`, `run.sh`).
- Added SQLite device registry, single-use pairing codes, and recent event log.
- Added FCM HTTP v1 high-priority data push sender (`ring`, `stop`, `test_ring`).
- Added continuous `callStatus` watcher with fresh HTTP Digest challenges and lockout protection.
- Added Ingress admin page (`8099`) and Bearer-authenticated phone API (`8080`).
