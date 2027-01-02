# Changelog

## 0.7.16

- Added configurable **`Ring Duration`** (`ring_timeout_seconds`, default `30 s`, range `10–120 s`) to **Runtime Settings** in the Web UI and included it in `ring`/`test_ring` FCM pushes.
- Added `answered_by` device name to `reject_call` `stop` pushes so other phones show who rejected the call.

## 0.7.15

- Added **`Rename`** button in **Paired Devices** (`PUT /api/devices/{device_id}`) so you can give paired phones and tablets friendly names (shown in Call History, events, and audio-owner messages).
- Updated `POST /api/call/reject` to accept `"test": true` so **`Reject all`** stops ringing across all paired devices during a test ring without touching the physical doorbell.

## 0.7.14

- Added `DELETE /api/call-history/{call_id}` to delete individual shared call history entries and their saved snapshot files.

## 0.7.13

- Kept all connection and credential sets (`doorbell_host`, `doorbell_user`, `doorbell_password`, `phone_doorbell_user`, `phone_doorbell_password`, `webrtc_public_host`, `turn_url`, `turn_username`, `turn_password`) together strictly in Home Assistant Add-on Configuration so usernames and passwords are never split across two screens.
- Scoped the Web UI **Runtime Settings** card to non-credential knobs only: `video_channel`, `poll_interval_seconds`, `fire_ha_events`, `history_retention_days`, and `snapshot_retention_days`.

## 0.7.12

- Added a live **Broker Settings** card directly in the Ingress Web UI (`GET/PUT /api/settings`, persisted in SQLite `settings` table) for `doorbell_host`, `doorbell_user`, `phone_doorbell_user`, `video_channel`, `poll_interval_seconds`, `fire_ha_events`, `history_retention_days`, `snapshot_retention_days`, `webrtc_public_host`, `turn_url`, and `turn_username` — applied live without restarting the add-on (and automatically restarts `go2rtc` if video/relay fields change).
- Kept masked passwords (`doorbell_password`, `phone_doorbell_password`, `turn_password`) securely in Home Assistant Add-on Configuration, and preserved existing `/data/options.json` values as defaults so upgrades are seamless.

## 0.7.11

- Added multi-select checkboxes (plus select-all header checkbox) in **Paired Devices** and a **`Send test push to selected (N)`** button (`POST /api/test-push` with `device_ids`) that sends in your configured priority order.
- Widened the **Order** column (`white-space: nowrap`) so the drag handle, position number, and `↑`/`↓` buttons stay cleanly on a single row.

## 0.7.10

- Fixed `Status error: HTTP 500` on the Ingress admin page by moving `_current_audio_owner` to module scope and sharing active test-audio owner state on `watcher` between both apps.

## 0.7.9

- Paused `watcher` status polling during active test calls (matching real calls) and exposed `active_audio_owner` in `/api/status`.
- Updated the Ingress UI to display **`Doorbell: Active call (polling paused)`** with the active device name instead of a misleading `unreachable` error while two-way audio is open.

## 0.7.8

- Added `Cache-Control: no-store, no-cache, must-revalidate` header on the Ingress admin page so UI updates (such as the drag-and-drop notification ordering handles) always appear immediately without a hard refresh.

## 0.7.7

- Fixed HTTP 500 (`NameError: name 'asyncio' is not defined`) when answering a test ring with 2+ paired devices.

## 0.7.6

- Added drag-and-drop notification ordering (plus `↑`/`↓` buttons for touch devices) in the **Paired Devices** table (`PUT /api/devices/order`).
- Stored device order in SQLite (`devices.sort_order` with automatic migration for existing installs) and switched FCM push broadcasts to send sequentially in that exact order for both real doorbell rings and **"Send test push to all"**.

## 0.7.5

- Simulated physical doorbell press on **"Send test push to all"**: answering a test ring on one phone now broadcasts `stop` (`reason: "answered_elsewhere"`) to all other phones immediately so they stop ringing, without touching the physical doorbell or adding to Call History.
- Tracked active test audio ownership (`POST /api/call/answer` and `POST /api/call/end` with `"test": true`) so a 2nd phone immediately receives `audio_busy: true` and `audio_owner` instead of timing out.

## 0.7.4

- Updated `POST /api/call/answer` to accept `"test": true` so broker-pushed test rings verify the device's Bearer token (catching invalid/revoked tokens immediately), log a `test_answer` event, and return success without sending `callSignal` commands to the physical doorbell.

## 0.7.3

- Fixed DS-KV6124 `Invalid Content / badJsonContent` error when creating or editing keypad PINs (including One-time and Temporary PINs on single doors) by always sending `"RightPlan": []` as required by the doorbell firmware.

## 0.7.2

- Updated `PUT /api/pins/{employee_no}` to fetch the existing `UserInfo` record and send a complete merged payload instead of a partial dict.
- Set `"RightPlan": []` for permanent users and added `"localUIRight": false` to match DS-KV6124 defaults.

## 0.7.1

- Added support for renaming Person ID (`employeeNo`) when editing an existing PIN code (creates the updated record, removes the old ID, and migrates metadata).

## 0.7.0

- Added Bearer-authenticated keypad PIN management API (`GET/POST /api/pins`, `PUT/DELETE /api/pins/{employee_no}`, `POST /api/pins/cleanup`).
- Added `access_pins` SQLite metadata table to track **Long-life**, **Temporary**, and **One-time** PINs and automatically purge expired PINs.
- Automatically hides and protects Hik-Connect share accounts from editing or deletion.

## 0.6.0

- Added shared SQLite **Call History** (`GET /api/call-history`, `DELETE /api/call-history`) with `answered`, `rejected`, `missed`, and `answered_by` device name (also broadcast in FCM `stop` pushes).
- Added automatic bell-press camera snapshot capture (`GET /ISAPI/Streaming/channels/<ch>/picture`, served via `GET /api/call-history/{call_id}/snapshot`).
- Added configurable retention options in Home Assistant add-on settings: `history_retention_days` (default `30`, range `1–365`) and `snapshot_retention_days` (default `7`, range `1–365`).

## 0.5.2

- Renamed the Home Assistant add-on across the Ingress UI, configuration, logs, and docs to **Hik Doorbell Broker** (kept `slug: doorbell_broker` so existing installs upgrade in place and preserve `/data`).

## 0.5.1

- Improved `S3` answer reliability (`_run_s3_answer`): after `answer` -> `0.5 s` -> `hangUp`, briefly polls `callStatus` (up to ~2.5 s) to confirm the doorbell returned to `idle` (retrying `hangUp` once if still `ring`/`onCall`) before letting the phone open `TwoWayAudio`, avoiding false `deviceBusy` errors.

## 0.5.0

- Renamed the add-on across the Ingress UI, configuration, logs, and docs to **Hik-Doorbell** (kept `slug: doorbell_broker` so existing Home Assistant installs upgrade in place and preserve `/data`).

## 0.4.2

- Smoother video relay: replaced `#video=copy` with `#backchannel=0` on the `go2rtc` RTSP source and switched MPEG-TS streaming from 8 KB `iter_chunked(8192)` batching to immediate `iter_any()` flushing.
- Added `translations/en.yaml` with clear Home Assistant Configuration field descriptions and clarified in the Ingress Web UI (`Home Direct Media`) and `DOCS.md` that optional direct home media credentials are only used during active calls and Live View (Home Assistant still handles all ring polling; zero extra phone battery drain).

## 0.4.1

- Fixed startup `ImportError: cannot import name 'sound' from 'doorbell_broker'` by including `doorbell_broker/sound.py` and `doorbell_broker/audio.py` (required by `media_relay.py`) in the add-on repository package.

## 0.4.0

- **Stages 3 & 4 — Zero-login pairing, proxied commands & away media relay**:
  - Returns doorbell media config (`host`, `video_channel`, optional limited `phone_doorbell_user` / `phone_doorbell_password`, and ICE/TURN servers) on `/api/pair` and `/api/device/config` so pairing with Home Assistant is all a phone ever needs.
  - Added broker-proxied command API: `POST /api/call/answer` (proven `S3` sequence with first-phone-wins `409 Conflict` and cross-device FCM `stop`), `POST /api/call/reject`, `POST /api/call/end`, `POST /api/relay/{1,2}`, and `POST /api/live/start` / `POST /api/live/stop`.
  - Bundled `go2rtc v1.9.14` (`arm64`/`amd64`) for zero-transcoding on-demand H.264 media relay.
  - Added HTTPS MPEG-TS video relay (`POST /api/call/video-token` + `GET /api/call/video?t=...`, `X-Accel-Buffering: no`) for streaming away video through Nginx Proxy Manager on TCP 443 with zero extra router ports.
  - Added optional WebRTC signaling proxy (`POST /api/call/webrtc`) on ports `8555/udp` and `8555/tcp` for lowest-delay away calls.
  - Added WSS G.711 µ-law two-way audio bridge (`GET /api/call/audio`) connecting directly to the doorbell's ISAPI `TwoWayAudio` channel.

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
