# Hik Doorbell Broker (Home Assistant Add-on)

Home Assistant add-on repository for **Hik Doorbell Broker**, which watches a Hikvision DS-KV6124 door station, sends high-priority Firebase Cloud Messaging (FCM) pushes to paired Android phones, proxies call/relay commands, and relays away video & two-way audio.

**Latest version:** [v0.5.2](https://github.com/ZainAjam/HikvisionDoorbell-addon/releases/tag/v0.5.2) (renamed to **Hik Doorbell Broker** across UI, config, logs, and docs; kept `slug: doorbell_broker` for seamless upgrades)

## Install in Home Assistant

1. Go to **Settings -> Apps (Add-ons) -> Add-on Store -> ... -> Repositories**.
2. Add: `https://github.com/ZainAjam/HikvisionDoorbell-addon`
3. Reload the store, open **Hik Doorbell Broker**, and click **Install**.
4. Configure your doorbell host, username, and password under **Configuration** (and optional limited phone credentials for faster direct home media — zero extra phone battery drain), then start the add-on.
5. Open **Hik Doorbell Broker** (Ingress) to upload your Firebase service account JSON and generate pairing codes for your Android devices.

*This repository contains only the Home Assistant add-on.*