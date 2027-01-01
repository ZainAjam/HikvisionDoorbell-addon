# Doorbell Broker Add-on

Watches your Hikvision DS-KV6124 door station (`callStatus`) and sends high-priority Firebase Cloud Messaging (FCM) data pushes to paired Android phones so the phones do not need to poll the doorbell.

## Configuration

| Option | Description |
| --- | --- |
| `doorbell_host` | Local IP address of the door station (default `192.168.1.100`). |
| `doorbell_user` | Doorbell HTTP Digest username. |
| `doorbell_password` | Doorbell HTTP Digest password (stored by Home Assistant). |
| `poll_interval_seconds` | How often to poll `callStatus` (`0.5`–`5.0` s, default `1.0`). |
| `fire_ha_events` | Fires a `doorbell_ring` event inside Home Assistant on each ring. |
| `firebase_credentials_file` | Optional path to a Firebase service account JSON inside the add-on config directory. |

## Firebase Credentials

Open **Doorbell Broker** from the Home Assistant sidebar (Ingress). You can either:

1. Paste or upload your Firebase service account JSON directly in the admin page (saved privately inside `/data/firebase-service-account.json` with mode `0600`), **or**
2. Copy it to the add-on's `/config` folder as `firebase-service-account.json`.

## Pairing Phones

1. In the **Doorbell Broker** Ingress page, click **Generate pairing code**.
2. On the Android app, open **Settings → Home Assistant Push Alerts**.
3. Enter your broker URL (for example `http://192.168.1.10:8080`) and the 6-character pairing code, then tap **Pair with Home Assistant**.
4. Once paired, the app stops background polling and wakes only on incoming FCM pushes.
