# Hik Doorbell Broker Add-on

Watches your Hikvision DS-KV6124 door station (`callStatus`) and sends high-priority Firebase Cloud Messaging (FCM) data pushes to paired Android phones so the phones do not need to poll the doorbell.

## Configuration

| Option | Description |
| --- | --- |
| `doorbell_host` | Local IP address of the door station (default `192.168.1.100`). |
| `doorbell_user` | Doorbell HTTP Digest username (admin login kept only on the broker for commands and audio relay). |
| `doorbell_password` | Doorbell HTTP Digest password (stored by Home Assistant). |
| `phone_doorbell_user` | Optional limited doorbell username delivered to paired phones for low-latency direct home media. Only used while a call or Live View is open on home Wi-Fi; Home Assistant still handles all background polling (zero extra phone battery drain). |
| `phone_doorbell_password` | Optional limited doorbell password delivered with `phone_doorbell_user`. |
| `video_channel` | RTSP stream channel (`"102"` H.264 fast start default, `"101"` H.265). |
| `webrtc_public_host` | Optional public hostname (for example `doorbell.example.com`) advertised for WebRTC away calls via port `8555`. |
| `turn_url` | Optional TURN server URL for WebRTC away calls. |
| `turn_username` | Optional TURN server username. |
| `turn_password` | Optional TURN server password. |
| `poll_interval_seconds` | How often to poll `callStatus` (`0.5`–`5.0` s, default `1.0`). |
| `fire_ha_events` | Fires a `doorbell_ring` event inside Home Assistant on each ring. |
| `firebase_credentials_file` | Optional path to a Firebase service account JSON inside the add-on config directory. |

## Away Video Streaming

- **HTTPS via Nginx Proxy Manager (default, zero extra router ports):** Streams `go2rtc` H.264 MPEG-TS over `/api/call/video` through your existing TCP 443 proxy host (`X-Accel-Buffering: no`). Two-way audio uses `wss://<host>/api/call/audio` (enable **Websockets Support** on the proxy host).
- **WebRTC via router port `8555` (optional, lowest delay):** Select **WebRTC via router port 8555** in the Android app Settings and forward **UDP + TCP `8555`** on your router to the Home Assistant host. Two-way audio still uses `wss://<host>/api/call/audio`.

## Firebase Credentials

Open **Hik Doorbell Broker** from the Home Assistant sidebar (Ingress). You can either:

1. Paste or upload your Firebase service account JSON directly in the admin page (saved privately inside `/data/firebase-service-account.json` with mode `0600`), **or**
2. Copy it to the add-on's `/config` folder as `firebase-service-account.json`.

## Pairing Phones

1. In the **Hik Doorbell Broker** Ingress page, click **Generate pairing code**.
2. On the Android app, open **Settings → Home Assistant Push Alerts**.
3. Enter your broker URL (for example `http://homeassistant.local:8080`) and the 6-character pairing code, then tap **Pair with Home Assistant**.
4. Once paired, the app stops background polling and wakes only on incoming FCM pushes.
